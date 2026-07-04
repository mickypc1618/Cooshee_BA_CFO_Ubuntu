"""
Big Ambitions Companion Tool v3
================================
Usage:
    py BA_tool.py --import     Import latest Transactions.csv
    py BA_tool.py --reimport   Wipe and reimport everything
    py BA_tool.py --report     Show console report
"""
import csv, sqlite3, json, os, re, argparse, shutil, glob
from datetime import datetime
from collections import defaultdict

# TOOL_DIR resolves to this script's folder at runtime — no hardcoded path,
# so the tool works on any player's PC after extracting the ZIP.
TOOL_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH  = os.path.join(TOOL_DIR, "BA_data.db")
# SAVE_DIR / CSV_FILE are intentionally NOT module-level constants — they are
# resolved per-call from BA_settings.json's `save_dir` field (each player has
# a different save folder).  See do_import() below.

import sys; sys.path.insert(0, TOOL_DIR)
from BA_settings import (load_settings, save_settings,
                          get_all_business_names,
                          get_all_active_businesses, resolve_address,
                          get_businesses_by_type)


def extract_business(desc, category, day, settings):
    """Map a transaction to a canonical business name."""
    desc = desc.strip()
    name_map = get_all_business_names(settings)
    all_names = list(name_map.keys())

    if category == "Revenue":
        # Match longest name first, case-insensitive
        for name in sorted(all_names, key=len, reverse=True):
            if desc.lower().startswith(name.lower()):
                return name_map[name]

    if category in ("Wage", "Replacement Wage"):
        m = re.search(r'\((.+?)\s+(?:Daily )?Wage\)', desc, re.IGNORECASE)
        if m:
            raw = m.group(1).strip()
            # Try exact match first, then case-insensitive
            if raw in name_map:
                return name_map[raw]
            raw_lower = raw.lower()
            for k, v in name_map.items():
                if k.lower() == raw_lower:
                    return v

    if category == "Marketing":
        for name in sorted(all_names, key=len, reverse=True):
            if name.lower() in desc.lower():
                return name_map[name]

    if category == "Rent":
        addr = re.sub(r'\s+Rent$', '', desc, flags=re.IGNORECASE).strip()
        return resolve_address(addr, day, settings)

    if category == "Health Insurance":
        m = re.search(r'\((.+?)\)\s*-\s*(\d+)\s*Employee', desc)
        if m:
            manager = m.group(1).strip()
            n_emp   = int(m.group(2))
            hr_mgrs = settings.get('hr_managers', {})
            matched = next((k for k in hr_mgrs if k.lower() == manager.lower()), None)
            if matched:
                return f'__insurance__:{matched}:{n_emp}'

    if category == "HR Training":
        for manager in settings.get('hr_managers', {}):
            if manager.lower() in desc.lower():
                return f'__hrtraining__:{manager}'

    return None


# Categories treated as business 'other' costs (not global-only)
OTHER_CATEGORIES = {
    "Health Insurance", "HR Training", "Interior Designer",
    "Interior Installation", "Delivery Contract", "Public Parking",
    "Replacement Wage",
}

# Categories that are purely global (player-level, not business costs)
GLOBAL_ONLY_CATEGORIES = {
    "Import Delivery", "Item Purchase", "Loan Payment", "Loan Pay Off",
    "Loan Payout", "Deposit", "Deposit Return Furniture", "Bank Negative Interest Rate",
    "Investment", "Subway Ride", "Purchase from Stand",
}


def rebuild_summaries(conn, day_min, day_max, settings):
    c = conn.cursor()
    c.execute("DELETE FROM daily_summary WHERE day BETWEEN ? AND ?", (day_min, day_max))
    c.execute("DELETE FROM daily_global  WHERE day BETWEEN ? AND ?", (day_min, day_max))

    rows = c.execute("""
        SELECT day, category, amount, balance, business, description
        FROM transactions WHERE day BETWEEN ? AND ? ORDER BY day
    """, (day_min, day_max)).fetchall()

    biz_day    = defaultdict(lambda: defaultdict(float))
    global_day = defaultdict(lambda: defaultdict(float))

    # EconoView exports newest-first, so the row with MIN(id) per day is the
    # last transaction of that day chronologically — its balance is the true
    # closing balance.  Using MAX(id) would give the opening-period balance.
    close_rows = c.execute("""
        SELECT t.day, t.balance FROM transactions t
        JOIN (SELECT day, MIN(id) AS mid FROM transactions
              WHERE day BETWEEN ? AND ? GROUP BY day) m ON t.id=m.mid
    """, (day_min, day_max)).fetchall()
    closing = {r[0]: r[1] for r in close_rows}

    # Count employees per business per day from wage records
    emp_counts = defaultdict(lambda: defaultdict(int))
    for day, cat, amt, bal, biz, desc in rows:
        if cat == "Wage" and biz and not biz.startswith('__'):
            emp_counts[day][biz] += 1

    for day, category, amount, balance, business, description in rows:

        # Skip apartment-linked transactions
        if business == '__ignored__':
            continue

        # Proportional health-insurance split by employee count.  Handles BOTH
        # the CSV's per-manager rows (tagged __insurance__: by extract_business)
        # AND the save's per-employee rows, which arrive untagged as plain
        # category 'Health Insurance'.  Without the second case, save-sourced
        # insurance lands in the global 'other' total but never reaches the
        # per-business breakdown — a blank "Other" column on save-only days.
        if category == "Health Insurance" or (business and business.startswith('__insurance__:')):
            day_emp   = emp_counts.get(day, {})
            total_emp = sum(day_emp.values()) or 1
            global_day[day]['other'] += amount
            for biz, cnt in day_emp.items():
                biz_day[(day, biz)]['other'] += amount * (cnt / total_emp)
            continue

        # HR training split equally across active businesses. v1.1: keyed on the
        # CATEGORY (not just the __hrtraining__ tag) so it works whether or not
        # the manager is in settings — the manual HR Managers list is retired.
        if category == "HR Training" or (business and business.startswith('__hrtraining__:')):
            global_day[day]['other'] += amount
            active = get_all_active_businesses(settings, day)
            if active:
                share = amount / len(active)
                for biz in active:
                    biz_day[(day, biz)]['other'] += share
            continue

        # Global aggregation — ALL transactions go here
        if   category == "Revenue":                        global_day[day]['revenue']  += amount
        elif category in ("Wage", "Replacement Wage"):     global_day[day]['wages']    += amount
        elif category == "Rent":                           global_day[day]['rent']     += amount
        elif category == "Marketing":                      global_day[day]['marketing']+= amount
        elif category in ("Import Delivery", "Item Purchase"):
            global_day[day]['imports']      += amount
            global_day[day]['import_count'] += 1
        elif category in ("Loan Payment", "Loan Pay Off"): global_day[day]['loans']    += amount
        else:                                              global_day[day]['other']    += amount

        # Per-business aggregation
        if business and not business.startswith('__'):
            key = {
                "Revenue":          'revenue',
                "Wage":             'wages',
                "Replacement Wage": 'wages',
                "Marketing":        'marketing',
                "Rent":             'rent',
            }.get(category, 'other')
            biz_day[(day, business)][key] += amount

    for (day, biz), v in biz_day.items():
        rev   = v.get('revenue', 0); wages = v.get('wages',    0)
        rent  = v.get('rent',    0); mkt   = v.get('marketing',0)
        other = v.get('other',   0); profit = rev+wages+rent+mkt+other
        c.execute("""INSERT OR REPLACE INTO daily_summary
            (day,business,revenue,wages,rent,marketing,other_expenses,gross_profit)
            VALUES (?,?,?,?,?,?,?,?)""",
            (day, biz, rev, wages, rent, mkt, other, profit))

    for day, v in global_day.items():
        rev  = v.get('revenue',0); wages = v.get('wages',0)
        rent = v.get('rent',0);    mkt   = v.get('marketing',0)
        imp  = v.get('imports',0); loans = v.get('loans',0)
        oth  = v.get('other',0);   cash  = rev+wages+rent+mkt+imp+loans+oth
        c.execute("""INSERT OR REPLACE INTO daily_global
            (day,total_revenue,total_wages,total_rent,total_marketing,
             total_imports,total_loans,total_other,net_cashflow,
             closing_balance,import_count)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (day,rev,wages,rent,mkt,imp,loans,oth,cash,
             closing.get(day), int(v.get('import_count',0))))

    conn.commit()
    print(f"  Summaries rebuilt for days {day_min}–{day_max}")


def ensure_schema(conn):
    c = conn.cursor()
    c.execute("""CREATE TABLE IF NOT EXISTS transactions (
        id INTEGER PRIMARY KEY AUTOINCREMENT, imported_at TEXT,
        day INTEGER, description TEXT, category TEXT,
        amount REAL, balance REAL, business TEXT)""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_tx_day ON transactions(day)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_tx_biz ON transactions(business)")
    c.execute("""CREATE TABLE IF NOT EXISTS daily_summary (
        id INTEGER PRIMARY KEY AUTOINCREMENT, day INTEGER, business TEXT,
        revenue REAL DEFAULT 0, wages REAL DEFAULT 0, rent REAL DEFAULT 0,
        marketing REAL DEFAULT 0, other_expenses REAL DEFAULT 0,
        gross_profit REAL DEFAULT 0, UNIQUE(day,business))""")
    c.execute("""CREATE TABLE IF NOT EXISTS daily_global (
        day INTEGER PRIMARY KEY, total_revenue REAL DEFAULT 0,
        total_wages REAL DEFAULT 0, total_rent REAL DEFAULT 0,
        total_marketing REAL DEFAULT 0, total_imports REAL DEFAULT 0,
        total_loans REAL DEFAULT 0, total_other REAL DEFAULT 0,
        net_cashflow REAL DEFAULT 0, closing_balance REAL,
        import_count INTEGER DEFAULT 0)""")
    c.execute("""CREATE TABLE IF NOT EXISTS daily_notes (
        id INTEGER PRIMARY KEY AUTOINCREMENT, day INTEGER,
        business TEXT, note_type TEXT, note_text TEXT, created_at TEXT,
        todo_done INTEGER DEFAULT 0, todo_game_time TEXT,
        todo_repeat TEXT DEFAULT NULL)""")
    cols = [r[1] for r in c.execute("PRAGMA table_info(daily_notes)").fetchall()]
    if 'todo_repeat' not in cols:
        c.execute("ALTER TABLE daily_notes ADD COLUMN todo_repeat TEXT DEFAULT NULL")

    # Schedule snapshots table (man-hours per workstation per day-of-week per business)
    c.execute("""CREATE TABLE IF NOT EXISTS schedule_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        captured_day INTEGER NOT NULL,
        business TEXT NOT NULL,
        dow INTEGER NOT NULL,
        is_open INTEGER DEFAULT 1,
        open_hour INTEGER,
        close_hour INTEGER,
        item_id INTEGER,
        workstation_name TEXT,
        station_count INTEGER DEFAULT 1,
        total_hours REAL DEFAULT 0,
        UNIQUE(captured_day, business, dow, item_id))""")

    # Consultant alerts table — accumulates across imports, persists read/delete state
    c.execute("""CREATE TABLE IF NOT EXISTS consultant_alerts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        trigger_name TEXT,
        message TEXT,
        context TEXT,
        game_day INTEGER,
        business TEXT,
        is_read INTEGER DEFAULT 0,
        created_at TEXT,
        UNIQUE(trigger_name, game_day, business))""")

    # Daily item sales — persisted from HSG, retained 84 days (12 weeks)
    c.execute("""CREATE TABLE IF NOT EXISTS daily_item_sales (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        day INTEGER NOT NULL,
        business TEXT NOT NULL,
        item_id INTEGER NOT NULL,
        qty INTEGER DEFAULT 0,
        revenue REAL DEFAULT 0,
        UNIQUE(day, business, item_id))""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_dis_day ON daily_item_sales(day)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_dis_biz ON daily_item_sales(business)")

    conn.commit()


def _store_schedule_snapshot(conn, captured_day, businesses):
    """Write schedule snapshot rows to schedule_snapshots table."""
    c = conn.cursor()
    for bname, schedule in businesses.items():
        for day in schedule:
            dow     = day["dow"]
            is_open = 1 if day.get("is_open", True) else 0
            oh      = day.get("open_hour")
            ch      = day.get("close_hour")
            wstations = day.get("workstations", [])
            if not wstations:
                # Store an "open/closed" row even with no workstation data
                c.execute("""INSERT OR REPLACE INTO schedule_snapshots
                    (captured_day,business,dow,is_open,open_hour,close_hour,
                     item_id,workstation_name,station_count,total_hours)
                    VALUES (?,?,?,?,?,?,NULL,NULL,0,0)""",
                    (captured_day, bname, dow, is_open, oh, ch))
            for ws in wstations:
                c.execute("""INSERT OR REPLACE INTO schedule_snapshots
                    (captured_day,business,dow,is_open,open_hour,close_hour,
                     item_id,workstation_name,station_count,total_hours)
                    VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (captured_day, bname, dow, is_open, oh, ch,
                     ws["item_id"], ws["name"],
                     ws["station_count"], ws["total_hours"]))
    conn.commit()


def _insert_alert(c, trigger_name, message, context, game_day, business=None):
    """Insert a consultant alert, ignoring duplicates (same trigger+day+business)."""
    now = datetime.now().isoformat()
    try:
        c.execute("""INSERT OR IGNORE INTO consultant_alerts
            (trigger_name, message, context, game_day, business, is_read, created_at)
            VALUES (?,?,?,?,?,0,?)""",
            (trigger_name, message, context, game_day, business or '', now))
    except Exception:
        pass


def _generate_consultant_alerts(conn, settings, last_day):
    """
    Run all rule-based consultant checks and insert new alerts.
    Alerts are de-duplicated by (trigger_name, game_day, business).
    """
    if not last_day:
        return
    c = conn.cursor()

    retail  = get_businesses_by_type(settings, "retail",   last_day)
    support = get_businesses_by_type(settings, "support",  last_day)

    # Days to analyse — up to last 14 complete days
    min_d = max(1, last_day - 13)

    # ── Pre-load data ────────────────────────────────────────────────────────
    # Per-business per-day summary
    rows = c.execute("""
        SELECT day, business, revenue, wages, gross_profit
        FROM daily_summary
        WHERE day BETWEEN ? AND ?
        ORDER BY day, business""", (min_d, last_day)).fetchall()

    biz_days = {}   # {business: {day: {revenue, wages, gross_profit}}}
    for r in rows:
        bd = biz_days.setdefault(r[0], {}).setdefault(r[1], {})
        biz_days.setdefault(r[0], {})[r[1]] = {
            'revenue': r[2] or 0,
            'wages':   r[3] or 0,
            'profit':  r[4] or 0,
        }

    # Rebuild as {business: {day: {...}}}
    biz_data = {}
    for row in c.execute("""
        SELECT day, business, revenue, wages, gross_profit
        FROM daily_summary WHERE day BETWEEN ? AND ?""", (min_d, last_day)).fetchall():
        b = biz_data.setdefault(row[1], {})
        b[row[0]] = {'revenue': row[2] or 0, 'wages': row[3] or 0, 'profit': row[4] or 0}

    # Global per day
    global_data = {}
    for row in c.execute("""
        SELECT day, total_revenue, net_cashflow
        FROM daily_global WHERE day BETWEEN ? AND ?""", (min_d, last_day)).fetchall():
        global_data[row[0]] = {'total_revenue': row[1] or 0, 'net_cashflow': row[2] or 0}

    # HSG satisfaction — best effort from schedule snapshot (not always available)
    # We skip satisfaction checks here since they come from HSG, not DB.
    # Those can be added once HSG data is persisted.

    now = datetime.now().isoformat()

    # ── Rule 1: Wages > 45% of revenue per store per day ────────────────────
    for biz in retail:
        bdata = biz_data.get(biz, {})
        for day, d in bdata.items():
            rev = d['revenue']
            if rev > 0 and d['wages'] and abs(d['wages']) / rev > 0.45:
                pct = round(abs(d['wages']) / rev * 100, 1)
                _insert_alert(c,
                    'Wages > 45% of revenue',
                    f"Wages are high relative to revenue at {biz} on day {day}. "
                    f"Check if staffing matches traffic.",
                    f"Wages: {pct}% of revenue",
                    day, biz)

    # ── Rule 2: Revenue on a day >25% below that store's weekly average ──────
    for biz in retail:
        bdata = biz_data.get(biz, {})
        days_with_rev = [(d, v['revenue']) for d, v in bdata.items() if v['revenue'] > 0]
        if len(days_with_rev) < 3:
            continue
        # Compute a rolling 7-day average for each day
        all_days = sorted(bdata.keys())
        for day in all_days:
            rev = bdata[day]['revenue']
            if rev <= 0:
                continue
            # Weekly avg = average of the 7 days in the same game week (days within ±3)
            week_revs = [bdata[d]['revenue'] for d in all_days
                         if abs(d - day) <= 3 and d != day and bdata[d]['revenue'] > 0]
            if not week_revs:
                continue
            avg = sum(week_revs) / len(week_revs)
            if avg > 0 and rev < avg * 0.75:
                pct = round((1 - rev / avg) * 100, 1)
                _insert_alert(c,
                    'Revenue >25% below weekly average',
                    f"Unusually low revenue day at {biz} for day {day}. "
                    f"Was the store closed early or understaffed?",
                    f"Revenue ${rev:,.0f} vs avg ${avg:,.0f} ({pct}% below)",
                    day, biz)

    # ── Rule 3: Revenue trend falling 3+ consecutive days ───────────────────
    for biz in retail:
        bdata = biz_data.get(biz, {})
        days_sorted = sorted(d for d in bdata if bdata[d]['revenue'] > 0)
        if len(days_sorted) < 3:
            continue
        streak = 1
        for i in range(1, len(days_sorted)):
            d_prev = days_sorted[i-1]
            d_curr = days_sorted[i]
            if bdata[d_curr]['revenue'] < bdata[d_prev]['revenue']:
                streak += 1
                if streak >= 3:
                    d_start = days_sorted[i - streak + 1]
                    d_end   = d_curr
                    _insert_alert(c,
                        'Revenue falling 3+ consecutive days',
                        f"Revenue has declined for {streak} days in a row "
                        f"(Day {d_start} to Day {d_end}) at {biz}. Worth investigating.",
                        f"Days {d_start}–{d_end}",
                        d_end, biz)
            else:
                streak = 1

    # ── Rule 4: Support unit cost >= 10% of total daily profit ──────────────
    for day, gd in global_data.items():
        total_rev = gd['total_revenue']
        if total_rev <= 0:
            continue
        support_cost = sum(
            abs(biz_data.get(b, {}).get(day, {}).get('profit', 0))
            for b in support
            if biz_data.get(b, {}).get(day, {}).get('profit', 0) < 0
        )
        # Total profit = sum of retail gross profits
        total_profit = sum(
            biz_data.get(b, {}).get(day, {}).get('profit', 0)
            for b in retail
        )
        if total_profit > 0 and support_cost / total_profit >= 0.10:
            pct = round(support_cost / total_profit * 100, 1)
            _insert_alert(c,
                'Support unit cost >= 10% of total profit',
                f"Support unit cost is high on Day {day}. "
                f"Review if it's sized right for current operations.",
                f"Support costs: {pct}% of retail profit (${support_cost:,.0f} of ${total_profit:,.0f})",
                day, None)

    # empire average daily revenue over the analysis window (used to gate the
    # capital-heavy "start manufacturing" suggestion below).
    _grevs = [g.get('total_revenue', 0) for g in global_data.values()
              if (g.get('total_revenue', 0) or 0) > 0]
    avg_daily_rev = (sum(_grevs) / len(_grevs)) if _grevs else 0
    try:
        MFG_REV_GATE = int(settings.get('mfg_suggest_min_daily_rev', 330000) or 330000)
    except (TypeError, ValueError):
        MFG_REV_GATE = 330000   # don't suggest manufacturing below this avg/day

    # ── New (v1.1): COO — items you BUY that you could MANUFACTURE ──────────
    # Any item with a factory recipe that passes through your stores — sold to
    # customers OR used as packaging (e.g. Paper Bag, given free) — but that you
    # buy in rather than make. Producing them in-house cuts cost. Every recipe
    # has a factory line, so we don't filter on a parsed help rate or on sale
    # revenue (that wrongly dropped packaging like Paper Bag and rate-less but
    # makeable drinks like Soda Can).
    #
    # GATED on avg daily revenue ≥ $300k: factories, machines and delivery trucks
    # are a large capital outlay, so building production before a stable high
    # income risks bankruptcy — we only surface this once the empire is at scale.
    try:
        import json as _json
        factory_ids, make_ids, names = set(), set(), {}
        _rp = os.path.join(TOOL_DIR, "BA_recipes.json")
        if os.path.exists(_rp):
            _rd = _json.load(open(_rp, encoding="utf-8"))
            factory_ids = {int(k) for k, r in _rd.get("recipes", {}).items()
                           if r.get("machines")}      # has a factory line
        _cp = os.path.join(TOOL_DIR, "BA_item_catalog.json")
        if os.path.exists(_cp):
            for k, v in _json.load(open(_cp, encoding="utf-8")).get("items", {}).items():
                names[int(k)] = (v.get("name") if isinstance(v, dict) else v)
        _rlp = os.path.join(TOOL_DIR, "BA_item_rules.json")
        if os.path.exists(_rlp):
            for k, v in _json.load(open(_rlp, encoding="utf-8")).items():
                if k.startswith("s_") and v.get("manufacture"):
                    make_ids.add(int(k[2:]))
        if factory_ids and make_ids and retail and avg_daily_rev >= MFG_REV_GATE:
            win0 = max(1, last_day - 6)
            ph = ",".join("?" * len(retail))
            sold = c.execute(
                f"SELECT item_id, SUM(qty) FROM daily_item_sales "
                f"WHERE day BETWEEN ? AND ? AND business IN ({ph}) "
                f"GROUP BY item_id", (win0, last_day, *retail)).fetchall()
            # craftable, not already made, with meaningful weekly throughput
            cand = [(iid, q) for iid, q in sold
                    if iid in factory_ids and iid not in make_ids and (q or 0) >= 7]
            cand.sort(key=lambda x: -(x[1] or 0))
            if cand:
                lst = ", ".join(f"{names.get(iid, '#'+str(iid))} ({int(q)}/wk)"
                                for iid, q in cand[:8])
                _insert_alert(c,
                    'Items you buy that you could manufacture',
                    f"{len(cand)} craftable item(s) pass through your stores (sold or used "
                    f"as packaging) that you buy in rather than make. With your income at "
                    f"scale, producing these in-house would cut your costs: {lst}. "
                    f"(Note: factories, machines and delivery trucks are a big capital "
                    f"outlay — only worth it on a stable high income, which is why this "
                    f"only appears above ~${MFG_REV_GATE:,.0f}/day average revenue. You can "
                    f"change that threshold in Settings.)",
                    f"{len(cand)} item(s) · top by weekly throughput",
                    last_day, None)
    except Exception as _ex:
        print(f"  [alert buy-could-make] skipped: {_ex}")

    # ── New (v1.1): CIO — businesses missing a Category in Settings ─────────
    missing_cat = sorted(
        b['name'] for b in settings.get('businesses', [])
        if (b.get('type') or '').lower() not in ('apartment', 'residential')
        and not b.get('closed_day')
        and not (b.get('category') or '').strip())
    if missing_cat:
        _insert_alert(c,
            'Settings: businesses missing a Category',
            f"{len(missing_cat)} business(es) have no Category set in Settings, so "
            f"they may not bucket correctly in reports: {', '.join(missing_cat)}. "
            f"Set each one's Category in ⚙ Settings.",
            f"{len(missing_cat)} business(es)",
            last_day, None)

    # ── New (v1.0): CIO — a business whose Category disagrees with the save ──
    # The save's businessTypeName tells us each building's real category; if your
    # Settings value maps to something different, one of them is wrong (a typo,
    # or the building changed). We never auto-overwrite — just flag it.
    save_dir0 = (settings.get("save_dir") or "").strip()
    if save_dir0 and os.path.isdir(save_dir0):
        try:
            from BA_hsg_reader import pick_latest_hsg, extract_buildings
            from BA_settings import map_save_category
            _h0 = pick_latest_hsg(save_dir0)
            if _h0:
                by_name = {}
                for b in extract_buildings(_h0):
                    bn = (b.get('business_name') or '').strip().lower()
                    if bn:
                        by_name[bn] = b.get('building_type')
                mism = []
                for b in settings.get('businesses', []):
                    if b.get('closed_day') or (b.get('type') or '').lower() in ('apartment', 'residential'):
                        continue
                    cur = (b.get('category') or '').strip()
                    if not cur:
                        continue          # missing-category alert already covers this
                    _t, save_cat = map_save_category(by_name.get((b.get('name') or '').strip().lower()))
                    if save_cat and save_cat.lower() != cur.lower():
                        mism.append(f"{b['name']} (you: {cur}, save: {save_cat})")
                if mism:
                    _insert_alert(c, 'Business Category differs from the save',
                        f"{len(mism)} business(es) have a Category in Settings that doesn't match what "
                        f"the game reports — check for a typo or a changed building: {'; '.join(mism[:6])}.",
                        f"{len(mism)} business(es)", last_day, None)
        except Exception as _ex:
            print(f"  [alert category-mismatch] skipped: {_ex}")

    # ── New (v1.1): save-file-backed alerts (employees, buildings, stock) ───
    # These read the freshest .hsg directly. Each is fully guarded so a read
    # failure never breaks alert generation or the import.
    save_dir = (settings.get("save_dir") or "").strip()
    _hsg = None
    if save_dir and os.path.isdir(save_dir):
        try:
            from BA_hsg_reader import pick_latest_hsg
            _hsg = pick_latest_hsg(save_dir)
        except Exception:
            _hsg = None

    # 6.1 CFO — employees below 60% satisfaction (hired ≥ 5 days), per store.
    if _hsg:
        try:
            from BA_hsg_reader import extract_employees
            low_by_store = {}
            for e in extract_employees(_hsg):
                sat = e.get("satisfaction")
                if sat is None:
                    continue
                satpct = sat * 100 if sat <= 1.0 else sat   # tolerate 0-1 or 0-100
                if satpct < 60 and (e.get("days_hired") or 0) >= 5:
                    low_by_store.setdefault(e.get("store") or "Your team", []).append(
                        (e.get("name") or "?", round(satpct)))
            for store, people in low_by_store.items():
                people.sort(key=lambda x: x[1])
                who = ", ".join(f"{n} ({p}%)" for n, p in people[:6])
                _insert_alert(c, 'Low employee satisfaction',
                    f"{len(people)} employee(s) at {store} are below 60% satisfaction and "
                    f"have been hired 5+ days — they're at risk of resigning. Review their "
                    f"demands (pay, hours, work environment): {who}.",
                    f"{len(people)} employee(s) at risk", last_day, store)
        except Exception as _ex:
            print(f"  [alert satisfaction] skipped: {_ex}")

    # CFO — paying rent on a CLOSED business (possible cash leak).
    if _hsg:
        try:
            from BA_hsg_reader import extract_buildings
            closed_names = {(b.get('name') or '').strip().lower()
                            for b in settings.get('businesses', []) if b.get('closed_day')}
            if closed_names:
                for b in extract_buildings(_hsg):
                    bn = (b.get('business_name') or '').strip().lower()
                    if bn and bn in closed_names and (b.get('rent_per_day') or 0) > 0:
                        _insert_alert(c, 'Rent on a closed business',
                            f"You're still paying rent (${b.get('rent_per_day'):,.0f}/day) at "
                            f"{b.get('business_name')} — a business you've marked closed. If the "
                            f"lease is really terminated this may be stale; if not, it's a cash leak. "
                            f"Verify the lease in-game.",
                            f"${b.get('rent_per_day'):,.0f}/day", last_day, b.get('business_name'))
        except Exception as _ex:
            print(f"  [alert rent-leak] skipped: {_ex}")

    # 6.9 COO — excessive finished-goods stock vs weekly sales (≥ 4 weeks' supply).
    if _hsg:
        try:
            from BA_hsg_reader import extract_stock, extract_buildings
            import json as _json2
            names2 = {}
            _cp2 = os.path.join(TOOL_DIR, "BA_item_catalog.json")
            if os.path.exists(_cp2):
                for k, v in _json2.load(open(_cp2, encoding="utf-8")).get("items", {}).items():
                    names2[int(k)] = (v.get("name") if isinstance(v, dict) else v)
            mine = {(b.get('name') or '').strip().lower() for b in settings.get('businesses', [])
                    if not b.get('closed_day')}
            stock = extract_stock(_hsg)
            bldgs = {(x.get('street_id'), x.get('street_number')): x for x in extract_buildings(_hsg)}
            tot_stock = {}
            for key, items in stock.items():
                b = bldgs.get(key)
                if b and (b.get('business_name') or '').strip().lower() in mine:
                    for iid, q in items.items():
                        tot_stock[iid] = tot_stock.get(iid, 0) + q
            if tot_stock and retail:
                win0 = max(1, last_day - 6)
                ph = ",".join("?" * len(retail))
                weekly = {iid: q for iid, q in c.execute(
                    f"SELECT item_id, SUM(qty) FROM daily_item_sales "
                    f"WHERE day BETWEEN ? AND ? AND business IN ({ph}) GROUP BY item_id",
                    (win0, last_day, *retail)).fetchall()}
                over = []
                for iid, st_q in tot_stock.items():
                    wk = weekly.get(iid, 0) or 0
                    if wk >= 7 and st_q >= wk * 4:        # only items that actually sell
                        over.append((iid, st_q, st_q / wk))
                over.sort(key=lambda x: -x[2])
                if over:
                    lst = ", ".join(f"{names2.get(iid, '#'+str(iid))} ({wk:.0f} wks' supply)"
                                    for iid, _s, wk in over[:6])
                    _insert_alert(c, 'Excessive stock vs weekly sales',
                        f"{len(over)} product(s) have 4+ weeks of stock at current sales — "
                        f"consider reducing production or opening another store that sells them: {lst}.",
                        f"{len(over)} item(s) overstocked", last_day, None)
        except Exception as _ex:
            print(f"  [alert excess-stock] skipped: {_ex}")

    # COO — store staffed but no revenue for the last 3 completed days.
    if _hsg and last_day and last_day >= 9:
        try:
            from BA_hsg_reader import extract_employees
            staffed = {e.get("store") for e in extract_employees(_hsg) if e.get("store")}
            d3 = [last_day - 2, last_day - 1, last_day]
            for biz in retail:
                if biz not in staffed:
                    continue
                # require it to have been operating a while (opened ≥7 days ago)
                opened = next((b.get('opened_day') for b in settings.get('businesses', [])
                               if b.get('name') == biz), None)
                if opened is not None and (last_day - opened) < 7:
                    continue
                revs = [biz_data.get(biz, {}).get(d, {}).get('revenue', None) for d in d3]
                if all(r is not None and r == 0 for r in revs):
                    _insert_alert(c, 'Store staffed but no revenue',
                        f"{biz} is staffed but recorded $0 revenue for the last 3 days "
                        f"(days {d3[0]}–{d3[2]}). Check inventory, opening hours and that "
                        f"workstations are actually staffed.",
                        f"$0 revenue · days {d3[0]}–{d3[2]}", last_day, biz)
        except Exception as _ex:
            print(f"  [alert zero-revenue] skipped: {_ex}")

    # CEO — empire portfolio: strongest & weakest retail store by weekly profit
    # (only stores with a fair sample: operating ≥ 14 days).
    try:
        wk0 = max(1, last_day - 6)
        opened_map = {b.get('name'): b.get('opened_day')
                      for b in settings.get('businesses', [])}
        perf = []
        for biz in retail:
            op = opened_map.get(biz)
            if op is not None and (last_day - op) < 14:
                continue
            prof = sum(biz_data.get(biz, {}).get(d, {}).get('profit', 0)
                       for d in range(wk0, last_day + 1))
            if prof != 0:
                perf.append((biz, prof))
        if len(perf) >= 3:
            perf.sort(key=lambda x: x[1])
            worst, best = perf[0], perf[-1]
            _insert_alert(c, 'Empire portfolio: best & worst store',
                f"Over the last 7 days your strongest store is {best[0]} "
                f"(${best[1]:,.0f} gross profit) and your weakest is {worst[0]} "
                f"(${worst[1]:,.0f}). Consider scaling what works and reviewing — or "
                f"closing — persistent laggards.",
                f"best ${best[1]:,.0f} · worst ${worst[1]:,.0f}", last_day, None)
    except Exception as _ex:
        print(f"  [alert portfolio] skipped: {_ex}")

    # 6.2 CFO — daily loan interest is a big share of daily profit (>3%).
    if _hsg:
        try:
            from BA_hsg_reader import extract_loans
            li = extract_loans(_hsg)
            di = li.get("daily_interest") or 0
            if di > 0:
                pdays = []
                for d in range(min_d, last_day + 1):
                    dp = sum(biz_data.get(b, {}).get(d, {}).get('profit', 0) for b in retail)
                    if dp:
                        pdays.append(dp)
                avg_profit = (sum(pdays) / len(pdays)) if pdays else 0
                pct = (di / avg_profit * 100) if avg_profit > 0 else None
                if avg_profit <= 0 or (pct is not None and pct > 3):
                    pct_txt = f"{pct:.1f}% of your ~${avg_profit:,.0f}/day profit" if pct is not None \
                        else "more than your business is currently making in profit"
                    _insert_alert(c, 'Loan interest heavy vs profit',
                        f"Your loans cost ${di:,.0f}/day in interest — that's {pct_txt}. "
                        f"Outstanding ${li.get('outstanding',0):,.0f}. Paying down debt when you "
                        f"have spare cash would cut this daily drag.",
                        f"${di:,.0f}/day interest", last_day, None)
        except Exception as _ex:
            print(f"  [alert loan-interest] skipped: {_ex}")

    # 6.3 CFO — being charged negative interest on idle cash → invest the surplus.
    try:
        nlo = max(1, last_day - 13)
        row = c.execute(
            "SELECT COUNT(*), COALESCE(SUM(amount),0) FROM transactions "
            "WHERE category='Bank Negative Interest Rate' AND day BETWEEN ? AND ?",
            (nlo, last_day)).fetchone()
        if row and row[0] and abs(row[1] or 0) > 0:
            charged = abs(row[1])
            _insert_alert(c, 'Negative interest on idle cash',
                f"You were charged ${charged:,.0f} in bank negative-interest over the last "
                f"{last_day - nlo + 1} days — the bank penalises hoarded cash. Put the surplus "
                f"to work (low-risk investments, paying down loans, or reinvesting in the "
                f"business) to stop the leak.",
                f"${charged:,.0f} charged recently", last_day, None)
    except Exception as _ex:
        print(f"  [alert neg-interest] skipped: {_ex}")

    # 6.10 CCO — stores where a high share of visitors leave without buying.
    # paying = Σ hour_breakdown; entrants = total_customers; browse = entrants−paying.
    if _hsg:
        try:
            from BA_hsg_reader import read_hsg_file
            bn = [b['name'] for b in settings.get('businesses', [])
                  if (b.get('type') or '').lower() not in ('apartment', 'residential')]
            hd = read_hsg_file(_hsg, bn)
            win0 = max(1, last_day - 6)
            for biz, bd in (hd.get('businesses') or {}).items():
                if biz not in retail:
                    continue
                entr = paying = 0
                for e in bd.get('order_history', []):
                    if win0 <= (e.get('day') or 0) <= last_day:
                        entr += (e.get('total_customers') or 0)
                        paying += sum(cv for _h, cv in (e.get('hour_breakdown') or []))
                if entr >= 50 and entr > paying:
                    ratio = (entr - paying) / entr
                    if ratio >= 0.25:
                        _insert_alert(c, 'High browse-only customers',
                            f"At {biz}, {round(ratio*100)}% of visitors left without buying over the "
                            f"last week ({entr - paying} browse-only of {entr} entrants). High walk-aways "
                            f"usually mean prices are too high, shelves are empty, or satisfaction is low "
                            f"— review pricing, stock and staffing.",
                            f"{round(ratio*100)}% browse-only", last_day, biz)

            # 6.5 / 6.6 CCO — opening-hours tuning, from the same hourly data plus
            # each store's open/close hours (schedule_snapshots). Weekdays only.
            opens = {}
            for b2, oh, ch2 in c.execute(
                    "SELECT business, MIN(open_hour), MAX(close_hour) FROM schedule_snapshots "
                    "WHERE is_open=1 AND open_hour IS NOT NULL GROUP BY business").fetchall():
                opens[b2] = (oh, ch2)
            extend, deadhrs = [], []
            for biz, bd in (hd.get('businesses') or {}).items():
                if biz not in retail or biz not in opens:
                    continue
                oh, ch2 = opens[biz]
                if oh is None or ch2 is None or ch2 <= oh:
                    continue
                perhr = {}   # hour -> [customers per weekday]
                for e in bd.get('order_history', []):
                    d = e.get('day') or 0
                    if not (win0 <= d <= last_day) or ((d - 1) % 7) >= 5:
                        continue            # weekdays (Mon-Fri) only
                    hb = dict(e.get('hour_breakdown') or [])
                    for hr in range(oh, ch2):
                        perhr.setdefault(hr, []).append(hb.get(hr, 0))
                if not perhr:
                    continue
                avg = {hr: sum(v) / len(v) for hr, v in perhr.items()}
                peak = max(avg.values()) if avg else 0
                if peak < 10:
                    continue            # skip low-footfall stores / offices (noise)
                edge = []
                if avg.get(oh, 0) >= 0.25 * peak:
                    edge.append(f"busy at open ({oh}:00)")
                if avg.get(ch2 - 1, 0) >= 0.25 * peak:
                    edge.append(f"busy at close ({ch2}:00)")
                if edge:
                    extend.append(f"{biz} ({', '.join(edge)})")
                dead = sorted(hr for hr, v in perhr.items()
                              if sum(1 for x in v if x < 5) >= 3)
                if dead:
                    deadhrs.append(f"{biz} ({', '.join(f'{h}:00' for h in dead)})")
            if extend:
                _insert_alert(c, 'Stores could extend opening hours',
                    f"{len(extend)} store(s) still see strong traffic at their opening or closing "
                    f"hour (at least 25% of the peak hour) on weekdays — opening earlier or closing "
                    f"later could capture more sales: {'; '.join(extend[:6])}.",
                    f"{len(extend)} store(s)", last_day, None)
            if deadhrs:
                _insert_alert(c, 'Quiet hours worth closing',
                    f"{len(deadhrs)} store(s) have open hours with fewer than 5 customers on 3+ "
                    f"weekdays — consider closing those hours to save wages: {'; '.join(deadhrs[:6])}.",
                    f"{len(deadhrs)} store(s)", last_day, None)
        except Exception as _ex:
            print(f"  [alert hours-tuning] skipped: {_ex}")

    # 6.7 COO — expansion: a category you already run that's under-served in a
    # district (≤2 operating businesses) where you don't yet have one.
    if _hsg:
        try:
            from BA_hsg_reader import extract_buildings
            import json as _jc
            city = {}
            _cityp = os.path.join(TOOL_DIR, "BA_city.json")
            if os.path.exists(_cityp):
                city = _jc.load(open(_cityp, encoding="utf-8"))
            c_b = city.get("buildings", {}); c_nbh = city.get("neighborhoods", {})
            if c_b and c_nbh:
                blds = extract_buildings(_hsg)
                # Only the player's RETAIL/revenue businesses count as expandable
                # "stores" — exclude warehouses, factories and HQ (support units).
                retail_lower = {b.lower() for b in retail}
                # (district, category) -> total operating count + set of districts I'm in per category
                grp = {}
                my_cat_dist = {}      # category -> set(districts I operate it in)
                my_cats = set()
                for b in blds:
                    if not b.get('is_business'):
                        continue
                    cat = b.get('building_type')
                    meta = c_b.get(f"{b.get('street_id')}-{b.get('street_number')}")
                    dist = (c_nbh.get(str(meta.get('neighborhood')), {}) or {}).get('name') if meta else None
                    if not cat or not dist:
                        continue
                    grp[(dist, cat)] = grp.get((dist, cat), 0) + 1
                    if (b.get('business_name') or '').strip().lower() in retail_lower:
                        my_cats.add(cat)
                        my_cat_dist.setdefault(cat, set()).add(dist)
                all_districts = {(c_nbh.get(k, {}) or {}).get('name') for k in c_nbh}
                all_districts.discard(None); all_districts.discard('Global')
                opps = []
                for cat in my_cats:
                    for dist in all_districts:
                        if dist in my_cat_dist.get(cat, set()):
                            continue            # already there
                        n = grp.get((dist, cat), 0)
                        # 1-2 existing competitors = proven demand but under-served.
                        # We skip 0 (a category absent from a district may simply not
                        # suit its demographics — too speculative to suggest).
                        if 1 <= n <= 2:
                            opps.append((dist, cat, n))
                if opps:
                    opps.sort(key=lambda x: x[2])
                    lst = ", ".join(f"{cat} in {dist} ({n} competitor{'s' if n!=1 else ''})"
                                    for dist, cat, n in opps[:6])
                    _insert_alert(c, 'Expansion: under-served districts',
                        f"{len(opps)} spot(s) where a category you already run has only 1–2 competitors "
                        f"in a district you're not in yet — proven demand with room to expand: {lst}.",
                        f"{len(opps)} expansion opportunity(ies)", last_day, None)
        except Exception as _ex:
            print(f"  [alert expansion] skipped: {_ex}")

    # COO — machine-capacity shortfall: you own fewer of a machine type than the
    # production plan needs. Mirrors the Manufacturing tab's per-day capacity calc
    # (Data_Dict §28): each made item's line-hours load onto every machine in its
    # recipe; needed = ceil((Σ hours/operating_days)/operating_hours_day). Only
    # fires when you've declared how many machines you own (machine_counts).
    try:
        import json as _jm, math as _mm
        from collections import defaultdict as _dd, deque as _dq
        mfg = settings.get("manufacturing") or {}
        counts = {k: int(v) for k, v in (mfg.get("machine_counts") or {}).items()
                  if str(v).strip() not in ("", "None")}
        rec_path = os.path.join(TOOL_DIR, "BA_recipes.json")
        if counts and os.path.exists(rec_path):
            recipes = _jm.load(open(rec_path, encoding="utf-8")).get("recipes", {})
            make = set()
            rlp = os.path.join(TOOL_DIR, "BA_item_rules.json")
            if os.path.exists(rlp):
                for k, v in _jm.load(open(rlp, encoding="utf-8")).items():
                    if k.startswith("s_") and v.get("manufacture"):
                        iid = int(k[2:])
                        if str(iid) in recipes:
                            make.add(iid)
            if make:
                rset = set(retail)
                win0 = max(1, last_day - 6)
                byd = _dd(dict)
                for day, biz, iid, qty in c.execute(
                        "SELECT day,business,item_id,qty FROM daily_item_sales "
                        "WHERE day BETWEEN ? AND ?", (win0, last_day)).fetchall():
                    if biz in rset and iid in make:
                        byd[iid][day] = byd[iid].get(day, 0) + (qty or 0)
                def _wk(iid):
                    dm = byd.get(iid)
                    if not dm:
                        return 0
                    best = max(dm.values()); thr = best * 0.15
                    return _mm.ceil(sum(best if q < thr else q for q in dm.values()) * 1.15)
                # topological order (consumer before consumed make-item)
                ch = {m: set() for m in make}; deg = {m: 0 for m in make}
                for m in make:
                    for ing in recipes[str(m)]["ingredients"]:
                        if ing["item"] in make:
                            ch[m].add(ing["item"])
                for m in make:
                    for x in ch[m]:
                        deg[x] += 1
                qd = _dq([m for m in make if deg[m] == 0]); order = []
                while qd:
                    n = qd.popleft(); order.append(n)
                    for x in ch[n]:
                        deg[x] -= 1
                        if deg[x] == 0:
                            qd.append(x)
                order += [m for m in make if m not in order]
                demand = _dd(int)
                for m in make:
                    if _wk(m):
                        demand[m] += _wk(m)
                mhours = _dd(float)
                for m in order:
                    d = demand.get(m, 0)
                    if d <= 0:
                        continue
                    rec = recipes[str(m)]; out_amt = rec.get("output_amount") or 1
                    batches = _mm.ceil(d / out_amt)
                    rate = rec.get("rate_per_hour")
                    if rate:
                        hw = (batches * out_amt) / rate
                        for mt in (rec.get("machines") or []):
                            mhours[mt] += hw
                    for ing in rec["ingredients"]:
                        if ing["item"] in make:
                            demand[ing["item"]] += batches * ing["amount"]
                DOW = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
                sch = mfg.get("operating_schedule")
                hrs = [float(sch.get(d, 0) or 0) for d in DOW] if sch else \
                      [float(mfg.get("operating_hours_per_day", 24) or 0)] * 7
                opd = sum(1 for h in hrs if h > 0) or 7
                ophd = min([h for h in hrs if h > 0] or [24])
                short = []
                for mt, wh in mhours.items():
                    needed = _mm.ceil((wh / opd) / ophd) if ophd > 0 else None
                    owned = counts.get(mt)
                    if owned is not None and needed is not None and owned < needed:
                        short.append((mt, owned, needed))
                if short:
                    short.sort(key=lambda x: -(x[2] - x[1]))
                    lst = ", ".join(f"{mt} (have {o}, need {n})" for mt, o, n in short)
                    _insert_alert(c, 'Machine capacity shortfall',
                        f"Your production plan needs more of {len(short)} machine type(s) than "
                        f"you own — they can't keep up with current sales: {lst}. Add machines "
                        f"or the plan will fall behind (see the Manufacturing tab).",
                        f"{len(short)} machine type(s) short", last_day, None)
    except Exception as _ex:
        print(f"  [alert machine-shortfall] skipped: {_ex}")

    # 6.4 CCO — a workstation staffed on some OPEN weekdays but left completely
    # UNSTAFFED on others (a likely rostering gap). We deliberately don't flag
    # mere hour differences (8h vs 6h) — varying staff with daily demand is
    # normal and would be noise; a station with zero cover on an open day is the
    # actionable case.
    try:
        from collections import defaultdict as _d4
        open_wd = _d4(set)            # business -> {open weekday dows}
        staffed = _d4(lambda: _d4(set))  # business -> ws -> {weekday dows staffed >0}
        for biz, dow, isop, ws, th in c.execute(
                "SELECT business,dow,is_open,workstation_name,total_hours "
                "FROM schedule_snapshots").fetchall():
            if dow is None or dow >= 5:      # weekdays only
                continue
            if isop:
                open_wd[biz].add(dow)
                if ws and (th or 0) > 0:
                    staffed[biz][ws].add(dow)
        issues = _d4(set)
        for biz, wsmap in staffed.items():
            od = open_wd.get(biz, set())
            if len(od) < 2:
                continue
            for ws, days in wsmap.items():
                # staffed on some open weekdays, missing on others
                if days and (od - days):
                    issues[biz].add(ws)
        if issues:
            parts = [f"{biz} ({', '.join(sorted(w))})" for biz, w in list(issues.items())[:6]]
            _insert_alert(c, 'Workstation unstaffed on some weekdays',
                f"{len(issues)} store(s) have a workstation that's staffed on some open weekdays but "
                f"left unstaffed on others — likely a rostering gap (no cover those days): "
                f"{'; '.join(parts)}.",
                f"{len(issues)} store(s)", last_day, None)
    except Exception as _ex:
        print(f"  [alert weekday-gap] skipped: {_ex}")

    # 6.4 (literal) CCO — a workstation whose scheduled HOURS differ from one
    # weekday to another, or between the two weekend days. Broader than the gap
    # alert above (this flags any inconsistency, not just zero-cover days) — for
    # auditing rosters where you expect uniform hours.
    try:
        from collections import defaultdict as _d4b
        hrs_map = _d4b(dict)   # (business, workstation) -> {dow: total_hours}
        for biz, dow, isop, ws, th in c.execute(
                "SELECT business,dow,is_open,workstation_name,total_hours "
                "FROM schedule_snapshots WHERE workstation_name IS NOT NULL").fetchall():
            if isop and ws and th is not None:
                hrs_map[(biz, ws)][dow] = th
        uneven = _d4b(set)
        for (biz, ws), dm in hrs_map.items():
            weekday = [dm[d] for d in range(0, 5) if d in dm]
            weekend = [dm[d] for d in range(5, 7) if d in dm]
            if len(set(weekday)) > 1 or len(set(weekend)) > 1:
                uneven[biz].add(ws)
        if uneven:
            parts = [f"{biz} ({', '.join(sorted(w))})" for biz, w in list(uneven.items())[:6]]
            _insert_alert(c, 'Uneven workstation hours',
                f"{len(uneven)} store(s) have a workstation whose scheduled hours differ between "
                f"weekdays (or between the two weekend days). If that's intentional (busier days get "
                f"more cover) you can ignore it; otherwise even out the roster: {'; '.join(parts)}.",
                f"{len(uneven)} store(s)", last_day, None)
    except Exception as _ex:
        print(f"  [alert uneven-hours] skipped: {_ex}")

    # ── Auto-supersede: collapse "trend-style" alerts ─────────────────────────
    # Some alerts grow over time: a 3-day revenue dip alert (days 60-62) becomes
    # a 4-day dip alert (days 60-63) the next day, making the older entry
    # redundant.  For these trigger types, keep only the alert with the LATEST
    # game_day per business — older overlapping alerts are deleted. The standing
    # "suggestion" alerts (sell-not-make, missing-category) are also kept-latest
    # so they don't pile up a fresh copy every import day.
    TREND_TRIGGERS = ('Revenue falling 3+ consecutive days',
                      'Items you buy that you could manufacture',
                      'Settings: businesses missing a Category',
                      'Business Category differs from the save',
                      'Low employee satisfaction',
                      'Rent on a closed business',
                      'Excessive stock vs weekly sales',
                      'Store staffed but no revenue',
                      'Empire portfolio: best & worst store',
                      'Loan interest heavy vs profit',
                      'Negative interest on idle cash',
                      'High browse-only customers',
                      'Expansion: under-served districts',
                      'Machine capacity shortfall',
                      'Stores could extend opening hours',
                      'Quiet hours worth closing',
                      'Workstation unstaffed on some weekdays',
                      'Uneven workstation hours')
    for trig in TREND_TRIGGERS:
        # Find businesses where multiple alerts of this trigger type exist.
        # Keep the row with the max game_day; delete the rest.
        c.execute("""
            DELETE FROM consultant_alerts
            WHERE trigger_name = ?
              AND id NOT IN (
                SELECT id FROM consultant_alerts a1
                WHERE trigger_name = ?
                  AND game_day = (
                    SELECT MAX(game_day) FROM consultant_alerts a2
                    WHERE a2.trigger_name = a1.trigger_name
                      AND a2.business    = a1.business
                  )
              )
        """, (trig, trig))

    conn.commit()


def _dkey(day, desc, amount, balance):
    """
    Build a dedup key tolerant to the precision difference between the two
    transaction sources for the SAME event:
      - HSG (extract_transactions): amount from float32, balance a float.
      - CSV (EconoView export):     amount to 4 dp, balance an integer.
    The two can disagree in the *cents* (e.g. 124563.35 vs 124563.40) while the
    running balance is identical — so we key on the description plus amount AND
    balance rounded to WHOLE units.  The (per-business / per-employee / per-
    address) description already makes (day, desc) nearly unique; the whole-unit
    balance is the reliable disambiguator for the rare repeated-amount cases
    (e.g. six identical +$500 loan payouts on one day each leave a distinct
    balance).  Rounding to 2 dp was NOT enough — sub-cent source disagreement
    let the same transaction import twice and double-count.
    """
    a = round(float(amount)) if amount is not None else None
    b = round(float(balance)) if balance is not None else None
    return (day, desc, a, b)


def _backup_db(settings):
    """
    v0.98: snapshot BA_data.db (+ BA_settings.json) into Backups/ BEFORE each
    import, ONE snapshot per in-game day, retaining the N most recent days
    (Settings → 'Keep N backups', default 10).  Lets the player revert after a
    bad import or a game-version rollback.  Never blocks the import on failure.
    """
    try:
        retain = int(settings.get("backup_retain", 10) or 10)
        if retain < 1 or not os.path.exists(DB_PATH):
            return
        bdir = os.path.join(TOOL_DIR, "Backups")
        os.makedirs(bdir, exist_ok=True)
        conn = sqlite3.connect(DB_PATH)
        try:
            row = conn.execute("SELECT MAX(day) FROM transactions").fetchone()
        finally:
            conn.close()
        day = row[0] if row and row[0] is not None else 0
        dst = os.path.join(bdir, f"BA_data_day{day:04d}.db")
        if not os.path.exists(dst):          # one snapshot per game-day
            shutil.copy2(DB_PATH, dst)
            sp = os.path.join(TOOL_DIR, "BA_settings.json")
            if os.path.exists(sp):
                shutil.copy2(sp, os.path.join(bdir, f"BA_settings_day{day:04d}.json"))
        # rotate — keep the N most recent DAILY snapshots (zero-padded names sort right)
        snaps = sorted(glob.glob(os.path.join(bdir, "BA_data_day*.db")))
        for old in snaps[:-retain]:
            try:
                os.remove(old)
                sj = old.replace("BA_data_day", "BA_settings_day").replace(".db", ".json")
                if os.path.exists(sj):
                    os.remove(sj)
            except OSError:
                pass
        # v1.1: also bound EVENT backups (e.g. BA_data_<ts>_pre-restore.db created
        # before a Restore). Previously only daily snapshots were pruned, so event
        # backups grew without limit. Keep the N most recent by mtime.
        events = [f for f in glob.glob(os.path.join(bdir, "BA_data_*.db"))
                  if "_day" not in os.path.basename(f)]
        events.sort(key=lambda f: os.path.getmtime(f))
        for old in events[:-retain]:
            try:
                os.remove(old)
            except OSError:
                pass
    except Exception as ex:
        print(f"  [backup] skipped: {ex}")


def do_import(wipe=False):
    settings = load_settings()
    save_dir = (settings.get("save_dir") or "").strip()
    if not save_dir:
        print("save_dir is not configured. Open ⚙ Settings in the dashboard and set "
              "the Save Game Folder path, then save.")
        return 0, "save_dir not set"

    # Auto-populate is deferred until AFTER the CSV import so the sync can
    # query the transactions table for the earliest Rent day per address —
    # otherwise we'd set opened_day to today's HSG day, even for properties
    # rented many in-game days ago.  See sync_businesses_from_hsg().
    autopop_added = []
    autopop_warnings = []

    # v0.97.2: CSV is now OPTIONAL. The HSG queue is the primary source.
    csv_file = os.path.join(save_dir, "Transactions.csv")
    has_csv = os.path.exists(csv_file)

    # v0.98: snapshot the DB before we touch it (one per game-day, rotated).
    _backup_db(settings)

    conn = sqlite3.connect(DB_PATH)
    ensure_schema(conn)
    c = conn.cursor()

    if wipe:
        print("Wiping existing data...")
        c.execute("DELETE FROM transactions")
        c.execute("DELETE FROM daily_summary")
        c.execute("DELETE FROM daily_global")
        conn.commit()
        existing = set()
    else:
        # Re-attribute any transactions that previously imported with a NULL
        # business (e.g. user imported before configuring their businesses in
        # Settings).  Cheap to do — only touches rows that didn't match before,
        # and only updates them when a match exists now.
        orphans = c.execute(
            "SELECT id,day,description,category FROM transactions WHERE business IS NULL"
        ).fetchall()
        reattributed = 0
        for tid, day, desc, cat in orphans:
            biz = extract_business(desc, cat, day, settings)
            if biz:
                c.execute("UPDATE transactions SET business=? WHERE id=?", (biz, tid))
                reattributed += 1
        if reattributed:
            print(f"  Re-attributed {reattributed} previously-orphaned transactions "
                  f"(of {len(orphans)} with no business).")
            conn.commit()

        # v0.97.2: dedup key extended from (day, desc, amount) to include
        # `balance` — the running cash balance immediately AFTER each
        # transaction. Without balance, multiple legitimate same-day records
        # with identical descriptions and amounts (e.g. 6× +$500 Jensen
        # Capital Loan Payout on Day 2) would collapse to a single row.
        # Balance is monotonically meaningful per-event, so it disambiguates
        # them uniquely. Both HSG and CSV record balance the same way.
        existing = {_dkey(r[0],r[1],r[2],r[3]) for r in
                    c.execute("SELECT day,description,amount,balance FROM transactions").fetchall()}

    rows_new = 0; day_min = 99999; day_max = 0; hsg_day_min = 99999
    now = datetime.now().isoformat()

    # ── v0.99: finalized-day lock ───────────────────────────────────────────
    # Days at or below this watermark are FROZEN: the importer never inserts
    # transactions for them again, from any source. This is the conclusive guard
    # against the rolling-window / save-scum recurrence — once a past day has
    # been reviewed (and, where needed, repaired), a later stale CSV or a
    # different save timeline can no longer re-inject conflicting rows and
    # re-double it. New days import exactly as before. 0 = nothing frozen.
    try:
        finalized_through_day = int(settings.get("finalized_through_day", 0) or 0)
    except (TypeError, ValueError):
        finalized_through_day = 0

    # ── v0.97.2: PRIMARY source — HSG Transactions queue ────────────────
    # The HSG carries the player's last ~1,000 transactions in a top-level
    # Queue<Transaction> field.  Same capacity as the CSV's rolling export
    # limit but always current — no manual EconoView Export step.
    hsg_rows_new = 0
    try:
        from BA_hsg_reader import extract_transactions, pick_latest_hsg
        _hsg_path = pick_latest_hsg(save_dir)
        if _hsg_path:
            hsg_tx = extract_transactions(_hsg_path)
            for r in hsg_tx:
                day = r.get('day'); desc = r.get('description')
                amt = r.get('amount'); bal = r.get('balance')
                if day is None or not desc or amt is None:
                    continue
                if day <= finalized_through_day:   # frozen — never re-import
                    continue
                day_min = min(day_min, day); day_max = max(day_max, day)
                hsg_day_min = min(hsg_day_min, day)
                if _dkey(day, desc, amt, bal) in existing:
                    continue
                cat = r.get('category') or 'Other'
                biz = extract_business(desc, cat, day, settings)
                c.execute("""INSERT INTO transactions
                    (imported_at,day,description,category,amount,balance,business)
                    VALUES (?,?,?,?,?,?,?)""",
                    (now, day, desc, cat, amt, bal, biz))
                existing.add(_dkey(day, desc, amt, bal))
                hsg_rows_new += 1
            if hsg_rows_new:
                print(f"  HSG queue: imported {hsg_rows_new} new transaction(s) from save file")
    except Exception as _ex:
        # Never let HSG ingestion failure block the CSV path.
        print(f"  [HSG transactions] skipped: {_ex}")

    # ── v0.97.2: SECONDARY source — CSV (optional, supplements HSG) ─────
    # The CSV may contain older transactions that have already rolled off
    # the HSG queue (saves older than ~1000 transactions worth of activity).
    # Dedupe by (day, desc, amount, balance) prevents double-counting.
    csv_rows_new = 0
    if has_csv:
        with open(csv_file, 'r', encoding='utf-8-sig') as f:
            for row in csv.reader(f):
                if len(row) < 5: continue
                try:
                    desc=row[0].strip(); day=int(row[1]); cat=row[2].strip()
                    amt=float(row[3]);   bal=float(row[4])
                except: continue
                if day <= finalized_through_day:   # frozen — never re-import
                    continue
                # v0.98: the CSV may ONLY fill in days OLDER than the save's
                # window — never overlap days the HSG already covers. A stale CSV
                # exported on a different save-scum branch otherwise injects that
                # branch's records for the overlapping days (different balances →
                # not deduped → double-counted). The save is the single source of
                # truth for the days it contains.
                #
                # v0.99 fix: use STRICTLY-greater (day > hsg_day_min), not >=. The
                # HSG Transaction queue is a fixed ~1000-row FIFO, so its OLDEST
                # day is nearly always TRUNCATED (rolled partway off the back) —
                # e.g. day 85 came in at only 79 of ~290 rows. Excluding the CSV
                # for that day left it permanently partial. Allowing the CSV to
                # supplement just the oldest HSG day completes it; exact-match
                # dedup (day,desc,amount,balance) still prevents same-timeline
                # double-counting. Newer days remain HSG-only as before.
                if hsg_day_min < 99999 and day > hsg_day_min:
                    continue
                day_min = min(day_min, day); day_max = max(day_max, day)
                if _dkey(day, desc, amt, bal) in existing: continue
                biz = extract_business(desc, cat, day, settings)
                c.execute("""INSERT INTO transactions
                    (imported_at,day,description,category,amount,balance,business)
                    VALUES (?,?,?,?,?,?,?)""",
                    (now,day,desc,cat,amt,bal,biz))
                existing.add(_dkey(day,desc,amt,bal)); csv_rows_new += 1
        if csv_rows_new:
            print(f"  CSV (Transactions.csv): imported {csv_rows_new} additional row(s)")

    rows_new = hsg_rows_new + csv_rows_new
    conn.commit()

    # ── v0.97.1: auto-populate businesses from HSG (ADD only) ────────────
    # Runs AFTER the CSV import is committed so we can query the just-
    # imported transactions table to infer each new business's true
    # `opened_day` from the earliest Rent transaction at its address.
    # ADD only — existing entries are never read, modified, or deleted.
    try:
        from BA_settings import sync_businesses_from_hsg as _sync_biz
        from BA_hsg_reader import pick_latest_hsg
        _hsg_for_sync = pick_latest_hsg(save_dir)
        if _hsg_for_sync:
            _sync_result = _sync_biz(settings, _hsg_for_sync, conn=conn)
            autopop_added    = _sync_result.get("added", [])
            autopop_warnings = _sync_result.get("warnings", [])
            if autopop_added:
                save_settings(settings)
                print(f"  Auto-populated {len(autopop_added)} new business(es) "
                      f"from HSG: " +
                      ", ".join(f"{b['name']} @ {b['address']}" for b in autopop_added))
                # Re-attribute any orphan (business=NULL) transactions that
                # now match one of the newly-added businesses. Without this
                # step, the corrected attribution would have to wait for the
                # NEXT import.
                orphans2 = c.execute(
                    "SELECT id, day, description, category FROM transactions "
                    "WHERE business IS NULL"
                ).fetchall()
                reattrib2 = 0
                for tid, day, desc, cat in orphans2:
                    biz = extract_business(desc, cat, day, settings)
                    if biz:
                        c.execute("UPDATE transactions SET business=? WHERE id=?",
                                  (biz, tid))
                        reattrib2 += 1
                if reattrib2:
                    conn.commit()
                    print(f"  Re-attributed {reattrib2} transaction(s) to the "
                          f"newly-added businesses.")
            for _w in autopop_warnings:
                print(f"  [auto-populate] {_w}")
    except Exception as _ex:
        # Never let the auto-populate break the actual import.
        print(f"  [auto-populate] skipped: {_ex}")

    # v0.97.1: always rebuild summaries when the import button is pressed.
    # Previously this only ran when new CSV rows arrived, but settings
    # changes (especially business address mappings) require re-attributing
    # already-imported transactions — otherwise a freshly-added business
    # stays orphaned in daily_summary even though the rent transactions
    # exist in the `transactions` table.  We source the rebuild range from
    # the `transactions` table directly so this covers both newly-imported
    # rows AND any pre-existing rows that need re-attribution. Rebuild is
    # idempotent.
    full_range = conn.execute(
        "SELECT MIN(day), MAX(day) FROM transactions"
    ).fetchone()
    if full_range and full_range[0] is not None:
        rebuild_summaries(conn, full_range[0], full_range[1], settings)

    # ── Snapshot current schedule from save file ──────────────────────────
    hsg_msg = ""
    try:
        from BA_hsg_reader import read_hsg_schedule, pick_latest_hsg
        save_dir = settings.get("save_dir", "").strip()
        if save_dir and os.path.isdir(save_dir):
            # v0.97.1: pick the freshest .hsg (any save mechanism — all are equivalent).
            hsg_path = pick_latest_hsg(save_dir)
            if hsg_path:
                biz_names = [b["name"] for b in settings.get("businesses", [])
                             if b.get("type") != "apartment"]
                # Merge workstation names: settings + BA_item_ids.json
                ws_names = {int(k): v for k, v in
                            settings.get("workstation_names", {}).items()}
                ids_path = os.path.join(TOOL_DIR, "BA_item_ids.json")
                if os.path.exists(ids_path):
                    try:
                        import json as _json
                        with open(ids_path, 'r', encoding='utf-8') as _f:
                            for k, v in _json.load(_f).items():
                                try: ws_names[int(k)] = v
                                except ValueError: pass
                    except Exception: pass
                sched = read_hsg_schedule(hsg_path, biz_names, ws_names)
                snap_day = sched.get("day") or day_max
                _store_schedule_snapshot(conn, snap_day, sched["businesses"])
                hsg_msg = f" Schedule snapshot captured for day {snap_day}."
    except Exception as e:
        print(f"  [HSG schedule] Warning: {e}")

    # ── Snapshot per-day item sales from save file ────────────────────────
    try:
        from BA_hsg_reader import read_hsg_item_sales_by_day, pick_latest_hsg
        save_dir2 = settings.get("save_dir", "").strip()
        if save_dir2 and os.path.isdir(save_dir2):
            hsg_path2 = pick_latest_hsg(save_dir2)
            if hsg_path2:
                biz_names2 = [b["name"] for b in settings.get("businesses", [])
                              if b.get("type") != "apartment"]
                ids_path2 = os.path.join(TOOL_DIR, "BA_item_ids.json")
                _settings_cutoff2 = settings.get("sales_cutoff_day")
                _db_min2 = conn.execute(
                    "SELECT MIN(day) FROM daily_global WHERE total_revenue>0"
                ).fetchone()[0]
                _min_day2 = _settings_cutoff2 if _settings_cutoff2 else _db_min2
                sales_by_day = read_hsg_item_sales_by_day(
                    hsg_path2, biz_names2, min_day=_min_day2)
                c2 = conn.cursor()
                for bname, days_data in sales_by_day.items():
                    for day_num, items in days_data.items():
                        for item_id, sd in items.items():
                            c2.execute("""INSERT OR REPLACE INTO daily_item_sales
                                (day, business, item_id, qty, revenue)
                                VALUES (?,?,?,?,?)""",
                                (day_num, bname, item_id,
                                 sd['qty'], sd['revenue']))
                # Purge data older than 84 days
                if day_max:
                    cutoff = day_max - 84
                    if cutoff > 0:
                        c2.execute("DELETE FROM daily_item_sales WHERE day < ?", (cutoff,))
                conn.commit()
    except Exception as e:
        print(f"  [HSG item sales] Warning: {e}")

    # ── Generate consultant alerts ────────────────────────────────────────
    try:
        _generate_consultant_alerts(conn, settings, day_max)
    except Exception as e:
        print(f"  [Consultant] Warning: {e}")

    conn.close()
    # v0.97.1: append a one-liner about any auto-populated businesses so the
    # player sees what the tool just added on their behalf.
    autopop_msg = ""
    if autopop_added:
        bits = [f"{b['name']} @ {b['address']}" for b in autopop_added]
        autopop_msg = f" Auto-added {len(autopop_added)} business(es) from save file: " + "; ".join(bits) + "."
    if autopop_warnings:
        autopop_msg += " " + " ".join(f"⚠ {w}" for w in autopop_warnings)
    # v0.97.2: surface where each row came from so the player knows the CSV
    # export step is no longer required (or which sources contributed).
    src_msg = ""
    if hsg_rows_new and csv_rows_new:
        src_msg = f" ({hsg_rows_new} from save file, {csv_rows_new} from CSV)"
    elif hsg_rows_new:
        src_msg = " (from save file)"
    elif csv_rows_new:
        src_msg = " (from CSV)"
    if day_max == 0:
        # Nothing imported AND nothing dedup-merged; reflect that cleanly.
        msg = f"No new transactions found.{hsg_msg}{autopop_msg}"
    else:
        day_range = f"day {day_max}" if day_min == day_max else f"days {day_min}–{day_max}"
        msg = f"{rows_new} new transaction(s){src_msg} for {day_range}.{hsg_msg}{autopop_msg}"
    print(f"  {msg}")
    return rows_new, msg


def show_report(days=7):
    conn = sqlite3.connect(DB_PATH)
    c    = conn.cursor()
    md   = c.execute("SELECT MAX(day) FROM daily_global WHERE total_revenue>0").fetchone()[0]
    if not md: print("No data."); conn.close(); return
    mn   = max(1, md-days+1)
    print(f"\nReport — Days {mn} to {md}")
    for r in c.execute("""SELECT day,total_revenue,total_wages,net_cashflow,closing_balance
        FROM daily_global WHERE day BETWEEN ? AND ? ORDER BY day DESC""", (mn,md)).fetchall():
        print(f"  Day {r[0]:3d}  Rev ${r[1]:>10,.0f}  Wages ${r[2]:>9,.0f}  Cash ${r[3]:>9,.0f}  Bal ${r[4]:>9,.0f}")
    conn.close()


if __name__ == '__main__':
    os.makedirs(TOOL_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH); ensure_schema(conn); conn.close()
    ap = argparse.ArgumentParser()
    ap.add_argument('--import',   dest='do_import',   action='store_true')
    ap.add_argument('--reimport', dest='do_reimport', action='store_true')
    ap.add_argument('--report',   action='store_true')
    ap.add_argument('--days',     type=int, default=7)
    args = ap.parse_args()
    if args.do_reimport:
        do_import(wipe=True); show_report(args.days)
    elif args.do_import:
        do_import(); show_report(args.days)
    elif args.report:
        show_report(args.days)
    else:
        print("Usage: py BA_tool.py --import | --reimport | --report [--days N]")
