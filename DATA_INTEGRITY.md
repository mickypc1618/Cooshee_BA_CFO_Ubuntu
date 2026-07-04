# Licensed under the MIT License

# Data Integrity — how Cooshee BA CFO keeps (and can lose) your history

This document records exactly how the tool ingests data, what can cause data
loss, and how the tool behaves when data is missing. It is the source of truth
for the "Save Watching", "Data Backups", "Reset From a Day" and gap-handling
features. Keep it in sync with the in-app Help tab.

---

## 1. The 1,000-transaction cap (the root constraint)

*Big Ambitions* stores only the **most recent ~1,000 transactions** in the save
file (`Recover Midnight.hsg`, a `Queue<Transaction>` of fixed capacity). Older
transactions **roll off and are gone from the save** as new ones are written.
The legacy EconoView `Transactions.csv` export has the **same ~1,000 limit**.

The tool's database (`BA_data.db`) is **cumulative** — every import *adds* new
rows and never deletes (except an explicit Reset/Restore). So your long-term
history is safe **as long as you import often enough that no transaction rolls
off the save un-imported.**

### What this means in practice
- A large empire (≈20+ businesses) generates **1,000+ transactions per in-game
  day**. For such a save, **one in-game day** can be more than the whole window.
- **Import at least once per in-game day.** The Auto watch mode (below) does
  this for you.
- **Never fast-forward several in-game days without an import in between** — any
  transactions beyond the most recent 1,000 are unrecoverable from the save.

---

## 2. Save Watching (Settings → Save Watching)

Controls how the dashboard pulls new saves:

| Mode | Behaviour while running |
|------|--------------------------|
| **Off** | No automatic import. You import manually with 💾. |
| **Ask** | When a newer save appears, a banner asks before importing. |
| **Auto** *(default)* | Imports new saves automatically at the chosen interval. |

- **Interval (minutes):** how often the tool checks for a newer save. Keep it
  **shorter than the time it takes you to make 1,000 in-game transactions** (for
  big empires, well under one in-game day).
- **On launch the tool ALWAYS asks** before importing — it never silently
  imports when you start it. This protects you after reloading a game backup
  (see §4): nothing is imported until you confirm.

Implementation: front-end polls `/api/check_save` (detect-only, no import) and,
per mode, either shows the banner or calls `/api/refresh` (which imports only
when the freshest save's mtime has advanced and is ≥3 s old). "Not now" records
the dismissed save's mtime so Auto mode won't import that same save either.

---

## 3. Data Backups (Settings → Data Backups)

- Before **every import**, the tool snapshots `BA_data.db` (+ `BA_settings.json`)
  into a **`Backups/`** folder — **one snapshot per in-game day**, retaining the
  **N most recent** (Settings → "Keep N backups", default **10**).
- **Restore** any snapshot from Settings. Restoring first backs up your *current*
  data (a `…_pre-restore.db` file), so a restore is itself undoable.
- Use this to recover from a bad import, or to roll back the tool to match a
  game-version rollback.

Endpoints: `GET /api/backups` (list), `POST /api/restore_backup` (overwrite the
live DB with a chosen snapshot; path-traversal-guarded to the `Backups/` folder).

---

## 4. Reloading a game backup (timeline divergence / "save-scum")

If you load an earlier game save and replay, your timeline **branches**: the
replayed days have *different* cash balances and transactions than the originals,
on the *same day numbers*. Importing the new branch on top of the old data
double-counts the diverged day(s).

**Handle it:** Settings → **⚠ Reset Data From a Day** → enter the branch day →
Reset. This deletes the tool's `transactions`, summaries and item-sales **from
that day onward** (your **daily notes are kept**, earlier days untouched). Then
Save your game and import the new branch. Because launch always *asks*, the tool
won't import the reloaded save before you've had a chance to reset.

Pre-divergence days (before the branch) are identical in both timelines and are
left intact.

---

## 5. How the tool behaves when data is missing

- **Gap detection:** if days are missing *inside* the imported range (e.g. days
  rolled off before import), a banner appears on every tab: *"No data for N
  in-game day(s) (X–Y)…"*.
- **Averages** (CFO/Finance/Customers/Items) are computed over the **days that
  have data** — a gap is *skipped*, never counted as a zero day, so it does not
  drag averages down. It simply means fewer data points.
- **Shopping & delivery suggestions** are built from the **most recent days that
  have sales data**; with a gap they fall back to the nearest available data and
  are less precise until a few complete days accumulate.
- A partially-imported day (some transactions captured, others rolled off) shows
  reduced totals for that day. Deterministic daily charges (rent, marketing,
  health insurance) can be reconstructed from a complete day if needed; activity
  figures (revenue, wages, purchases) cannot.

---

## 6. Mod compatibility

The tool relies on the game **saving at normal intervals** so it can import
before the 1,000-transaction window overflows. It is therefore **not compatible
with mods that skip/advance multiple in-game days at once** (e.g. "skip day"
mods): the game writes far more than 1,000 transactions between saves, so most
of those days never reach the tool and are permanently lost. Play at normal
time progression if you want complete records.

---

## 7. Transaction type decoding (parser)

Transactions are read from the save's `Transactions` queue and categorised by
`transactionType` (see `BA_hsg_reader.TX_TYPE_INFO`). Confirmed codes include:
1 = Rent, 2 = **Wage** (daily employee pay), 3 = Revenue, 5 = Parking Ticket,
10 = Marketing, 18 = Item Purchase, 34 = Public Parking, 37 = HR Training,
38 = Replacement Wage, 42 = Interior Designer, 51 = Health Insurance.

> **History note (v0.98):** before v0.98, types 2/5/10/37/38/51 were unmapped and
> fell into "Other", so in save-only (no-CSV) mode **employee wages were dropped
> from the wages KPI**. v0.98 maps them correctly. Dedup is now precision-tolerant
> (amount to 2 dp, balance to whole units) so the same transaction read from the
> HSG (2 dp) and the CSV (4 dp / integer balance) collapses to one row instead of
> double-counting.
