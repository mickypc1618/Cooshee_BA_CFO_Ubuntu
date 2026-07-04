"""
BA HSG Reader v1
================
Reads player business analytics from Big Ambitions binary save files (.hsg).
Extracts per-day customer counts, revenue, hour-by-hour breakdowns, and
satisfaction scores — data not available in the game's Transactions.csv.

Usage:
    from BA_hsg_reader import read_hsg_file, get_latest_hsg

    data = read_hsg_file(path_to_hsg)
    # or:
    data = get_latest_hsg(save_dir, settings)

Returns dict:
    {
        "day": 56,                          # current game day from .meta
        "businesses": {
            "Cooshie 4U II": {
                "order_history": [
                    {
                        "day": 56,
                        "total_customers": 260,
                        "total_revenue": 14338.90,   # may be None for old entries
                        "hour_breakdown": [           # list of (hour, customers)
                            (9, 17), (10, 19), ...
                        ]
                    },
                    ...                              # up to ~16 most recent days
                ],
                "satisfaction": {
                    "customerService": 88,
                    "pricing": 100,
                    "cleanliness": 99,
                    "facility": 100,
                    "overall": 96
                }
            },
            ...
        }
    }

Technical notes:
- The .hsg file is GZip compressed; this module decompresses it in memory.
- Strings in the binary format are UTF-16LE encoded.
- Field values are encoded as int32 (LE) immediately after the UTF-16LE field name.
- Float values (revenue) are IEEE 754 single-precision LE floats.
- Satisfaction scores are integers 0-100.
- The orderHistory list retains ~16 recent days per business.
- Revenue from HSG vs Transactions.csv may differ slightly (different accounting points).
"""

import gzip
import json
import os
import re
import struct

# ---------------------------------------------------------------------------
# Low-level binary helpers
# ---------------------------------------------------------------------------

def _find_utf16(data: bytes, needle_str: str, start: int = 0, end: int = None) -> int:
    needle = needle_str.encode('utf-16-le')
    if end is None:
        end = len(data)
    return data.find(needle, start, end)


def _find_all_utf16(data: bytes, needle_str: str, start: int = 0, end: int = None) -> list:
    needle = needle_str.encode('utf-16-le')
    if end is None:
        end = len(data)
    positions = []
    pos = start
    while True:
        p = data.find(needle, pos, end)
        if p == -1:
            break
        positions.append(p)
        pos = p + 1
    return positions


def _find_field_key(data: bytes, field_name: str, start: int = 0, end: int = None) -> int:
    """Find a field key using its length-prefixed pattern [uint32_LE char_count][UTF-16LE key].
    Far more specific than a bare UTF-16LE search — eliminates false positives from binary data."""
    if end is None:
        end = len(data)
    char_count = len(field_name).to_bytes(4, 'little')
    needle = char_count + field_name.encode('utf-16-le')
    pos = data.find(needle, start, end)
    return pos + 4 if pos != -1 else -1


def _read_int(data: bytes, pos: int) -> int:
    return struct.unpack_from('<i', data, pos)[0]


def _read_float(data: bytes, pos: int) -> float:
    return struct.unpack_from('<f', data, pos)[0]


def _parse_string_value(data: bytes, vp: int) -> str:
    if vp >= len(data):
        return None
    if data[vp] == 0x01:
        off = vp + 1
    elif data[vp] == 0x2d and vp + 1 < len(data) and data[vp + 1] == 0x01:
        off = vp + 2
    else:
        return None
    try:
        slen = struct.unpack_from("<I", data, off)[0]
        if 0 < slen < 300:
            return data[off + 4: off + 4 + slen * 2].decode("utf-16-le", "replace")
    except Exception:
        pass
    return None



# ---------------------------------------------------------------------------
# Business block discovery
# ---------------------------------------------------------------------------

def _find_business_blocks(data: bytes, business_names: list) -> dict:
    """
    For each business name, find:
      - key_pos:        offset of 'BusinessName' field key in that business's block
      - val_pos:        offset of the business name string value
      - orderHistory:   offset of 'orderHistory' field
      - satisfaction:   offset of 'satisfaction' field

    The BusinessName string value is encoded as:
      [0x01][len_uint32_LE][utf-16le_string]
    immediately following the 'BusinessName' key name.
    """
    bname_key_bytes = 'BusinessName'.encode('utf-16-le')
    blocks = {}

    for bname in business_names:
        val_bytes = bname.encode('utf-16-le')
        expected_len = len(bname)

        # Find the first occurrence where the 5-byte header matches
        # [0x01][expected_len as uint32 LE] immediately before the string
        search_start = 0
        found_key = -1
        found_val = -1

        while True:
            val_pos = data.find(val_bytes, search_start)
            if val_pos == -1:
                break
            # Check header 5 bytes before
            if val_pos >= 5:
                header = data[val_pos - 5: val_pos]
                if header[0] == 0x01:
                    enc_len = struct.unpack_from('<i', header, 1)[0]
                    if enc_len == expected_len:
                        # Valid string value — find BusinessName key just before
                        key_pos = data.rfind(bname_key_bytes, max(0, val_pos - 50), val_pos)
                        if key_pos != -1:
                            found_key = key_pos
                            found_val = val_pos
                            break
            search_start = val_pos + 1

        if found_key == -1:
            continue

        # Locate orderHistory for this business.
        #
        # For most businesses the orderHistory key sits within ~75–700 KB after
        # BusinessName, but for businesses inserted late in the game (e.g. a
        # newly rented property) the historical data block can be much further
        # away — Cooshie Cool's was 728 KB out in one observed save.  Several
        # short orderHistory "templates" (city-building stubs with no day
        # entries) may also sit between BusinessName and the real block, so a
        # plain forward search picks the wrong one.
        #
        # Strategy: walk forward up to 2 MB, accept the FIRST orderHistory
        # whose region contains at least one dayNumber key (the signature of
        # a populated entry).  Empty stub blocks are skipped.
        dn_pat   = 'dayNumber'.encode('utf-16-le')
        oh_pat   = 'orderHistory'.encode('utf-16-le')
        oh_pos = -1
        search_end_max = min(len(data), found_key + 2_000_000)
        scan_p = found_key
        while scan_p < search_end_max:
            cand = data.find(oh_pat, scan_p, search_end_max)
            if cand == -1:
                break
            # A real per-day orderHistory block has at least one dayNumber key
            # within the first ~30 KB after it; empty templates do not.
            probe_end = min(cand + 30_000, search_end_max)
            if data.find(dn_pat, cand, probe_end) != -1:
                oh_pos = cand
                break
            scan_p = cand + 1

        # Satisfaction can also sit far from BusinessName for the same reason.
        # Extend the search range to match.
        sat_pos = _find_field_key(data, 'satisfaction', found_key, min(len(data), found_key + 2_000_000))

        blocks[bname] = {
            'key_pos': found_key,
            'val_pos': found_val,
            'orderHistory': oh_pos,
            'satisfaction': sat_pos,
        }

    return blocks


# ---------------------------------------------------------------------------
# Order history extraction
# ---------------------------------------------------------------------------

def _extract_order_history(data: bytes, oh_pos: int, block_end: int) -> list:
    """
    Extract per-day order history entries from a business block.
    Each entry contains: day, total_customers, total_revenue, hour_breakdown.

    Per-entry binary layout (confirmed by hex probe Day 70):
      dayNumber       (int32)
      totalCustomers  (int32)
      itemSales       (list — skipped)
      hourReports     (list of {hour(int), customers(int)})
      totalRevenue    (float32)

    Earlier versions of this parser assumed totalRevenue appeared BEFORE
    dayNumber and used rfind() to locate it.  That produced an off-by-one
    where each day's reported revenue actually came from the previous
    entry's totalRevenue, and the very first entry of every business
    silently returned revenue=None.  The fix is to slice each entry by
    consecutive dayNumber positions and scan FORWARD for its own fields.
    """
    if oh_pos == -1:
        return []

    dn_pat = 'dayNumber'.encode('utf-16-le')
    tc_pat = 'totalCustomers'.encode('utf-16-le')
    tr_pat = 'totalRevenue'.encode('utf-16-le')
    hr_pat = 'hour'.encode('utf-16-le')
    cu_pat = 'customers'.encode('utf-16-le')

    # First pass: locate every legitimate dayNumber position (where the int32
    # value sitting right after the key bytes is a plausible day number).
    dn_positions = []
    p = oh_pos
    while p < block_end:
        p = data.find(dn_pat, p, block_end)
        if p == -1:
            break
        day_val = _read_int(data, p + 9 * 2)   # 'dayNumber' = 9 chars
        if 1 <= day_val <= 9999:
            dn_positions.append((p, day_val))
        p += 1

    # Second pass: each entry occupies the slice from its own dayNumber up to
    # the next entry's dayNumber (or block_end for the last one).  Within that
    # slice the parser searches FORWARD for the entry's own fields.
    entries = []
    for idx, (dn_pos, day_val) in enumerate(dn_positions):
        entry_end = dn_positions[idx + 1][0] if idx + 1 < len(dn_positions) else block_end

        # totalCustomers — always right after dayNumber
        tc_pos = data.find(tc_pat, dn_pos, min(dn_pos + 300, entry_end))
        if tc_pos == -1:
            continue
        tc_val = _read_int(data, tc_pos + 14 * 2)   # 'totalCustomers' = 14 chars

        # totalRevenue — sits AFTER itemSales + hourReports, before next dayNumber
        tr_pos = data.find(tr_pat, tc_pos, entry_end)
        tr_val = None
        if tr_pos != -1:
            raw = _read_float(data, tr_pos + 12 * 2)    # 'totalRevenue' = 12 chars
            if 0 <= raw < 10_000_000:
                tr_val = round(raw, 2)

        # hourReports — pairs of {hour, customers} between totalCustomers and totalRevenue
        hour_search_end = tr_pos if tr_pos != -1 else entry_end
        hour_data = []
        h_pos = tc_pos
        while h_pos < hour_search_end:
            hp = data.find(hr_pat, h_pos, hour_search_end)
            if hp == -1:
                break
            cp = data.find(cu_pat, hp, hp + 100)
            if cp == -1:
                h_pos = hp + 1
                continue
            h_val = _read_int(data, hp + 4 * 2)         # 'hour' = 4 chars
            c_val = _read_int(data, cp + 9 * 2)         # 'customers' = 9 chars
            if 0 <= h_val <= 23 and 0 <= c_val <= 5000:
                hour_data.append((h_val, c_val))
            h_pos = cp + 1

        entries.append({
            'day':             day_val,
            'total_customers': tc_val,
            'total_revenue':   tr_val,
            'hour_breakdown':  hour_data,
        })

    return entries


# ---------------------------------------------------------------------------
# Satisfaction extraction
# ---------------------------------------------------------------------------

def _extract_satisfaction(data: bytes, sat_pos: int, block_end: int) -> dict:
    """
    Extract satisfaction sub-scores from a business block.
    Scores are int32 values 0-100 stored immediately after each field name.
    """
    if sat_pos == -1:
        return {}

    search_end = min(sat_pos + 600, block_end)
    scores = {}
    for field in ('customerService', 'pricing', 'cleanliness', 'facility', 'overall'):
        fp = _find_utf16(data, field, sat_pos, search_end)
        if fp != -1:
            field_end = fp + len(field) * 2
            val = _read_int(data, field_end)
            if 0 <= val <= 100:
                scores[field] = val
    return scores


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def read_hsg_file(hsg_path: str, business_names: list = None,
                  meta_path: str = None) -> dict:
    """
    Parse a Big Ambitions .hsg save file and return business analytics.

    Args:
        hsg_path:       Path to the .hsg file (GZip compressed binary).
        business_names: List of canonical business names to extract.
                        If None, uses all non-apartment businesses.
        meta_path:      Path to the .hsg.meta JSON file. If None, tries
                        hsg_path + '.meta'.

    Returns:
        dict with keys 'day' (int) and 'businesses' (dict of business data).
    """
    # Read and decompress
    with open(hsg_path, 'rb') as f:
        raw = f.read()
    try:
        data = gzip.decompress(raw)
    except Exception as e:
        raise ValueError(f"Failed to decompress {hsg_path}: {e}")

    # Read game day from .meta
    game_day = None
    if meta_path is None:
        meta_path = hsg_path + '.meta'
    if os.path.exists(meta_path):
        try:
            with open(meta_path, 'r', encoding='utf-8') as f:
                meta = json.load(f)
            game_day = meta.get('day')
        except Exception:
            pass

    if not business_names:
        return {'day': game_day, 'businesses': {}}

    # Discover blocks
    blocks = _find_business_blocks(data, business_names)

    # Extract data per business
    result = {}
    sorted_names = sorted(blocks.keys(), key=lambda n: blocks[n]['key_pos'])

    for i, bname in enumerate(sorted_names):
        b = blocks[bname]
        oh_pos  = b['orderHistory']
        sat_pos = b['satisfaction']

        # Determine block end: start of next business's key, or sat_pos + buffer
        if i + 1 < len(sorted_names):
            next_key = blocks[sorted_names[i + 1]]['key_pos']
        else:
            next_key = len(data)

        oh_end  = sat_pos if sat_pos != -1 else min(next_key, b['key_pos'] + 700_000)
        sat_end = min(next_key, sat_pos + 100_000) if sat_pos != -1 else b['key_pos']

        order_history = _extract_order_history(data, oh_pos, oh_end)
        satisfaction  = _extract_satisfaction(data, sat_pos, sat_end)

        result[bname] = {
            'order_history': order_history,
            'satisfaction':  satisfaction,
        }

    return {'day': game_day, 'businesses': result}


def get_latest_hsg(save_dir: str, settings: dict) -> dict:
    """
    Find and parse the freshest .hsg save file in the folder.

    v0.97.1 update: previously this preferred `Recover Midnight.hsg` on the
    assumption that it was the only "complete-day" snapshot. v0.97.1 probe
    confirmed that:
      - `Recover Midnight.hsg` is actually written at in-game ~23:11, NOT
        at midnight (so it ALSO contains partial-day data for the current day).
      - All HSG save mechanisms (manual saves, midnight rotation, 5-min
        autosaves) produce structurally identical data, differing only in
        the `Minute` field.
    Conclusion: just pick the freshest .hsg by mtime. The current-day
    exclusion is handled at the analytics layer (see `last_complete_day`
    in BA_server.py).

    Args:
        save_dir:   Path to the SaveGames character folder.
        settings:   BA settings dict (used to get business names).

    Returns:
        Same as read_hsg_file(), or None if no .hsg found.
    """
    hsg_path = pick_latest_hsg(save_dir)
    if hsg_path is None:
        return None

    # Build business name list from settings
    business_names = [
        b['name']
        for b in settings.get('businesses', [])
        if b.get('type') != 'apartment'
    ]

    return read_hsg_file(hsg_path, business_names)


def get_day_summary(hsg_data: dict, day: int) -> dict:
    """
    Extract a summary dict for a specific game day across all businesses.

    Returns:
        {
            "business_name": {
                "total_customers": int,
                "total_revenue": float | None,
                "hour_breakdown": [(hour, customers), ...],
                "satisfaction": {...}   # only in hsg_data, not per-day
            }
        }
    """
    summary = {}
    for bname, bdata in hsg_data.get('businesses', {}).items():
        for entry in bdata.get('order_history', []):
            if entry['day'] == day:
                summary[bname] = {
                    'total_customers': entry['total_customers'],
                    'total_revenue':   entry['total_revenue'],
                    'hour_breakdown':  entry['hour_breakdown'],
                    'satisfaction':    bdata.get('satisfaction', {}),
                }
                break
    return summary


# ---------------------------------------------------------------------------
# CLI diagnostic
# ---------------------------------------------------------------------------

if __name__ == '__main__':
    import sys

    # Standalone test mode — resolve paths from this script's folder and from
    # the player's BA_settings.json (no hardcoded user paths).
    _TOOL_DIR = os.path.dirname(os.path.abspath(__file__))
    SETTINGS_FILE = os.path.join(_TOOL_DIR, "BA_settings.json")

    if not os.path.exists(SETTINGS_FILE):
        print(f"Settings not found: {SETTINGS_FILE}")
        sys.exit(1)

    with open(SETTINGS_FILE, 'r') as f:
        settings = json.load(f)

    SAVE_DIR = (settings.get("save_dir") or "").strip()
    if not SAVE_DIR:
        print("save_dir is not set in BA_settings.json")
        sys.exit(1)

    print(f"Scanning save dir: {SAVE_DIR}")
    result = get_latest_hsg(SAVE_DIR, settings)
    if not result:
        print("No .hsg files found.")
        sys.exit(1)

    print(f"Game day from .meta: {result['day']}")
    print()

    for bname, bdata in sorted(result['businesses'].items()):
        oh = bdata['order_history']
        sat = bdata['satisfaction']
        latest = oh[-1] if oh else None

        print(f"  {bname}")
        if latest:
            rev = f"${latest['total_revenue']:,.2f}" if latest['total_revenue'] else "N/A"
            print(f"    Day {latest['day']}: customers={latest['total_customers']}, revenue={rev}")
            if latest['hour_breakdown']:
                hrs = ', '.join(f"{h}:{c}" for h, c in latest['hour_breakdown'])
                print(f"    Hours: {hrs}")
        if sat:
            scores = ', '.join(f"{k}={v}%" for k, v in sat.items())
            print(f"    Satisfaction: {scores}")
        print()


# ---------------------------------------------------------------------------
# Schedule / Man-hours extraction  (added v2)
# ---------------------------------------------------------------------------

# Default item ID → workstation name mapping.
# Empirically derived from Big Ambitions EA 0.10 save file analysis.
# IDs are game-internal enum values (not stored in .hsg; decoded from asset data).
# Users can extend this via "workstation_names" in BA_settings.json.
DEFAULT_WORKSTATION_NAMES = {
    # ID 16: Cleaning Station employee shifts
    # WorkShift type=0 → Cleaning Station (linked to store-schedule GUID, not furniture GUID)
    # WorkShift type=1 → all other workstations (Cash Register, Security Guard, etc.)
    16:  "Cleaning Station",      # type=0 WorkShifts only
    25:  None,                    # Physical Cleaning Station furniture — no employee shifts
    32:  "Computer Workstation",
    35:  "Cash Register",
    89:  "Workstation (ID:89)",   # unknown — identify via Data Lab
    227: "Workstation (ID:227)",  # likely Hairdresser Chair — confirm via Data Lab
    240: "Workstation (ID:240)",  # likely Head Washing Chair — confirm via Data Lab
    254: "Security Guard Locker",
}


def _extract_schedule(data: bytes, bname: str, blocks: dict,
                      workstation_names: dict) -> list:
    """
    Extract the weekly schedule for one business.

    Scans the scheduleDays block (found just before the BusinessName key in the
    binary save) for all seven ScheduleDay entries (Mon–Sun).  For each day:
      - isOpen flag
      - store opening / closing hour (from type-0 WorkShifts)
      - per-workstation man-hours (from type-1 WorkShifts)

    Returns a list of 7 dicts, one per day-of-week (index 0 = Monday):
        [
            {
                "dow": 0,               # 0=Mon … 6=Sun
                "is_open": True,
                "open_hour": 10,
                "close_hour": 22,
                "workstations": [
                    {"item_id": 35, "name": "Cash Register",
                     "station_count": 2, "total_hours": 20},
                    ...
                ]
            },
            ...
        ]
    """
    if bname not in blocks:
        return []

    b         = blocks[bname]
    key_pos   = b['key_pos']

    # The scheduleDays section lives BEFORE the BusinessName key, in the
    # building registry.  Search backwards up to 100 KB.
    sched_pat    = 'scheduleDays'.encode('utf-16-le')
    sched_search = max(0, key_pos - 150_000)
    sched_pos    = data.rfind(sched_pat, sched_search, key_pos)
    if sched_pos == -1:
        return []

    # itemInstances section lives inside the business block (after key_pos).
    items_start = key_pos
    items_end   = b.get('satisfaction', key_pos + 700_000)
    if items_end == -1:
        items_end = key_pos + 700_000

    # Byte patterns
    start_pat   = 'startingHour'.encode('utf-16-le')
    end_pat     = 'endingHour'.encode('utf-16-le')
    type_pat    = 'type'.encode('utf-16-le')
    ii_pat      = 'itemInstanceId'.encode('utf-16-le')
    iname_pat   = 'itemName'.encode('utf-16-le')
    isopen_pat  = 'isOpen'.encode('utf-16-le')

    # ── Pass 1: collect all WorkShift records from the scheduleDays section ──
    # Limit scan to a window that covers 7 days of schedule data.
    scan_end = min(key_pos, sched_pos + 200_000)

    raw_shifts = []   # list of (sh, eh, shift_type, guid, file_pos)
    pos = sched_pos
    while pos < scan_end:
        sh_pos = data.find(start_pat, pos, scan_end)
        if sh_pos == -1:
            break
        eh_pos = data.find(end_pat,   sh_pos, sh_pos + 200)
        tp_pos = data.find(type_pat,  sh_pos, sh_pos + 500)
        ii_pos = data.find(ii_pat,    sh_pos, sh_pos + 500)

        if all(p != -1 for p in [eh_pos, tp_pos, ii_pos]):
            sh_val   = _read_int(data, sh_pos + 12 * 2)
            eh_val   = _read_int(data, eh_pos + 10 * 2)
            type_val = _read_int(data, tp_pos +  4 * 2)
            ie = ii_pos + 14 * 2
            guid = ''
            if data[ie] == 0x01:
                glen = _read_int(data, ie + 1)
                if 10 <= glen <= 50:
                    try:
                        guid = data[ie + 5: ie + 5 + glen * 2].decode('utf-16-le')
                    except Exception:
                        pass
            if guid and 0 <= sh_val <= 23 and 0 < eh_val <= 24:
                raw_shifts.append((sh_val, eh_val, type_val, guid, sh_pos))
        pos = sh_pos + 1

    if not raw_shifts:
        return []

    # ── Pass 2: build GUID → itemName ID lookup from itemInstances ──────────
    guid_to_id: dict = {}
    for _, _, _, guid, _ in raw_shifts:
        if guid in guid_to_id:
            continue
        gb = guid.encode('utf-16-le')
        gp = items_start
        while gp < items_end:
            p = data.find(gb, gp, items_end)
            if p == -1:
                break
            inp = data.find(iname_pat, p, p + 500)
            if inp != -1:
                val = _read_int(data, inp + 8 * 2)
                if 0 < val < 2000:
                    guid_to_id[guid] = val
                    break
            gp = p + 1

    # ── Pass 3: infer isOpen per day from isOpen fields ─────────────────────
    # isOpen appears 7 times (once per ScheduleDay) in the schedule section.
    is_open_flags = []
    is_open_positions = []
    pos = sched_pos
    while pos < scan_end and len(is_open_flags) < 7:
        ip = data.find(isopen_pat, pos, scan_end)
        if ip == -1:
            break
        val = _read_int(data, ip + 6 * 2)   # 'isOpen' = 6 chars
        is_open_flags.append(bool(val))
        is_open_positions.append(ip)
        pos = ip + 1
    while len(is_open_flags) < 7:
        is_open_flags.append(True)           # default open if not found

    # ── Pass 4: partition shifts into 7 days and aggregate ──────────────────
    # Use isOpen marker positions (Pass 3) to define day boundaries — each
    # isOpen marker is the start of a new ScheduleDay block, so shifts are
    # assigned to the day whose isOpen position precedes them.
    # Falls back to equal-split heuristic if we didn't find 7 isOpen markers.
    if len(is_open_positions) == 7:
        day_boundaries = is_open_positions + [scan_end]
        days_raw = []
        for i in range(7):
            d_start = is_open_positions[i]
            d_end   = is_open_positions[i + 1] if i + 1 < 7 else scan_end
            days_raw.append(
                [(sh, eh, stype, guid)
                 for sh, eh, stype, guid, spos in raw_shifts
                 if d_start <= spos < d_end]
            )
    else:
        # Fallback: equal-split (less accurate when day shift-counts vary)
        n = len(raw_shifts)
        chunk = max(1, n // 7)
        flat = [(sh, eh, st, g) for sh, eh, st, g, _ in raw_shifts]
        days_raw = [flat[i * chunk: (i + 1) * chunk] for i in range(6)]
        days_raw.append(flat[6 * chunk:])

    result = []
    for dow, day_shifts in enumerate(days_raw):
        is_open = is_open_flags[dow] if dow < len(is_open_flags) else True

        open_hour  = None
        close_hour = None
        ws_hours: dict   = {}   # guid → total hours
        ws_types: dict   = {}   # guid → item_id
        # Track all shift times to infer store opening hours
        all_starts = []
        all_ends   = []

        # For type=0 (Cleaning Station) shifts the game includes one store-opening
        # "window" block whose duration equals the full store hours, plus N smaller
        # blocks that are the actual cleaning task allocations.  We must skip exactly
        # ONE occurrence of the maximum-duration type=0 block per day so that only
        # the actual cleaning task hours are counted.
        max_t0_dur = max((eh - sh for sh, eh, st, _ in day_shifts if st == 0), default=0)
        t0_max_excluded = False

        for sh, eh, stype, guid in day_shifts:
            item_id = guid_to_id.get(guid, 0)
            hrs = max(0, eh - sh)
            all_starts.append(sh)  # always track for open_hour / close_hour
            all_ends.append(eh)
            if stype == 0:
                # Skip the store-opening window (the one max-duration type=0 entry).
                # All remaining type=0 blocks are the actual cleaning task allocations.
                if hrs == max_t0_dur and not t0_max_excluded:
                    t0_max_excluded = True
                    continue
                ws_hours[guid] = ws_hours.get(guid, 0) + hrs
                ws_types[guid] = 16          # Cleaning Station (item_id=16)
            else:
                # type=1 = all other workstation employee shifts
                ws_hours[guid] = ws_hours.get(guid, 0) + hrs
                if item_id:
                    ws_types[guid] = item_id

        # Infer store opening hours from earliest/latest shift times
        if all_starts:
            open_hour  = min(all_starts)
            close_hour = max(all_ends)

        # Aggregate per item_id
        # Special case: ID 16 type=0 = opening slot (already excluded by type filter above),
        # ID 16 type=1 = Cleaning Station — keep and group as "Cleaning Station"
        id_hours:  dict = {}
        id_counts: dict = {}
        for guid, hrs in ws_hours.items():
            iid = ws_types.get(guid, 0)
            if iid == 0:                    # skip unresolved GUIDs
                continue
            if iid == 25:                   # physical furniture, no shifts
                continue
            id_hours[iid]  = id_hours.get(iid, 0)  + hrs
            id_counts[iid] = id_counts.get(iid, 0) + 1

        workstations = []
        for iid, total_hrs in sorted(id_hours.items()):
            if iid == 25:
                continue                    # physical-only item, no shifts
            if DEFAULT_WORKSTATION_NAMES.get(iid) is None and iid not in workstation_names:
                continue                    # skip other non-workstation IDs
            name = workstation_names.get(iid) or \
                   DEFAULT_WORKSTATION_NAMES.get(iid) or \
                   f"Workstation (ID:{iid})"
            workstations.append({
                'item_id':       iid,
                'name':          name,
                'station_count': id_counts[iid],
                'total_hours':   total_hrs,
            })

        result.append({
            'dow':         dow,
            'is_open':     is_open,
            'open_hour':   open_hour,
            'close_hour':  close_hour,
            'workstations': workstations,
        })

    return result


def read_hsg_schedule(hsg_path: str, business_names: list,
                      workstation_names: dict = None,
                      meta_path: str = None) -> dict:
    """
    Parse a Big Ambitions .hsg file and return the current weekly schedule
    (opening hours + man-hours per workstation) for each business.

    Args:
        hsg_path:           Path to .hsg file.
        business_names:     List of canonical business names to extract.
        workstation_names:  Optional dict {item_id: name} overriding defaults.
        meta_path:          Path to .hsg.meta; auto-detected if None.

    Returns:
        {
            "day": 57,
            "businesses": {
                "Cooshie Shine": [
                    {
                        "dow": 0,           # Monday
                        "is_open": True,
                        "open_hour": 10,
                        "close_hour": 22,
                        "workstations": [
                            {"item_id": 35, "name": "Cash Register",
                             "station_count": 2, "total_hours": 20},
                            {"item_id": 254, "name": "Cleaning Station",
                             "station_count": 1, "total_hours": 12},
                        ]
                    },
                    ...  # indices 0-6 = Mon-Sun
                ],
                ...
            }
        }
    """
    if workstation_names is None:
        workstation_names = {}

    with open(hsg_path, 'rb') as f:
        raw = f.read()
    import gzip as _gzip
    try:
        data = _gzip.decompress(raw)
    except Exception as e:
        raise ValueError(f"Failed to decompress {hsg_path}: {e}")

    game_day = None
    if meta_path is None:
        meta_path = hsg_path + '.meta'
    if os.path.exists(meta_path):
        try:
            with open(meta_path, 'r', encoding='utf-8') as f:
                meta = json.load(f)
            game_day = meta.get('day')
        except Exception:
            pass

    blocks = _find_business_blocks(data, business_names)

    schedules = {}
    for bname in business_names:
        sched = _extract_schedule(data, bname, blocks, workstation_names)
        if sched:
            schedules[bname] = sched

    return {'day': game_day, 'businesses': schedules}


def read_hsg_layout_items(hsg_path: str, business_names: list,
                          min_day: int = None) -> dict:
    """
    Read all physical item IDs from each business's itemInstances (store layout),
    and item sales from orderHistory.

    Args:
        min_day: If provided, only include item sales from orderHistory entries
                 where dayNumber >= min_day (aligns with the DB import window).

    Returns:
        {
            "layout_items": {
                "Cooshie Shine": {25: 1, 35: 2, 254: 1, ...},  # id -> qty
                ...
            },
            "item_sales": {
                "Cooshie Shine": {42: {"qty": 1093, "revenue": 224304.0}, ...},
                ...
            }
        }
    """
    import struct as _struct
    with open(hsg_path, 'rb') as f:
        raw = f.read()
    import gzip as _gz
    data = _gz.decompress(raw)

    blocks = _find_business_blocks(data, business_names)

    iname_pat   = 'itemName'.encode('utf-16-le')
    amount_pat  = 'amountSold'.encode('utf-16-le')
    price_pat   = 'totalPrice'.encode('utf-16-le')
    oh_pat      = 'orderHistory'.encode('utf-16-le')

    layout_items = {}
    item_sales   = {}

    for bname, block in blocks.items():
        kp  = block['key_pos']
        sat = block.get('satisfaction', kp + 500_000)
        if sat < 0:
            sat = kp + 500_000

        # ── Layout items: count all itemName IDs in the business block ──────
        ids: dict = {}
        pos = kp
        while pos < sat:
            p = data.find(iname_pat, pos, sat)
            if p == -1:
                break
            val = _read_int(data, p + 8 * 2)
            if 0 < val < 2000:
                ids[val] = ids.get(val, 0) + 1
            pos = p + 1
        layout_items[bname] = ids

        # ── Item sales: parse itemSales inside orderHistory ──────────────────
        # Use per-entry scanning to avoid cross-boundary contamination.
        oh_pos = data.find(oh_pat, kp, sat)
        if oh_pos == -1:
            continue
        scan_end  = min(sat, oh_pos + 200_000)
        items_pat2 = 'itemSales'.encode('utf-16-le')
        daynum_pat = 'dayNumber'.encode('utf-16-le')

        # Find each day-entry boundary (one itemSales list per day)
        entry_starts = []
        pos = oh_pos
        while pos < scan_end:
            p = data.find(items_pat2, pos, scan_end)
            if p == -1:
                break
            entry_starts.append(p)
            pos = p + 1

        sales: dict = {}
        for ei, isp in enumerate(entry_starts):
            entry_end = entry_starts[ei + 1] if ei + 1 < len(entry_starts) else scan_end

            # Read dayNumber for this entry (search backwards from itemSales)
            dn_p = data.rfind(daynum_pat, max(oh_pos, isp - 5_000), isp)
            day_val = _read_int(data, dn_p + 9 * 2) if dn_p != -1 else -1  # 'dayNumber'=9 chars

            # Only include entries within the requested day range (if provided)
            if min_day is not None and day_val != -1 and day_val < min_day:
                continue

            # Scan this entry's items only
            pos = isp
            entry_cap = min(entry_end, isp + 100_000)
            while pos < entry_cap:
                p = data.find(iname_pat, pos, entry_cap)
                if p == -1:
                    break
                item_id = _read_int(data, p + 8 * 2)
                ap = data.find(amount_pat, p, p + 300)
                if ap != -1 and 0 < item_id < 2000:
                    amt = _read_int(data, ap + 10 * 2)
                    pp = data.find(price_pat, p, p + 400)
                    if pp != -1:
                        price = _struct.unpack_from('<f', data, pp + 10 * 2)[0]
                        if 0 < amt < 100_000:
                            if item_id not in sales:
                                sales[item_id] = {'qty': 0, 'revenue': 0.0}
                            sales[item_id]['qty']     += amt
                            sales[item_id]['revenue'] += price
                pos = p + 1
        item_sales[bname] = sales

    return {'layout_items': layout_items, 'item_sales': item_sales}


def read_hsg_item_sales_by_day(hsg_path: str, business_names: list,
                                min_day: int = None) -> dict:
    """
    Read per-day item sales from orderHistory for each business.

    Returns:
        {
            "Cooshie Shine": {
                57: {3: {"qty": 120, "revenue": 40.8}, ...},  # day -> item_id -> {qty, revenue}
                56: {...},
                ...
            },
            ...
        }
    """
    import struct as _struct
    with open(hsg_path, 'rb') as f:
        raw = f.read()
    import gzip as _gz
    data = _gz.decompress(raw)

    blocks = _find_business_blocks(data, business_names)

    iname_pat  = 'itemName'.encode('utf-16-le')
    amount_pat = 'amountSold'.encode('utf-16-le')
    price_pat  = 'totalPrice'.encode('utf-16-le')
    oh_pat     = 'orderHistory'.encode('utf-16-le')
    items_pat2 = 'itemSales'.encode('utf-16-le')
    daynum_pat = 'dayNumber'.encode('utf-16-le')

    result = {}

    # Build item name to integer ID mapping from BA_item_catalog.json
    TOOL_DIR = os.path.dirname(os.path.abspath(__file__))
    catalog_path = os.path.join(TOOL_DIR, "BA_item_catalog.json")
    string_to_id_map = {}
    if os.path.exists(catalog_path):
        try:
            with open(catalog_path, 'r', encoding='utf-8') as f_cat:
                cat_data = json.load(f_cat)
                for item_id_str, info in cat_data.get("items", {}).items():
                    try:
                        iid = int(item_id_str)
                    except ValueError:
                        continue
                    names = []
                    if info.get("name"):
                        names.append(info["name"])
                    if info.get("internal"):
                        names.append(info["internal"])
                    for name in names:
                        clean = re.sub(r'[^a-zA-Z0-9]', '', name).lower()
                        if clean:
                            string_to_id_map[clean] = iid
                            string_to_id_map[f"ba:itemname_{clean}"] = iid
        except Exception:
            pass

    def _read_item_id_or_name(val_pos: int) -> int:
        if val_pos >= len(data):
            return -1
        tag = data[val_pos]
        if tag in (0x01, 0x2d, 0x27): # string
            val_str = _parse_string_value(data, val_pos)
            if val_str:
                return string_to_id_map.get(val_str.lower(), -1)
            return -1
        else: # integer
            try:
                return _read_int(data, val_pos)
            except Exception:
                return -1

    for bname, block in blocks.items():
        kp  = block['key_pos']
        sat = block.get('satisfaction', kp + 500_000)
        if sat < 0:
            sat = kp + 500_000

        oh_pos = data.find(oh_pat, kp, sat)
        if oh_pos == -1:
            result[bname] = {}
            continue

        scan_end = min(sat, oh_pos + 200_000)

        entry_starts = []
        pos = oh_pos
        while pos < scan_end:
            p = data.find(items_pat2, pos, scan_end)
            if p == -1:
                break
            entry_starts.append(p)
            pos = p + 1

        biz_days = {}
        for ei, isp in enumerate(entry_starts):
            entry_end = entry_starts[ei + 1] if ei + 1 < len(entry_starts) else scan_end

            dn_p = data.rfind(daynum_pat, max(oh_pos, isp - 5_000), isp)
            day_val = _read_int(data, dn_p + 9 * 2) if dn_p != -1 else -1

            if day_val == -1 or not (1 <= day_val <= 9999):
                continue
            if min_day is not None and day_val < min_day:
                continue

            day_sales = {}
            pos2 = isp
            entry_cap = min(entry_end, isp + 100_000)
            while pos2 < entry_cap:
                p = data.find(iname_pat, pos2, entry_cap)
                if p == -1:
                    break
                item_id = _read_item_id_or_name(p + 8 * 2)
                ap = data.find(amount_pat, p, p + 300)
                if ap != -1 and 0 < item_id < 10000:
                    amt = _read_int(data, ap + 10 * 2)
                    pp = data.find(price_pat, p, p + 400)
                    if pp != -1:
                        price = _struct.unpack_from('<f', data, pp + 10 * 2)[0]
                        if 0 < amt < 100_000:
                            if item_id not in day_sales:
                                day_sales[item_id] = {'qty': 0, 'revenue': 0.0}
                            day_sales[item_id]['qty']     += amt
                            day_sales[item_id]['revenue'] += price
                pos2 = p + 1

            if day_sales:
                biz_days[day_val] = day_sales

        result[bname] = biz_days

    return result




# ---------------------------------------------------------------------------
# Employee extraction — calibrated against save file Recover_Midnight.hsg
# ---------------------------------------------------------------------------
# Binary field format (UTF-16LE serializer):
#   [type_tag 2b][uint32 key_char_count][key_utf16le][value_bytes]
#   type 0x1701 = int32  field
#   type 0x1F01 = float32 field
#   type 0x0101 = sub-object (value = uint32 sub-object size or pointer)
#   name/value pairs for skill arrays: int32 skill_id + float32 skill_value
#
# Key calibration constants (derived from David Matthew, verified against screenshot):
#   ageInDays divisor  = 3759/62  ≈ 60.63  (in-game year ≈ 60.6 game-days)
#   current_game_day   = stored in DayNightCycle.Day field near start of file
#   days_hired_display = current_game_day - dayHired_value

# ---------------------------------------------------------------------------
# Save-file discovery — pick the freshest .hsg in a folder
# ---------------------------------------------------------------------------
# v0.97.1 finding: the game writes four different .hsg files under different
# circumstances, all containing identical data structures (only the `Minute`
# field differs):
#   - `<GameName>.hsg`     — manual "Save and Exit to Desktop"
#   - `Recover Midnight.hsg` — auto-fires at in-game ~23:16–23:24 (NOT midnight)
#   - `Recover #0.hsg` … `Recover #(N-1).hsg` — rotating autosaves every
#                                                N in-game minutes (player-set)
# Picking the freshest one by mtime is correct in every case. The old code
# preferred `Recover Midnight.hsg` specifically; that's no longer accurate
# because newer save mechanisms may be newer than the last midnight rotation.
def pick_latest_hsg(save_dir: str):
    """Return the path to the most-recently-modified .hsg in `save_dir`,
    or None if the folder is missing or contains no .hsg files."""
    import os as _os, glob as _gl
    if not save_dir or not _os.path.isdir(save_dir):
        return None
    cands = _gl.glob(_os.path.join(save_dir, "*.hsg"))
    if not cands:
        return None
    try:
        return max(cands, key=_os.path.getmtime)
    except Exception:
        return None


def _read_days_per_year(data: bytes) -> int:
    """Read the player-set `daysPerYear` int32 from a decompressed HSG.
    Returns None if the field cannot be found.

    The field lives in the world-settings block (~5.27 MB into a typical save).
    It is the canonical source of truth for in-game year length — used as the
    divisor for `ageInDays` → display age. Previously the tool guessed from
    either a hardcoded 60.63 (pre-patch saves) or 365 (post-patch heuristic);
    both were coincidentally correct for specific saves only.

    Per v0.97.1 probe (`archive/probes_v0.98/`): the field is stored as
    `17 01 0B 00 00 00 d.a.y.s.P.e.r.Y.e.a.r <int32 LE>` and ranges 30–360.
    """
    import struct as _st
    key = "daysPerYear".encode("utf-16-le")
    pos = data.find(key)
    if pos == -1:
        return None
    try:
        val = _st.unpack_from("<i", data, pos + len(key))[0]
        if 1 < val < 10000:    # sanity range
            return val
    except Exception:
        pass
    return None


# Skill ID → display name (confirmed from file cross-reference + in-game wages)
SKILL_ID_NAMES: dict = {
    0:  "Customer Service",
    1:  "Cleaning",
    2:  "Lawyer",
    3:  "Purchasing Agent",
    4:  "Logistics Manager",
    5:  "Delivery Driver",
    6:  "Purchasing Agent",
    7:  "HR Manager",
    9:  "Unknown (9)",
    11: "Hair Stylist",
    12: "Security Guard",
    13: "Headhunter",
}

# In-game year length in save-file days.
#
# Big Ambitions changed this scale in an EA patch (around 0.11):
#   - OLD scale: 1 game-year ≈ 60.63 save-file days (David Matthew calibration:
#                ageInDays=3759 for a 62-year-old NPC on Day 59 → 3759/62 ≈ 60.63).
#   - NEW scale: ageInDays is real game-days lived, so 1 game-year = 365 days
#                (typical adult NPC has ageInDays ≈ 10,000–25,000).
#
# We auto-detect which scale a save uses by sampling the median ageInDays of
# the NPCs we read.  See _pick_age_divisor() below.
_AGE_DIVISOR_OLD: float = 3759.0 / 62.0   # ≈ 60.63 — pre-patch saves
_AGE_DIVISOR_NEW: float = 365.0            # post-patch saves


def _pick_age_divisor(age_samples: list, days_per_year: int = None) -> float:
    """
    Pick the age divisor for this save.

    v0.97.1 update — preferred path:
      The save itself stores `daysPerYear` (player-set in the New Game menu,
      range 30–360). If we already read it (via `_read_days_per_year`), pass
      it in and we use it directly. This is the correct value for THIS save.

    Heuristic fallback (legacy):
      If `days_per_year` is None or unreadable, fall back to median-NPC
      heuristic: median ageInDays > 7000 → 365 days/year, else 60.63 (the
      pre-patch calibration). This is what previous tool versions did. Both
      hardcoded values were coincidentally correct for specific saves only.
    """
    if days_per_year is not None and 1 < days_per_year < 10000:
        return float(days_per_year)
    if not age_samples:
        return _AGE_DIVISOR_OLD
    valid = sorted(v for v in age_samples if v and v > 0)
    if not valid:
        return _AGE_DIVISOR_OLD
    median = valid[len(valid) // 2]
    return _AGE_DIVISOR_NEW if median > 7000 else _AGE_DIVISOR_OLD

def _read_current_game_day(data: bytes) -> int:
    """Read the current game day from the DayNightCycle header (first 5000 bytes)."""
    import struct as _st
    day_needle = "Day".encode("utf-16-le")  # 6 bytes
    p = 0
    best_day = 1
    while True:
        p = data.find(day_needle, p, 5000)
        if p == -1:
            break
        val = _st.unpack_from("<i", data, p + 6)[0]
        if 1 < val < 10000:
            best_day = val
            break
        p += 1
    return best_day


def extract_employees(hsg_path: str, business_names: list = None,
                      closed_store_names: list = None) -> list:
    """
    Extract employee records for YOUR businesses only, using the two-step
    schedule-GUID method (confirmed correct in Day 59 analysis):

      Step 1 — For each business, read `employeeId` GUIDs from the
               `scheduleDays` block (located ≤150KB before `BusinessName` key).
               Count how many schedule entries each GUID has per store.

      Step 2 — Match each GUID to a `characterData` block by scanning all
               Base64 GUID string values in every NPC block.

    Store assignment resolution (per GUID):
      1. Active stores are always preferred over closed stores.
         (The game enforces one-store-per-employee, but a closed store's
          scheduleDays may still contain residual GUID entries.)
      2. Among stores of the same status, the one with the most schedule
         entries wins (a full weekly schedule has 5–7 entries).

    This correctly handles employees at ALL workstations including:
      - Hairdresser Head Wash (item 240)
      - Security Guard Locker (item 254)
      - Computer (Programmers, HR Managers, Lawyers, Purchasing Agents)

    Returns a list of dicts (one per unique employee):
        guid, name, age, hourly_wage, satisfaction,
        weekly_hours, days_hired, day_hired,
        ft ('FT' | 'PT' | 'Unscheduled'),
        skills {skill_id: pct},
        primary_skill_id, primary_skill_pct,
        weekly_wage_cost,
        store (business name from schedule),
        address_id (residential — not the store)
    """
    import gzip as _gz
    import struct as _st
    import re as _re

    with open(hsg_path, "rb") as f:
        raw = f.read()
    data = _gz.decompress(raw)

    current_day = _read_current_game_day(data)

    # ── Load business names from settings if not provided ──────────────────
    if business_names is None:
        import os as _os, json as _json
        tool_dir = _os.path.dirname(_os.path.abspath(__file__))
        settings_path = _os.path.join(tool_dir, "BA_settings.json")
        if _os.path.exists(settings_path):
            with open(settings_path, "r", encoding="utf-8") as f:
                settings = _json.load(f)
            business_names = [
                b["name"] for b in settings.get("businesses", [])
            ]
        else:
            business_names = []

    if not business_names:
        return []

    # ── Step 1: collect employeeId GUIDs per store from scheduleDays ────────
    # Day-64 finding: this game build stores employeeId values with the new
    # type tag `27 01` (not 2D 01) AND with VARIABLE LENGTHS — 22, 23, or 24
    # Base64 chars, all ending in `==`. The previous strict 24-char regex
    # dropped 42 of 56 shifts per store on average. Accept 20–22 chars + `==`.
    b64_re      = _re.compile(r'^[A-Za-z0-9+/]{20,22}==$')
    sched_pat   = "scheduleDays".encode("utf-16-le")
    emp_id_key  = "employeeId".encode("utf-16-le")   # 10 chars = 20 bytes
    bname_key   = "BusinessName".encode("utf-16-le")

    def _read_b64_guid(pos: int) -> str:
        """Read [0x01][uint32 len][utf16le] Base64 GUID at pos.  Accepts 22/23/24-char variants."""
        if data[pos] != 0x01:
            return ""
        slen = _st.unpack_from("<I", data, pos + 1)[0]
        if not (10 <= slen <= 30):
            return ""
        try:
            s = data[pos + 5 : pos + 5 + slen * 2].decode("utf-16-le")
            return s if b64_re.match(s) else ""
        except Exception:
            return ""

    # Map: guid → {store_name: count}
    # We count how many schedule entries each GUID has per store, then assign
    # the employee to the store with the MOST entries.  This correctly handles
    # transferred employees: the current store has a full week of entries while
    # the old store retains only residual entries.
    guid_to_counts: dict = {}   # {guid: {store_name: int}}

    for bname in business_names:
        # Locate BusinessName key for this store
        val_bytes    = bname.encode("utf-16-le")
        expected_len = len(bname)
        search_start = 0
        key_pos      = -1
        while True:
            vp = data.find(val_bytes, search_start)
            if vp == -1:
                break
            if vp >= 5:
                hdr = data[vp - 5 : vp]
                if hdr[0] == 0x01 and _st.unpack_from("<i", hdr, 1)[0] == expected_len:
                    kp = data.rfind(bname_key, max(0, vp - 50), vp)
                    if kp != -1:
                        key_pos = kp
                        break
            search_start = vp + 1
        if key_pos == -1:
            continue

        # scheduleDays lives within ~35KB of the BusinessName key in practice
        # (largest observed: Cooshie NewLook at 32,390 bytes). Cap at 60 KB so
        # that an NPC aggregate block 84 KB away is never mistakenly accepted.
        search_window = 60_000
        sched_pos = -1
        candidate = data.rfind(sched_pat, max(0, key_pos - search_window), key_pos)
        while candidate != -1:
            # Check for a foreign BusinessName key between candidate and key_pos
            foreign = data.find(bname_key, candidate + len(sched_pat), key_pos)
            if foreign == -1:
                # No foreign key — this scheduleDays belongs to bname
                sched_pos = candidate
                break
            # Foreign key found: the candidate block precedes another business.
            # Try searching further back (before the candidate).
            candidate = data.rfind(sched_pat, max(0, key_pos - search_window), candidate)

        if sched_pos == -1:
            continue

        # Count all employeeId GUID occurrences in this store's schedule section.
        # An employee working a full week has 5–7 entries here; a residual entry
        # from a transfer produces only 1–2, so counting resolves ambiguity.
        p = sched_pos
        while p < key_pos:
            p = data.find(emp_id_key, p, key_pos)
            if p == -1:
                break
            guid = _read_b64_guid(p + len(emp_id_key))
            if guid:
                if guid not in guid_to_counts:
                    guid_to_counts[guid] = {}
                guid_to_counts[guid][bname] = guid_to_counts[guid].get(bname, 0) + 1
            p += 1

    if not guid_to_counts:
        return []

    # Resolve each GUID to the correct store.
    # Rule 1: active store always beats a closed store — the game enforces
    #         one-store-per-employee, but closed stores' scheduleDays may
    #         retain residual GUID entries after the business shuts down.
    # Rule 2: among stores of the same status, most schedule entries wins
    #         (a full weekly schedule produces 5–7 entries vs 1–2 residuals).
    _closed_set = set(closed_store_names or [])

    guid_to_store: dict = {}
    for guid, store_counts in guid_to_counts.items():
        active  = {s: c for s, c in store_counts.items() if s not in _closed_set}
        closed  = {s: c for s, c in store_counts.items() if s in _closed_set}
        pool    = active if active else closed
        guid_to_store[guid] = max(pool, key=pool.__getitem__)

    all_schedule_guids = set(guid_to_store.keys())

    # ── Step 2: scan characterData blocks, match GUIDs ──────────────────────
    CD_KEY    = "characterData".encode("utf-16-le")
    NAME_KEY  = "name".encode("utf-16-le")
    AGE_KEY   = "ageInDays".encode("utf-16-le")
    WAGE_KEY  = "hourlyWage".encode("utf-16-le")
    ADDR_KEY  = "assignedAddress".encode("utf-16-le")
    SAT_KEY   = "satisfaction".encode("utf-16-le")
    HRS_KEY   = "assignedWeeklyHours".encode("utf-16-le")
    DHIRE_KEY = "dayHired".encode("utf-16-le")
    VALUE_KEY = "value".encode("utf-16-le")

    def _ri(needle: bytes, s: int, e: int):
        p = data.find(needle, s, e)
        return _st.unpack_from("<i", data, p + len(needle))[0] if p != -1 else None

    def _rf(needle: bytes, s: int, e: int):
        p = data.find(needle, s, e)
        return _st.unpack_from("<f", data, p + len(needle))[0] if p != -1 else None

    def _rs(s: int, e: int):
        """Read name string: [0x01][uint32 len][utf16le] after NAME_KEY."""
        p = data.find(NAME_KEY, s, e)
        if p == -1:
            return None
        after = data[p + len(NAME_KEY):]
        if not after or after[0] != 0x01:
            return None
        slen = _st.unpack_from("<I", after, 1)[0]
        if not (0 < slen < 200):
            return None
        return after[5 : 5 + slen * 2].decode("utf-16-le", "replace")

    # NPC structure (Day-64 finding): each NPC in the file is laid out as
    #   { "id": <GUID>, "characterData": { name, age, wages, skills, ... } }
    # The `id` field uses the new `27 01` string-type tag and appears IMMEDIATELY
    # BEFORE the `characterData` key (within ~120 bytes).  This id IS the
    # canonical employee identifier referenced by `employeeId` in shifts.
    #
    # Previous code scanned ALL Base64-looking strings inside the characterData
    # block and took the first match — but characterData contains many other
    # GUIDs (variantId, colorId, assignedHrManagerPlanId, family references)
    # so the first match was often the wrong NPC.  The correct match is the
    # NPC's own `id` field.
    ID_PATTERN = b"\x27\x01" + _st.pack("<I", 2) + "id".encode("utf-16-le")

    def _read_npc_id(cd_p: int) -> str:
        """Find and read the `id` GUID that immediately precedes a characterData key."""
        pos = data.rfind(ID_PATTERN, max(0, cd_p - 126), cd_p)
        if pos == -1:
            return ""
        after = pos + len(ID_PATTERN)
        if data[after] != 0x01:
            return ""
        slen = _st.unpack_from("<I", data, after + 1)[0]
        if not (10 <= slen <= 30):
            return ""
        try:
            s = data[after + 5 : after + 5 + slen * 2].decode("utf-16-le")
            return s if b64_re.match(s) else ""
        except Exception:
            return ""

    # Collect characterData positions
    cd_positions: list = []
    p = 0
    while True:
        p = data.find(CD_KEY, p)
        if p == -1:
            break
        cd_positions.append(p)
        p += 1

    employees: list = []
    seen_guids: set = set()
    age_samples: list = []   # collected during loop, used to auto-pick divisor

    for i, cpos in enumerate(cd_positions):
        npos = cd_positions[i + 1] if i + 1 < len(cd_positions) else cpos + 8000

        # Read the NPC's own id GUID (precedes the characterData key)
        matched_guid = _read_npc_id(cpos)
        if not matched_guid or matched_guid not in all_schedule_guids:
            continue
        if matched_guid in seen_guids:
            continue
        seen_guids.add(matched_guid)

        store = guid_to_store[matched_guid]

        # Read employee fields
        name    = _rs(cpos, cpos + 100)
        if not name:
            continue

        # Store the raw ageInDays for later — actual age depends on which scale
        # the save uses (60.63 days/year on pre-patch saves, 365 on post-patch).
        # We resolve this once after the loop using the median of all samples.
        age_raw = _ri(AGE_KEY,   cpos, cpos + 300)
        if age_raw:
            age_samples.append(age_raw)

        wage_f  = _rf(WAGE_KEY,  cpos, npos)
        addr    = _ri(ADDR_KEY,  cpos, npos)
        sat_f   = _rf(SAT_KEY,   cpos, npos)
        hrs     = _ri(HRS_KEY,   cpos, npos) or 0
        d_hired = _ri(DHIRE_KEY, cpos, npos)

        wage_int   = int(wage_f)              if wage_f  is not None else None
        sat        = round(sat_f)             if sat_f   is not None else None
        days_hired = (current_day - d_hired)  if d_hired is not None else None
        ft_status  = "FT" if hrs >= 35 else ("PT" if hrs > 0 else "Unscheduled")

        # Skills
        skills: dict = {}
        vp = cpos
        while True:
            vp = data.find(VALUE_KEY, vp, npos)
            if vp == -1:
                break
            np2 = data.rfind(NAME_KEY, vp - 60, vp)
            if np2 != -1:
                skill_id  = _st.unpack_from("<i", data, np2 + len(NAME_KEY))[0]
                skill_val = _st.unpack_from("<f", data, vp  + len(VALUE_KEY))[0]
                if 0 <= skill_id < 20 and 0.0 < skill_val <= 100.0:
                    skills[skill_id] = round(skill_val, 1)
            vp += 1

        primary_id  = max(skills, key=lambda k: skills[k]) if skills else None
        primary_pct = round(skills[primary_id], 1) if primary_id is not None else None
        weekly_cost = (wage_int * hrs) if wage_int and hrs else 0

        employees.append({
            "guid":              matched_guid,
            "name":              name,
            "_age_raw":          age_raw,   # resolved below into "age"
            "hourly_wage":       wage_int,
            "address_id":        addr,
            "satisfaction":      sat,
            "weekly_hours":      hrs,
            "days_hired":        days_hired,
            "day_hired":         d_hired,
            "ft":                ft_status,
            "skills":            skills,
            "primary_skill_id":  primary_id,
            "primary_skill_pct": primary_pct,
            "weekly_wage_cost":  weekly_cost,
            "store":             store,
        })

    # Resolve age using the player-set daysPerYear from the world-settings
    # block.  Falls back to the legacy median-NPC heuristic if the field
    # cannot be read for any reason (e.g. corrupted save, unexpected layout).
    days_per_year = _read_days_per_year(data)
    age_divisor   = _pick_age_divisor(age_samples, days_per_year=days_per_year)
    for e in employees:
        raw = e.pop("_age_raw", None)
        e["age"] = round(raw / age_divisor) if raw else None

    return employees



# ---------------------------------------------------------------------------
# Cargo price extraction
# ---------------------------------------------------------------------------
# cargoInstances records store items physically present in player locations
# (store shelves, warehouses). Each record contains:
#   itemName  → int64 item ID (same IDs as purchase order system)
#   amount    → int32 units in this stack
#   pricePerUnit → float32 wholesale price paid when this batch was received
#
# Byte layout (confirmed from hex dump Day 63 save):
#   [2b type_tag][4b key_len=8][16b "itemName"][8b int64 item_id]
#   [2b type_tag][4b key_len=6][12b "amount"][4b int32 qty]
#   [2b type_tag][4b key_len=12][24b "pricePerUnit"][4b float32 price]

def extract_cargo_prices(hsg_path: str) -> dict:
    """
    Scan all cargoInstances in the save file and return the average per-unit
    wholesale price paid for each item currently in stock.

    Returns:
        {item_id (int): avg_price (float), ...}
        Only items with at least one cargo record are included.
        Items currently out of stock will not appear.
    """
    import gzip as _gz
    import struct as _st

    with open(hsg_path, "rb") as f:
        raw = f.read()
    data = _gz.decompress(raw)

    def _lp(s: str) -> bytes:
        return len(s).to_bytes(4, "little") + s.encode("utf-16-le")

    ppu_needle  = _lp("pricePerUnit")
    item_needle = _lp("itemName")
    amt_needle  = _lp("amount")

    ppu_key_len  = len(ppu_needle)   # 28 bytes
    item_key_len = len(item_needle)  # 20 bytes
    amt_key_len  = len(amt_needle)   # 16 bytes

    # Accumulate (item_id -> list of prices)
    price_buckets: dict = {}

    pos = 0
    end = len(data)
    while pos < end:
        p = data.find(ppu_needle, pos, end)
        if p == -1:
            break

        val_pos = p + ppu_key_len
        if val_pos + 4 > end:
            pos = p + 1
            continue
        ppu_val = _st.unpack_from("<f", data, val_pos)[0]
        if ppu_val <= 0.0 or ppu_val > 10_000.0:
            pos = p + 1
            continue

        # Search backward up to 300 bytes for the most recent itemName key
        window_start = max(0, p - 300)
        seg = data[window_start:p]

        ip = -1
        sp = 0
        while True:
            fp = seg.find(item_needle, sp)
            if fp == -1:
                break
            ip = fp
            sp = fp + 1

        if ip == -1:
            pos = p + 1
            continue

        id_pos = ip + item_key_len
        if id_pos + 8 > len(seg):
            pos = p + 1
            continue
        item_id = _st.unpack_from("<q", seg, id_pos)[0]   # int64 LE
        if item_id <= 0 or item_id > 10_000:
            pos = p + 1
            continue

        if item_id not in price_buckets:
            price_buckets[item_id] = []
        price_buckets[item_id].append(ppu_val)

        pos = p + 1

    return {iid: round(sum(v) / len(v), 4) for iid, v in price_buckets.items()}


def extract_stock(hsg_path: str) -> dict:
    """
    Per-building stock levels from cargoInstances. Data_Dictionary §29.

    Each cargoInstances list is nested under a building and preceded by that
    building's `streetName` (int = street_id, same scheme as extract_buildings)
    and `streetNumber` (int). Each element carries itemName (int64) + amount
    (int32). We attribute every stack to (street_id, street_number) so the caller
    can join to the player's buildings and show stock per warehouse/factory/store.

    Returns: { (street_id, street_number): { item_id: qty, ... }, ... }
    """
    import gzip as _gz, struct as _st
    from collections import defaultdict as _dd

    data = _gz.decompress(open(hsg_path, "rb").read())

    def _lp(s): return len(s).to_bytes(4, "little") + s.encode("utf-16-le")
    CI   = "cargoInstances".encode("utf-16-le")
    SNUM = _lp("streetNumber")
    SNAM = _lp("streetName")
    ITEM = _lp("itemName")
    AMT  = _lp("amount")

    # all cargoInstances positions (boundary for each list = the next one)
    ci = []
    p = 0
    while True:
        f = data.find(CI, p)
        if f == -1:
            break
        ci.append(f)
        p = f + 2

    def _int_before(key, anchor, lo=200):
        bp = data.rfind(key, max(0, anchor - lo), anchor)
        return _st.unpack_from("<i", data, bp + len(key))[0] if bp != -1 else None

    out = _dd(lambda: _dd(int))
    for idx, cp in enumerate(ci):
        snum = _int_before(SNUM, cp, 120)
        sid  = _int_before(SNAM, cp, 200)
        if snum is None or sid is None:
            continue
        hi = ci[idx + 1] if idx + 1 < len(ci) else cp + 4000
        q = cp
        while True:
            ip = data.find(ITEM, q, hi)
            if ip == -1:
                break
            iid = _st.unpack_from("<q", data, ip + len(ITEM))[0]
            ap = data.find(AMT, ip, min(ip + 160, hi))
            amt = _st.unpack_from("<i", data, ap + len(AMT))[0] if ap != -1 else 0
            if 0 < iid < 10000 and 0 < amt < 100000000:
                out[(sid, snum)][iid] += amt
            q = ip + len(ITEM)
    return {k: dict(v) for k, v in out.items()}


# ---------------------------------------------------------------------------
# Purchase Order extraction
# ---------------------------------------------------------------------------
# Structure: 'importPartnerships' -> List<ImportPartnership>
# Each ImportPartnership has:
#   - GUID (contract ID)
#   - nextDeliveryDay (int32)
#   - isRepeatingOrder (bool/int32)
#   - isUrgentOrder (bool/int32)
#   - products: List<ImportProduct> with itemName(int32), amount(int32),
#     amountOrderedLastWeek(int32), amountOrderedThisWeek(int32)
#
# Importer identification: matched by item catalog overlap with known importer
# retailPrices sections. Confirmed contract→importer mappings from Day 59 save.
#
# Item ID → display name mappings (confirmed from screenshot + contract cross-ref):
PURCHASE_ORDER_ITEM_NAMES: dict = {
    # ── Calibrated from live purchase orders (Day 61 save, quantity-matched) ──
    # Bluestone Imports catalog (all 14 confirmed)
    3:   "Soda Can",
    13:  "Paper Bag",
    20:  "Gift (Expensive)",
    42:  "Jewelry (Cheap)",
    47:  "Gift (Cheap)",
    274: "Noize Boss Earbuds",
    275: "Rhythm By Tre Headphones",
    315: "Novel",
    316: "Umbrella",
    317: "Motivational Book",
    318: "Technical Manual",
    319: "Picture Book",
    320: "Limited Edition Book",
    565: "Youth Novel",
    # Seaside Internationals catalog (all 5 confirmed)
    105: "Flower (Cheap)",
    106: "Flower (Expensive)",
    177: "Bag of Apples",
    178: "Bag of Oranges",
    179: "Bag of Bananas",
    180: "Bag of Grapes",
    181: "Bag of Strawberries",
    182: "Bag of Lemons",
    246: "Hair Care Product",
    # Seaside catalog extras (not ordered by this player but in catalog)
    26:  "Unknown (26)",
    29:  "Unknown (29)",
    616: "Unknown (616)",
    617: "Unknown (617)",
    619: "Unknown (619)",
    # JetCargo Imports catalog (all 7 confirmed)
    2:   "Hot Dog",
    6:   "Pizza",
    19:  "Burger",
    22:  "French Fries",
    54:  "Salad",
    256: "Ice Cream",
    276: "Chicken Kabob Skewer",
    # JetCargo catalog extras
    44:  "Cup of Tea",
    45:  "Cup of Coffee",
    120: "Energy Drink",
    138: "Soda Can",
    620: "Unknown (620)",
    621: "Unknown (621)",
    # United Ocean Import — Clothing (all 4 confirmed)
    49:  "Clothing (Classic Cheap Male)",
    61:  "Clothing (Classic Cheap Female)",
    63:  "Clothing (Modern Cheap Male)",
    65:  "Clothing (Modern Cheap Female)",
    # Other known items (from game knowledge / other importers)
    62:  "Whiskey",
    64:  "Vodka",
    221: "Wine",
    222: "Vodka Bottle",
    223: "Rum",
    224: "Beer",
    422: "Beer Can",
    615: "Sunglasses",
}

# Known importer class → display name
IMPORTER_CLASS_TO_NAME: dict = {
    'FloristImporters':        'Florist Importers',
    'FruitAndVeggieImporters': 'Fruit & Veggie Importers',
    'CoffeeImporters':         'Coffee Importers',
    'ClothingImporters':       'Clothing Importers',
    'LiquorImporters':         'Liquor Importers',
    'NightclubImporters':      'Nightclub Importers',
    'GeneralImporters':        'General Importers',
    'ElectronicsImporters':    'Electronics Importers',
    'FoodImporters':           'Food Importers',
    'BluestoneImports':        'Bluestone Imports',
    'SeasideInternationals':   'Seaside Internationals',
    'JetcargoImports':         'JetCargo Imports',
    'JetCargo':                'JetCargo Imports',
    'UnitedOceanImport':       'United Ocean Import',
    'GlobalHarvestTraders':    'Global Harvest Traders',
    'AquaticBayCargo':         'Aquatic Bay Cargo',
    'MaritimeFreightLine':     'Maritime Freight Line',
    'LunarTideShipments':      'Lunar Tide Shipments',
}

# Importer item catalogs — calibrated from live contracts (Day 61 save)
# Each set = complete item catalog for that importer (ordered + unordered items)
_IMPORTER_CATALOGS: dict = {
    # Confirmed: Contract 1 (14 items, all qty-matched to user's Bluestone order)
    'BluestoneImports': {3, 13, 20, 42, 47, 274, 275, 315, 316, 317, 318, 319, 320, 565},
    # Confirmed: Contract 2 (16 items in catalog, 5 ordered qty-matched to Seaside order)
    'SeasideInternationals': {3, 13, 26, 29, 105, 106, 177, 178, 179, 180, 181, 182, 246, 616, 617, 619},
    # Confirmed: Contract 3 (15 items, 7 ordered qty-matched to JetCargo order)
    'JetCargo': {2, 3, 6, 13, 19, 22, 44, 45, 54, 120, 138, 256, 276, 620, 621},
    'JetcargoImports': {2, 3, 6, 13, 19, 22, 44, 45, 54, 120, 138, 256, 276, 620, 621},
    # Confirmed: Contract 4 (63-item catalog, 4 clothing items ordered)
    'UnitedOceanImport': {2, 3, 6, 13, 19, 20, 22, 42, 47, 49, 54, 61, 62, 63, 64, 65,
                          105, 106, 177, 179, 221, 222, 223, 224, 246, 256, 274, 275, 276,
                          315, 316, 317, 318, 319, 320, 422, 565, 615},
    # Other importers (from retailPrices extraction — catalog items only, not purchase-order confirmed)
    'LiquorImporters':         {62, 64, 222, 224, 422},
    'NightclubImporters':      {198, 201, 214, 221, 222, 223, 224},
}


def _identify_importer(item_ids: set) -> str:
    """
    Match a contract's item catalog to the most likely importer
    by finding maximum overlap with known importer catalogs.
    Returns the importer class name or 'Unknown Importer'.
    """
    best_imp = 'Unknown Importer'
    best_score = 0
    for imp, catalog in _IMPORTER_CATALOGS.items():
        score = len(item_ids & catalog)
        if score > best_score:
            best_score = score
            best_imp = imp
    return best_imp if best_score > 0 else 'Unknown Importer'


def extract_purchase_orders(hsg_path: str) -> list:
    """
    Extract all active ImportPartnership (purchase order) contracts from a
    Big Ambitions .hsg save file.

    Locates the 'importPartnerships' list, then for each contract reads:
      - nextDeliveryDay
      - isRepeatingOrder
      - isUrgentOrder
      - products: list of {item_id, item_name, order_qty, last_week_qty, this_week_qty}

    Identifies the importer by matching the contract's item catalog against
    known importer product sets (confirmed from save file analysis Day 59).

    Returns a list of dicts:
        importer_class, importer_name, next_delivery_day,
        is_repeating, is_urgent,
        products: [{item_id, item_name, order_qty, last_week_qty, this_week_qty}]
        total_cost_estimate (sum of order_qty * typical price — placeholder 0 if unknown)
    """
    import gzip as _gz
    import struct as _st

    with open(hsg_path, "rb") as f:
        raw = f.read()
    data = _gz.decompress(raw)

    # Anchor: 'nextDeliveryDay' appears once per contract
    nd_key       = "nextDeliveryDay".encode("utf-16-le")        # 15 chars = 30 bytes
    repeat_key   = "isRepeatingOrder".encode("utf-16-le")       # 16 chars = 32 bytes
    urgent_key   = "isUrgentOrder".encode("utf-16-le")          # 13 chars = 26 bytes
    item_key     = "itemName".encode("utf-16-le")               # 8 chars  = 16 bytes
    amount_key   = "amount".encode("utf-16-le")                 # 6 chars  = 12 bytes
    lastwk_key   = "amountOrderedLastWeek".encode("utf-16-le")  # 21 chars = 42 bytes
    thiswk_key   = "amountOrderedThisWeek".encode("utf-16-le")  # 21 chars = 42 bytes

    # Collect all nextDeliveryDay positions (one per contract)
    nd_positions: list = []
    p = 0
    while True:
        p = data.find(nd_key, p)
        if p == -1:
            break
        nd_positions.append(p)
        p += 1

    contracts: list = []
    for ci, nd_pos in enumerate(nd_positions):
        block_end = nd_positions[ci + 1] - 500 if ci + 1 < len(nd_positions) else nd_pos + 12000

        # nextDeliveryDay value
        nd_val = _st.unpack_from("<i", data, nd_pos + len(nd_key))[0]

        # isRepeatingOrder — search forward from nd_pos
        rp_pos = data.find(repeat_key, nd_pos, nd_pos + 5000)
        is_repeating = bool(_st.unpack_from("<i", data, rp_pos + len(repeat_key))[0]) if rp_pos != -1 else False

        # isUrgentOrder
        ug_pos = data.find(urgent_key, nd_pos, nd_pos + 5000)
        is_urgent = bool(_st.unpack_from("<i", data, ug_pos + len(urgent_key))[0]) if ug_pos != -1 else False

        # Products
        products: list = []
        all_item_ids: set = set()
        p2 = nd_pos
        while True:
            ip = data.find(item_key, p2, block_end)
            if ip == -1:
                break
            item_id = _st.unpack_from("<i", data, ip + len(item_key))[0]

            ap = data.find(amount_key, ip, ip + 200)
            order_qty = _st.unpack_from("<i", data, ap + len(amount_key))[0] if ap != -1 else 0

            lp = data.find(lastwk_key, ip, ip + 300)
            last_wk = _st.unpack_from("<i", data, lp + len(lastwk_key))[0] if lp != -1 else 0

            tp = data.find(thiswk_key, ip, ip + 300)
            this_wk = _st.unpack_from("<i", data, tp + len(thiswk_key))[0] if tp != -1 else 0

            if 0 < item_id < 5000:
                all_item_ids.add(item_id)
                products.append({
                    "item_id":       item_id,
                    "item_name":     PURCHASE_ORDER_ITEM_NAMES.get(item_id, f"Item #{item_id}"),
                    "order_qty":     order_qty,
                    "last_week_qty": last_wk,
                    "this_week_qty": this_wk,
                })
            p2 = ip + 1

        # Identify importer from item catalog
        imp_class = _identify_importer(all_item_ids)
        imp_display = IMPORTER_CLASS_TO_NAME.get(imp_class, imp_class)

        contracts.append({
            "importer_class":    imp_class,
            "importer_name":     imp_display,
            "next_delivery_day": nd_val,
            "is_repeating":      is_repeating,
            "is_urgent":         is_urgent,
            "products":          products,
            "ordered_item_count": sum(1 for p in products if p["order_qty"] > 0),
        })

    return contracts


# ---------------------------------------------------------------------------
# Player stats extractor (v0.97+)
# ---------------------------------------------------------------------------
# The first ~4 KB of the decompressed HSG is the player's own record.
# Reads cleanly without needing to know the rest of the file structure.

def extract_player_stats(hsg_path: str) -> dict:
    """
    Read the player's top-level stats from the file head, plus the
    `daysPerYear` setting from the world-settings block.

    Returns:
        {
            "day":             int,    # current game day (the day still being lived)
            "hour":            int,
            "minute":          float,
            "money":           float,  # cash on hand
            "net_worth":       float,
            "energy":          float,
            "hunger":          float,
            "happiness":       float,
            "character_id":    str,    # player's own GUID (matches save folder name)
            "current_street":  int,    # the building they're currently in
            "days_per_year":   int,    # v0.97.1 — player-set year length (30..360);
                                       # used for ageInDays → display age math
        }
    """
    import gzip as _gz
    import struct as _st
    with open(hsg_path, "rb") as f:
        raw = f.read()
    data = _gz.decompress(raw)

    head = data[:8192]  # first 8 KB is enough — player stats are in first 4 KB

    def read_int(needle: str):
        key = needle.encode("utf-16-le")
        p = head.find(key)
        if p == -1:
            return None
        return _st.unpack_from("<i", head, p + len(key))[0]

    def read_float(needle: str):
        key = needle.encode("utf-16-le")
        p = head.find(key)
        if p == -1:
            return None
        return _st.unpack_from("<f", head, p + len(key))[0]

    def read_string(needle: str):
        key = needle.encode("utf-16-le")
        p = head.find(key)
        if p == -1:
            return None
        vp = p + len(key)
        if head[vp] != 0x01:
            return None
        slen = _st.unpack_from("<I", head, vp + 1)[0]
        if not (0 < slen < 200):
            return None
        try:
            return head[vp + 5: vp + 5 + slen * 2].decode("utf-16-le")
        except Exception:
            return None

    return {
        "day":            read_int("Day"),
        "hour":           read_int("Hour"),
        "minute":         read_float("Minute"),
        "money":          read_float("Money"),
        "net_worth":      read_float("NetWorth"),
        "energy":         read_float("Energy"),
        "hunger":         read_float("Hunger"),
        "happiness":      read_float("Happiness"),
        "character_id":   read_string("characterId"),
        "current_street": read_int("CurrentStreetNumber"),
        "days_per_year":  _read_days_per_year(data),
    }


# ---------------------------------------------------------------------------
# City buildings extractor (v0.97+)
# ---------------------------------------------------------------------------
# Every property in the city (rented, owned, vacant — player and NPC) is
# stored as a building record inside `BuildingRegistrations`.  Each building
# starts with a `StreetNumber` key (int32) and contains an ordered set of
# fields documented in HSG_Schema.md.  Buildings are delimited by the next
# `StreetNumber` key.  ~826 buildings observed in dev saves.

# Confirmed district names extracted from `Layout` field prefixes.  When a
# building's Layout starts with one of these tokens, the rest of the Layout
# string is the building type (e.g. "MidtownRecruitmentAgency" → district
# "Midtown", type "RecruitmentAgency").  Some Layouts have no district
# prefix — these are generic templates used across the city; for those we
# leave the district as "Unknown".
_KNOWN_DISTRICTS = (
    "GarmentDistrict",
    "HellsKitchen",
    "LowerManhattan",
    "Midtown",
    "MurrayHill",
    "TimesSquare",
    "UpperEastSide",
    "UpperWestSide",
    "FinancialDistrict",
    "WallStreet",
    "EastVillage",
    "WestVillage",
    "Chelsea",
    "Soho",
    "Tribeca",
    "Chinatown",
    "LittleItaly",
    "GreenwichVillage",
    "BatteryPark",
    "Gramercy",
    "Flatiron",
)

# Street-code → street-name mapping (from Data_Dictionary §4c).
# NOTE (v0.98): the transaction-address decoder now uses the calibrated
# _STREET_CODE_NAMES map defined further below.  The old partial _STREET_NAMES
# table that lived here wrongly had code 6 = "1st Street" — it mis-decoded
# code 6 (actually "6th Avenue", e.g. the player's apartment at 14 6th Avenue)
# as "14 1st Street", which both flagged a phantom "unknown rent address" and
# double-counted that rent against the correct CSV-sourced row.

# ---------------------------------------------------------------------------
# businessTypeName (int64) -> in-game Category name.
# Decoded v0.98 by cross-tabbing businessTypeName against the Layout archetype
# string for all 826 city buildings, then validated against the player's own
# stores (e.g. all "Cooshie Solves" branches = Law Firm, "NewLook" = Hairdresser,
# "Cool" = Clothing, "Reads II" = Bookstore).  Code 0 = vacant/unoccupied.
# Codes 19/21/38 confirmed in-game by the player (Headquarters / Warehouse /
# Factory).  See archive/probes_v0.98_properties/.
# ---------------------------------------------------------------------------
_BUSINESS_TYPE_NAMES = {
    0:  "",                       # vacant — no business operating
    1:  "Coffee Shop",
    2:  "Bank",
    3:  "Fast Food",
    4:  "Gift Shop",
    5:  "Supermarket",
    6:  "School",
    7:  "Jewelry Store",
    8:  "Web Development Agency",
    9:  "Clothing Store",
    10: "Car Dealership",
    11: "Appliance Store",
    12: "Wholesale Store",
    13: "Recruitment Agency",
    14: "Furniture Store",
    15: "Liquor Store",
    16: "Marketing Agency",
    17: "Office Supplies Store",
    18: "Law Firm",
    19: "Headquarters",           # Type "Office"  (player-confirmed)
    20: "Import / Export Office",
    21: "Warehouse",              # Type "Warehouse" (player-confirmed)
    22: "Florist",
    23: "Casino",
    24: "Hospital",
    25: "Fruit & Veg Store",
    26: "Graphic Designer",
    27: "Nightclub",
    28: "Hairdresser",
    29: "Interior Design Firm",
    30: "Gym",
    31: "IRS Office",
    32: "Gas Station",
    33: "Truck Garage",
    34: "Electronics Store",
    35: "Bookstore",
    37: "Moving Service",
    38: "Factory",                # Type "Warehouse" (player-confirmed)
    39: "Clinic",
    40: "Cinema",                 # v1.0 fix: was wrongly "Apartment (Modern)".
    41: "Theater",                # v1.0 fix: was wrongly "Apartment (Classic)".
    # 40/41 confirmed Cinema/Theater by the occupant names in the save
    # (code 40: DEC Cinemas, Ultraplex Cinemas, the player's "Cooshie Stars"
    #  cinema; code 41: McKay Theater Company, Saturn V Theater, Playtime
    #  Players). Real apartments carry no businessTypeName (code 0), which is
    #  why player apartments resolve to no category. The earlier v0.98 cross-tab
    #  mislabeled these two as apartments.
}


_BUSINESS_TYPE_STRING_NAMES = {
    "ba:businesstype_empty": "",
    "ba:businesstype_coffeeshop": "Coffee Shop",
    "ba:businesstype_bank": "Bank",
    "ba:businesstype_fastfood": "Fast Food",
    "ba:businesstype_fastfoodrestaurant": "Fast Food",
    "ba:businesstype_eventplanningagency": "Event Planning Agency",
    "ba:businesstype_travelagency": "Travel Agency",
    "ba:businesstype_giftshop": "Gift Shop",
    "ba:businesstype_supermarket": "Supermarket",
    "ba:businesstype_school": "School",
    "ba:businesstype_jewelrystore": "Jewelry Store",
    "ba:businesstype_webdevelopmentagency": "Web Development Agency",
    "ba:businesstype_clothingstore": "Clothing Store",
    "ba:businesstype_cardealership": "Car Dealership",
    "ba:businesstype_appliancestore": "Appliance Store",
    "ba:businesstype_wholesalestore": "Wholesale Store",
    "ba:businesstype_recruitmentagency": "Recruitment Agency",
    "ba:businesstype_furniturestore": "Furniture Store",
    "ba:businesstype_liquorstore": "Liquor Store",
    "ba:businesstype_marketingagency": "Marketing Agency",
    "ba:businesstype_officesuppliesstore": "Office Supplies Store",
    "ba:businesstype_lawfirm": "Law Firm",
    "ba:businesstype_headquarters": "Headquarters",
    "ba:businesstype_importexportoffice": "Import / Export Office",
    "ba:businesstype_warehouse": "Warehouse",
    "ba:businesstype_florist": "Florist",
    "ba:businesstype_casino": "Casino",
    "ba:businesstype_hospital": "Hospital",
    "ba:businesstype_fruitvegstore": "Fruit & Veg Store",
    "ba:businesstype_graphicdesigner": "Graphic Designer",
    "ba:businesstype_nightclub": "Nightclub",
    "ba:businesstype_hairdresser": "Hairdresser",
    "ba:businesstype_interiordesignfirm": "Interior Design Firm",
    "ba:businesstype_gym": "Gym",
    "ba:businesstype_irsoffice": "IRS Office",
    "ba:businesstype_gasstation": "Gas Station",
    "ba:businesstype_truckgarage": "Truck Garage",
    "ba:businesstype_electronicsstore": "Electronics Store",
    "ba:businesstype_bookstore": "Bookstore",
    "ba:businesstype_movingservice": "Moving Service",
    "ba:businesstype_factory": "Factory",
    "ba:businesstype_clinic": "Clinic",
    "ba:businesstype_cinema": "Cinema",
    "ba:businesstype_theater": "Theater",
}


def _category_for(code):
    """Map a businessTypeName int64 code or string code to a Category name.
    Returns "" for vacant and a generic "Type N" for unmapped integer codes."""
    if code is None:
        return ""
    if isinstance(code, str):
        return _BUSINESS_TYPE_STRING_NAMES.get(code, code)
    if code in _BUSINESS_TYPE_NAMES:
        return _BUSINESS_TYPE_NAMES[code]
    return f"Type {code}"


# ---------------------------------------------------------------------------
# Street-code -> street name for a building's address.
# The code is the lowercase `streetName` inside a building's
# `aiEmployees[].aiAddress` (the AI staff's assigned WORKPLACE = this building;
# confirmed streetNumber == the building's StreetNumber for all 302 occupied
# buildings in the sample).  Calibrated v0.98 by joining the player's in-game
# addresses (business, house-number, street) to the save's (business, number,
# code).  NOTE this CORRECTS the older §4c table (which had 6 = "1st Street";
# it is actually "6th Avenue").  Codes 12 and 32 are inferred from the obvious
# sequence and pending a final visual check.  Unmapped codes -> house number only.
# ---------------------------------------------------------------------------
_STREET_CODE_NAMES = {
    1:  "1st Avenue",  2:  "2nd Avenue",  3:  "3rd Avenue",  4:  "4th Avenue",
    5:  "5th Avenue",  6:  "6th Avenue",
    7:  "1st Street",  8:  "2nd Street",  9:  "3rd Street",  10: "4th Street",
    11: "5th Street",  12: "6th Street",  13: "7th Street",  14: "8th Street",
    15: "9th Street",  16: "10th Street",
    17: "Broadway",
    20: "11th Street", 22: "12th Street",
    27: "9th Avenue",  28: "10th Avenue",
    30: "21st Street", 31: "22nd Street", 32: "23rd Street", 33: "24th Street",
    34: "25th Street",
}

_STREET_STRING_NAMES = {
    "ba:street_broadwaystreet": "Broadway",
    "ba:street_eighthavenue": "8th Avenue",
    "ba:street_eighthstreet": "8th Street",
    "ba:street_eleventhstreet": "11th Street",
    "ba:street_fifthavenue": "5th Avenue",
    "ba:street_fifthstreet": "5th Street",
    "ba:street_firstavenue": "1st Avenue",
    "ba:street_firststreet": "1st Street",
    "ba:street_fourthavenue": "4th Avenue",
    "ba:street_fourthstreet": "4th Street",
    "ba:street_ninthavenue": "9th Avenue",
    "ba:street_ninthstreet": "9th Street",
    "ba:street_pier": "Pier",
    "ba:street_secondavenue": "2nd Avenue",
    "ba:street_secondstreet": "2nd Street",
    "ba:street_seventhavenue": "7th Avenue",
    "ba:street_seventhstreet": "7th Street",
    "ba:street_sixthavenue": "6th Avenue",
    "ba:street_sixthstreet": "6th Street",
    "ba:street_tenthavenue": "10th Avenue",
    "ba:street_tenthstreet": "10th Street",
    "ba:street_thirdavenue": "3rd Avenue",
    "ba:street_thirdstreet": "3rd Street",
    "ba:street_twelfthstreet": "12th Street",
    "ba:street_twentyfifthstreet": "25th Street",
    "ba:street_twentyfirststreet": "21st Street",
    "ba:street_twentyfourthstreet": "24th Street",
    "ba:street_twentysecondstreet": "22nd Street",
    "ba:street_twentysixthstreet": "26th Street",
    "ba:street_twentythirdstreet": "23rd Street",
}

# Industry City is the one district reliably derivable from the save: it's a
# self-contained area beyond the bridge with its OWN streets (20-26) and avenues
# (7-10), so those street codes map straight to it.  Every other district needs a
# 2-D map position, which the save does NOT store for NPC buildings (only the
# player's own furnished buildings carry world coordinates).  Codes here: 9th
# Avenue (27), 10th Avenue (28), 21st-25th Street (30-34).  Confirmed v0.98.
_INDUSTRY_CITY_CODES = {27, 28, 30, 31, 32, 33, 34}

_INDUSTRY_CITY_STRINGS = {
    "ba:street_ninthavenue", "ba:street_tenthavenue",
    "ba:street_twentyfirststreet", "ba:street_twentysecondstreet",
    "ba:street_twentythirdstreet", "ba:street_twentyfourthstreet",
    "ba:street_twentyfifthstreet"
}


def _split_layout(layout: str):
    """Return (district, building_type) from a Layout string.
    Falls back to ("Unknown", layout) if no known district prefix matches."""
    if not layout:
        return ("Unknown", "")
    # Match longest-prefix-first so e.g. "GarmentDistrict" wins over a
    # hypothetical "Garment" prefix.
    for d in sorted(_KNOWN_DISTRICTS, key=len, reverse=True):
        if layout.startswith(d):
            return (d, layout[len(d):])
    return ("Unknown", layout)


def extract_buildings(hsg_path: str) -> list:
    """
    Parse every city building from the HSG and return a list of dicts.

    Each building dict contains (where available):
        street_number       int     -- house number
        street_id           int     -- opaque `StreetName` int64 (NOT the street)
        street_name         str     -- "" (street not recoverable from building record)
        address             str     -- "#<number>" (server overrides for player buildings)
        business_type_code  int     -- raw businessTypeName int64 (0 = no business)
        building_type       str     -- in-game Category name (from businessTypeName)
        is_business         bool    -- True if an operating business (player or NPC)
        is_residential      bool    -- True if non-commercial and not player-leased
        business_name       str     -- current occupant's display name ("" if none)
        layout              str     -- internal archetype template (NPC buildings)
        district            str     -- from layout prefix where present, else ""
        rent_per_day        float   -- rent the PLAYER pays (0 unless player-leased)
        last_deposit        float   -- last security deposit
        customer_capacity   int     -- max paying customers per hour
        traffic_index       int     -- foot traffic 0..100 (player buildings only)
        marketing           int     -- 0..100 (current marketing reach)
        promotion_total     int     -- combined promotion score 0..100
        sat_overall         int     -- overall satisfaction (player buildings only)
        sat_service         int
        sat_pricing         int
        sat_cleanliness     int
        sat_facility        int
        creation_day        int
        last_day_on_sale    int
        building_owner_id   str     -- GUID of the building owner (rival landlord)
        business_owner_id   str     -- GUID of the business operator ("" if player)
        building_price      float   -- sale price (when listed)
        square_meters       int
        security_pct        float   -- 0..1
        stolen_items_cost   float
        takeover_accept     float   -- 0..1 chance rival accepts player offer
    """
    import gzip as _gz
    import struct as _st
    import re as _re

    with open(hsg_path, "rb") as f:
        raw = f.read()
    data = _gz.decompress(raw)

    # Locate BuildingRegistrations to bound the scan.  The buildings region
    # extends from there until VehicleInstances (the next top-level
    # collection in the file).
    br_key = b"\x01\x01" + _st.pack("<I", 21) + "BuildingRegistrations".encode("utf-16-le")
    vi_key = b"\x01\x01" + _st.pack("<I", 16) + "VehicleInstances".encode("utf-16-le")
    br_pos = data.find(br_key)
    vi_pos = data.find(vi_key)
    if br_pos == -1:
        return []
    if vi_pos == -1 or vi_pos < br_pos:
        vi_pos = len(data)

    # Find every StreetNumber key (the per-building anchor) inside this range
    sn_key = b"\x17\x01" + _st.pack("<I", 12) + "StreetNumber".encode("utf-16-le")
    sn_positions = []
    p = br_pos
    while p < vi_pos:
        p = data.find(sn_key, p, vi_pos)
        if p == -1:
            break
        sn_positions.append(p)
        p += 1

    if not sn_positions:
        return []

    # Field readers — each looks for a length-prefixed field key inside the
    # building's byte range and returns the value just after the key bytes.
    def read_int(start, end, name):
        kl = len(name)
        key = b"\x17\x01" + _st.pack("<I", kl) + name.encode("utf-16-le")
        p = data.find(key, start, end)
        if p == -1:
            return None
        return _st.unpack_from("<i", data, p + len(key))[0]

    def read_float(start, end, name):
        kl = len(name)
        key = b"\x1f\x01" + _st.pack("<I", kl) + name.encode("utf-16-le")
        p = data.find(key, start, end)
        if p == -1:
            return None
        return round(_st.unpack_from("<f", data, p + len(key))[0], 2)

    def read_ai_street_code(start, end):
        """The building's own street code, read from the first
        `aiEmployees[].aiAddress.streetName` (lowercase) inside the building.
        Returns None for buildings with no AI staff (vacant / player-run)."""
        ap = data.find("aiAddress".encode("utf-16-le"), start, end)
        if ap == -1:
            return None
        sp = data.find("streetName".encode("utf-16-le"), ap, min(ap + 250, end))
        if sp == -1:
            return None
        return _st.unpack_from("<q", data, sp + len("streetName") * 2)[0]

    def read_int64(start, end, name):
        kl = len(name)
        key = b"\x1d\x01" + _st.pack("<I", kl) + name.encode("utf-16-le")
        p = data.find(key, start, end)
        if p == -1:
            return None
        return _st.unpack_from("<q", data, p + len(key))[0]

    def read_int64_before(anchor, name, lo):
        # v0.99: read the nearest int64 `name` whose key ends BEFORE `anchor`.
        # The building's own `StreetName` field is serialised just BEFORE its
        # `StreetNumber` anchor, so a forward search from the anchor grabs the
        # NEXT building's value (the §22 "opaque / multiple values" bug).
        # Reading the nearest preceding occurrence resolves the real street id —
        # validated 24/24 against the player's known addresses.
        kl = len(name)
        key = b"\x1d\x01" + _st.pack("<I", kl) + name.encode("utf-16-le")
        pos = data.rfind(key, max(0, lo), anchor)
        if pos == -1:
            return None
        return _st.unpack_from("<q", data, pos + len(key))[0]

    def read_string_or_guid(start, end, name):
        # Read a length-prefixed UTF-16LE string value for `name`.
        # The serialiser writes string VALUES with one of two markers:
        #   0x01            (1-byte) — a fresh / owned string
        #   0x2d 0x01       (2-byte) — a de-duplicated / interned string
        # The field HEADER tag may be 0x27 0x01 (string), 0x2d 0x01 (guid_legacy)
        # or 0x01 0x01 (sub/string-ref); the value marker is detected
        # independently of the header tag.  The earlier reader only handled the
        # 0x01 marker, which silently dropped ~456 BusinessNames + ~478 Layouts
        # (every interned value).  v0.98 fix.
        kl = len(name)
        best = None
        for tag in (b"\x27\x01", b"\x2d\x01", b"\x01\x01"):
            key = tag + _st.pack("<I", kl) + name.encode("utf-16-le")
            p = data.find(key, start, end)
            if p != -1 and (best is None or p < best):
                best = p + len(key)
        if best is None:
            return None
        return _parse_string_value(data, best)

    def read_string_or_guid_before(anchor, name, lo):
        # v1.1: read the nearest string/guid `name` whose key ends BEFORE `anchor`.
        kl = len(name)
        best = None
        for tag in (b"\x27\x01", b"\x2d\x01", b"\x01\x01"):
            key = tag + _st.pack("<I", kl) + name.encode("utf-16-le")
            p = data.rfind(key, max(0, lo), anchor)
            if p != -1 and (best is None or p > best):
                best = p + len(key)
        if best is None:
            return None
        return _parse_string_value(data, best)

    buildings = []
    for i, sn_pos in enumerate(sn_positions):
        end = sn_positions[i + 1] if i + 1 < len(sn_positions) else vi_pos

        # Street number — int32 right after the StreetNumber key
        street_number = _st.unpack_from("<i", data, sn_pos + len(sn_key))[0]

        rent              = read_float(sn_pos, end, "RentPerDay")
        last_deposit      = read_float(sn_pos, end, "lastDeposit")
        building_price    = read_float(sn_pos, end, "buildingPrice")
        square_meters     = read_int(sn_pos, end, "squareMeters")
        customer_capacity = read_int(sn_pos, end, "customerCapacity")
        # `trafficIndex`, `marketing`, `total` sit inside `promotion` subobj
        # but a wide search still finds the first one after StreetNumber.
        traffic_index     = read_int(sn_pos, end, "trafficIndex")
        marketing         = read_int(sn_pos, end, "marketing")
        total_promo       = read_int(sn_pos, end, "total")
        creation_day      = read_int(sn_pos, end, "creationDay")
        last_day_on_sale  = read_int(sn_pos, end, "lastDayOnSale")
        security_pct      = read_float(sn_pos, end, "securityLevelPercentage")
        stolen_cost       = read_float(sn_pos, end, "stolenItemsCost")
        takeover_pct      = read_float(sn_pos, end, "takeoverOfferAcceptRate")
        business_type_code = read_string_or_guid(sn_pos, end, "businessTypeName")
        if business_type_code is None:
            business_type_code = read_int64(sn_pos, end, "businessTypeName")
        # StreetName — int64 (tag 0x1D 0x01), CAPITAL S = the building's real
        # street id.  v0.99: read it as the nearest occurrence PRECEDING the
        # StreetNumber anchor (it's serialised just before StreetNumber). The
        # old v0.98 forward-read grabbed the next building's value, which is why
        # §22 wrongly concluded the street was "not recoverable". The server
        # resolves this id to a street name via BA_city.json (§25/§26), giving
        # real addresses for ALL city buildings, not just the player's.
        prev_anchor = sn_positions[i - 1] if i > 0 else br_pos
        street_id = read_string_or_guid_before(sn_pos, "StreetName", prev_anchor)
        if street_id is None:
            street_id = read_int64_before(sn_pos, "StreetName", prev_anchor)
        # Satisfaction sub-fields (int 0..100)
        sat_service       = read_int(sn_pos, end, "customerService")
        sat_pricing       = read_int(sn_pos, end, "pricing")
        sat_cleanliness   = read_int(sn_pos, end, "cleanliness")
        sat_facility      = read_int(sn_pos, end, "facility")
        sat_overall       = read_int(sn_pos, end, "overall")
        # Identity strings (now reads interned values via the 2-byte marker)
        layout            = read_string_or_guid(sn_pos, end, "Layout") or ""
        business_name     = read_string_or_guid(sn_pos, end, "BusinessName") or ""
        building_owner    = read_string_or_guid(sn_pos, end, "buildingOwnerRivalId") or ""
        business_owner    = read_string_or_guid(sn_pos, end, "businessOwnerRivalId") or ""

        # Occupancy model (v0.98):
        #   businessTypeName != 0  -> an operating business (player or NPC).
        #   businessTypeName == 0  -> no business here.  These carry a shared
        #       placeholder BusinessName ("BusinessDescription"); blank it.
        #       Most are residential / non-commercial structures (RentPerDay
        #       and customerCapacity are 0).  A handful are commercial units the
        #       player leases but hasn't opened yet (RentPerDay > 0).
        # NOTE: RentPerDay is the rent the PLAYER pays — it is non-zero only for
        # properties the player leases, NOT an advertised market rent.
        is_business = business_type_code not in (None, 0, "", "ba:businesstype_empty")
        if not is_business:
            business_name = ""
        # A non-business building with NO rent is a residential home / vacant
        # non-commercial structure -> hidden by default.  A non-business building
        # WITH a rent (RentPerDay > 0) is a commercial unit on the rental market
        # ("available to rent") or one the player leases -> the server decides
        # which via is_owned and surfaces it in the main list.
        is_residential = (not is_business) and not ((rent or 0) > 0)
        building_type = _category_for(business_type_code)

        # District: derive ONLY from the Layout prefix (some NPC archetypes carry
        # one, e.g. "MidtownWholesaleStore"); most buildings have none, so leave
        # it blank rather than guessing.  Type/Category comes from
        # businessTypeName, NOT from the Layout remainder (the old bug).
        # District: only Industry City is reliable (self-contained street codes —
        # see _INDUSTRY_CITY_CODES).  All other districts are 2-D map positions
        # the save doesn't store per NPC building.  The Layout template sometimes
        # carries a district prefix, but the template name doesn't reliably mean
        # the building sits in that district, so we do NOT use it.
        is_ic = False
        if street_id is not None:
            if isinstance(street_id, str):
                is_ic = street_id in _INDUSTRY_CITY_STRINGS
            else:
                is_ic = street_id in _INDUSTRY_CITY_CODES
        district = "Industry City" if is_ic else ""

        # Real street address for occupied businesses, via the aiAddress code
        # (street_id) mapped through the calibrated table.  Buildings with no AI
        # staff (vacant / player-run) have no code -> house number; the server
        # then fills the player's own addresses from settings.
        street_label = ""
        if street_id is not None:
            if isinstance(street_id, str):
                street_label = _STREET_STRING_NAMES.get(street_id, "")
            else:
                street_label = _STREET_CODE_NAMES.get(street_id, "")

        if street_label:
            full_address = f"{street_number} {street_label}".strip()
        else:
            full_address = f"#{street_number}"

        buildings.append({
            "street_number":      street_number,
            "street_id":          street_id,
            "street_code":        street_id,
            "street_name":        street_label,
            "address":            full_address,
            "rent_per_day":       rent,
            "last_deposit":       last_deposit,
            "building_price":     building_price,
            "square_meters":      square_meters,
            "customer_capacity":  customer_capacity,
            "traffic_index":      traffic_index,
            "marketing":          marketing,
            "promotion_total":    total_promo,
            "sat_overall":        sat_overall,
            "sat_service":        sat_service,
            "sat_pricing":        sat_pricing,
            "sat_cleanliness":    sat_cleanliness,
            "sat_facility":       sat_facility,
            "creation_day":       creation_day,
            "last_day_on_sale":   last_day_on_sale,
            "security_pct":       security_pct,
            "stolen_items_cost":  stolen_cost,
            "takeover_accept":    takeover_pct,
            "layout":             layout,
            "business_name":      business_name,
            "is_business":        is_business,
            "is_residential":     is_residential,
            "business_type_code": business_type_code,
            "district":           district,
            "building_type":      building_type,
            "building_owner_id":  building_owner,
            "business_owner_id":  business_owner,
        })

    return buildings


# ---------------------------------------------------------------------------
# HR Managers extractor (v0.97+)
# ---------------------------------------------------------------------------
# HR Managers are NPCs in `EmployeeInstances` (or other character blocks)
# whose primary skill_id is 7.  We re-use the existing characterData scanner
# to find them.

def extract_hr_managers(hsg_path: str) -> list:
    """
    Find all NPCs in the save file with HR Manager skill (skill_id=7).

    Returns list of dicts:
        { "name": str, "skill_pct": float, "hourly_wage": int or None }

    Note: this returns ALL HR-skilled NPCs in the city, not just the player's
    employees.  Filter to the player's empire if needed by intersecting with
    extract_employees() results by id GUID.
    """
    import gzip as _gz
    import struct as _st

    with open(hsg_path, "rb") as f:
        raw = f.read()
    data = _gz.decompress(raw)

    CD_KEY    = "characterData".encode("utf-16-le")
    NAME_KEY  = "name".encode("utf-16-le")
    WAGE_KEY  = "hourlyWage".encode("utf-16-le")
    VALUE_KEY = "value".encode("utf-16-le")

    # Walk every characterData block
    cd_positions = []
    p = 0
    while True:
        p = data.find(CD_KEY, p)
        if p == -1:
            break
        cd_positions.append(p)
        p += 1

    managers = []
    for i, cpos in enumerate(cd_positions):
        npos = cd_positions[i + 1] if i + 1 < len(cd_positions) else cpos + 8000

        # Read name
        p = data.find(NAME_KEY, cpos, cpos + 100)
        if p == -1:
            continue
        if data[p + len(NAME_KEY)] != 0x01:
            continue
        slen = _st.unpack_from("<I", data, p + len(NAME_KEY) + 1)[0]
        if not (0 < slen < 200):
            continue
        try:
            name = data[p + len(NAME_KEY) + 5: p + len(NAME_KEY) + 5 + slen * 2].decode("utf-16-le", "replace")
        except Exception:
            continue

        # Walk skill entries — same pattern as extract_employees
        hr_skill_pct = None
        vp = cpos
        while vp < npos:
            vp = data.find(VALUE_KEY, vp, npos)
            if vp == -1:
                break
            np2 = data.rfind(NAME_KEY, max(cpos, vp - 60), vp)
            if np2 != -1:
                try:
                    skill_id  = _st.unpack_from("<i", data, np2 + len(NAME_KEY))[0]
                    skill_val = _st.unpack_from("<f", data, vp + len(VALUE_KEY))[0]
                    if skill_id == 7 and 0.0 < skill_val <= 100.0:
                        hr_skill_pct = round(skill_val, 1)
                        break
                except Exception:
                    pass
            vp += 1

        if hr_skill_pct is None:
            continue

        # Hourly wage (optional)
        wage = None
        wp = data.find(WAGE_KEY, cpos, npos)
        if wp != -1:
            try:
                w = _st.unpack_from("<f", data, wp + len(WAGE_KEY))[0]
                if 0 < w < 1000:
                    wage = int(w)
            except Exception:
                pass

        managers.append({
            "name":         name,
            "skill_pct":    hr_skill_pct,
            "hourly_wage":  wage,
        })

    # Dedupe by name, keeping the highest-skill instance
    by_name = {}
    for m in managers:
        prev = by_name.get(m["name"])
        if prev is None or m["skill_pct"] > prev["skill_pct"]:
            by_name[m["name"]] = m
    return sorted(by_name.values(), key=lambda x: (-x["skill_pct"], x["name"]))


# ---------------------------------------------------------------------------
# Transaction queue extractor (v0.97.2+)
# ---------------------------------------------------------------------------
# The HSG carries the player's full transaction history in a top-level
# `Transactions` field of type System.Collections.Generic.Queue<Transaction>.
# Cap is 1,000 records — same as the in-game EconoView CSV export's rolling
# limit, but with two advantages over the CSV:
#   1. Always current — refreshed on every save, no manual Export needed.
#   2. Richer fields — transactionType (int64 category code), businessName,
#      streetName + streetNumber, employee GUID, item/cargo IDs, balance
#      after each transaction.
#
# v0.97.2 introduces this extractor; v0.97.3 will hook it into the import
# flow so the CSV becomes optional.
#
# Per-record field order (confirmed by v0.97.2 probe):
#   amount (float32)
#   timestamp { Day (int32), Hour (int32), Minute (float32) }
#   address { streetName (int64), streetNumber (int32) }
#   transactionType (int64)
#   data { businessName, address, itemName, marketingTypeName, warehouseName,
#          value, employee, vehicleName, diplomaName, skillName,
#          investmentFundName, element, secondValue, cargoName }
# Variable record length (~761-994 bytes) — fields with empty values still
# have their key present but with null/zero payload.

# Empirical transactionType int -> (csv_category, description_template) lookup.
#
# Category names and description formats match what the in-game EconoView CSV
# export produces, so the same record extracted from HSG vs CSV produces an
# identical (day, description, amount) tuple — the existing dedup-by-tuple
# logic in BA_tool.do_import() then prevents duplicate rows.
#
# Confirmed against Probe Save Day 1-6 transactions cross-referenced with the
# in-game EconoView UI AND against existing CSV-imported rows in the Cooshie
# Empire save (~32 distinct categories observed there). New codes will be
# added as they're observed.
#
# {field} placeholders supported in the template:
#   {address}    -- "27 4th Avenue" from streetNumber + streetCode lookup
#   {business}   -- businessName field (lender / supplier / store / etc.)
#   {employee}   -- employee name (for wages, training, health insurance, ...)
#
# Types 2, 5, 10, 37, 38, 51 confirmed against the Cooshie Empire save by
# cross-referencing each HSG record (matched on day + closing balance) with the
# in-game EconoView Transactions.csv: type 2 = Wage (508 rows, exact $ match per
# day), 10 = Marketing, 51 = Health Insurance, 37 = HR Training, 38 = Replacement
# Wage, 5 = Parking Ticket.  Before this, these all fell through to "Other",
# silently dropping every employee wage from the wages KPI in HSG-only mode.
TX_TYPE_INFO: dict = {
    1:  ("Rent",                     "{address} Rent"),
    2:  ("Wage",                     "{employee} ({business} Daily Wage)"),
    3:  ("Revenue",                  "{business} Revenue"),
    4:  ("Loan Payout",              "{business} Loan Payout"),
    5:  ("Parking Ticket",           "Ticket for illegal parking"),
    7:  ("Salary",                   "Day Shift Pay — {business}"),
    10: ("Marketing",                "Marketing campaigns for {business}"),
    12: ("Purchase from Stand",      "Purchase from {business}"),
    18: ("Item Purchase",            "Purchase from {business}"),
    19: ("Loan Payment",             "{business} Loan Payment"),
    21: ("Entrance Fee",             "School Entrance Fee"),
    22: ("Deposit",                  "{address} Deposit"),
    23: ("Deposit Return Furniture", "Furniture, inventory, vehicles, and deposit from {address}"),
    25: ("Item Sold",                "Sold (item return)"),
    26: ("Vehicle Bought",           "Vehicle Purchase"),
    34: ("Public Parking",           "Public parking"),
    37: ("HR Training",              "{employee} training costs"),
    38: ("Replacement Wage",         "Replacement for {employee} ({business})"),
    42: ("Interior Designer",        "Interior Designer"),
    51: ("Health Insurance",         "Health Insurance ({employee})"),
    58: ("Salary",                   "Delivery Pay"),
    63: ("Donation",                 "Donation"),
}

TX_TYPE_STRING_INFO = {
    "ba:transaction_rent":                    ("Rent",                     "{address} Rent"),
    "ba:transaction_wage":                    ("Wage",                     "{employee} ({business} Daily Wage)"),
    "ba:transaction_revenue":                 ("Revenue",                  "{business} Revenue"),
    "ba:transaction_loanpayout":              ("Loan Payout",              "{business} Loan Payout"),
    "ba:transaction_parkingticket":           ("Parking Ticket",           "Ticket for illegal parking"),
    "ba:transaction_marketing":                ("Marketing",                "Marketing campaigns for {business}"),
    "ba:transaction_itempurchase":            ("Item Purchase",            "Purchase from {business}"),
    "ba:transaction_loanpayment":             ("Loan Payment",             "{business} Loan Payment"),
    "ba:transaction_entrancefee":             ("Entrance Fee",             "School Entrance Fee"),
    "ba:transaction_deposit":                  ("Deposit",                  "{address} Deposit"),
    "ba:transaction_depositreturnfurniture":  ("Deposit Return Furniture", "Furniture, inventory, vehicles, and deposit from {address}"),
    "ba:transaction_itemsold":                ("Item Sold",                "Sold (item return)"),
    "ba:transaction_vehiclebought":           ("Vehicle Bought",           "Vehicle Purchase"),
    "ba:transaction_publicparking":           ("Public Parking",           "Public parking"),
    "ba:transaction_hrtraining":              ("HR Training",              "{employee} training costs"),
    "ba:transaction_replacementwage":         ("Replacement Wage",         "Replacement for {employee} ({business})"),
    "ba:transaction_interiordesigner":        ("Interior Designer",        "Interior Designer"),
    "ba:transaction_healthinsurance":         ("Health Insurance",         "Health Insurance ({employee})"),
    "ba:transaction_donation":                 ("Donation",                 "Donation"),
    "ba:transaction_taxpayment":              ("Tax Payment",              "Tax Payment"),
    "ba:transaction_taxiride":                ("Taxi Ride",                "Taxi Ride"),
    "ba:transaction_licensingfee":            ("Licensing Fee",            "Licensing Fee"),
    "ba:transaction_importdelivery":          ("Import Delivery",          "Import Delivery"),
    "ba:transaction_exportedgoods":           ("Exported Goods",           "Exported Goods"),
    "ba:transaction_banknegativeinterestrate": ("Bank Negative Interest",   "Bank Negative Interest"),
    "ba:transaction_rentrevenue":             ("Rent Revenue",             "Rent Revenue"),
}



def _read_tagged_value(data: bytes, lo: int, hi: int, tag: bytes, key: str, value_type: str):
    """
    Search data[lo:hi] for a length-prefixed key with the given tag.
    Returns the value parsed as `value_type` (int32 / int64 / float32 / string)
    or None if not found.
    """
    import struct as _st
    key_bytes = tag + _st.pack("<I", len(key)) + key.encode("utf-16-le")
    p = data.find(key_bytes, lo, hi)
    if p < 0:
        return None
    vp = p + len(key_bytes)
    if value_type == "int32":
        return _st.unpack_from("<i", data, vp)[0]
    if value_type == "int64":
        return _st.unpack_from("<q", data, vp)[0]
    if value_type == "float32":
        return _st.unpack_from("<f", data, vp)[0]
    if value_type == "string":
        if vp >= len(data) or data[vp] != 0x01:
            return None
        slen = _st.unpack_from("<I", data, vp + 1)[0]
        if not (0 < slen < 300):
            return None
        try:
            return data[vp + 5: vp + 5 + slen * 2].decode("utf-16-le", "replace")
        except Exception:
            return None
    return None


def _format_tx_description(tx_type, business: str, address: str,
                           employee: str = "") -> tuple:
    """
    Return (category, description) for a transaction.
    Format matches what the in-game EconoView CSV export produces so existing
    extract_business() / get_unknown_addresses() logic works unchanged.
    """
    if isinstance(tx_type, str):
        info = TX_TYPE_STRING_INFO.get(tx_type)
    else:
        info = TX_TYPE_INFO.get(tx_type)

    if info is None:
        return ("Other", f"Transaction (type {tx_type})")
    category, template = info
    desc = template.format(
        business = business or "",
        address  = address or "",
        employee = employee or "",
    ).strip()
    # Tidy up trailing separators if a field was empty
    while desc.endswith(("—", "-", " ")):
        desc = desc.rstrip("— -")
    if not desc:
        desc = category
    return (category, desc)


def extract_transactions(hsg_path: str) -> list:
    """
    Parse the full Transactions queue from the HSG.

    Returns a list of dicts (oldest first), each with:
        day            int    -- in-game day
        hour           int    -- in-game hour
        minute         float  -- in-game minute (fractional)
        amount         float  -- transaction amount (signed)
        balance        float  -- player cash balance after this transaction
        tx_type        int    -- raw transactionType int64
        category       str    -- human-readable category (e.g. "Rent")
        description    str    -- description matching CSV format
                                 (e.g. "27 4th Avenue Rent")
        business       str    -- businessName field (the supplier/lender/store);
                                 may be empty
        street_number  int    -- referenced building, if any
        street_code    int    -- streetName lookup int64 (matches _STREET_NAMES)
        address        str    -- combined "<num> <street_name>", or "" if not
                                 applicable
        item_id        int    -- itemName field if set (e.g. for Hunger Food)
        warehouse      str    -- warehouseName for delivery transactions
        employee       str    -- employee GUID for employee-related transactions
        value          float  -- secondary numeric (per-unit price, etc.)
        second_value   float  -- tertiary numeric
        cargo          int    -- cargoName int64 reference
    """
    import gzip as _gz
    import struct as _st

    with open(hsg_path, "rb") as f:
        data = _gz.decompress(f.read())

    # Locate the top-level Transactions field
    top_key = b"\x01\x01" + _st.pack("<I", 12) + "Transactions".encode("utf-16-le")
    top_pos = data.find(top_key)
    if top_pos < 0:
        return []
    queue_start = top_pos + len(top_key)

    # Bound the queue body — it ends before the next known top-level field
    queue_end = len(data)
    for next_field in ("estateTaxes", "deductibleExpenses", "Loans",
                       "businessesIncome", "JobInstances"):
        nk = b"\x01\x01" + _st.pack("<I", len(next_field)) + next_field.encode("utf-16-le")
        pp = data.find(nk, queue_start)
        if pp > 0:
            queue_end = min(queue_end, pp)

    # Each record is anchored by an `amount` (float32) key
    amount_key = b"\x1f\x01" + _st.pack("<I", 6) + "amount".encode("utf-16-le")
    amount_positions = []
    p = queue_start
    while True:
        p = data.find(amount_key, p, queue_end)
        if p < 0:
            break
        amount_positions.append(p)
        p += 1

    if not amount_positions:
        return []

    records = []
    for i, ap in enumerate(amount_positions):
        rec_lo = ap
        rec_hi = amount_positions[i + 1] if i + 1 < len(amount_positions) else queue_end
        rec_lo_pre = amount_positions[i - 1] if i > 0 else queue_start

        amount = _st.unpack_from("<f", data, ap + len(amount_key))[0]
        day    = _read_tagged_value(data, rec_lo, rec_hi, b"\x17\x01", "Day", "int32")
        hour   = _read_tagged_value(data, rec_lo, rec_hi, b"\x17\x01", "Hour", "int32")
        minute = _read_tagged_value(data, rec_lo, rec_hi, b"\x1f\x01", "Minute", "float32")
        bal    = _read_tagged_value(data, rec_lo, rec_hi, b"\x1f\x01", "balance", "float32")

        tx = None
        for tag in (b"\x27\x01", b"\x2d\x01", b"\x01\x01"):
            tx = _read_tagged_value(data, rec_lo_pre, ap, tag, "transactionType", "string")
            if tx:
                break
        if tx is None:
            tx = _read_tagged_value(data, rec_lo_pre, ap, b"\x1d\x01", "transactionType", "int64")

        stnum  = _read_tagged_value(data, rec_lo, rec_hi, b"\x17\x01", "streetNumber", "int32")

        stcode = None
        for tag in (b"\x27\x01", b"\x2d\x01", b"\x01\x01"):
            stcode = _read_tagged_value(data, rec_lo, rec_hi, tag, "streetName", "string")
            if stcode:
                break
        if stcode is None:
            stcode = _read_tagged_value(data, rec_lo, rec_hi, b"\x1d\x01", "streetName", "int64")

        # Parse dynamic $k / $v fields under transactionData
        tx_data = {}
        p_kv = ap
        k_name = b"$\x00k\x00"
        v_name = b"$\x00v\x00"
        while p_kv < rec_hi:
            kp = data.find(k_name, p_kv, rec_hi)
            if kp == -1:
                break
            k_val = None
            for tag in (b"\x27\x01", b"\x2d\x01", b"\x01\x01"):
                k_bytes = tag + _st.pack("<I", 2) + k_name
                pos = data.find(k_bytes, kp - 6, kp + 10)
                if pos != -1:
                    val_pos = pos + len(k_bytes)
                    if val_pos < len(data):
                        if data[val_pos] == 0x01:
                            off = val_pos + 1
                        elif data[val_pos] == 0x2d and val_pos + 1 < len(data) and data[val_pos + 1] == 0x01:
                            off = val_pos + 2
                        else:
                            continue
                        slen = _st.unpack_from("<I", data, off)[0]
                        k_val = data[off + 4 : off + 4 + slen * 2].decode("utf-16-le", "replace")
                        break
            vp = data.find(v_name, kp, rec_hi)
            v_val = None
            if vp != -1:
                for tag in (b"\x27\x01", b"\x2d\x01", b"\x01\x01"):
                    v_bytes = tag + _st.pack("<I", 2) + v_name
                    pos = data.find(v_bytes, vp - 6, vp + 10)
                    if pos != -1:
                        val_pos = pos + len(v_bytes)
                        if val_pos < len(data):
                            if data[val_pos] == 0x01:
                                off = val_pos + 1
                            elif data[val_pos] == 0x2d and val_pos + 1 < len(data) and data[val_pos + 1] == 0x01:
                                off = val_pos + 2
                            else:
                                continue
                            slen = _st.unpack_from("<I", data, off)[0]
                            v_val = data[off + 4 : off + 4 + slen * 2].decode("utf-16-le", "replace")
                            break
                if v_val is None:
                    for tag in (b"\x17\x01", b"\x1d\x01", b"\x1f\x01"):
                        v_bytes = tag + _st.pack("<I", 2) + v_name
                        pos = data.find(v_bytes, vp - 6, vp + 10)
                        if pos != -1:
                            val_pos = pos + len(v_bytes)
                            if tag == b"\x17\x01":
                                v_val = _st.unpack_from("<i", data, val_pos)[0]
                            elif tag == b"\x1d\x01":
                                v_val = _st.unpack_from("<q", data, val_pos)[0]
                            elif tag == b"\x1f\x01":
                                v_val = _st.unpack_from("<f", data, val_pos)[0]
                            break
            if k_val:
                tx_data[k_val] = v_val
            p_kv = max(kp + 1, vp + 1 if vp != -1 else kp + 1)

        biz = tx_data.get("businessName")
        if not biz:
            biz = _read_tagged_value(data, rec_lo, rec_hi, b"\x2d\x01", "businessName", "string")
        if not biz:
            biz = _read_tagged_value(data, rec_lo, rec_hi, b"\x27\x01", "businessName", "string")

        item = tx_data.get("itemName")
        if not item:
            item = _read_tagged_value(data, rec_lo, rec_hi, b"\x1d\x01", "itemName", "int64")

        wh = tx_data.get("warehouseName")
        if not wh:
            wh = _read_tagged_value(data, rec_lo, rec_hi, b"\x2d\x01", "warehouseName", "string")
        if not wh:
            wh = _read_tagged_value(data, rec_lo, rec_hi, b"\x27\x01", "warehouseName", "string")

        val = tx_data.get("value")
        if val is None:
            val = _read_tagged_value(data, rec_lo, rec_hi, b"\x1f\x01", "value", "float32")

        emp = tx_data.get("employee")
        if not emp:
            emp = _read_tagged_value(data, rec_lo, rec_hi, b"\x2d\x01", "employee", "string")
        if not emp:
            emp = _read_tagged_value(data, rec_lo, rec_hi, b"\x27\x01", "employee", "string")

        cargo = tx_data.get("cargoName")
        if not cargo:
            cargo = _read_tagged_value(data, rec_lo, rec_hi, b"\x1d\x01", "cargoName", "int64")

        sec_v = tx_data.get("secondValue")
        if sec_v is None:
            sec_v = _read_tagged_value(data, rec_lo, rec_hi, b"\x1f\x01", "secondValue", "float32")

        # Build address string from streetCode + streetNumber if both present
        addr_str = ""
        if stnum is not None and stcode:
            street_label = ""
            if isinstance(stcode, str):
                street_label = _STREET_STRING_NAMES.get(stcode, "")
            else:
                street_label = _STREET_CODE_NAMES.get(stcode, "")
            if street_label:
                addr_str = f"{stnum} {street_label}"
            else:
                addr_str = f"#{stnum}"
        if not addr_str:
            addr_str = tx_data.get("address") or ""

        category, description = _format_tx_description(tx or 0, biz or "", addr_str, emp or "")

        records.append({
            "day":           day,
            "hour":          hour,
            "minute":        minute,
            "amount":        round(amount, 2),
            "balance":       round(bal, 2) if bal is not None else None,
            "tx_type":       tx,
            "category":      category,
            "description":   description,
            "business":      biz or "",
            "street_number": stnum,
            "street_code":   stcode,
            "address":       addr_str,
            "item_id":       item,
            "warehouse":     wh or "",
            "employee":      emp or "",
            "value":         val,
            "second_value":  sec_v,
            "cargo":         cargo,
        })

    return records


def extract_loans(hsg_path: str) -> dict:
    """
    Read the player's active loans from the HSG's top-level
    `Loans: List<Loan, BigAmbitions>` collection.

    This is the AUTHORITATIVE outstanding-loan figure — it replaces the
    manual "loan snapshot + roll-forward" approximation that the Settings
    tab used to require. When the player has paid off every loan, the list
    is empty and `outstanding` is 0.

    Per-Loan field layout (v0.97.3 probe `archive/probes_v0.97.2/`):
        totalAmount      float32  -- original principal borrowed
        remainingAmount  float32  -- outstanding principal still owed
        dailyInterest    int32    -- daily interest charged, in DOLLARS
                                  --   (calibrated v1.1: 0.0586%/day of the
                                  --    remaining balance on the probe save)
        dailyPayment     int32    -- daily repayment (principal+interest), $
        bankAddress      subobj   -- { streetName int64, streetNumber int32 }

    Returns:
        {
            "count":          int,    # number of active loans
            "total_borrowed": float,  # sum of totalAmount
            "outstanding":    float,  # sum of remainingAmount  ← the headline
            "loans": [ {total, remaining, street_number, street_code}, ... ]
        }
    Returns {"count":0,"total_borrowed":0.0,"outstanding":0.0,"loans":[]}
    when there are no loans or the collection can't be located.
    """
    import gzip as _gz
    import struct as _st

    empty = {"count": 0, "total_borrowed": 0.0, "outstanding": 0.0,
             "daily_interest": 0, "daily_payment": 0, "loans": []}

    with open(hsg_path, "rb") as f:
        data = _gz.decompress(f.read())

    # Top-level Loans field: 01 01 <len=5> L o a n s
    loans_key = b"\x01\x01" + _st.pack("<I", 5) + "Loans".encode("utf-16-le")
    lp = data.find(loans_key)
    if lp < 0:
        return empty

    # The Loans list ends before the next top-level field. In observed saves
    # `Transactions` immediately follows; fall back to a generous window.
    end = len(data)
    for nxt in ("Transactions", "estateTaxes", "deductibleExpenses",
                "businessesIncome", "JobInstances"):
        nk = b"\x01\x01" + _st.pack("<I", len(nxt)) + nxt.encode("utf-16-le")
        pp = data.find(nk, lp + len(loans_key))
        if pp > 0:
            end = min(end, pp)

    ta_key = b"\x1f\x01" + _st.pack("<I", 11) + "totalAmount".encode("utf-16-le")
    ra_key = b"\x1f\x01" + _st.pack("<I", 15) + "remainingAmount".encode("utf-16-le")
    di_key = b"\x17\x01" + _st.pack("<I", 13) + "dailyInterest".encode("utf-16-le")
    dp_key = b"\x17\x01" + _st.pack("<I", 12) + "dailyPayment".encode("utf-16-le")
    sn_key = b"\x17\x01" + _st.pack("<I", 12) + "streetNumber".encode("utf-16-le")
    sc_key = b"\x1d\x01" + _st.pack("<I", 10) + "streetName".encode("utf-16-le")

    # Anchor one loan record per `remainingAmount` occurrence; read the other
    # fields within the slice up to the next remainingAmount.
    ra_positions = []
    p = lp
    while True:
        p = data.find(ra_key, p, end)
        if p < 0:
            break
        ra_positions.append(p)
        p += 1

    if not ra_positions:
        return empty

    loans = []
    for i, rp in enumerate(ra_positions):
        slice_lo = ra_positions[i - 1] if i > 0 else lp
        slice_hi = ra_positions[i + 1] if i + 1 < len(ra_positions) else end
        try:
            remaining = _st.unpack_from("<f", data, rp + len(ra_key))[0]
        except Exception:
            continue
        # totalAmount sits just BEFORE remainingAmount in the record
        total = None
        tp = data.rfind(ta_key, slice_lo, rp)
        if tp >= 0:
            try:
                total = _st.unpack_from("<f", data, tp + len(ta_key))[0]
            except Exception:
                total = None
        # dailyInterest / dailyPayment (int32 dollars) sit AFTER remainingAmount.
        # dailyInterest is the actual daily interest charged in $ (calibrated:
        # 0.0586%/day of the remaining balance on the probe save).
        daily_interest = daily_payment = None
        dip = data.find(di_key, rp, slice_hi)
        if dip >= 0:
            try:
                daily_interest = _st.unpack_from("<i", data, dip + len(di_key))[0]
            except Exception:
                daily_interest = None
        dpp = data.find(dp_key, rp, slice_hi)
        if dpp >= 0:
            try:
                daily_payment = _st.unpack_from("<i", data, dpp + len(dp_key))[0]
            except Exception:
                daily_payment = None
        # bankAddress fields sit just AFTER remainingAmount
        snum = scode = None
        sp = data.find(sn_key, rp, slice_hi)
        if sp >= 0:
            try:
                snum = _st.unpack_from("<i", data, sp + len(sn_key))[0]
            except Exception:
                snum = None
        for tag in (b"\x1d\x01", b"\x17\x01", b"\x27\x01", b"\x2d\x01", b"\x01\x01"):
            k_bytes = tag + _st.pack("<I", 10) + "streetName".encode("utf-16-le")
            pos = data.find(k_bytes, rp, slice_hi)
            if pos >= 0:
                val_pos = pos + len(k_bytes)
                if tag in (b"\x1d\x01", b"\x17\x01"):
                    try:
                        if tag == b"\x1d\x01":
                            scode = _st.unpack_from("<q", data, val_pos)[0]
                        else:
                            scode = _st.unpack_from("<i", data, val_pos)[0]
                    except Exception:
                        scode = None
                else:
                    scode = _parse_string_value(data, val_pos)
                break
        loans.append({
            "total":          round(total, 2) if total is not None else None,
            "remaining":      round(remaining, 2),
            "daily_interest": daily_interest,
            "daily_payment":  daily_payment,
            "street_number":  snum,
            "street_code":    scode,
        })

    return {
        "count":          len(loans),
        "total_borrowed": round(sum(l["total"] or 0 for l in loans), 2),
        "outstanding":    round(sum(l["remaining"] or 0 for l in loans), 2),
        "daily_interest": sum(l["daily_interest"] or 0 for l in loans),
        "daily_payment":  sum(l["daily_payment"] or 0 for l in loans),
        "loans":          loans,
    }
