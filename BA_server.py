"""
Cooshee BA CFO Server v1.0
=============================
Local HTTP server that powers the Cooshee BA CFO dashboard.

Usage: py BA_server.py  →  opens http://localhost:8765
"""
import sqlite3, json, os, webbrowser, threading
from http.server import HTTPServer, ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from datetime import datetime

# TOOL_DIR is the folder this script lives in.  Using __file__ at runtime
# means the tool works wherever the player extracts it — no hardcoded paths.
TOOL_DIR  = os.path.dirname(os.path.abspath(__file__))
DB_PATH   = os.path.join(TOOL_DIR, "BA_data.db")
# Default HTTP port.  If this port is already in use on the player's PC, the
# server will automatically try 8766, 8767 ... up to PORT_MAX before giving up.
PORT      = 8765
PORT_MAX  = 8775

import sys; sys.path.insert(0, TOOL_DIR)
from BA_settings import (load_settings, save_settings, get_businesses_by_type,
                          get_all_business_names, get_unknown_addresses)
from BA_tool import do_import, ensure_schema
try:
    from BA_hsg_reader import (read_hsg_file, get_day_summary, read_hsg_schedule,
                               read_hsg_layout_items, extract_cargo_prices,
                               pick_latest_hsg, extract_player_stats)
    HSG_AVAILABLE = True
except Exception as _hsg_err:
    HSG_AVAILABLE = False
    print(f"  [HSG] BA_hsg_reader.py not loaded ({_hsg_err}) — Customers tab disabled")
    # Define a no-op stub so call sites don't need defensive branches.
    def pick_latest_hsg(save_dir):
        return None


# ── Alert → board member routing ─────────────────────────────────────────────
# Each consultant alert is attributed to the board member who owns it, so the
# per-member "Insight & Alerts" view can filter to just their alerts. Confirmed
# with Robert 2026-06-17. Members: cfo / coo / cco / cio / ceo. Unknown triggers
# fall back to the CFO. New future alerts add their trigger_name here.
ALERT_OWNER = {
    "Wages > 45% of revenue":                       "cfo",
    "Revenue >25% below weekly average":             "cfo",
    "Revenue falling 3+ consecutive days":           "cco",
    "Support unit cost >= 10% of total profit":      "cfo",
    # v1.1 additions
    "Items you buy that you could manufacture":      "coo",
    "Settings: businesses missing a Category":       "cio",
    "Business Category differs from the save":       "cio",
    "Low employee satisfaction":                     "cfo",
    "Rent on a closed business":                     "cfo",
    "Excessive stock vs weekly sales":               "coo",
    "Store staffed but no revenue":                  "coo",
    "Empire portfolio: best & worst store":          "ceo",
    "Loan interest heavy vs profit":                 "cfo",
    "Negative interest on idle cash":                "cfo",
    "High browse-only customers":                    "cco",
    "Expansion: under-served districts":             "coo",
    "Machine capacity shortfall":                    "coo",
    "Stores could extend opening hours":             "cco",
    "Quiet hours worth closing":                     "cco",
    "Workstation unstaffed on some weekdays":        "cco",
    "Uneven workstation hours":                      "cco",
}


# ── In-progress-day cache ────────────────────────────────────────────────
# v0.97.1: every analytics endpoint needs to know the in-progress game day so
# it can EXCLUDE that day from per-day reports (the day is always partial —
# the player can still trade between when the HSG was last written and the
# in-game midnight rollover). Reading the HSG on every API request would be
# wasteful (~50–200 ms for full decompression), so we cache by (path, mtime).
# When the player saves the game, mtime changes and we re-read.
_hsg_day_cache: dict = {}   # hsg_path → (mtime, day_int)

# v0.98 auto-refresh watcher: mtime of the freshest save file at the time of the
# last auto-import, so /api/refresh only re-imports when the game writes a NEW
# save.  0.0 on startup so the first poll catches the dashboard up immediately.
_last_refresh_mtime: float = 0.0


def current_hsg_game_day(settings):
    """
    Return the in-progress game day from the freshest .hsg in the save folder,
    or None if there's no HSG configured. Cached by file mtime so repeat
    requests within a save cycle are free.
    """
    if not HSG_AVAILABLE:
        return None
    save_dir = settings.get("save_dir", "").strip()
    if not save_dir or not os.path.isdir(save_dir):
        return None
    hsg_path = pick_latest_hsg(save_dir)
    if not hsg_path:
        return None
    try:
        mtime = os.path.getmtime(hsg_path)
    except OSError:
        return None
    cached = _hsg_day_cache.get(hsg_path)
    if cached and cached[0] == mtime:
        return cached[1]
    try:
        day = extract_player_stats(hsg_path).get("day")
    except Exception as ex:
        import sys as _sys
        print(f"[current_hsg_game_day] {ex}", file=_sys.stderr)
        return None
    if day is not None:
        _hsg_day_cache[hsg_path] = (mtime, day)
    return day


# v0.99: cache the (expensive) cargoInstances wholesale-price read by file mtime,
# exactly like current_hsg_game_day. Several endpoints (yesterday, items_data,
# manufacturing) each re-decompressed the 17 MB save per request, which — on the
# threaded server — was a big chunk of the "tabs are slow" problem. The lock
# keeps the cache consistent when multiple tabs load at once.
_cargo_price_cache: dict = {}   # hsg_path → (mtime, {item_id: price})
_cargo_price_lock = threading.Lock()


def cached_cargo_prices(hsg_path):
    """extract_cargo_prices(hsg_path) memoised by file mtime. Returns {} on error."""
    if not hsg_path:
        return {}
    try:
        mtime = os.path.getmtime(hsg_path)
    except OSError:
        return {}
    with _cargo_price_lock:
        cached = _cargo_price_cache.get(hsg_path)
        if cached and cached[0] == mtime:
            return cached[1]
    try:
        prices = extract_cargo_prices(hsg_path)
    except Exception as ex:
        import sys as _sys
        print(f"[cached_cargo_prices] {ex}", file=_sys.stderr)
        return {}
    with _cargo_price_lock:
        _cargo_price_cache[hsg_path] = (mtime, prices)
    return prices

_server = None


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def last_complete_day(conn, current_hsg_day=None):
    """
    Highest game day for which we have analytics in the DB AND which is
    known to be a complete day (NOT the in-progress day).

    v0.97.1 changes:
      1. If `current_hsg_day` is provided (from the freshest .hsg), cap the
         result to `current_hsg_day - 1`. The reason: when the player exports
         a CSV mid-day the DB contains partial data for the current day,
         which would otherwise skew averages and "yesterday" tiles. The
         in-game midnight rollover is the only point at which a day is
         truly complete.
      2. Source the "is there data" signal from the `transactions` table,
         not `daily_global.total_revenue > 0`. The old condition excluded
         legitimate early-game days that had only deposits / rent / refunds
         and no sales revenue yet — e.g. day 1 of a fresh save where the
         player rented properties but hasn't opened for trading.
    """
    r = conn.execute("SELECT MAX(day) FROM transactions").fetchone()
    last_db = r[0] if r and r[0] else None
    if last_db is None:
        return None
    if current_hsg_day is not None and current_hsg_day > 0:
        cap = current_hsg_day - 1
        if cap < 1:
            # In-game day 1 — no completed day exists yet.
            return None
        return min(last_db, cap)
    return last_db


def get_warnings(conn, settings, last):
    warns = []
    unknown = get_unknown_addresses(settings, conn)
    if unknown:
        warns.append({
            "type": "unknown_address",
            "message": f"Unknown rent addresses — map in Settings: {', '.join(sorted(unknown))}",
            "addresses": unknown
        })
    # v0.97.1: nudge for newly auto-added businesses (or any existing entry)
    # that don't have a Category set. The Category drives bucketing in
    # the CFO / Finance / Customers tabs, so an empty value means the
    # business shows up but with no industry / sub-type classification.
    # Apartments and Closed-type rows don't need a Category.
    missing_cat = []
    for b in settings.get("businesses", []):
        btype = (b.get("type") or "").lower()
        if btype in ("apartment", "residential", "closed"):
            continue
        cat = (b.get("category") or "").strip()
        if not cat:
            missing_cat.append(b.get("name", "?"))
    if missing_cat:
        warns.append({
            "type": "missing_category",
            "message": f"Set a Category on these business(es) in Settings so they bucket correctly: {', '.join(sorted(missing_cat))}",
            "businesses": missing_cat,
        })
    # v0.98: flag missing in-game days inside the imported range. The save keeps
    # only the last ~1,000 transactions, so days skipped between imports roll off
    # permanently. We surface them so the player knows those days are incomplete
    # (averages and shopping suggestions use ONLY days that have data — gaps are
    # skipped, never treated as zero).
    try:
        days = [r[0] for r in conn.execute(
            "SELECT DISTINCT day FROM transactions WHERE day IS NOT NULL ORDER BY day")]
        if days:
            present = set(days)
            missing = [d for d in range(days[0], days[-1] + 1) if d not in present]
            if missing:
                runs, s, p = [], missing[0], missing[0]
                for d in missing[1:]:
                    if d == p + 1:
                        p = d
                    else:
                        runs.append((s, p)); s = p = d
                runs.append((s, p))
                rng = ", ".join(str(a) if a == b else f"{a}–{b}" for a, b in runs)
                warns.append({
                    "type": "data_gap",
                    "message": (f"No data for {len(missing)} in-game day(s) ({rng}). They rolled off "
                                f"the save before being imported — import more often. Averages and "
                                f"shopping suggestions use only the days with data."),
                    "days": missing,
                })
    except Exception:
        pass
    return warns


def biz_lists(settings, last):
    return {
        "retail_stores": get_businesses_by_type(settings, "retail", last),
        "support_units": get_businesses_by_type(settings, "support", last),
        "closed_stores": get_businesses_by_type(settings, "closed", last),
    }


def get_hsg_data(settings):
    """
    Read the most recent .hsg save file and return parsed business analytics.
    Returns None if no save directory is configured or no .hsg file is found.
    """
    if not HSG_AVAILABLE:
        return None
    save_dir = settings.get("save_dir", "").strip()
    if not save_dir or not os.path.isdir(save_dir):
        return None

    # v0.97.1: pick whichever .hsg in the save folder is newest by mtime.
    # All HSG mechanisms (manual save, midnight rotation, 5-min autosaves)
    # produce structurally identical data, so freshest is always correct.
    hsg_path = pick_latest_hsg(save_dir)
    if hsg_path is None:
        return None

    business_names = [
        b["name"]
        for b in settings.get("businesses", [])
        if b.get("type") != "apartment"
    ]

    try:
        return read_hsg_file(hsg_path, business_names)
    except Exception as e:
        print(f"  [HSG] Warning: could not read save file: {e}")
        return None


def load_item_ids():
    """Load custom item ID -> name mappings from BA_item_ids.json."""
    path = os.path.join(TOOL_DIR, "BA_item_ids.json")
    if not os.path.exists(path):
        return {}
    try:
        with open(path, 'r', encoding='utf-8') as f:
            raw = json.load(f)
        # Keys stored as strings; convert to int for use, keep as str for JSON
        return {str(k): v for k, v in raw.items()}
    except Exception as e:
        print(f"  [item_ids] Warning: {e}")
        return {}


def save_item_ids(mappings: dict):
    """Save item ID mappings to BA_item_ids.json."""
    path = os.path.join(TOOL_DIR, "BA_item_ids.json")
    os.makedirs(TOOL_DIR, exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(mappings, f, indent=2)


def load_item_catalog():
    """Load BA_item_catalog.json — authoritative id->{name,category,wholesale}
    for every item (from the game bundle + en.json names; see Data_Dictionary §24).
    Returns {} if missing."""
    path = os.path.join(TOOL_DIR, "BA_item_catalog.json")
    if not os.path.exists(path):
        return {}
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f).get("items", {})
    except Exception as e:
        print(f"  [catalog] Warning: {e}")
        return {}


def merged_item_names():
    """Item-name map used by the Items / Data Lab / Manufacturing views.

    Layered so every ID is pre-named while the player keeps full control:
      catalog defaults (both "<id>" and "s_<id>" forms)
        < DEFAULT_WORKSTATION_NAMES
        < the player's own BA_item_ids.json (always wins).
    Retires most of the Data Lab's manual ID hunting (§24)."""
    out = {}
    for sid, e in load_item_catalog().items():
        nm = e.get("name")
        if nm:
            out[sid] = nm           # bare id (furniture / workstations / materials)
            out["s_" + sid] = nm    # sale-item form
    try:
        from BA_hsg_reader import DEFAULT_WORKSTATION_NAMES
        for k, v in DEFAULT_WORKSTATION_NAMES.items():
            if v:
                out[str(k)] = v
    except Exception:
        pass
    out.update(load_item_ids())     # player overrides win
    return out


def load_city():
    """Load static city/building data from BA_city.json (see Data_Dictionary §25/§26).

    Keys: constants, streets{id->name}, neighborhoods{id->{...}},
    building_types{id->{...}}, building_sizes{id->{sqm,capacities}},
    rivals{guid->name}, buildings{"streetid-number"->{...}}. Empty structure
    if the file is missing.
    """
    path = os.path.join(TOOL_DIR, "BA_city.json")
    empty = {"constants": {}, "streets": {}, "neighborhoods": {}, "building_types": {},
             "building_sizes": {}, "rivals": {}, "buildings": {}}
    if not os.path.exists(path):
        return empty
    try:
        with open(path, 'r', encoding='utf-8') as f:
            doc = json.load(f)
        for k in empty:
            doc.setdefault(k, empty[k])
        return doc
    except Exception as e:
        print(f"  [city] Warning: {e}")
        return empty


def load_recipes():
    """Load static factory recipe data from BA_recipes.json.

    Generated from the game's AssetBundles (see Data_Dictionary.md §23). Returns
    a dict with keys 'items' (str id -> name), 'prices' (str id -> wholesale) and
    'recipes' (str output_id -> {name, output_amount, machine, ingredients[]}).
    Returns empty structure if the file is missing.
    """
    path = os.path.join(TOOL_DIR, "BA_recipes.json")
    if not os.path.exists(path):
        return {"items": {}, "prices": {}, "recipes": {}}
    try:
        with open(path, 'r', encoding='utf-8') as f:
            doc = json.load(f)
        doc.setdefault("items", {})
        doc.setdefault("prices", {})
        doc.setdefault("recipes", {})
        return doc
    except Exception as e:
        print(f"  [recipes] Warning: {e}")
        return {"items": {}, "prices": {}, "recipes": {}}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args): pass

    def _no_cache_headers(self):
        """
        v0.97.1: tell the browser NEVER to cache responses from this server.

        Why this matters: by default browsers cache GET responses aggressively
        (designed for static web pages on slow connections). For a local tool
        whose HTML changes between versions and whose JSON data changes every
        in-game minute, that caching is pure pain — users had to know to do
        Ctrl-F5 after each upgrade or after every "Save & Import". With these
        headers, a regular F5 (or just navigating away and back) always gets
        fresh data.

          Cache-Control: no-store          → never store in disk/memory cache
          Cache-Control: no-cache           → always revalidate before using
          Cache-Control: must-revalidate    → ignore stale entries
          Pragma: no-cache                  → HTTP/1.0 fallback
          Expires: 0                        → ancient cache fallback
        """
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma",        "no-cache")
        self.send_header("Expires",       "0")

    def _serve_photo(self, role, settings):
        """
        v0.97.3: serve a JPG portrait for the Boardroom landing page.

        Routing:
          /api/photo/ceo      → freshest "<saveName> portrait.jpg" in the
                                player's save folder (the in-game character
                                portrait), falling back to
                                cooshee_photos/Mr King.jpg
          /api/photo/cfo      → cooshee_photos/Bobby.jpg
          /api/photo/coo      → cooshee_photos/Kate.jpg
          /api/photo/cio      → cooshee_photos/Matty.jpg
          /api/photo/cco      → cooshee_photos/Berry.jpg
          /api/photo/skyline  → cooshee_photos/Backwindow.jpg

        Returns 404 if no matching file exists (the front-end's <img>
        onerror handler then removes the element and the placeholder
        initial / CSS background shows through).
        """
        import glob as _gl
        role = (role or "").strip().lower()
        PHOTO_MAP = {
            "cfo":     "Bobby.jpg",
            "coo":     "Kate.jpg",
            "cio":     "Matty.jpg",
            "cco":     "Berry.jpg",
            "skyline": "Backwindow.jpg",
            "ceo":     "Mr King.jpg",   # static fallback if save-folder lookup misses
        }

        img_path = None

        # Special handling for CEO: prefer the freshest in-game portrait
        if role == "ceo":
            sv = (settings.get("save_dir") or "").strip()
            if sv and os.path.isdir(sv):
                cands = _gl.glob(os.path.join(sv, "*portrait.jpg"))
                if cands:
                    try:
                        img_path = max(cands, key=os.path.getmtime)
                    except OSError:
                        img_path = None

        # Static cooshee_photos/ fallback for every role
        if img_path is None and role in PHOTO_MAP:
            candidate = os.path.join(TOOL_DIR, "cooshee_photos", PHOTO_MAP[role])
            if os.path.exists(candidate):
                img_path = candidate

        if img_path and os.path.exists(img_path):
            try:
                with open(img_path, "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(body)))
                # Photos can be cached for ~1 minute — they don't change
                # often but a player might swap them; this is much
                # cheaper than re-streaming every page-load.
                self.send_header("Cache-Control", "private, max-age=60")
                self.end_headers()
                self.wfile.write(body)
                return
            except Exception as ex:
                import sys as _sys
                print(f"[/api/photo/{role}] {ex}", file=_sys.stderr)

        self.send_response(404)
        self._no_cache_headers()
        self.end_headers()

    def send_json(self, data, status=200):
        body = json.dumps(data, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type",  "application/json")
        self.send_header("Access-Control-Allow-Origin",  "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", len(body))
        self._no_cache_headers()
        self.end_headers(); self.wfile.write(body)

    def send_html(self, path):
        try:
            with open(path, "rb") as f: body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", len(body))
            self._no_cache_headers()
            self.end_headers(); self.wfile.write(body)
        except FileNotFoundError:
            # Log to console so the user can see what went wrong instead of
            # staring at a silent 404 in the browser.
            import sys as _sys
            print(f"[404] File not found: {path}", file=_sys.stderr)
            print(f"      Make sure BA_dashboard.html is in the same folder as BA_server.py.",
                  file=_sys.stderr)
            self.send_response(404); self.end_headers()

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin",  "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        parsed  = urlparse(self.path)
        path    = parsed.path
        params  = parse_qs(parsed.query)
        p = lambda k, d=None: params.get(k, [d])[0]

        # v0.97.3: photo serving is lightweight — no DB / no HSG read needed.
        # Route it BEFORE the conn/settings/last block so a Boardroom render
        # (which fires 5–6 photo requests) doesn't open six DB connections.
        if path.startswith("/api/photo/"):
            self._serve_photo(path[len("/api/photo/"):], load_settings())
            return

        if path in ("/", "/index.html"):
            self.send_html(os.path.join(TOOL_DIR, "BA_dashboard.html")); return

        conn     = db()
        settings = load_settings()
        # Cap "last complete day" to in-progress-day - 1 so partial-day CSV
        # data never enters analytics. See `last_complete_day()` docstring.
        last     = last_complete_day(conn, current_hsg_game_day(settings))

        if path == "/api/init":
            # v0.97.1: source min_day from `transactions` for the same reason
            # last_complete_day does — early-game days with only deposits/rent
            # and no sales revenue are still legitimate data days.
            first = conn.execute(
                "SELECT MIN(day) FROM transactions"
            ).fetchone()[0]
            warns = get_warnings(conn, settings, last)
            bl    = biz_lists(settings, last)
            conn.close()
            self.send_json({"min_day": first, "max_day": last,
                "empire_name": settings.get("empire_name", "My Empire"),
                "ceo_name": settings.get("ceo_name", ""),
                "save_dir_set": bool(settings.get("save_dir", "").strip()),
                "warnings": warns, **bl})

        elif path == "/api/yesterday":
            prev = (last or 1) - 1

            def day_rows(d):
                return [dict(r) for r in conn.execute("""
                    SELECT business,revenue,wages,rent,marketing,other_expenses,gross_profit
                    FROM daily_summary WHERE day=? ORDER BY business""", (d,)).fetchall()]

            tr = day_rows(last); pr = day_rows(prev)
            def agg(rows):
                return {k: sum(r[k] for r in rows)
                        for k in ('revenue','wages','marketing','rent','gross_profit','other_expenses')}
            ta = agg(tr); pa = agg(pr)

            g   = conn.execute("SELECT * FROM daily_global WHERE day=?", (last,)).fetchone()
            gd  = dict(g) if g else {}
            pg  = conn.execute("SELECT * FROM daily_global WHERE day=?", (prev,)).fetchone()
            pgd = dict(pg) if pg else {}

            ta['total_revenue']   = gd.get('total_revenue',   0)
            ta['total_wages']     = gd.get('total_wages',     0)
            ta['total_marketing'] = gd.get('total_marketing', 0)
            ta['total_rent']      = gd.get('total_rent',      0)
            ta['total_imports']   = gd.get('total_imports',   0)
            ta['total_loans']     = gd.get('total_loans',     0)
            ta['total_other']     = gd.get('total_other',     0)
            ta['closing_balance'] = gd.get('closing_balance')
            ta['net_cashflow']    = gd.get('net_cashflow',    0)
            pa['total_revenue']   = pgd.get('total_revenue',  0)
            pa['total_wages']     = pgd.get('total_wages',    0)
            pa['total_marketing'] = pgd.get('total_marketing',0)
            pa['gross_profit']    = pgd.get('net_cashflow',   0)

            notes = [dict(r) for r in conn.execute("""
                SELECT * FROM daily_notes WHERE day=? AND note_type!='todo'
                ORDER BY created_at DESC""", (last,)).fetchall()]

            # ── Per-store estimated COGS: qty_sold × wholesale_price ─────────
            # Uses daily_item_sales (from HSG orderHistory) × current cargo prices.
            # Prices are today's snapshot so historical accuracy degrades for older
            # days, but for "yesterday" they are accurate enough.
            # We compute COGS for BOTH the displayed day and the previous day so
            # the front-end can show a COGS-adjusted "Est. Gross Profit" KPI with
            # a meaningful day-over-day delta.
            cogs_by_biz      = {}
            cogs_by_biz_prev = {}
            if HSG_AVAILABLE and last:
                _sv = settings.get("save_dir", "").strip()
                if _sv and os.path.isdir(_sv):
                    try:
                        _mp = pick_latest_hsg(_sv)
                        if _mp:
                            _lp = cached_cargo_prices(_mp)
                            _fbp_path = os.path.join(TOOL_DIR, "BA_item_prices.json")
                            _fbp = {}
                            if os.path.exists(_fbp_path):
                                with open(_fbp_path, 'r', encoding='utf-8') as _pf:
                                    _fbp = {int(k): v for k, v in json.load(_pf).get('prices', {}).items()}
                            def _accum_cogs(_day, _target):
                                _sales = conn.execute(
                                    "SELECT business, item_id, qty FROM daily_item_sales WHERE day=?",
                                    (_day,)).fetchall()
                                for _bn, _iid, _qty in _sales:
                                    _pr = _lp.get(_iid) or _fbp.get(_iid, 0)
                                    if _pr and _qty:
                                        _target[_bn] = _target.get(_bn, 0) - (_qty * _pr)
                            _accum_cogs(last, cogs_by_biz)
                            _accum_cogs(prev, cogs_by_biz_prev)
                    except Exception as _ce:
                        import sys as _sys; print(f"[COGS] {_ce}", file=_sys.stderr)

            # ── Outstanding loan balance ─────────────────────────────────────
            # v0.97.3: PRIMARY source is the HSG's `Loans` collection — the
            # exact remaining principal across all active loans, read straight
            # from the save. When the player has paid everything off the list
            # is empty and this is 0. This replaces (and is far more accurate
            # than) the old manual snapshot + roll-forward, which drifted
            # because loan PAYMENTS bundle interest with principal.
            outstanding_loans = None
            loan_source = None
            if HSG_AVAILABLE:
                _svl = settings.get("save_dir", "").strip()
                if _svl and os.path.isdir(_svl):
                    _lhsg = pick_latest_hsg(_svl)
                    if _lhsg:
                        try:
                            from BA_hsg_reader import extract_loans
                            _li = extract_loans(_lhsg)
                            outstanding_loans = _li.get("outstanding", 0.0)
                            loan_source = "hsg"
                        except Exception as _le:
                            import sys as _sys
                            print(f"[loans] {_le}", file=_sys.stderr)

            # Fallback: legacy manual snapshot + roll-forward, used only when the
            # HSG loan read is unavailable (no save dir, unreadable file, etc.).
            if outstanding_loans is None:
                snap_day = settings.get('loan_snapshot_day')
                snap_amt = settings.get('loan_snapshot_amount')
                if snap_day is not None and snap_amt is not None:
                    delta_row = conn.execute("""
                        SELECT COALESCE(SUM(amount), 0) FROM transactions
                        WHERE category IN ('Loan Payout','Loan Payment','Loan Pay Off')
                        AND day > ?""", (snap_day,)).fetchone()
                    delta = delta_row[0] if delta_row else 0
                    outstanding_loans = snap_amt + delta
                    loan_source = "snapshot"

            warns = get_warnings(conn, settings, last)
            bl    = biz_lists(settings, last)
            conn.close()
            self.send_json({"day": last, "prev_day": prev,
                "today": tr, "prev": pr,
                "today_agg": ta, "prev_agg": pa,
                "cogs_by_biz": cogs_by_biz,
                "cogs_by_biz_prev": cogs_by_biz_prev,
                "outstanding_loans": outstanding_loans,
                "loan_source": loan_source,
                "notes": notes, "warnings": warns, **bl})

        elif path == "/api/week":
            if last is None:
                conn.close(); self.send_json({"start":0,"end":0,"last_complete":None,"globals":[],"businesses":[],"notes":[],"warnings":[],"retail_stores":[],"support_units":[],"closed_stores":[]}); return
            start = int(p("start", last - 6))
            end   = min(start + 6, last)
            gl = [dict(r) for r in conn.execute("""
                SELECT day,total_revenue,total_wages,total_rent,total_marketing,
                       total_imports,total_loans,total_other,net_cashflow,closing_balance
                FROM daily_global WHERE day BETWEEN ? AND ?
                ORDER BY day""", (start, end)).fetchall()]
            bz = [dict(r) for r in conn.execute("""
                SELECT day,business,revenue,wages,rent,marketing,other_expenses,gross_profit
                FROM daily_summary WHERE day BETWEEN ? AND ? ORDER BY day,business""",
                (start, end)).fetchall()]
            nt = [dict(r) for r in conn.execute("""
                SELECT id,day,business,note_type,note_text,created_at
                FROM daily_notes WHERE day BETWEEN ? AND ? AND note_type!='todo'
                ORDER BY day""", (start, end)).fetchall()]
            warns = get_warnings(conn, settings, last)
            bl    = biz_lists(settings, last)
            conn.close()
            self.send_json({"start": start, "end": end, "last_complete": last,
                "globals": gl, "businesses": bz, "notes": nt,
                "warnings": warns, **bl})

        elif path == "/api/store":
            if last is None:
                conn.close(); self.send_json({"store": p("name"), "data": [], "last_day": None}); return
            store = p("name")
            days  = int(p("days", 21))
            min_d = max(1, last - days + 1)
            rows  = [dict(r) for r in conn.execute("""
                SELECT day,revenue,wages,rent,marketing,other_expenses,gross_profit
                FROM daily_summary WHERE business=? AND day BETWEEN ? AND ?
                ORDER BY day""", (store, min_d, last)).fetchall()]

            # ── Per-day estimated COGS (Cost of Goods Sold) for this store ───
            # Same approach as the CFO tab's cogs_by_biz: qty_sold × wholesale
            # price for each item sold per day.  Stored on each row as a
            # NEGATIVE float so it adds straight into gross_profit.
            cogs_by_day = {}
            if HSG_AVAILABLE:
                _sv = settings.get("save_dir", "").strip()
                if _sv and os.path.isdir(_sv):
                    try:
                        _mp = pick_latest_hsg(_sv)
                        if _mp:
                            _lp = cached_cargo_prices(_mp)
                            _fbp_path = os.path.join(TOOL_DIR, "BA_item_prices.json")
                            _fbp = {}
                            if os.path.exists(_fbp_path):
                                with open(_fbp_path, 'r', encoding='utf-8') as _pf:
                                    _fbp = {int(k): v for k, v in json.load(_pf).get('prices', {}).items()}
                            _sales = conn.execute(
                                "SELECT day, item_id, qty FROM daily_item_sales "
                                "WHERE business=? AND day BETWEEN ? AND ?",
                                (store, min_d, last)).fetchall()
                            for _d, _iid, _qty in _sales:
                                _pr = _lp.get(_iid) or _fbp.get(_iid, 0)
                                if _pr and _qty:
                                    cogs_by_day[_d] = cogs_by_day.get(_d, 0) - (_qty * _pr)
                    except Exception as _ce:
                        import sys as _sys; print(f"[COGS /api/store] {_ce}", file=_sys.stderr)

            # Attach cogs to each row and produce an adjusted gross_profit that
            # includes resource costs (cogs is already negative so we add it).
            for r in rows:
                _c = round(cogs_by_day.get(r['day'], 0), 2)
                r['cogs'] = _c
                r['gross_profit_with_cogs'] = round((r['gross_profit'] or 0) + _c, 2)

            conn.close()
            self.send_json({"store": store, "data": rows, "last_day": last})

        elif path == "/api/settings":
            conn.close(); self.send_json(load_settings())

        elif path == "/api/todos":
            rows = [dict(r) for r in conn.execute("""
                SELECT id,day,business,note_text,todo_done,todo_game_time,todo_repeat,created_at
                FROM daily_notes WHERE note_type='todo'
                ORDER BY todo_done,day,todo_game_time""").fetchall()]
            conn.close(); self.send_json(rows)

        elif path == "/api/notes/recent":
            rows = [dict(r) for r in conn.execute("""
                SELECT id,day,business,note_type,note_text,created_at
                FROM daily_notes WHERE note_type!='todo' AND day<=?
                ORDER BY day DESC,created_at DESC LIMIT 30""", (last,)).fetchall()]
            conn.close(); self.send_json(rows)

        elif path == "/api/schedule":
            # Returns the most recent schedule snapshot from the database.
            rows = [dict(r) for r in conn.execute("""
                SELECT business, dow, is_open, open_hour, close_hour,
                       item_id, workstation_name, station_count, total_hours,
                       captured_day
                FROM schedule_snapshots
                WHERE captured_day = (
                    SELECT MAX(captured_day) FROM schedule_snapshots
                )
                ORDER BY business, dow, workstation_name""").fetchall()]
            conn.close()
            # Apply custom name overrides from BA_item_ids.json
            custom = load_item_ids()
            for row in rows:
                if row.get('item_id') and str(row['item_id']) in custom:
                    row['workstation_name'] = custom[str(row['item_id'])]
            self.send_json({"rows": rows})

        elif path == "/api/datalab":
            # Returns layout items + item sales for the Data Lab tab.
            conn.close()
            settings = load_settings()
            save_dir = settings.get("save_dir", "").strip()
            if not save_dir or not os.path.isdir(save_dir):
                self.send_json({"error": "save_dir not configured",
                                "layout_items": {}, "item_sales": {}})
            else:
                hsg_path = pick_latest_hsg(save_dir)
                if not hsg_path:
                    self.send_json({"error": "no .hsg file found",
                                    "layout_items": {}, "item_sales": {}})
                else:
                    biz_names = [b["name"] for b in settings.get("businesses", [])
                                 if b.get("type") != "apartment"]
                    # Get DB day range so item sales match the import window
                    try:
                        import sqlite3 as _sq
                        _c = _sq.connect(DB_PATH)
                        _row = _c.execute(
                            "SELECT MIN(day) FROM daily_global WHERE total_revenue>0"
                        ).fetchone()
                        _c.close()
                        _db_min = _row[0] if _row and _row[0] else None
                    except Exception:
                        _db_min = None
                    # Allow settings to override the sales cutoff day
                    # (useful when address changes cause mis-attribution in early days)
                    _settings_cutoff = load_settings().get("sales_cutoff_day")
                    _min_day = _settings_cutoff if _settings_cutoff else _db_min
                    result = read_hsg_layout_items(hsg_path, biz_names, min_day=_min_day)
                    self.send_json(result)

        elif path == "/api/items_data":
            # Returns per-day item sales for the Items Data tab
            # Query params: days=7 (reference window), store=name (optional filter)
            ref_days = int(p("days", 7))
            store_filter = p("store", None)
            end_day = last
            start_day = max(1, end_day - ref_days + 1) if end_day else 1

            query = """
                SELECT day, business, item_id, qty, revenue
                FROM daily_item_sales
                WHERE day BETWEEN ? AND ?"""
            args = [start_day, end_day]
            if store_filter:
                query += " AND business=?"
                args.append(store_filter)
            query += " ORDER BY day, business, item_id"
            rows = [dict(r) for r in conn.execute(query, args).fetchall()]

            # Also load item mappings for names (catalog-backed: every item
            # pre-named, player overrides win — v0.99)
            custom = merged_item_names()

            # ── Confirmed item → in-game importer mapping ──────────────────────────
            # Source of truth: live purchase order contracts (Day 61, qty-matched).
            # Manufacturer class names (FruitAndVeggieImporters etc.) are INTERNAL
            # and do NOT correspond to the in-game importers the player buys from.
            _ITEM_TO_IMPORTER = {
                # ── Bluestone Imports ────────────────────────────────────────
                3:   'Bluestone Imports',     # Soda Can
                13:  'Bluestone Imports',     # Paper Bag
                20:  'Bluestone Imports',     # Gift (Expensive)
                42:  'Bluestone Imports',     # Jewelry (Cheap)
                47:  'Bluestone Imports',     # Gift (Cheap)
                274: 'Bluestone Imports',     # Noize Boss Earbuds
                275: 'Bluestone Imports',     # Rhythm By Tre Headphones
                315: 'Bluestone Imports',     # Novel
                316: 'Bluestone Imports',     # Umbrella
                317: 'Bluestone Imports',     # Motivational Book
                318: 'Bluestone Imports',     # Technical Manual
                319: 'Bluestone Imports',     # Picture Book
                320: 'Bluestone Imports',     # Limited Edition Book
                565: 'Bluestone Imports',     # Youth Novel
                # ── Seaside Internationals ───────────────────────────────────
                105: 'Seaside Internationals', # Flower (Cheap)
                106: 'Seaside Internationals', # Flower (Expensive)
                177: 'Seaside Internationals', # Bag of Apples
                178: 'Seaside Internationals', # Bag of Oranges
                179: 'Seaside Internationals', # Bag of Bananas
                180: 'Seaside Internationals', # Bag of Grapes
                181: 'Seaside Internationals', # Bag of Strawberries
                182: 'Seaside Internationals', # Bag of Lemons
                246: 'Seaside Internationals', # Hair Care Product
                # ── JetCargo Imports ─────────────────────────────────────────
                2:   'JetCargo Imports',      # Hot Dog
                6:   'JetCargo Imports',      # Pizza
                19:  'JetCargo Imports',      # Burger
                22:  'JetCargo Imports',      # French Fries
                54:  'JetCargo Imports',      # Salad
                256: 'JetCargo Imports',      # Ice Cream
                276: 'JetCargo Imports',      # Chicken Kabob Skewer
                44:  'JetCargo Imports',      # Cup of Tea
                45:  'JetCargo Imports',      # Cup of Coffee
                120: 'JetCargo Imports',      # Energy Drink
                138: 'JetCargo Imports',      # Soda Can (alt)
                620: 'JetCargo Imports',      # Unknown (620)
                621: 'JetCargo Imports',      # Unknown (621)
                # ── United Ocean Import ──────────────────────────────────────
                49:  'United Ocean Import',   # Clothing (Classic Cheap Male)
                61:  'United Ocean Import',   # Clothing (Classic Cheap Female)
                63:  'United Ocean Import',   # Clothing (Modern Cheap Male)
                65:  'United Ocean Import',   # Clothing (Modern Cheap Female)
                62:  'United Ocean Import',   # Whiskey
                64:  'United Ocean Import',   # Vodka
                221: 'United Ocean Import',   # Wine
                222: 'United Ocean Import',   # Vodka Bottle
                223: 'United Ocean Import',   # Rum
                224: 'United Ocean Import',   # Beer
                422: 'United Ocean Import',   # Beer Can
                615: 'United Ocean Import',   # Sunglasses
            }

            # ── Live wholesale prices from HSG cargoInstances ────────────────
            # Each cargo batch stored in the player's locations contains
            # pricePerUnit — what was actually paid wholesale for that delivery.
            # This is the most accurate and up-to-date source.
            # Falls back to BA_item_prices.json for items currently out of stock.
            importer_prices = {}  # item_id -> {importer_name: price or None}
            _live_prices = {}
            if HSG_AVAILABLE:
                _settings2 = load_settings()
                _save_dir2 = _settings2.get("save_dir", "").strip()
                if _save_dir2 and os.path.isdir(_save_dir2):
                    try:
                        # v0.97.1: pick the freshest .hsg by mtime. All save
                        # mechanisms produce structurally identical data.
                        _hsg2 = pick_latest_hsg(_save_dir2)
                        if _hsg2:
                            _live_prices = cached_cargo_prices(_hsg2)
                    except Exception as _ep:
                        import sys; print(f"[cargo price error] {_ep}", file=sys.stderr)

            # BA_item_prices.json is the fallback for items not currently in stock.
            _prices_path = os.path.join(TOOL_DIR, "BA_item_prices.json")
            _fallback_prices = {}
            if os.path.exists(_prices_path):
                try:
                    with open(_prices_path, 'r', encoding='utf-8') as _pf:
                        _fallback_prices = {int(k): v for k, v in json.load(_pf).get('prices', {}).items()}
                except Exception as _pe:
                    import sys; print(f"[price fallback error] {_pe}", file=sys.stderr)

            # Build importer_prices: live price preferred; fallback if out of stock.
            for iid, imp_name in _ITEM_TO_IMPORTER.items():
                price = _live_prices.get(iid) or _fallback_prices.get(iid)
                importer_prices.setdefault(iid, {})[imp_name] = price

            # Load importer friendly names
            imp_names = {}
            imp_names_path = os.path.join(TOOL_DIR, "BA_importer_names.json")
            if os.path.exists(imp_names_path):
                try:
                    with open(imp_names_path, 'r', encoding='utf-8') as _f:
                        imp_names = json.load(_f)
                except Exception:
                    pass

            conn.close()
            bl = biz_lists(settings, last)
            # v0.99: service/fee pseudo-items (type==4 in the game data: Lawyer Fee,
            # Cover Charge, Cinema Ticket, hair fees…) are sold but never stocked,
            # so the front-end auto-excludes them from purchase/delivery suggestions
            # (a redirect rule still overrides, e.g. hair fees → Hair Care Product).
            service_ids = [int(k) for k, v in load_item_catalog().items()
                           if v.get("category") == "service"]
            self.send_json({
                "rows": rows,
                "start_day": start_day,
                "end_day": end_day,
                "item_names": custom,
                "importer_prices": {str(k): v for k, v in importer_prices.items()},
                "importer_names": imp_names,
                "service_ids": service_ids,
                **bl
            })

        elif path == "/api/manufacturing":
            # COO Manufacturing tab. Turns weekly sales of items the player has
            # flagged "manufacture" into a weekly production plan and the raw
            # ingredient order needed to support it.
            #
            # Consumption math is IDENTICAL to the Items tab shopping list:
            # retail stores only, lost-sales correction (days < 15% of the best
            # day are replaced with the best day), then +15% contingency. The
            # bill of materials is exploded RECURSIVELY through items that are
            # themselves flagged "manufacture" (multi-tier BOM, e.g. Pizza→Tomato
            # →TomatoSeeds); recursion stops at "buy" items, which become the
            # purchased ingredient lines. See Data_Dictionary.md §23.
            import math
            from collections import defaultdict, deque

            ref_days = int(p("days", 7))
            end_day = last
            start_day = max(1, end_day - ref_days + 1) if end_day else 1

            rec_doc = load_recipes()
            recipes = rec_doc.get("recipes", {})          # str(out_id) -> {...}
            rec_item_names = rec_doc.get("items", {})      # str(id) -> name
            rec_prices = rec_doc.get("prices", {})         # str(id) -> wholesale

            rules = {}
            _rpath = os.path.join(TOOL_DIR, "BA_item_rules.json")
            if os.path.exists(_rpath):
                try:
                    with open(_rpath, 'r', encoding='utf-8') as _rf:
                        rules = json.load(_rf)
                except Exception:
                    rules = {}

            item_names = merged_item_names()  # catalog-backed: 's_<id>' and '<id>'

            def disp(i):
                return (item_names.get('s_' + str(i)) or item_names.get(str(i))
                        or rec_item_names.get(str(i)) or f"#{i}")

            # name -> id (lowercased) so redirect_to (a name) can be resolved
            name2id = {}
            for k, v in item_names.items():
                if k.startswith('s_'):
                    name2id[str(v).lower()] = int(k[2:])
            for k, v in rec_item_names.items():
                name2id.setdefault(str(v).lower(), int(k))

            ignored = {int(rk[2:]) for rk, rule in rules.items()
                       if rk.startswith('s_') and rule.get('ignore')}
            redirect = {}
            for rk, rule in rules.items():
                if not rk.startswith('s_') or rule.get('ignore'):
                    continue
                rt = rule.get('redirect_to')
                if rt:
                    sid = int(rk[2:]); tid = name2id.get(str(rt).lower())
                    if tid and tid != sid:
                        redirect[sid] = tid

            retail = set(biz_lists(settings, last).get("retail_stores", []))
            sales = conn.execute(
                "SELECT day, business, item_id, qty FROM daily_item_sales "
                "WHERE day BETWEEN ? AND ?", (start_day, end_day)).fetchall()
            # all-time list of (business, item_id) so the "Products you
            # manufacture" picker can show every craftable product you've EVER
            # sold — not just ones sold in the 7-day window (a low/seasonal
            # seller like Clothing (Classic Expensive Male) would otherwise
            # vanish from the list and you couldn't tick it).
            ever = conn.execute(
                "SELECT DISTINCT business, item_id FROM daily_item_sales").fetchall()
            conn.close()

            by_day = defaultdict(dict)  # target item id -> {day: qty}
            for day, biz, iid, qty in sales:
                if biz not in retail or iid in ignored:
                    continue
                tid = redirect.get(iid, iid)
                by_day[tid][day] = by_day[tid].get(day, 0) + (qty or 0)

            ever_sold = set()  # target item ids ever sold in a retail store
            for biz, iid in ever:
                if biz in retail and iid not in ignored:
                    ever_sold.add(redirect.get(iid, iid))

            def weekly_qty(tid):
                dm = by_day.get(tid)
                if not dm:
                    return 0
                best = max(dm.values()); thr = best * 0.15
                corrected = sum(best if q < thr else q for q in dm.values())
                return math.ceil(corrected * 1.15)

            # items flagged manufacture that actually have a recipe
            make, flagged_no_recipe = set(), []
            for rk, rule in rules.items():
                if rk.startswith('s_') and rule.get('manufacture'):
                    iid = int(rk[2:])
                    if str(iid) in recipes:
                        make.add(iid)
                    else:
                        flagged_no_recipe.append({"id": iid, "name": disp(iid)})

            # topological order: a consumer is processed before the make-items it
            # consumes, so each item's total demand is final before we batch it.
            children = {m: set() for m in make}
            indeg = {m: 0 for m in make}
            for m in make:
                for ing in recipes[str(m)]["ingredients"]:
                    c = ing["item"]
                    if c in make:
                        children[m].add(c)
            for m in make:
                for c in children[m]:
                    indeg[c] += 1
            q = deque([m for m in make if indeg[m] == 0])
            order = []
            while q:
                n = q.popleft(); order.append(n)
                for c in children[n]:
                    indeg[c] -= 1
                    if indeg[c] == 0:
                        q.append(c)
            order += [m for m in make if m not in order]  # cycle guard

            sold_weekly = {m: weekly_qty(m) for m in make}
            total_demand = defaultdict(int)
            for m in make:
                if sold_weekly[m]:
                    total_demand[m] += sold_weekly[m]

            raw_needs = defaultdict(int)
            production = {}
            for m in order:
                dem = total_demand.get(m, 0)
                if dem <= 0:
                    continue
                out_amt = recipes[str(m)].get("output_amount") or 1
                batches = math.ceil(dem / out_amt)
                production[m] = {"batches": batches, "produced": batches * out_amt,
                                 "demand": dem}
                for ing in recipes[str(m)]["ingredients"]:
                    need = batches * ing["amount"]
                    if ing["item"] in make:
                        total_demand[ing["item"]] += need
                    else:
                        raw_needs[ing["item"]] += need

            # ── ingredient prices: live cargo > static bundle > json fallback ──
            live_prices = {}
            if HSG_AVAILABLE:
                _sv = settings.get("save_dir", "").strip()
                if _sv and os.path.isdir(_sv):
                    try:
                        _hp = pick_latest_hsg(_sv)
                        if _hp:
                            live_prices = cached_cargo_prices(_hp)
                    except Exception as _ep:
                        import sys as _sys; print(f"[mfg cargo price] {_ep}", file=_sys.stderr)
            _fbp = {}
            _fbp_path = os.path.join(TOOL_DIR, "BA_item_prices.json")
            if os.path.exists(_fbp_path):
                try:
                    with open(_fbp_path, 'r', encoding='utf-8') as _pf:
                        _fbp = {int(k): v for k, v in json.load(_pf).get('prices', {}).items()}
                except Exception:
                    _fbp = {}

            def price_of(i):
                return live_prices.get(i) or rec_prices.get(str(i)) or _fbp.get(i)

            ingredients = []
            for iid, qty in raw_needs.items():
                pr = price_of(iid)
                ingredients.append({
                    "id": iid, "name": disp(iid), "qty": qty,
                    "unit_price": pr,
                    "est_cost": (qty * pr) if pr else None,
                })
            ingredients.sort(key=lambda x: (x["est_cost"] or 0), reverse=True)
            ingredient_total = sum(x["est_cost"] or 0 for x in ingredients)

            # ── capacity. Each recipe's rate_per_hour is the Max Production Rate
            # at 100% employee skill (in-game help, Data_Dict §27).
            #
            # v1.0: a recipe needs a SET of real machines running together — its
            # production line (recipe["machines"], from machineVisuals; e.g.
            # Clothing = Laser Cutting + Industrial Sewing + Consumer Goods
            # Assembly). Producing X units takes H = X/rate hours, during which
            # EVERY machine in the line is occupied H hours. So each machine
            # TYPE's load = the sum of H across every made recipe that uses it
            # (machines are shared across recipes by running them sequentially).
            #
            # The player declares their factory's operating hours/day and how
            # many of each machine type they own. For each type:
            #   required_hours_day = (Σ line-hours / operating_days)
            #   machines_needed    = ceil(required_hours_day / operating_hours_day)
            # and we flag a shortfall when owned < needed. See Data_Dict §28.
            DOW = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
            mfg_cfg = (settings.get("manufacturing") or {})
            op_sched = mfg_cfg.get("operating_schedule")
            if op_sched:
                _hrs_list = [float(op_sched.get(d, 0) or 0) for d in DOW]
            else:
                _hrs_list = [float(mfg_cfg.get("operating_hours_per_day", 24) or 0)] * 7
            op_days = sum(1 for h in _hrs_list if h > 0) or 7
            # tightest operating day governs whether steady daily demand fits
            _op_hrs = [h for h in _hrs_list if h > 0]
            op_hours_day = min(_op_hrs) if _op_hrs else 24.0
            machine_counts = {k: int(v) for k, v in (mfg_cfg.get("machine_counts") or {}).items()
                              if str(v).strip() not in ("", "None")}

            machine_week_hours = defaultdict(float)  # machine type -> Σ line-hours/week
            machine_users = defaultdict(int)         # machine type -> #recipes using it
            plan = []
            for m in order:
                if m not in production:
                    continue
                pr = production[m]
                rec = recipes[str(m)]
                rate = rec.get("rate_per_hour")
                hrs_week = (pr["produced"] / rate) if rate else None   # exact line-hours
                mh = math.ceil(hrs_week) if hrs_week is not None else None
                mach_list = rec.get("machines") or ([rec["machine"]] if rec.get("machine") else [])
                if hrs_week:
                    for mt in mach_list:
                        machine_week_hours[mt] += hrs_week
                        machine_users[mt] += 1
                plan.append({
                    "id": m, "name": disp(m),
                    "sold_weekly": sold_weekly.get(m, 0),
                    "required_production": pr["produced"],
                    "produced_per_day": math.ceil(pr["produced"] / op_days),
                    "demand": pr["demand"],
                    "output_amount": rec.get("output_amount"),
                    "batches": pr["batches"],
                    "machines": mach_list,
                    "rate_per_hour": rate,
                    "machine_hours_week": mh,
                    "machine_hours_day": round(hrs_week / op_days, 1) if hrs_week else None,
                    "intermediate": sold_weekly.get(m, 0) == 0,
                })

            # ── per machine TYPE capacity ──
            capacity = []
            for mt, week_h in machine_week_hours.items():
                req_day = week_h / op_days
                owned = machine_counts.get(mt)          # None = not configured
                needed = math.ceil(req_day / op_hours_day) if op_hours_day > 0 else None
                capacity.append({
                    "machine": mt,
                    "used_by": machine_users.get(mt, 0),
                    "required_hours_week": round(week_h, 1),
                    "required_hours_day": round(req_day, 1),
                    "machines_needed": needed,
                    "owned": owned,
                    "available_hours_day": round(owned * op_hours_day, 1) if owned is not None else None,
                    "short": (owned is not None and needed is not None and owned < needed),
                })
            capacity.sort(key=lambda c: (not c["short"], -c["required_hours_day"]))

            all_machine_types = rec_doc.get("machine_types") or sorted(
                {mt for r in recipes.values() for mt in (r.get("machines") or [])})
            machine_types_in_play = sorted(machine_week_hours.keys())

            # candidates = products the player has EVER sold that have a factory
            # recipe (so the tab can render Make/Buy toggles even for low/seasonal
            # sellers not sold this window). Flagged-make items are always shown.
            recipe_out_ids = {int(k) for k in recipes.keys()}
            cand_ids = {tid for tid in ever_sold if tid in recipe_out_ids} | set(make)
            candidates = sorted(
                ({"id": tid, "name": disp(tid),
                  "sold_weekly": weekly_qty(tid), "make": tid in make}
                 for tid in cand_ids),
                key=lambda c: (-c["sold_weekly"], c["name"].lower()))

            self.send_json({
                "start_day": start_day, "end_day": end_day, "ref_days": ref_days,
                "plan": plan,
                "capacity": capacity,
                "all_machine_types": all_machine_types,
                "machine_types_in_play": machine_types_in_play,
                "machine_counts": machine_counts,
                "operating_hours_per_day": mfg_cfg.get("operating_hours_per_day", 24),
                "operating_schedule": op_sched,
                "operating_days": op_days,
                "configured": bool(machine_counts),
                "ingredients": ingredients,
                "ingredient_total": ingredient_total,
                "candidates": candidates,
                "flagged_no_recipe": flagged_no_recipe,
                "make_count": len(make),
            })

        elif path == "/api/consultant":
            rows = [dict(r) for r in conn.execute("""
                SELECT id, trigger_name, message, context, game_day, business, is_read, created_at
                FROM consultant_alerts
                ORDER BY is_read ASC, created_at DESC""").fetchall()]
            # Attribute each alert to the board member who owns it (Insight &
            # Alerts is filtered per member). Routing confirmed with Robert
            # 2026-06-17. Unknown triggers default to the CFO.
            for r in rows:
                r["board_member"] = ALERT_OWNER.get(r["trigger_name"], "cfo")
            conn.close(); self.send_json(rows)

        elif path == "/api/item_rules":
            conn.close()
            path2 = os.path.join(TOOL_DIR, "BA_item_rules.json")
            if os.path.exists(path2):
                with open(path2, 'r', encoding='utf-8') as f:
                    self.send_json(json.load(f))
            else:
                self.send_json({})

        elif path == "/api/importer_names":
            conn.close()
            path2 = os.path.join(TOOL_DIR, "BA_importer_names.json")
            if os.path.exists(path2):
                with open(path2, 'r', encoding='utf-8') as f:
                    self.send_json(json.load(f))
            else:
                self.send_json({})

        elif path == "/api/item_ids":
            conn.close()
            # v0.99: item ID -> name now includes the full game catalog as a
            # fallback (every item pre-named), with workstation defaults and the
            # player's own mappings layered on top. See merged_item_names().
            self.send_json(merged_item_names())

        elif path == "/api/hsg":
            conn.close()
            hsg = get_hsg_data(settings)
            if hsg is None:
                self.send_json({
                    "error": "no_save_dir",
                    "message": "Save game folder not configured. Add it in Settings → Save Game Folder."
                }, 404)
                return
            day_param = p("day")
            if day_param:
                try:
                    day_int = int(day_param)
                    self.send_json({
                        "game_day": hsg["day"],
                        "day": day_int,
                        "businesses": get_day_summary(hsg, day_int)
                    })
                    return
                except ValueError:
                    pass
            self.send_json(hsg)

        elif path == "/api/address_map":
            conn.close()
            addr_path = os.path.join(TOOL_DIR, "BA_address_map.json")
            # Seed with known confirmed address IDs (from Recover_Midnight.hsg analysis)
            default_map = {
                "9776":  "NPC Pool",
                "92954": "Cooshie NewLook",
            }
            if not os.path.exists(addr_path):
                with open(addr_path, 'w', encoding='utf-8') as f:
                    json.dump(default_map, f, indent=2)
                self.send_json(default_map)
            else:
                with open(addr_path, 'r', encoding='utf-8') as f:
                    self.send_json(json.load(f))

        elif path == "/api/team":
            conn.close()
            sv_dir = settings.get("save_dir", "").strip()
            if not sv_dir or not os.path.isdir(sv_dir):
                self.send_json({"employees": [], "error": "save_dir_not_set"})
                return
            hp = pick_latest_hsg(sv_dir)
            if not hp:
                self.send_json({"employees": [], "error": "no_hsg_found"})
                return
            try:
                from BA_hsg_reader import extract_employees
                from BA_settings import get_businesses_by_type
                # Include ALL businesses (active + closed) so employees of
                # recently-closed or transitioning stores are still located.
                # Pass closed names separately so resolution prefers active stores.
                biz_names    = [b["name"] for b in settings.get("businesses", [])]
                closed_names = get_businesses_by_type(settings, "closed")
                emps = extract_employees(hp, biz_names, closed_store_names=closed_names)
                # store field is set by extract_employees via schedule-GUID method
                self.send_json({"employees": emps})
            except Exception as ex:
                import sys as _sys
                print(f"[/api/team error] {ex}", file=_sys.stderr)
                self.send_json({"employees": [], "error": str(ex)})

        elif path == "/api/purchase_orders":
            conn.close()
            sv_dir = settings.get("save_dir", "").strip()
            if not sv_dir or not os.path.isdir(sv_dir):
                self.send_json({"contracts": [], "error": "save_dir_not_set"})
                return
            hp = pick_latest_hsg(sv_dir)
            if not hp:
                self.send_json({"contracts": [], "error": "no_hsg_found"})
                return
            try:
                from BA_hsg_reader import extract_purchase_orders
                contracts = extract_purchase_orders(hp)
                self.send_json({"contracts": contracts})
            except Exception as ex:
                self.send_json({"contracts": [], "error": str(ex)})

        elif path == "/api/refresh":
            # v0.98 auto-refresh poll for the dashboard's background watcher.
            # Re-imports ONLY when the freshest save file is newer than our last
            # import AND has been stable for >=3 s (so we never read a half-written
            # save). Returns fast with imported=false when nothing changed, so the
            # dashboard can poll it cheaply every few seconds.
            conn.close()
            global _last_refresh_mtime
            sv_dir = settings.get("save_dir", "").strip()
            if not sv_dir or not os.path.isdir(sv_dir):
                self.send_json({"imported": False}); return
            mp = pick_latest_hsg(sv_dir)
            if not mp:
                self.send_json({"imported": False}); return
            import time as _time
            try:
                mtime = os.path.getmtime(mp)
            except OSError:
                self.send_json({"imported": False}); return
            if mtime <= _last_refresh_mtime or (_time.time() - mtime) < 3.0:
                self.send_json({"imported": False}); return
            try:
                rows, msg = do_import()
                _last_refresh_mtime = mtime
                self.send_json({"imported": True, "rows_new": rows, "message": msg})
            except Exception as ex:
                import sys as _sys; print(f"[/api/refresh] {ex}", file=_sys.stderr)
                self.send_json({"imported": False, "error": str(ex)})

        elif path == "/api/check_save":
            # v0.98: detect-only — is there a save newer than our last import?
            # Does NOT import.  Powers the launch prompt and the "Ask" watch
            # mode so the tool NEVER silently imports on launch (e.g. right
            # after a backup reload, which would corrupt the timeline).
            conn.close()
            resp = {"newer": False, "mtime": 0.0}
            sv_dir = settings.get("save_dir", "").strip()
            if sv_dir and os.path.isdir(sv_dir):
                mp = pick_latest_hsg(sv_dir)
                if mp:
                    try:
                        import time as _t
                        mt = os.path.getmtime(mp)
                        resp["mtime"] = mt
                        # _last_refresh_mtime is module-global (declared in the
                        # /api/refresh branch, so it is global for all of do_GET).
                        if mt > _last_refresh_mtime and (_t.time() - mt) >= 3.0:
                            resp["newer"] = True
                    except OSError:
                        pass
            self.send_json(resp)

        elif path == "/api/backups":
            # v0.98: list DB snapshots in Backups/ for the Settings restore picker.
            conn.close()
            import glob as _g, datetime as _dt
            bdir = os.path.join(TOOL_DIR, "Backups")
            items = []
            if os.path.isdir(bdir):
                for f in _g.glob(os.path.join(bdir, "*.db")):
                    try:
                        st = os.stat(f); base = os.path.basename(f)
                        day = None
                        if base.startswith("BA_data_day"):
                            try: day = int(base[len("BA_data_day"):-3])
                            except ValueError: day = None
                        items.append({"file": base, "day": day,
                                      "size_kb": round(st.st_size / 1024),
                                      "saved": _dt.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")})
                    except OSError:
                        pass
            items.sort(key=lambda x: x["saved"], reverse=True)
            self.send_json({"backups": items})

        elif path == "/api/player_stats":
            # Lightweight read of the player's top-of-file stats (Money, NetWorth, etc.).
            # Surfaces NetWorth / Money KPIs on the CFO tab and daysPerYear for age math.
            conn.close()
            sv_dir = settings.get("save_dir", "").strip()
            if not sv_dir or not os.path.isdir(sv_dir):
                self.send_json({"error": "save_dir_not_set"}); return
            mp = pick_latest_hsg(sv_dir)
            if not mp:
                self.send_json({"error": "no_hsg_found"}); return
            try:
                self.send_json(extract_player_stats(mp))
            except Exception as ex:
                import sys as _sys; print(f"[/api/player_stats] {ex}", file=_sys.stderr)
                self.send_json({"error": str(ex)})

        elif path == "/api/properties":
            # Returns every city building from BuildingRegistrations as a
            # competitor/market-intelligence list: category (from
            # businessTypeName), occupant business name, capacity, traffic,
            # satisfaction, district (where the game encodes it) and whether the
            # building is one of YOURS.
            #
            # Owner NOTE: the building/business owner GUIDs are rival ids and the
            # save does NOT store rival display names (they're game assets), so
            # we don't try to resolve them to names.  Instead we tag each distinct
            # rival owner with a stable group label ("Rival A", "Rival B", …) so
            # the user can still group/filter competitors by who owns them.
            conn.close()
            sv_dir = settings.get("save_dir", "").strip()
            if not sv_dir or not os.path.isdir(sv_dir):
                self.send_json({"buildings": [], "error": "save_dir_not_set"}); return
            mp = pick_latest_hsg(sv_dir)
            if not mp:
                self.send_json({"buildings": [], "error": "no_hsg_found"}); return
            try:
                from BA_hsg_reader import extract_buildings
                buildings = extract_buildings(mp)

                # Mark the player's own properties.  A building is "yours" when
                # its occupant name matches one of your ACTIVE configured
                # businesses.  RentPerDay is deliberately NOT used: it stays
                # non-zero on apartments and on closed/terminated leases, so it
                # would wrongly flag those as yours.
                #
                # The save does NOT store a usable street name per building (the
                # street can't be derived — see extract_buildings), so for your
                # own buildings we inject the real address straight from settings
                # (where you entered it).  NPC buildings keep the house number.
                my_names = {}
                my_addr  = {}
                for biz in settings.get("businesses", []):
                    if biz.get("closed_day"):          # skip closed / terminated
                        continue
                    nm = (biz.get("name") or "").strip().lower()
                    if not nm:
                        continue
                    my_names[nm] = True
                    # pick the currently-active address (to_day empty), else latest
                    addrs = [a for a in biz.get("addresses", []) if a.get("address")]
                    if addrs:
                        act = [a for a in addrs if not a.get("to_day")]
                        pick = max(act or addrs, key=lambda a: a.get("from_day") or 0)
                        my_addr[nm] = pick.get("address")

                # ── v0.99: enrich from the static city bundle (BA_city.json) ──
                # Join each HSG building to its bundle record by (street_id,
                # street_number) to fill the data the SAVE can't give us: real
                # street name / district / floor size / capacity, and the
                # asking rent + deposit + purchase price (formula, Data_Dict §26).
                city   = load_city()
                c_b    = city.get("buildings", {})
                c_riv  = city.get("rivals", {})
                c_st   = city.get("streets", {})
                c_nbh  = city.get("neighborhoods", {})
                c_typ  = city.get("building_types", {})
                c_sz   = city.get("building_sizes", {})
                BASE   = city.get("constants", {}).get("base_price_per_sqm", 0)
                RMPS   = city.get("constants", {}).get("rent_mult_per_sqm", 0)

                # Owner labels: the 4 bundle rivals get real names; the other ~15
                # building owners are abstract real-estate "landlords" with no name
                # anywhere in the game data (confirmed: not in any bundle, the save,
                # or characterData), so they get a stable "Landlord N" tag.
                _ll_n = {}
                for b in buildings:
                    g = (b.get("building_owner_id") or "").strip()
                    if g and g not in c_riv and g not in _ll_n:
                        _ll_n[g] = f"Landlord {len(_ll_n) + 1}"

                def _capacity(size_id, btype, ver):
                    caps = (c_sz.get(str(size_id), {}) or {}).get("capacities", {})
                    by_ver = caps.get(str(btype)) or {}
                    if not by_ver:
                        return None
                    return by_ver.get(str(ver)) or by_ver.get("0") or next(iter(by_ver.values()))

                import re as _re
                # Commercial shells (bundle building_type): Retail/Office/
                # Warehouse/Cinema/Theater. (0 Residential, 4 Special excluded.)
                COMMERCIAL_SHELLS = {1, 2, 3, 5, 6}
                for b in buildings:
                    nm = (b.get("business_name") or "").strip().lower()
                    b["is_owned"] = bool(nm and nm in my_names)
                    b["is_available"] = False   # set from the shell type below

                    meta = c_b.get(f"{b.get('street_id')}-{b.get('street_number')}")
                    if meta:
                        btype = meta.get("building_type")
                        # Available to rent = a COMMERCIAL unit with no business
                        # currently operating in it that you don't already own.
                        # (RentPerDay can't be used — it's only the rent YOU pay,
                        # so it's 0 for every building you don't already lease.)
                        b["is_available"] = bool(
                            btype in COMMERCIAL_SHELLS
                            and not b.get("is_business")
                            and not b["is_owned"])
                        nbh   = c_nbh.get(str(meta.get("neighborhood")), {})
                        tinfo = c_typ.get(str(btype), {})
                        sinfo = c_sz.get(str(meta.get("building_size")), {})
                        floor_sqm = sinfo.get("sqm")
                        re_mult   = nbh.get("real_estate_mult")
                        # real street address (all buildings, not just yours)
                        sname = c_st.get(str(b.get("street_id")))
                        if sname:
                            b["street_name"] = sname
                            b["address"] = f"{b.get('street_number')} {sname}"
                        b["district"] = nbh.get("name") or b.get("district") or ""
                        b["floor_sqm"] = floor_sqm
                        b["shell_type"] = tinfo.get("name")
                        # Authoritative residential flag from the bundle shell type
                        # (0 = Residential). The HSG-only heuristic wrongly tagged
                        # every VACANT COMMERCIAL unit as residential (no business +
                        # no player rent), which then hid them from "available to
                        # rent". Shell type fixes that.
                        b["is_residential"] = (btype == 0)
                        # base location foot-traffic (meaningful for ALL buildings)
                        if meta.get("traffic") is not None:
                            b["traffic_index"] = meta["traffic"]
                        # customer capacity from size/type/version where the save lacks it
                        cap = _capacity(meta.get("building_size"), btype, meta.get("building_version"))
                        if cap is not None and not b.get("customer_capacity"):
                            b["customer_capacity"] = cap
                        # asking rent + deposit + purchase price (formula §26)
                        if floor_sqm and re_mult is not None and tinfo:
                            floor_value = floor_sqm * BASE * tinfo.get("price_mult", 0) * re_mult
                            ask = round(floor_value * RMPS * tinfo.get("rent_mult", 0))
                            b["asking_rent"] = ask
                            b["asking_deposit"] = ask * tinfo.get("deposit_days", 0)
                        if meta.get("total_sqm") and re_mult is not None and tinfo:
                            b["purchase_price"] = round(
                                meta["total_sqm"] * BASE * tinfo.get("price_mult", 0) * re_mult)

                    # Owner: you > named rival (from bundle) > generic landlord tag
                    g = (b.get("building_owner_id") or "").strip()
                    if b["is_owned"]:
                        b["owner_name"] = "You"
                    elif g and g in c_riv:
                        b["owner_name"] = c_riv[g]
                    else:
                        b["owner_name"] = _ll_n.get(g, "")
                    b["owner_group"] = b["owner_name"]   # filter column uses owner_group

                    # Player's own buildings: trust the settings address if present
                    if nm and nm in my_addr:
                        b["address"] = my_addr[nm]
                        m = _re.match(r"^\s*\d+\s+(.*\S)\s*$", my_addr[nm])
                        if m:
                            b["street_name"] = m.group(1)

                # ── same-district / same-category peer counts ──────────────
                # For each OPERATING business, count how many businesses of the
                # SAME category trade in the SAME district, and how many of those
                # are yours. Surfaced as "total(mine)" e.g. 3(1) so the player can
                # gauge competitor density without clicking each building in-game.
                from collections import defaultdict as _dd
                grp_total, grp_mine = _dd(int), _dd(int)
                for b in buildings:
                    if b.get("is_business") and b.get("district") and b.get("building_type"):
                        k = (b["district"], b["building_type"])
                        grp_total[k] += 1
                        if b.get("is_owned"):
                            grp_mine[k] += 1
                for b in buildings:
                    if b.get("is_business") and b.get("district") and b.get("building_type"):
                        k = (b["district"], b["building_type"])
                        b["peer_count"] = grp_total[k]
                        b["peer_owned"] = grp_mine[k]
                self.send_json({"buildings": buildings})
            except Exception as ex:
                import sys as _sys; print(f"[/api/properties] {ex}", file=_sys.stderr)
                self.send_json({"buildings": [], "error": str(ex)})

        elif path == "/api/stock":
            # Per-location stock levels for the player's own buildings (warehouses,
            # factories and stores). Reads cargoInstances per building from the
            # save (Data_Dict §29) and joins to your businesses. Returns per
            # location + a grand total per item across all your locations.
            conn.close()
            sv_dir = settings.get("save_dir", "").strip()
            if not sv_dir or not os.path.isdir(sv_dir):
                self.send_json({"locations": [], "totals": [], "error": "save_dir_not_set"}); return
            mp = pick_latest_hsg(sv_dir)
            if not mp:
                self.send_json({"locations": [], "totals": [], "error": "no_hsg_found"}); return
            try:
                from BA_hsg_reader import extract_stock, extract_buildings
                from collections import defaultdict
                stock = extract_stock(mp)            # {(sid,num): {iid: qty}}
                buildings = extract_buildings(mp)
                names = merged_item_names()
                def disp(i):
                    return (names.get('s_' + str(i)) or names.get(str(i)) or f"#{i}")
                # which (sid,num) belong to the player (active businesses)
                my = {}
                for biz in settings.get("businesses", []):
                    if biz.get("closed_day"):
                        continue
                    nmv = (biz.get("name") or "").strip().lower()
                    if nmv:
                        my[nmv] = biz.get("name")
                bykey = {}
                for b in buildings:
                    bnm = (b.get("business_name") or "").strip().lower()
                    if bnm and bnm in my:
                        bykey[(b.get("street_id"), b.get("street_number"))] = b
                # build per-location stock for player buildings only
                grand = defaultdict(int)
                locations = []
                for key, b in bykey.items():
                    items_map = stock.get(key)
                    if not items_map:
                        continue
                    items = sorted(({"id": iid, "name": disp(iid), "qty": qty}
                                    for iid, qty in items_map.items()),
                                   key=lambda x: -x["qty"])
                    for iid, qty in items_map.items():
                        grand[iid] += qty
                    locations.append({
                        "location": b.get("business_name"),
                        "address": b.get("address") or my.get((b.get('business_name') or '').lower()),
                        "type": b.get("building_type") or b.get("shell_type") or "",
                        "items": items,
                        "total": sum(items_map.values()),
                    })
                # warehouses/factories first, then by total
                _rank = {"Warehouse": 0, "Factory": 0}
                locations.sort(key=lambda L: (_rank.get(L["type"], 1), -L["total"]))
                totals = sorted(({"id": iid, "name": disp(iid), "qty": q}
                                 for iid, q in grand.items()), key=lambda x: -x["qty"])
                self.send_json({"locations": locations, "totals": totals})
            except Exception as ex:
                import sys as _sys; print(f"[/api/stock] {ex}", file=_sys.stderr)
                self.send_json({"locations": [], "totals": [], "error": str(ex)})

        elif path == "/api/hr_managers":
            # All NPCs with skill_id=7 (HR Manager) — used by the Settings
            # tab's "Sync from save" button to auto-populate the HR Managers
            # list.  The player still chooses the insurance tier manually.
            conn.close()
            sv_dir = settings.get("save_dir", "").strip()
            if not sv_dir or not os.path.isdir(sv_dir):
                self.send_json({"managers": [], "error": "save_dir_not_set"}); return
            mp = pick_latest_hsg(sv_dir)
            if not mp:
                self.send_json({"managers": [], "error": "no_hsg_found"}); return
            try:
                from BA_hsg_reader import extract_hr_managers
                self.send_json({"managers": extract_hr_managers(mp)})
            except Exception as ex:
                import sys as _sys; print(f"[/api/hr_managers] {ex}", file=_sys.stderr)
                self.send_json({"managers": [], "error": str(ex)})

        else:
            conn.close(); self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        parsed = urlparse(self.path)
        path   = parsed.path
        length = int(self.headers.get("Content-Length", 0))
        body   = json.loads(self.rfile.read(length)) if length else {}
        conn   = db()

        if path == "/api/ceo_name":
            # v0.97.3: persist the player-typed CEO name from the Boardroom
            # card. Stored in BA_settings.json (the tool's config store).
            conn.close()
            name = (body.get("name") or "").strip()[:60]
            s = load_settings()
            s["ceo_name"] = name
            save_settings(s)
            self.send_json({"ok": True, "ceo_name": name})
            return

        if path == "/api/reset_from_day":
            # v0.98: clear all DB data from game-day N onward — used when the
            # player reloads a game BACKUP that branches the timeline. The
            # diverged days must be removed so the new branch imports cleanly
            # (its different cash balances would otherwise double-count against
            # the old timeline). User notes (daily_notes) are preserved, and
            # every day before N is untouched.
            global _last_refresh_mtime
            try:
                day = int(body.get("day"))
            except (TypeError, ValueError):
                conn.close(); self.send_json({"ok": False, "error": "invalid day"}); return
            if day < 1:
                conn.close(); self.send_json({"ok": False, "error": "day must be >= 1"}); return
            deleted = 0
            for tbl, col in (("transactions", "day"), ("daily_summary", "day"),
                             ("daily_global", "day"), ("daily_item_sales", "day"),
                             ("schedule_snapshots", "captured_day"),
                             ("consultant_alerts", "game_day")):
                try:
                    cur = conn.execute(f"DELETE FROM {tbl} WHERE {col} >= ?", (day,))
                    if cur.rowcount and cur.rowcount > 0:
                        deleted += cur.rowcount
                except Exception:
                    pass
            conn.commit(); conn.close()
            _last_refresh_mtime = 0.0  # let the watcher re-import the new branch
            self.send_json({"ok": True, "deleted": deleted, "from_day": day})
            return

        if path == "/api/note":
            conn.execute("""INSERT INTO daily_notes
                (day,business,note_type,note_text,created_at,todo_done,todo_game_time,todo_repeat)
                VALUES (?,?,?,?,?,0,?,?)""",
                (body.get("day"), body.get("business") or None,
                 body.get("note_type", "general"), body.get("note_text"),
                 datetime.now().isoformat(),
                 body.get("todo_game_time") or None,
                 body.get("todo_repeat") or None))
            conn.commit(); conn.close(); self.send_json({"ok": True})

        elif path == "/api/todo/done":
            todo = conn.execute(
                "SELECT * FROM daily_notes WHERE id=?", (body.get("id"),)
            ).fetchone()
            if todo:
                t = dict(todo)
                repeat = t.get('todo_repeat')
                marking_done = body.get("done")

                if repeat and repeat in ['Mon','Tue','Wed','Thu','Fri','Sat','Sun'] and marking_done:
                    conn.execute("UPDATE daily_notes SET todo_done=1 WHERE id=?", (t['id'],))
                    day_names = ['Mon','Tue','Wed','Thu','Fri','Sat','Sun']
                    target_dow = day_names.index(repeat)
                    current_day = t['day']
                    next_day = current_day + 1
                    while (next_day - 1) % 7 != target_dow:
                        next_day += 1
                    conn.execute("""INSERT INTO daily_notes
                        (day,business,note_type,note_text,created_at,todo_done,todo_game_time,todo_repeat)
                        VALUES (?,?,?,?,?,0,?,?)""",
                        (next_day, t['business'], 'todo', t['note_text'],
                         datetime.now().isoformat(), t['todo_game_time'], repeat))
                else:
                    conn.execute("UPDATE daily_notes SET todo_done=? WHERE id=?",
                                 (1 if marking_done else 0, t['id']))
            conn.commit(); conn.close(); self.send_json({"ok": True})

        elif path == "/api/note/delete":
            conn.execute("DELETE FROM daily_notes WHERE id=?", (body.get("id"),))
            conn.commit(); conn.close(); self.send_json({"ok": True})

        elif path == "/api/import":
            conn.close()
            rows, msg = do_import()
            self.send_json({"ok": True, "rows_new": rows, "message": msg})

        elif path == "/api/restore_backup":
            # v0.98: overwrite the live DB with a chosen snapshot from Backups/.
            # The current DB is itself backed up first, so a restore is undoable.
            conn.close()
            import shutil as _sh, datetime as _dt
            fname = os.path.basename((body.get("file") or "").strip())  # basename blocks path traversal
            bdir = os.path.join(TOOL_DIR, "Backups")
            src = os.path.join(bdir, fname)
            if not fname or not fname.endswith(".db") or not os.path.isfile(src):
                self.send_json({"ok": False, "error": "backup file not found"}, 404)
                return
            try:
                if os.path.exists(DB_PATH):
                    _sh.copy2(DB_PATH, os.path.join(
                        bdir, f"BA_data_{_dt.datetime.now():%Y%m%d-%H%M%S}_pre-restore.db"))
                _sh.copy2(src, DB_PATH)
                self.send_json({"ok": True, "message": f"Restored {fname}."})
            except Exception as ex:
                self.send_json({"ok": False, "error": str(ex)}, 500)

        elif path == "/api/settings/save":
            conn.close()
            # Safety: refuse to save empty or malformed settings — this would
            # wipe the settings file.  Require `businesses` to be present as a
            # list with at least one entry.  Empty/missing payload is rejected.
            if (not isinstance(body, dict)
                    or "businesses" not in body
                    or not isinstance(body["businesses"], list)
                    or len(body["businesses"]) == 0):
                self.send_json({"ok": False,
                    "error": "rejected: settings payload missing 'businesses' or empty",
                    "message": "Save rejected — settings payload was empty or malformed."},
                    400)
                return
            save_settings(body)
            # Additive import only — NEVER wipe here.  The CSV only retains
            # recent transactions; a wipe would destroy accumulated history.
            rows, msg = do_import(wipe=False)
            self.send_json({"ok": True, "message": f"Settings saved. {msg}"})

        elif path == "/api/consultant/read":
            conn.execute("UPDATE consultant_alerts SET is_read=? WHERE id=?",
                         (1 if body.get("is_read") else 0, body.get("id")))
            conn.commit(); conn.close(); self.send_json({"ok": True})

        elif path == "/api/consultant/read_all":
            conn.execute("UPDATE consultant_alerts SET is_read=1")
            conn.commit(); conn.close(); self.send_json({"ok": True})

        elif path == "/api/consultant/delete":
            conn.execute("DELETE FROM consultant_alerts WHERE id=?", (body.get("id"),))
            conn.commit(); conn.close(); self.send_json({"ok": True})

        elif path == "/api/consultant/bulk":
            # Bulk mark-read / delete operation for the CFO Alerts tab.
            # body = {"ids": [1,2,3,...], "action": "read" | "unread" | "delete"}
            ids = body.get("ids") or []
            action = body.get("action") or ""
            if not ids or action not in ("read", "unread", "delete"):
                conn.close()
                self.send_json({"ok": False, "error": "missing 'ids' or invalid 'action'"}, 400)
                return
            placeholders = ",".join("?" * len(ids))
            if action == "delete":
                conn.execute(f"DELETE FROM consultant_alerts WHERE id IN ({placeholders})", ids)
            else:
                conn.execute(
                    f"UPDATE consultant_alerts SET is_read=? WHERE id IN ({placeholders})",
                    [1 if action == "read" else 0, *ids])
            conn.commit(); conn.close()
            self.send_json({"ok": True, "count": len(ids)})

        elif path == "/api/item_rules/save":
            conn.close()
            path2 = os.path.join(TOOL_DIR, "BA_item_rules.json")
            with open(path2, 'w', encoding='utf-8') as f:
                json.dump(body, f, indent=2)
            self.send_json({"ok": True})

        elif path == "/api/manufacture_flag":
            # Surgical toggle of the per-item "manufacture" flag in
            # BA_item_rules.json. MERGES into the existing rule object so it never
            # clobbers ignore / redirect_to set elsewhere. body: {id:<int>, make:<bool>}
            conn.close()
            try:
                iid = int(body.get("id"))
            except (TypeError, ValueError):
                self.send_json({"ok": False, "error": "bad id"}, 400); return
            make_on = bool(body.get("make"))
            path2 = os.path.join(TOOL_DIR, "BA_item_rules.json")
            rules = {}
            if os.path.exists(path2):
                try:
                    with open(path2, 'r', encoding='utf-8') as f:
                        rules = json.load(f)
                except Exception:
                    rules = {}
            key = "s_" + str(iid)
            rule = rules.get(key, {})
            if make_on:
                rule["manufacture"] = True
            else:
                rule.pop("manufacture", None)
            # drop a rule object that no longer carries any meaningful flag
            if rule.get("manufacture") or rule.get("ignore") or rule.get("redirect_to"):
                rules[key] = rule
            else:
                rules.pop(key, None)
            with open(path2, 'w', encoding='utf-8') as f:
                json.dump(rules, f, indent=2)
            self.send_json({"ok": True, "id": iid, "make": make_on})

        elif path == "/api/manufacturing_config":
            # Save the player's factory setup (Manufacturing tab → Factory setup).
            # body = {"operating_hours_per_day": <0-24>,
            #         "operating_schedule": {"mon":24,...}|null,
            #         "machine_counts": {"Laser Cutting Machine": 7, ...}}
            # Replaces settings["manufacturing"] (the form always POSTs the full
            # current state). Other settings keys are untouched.
            conn.close()
            s = load_settings()
            mfg = s.get("manufacturing") or {}
            if "operating_hours_per_day" in body:
                try:
                    mfg["operating_hours_per_day"] = max(0, min(24, float(body["operating_hours_per_day"])))
                except (TypeError, ValueError):
                    pass
            if "operating_schedule" in body:
                mfg["operating_schedule"] = body["operating_schedule"] or None
            mc = body.get("machine_counts")
            if isinstance(mc, dict):
                mfg["machine_counts"] = {str(k): int(v) for k, v in mc.items()
                                         if str(v).strip() not in ("", "None") and int(v) > 0}
            s["manufacturing"] = mfg
            save_settings(s)
            self.send_json({"ok": True})

        elif path == "/api/importer_names/save":
            conn.close()
            path2 = os.path.join(TOOL_DIR, "BA_importer_names.json")
            with open(path2, 'w', encoding='utf-8') as f:
                json.dump(body, f, indent=2)
            self.send_json({"ok": True})

        elif path == "/api/item_ids/save":
            conn.close()
            save_item_ids(body)
            # v0.99: the name mappings are saved synchronously (fast — a small JSON
            # write), so we ACK immediately and the Save button never hangs. The
            # follow-up re-import (which re-labels schedule_snapshots with the new
            # names and re-reads the 17 MB save) runs OFF the request thread, so
            # the UI doesn't block on it. Previously this do_import ran inline and
            # could take many seconds, leaving the button stuck on "Saving".
            def _reimport_after_name_save():
                try:
                    do_import(wipe=False)
                except Exception as _ex:
                    import sys as _sys; print(f"[item_ids/save reimport] {_ex}", file=_sys.stderr)
            threading.Thread(target=_reimport_after_name_save, daemon=True).start()
            self.send_json({"ok": True, "message": "Mappings saved."})

        elif path == "/api/address_map/save":
            conn.close()
            addr_path = os.path.join(TOOL_DIR, "BA_address_map.json")
            with open(addr_path, 'w', encoding='utf-8') as f:
                json.dump(body, f, indent=2)
            self.send_json({"ok": True})

        elif path == "/api/shutdown":
            conn.close()
            self.send_json({"ok": True, "message": "Shutting down..."})
            def _stop():
                import time; time.sleep(0.4)
                print("\nServer stopped (from dashboard).")
                _server.shutdown()
            threading.Thread(target=_stop, daemon=True).start()

        else:
            conn.close(); self.send_json({"error": "not found"}, 404)


def _bind_first_free_port(port_start: int, port_max: int):
    """
    Try to bind an HTTPServer on `port_start`, falling back to `port_start+1`,
    `+2`, ... up to `port_max` if the port is already in use by another process
    (e.g. another copy of this tool, or an unrelated app).

    Returns (server_instance, port_chosen) on success, or raises OSError if no
    free port is available in the range.

    NOTE: Python's HTTPServer sets allow_reuse_address=True by default, which
    on Windows means a second bind on a port that's already actively listening
    can silently "succeed" without raising — but the second socket never sees
    any traffic.  To detect this correctly we first probe the port with a raw
    socket that does NOT set SO_REUSEADDR.  Only if the probe succeeds do we
    proceed to construct the HTTPServer.
    """
    import socket as _sk
    last_err = None
    for p in range(port_start, port_max + 1):
        probe = _sk.socket(_sk.AF_INET, _sk.SOCK_STREAM)
        try:
            probe.bind(("127.0.0.1", p))
        except OSError as e:
            last_err = e
            probe.close()
            continue
        # Port is genuinely free.  Release the probe and let HTTPServer bind.
        probe.close()
        try:
            # v0.99: ThreadingHTTPServer (not plain HTTPServer) so a slow
            # request (e.g. an HSG-reading endpoint, or the auto-watcher's
            # /api/refresh) no longer blocks every other tab from loading.
            # Each handler opens its own sqlite connection, so per-thread
            # handling is safe.
            # v0.99: bind 127.0.0.1 (not "localhost") so we never end up on an
            # IPv6-only socket the browser can't reach quickly. See the API-base
            # note in BA_dashboard.html.
            return ThreadingHTTPServer(("127.0.0.1", p), Handler), p
        except OSError as e:
            last_err = e
            continue
    raise OSError(f"All ports {port_start}-{port_max} are in use. "
                  f"Last error: {last_err}")


if __name__ == "__main__":
    import sys as _sys, traceback as _tb
    try:
        os.makedirs(TOOL_DIR, exist_ok=True)
        conn = sqlite3.connect(DB_PATH); ensure_schema(conn); conn.close()
        load_settings()
        # Verify the dashboard file exists before doing anything else —
        # otherwise the player gets a silent 404 with no clue why.
        dash = os.path.join(TOOL_DIR, "BA_dashboard.html")
        if not os.path.exists(dash):
            print(f"[FATAL] BA_dashboard.html not found at:\n          {dash}")
            print(f"        Make sure all files were extracted into the same folder.")
            input("Press Enter to exit...")
            _sys.exit(1)
        # Find a free port (8765 by default, falls back to 8766-8775 if busy)
        server, chosen_port = _bind_first_free_port(PORT, PORT_MAX)
        _server = server
        print("COOSHEE_BA_CFO v1.0")
        print(f"  Folder : {TOOL_DIR}")
        print(f"  DB     : {DB_PATH}")
        print(f"  URL    : http://127.0.0.1:{chosen_port}")
        if chosen_port != PORT:
            print(f"           (default port {PORT} was busy — using {chosen_port} instead)")
        print( "  Browser: opening automatically...\n")
        webbrowser.open(f"http://127.0.0.1:{chosen_port}")
        try:
            server.serve_forever(poll_interval=0.5)
        except KeyboardInterrupt:
            pass
        print("Server stopped.")
    except OSError as e:
        # All ports in range are in use, permission denied, etc.
        print(f"\n[ERROR] Could not start the server: {e}")
        if "in use" in str(e).lower():
            print(f"        Every port from {PORT} to {PORT_MAX} is already in use.")
            print(f"        Another copy of the tool is likely still running. Close")
            print(f"        all other Cooshee BA CFO windows and try again.")
        input("\nPress Enter to exit...")
        _sys.exit(1)
    except Exception as e:
        print(f"\n[ERROR] {type(e).__name__}: {e}")
        _tb.print_exc()
        input("\nPress Enter to exit...")
        _sys.exit(1)