# Cooshie BA CFO — v1.0
*Released 2026-06-23*

## Cooshie BA CFO — your virtual finance & operations team for *Big Ambitions*

Point it at your save folder, hit **💾 Save & Import**, and the tool reads your game — transactions, customers, employees, properties, recipes and stock — then hands it to a board of executives who surface what actually matters in plain English. No spreadsheets, no manual data entry.

- **Your C-suite, your dashboard** — CEO, CFO, COO, CCO and CIO each own a set of tabs and an **Insight & Alerts** office page for their area of responsibility.
- **~17 smart alerts, auto-routed** — wage / overhead / loan-interest / idle-cash warnings (CFO); excess stock, items you could make in-house, machine shortfalls, expansion gaps, dead stores (COO); revenue decline, browse-only customers, opening-hours tuning, roster gaps (CCO); data gaps (CIO); best/worst store portfolio (CEO).
- **Finance at a glance** — daily/weekly revenue, COGS-adjusted profit, cashflow, plus exact net worth, cash and loan balance read straight from the save.
- **Items & shopping** — per-store sales, weekly purchase/delivery suggestions (with lost-sales correction + contingency), live importer prices, and **Stock on hand** per warehouse/factory/store.
- **Manufacturing** — a weekly production plan, the game's real 10-machine production lines, machine capacity vs how many you own, and a costed raw-ingredient order.
- **Team** — your full roster from the save: wages, skills, hours, satisfaction, store assignment, resignation risk.
- **Properties** — every building in the city: real address, district, rent/deposit/price, owner, foot traffic, customer capacity, and **Area peers** competitor density.
- **Customers** — hourly footfall by day, paying vs browse-only, and satisfaction sub-scores.
- **Set-and-forget data** — businesses auto-populate from the save, items auto-name from the game catalog, daily backups with safe restore.

---

## What's new in v1.0

## Boardroom (landing page)

- **New:** The dashboard is now organised by board member. The header shows **Boardroom** plus a dropdown per executive (CEO / CFO / COO / CCO / CIO); each lists that member's tabs, led by **🔔 Insight & Alerts**. The Boardroom executive cards open the same menus.
- **New:** Each board member has their **own office page** (their Insight & Alerts) — portrait, name, an insight block for their area, and their alerts. Previously every page showed the CFO.
- **New:** A **breadcrumb title bar** under the header shows which member + tab you're viewing (e.g. "COO › Manufacturing").
- **New:** The **CEO page** shows your editable **Mission & Vision** (set in Settings).
- **Changed:** **Businesses** moved from the COO to the **CCO**.
- **Bug fix:** Header dropdowns work from every tab (previously hidden once you left the Boardroom), and the header highlights the correct member on an Insight & Alerts page.

## Insight & Alerts (per board member)

- **New:** Alerts are attributed to the executive who owns them, and each member's page filters to just theirs (with an "all members" view + per-member counts).
- **New alerts — CFO:** low employee satisfaction (resignation risk); rent on a closed business; loan interest heavy vs profit; negative interest on idle cash. (Plus the existing wages / low-day revenue / support-overhead checks.)
- **New alerts — COO:** items you buy that you could manufacture (only above a configurable ~$330k/day revenue threshold, since factories are capital-heavy); excessive stock vs weekly sales; staffed store with no revenue; under-served-district expansion; machine-capacity shortfall.
- **New alerts — CCO:** revenue falling 3+ days; high browse-only customers; stores that could extend opening hours; quiet hours worth closing; workstation unstaffed on some weekdays / uneven workstation hours.
- **New alerts — CIO:** businesses missing a Category; a business whose Category disagrees with what the game reports. **CEO:** best & worst store by weekly profit.

## Items Tab

- **New:** **Stock on hand** — a collapsible section showing current inventory read live from the save, broken down **per location** (warehouses/factories first) with a **grand total per item**.

## Manufacturing Tab

- **New:** Real machines — each product shows its full **production line** (the game's 10 real machines), replacing the old single-"workstation" model.
- **New:** Machine-capacity table — hours each machine type is needed **per day** across all your products, how many you need, and a **red flag** where you own too few.
- **New:** Factory setup — your operating hours/day + how many of each machine you own.
- **New:** Production plan gained **Produce / day** and **Hrs / day** columns.
- **Bug fix:** the make-list shows every craftable product you've **ever** sold; recipes keyed by display name (Youth Novel, Slushie) now show their rates.

## Properties Tab

- **New:** **Area peers** column — operating businesses of the same category in the same district, with how many are yours, e.g. `3 (1)`.
- **Bug fix:** Cinemas and theatres were being shown as "Apartment" — the save's category codes 40/41 are now correctly decoded as **Cinema** / **Theater** (fixes every cinema/theatre's category across the city).

## Settings

- **New:** Editable **Mission & Vision**; **Alert Thresholds** (manufacturing-suggestion revenue gate, default $330k/day).
- **Removed:** **HR Managers** and **Loan Balance Tracker** sections — both are now automatic (insurance/training split by category; loan balance read from the save).
- **Changed:** Businesses auto-populate from the save (ADD-only) and now arrive with the right **Type and Category** read from the game (Law Firm → Legal, Clothing Store, Cinema, Warehouse, Factory, …) — you usually only set the opened/closed day. Existing rows are never overwritten; a CIO alert flags any Category that disagrees with the game.
- **Changed:** clearer address help (a business can't relocate — close + reopen as a date-stamped address history); safer Restore with a permanent-data-loss warning when going far back.

## Data Lab

- **Changed:** Renamed to **Item Rules** and slimmed — only items needing attention show by default; the full ID tables sit behind an Advanced expander. Saving is merge-based so it can't drop off-screen rules.

## Help Tab

- **Changed:** Help rewritten across the Boardroom, Insight & Alerts, Manufacturing, Items, Properties and Settings sections to match v1.0.

## Under the hood

- **New:** `extract_stock()` (per-building cargo), `extract_loans().daily_interest` (calibrated), `manufacturing` config + `/api/manufacturing_config`, `/api/stock`, `ALERT_OWNER` routing + `board_member` on alerts, `/api/properties` peer counts. `BA_recipes.json` now carries each recipe's real `machines` line. Schemas in `Data_Dictionary.md` §28/§29.
- **Changed:** HR Training cost splits per-business by category (no `hr_managers` needed). Backup retention now also prunes one-off event backups.
- **Fixed:** save category codes 40/41 decode as **Cinema/Theater** (were "Apartment"); `SAVE_CATEGORY_MAP` / `map_save_category()` translate save categories to the tool's Type/Category so businesses auto-populate fully typed. Data Dictionary §22.
