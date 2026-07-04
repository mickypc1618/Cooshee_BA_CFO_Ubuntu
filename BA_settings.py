"""
BA Settings Manager v4
=======================
All configuration for the BA companion tool.
Settings stored in BA_settings.json — edited via the dashboard Settings tab.

Changes from v3:
  - Added "save_dir" to DEFAULT_SETTINGS so the Customers tab can find the
    game's binary save file (.hsg) to extract customer and satisfaction data.
"""
import json, os, re

# Resolve TOOL_DIR at runtime from this script's location so the tool works
# regardless of where the player extracts it.
TOOL_DIR      = os.path.dirname(os.path.abspath(__file__))
SETTINGS_FILE = os.path.join(TOOL_DIR, "BA_settings.json")

DEFAULT_SETTINGS = {
    "empire_name": "My Empire",

    # CEO Mission & Vision — shown on the CEO's Insight & Alerts page. These are
    # defaults; each player edits their own in the Settings tab.
    "mission": ("Build a diversified retail-and-manufacturing empire across the "
                "city — quality products at fair prices, run lean and profitable, "
                "growing by reinvesting smartly."),
    "vision": ("To be the city's most respected empire: present in every "
               "district, integrated from factory to storefront, and known for "
               "operational excellence."),

    # Path to your game's save folder (the folder containing Recover Midnight.hsg).
    # This is set via the Settings tab in the dashboard.
    # Leave blank if you don't want customer analytics from the save file.
    "save_dir": "",

    "businesses": [
        {
            "name": "My Store",
            "type": "retail",
            "opened_day": 1,
            "closed_day": None,
            "aliases": [],
            "addresses": [{"address": "1 1st Avenue", "from_day": 1, "to_day": None}]
        },
    ],
    "hr_managers": {},

    # COO alert: only suggest manufacturing items in-house once average daily
    # revenue reaches this level. Factories, machines and delivery trucks are a
    # large capital outlay, so starting production before a stable high income
    # risks bankruptcy — the suggestion stays hidden below this threshold.
    "mfg_suggest_min_daily_rev": 330000,

    # Manufacturing capacity configuration (Manufacturing tab → Factory setup).
    # Lets the player describe their factory so the tab can work out whether
    # their machines can keep up with production.
    #
    # A recipe needs a SET of real machines running together (its production
    # line, from the game's machineVisuals — e.g. Clothing = Laser Cutting +
    # Industrial Sewing + Consumer Goods Assembly). Each machine type's load is
    # the sum of line-hours across every made recipe that uses it. The player
    # declares:
    #   operating_hours_per_day — the factory's daily operating window
    #                             (24 = runs 24/7 on a roster).
    #   operating_schedule      — optional per-day override
    #                             {"mon":24,...,"sun":0}; null = uniform.
    #   machine_counts          — how many of each real machine type they own,
    #                             e.g. {"Laser Cutting Machine": 7, ...}.
    #
    # Empty machine_counts = the tab shows the machines NEEDED but can't flag
    # shortfalls until the player enters what they own.
    "manufacturing": {
        "operating_hours_per_day": 24,
        "operating_schedule": None,
        "machine_counts": {},
    },
}


def load_settings():
    if not os.path.exists(SETTINGS_FILE):
        save_settings(DEFAULT_SETTINGS)
        return DEFAULT_SETTINGS.copy()
    try:
        with open(SETTINGS_FILE, 'r', encoding='utf-8') as f:
            s = json.load(f)
        # Add any keys that exist in defaults but not in the saved file
        # (handles upgrades when new settings keys are added)
        for k, v in DEFAULT_SETTINGS.items():
            if k not in s:
                s[k] = v
        return s
    except Exception as e:
        print(f"Warning: Could not load settings: {e}")
        return DEFAULT_SETTINGS.copy()


def save_settings(settings):
    os.makedirs(TOOL_DIR, exist_ok=True)
    with open(SETTINGS_FILE, 'w', encoding='utf-8') as f:
        json.dump(settings, f, indent=2)


# v1.0: map the save's in-game category (businessTypeName → building_type, see
# BA_hsg_reader._BUSINESS_TYPE_NAMES) to the tool's (Type, Category) vocabulary,
# so new businesses auto-populate fully typed/categorised — the player rarely
# has to fill these in. Keyed by lowercased save category. Unmapped categories
# fall back to (retail, "") for the player to set.
SAVE_CATEGORY_MAP = {
    "coffee shop":            ("retail",    "Coffee Shop"),
    "fast food":              ("retail",    "Fast Food Restaurant"),
    "gift shop":              ("retail",    "Gift Shop"),
    "supermarket":            ("retail",    "Supermarket"),
    "jewelry store":          ("retail",    "Jewellery Store"),
    "web development agency":  ("office",    "Web"),
    "clothing store":         ("retail",    "Clothing Store"),
    "liquor store":           ("retail",    "Liquor Store"),
    "law firm":               ("office",    "Legal"),
    "headquarters":           ("office",    "HQ"),
    "warehouse":              ("warehouse", "Warehouse"),
    "florist":                ("retail",    "Florist"),
    "fruit & veg store":      ("retail",    "Fruit and Veg"),
    "graphic designer":       ("office",    "Graphic Design"),
    "nightclub":              ("retail",    "Nightclub"),
    "hairdresser":            ("retail",    "Hair Salon"),
    "gym":                    ("retail",    "Gym"),
    "electronics store":      ("retail",    "Electronics Store"),
    "bookstore":              ("retail",    "Book Store"),
    "factory":                ("warehouse", "Factory"),
    "cinema":                 ("cinema",    "Cinema"),
    "theater":                ("theatre",   "Theatre"),
    "event planning agency":  ("office",    "Event"),
    "travel agency":          ("office",    "Travel"),
    "recruitment agency":     ("office",    "Recruitment"),
}


def map_save_category(building_type):
    """(type, category) for a save building_type, or (None, None) if unmapped."""
    return SAVE_CATEGORY_MAP.get((building_type or "").strip().lower(), (None, None))


def get_businesses_by_type(settings, biz_type, game_day=None):
    """Return business names matching a logical bucket, honouring closed_day.

    Bucketing depends on BOTH `type` and `category`:

      retail bucket (revenue-generating, customer-facing):
        - type in (retail, cinema, theatre)        — any category
        - type == office  AND category != 'HQ'     — Legal / Web / Graphic Design / etc.

      support bucket (no direct customer revenue):
        - type == support                          — legacy data
        - type == office  AND category == 'HQ'     — pure overhead office
        - type == warehouse                        — storage AND factories
                                                     (Factory output feeds the
                                                      player's other businesses;
                                                      it isn't direct revenue)

      apartment bucket (ignored from financial calculations):
        - type in (apartment, residential)

      closed bucket:
        - legacy type == 'closed', OR
        - closed_day has been reached on or before game_day

    A business in the closed bucket is excluded from retail / support / apartment
    on that same day.
    """
    APARTMENT_GROUP = {'apartment', 'residential'}

    def is_revenue_office(btype, category):
        return btype == 'office' and (category or '').lower() != 'hq'

    def in_retail_bucket(btype, category):
        if btype in ('retail', 'cinema', 'theatre'):
            return True
        if is_revenue_office(btype, category):
            return True
        return False

    def in_support_bucket(btype, category):
        if btype == 'support':                  # legacy
            return True
        if btype == 'warehouse':                # Warehouse + Factory both
            return True
        if btype == 'office' and (category or '').lower() == 'hq':
            return True
        return False

    result = []
    for b in settings.get('businesses', []):
        btype = (b.get('type', 'retail') or '').lower()
        category = b.get('category') or ''

        if btype in APARTMENT_GROUP:
            if biz_type == 'apartment':
                result.append(b['name'])
            continue

        closed_day = b.get('closed_day')
        is_closed = (
            btype == 'closed'
            or (closed_day is not None and (game_day is None or game_day >= closed_day))
        )

        if biz_type == 'closed':
            if is_closed:
                result.append(b['name'])
        elif is_closed:
            # closed businesses are NOT in retail / support / apartment buckets
            continue
        elif biz_type == 'retail' and in_retail_bucket(btype, category):
            result.append(b['name'])
        elif biz_type == 'support' and in_support_bucket(btype, category):
            result.append(b['name'])
    return sorted(result)


def get_all_business_names(settings):
    """
    Return dict mapping every known name (current + aliases) to canonical name.
    Used for transaction matching.
    """
    name_map = {}
    for b in settings.get('businesses', []):
        btype = (b.get('type') or '').lower()
        if btype in ('apartment', 'residential'):
            continue
        canonical = b['name']
        name_map[canonical] = canonical
        name_map[canonical.lower()] = canonical
        name_map[canonical.upper()] = canonical
        for alias in b.get('aliases', []):
            aname = alias.get('name', '')
            if aname:
                name_map[aname] = canonical
                name_map[aname.lower()] = canonical
                name_map[aname.upper()] = canonical
    return name_map


def get_all_active_businesses(settings, game_day=None):
    """Return all non-residential, non-closed business names that are OPEN on game_day.
    A business is open if it has at least one address with from_day <= game_day
    (and not yet past closed_day).  When game_day is None, the from_day check is
    skipped so all-time-known businesses are returned.
    """
    result = []
    for b in settings.get('businesses', []):
        btype = (b.get('type') or '').lower()
        if btype in ('apartment', 'residential'):
            continue
        closed_day = b.get('closed_day')
        if closed_day is not None and game_day is not None and game_day >= closed_day:
            continue
        # Day-64 fix: also require that the business was OPEN on game_day
        # (some address.from_day <= game_day).  This prevents costs like
        # HR Training and Health Insurance from being allocated to businesses
        # that hadn't been rented yet.
        if game_day is not None:
            addresses = b.get('addresses') or []
            if addresses:
                opened = any((a.get('from_day') or 1) <= game_day for a in addresses)
                if not opened:
                    continue
        result.append(b['name'])
    return result


def resolve_address(address, day, settings):
    """
    Return canonical business name for address on a given day.
    Case-insensitive matching.
    Returns '__ignored__' for residential properties, None if unmapped.
    """
    addr_lower = address.strip().lower()
    for b in settings.get('businesses', []):
        btype = (b.get('type', 'retail') or '').lower()
        canonical = b['name']
        for addr_entry in b.get('addresses', []):
            if addr_entry.get('address', '').strip().lower() != addr_lower:
                continue
            from_d = addr_entry.get('from_day') or 1
            to_d   = addr_entry.get('to_day')
            if day >= from_d and (to_d is None or day <= to_d):
                if btype in ('apartment', 'residential'):
                    return '__ignored__'
                return canonical
    return None


def get_unknown_addresses(settings, conn):
    """Find rent addresses not covered by any mapping for the days they appear.

    Addresses configured as residential/apartment are NEVER flagged: their rent
    is a personal expense (excluded from business analytics), so it never needs
    mapping — even when a stray rent row falls outside the configured day window
    (e.g. a former residence you've since closed, whose rent still appears on an
    earlier/replicated day)."""
    residential = set()
    for b in settings.get('businesses', []):
        if (b.get('type') or '').lower() in ('apartment', 'residential'):
            for a in b.get('addresses', []):
                ad = (a.get('address') or '').strip().lower()
                if ad:
                    residential.add(ad)
    c = conn.cursor()
    rent_rows = c.execute(
        "SELECT DISTINCT description, day FROM transactions WHERE category='Rent'"
    ).fetchall()
    unknown = set()
    for desc, day in rent_rows:
        addr = re.sub(r'\s+Rent$', '', desc.strip(), flags=re.IGNORECASE).strip()
        # Skip non-addresses: a bare "Rent" (street code not in the decode map,
        # so no house number) or anything not starting with a number — the
        # player can't map those, so flagging them is just noise.
        if not addr or not addr[0].isdigit():
            continue
        if addr.lower() in residential:
            continue
        result = resolve_address(addr, day, settings)
        if result is None:
            unknown.add(addr)
    return list(unknown)


def sync_businesses_from_hsg(settings: dict, hsg_path: str, conn=None) -> dict:
    """
    v0.97.1: ADD-only sync of player-operated businesses from the HSG into
    BA_settings.json. Never modifies existing entries; only appends new ones.

    Identifies player-operated buildings by `business_owner_id == characterId`
    (where characterId is the player's own GUID, matching the save folder name).
    Skips residential / apartment building types — those aren't "businesses"
    in the analytics sense.

    Matches against existing settings entries by the `(address)` tuple
    (case-insensitive). The probe v0.97.1 findings showed addresses are the
    natural per-business identifier in this game (no standalone business
    GUID), so identity is anchored on address.

    Returns a result dict:
        {
            "added":   [{"name": str, "address": str, "category_hint": str}],
            "warnings": [str, ...],
        }

    The `settings` dict is mutated in-place — the caller is responsible for
    persisting it via save_settings().

    Safety contract (from FUTURE_FEATURES.md parked feature):
      1. ADD only — existing rows are never read, modified, or deleted.
      2. Defaults are minimal: Type=retail, Category='' (player fills in).
      3. opened_day = current HSG game day (best guess; player can edit).
      4. Apartments / residential buildings are SKIPPED.
      5. If the same address already exists in settings, the building is
         silently ignored (no duplicate).
      6. If a HSG-reported business name already exists in settings under
         a DIFFERENT address, we don't auto-add — we surface a warning so
         the player can decide whether it's a rename, a move, or two
         separate stores with the same name.
    """
    try:
        from BA_hsg_reader import extract_buildings, extract_player_stats
    except Exception as ex:
        return {"added": [], "warnings": [f"HSG reader unavailable: {ex}"]}

    # --- 1. Read player identity + current game day from HSG ----------
    try:
        stats = extract_player_stats(hsg_path)
    except Exception as ex:
        return {"added": [], "warnings": [f"Could not read player stats: {ex}"]}

    player_id   = (stats.get("character_id") or "").strip()
    current_day = stats.get("day") or 1
    if not player_id:
        return {"added": [], "warnings": [
            "Could not read player characterId from HSG — auto-populate skipped."
        ]}

    # --- 2. Read every city building from the HSG ---------------------
    try:
        buildings = extract_buildings(hsg_path)
    except Exception as ex:
        return {"added": [], "warnings": [f"Could not read buildings: {ex}"]}

    # Filter to player-operated, currently-active commercial rentals.
    #
    # v0.97.1 probe finding: the game does NOT set `business_owner_id` to the
    # player's characterId when the player rents a property. Instead, player
    # rentals are identified by a combination of three signals:
    #
    #   1. `last_deposit > 0`            — the player paid a deposit
    #   2. `business_owner_id` is empty  — no NPC operates the property
    #                                       (NPC-occupied buildings always
    #                                       have this set, player ones never)
    #   3. `street_code` is NOT None     — the rental is currently active.
    #                                       When the player terminates a
    #                                       rental, the streetName field is
    #                                       cleared (verified against the
    #                                       known-terminated `10 3rd Street`
    #                                       in the Probe Save).
    #
    # We then skip residential/apartment properties using customer_capacity
    # as the discriminator (apartments = 0, commercial >= ~5).
    player_buildings = []
    skipped_apartments = 0
    for b in buildings:
        if not b.get("last_deposit") or b.get("last_deposit", 0) <= 0:
            continue
        if (b.get("business_owner_id") or "").strip():
            continue   # NPC operates this
        if b.get("street_code") is None and b.get("street_id") is None:
            continue   # terminated rental — streetName cleared
        # customer_capacity == 0 and not is_business → apartment / residential.
        # Commercial properties and warehouses/factories are kept.
        if not b.get("is_business") and (b.get("customer_capacity") or 0) <= 0:
            skipped_apartments += 1
            continue
        if not b.get("address"):
            continue
        player_buildings.append(b)

    if not player_buildings:
        return {"added": [], "warnings": []}

    # --- 3. Build address & name indexes from current settings --------
    existing_addresses = set()
    existing_names = {}
    for b in settings.get("businesses", []):
        nm = (b.get("name") or "").strip().lower()
        if nm:
            existing_names[nm] = b
        for addr_entry in (b.get("addresses") or []):
            addr_norm = (addr_entry.get("address") or "").strip().lower()
            if addr_norm:
                existing_addresses.add(addr_norm)

    added = []
    warnings = []

    # --- 4. ADD-only diff loop ----------------------------------------
    for bldg in player_buildings:
        addr_str  = (bldg.get("address") or "").strip()
        addr_norm = addr_str.lower()
        if not addr_str or not addr_norm:
            continue

        # Skip if address already mapped to any business
        if addr_norm in existing_addresses:
            continue

        # Best-effort name: HSG's BusinessName if set, otherwise fall back
        # to the address itself (player can rename later in Settings).
        biz_name = (bldg.get("business_name") or "").strip() or addr_str

        # Same name at a different address → flag, don't auto-add
        if biz_name.lower() in existing_names:
            warnings.append(
                f"'{biz_name}' is already in Settings at a different address. "
                f"New address in HSG: {addr_str}. Could be a move or a rename — "
                f"add manually or update the existing entry's addresses."
            )
            continue

        cat_hint = bldg.get("building_type") or ""

        # v0.97.1 — infer opened_day from existing transactions. If the player
        # has any prior Rent transactions for this address in the DB, use
        # the earliest day. Otherwise fall back to current_day (best guess
        # for properties rented in the current play session).
        opened_day = current_day
        if conn is not None:
            try:
                row = conn.execute(
                    "SELECT MIN(day) FROM transactions "
                    "WHERE category='Rent' AND description LIKE ?",
                    (f"{addr_str}%",)
                ).fetchone()
                if row and row[0]:
                    opened_day = row[0]
            except Exception:
                pass

        # v1.0: derive Type + Category from the save's in-game category so the
        # player rarely fills them in. Falls back to (retail, "") when unmapped.
        _auto_type, _auto_cat = map_save_category(cat_hint)
        new_biz = {
            "name":        biz_name,
            "type":        _auto_type or "retail",
            "category":    _auto_cat or "",
            "opened_day":  opened_day,
            "closed_day":  None,
            "aliases":     [],
            "addresses": [{
                "address":  addr_str,
                "from_day": opened_day,
                "to_day":   None,
            }],
        }
        settings.setdefault("businesses", []).append(new_biz)
        existing_addresses.add(addr_norm)
        existing_names[biz_name.lower()] = new_biz

        added.append({
            "name":           biz_name,
            "address":        addr_str,
            "category_hint":  cat_hint,
            "opened_day":     opened_day,
            "inferred_from":  "rent_transactions" if (conn is not None and opened_day != current_day) else "current_hsg_day",
        })

    return {"added": added, "warnings": warnings}


if __name__ == '__main__':
    s = load_settings()
    print("Current settings:")
    print(json.dumps(s, indent=2))
