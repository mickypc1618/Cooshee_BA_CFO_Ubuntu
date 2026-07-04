# Cooshee BA CFO

**Financial analytics, customer insights, and purchasing intelligence for your *Big Ambitions* empire.**

A free, open-source community tool that reads your *Big Ambitions* save file to give you a dashboard of revenue trends, store performance, customer footfall, employee scheduling, and a smart shopping list across all your stores.

Built for *Big Ambitions* Early Access 0.10. Not affiliated with Hovgaard Games — *Big Ambitions* is their trademark.

---

## Latest release — v1.0

*Your virtual finance & operations team for Big Ambitions.* Point it at your save folder, hit **Save & Import**, and the tool reads your game — transactions, customers, employees, properties, recipes and stock — then hands it to a board of executives who surface what actually matters in plain English.

- **🏛 Your C-suite, your dashboard** — CEO, CFO, COO, CCO and CIO each own a set of tabs and an **Insight & Alerts** office page for their area.
- **🔔 ~17 smart alerts, auto-routed** — wage/loan/idle-cash (CFO); excess stock, items you could make, machine shortfalls, expansion gaps (COO); revenue decline, browse-only customers, opening-hours tuning, roster gaps (CCO); data gaps (CIO); best/worst store (CEO).
- **🏭 Manufacturing on the real machines** — every product shows its full 10-machine production line, with machine capacity vs how many you own and a costed ingredient order.
- **📦 Stock on hand** — per-warehouse/factory/store inventory with grand totals, read live from your save.
- **🏙 City intelligence + automation** — Properties with addresses/rent/owner and an "Area peers" competitor column; businesses auto-populate; HR & loan tracking now fully automatic.

**Full notes:** see `RELEASE_NOTES.md` in the download, or `releases/v1.0.md` in this repository.

---

## What you get

- **CFO** — daily executive briefing with KPI cards and per-store cost summaries.
- **Finance** — daily and weekly P&L across every business, including est. COGS per store.
- **Businesses** — per-store revenue/profit charts, hourly customer footfall, satisfaction scores, weekly staff schedule with man-hours per workstation.
- **Customers** — paying vs browsing visitors, customer trends, peak hours per store.
- **Items** — daily sales table, suggested weekly shopping list (with lost-sales correction), suggested daily delivery list per store.
- **Team** — full employee roster across all your businesses with skill levels, wages, satisfaction, scheduled hours and resignation-risk flags.
- **Todos** — note system with day-stamped reminders, repeating weekly to-dos, and per-day notes attached to your finance view.
- **Consultant** — automated alerts when wages spike, revenue drops, or support unit costs eat into retail profit.

All data stays on your PC — nothing is sent anywhere.

---

## Requirements

- Ubuntu or another Linux distribution.
- **Python 3.10 or newer.** Most Linux distributions come with Python pre-installed.
  To confirm Python is installed: open a terminal and run `python3 --version`. If it is not installed, install it using:
  `sudo apt update && sudo apt install python3`
- *Big Ambitions* Early Access 0.10 running via Steam Play / Proton.
- A modern web browser (Chrome, Firefox, or any Chromium-based browser).

No additional Python packages are required — the tool uses only the standard library.

---

## Installation

1. Download or clone the repository to a folder on your PC, for example:
   `~/Downloads/Cooshee_BA_CFO/`
2. Make sure the startup script is executable:
   `chmod +x start_server.sh`

---

## First-time setup

1. **Start the dashboard.** Open a terminal in the folder where you extracted the tool and run `./start_server.sh`. A message will appear showing `URL : http://localhost:8765`, and your browser should open the dashboard automatically. If it doesn't, navigate to `http://localhost:8765` manually.
2. **Open the Settings tab** (⚙ in the top navigation).
3. **Set your Empire / Company Name** at the top.
4. **Set the Save Game Folder.** Paste the Linux/Proton folder path that contains your `Recover Midnight.hsg` file.
   Depending on how you installed Steam, the path typically looks like one of the following:
   
   - **Standard Steam Install:**
     `/home/YOUR_USERNAME/.local/share/Steam/steamapps/compatdata/1331550/pfx/drive_c/users/steamuser/AppData/LocalLow/Hovgaard Games/Big Ambitions/SaveGames/EA 0.10/SOMETHING==`
     *(Note: `.local` is a hidden folder in your home directory; press `Ctrl + H` in your file manager to show hidden files).*
     
   - **Snap-based Steam Install:**
     `/home/YOUR_USERNAME/snap/steam/common/.local/share/Steam/steamapps/compatdata/1331550/pfx/drive_c/users/steamuser/AppData/LocalLow/Hovgaard Games/Big Ambitions/SaveGames/EA 0.10/SOMETHING==`
     
   - **Flatpak-based Steam Install:**
     `/home/YOUR_USERNAME/.var/app/com.valvesoftware.Steam/.local/share/Steam/steamapps/compatdata/1331550/pfx/drive_c/users/steamuser/AppData/LocalLow/Hovgaard Games/Big Ambitions/SaveGames/EA 0.10/SOMETHING==`
5. **Add your businesses.** For each one, set:
   - **Name** (must match what shows in-game).
   - **Type** — *Retail*, *Support* (HQ, delivery company, etc.), or *Closed*.
   - **Addresses.** Add the street address(es) and a **From Day** = the in-game day you rented the property. This is important: shared costs like Health Insurance and HR Training won't be charged to a business before its From Day.
   - **Closed Day** (only for closed stores).
6. **Add your HR Managers** in the bottom section if you use any.
7. **Save your game in *Big Ambitions*** (Save & Exit, or just let it autosave). The tool reads your transactions, businesses, loans and more **directly from the save file** — no CSV export needed.
8. **Click 💾 Save Settings & Import Data** in the top-right of the dashboard. This saves your settings, then reads your save file and imports everything (~10 seconds). Any property you've rented in-game that you didn't add in step 5 is **auto-populated** — open Settings afterwards to set its Category (a "Missing Category" reminder will guide you).

That's it. You'll see your data populate across every tab.

---

## Daily usage

Every few in-game days (or whenever you want fresh numbers):

1. **Save your game** in *Big Ambitions*.
2. **Click 💾 Save Settings & Import Data** in the dashboard header.

The import is **additive** — your accumulated history is preserved.

**Important:** the save file keeps only the most recent ~1,000 transactions, and older entries roll off as you play. **Import every few in-game days** (3–7 is ideal) so nothing is permanently lost. As an extra safety net, periodically copy `BA_data.db` and `BA_settings.json` to a backup folder. *(The old EconoView `Transactions.csv` export still works as a fallback if you have one on disk, but it's no longer required.)*

---

## Stopping the server

Press **Ctrl + C** in the terminal window where the server script is running. This stops the server cleanly.

---

## Upgrading to a new version

Upgrading is now **install-over-the-top** — your data never moves, so it can never be lost.

**Why this is safe:** the download ZIP/repository contains *only* program files (the `.py` files, `BA_dashboard.html`, `start_server.sh`, the boardroom photos, etc.). It does **not** contain any of your data — your database, settings, and mappings live only in your folder and are never in the ZIP. So when you copy the new program files over your folder, your data files are simply left alone.

**Steps:**

1. Download the new ZIP (e.g. `Cooshee_BA_CFO_v0.97.3.zip`) and extract it. You'll get a folder like `Cooshee_BA_CFO_v0.97.3`.
2. Open that extracted folder, select **everything inside it**, and **copy** it.
3. Open **your existing tool folder** (the one you've been launching `start_server.sh` from) and **paste** (overwrite) the files.
4. Make sure to set executable permissions on the startup script again:
   `chmod +x start_server.sh`
5. Launch `./start_server.sh` as usual. The dashboard opens with all your history intact, running the new version.

That's it — no picking out data files to copy, no fresh folder to maintain. Keep using the **same folder** every time you upgrade.

> **If you customised the boardroom photos** (replaced any of the `.jpg` files in the `cooshee_photos` folder with your own): step 3 will overwrite them with the shipped defaults. Either keep a copy of your custom photos and paste them back after upgrading, or simply un-tick / skip the `cooshee_photos` folder when copying. (Your own in-game character portrait at the head of the table is read live from your save folder, so that one always stays yours automatically.)

**Important:** never modify any `.py` or `.html` file by hand. Path-related issues from older versions are fixed in newer releases.

*(The old "extract to a fresh folder and copy your data across" method still works too if you prefer it — your data files are `BA_data.db`, `BA_settings.json`, and any `BA_address_map.json` / `BA_item_rules.json` / `BA_importer_names.json` / `BA_item_prices.json` that exist in your folder.)*

---

## Troubleshooting

**"Python was not found"** — install Python 3.10+ using `sudo apt install python3`. Then run `./start_server.sh` again.

**The dashboard opens but says "save_dir_not_set"** — go to ⚙ Settings, paste your save folder path, then click 💾 Save Settings & Import Data.

**Team tab shows no employees** — make sure the game has saved at least once after you opened it (the game writes `Recover Midnight.hsg` at ~23:16–23:24 in-game time). Also confirm the Save Game Folder path is correct.

**Import says "0 new transactions"** — **save your game in *Big Ambitions* first** (so the save file is up to date), then click 💾 Save Settings & Import Data again. The tool reads transactions from the freshest save file in your save folder.

**Cleaning Station hours look too high** — fixed in v0.94+. The store's overall opening window is now excluded from cleaning man-hours.

**"Other" costs allocated to a business before it was rented** — fixed in v0.94+. Make sure the business's address has the correct **From Day** value in Settings.

**Port 8765 already in use** — the server will automatically try the next available port from 8766 to 8775 and open the browser at whichever one it found. Look at the terminal window for a line like `(default port 8765 was busy — using 8766 instead)`. If all ports in that range are taken, close any other running copy of Cooshee BA CFO and try again.

---

## File layout

After extraction, you should have:

```
Cooshee_BA_CFO/
├── start_server.sh             ← run this to launch
├── BA_server.py                ← HTTP server
├── BA_tool.py                  ← data importer + summary builder
├── BA_hsg_reader.py            ← save-file parser
├── BA_settings.py              ← settings helpers
├── BA_dashboard.html           ← the entire UI (single file)
├── BA_item_ids.json            ← workstation / item ID → name mappings
├── cooshee_photos/             ← boardroom executive portraits + skyline (replaceable)
├── README.md                   ← this file
├── RELEASE_NOTES.md            ← what changed in this version
└── LICENSE                     ← MIT
```

After your first run, the tool will also create:

```
BA_data.db                      ← your local SQLite database
BA_settings.json                ← your saved settings
BA_address_map.json             ← address ID → store name mapping
BA_item_rules.json              ← per-item rules (ignore / redirect)
BA_importer_names.json          ← importer code → friendly name overrides
```

**Keep `BA_data.db` and `BA_settings.json` backed up periodically.** They are the only files that contain your accumulated data.

---

## Privacy

The tool runs entirely on your PC. It listens on `localhost:8765` only — no external connections are made, nothing is uploaded anywhere. You can verify this by reading `BA_server.py` (it's around 800 lines of plain Python).

---

## Contributing

The save file binary format is documented in `Data_Dictionary.md`. If you discover new fields, item IDs, or skill IDs, please open an issue or pull request with your findings.

Areas where contributions are particularly welcome:
- Translating unknown skill / item IDs.
- Reading additional fields from the save file (delivery contracts, loan terms, marketing campaign data).
- Localising the UI.

---

## Licence

MIT — see `LICENSE`. You are free to use, modify, and redistribute, including commercially. Provided as-is, with no warranty.

---

## Feedback

Email **feedback@gamer.cooshee.com**, or open an issue on the project page.

*Big Ambitions* is a trademark of Hovgaard Games. Cooshee encourages the Hovgaard team to continue working on this amazing game — well done Hovgaard team!
