# QuantChain

An options open-interest monitor for NSE stocks and indices on Dhan market data: it finds the strikes where option writers hold their biggest positions, follows how those walls move through the day, keeps a running directional read from those moves, and alerts you when the price reaches a wall.

It watches 84 instruments out of the box — Bank Nifty, Midcap Nifty and 82 NSE stocks. Once started it runs on its own through the trading day: it collects the option chains, scores them, raises alerts, and after the close stores the day and computes the daily volatility readings. You read all of it in your browser at `http://localhost:8055`.

It runs entirely on your own computer, in Docker, behind a login. Nothing is sent anywhere except requests to Dhan for market data and, only if you set it up, alert messages to your own Telegram chat. The page's stylesheet and fonts are part of the app, not fetched from the internet.

**This is not official Dhan software and not investment advice.** It is a data and analytics tool; every trading decision is yours.

---

## Contents

- [What you need](#what-you-need)
- [Setup](#setup)
- [Day-to-day use](#day-to-day-use)
- [What runs automatically](#what-runs-automatically)
- [The screen, piece by piece](#the-screen-piece-by-piece)
- [Alerts](#alerts)
- [Net streak, Since and DTE](#net-streak-since-and-dte)
- [Gamma metrics](#gamma-metrics)
- [Implied against realised volatility](#implied-against-realised-volatility)
- [Three files you keep up to date](#three-files-you-keep-up-to-date)
- [The maintenance scripts](#the-maintenance-scripts)
- [Where your data lives](#where-your-data-lives)
- [Fonts](#fonts)
- [The tests](#the-tests)
- [Troubleshooting](#troubleshooting)
- [Licence](#licence)

---

## What you need

- **Docker Desktop** (Mac or Windows), or Docker with Docker Compose on Linux — https://www.docker.com/products/docker-desktop/
- **A Dhan trading account with API access**: you need its client ID and an access token, from your Dhan account's API settings.
- An internet connection: the first start downloads the Python base image and packages, and the app reaches Dhan for data.

---

## Setup

### 1. Fill in the settings file

In the project folder, copy `.env.example` to a new file named `.env`, open it in a text editor and fill in the four required lines:

```env
DHAN_CLIENT_ID=your Dhan client ID
DHAN_ACCESS_TOKEN=your Dhan access token
DASHBOARD_USER=any username you choose
DASHBOARD_PASSWORD=any password you choose
```

The username and password are your own choice: the browser asks for them when you open the dashboard, and the dashboard will not start without them. Files starting with a dot can be hidden — on a Mac, `Cmd + Shift + .` shows them in Finder; on Windows, turn on "Hidden items" in File Explorer's View menu.

`.env.example` also lists the optional settings, each with a line on what it does: Telegram, the pace of requests to Dhan, the log level, and connection tuning. All of them can wait until you want them.

`.env` stays on your computer. It is listed in `.gitignore` and is not built into the Docker image. The app rewrites the `DHAN_ACCESS_TOKEN` line itself when it renews your token at the end of each trading day, and keeps a copy of the previous file as `data/.env.bak`.

**Is this safe?** The dashboard only listens on your own computer (`127.0.0.1:8055`) — it is not reachable from your home network or the internet, even by other devices on your Wi-Fi. The services talk to each other inside Docker's own network, on ports that are not opened to your computer. The login is a further layer on top of that.

### 2. Start it

- **Mac:** double-click `start.command`.
- **Windows:** double-click `start.bat`.
- **Linux, or any terminal:** in the project folder, run `docker compose up -d --build`.

The start file checks that Docker is running, that `.env` exists and has the four required values — and names any that are missing — and that `schedule_config.json` and `assets/assets_select.csv` are in place. It then builds and starts the five services, waits for the dashboard to answer and opens it in your browser. The first start takes a few minutes; later starts take seconds unless something changed.

The first time, your computer may refuse to open the start file. **Mac:** right-click (or Control-click) it, choose **Open**, then **Open** again; or go to System Settings → Privacy & Security and click **Open Anyway**. **Windows:** on "Windows protected your PC", click **More info**, then **Run anyway**. Once per file.

### 3. Open the dashboard

Go to `http://localhost:8055` and log in with the username and password from `.env`.

### 4. Stop it

Double-click `stop.command` (Mac) or `stop.bat` (Windows), or run `docker compose down`. Everything in `data/` is kept.

---

## Day-to-day use

| What you want to do | How |
|---|---|
| Start the app | `start.command` / `start.bat`, or `docker compose up -d --build` |
| Stop the app | `stop.command` / `stop.bat`, or `docker compose down` |
| Watch what it's doing | `docker compose logs -f`, or one service: `docker logs oi-system-engine` |
| Pick up an edit to `.env` | stop the app, then start it again |
| Pick up an edit to `schedule_config.json`, `assets/assets_select.csv` or `data/holidays.txt` | stop the app, then start it again (they are read once, at start) |
| Pick up a code update | the start file, or `docker compose up -d --build` |

**Start it before 09:15 and stop it once the end-of-day run has finished** — on a normal day about 16:00 (see [What runs automatically](#what-runs-automatically)). The run renews your Dhan token and writes it into `.env`; the next start picks it up. If the app is not running after the close, that day is missing from the history the volatility readings are built from.

**Dhan tokens last 24 hours.** If the app has been stopped for longer — over a weekend, for example — the token in `.env` will have expired: get a fresh one from Dhan, paste it in, then start the app.

---

## What runs automatically

The five services are:

| Service | Container | Job |
|---|---|---|
| Engine | `oi-system-engine` | Collects the option chains from Dhan and marks the walls. The only part that writes market data. |
| Price feed | `oi-system-ohlc-engine` | Fetches live prices every 5 seconds and passes them on. Keeps nothing on disk. |
| Scorer | `oi-system-oi-daemon` | Scores every snapshot: wall moves, the directional read, gamma and the daily IV reading. |
| Alerter | `oi-system-hit-daemon` | Compares every price with the current walls and raises the alerts. |
| Dashboard | `oi-system-dashboard` | The web page. Only reads. |

**During the session** — 09:15 to 15:30 on weekdays by default, skipping the dates in `data/holidays.txt` (see `schedule_config.json`) — the engine sweeps the nearest expiry of every instrument, one after another. Dhan accepts about ten option-chain requests per rolling minute for the whole account, so a sweep of 84 instruments takes about 7.4 minutes and every instrument is collected about twice in each 15-minute block. The scorer works on each snapshot as it arrives, and the alerter checks every price against the latest walls.

**Once per trading day, right after 15:30**, the engine:

1. Fetches every configured expiry of every instrument once (about 22 minutes). This is the only time the later expiries are collected, and the day's IV reading is made from this snapshot.
2. Archives the day's closing snapshot, closes the stories on contracts that have expired, replays the day's gamma and IV readings, prunes old rows, and renews the Dhan token in `.env`.

It does this **once** a day. The date is written to `data/eod_last_run.txt` before the run starts; an engine restarted later the same day reads that file, logs "already happened" and sleeps. A run that is interrupted is not repeated that day. If you ever need the run repeated, stop the app, delete that file, and start the app after 15:30.

---

## The screen, piece by piece

### The header

Two dots show whether data is flowing: **OI** for the engine's collection, **Px** for the price feed. Green is fresh, amber is late, red is stale or missing. Outside the schedule both read **OFF-HOURS** in grey.

### Main tab

- **The alert ticker** across the top scrolls the latest alerts. Hover a badge for its details — type, wall, level, streak and time.
- **The Scores table** has one row per instrument, for its nearest expiry, sorted strongest read first. You can sort and filter any column.

  | Column | Shows |
  |---|---|
  | Time | When the row was last scored |
  | Asset | The instrument and its expiry |
  | PCR | Put-call ratio of open interest |
  | DTE | Trading days to expiry |
  | Net streak | The directional read (see [Net streak, Since and DTE](#net-streak-since-and-dte)); the row colour follows it |
  | Streak | Each side's own run of wall moves, signed: `CE +3 / PE -1` |
  | Since | Trading days since each side's wall last moved |
  | Status | `Today` if a wall moved today, `Older` if a story is still running, `None` if there is no story |
  | Alerts | Whether the instrument alerted today |

- **Click a row** to open the detail panel on the right (the `‹` tab on the right edge closes and reopens it). It shows the **Total OI** card — total call and put open interest, the first and second walls on each side with their distance from the price, and how close the second wall is to the first — the instrument's **Recent Alerts**, its **Gamma Metrics** and its **IV Analysis**.

### The two drawers (bottom)

Click a drawer's bar to open it; each shows the instrument selected in the table.

- **HISTORY** — every wall move and alert for the instrument, with counts per side.
- **OVERLAY** — a chart of the day in one of three modes: **Price + GEX** (the price with the gamma levels drawn across it), **IV / RV** (implied against realised volatility, with **RV Window** buttons for 25, 90, 180 and 252 days) and **VoVol** (how much implied volatility itself has been moving). In Price + GEX and IV / RV a **Lookback** strip above the chart (22, 90, 180 and 252 days) chooses how much history the OVERPRICED and UNDERPRICED markers are judged against. A side panel lists the levels, the spot and volatility figures, and the IV alerts.

### Charts tab

- **Net streak pies** — how many instruments read bullish, bearish or neutral, per index: as a simple count, among each index's heavyweights, and weighted by each stock's index weight.
- **Sentiment** — the weighted net streak of each index over the last 30 days.
- **IV / RV Ratio** — every instrument's implied volatility divided by its realised volatility, for the RV window you choose.

---

## Alerts

An alert fires when the price reaches one of an instrument's walls. There are five kinds:

| Alert | Means |
|---|---|
| ENTRY | Price reached a wall on the wrong side of the running read |
| RANGE ENTRY | Price reached a wall with no directional read running |
| REVERSAL | A wall moved the opposite way and ended the read |
| EXIT - PARTIAL | Price reached the nearer wall; the move may run further |
| EXIT - COMPLETE | Price reached the far wall; the predicted move is done |

Reaching a wall means the predicted move **completed** — not that it failed. Only the far wall ends the read; the near one is a waypoint. Each wall alerts at most once per kind per day.

**Telegram.** Put a bot token and a chat id in `.env` (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` — create the bot with Telegram's BotFather) and every new alert is also sent to that chat; `TELEGRAM_TOPIC_ID` sends them into one topic of a group. A failed or refused message is noted in the log and never interrupts the app.

---

## Net streak, Since and DTE

The dashboard shows one direction per instrument and two plain counts beside it.

**Net streak** — "which way have the walls been moving, and how many times?" It is built purely from wall movement. A wall is the strike holding the most open interest on its side; every time it moves the same way again, that side's streak grows by one, and a move the other way starts a new story at one. The number is the two sides' signed streaks averaged: `BULL +3.0` is both walls on a run of three upward; `BULL +1.5` is one wall on a run of three and the other with no story.

**Since** — "how long ago did each wall last move?" Trading days since the call wall and the put wall last moved, shown as `CE 0 / PE 3`. 0 means today. A dash means that side has no live story.

**DTE** — "how many trading days are left in this expiry?" 0 on expiry day.

**Direction is decided by sign alone:** above zero is Bullish, below zero Bearish, exactly zero Neutral. On the Charts-tab pies, Neutral is split in two, because zero can mean two different things: **Neutral - Balanced** (two live stories pulling opposite ways and cancelling out — there is a view, and it is contested) and **Neutral - No Thesis** (no live story at all).

---

## Gamma metrics

Alongside the open-interest read, the scorer computes four gamma metrics per instrument, on every snapshot of the nearest expiry. The per-contract figure is `gamma × open interest × spot × 0.01`. Dealers are taken to be **short calls and long puts** — the usual reading of the Indian market, where retail traders buy calls and sell puts — so call gamma counts negative and put gamma positive in the net figure. Contracts with open interest of 100 or less are left out.

1. **Absolute gamma (top 3)** — "where is the pinning magnet?" The three strikes with the most gamma, calls and puts together. The first is the main pinning strike, and the **pinning zone** is that strike ±0.2%: when the price enters it, hedging both ways tends to stall it.
2. **Call wall** — "where will rallies stall?" The strike with the most call gamma.
3. **Put wall** — "where will drops stop?" The strike with the most put gamma.
4. **Zero gamma** — "where does the regime flip?" The level, between strikes, where net gamma changes sign. **Positive** means stabilising (dealers' hedging damps moves), **negative** destabilising (it amplifies them); **monotonic** means no crossing in the strikes collected.

Gamma metrics are for reading only: they never raise an alert. You see them on the Gamma Metrics card and in the Overlay drawer's Price + GEX mode.

---

## Implied against realised volatility

Once a day, from the snapshot taken after the close, the scorer makes one implied-volatility reading per instrument at a constant 25 trading days to expiry, interpolated between the two expiries either side of that horizon. It compares it with the realised volatility — how much the price actually moved — over the last 25 trading days, as a log ratio, and scores today's ratio against its own history at the four lookbacks. A clearly high reading shows as **OVERPRICED** and a clearly low one as **UNDERPRICED**, on the IV Analysis card and as markers in the Overlay drawer.

It needs 26 days of archived closes before the first reading, so after a fresh start the IV card stays empty for about five weeks. Only option quotes with a narrow enough bid-ask spread count towards the reading, so an instrument with thin quotes on the day can miss its reading.

---

## Three files you keep up to date

### `data/holidays.txt` — market holidays

One date per line as `dd/mm/yyyy`; lines starting with `#` are notes. On a listed date nothing is collected and the end-of-day run does not happen, and the date is not counted as a trading day in DTE, Since and the volatility arithmetic.

**The file lists the NSE trading holidays from April 2026 to the end of 2026, plus four provisional 2027 dates.** Add each new year's dates as soon as NSE publishes its trading-holiday list — late in the year, on nseindia.com — and **before year-end**: in December the app already tracks January expiries, and a missing holiday makes the days to them, and the volatility interpolation, one day wrong. A missing file is not fatal: the app then treats only weekends as closed and says so in the log.

### `assets/assets_select.csv` — the instruments

One row per instrument. Edit it in a spreadsheet or a text editor, keep the column names in the first row exactly as they are, and save it as CSV. The app reads it once, at start, so stop the app and start it again after every edit. The app never changes this file, and it checks it at start — a missing column or a bad value stops every service, with the row and column named in the log.

**Identity and contract details** — set when you add an instrument, and corrected when the exchange changes them:

| Column | What it holds |
|---|---|
| `asset_id`, `segment_code` | Dhan's security ID and segment (`IDX_I` for indices, `NSE_EQ` for stocks). Together they identify the instrument — the same ID can mean different things in different segments: 25 is Bank Nifty as an index and Adani Enterprises as a stock. |
| `asset_name`, `exchange` | The name shown on the page; the exchange (`NSE`). |
| `strike_size` | The gap between strikes — 100 for Bank Nifty, 2.5 for ITC. |
| `lot_size` | Contracts per lot. |
| `number_expiries` | How many expiries the after-close snapshot collects (1 to 6; 3 for every instrument shipped). The daily IV reading needs an expiry on either side of 25 trading days. |

Lot sizes and strike steps change from time to time, and stocks enter and leave the F&O list — update the row when they do.

**Index membership, heavyweights and weights** — the `index` and `heavy` columns and the four `weight_*` columns. Only the Charts tab reads them: the three sets of Net streak pies and the Sentiment chart. Each index has a fixed name in each column, spelt exactly as here:

| Index | In `index` | In `heavy` | Weight column |
|---|---|---|---|
| Nifty 50 | `NIFTY` | `Nifty_heavy` | `weight_nifty` |
| Bank Nifty | `BankNifty` | `Bank_heavy` | `weight_bank` |
| Midcap Nifty | `Midcap` | `Midcap_heavy` | `weight_midcap` |
| Sensex | `Sensex` | `Sensex_heavy` | `weight_sensex` |

- **`index`** — every index the stock is a member of, separated by commas: SBI's cell is `NIFTY,BankNifty,Sensex`. Leave it blank for a stock in none of the four, and for the Bank Nifty and Midcap Nifty rows themselves. It decides which **Net streak (Simple)** pies count the stock — one stock, one vote.
- **`heavy`** — the indices in which you count the stock as a heavyweight, using the `_heavy` names: HDFC Bank's cell is `Bank_heavy,Nifty_heavy,Sensex_heavy`. Which stocks count as heavyweights is your choice; the shipped file marks some of the largest stocks in each index. It decides the **Net streak (Heavy)** pies, which show how only those stocks read.
- **`weight_*`** — the stock's weight in that index, in per cent, as a plain number without the `%` sign: Reliance has `8.31` in `weight_nifty` and `11.72` in `weight_sensex`. Leave it blank for an index the stock is not in. The weights drive the **Net streak (Weighted)** pies, where each stock counts in proportion to its weight, and the **Sentiment** chart, the weighted average of the net streak across each index. A weight counts only for an index named in the stock's `index` cell; a member with no weight still counts in the Simple pie but adds nothing to the Weighted pie or the Sentiment line. Only the proportions between members matter, so the weights need not add up to 100.

Sensex itself is not one of the collected instruments: its pies are built from the tracked stocks marked `Sensex`.

**Keeping the weights and memberships current.** Index weights move every day with prices, and the stocks in each index change at the exchange's periodic reviews. Update them regularly — once a month is a good rhythm — and whenever an index changes its members:

1. Look up each index's current constituents and their weights on the NSE website for Nifty 50, Bank Nifty and Midcap Nifty, and on the BSE website for Sensex.
2. Enter each stock's weight in the matching `weight_*` column.
3. If a stock joined or left an index, update its `index` cell — and its `heavy` cell, if you count it as a heavyweight. A stock new to the file needs a full row: its Dhan security ID, segment, strike step and lot size.
4. Save the file, then stop the app and start it again.

### `schedule_config.json` — when it collects

```json
{
  "enabled": true,
  "schedule_type": "weekdays",
  "start_time": "09:15",
  "end_time": "15:30"
}
```

`schedule_type` is `weekdays` (Monday to Friday), `daily` (every day) or `once` (a single date, given as `schedule_date`). Market holidays are skipped for `weekdays` and `daily`. With `"enabled": false` the services run continuously, whatever the time. Restart after editing.

---

## The maintenance scripts

Double-click them (Mac: `.command`, Windows: `.bat`). Each needs Docker Desktop open.

| Script | What it does |
|---|---|
| `renew_token` | Renews your Dhan access token by hand and writes it into `.env`. Run it with the app stopped. The app already does this at the end of every trading day; this is for when you want to do it yourself. |
| `refresh_expiries` | Shows the expiry lists the engine has cached for every instrument and marks any that cannot fill its collection (`<<`). Then, if you type `YES`, marks the cached lists out of date so the engine fetches fresh ones on its next pass. Safe while the app runs. |
| `nuke` | A clean-out for the start of a new expiry cycle. With the app stopped and after you type `YES`, it deletes the raw option chains (`data/options_database.db`) and the logs — and nothing else: scores, stories, alerts, the gamma and IV readings, archives and the holiday file are kept. |

---

## Where your data lives

Everything is under `data/`, which is kept when the app stops or is rebuilt:

| File | Holds | Kept for |
|---|---|---|
| `options_database.db` | Every collected option chain | the last 5 trading days |
| `component_scores.db` | The scores | 90 trading days |
| `theses.db` | The directional stories and every wall move | a finished story 90 trading days; a live one until it ends |
| `alerts_oi.db` | Every alert | 90 trading days |
| `historical.db` | The daily closing snapshots | indefinitely |
| `gex_signals.db` | The gamma metrics | 90 trading days |
| `iv_signals.db` | The daily IV readings | 253 trading days |
| `holidays.txt` | Market holidays (see above) | — |
| `eod_last_run.txt` | The date of the last end-of-day run (see [What runs automatically](#what-runs-automatically)) — not a database; don't delete it after a trading day's run | — |
| `.env.bak` | The copy of `.env` taken before each token renewal | until the next renewal |
| `logs/` | One log per service. Each file rotates at 20 MB and the five previous files are kept (`engine.log.1` … `engine.log.5`) | — |

Prices are not stored: the price feed passes them straight to the alerter. The databases are created on the first start. All times are India time (IST).

---

## Fonts

The interface font, **Supreme**, is not included: its licence (Fontshare's ITF Free Font License) does not allow the font files to be shared through a repository. Without it the dashboard uses your system's own font — San Francisco on a Mac, Helvetica or Arial elsewhere — and everything works the same.

For the original look, download Supreme free from Fontshare (https://www.fontshare.com) for your own use, under Fontshare's licence, and put its web-font files for three weights into `assets/fonts/` with these names: `supreme-400-normal.woff2`, `supreme-500-normal.woff2` and `supreme-700-normal.woff2`. Then stop the app and start it again. `.gitignore` keeps them out of git.

The headings use **Instrument Serif** and the numbers **JetBrains Mono**, which are both included (see `THIRD_PARTY_LICENSES`).

---

## The tests

With Python 3.11 (the version the Docker image uses), in the project folder:

```bash
python3 -m venv venv
source venv/bin/activate            # Windows: venv\Scripts\activate
pip install -r requirements.lock    # every package at the tested version
python -m pytest tests -q
```

They need no `.env`, no market data and no network, and build every database they use in a temporary folder; besides Python's own cache folders, the only thing they write into the project is a few lines in `data/logs/`. Three files in `tests/` are scripts rather than pytest tests and are run by hand with `python tests/<name>.py`; one of them works on a real database in `data/` if it exists — `test_sentiment_vectorization.py` reads `data/component_scores.db`.

`requirements.txt` lists the direct dependencies; `requirements.lock` pins everything, and the Docker image installs the lock.

How it is built: each service is a module under `services/`, started as `python -m services.<name>`. The shared code sits beside them — `market/` (market rules: strikes, time blocks, the calendar, the walls), `analytics/` (pure calculation), `calc/` (the scorer's calculators), `store/` (the databases), `eod/` (the end-of-day run), `config/` (the instrument list), `tools/` (the two hand-run programs), `dashboard/` (the web page) and `healthchecks/` (Docker's health probes).

---

## Troubleshooting

- **The start file says the settings file is missing or incomplete** — see [Setup](#1-fill-in-the-settings-file).
- **The login won't accept my username or password** — check `DASHBOARD_USER` and `DASHBOARD_PASSWORD` in `.env` for typos, then stop the app and start it again.
- **Nothing is collected** — check that the time is inside `schedule_config.json`'s window on a trading day, and that `DHAN_CLIENT_ID` and `DHAN_ACCESS_TOKEN` are right. After more than a day stopped, the token has expired: paste a fresh one from Dhan and restart. `docker logs oi-system-engine` shows Dhan's answers.
- **"Rate limit" lines in the engine log** — expected, about one in every eleven requests. The engine waits each one out and retries; only an unbroken run of them is a problem.
- **The Scores table is empty** — the first rows appear after two snapshots of an instrument, about 15 minutes into the session.
- **The IV card is empty** — the first IV reading needs 26 trading days of closes (see [Implied against realised volatility](#implied-against-realised-volatility)).
- **A health dot is red during the session** — that service has stopped sending news; `docker compose logs -f` shows why.
- **Error lines in the browser console when the page first loads** — expected and harmless: they name buttons inside the drawers and the Charts tab that are built only when those are opened; every button works.
- **The font looks different from screenshots** — Supreme is not included; see [Fonts](#fonts).
- **Port 8055 is in use** — stop the other program, or change the first number of the port line in `docker-compose.yml` (`"127.0.0.1:8055:8055"`) and open the dashboard on that port.

---

## Licence

MIT — see `LICENSE`. The bundled Bootstrap stylesheet is MIT licensed, and the Instrument Serif and JetBrains Mono typefaces are under the SIL Open Font License — see `THIRD_PARTY_LICENSES`. The Python packages are installed by pip from `requirements.lock` and keep their own licences.

---

From ChorBazaar — https://chorbazaar.co.in
