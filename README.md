# Stock Left Trading Screener

A FastAPI service that screens NASDAQ-listed stocks for "left-side trading"
candidates: stocks where **every one of the last N completed trading days
contained at least one hour whose intra-hour price range `(high - low) / low`
met or exceeded a volatility threshold**. On top of that core volatility rule,
results can be narrowed by average daily volume, trailing P/E ratio, minimum
price, maximum hourly ATR, and left-side entry gates (drawdown from the recent
high, hourly RSI).

Beyond one-off screens, the service now ships a browser **control panel**
(`/panel`), **async screen jobs**, a SQLite **run history** with diffs
("what entered / left since last run"), **cron schedules** that run after the
close on trading days, **Discord webhook alerts** for new entrants, optional
**API-key auth**, and holiday-aware **market-calendar** session logic.

Price and fundamentals data come from [yfinance](https://github.com/ranaroussi/yfinance);
the ticker universe is built from the NASDAQ symbol directory and bucketed by
market cap.

## Requirements

- Python 3.9+
- Dependencies pinned in `requirements.txt`

## Install

```bash
python3 -m pip install -r requirements.txt
```

Optionally copy `.env.example` to `.env` and adjust settings (see
[Configuration](#configuration)).

## Run

```bash
python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8002
```

or directly (set `DEV_RELOAD=1` in the shell for auto-reload during development):

```bash
python3 -m app.main              # no reload
DEV_RELOAD=1 python3 -m app.main # auto-reload on code changes
```

- Control panel: `http://localhost:8002/panel`
- Interactive API docs: `http://localhost:8002/docs`

### First-time setup: build the stock universe

The screener reads its candidate universe from a local cache file
(`stocks_by_market_cap.json`). On a fresh clone that file does not exist
(it is gitignored), so bootstrap it once — from the panel's **Refresh
Universe** button, or:

```bash
curl -X POST http://localhost:8002/api/v1/universe/refresh
```

This downloads the NASDAQ symbol directory, fetches market caps for roughly
4,000 tickers, and writes the cache. **It is slow** (many minutes) and depends
on the NASDAQ symbol-directory endpoint being reachable. It runs in the
background; poll `GET /api/v1/universe` to see when it completes. Until the
cache exists, category-based screens return HTTP 503 with instructions to
refresh. Watchlist-mode screens (explicit `symbols`) work without the cache.

## The control panel (`/panel`)

`http://localhost:8002/panel` is the primary way to drive the app — a single
self-contained page (no CDN, works offline) intended as the daily cockpit:

| Section | What it does |
|---|---|
| **Status header** | Live `/health` badge (healthy/degraded), universe age, and a Refresh Universe button. |
| **API key** | Stores your `X-API-Key` in localStorage and sends it with every request; shows a warning banner on 401. |
| **Feature flags** | One card per flag with description and toggle; Save persists via `PUT /api/v1/features`. Warns inline when a flag is on but its dependency is missing (no webhook URL, no API key, library not installed). |
| **Schedules** | Table of saved schedules (cron, enabled, alert, next run, last run) plus a create form, Run now, and Delete. |
| **Runs** | Recent run history; click a run to see its parameters, full results, and the diff vs. the previous comparable run (entered/left/stayed chips). |
| **Quick screen** | Type symbols, submit an async job, watch a progress bar, get a result table — without blocking the page. |

### Feature flags

Flags are toggled live from the panel (or `PUT /api/v1/features`) — **no
restart needed** — and persist to `FEATURE_FLAGS_FILE`.

| Flag | Default | On | Turning it **off** means |
|---|---|---|---|
| `market_calendar` | on | Real NASDAQ calendar (holidays, 13:00 half-day closes) decides which session is "complete". | A weekday heuristic with a fixed 16:00 close is used; holidays look like trading days. |
| `bulk_fetch` | on | Price history is downloaded in chunked batch requests (`BULK_FETCH_CHUNK_SIZE` symbols per call) — much faster, far fewer rate limits. | One yfinance request per symbol; large scans get slower and throttle-prone. |
| `repair_bars` | on | yfinance repairs known Yahoo data glitches (e.g. 100x price spikes) before screening. | Raw bars are used as-is; an occasional bad print can fake a qualifying hour. |
| `stale_data_check` | on | Symbols whose data doesn't reach the latest completed session are excluded and reported in `stale_data_symbols`. | Stale symbols can pass the screen on old data with no warning. |
| `entry_signals` | on | Drawdown-from-high, hourly RSI and gap % are computed on every match. | Those fields stay `null` unless a request explicitly sets `min_drawdown_pct`/`max_rsi` (which forces computation). |
| `run_history` | on | Every screen is persisted to the SQLite history DB, enabling `/runs`, diffs, schedule `last_run_id`, and alerts. | Screens still work, but nothing is recorded — runs list is empty, diffs/alerts can't function. |
| `alerts` | **off** | Scheduled screens that find *new entrants* (vs. the previous comparable run) POST to `ALERT_WEBHOOK_URL`. | No webhooks are ever sent. |
| `scheduler` | **off** | Saved cron schedules and the weekly universe refresh actually execute. | The scheduler stays loaded but every job no-ops at fire time (toggling back on needs no restart). |
| `auth` | **off** | All `/api/v1` routes require the `X-API-Key` header matching `API_KEY`. | The API is open (panel, `/`, `/health`, `/docs`, `/static` are always open either way). |

## API Reference

All v1 routes are prefixed with `/api/v1` (configurable via `API_V1_STR`).
When the `auth` flag is on, add `-H "X-API-Key: $API_KEY"` to every `/api/v1`
call below.

### Screener

**`POST /api/v1/screener/screen`** — run a screen synchronously (can take
minutes on a full universe scan). Two modes:

Default scan — screens the cached universe filtered by market-cap categories.
An empty body uses all defaults (mega + large cap, 2.0% hourly volatility
threshold, 5 lookback days, 1M minimum average daily volume):

```bash
curl -X POST http://localhost:8002/api/v1/screener/screen \
  -H "Content-Type: application/json" \
  -d '{
    "market_cap_categories": ["mega_cap", "large_cap"],
    "volatility_threshold": 2.0,
    "min_avg_daily_volume": 1000000,
    "lookback_days": 5,
    "max_pe_ratio": 40,
    "min_price": 10,
    "max_atr_pct": 5,
    "min_drawdown_pct": 10,
    "max_rsi": 40,
    "sort_by": "drawdown_from_high_pct",
    "limit": 25
  }'
```

Watchlist mode — pass explicit symbols; `market_cap_categories` is ignored and
the universe cache is not required:

```bash
curl -X POST http://localhost:8002/api/v1/screener/screen \
  -H "Content-Type: application/json" \
  -d '{"symbols": ["AAPL", "NVDA"]}'
```

**`GET /api/v1/screener/screen`** — quick curl/browser-friendly watchlist
variant. `symbols` (comma-separated) is required; optional
`volatility_threshold`, `lookback_days`, `min_avg_daily_volume`, `limit`,
`sort_by` override the defaults:

```bash
curl "http://localhost:8002/api/v1/screener/screen?symbols=AAPL,NVDA,TSLA&volatility_threshold=1.5&limit=10"
```

### Async screen jobs

For big scans, queue a job instead of holding an HTTP connection open for
minutes:

```bash
# 1. Submit (returns 202 + job_id immediately)
curl -X POST http://localhost:8002/api/v1/screener/jobs \
  -H "Content-Type: application/json" \
  -d '{"market_cap_categories": ["mega_cap"], "volatility_threshold": 1.5}'
# -> {"job_id": "a1b2c3d4e5f6", "status": "queued", "deduped": false, ...}

# 2. Poll until status is "done" or "error"
curl http://localhost:8002/api/v1/screener/jobs/a1b2c3d4e5f6
# -> {"status": "running", "progress_completed": 130, "progress_total": 512, ...}
# -> {"status": "done", "result": { ...full ScreenerResponse... }}

# All known jobs, newest first
curl http://localhost:8002/api/v1/screener/jobs
```

Submitting an identical request while it is already queued/running returns the
existing job with `deduped: true` (single-flight). At most 2 jobs execute
concurrently; finished jobs are pruned to the last 50.

### Run history & diffs

Every screen (API, job, or schedule) is recorded while the `run_history` flag
is on:

```bash
# Recent runs, newest first (limit <= 200, default 50)
curl "http://localhost:8002/api/v1/runs?limit=20"

# One run: full parameters + per-symbol result rows
curl http://localhost:8002/api/v1/runs/42

# Diff vs. the most recent earlier run with the SAME screen parameters
# (sort/limit/offset/detail are ignored for identity):
curl http://localhost:8002/api/v1/runs/42/diff
# -> {"run_id": 42, "compared_to_run_id": 38,
#     "entered": [{"symbol": "PLTR", ...}], "left": ["SMCI"], "stayed": ["NVDA"]}
```

With no comparable previous run, `compared_to_run_id` is `null` and every
result counts as `entered`.

### Schedules

```bash
# Create — cron omitted means the default "35 16 * * mon-fri" (16:35 ET, after the close)
curl -X POST http://localhost:8002/api/v1/schedules \
  -H "Content-Type: application/json" \
  -d '{
    "name": "Daily close scan",
    "request": {"market_cap_categories": ["mega_cap", "large_cap"], "volatility_threshold": 2.0},
    "enabled": true,
    "alert": true
  }'

curl http://localhost:8002/api/v1/schedules            # list (with next_run_time)
curl http://localhost:8002/api/v1/schedules/1          # one schedule

# Partial update — e.g. pause it, or change the cron (bad cron -> 422)
curl -X PATCH http://localhost:8002/api/v1/schedules/1 \
  -H "Content-Type: application/json" -d '{"enabled": false}'

curl -X DELETE http://localhost:8002/api/v1/schedules/1   # 204

# Fire immediately in the background, regardless of cron or the scheduler flag.
# Recorded as source="schedule", so history/diffs/alerts behave as if cron fired.
curl -X POST http://localhost:8002/api/v1/schedules/1/run-now
```

Schedule CRUD reloads the running scheduler — changes take effect without a
restart.

### Feature flags

```bash
curl http://localhost:8002/api/v1/features
# -> flags, descriptions, api_key_configured, alert_webhook_configured,
#    scheduler_available, market_calendar_available

curl -X PUT http://localhost:8002/api/v1/features \
  -H "Content-Type: application/json" \
  -d '{"flags": {"alerts": true, "scheduler": true}}'
```

Unknown flag names or non-boolean values return 400. Updates apply
immediately and persist across restarts.

### Universe

```bash
curl http://localhost:8002/api/v1/universe           # cache status
curl -X POST http://localhost:8002/api/v1/universe/refresh   # background rebuild
```

`GET` returns `available`, `last_updated`, `staleness_days`,
`refresh_in_progress`, per-category `category_counts`, and `total_stocks`.
`POST` returns `{"status": "started", ...}` or `{"status": "already_running", ...}`;
concurrent calls never launch duplicate rebuilds.

### Health & root (no auth, ever)

```bash
curl http://localhost:8002/health
```

Returns `"healthy"` when the universe cache is present and fresh, `"degraded"`
when missing or older than `UNIVERSE_STALE_AFTER_DAYS`, plus universe details
and `scheduler_running`. `GET /` lists all endpoint groups; `/docs` serves
Swagger UI; `/panel` serves the control panel.

## Request fields

| Field | Type | Default | Description |
|---|---|---|---|
| `symbols` | list of strings or null | `null` | Watchlist mode. When provided, takes precedence over `market_cap_categories`. |
| `market_cap_categories` | list of strings | `["mega_cap", "large_cap"]` | One or more of `mega_cap`, `large_cap`, `mid_cap`, `small_cap`, `micro_cap`. |
| `volatility_threshold` | float (0.1–20) | `2.0` | Minimum hourly `(high - low) / low` in percent for an hour to qualify. |
| `min_avg_daily_volume` | int (>= 0) | `1000000` | Minimum average daily share volume over the lookback period. |
| `lookback_days` | int (1–30) | `5` | Number of recent **completed** trading days that must each contain a qualifying hour. |
| `max_pe_ratio` | float or null (>= 0) | `null` | Exclude stocks with trailing P/E above this (unknown P/E rejects). `null` disables the filter. |
| `min_price` | float or null (> 0) | `null` | Exclude stocks whose last close is below this. |
| `max_atr_pct` | float or null (> 0) | `null` | Exclude stocks whose 14-period hourly ATR exceeds this percent of last close. |
| `min_drawdown_pct` | float or null (0–100) | `null` | Left-side gate: require at least this % drawdown from the fetched-window high. |
| `max_rsi` | float or null (0–100) | `null` | Left-side gate: require 14-period hourly RSI at or below this (oversold). |
| `sort_by` | string | `avg_daily_volume` | One of `avg_daily_volume`, `avg_dollar_volume`, `atr_pct`, `bollinger_width_pct`, `market_cap`, `last_close`, `drawdown_from_high_pct`, `rsi_14`. Missing values sort last. |
| `sort_order` | string | `desc` | `asc` or `desc`. |
| `limit` | int or null (1–500) | `null` | Return at most this many results after sorting. `null` returns all. |
| `offset` | int (>= 0) | `0` | Skip this many results after sorting (pagination). |
| `include_daily_detail` | bool | `true` | When `false`, per-day volatility detail is omitted for smaller payloads. |

## Response field glossary

| Field | Meaning |
|---|---|
| `total_scanned` | Symbols submitted to the screen (after dedupe). |
| `total_matched` | Symbols that passed every filter (before pagination). |
| `returned_count` | Rows actually returned in `stocks` after `limit`/`offset`. |
| `total_errors` / `failed_symbols` | Symbols that could not be fetched/evaluated — neither matched nor rejected; retry or investigate. |
| `stale_data_symbols` | Symbols whose latest data predates the latest completed session — excluded from matches, not errors (`stale_data_check` flag). |
| `run_id` | History DB id of this run (`null` when `run_history` is off). Use it with `/runs/{id}` and `/runs/{id}/diff`. |
| `universe_last_updated` | ISO timestamp of the universe cache build the scan drew from (`null` in watchlist mode without a cache). |
| `pe_ratio` | Trailing P/E from yfinance; `null` if unavailable (e.g. negative earnings). |
| `last_close` | Most recent completed daily close. |
| `atr_pct` | 14-period hourly Average True Range as a percent of last close — normalized volatility. |
| `bollinger_width_pct` | Bollinger Band width (20-bar, 2σ) as a percent of the middle band. |
| `avg_dollar_volume` | Average daily volume × price; liquidity comparable across price levels. |
| `drawdown_from_high_pct` | How far the last close sits below the highest high of the full fetched window, in percent of that high. |
| `rsi_14` | 14-period Wilder RSI on hourly closes of the lookback window (`null` with < 15 bars). |
| `last_gap_pct` | Open-vs-prior-close gap of the most recent session, in percent. |
| `data_as_of` | Timestamp of the final price bar used — verify freshness at a glance. |
| `daily_volatility` | Per-day detail: the day's largest hourly range % and how many hours met the threshold. |

## Entry signals for left-side trading

The volatility rule finds stocks that *move every day*; the entry signals
separate "moving and falling" (the left side of the V, where this strategy
buys) from "moving and ripping":

| Signal | What it tells you | Filter |
|---|---|---|
| `drawdown_from_high_pct` | Distance below the recent high. A stock 15% off its high is actually weak; one 1% off is just volatile. | `min_drawdown_pct` — reject anything not at least this far down. |
| `rsi_14` (hourly, Wilder) | Short-term oversold/overbought. Low RSI = selling pressure has been persistent. | `max_rsi` — reject anything above this (e.g. 40 keeps only oversold names). |
| `last_gap_pct` | Last session's open gap — context for whether the weakness is gap-driven. | Display only. |

Signals are computed when the `entry_signals` flag is on, or automatically
whenever a request sets `min_drawdown_pct`/`max_rsi`. Both filters use the
"unknown rejects" convention: if the signal can't be computed, the stock does
not pass an active filter.

## Alerts (Discord webhook)

When a **scheduled** screen finds symbols that were not in the previous run
with the same parameters, the new entrants are POSTed to your webhook
(Discord-compatible `{"content": "..."}`; up to 15 entrants per message with
close, ATR and dollar volume). Setup is two steps:

1. In Discord: **Server Settings → Integrations → Webhooks → New Webhook**,
   pick a channel, copy the webhook URL, and put it in `.env`:
   `ALERT_WEBHOOK_URL=https://discord.com/api/webhooks/<id>/<token>`
   (restart the app so settings reload).
2. Turn on the `alerts` flag (and `run_history` + `scheduler`) in the panel —
   or `curl -X PUT .../api/v1/features -d '{"flags": {"alerts": true}}'` —
   and make sure your schedule has `"alert": true` (the default).

Alerts only fire when there is a previous comparable run to diff against, only
for `entered` symbols (not `stayed`), and delivery failures are logged but
never break the screen.

## Scheduling

- Schedules default to **`35 16 * * mon-fri`** — 16:35 ET on weekdays, just
  after the close — in `EXCHANGE_TIMEZONE`. Any 5-field cron works.
- Schedule jobs are **holiday-aware**: a run is skipped when the market
  calendar says today is not a trading day.
- A **weekly universe refresh** runs on
  `UNIVERSE_REFRESH_DAY_OF_WEEK`/`UNIVERSE_REFRESH_TIME` (default Sunday
  08:00) so market-cap buckets never go stale.
- Everything is gated by the `scheduler` feature flag (default **off**). The
  scheduler itself starts with the app; the flag gates job *execution*, so
  panel toggles take effect instantly without a restart.
- Each scheduled run lands in the history DB (`source="schedule"`), updates
  the schedule's `last_run_id`, and can trigger alerts (see above).

## Auth

Off by default. To lock down the API:

1. Set `API_KEY` in `.env` (e.g.
   `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`) and
   restart.
2. Turn on the `auth` feature flag (panel or `PUT /api/v1/features`).
3. Send the key with every `/api/v1` request:

```bash
curl -H "X-API-Key: your-key-here" http://localhost:8002/api/v1/runs
```

Notes: comparison is constant-time; missing/wrong keys get 401. `/`,
`/health`, `/panel`, `/static/*` and `/docs` stay open. If the flag is on but
`API_KEY` is unset, requests are **allowed** (with an error logged) — a panel
toggle can never lock you out.

## Running 24/7

### Docker Compose

A `Dockerfile` and `docker-compose.yml` are included. Persistent state
(universe cache, history DB, feature flags) lives in `./data` on the host, so
rebuilds keep your history:

```bash
cp .env.example .env   # optional: set API_KEY, ALERT_WEBHOOK_URL, ...
docker compose up -d --build
docker compose logs -f stock-screener   # watch it
curl http://localhost:8002/health
```

The container restarts `unless-stopped` and has a built-in `/health`
healthcheck. Upgrade with `git pull && docker compose up -d --build`.

### launchd (macOS, no Docker)

A ready-made agent ships in `deploy/com.39xdgy.stock-screener.plist`. Before
installing, edit its `WorkingDirectory` to your checkout's absolute path and
the `StandardOutPath`/`StandardErrorPath` log paths to your home directory
(launchd does not expand `~` or environment variables); adjust the python if
you use a venv. It runs uvicorn on port 8002, starts at login (`RunAtLoad`)
and logs to `~/Library/Logs/`:

```bash
cp deploy/com.39xdgy.stock-screener.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.39xdgy.stock-screener.plist    # start (and at every login)
launchctl unload ~/Library/LaunchAgents/com.39xdgy.stock-screener.plist  # stop
tail -f ~/Library/Logs/com.39xdgy.stock-screener.err.log                 # logs
```

**Don't point `WorkingDirectory` at a checkout under `~/Desktop`,
`~/Documents` or `~/Downloads`.** macOS privacy protection stops launchd
agents from reading those folders, and the app crash-loops with
`PermissionError: [Errno 1] Operation not permitted` in the error log. Run
the service from its own clone elsewhere instead, and copy the runtime state
across:

```bash
git clone -b screener <this checkout> ~/Services/stock-screener
cp stocks_by_market_cap.json ~/Services/stock-screener/
sqlite3 screener_history.db ".backup '$HOME/Services/stock-screener/screener_history.db'"
# later, to deploy new code:
git -C ~/Services/stock-screener pull && launchctl kickstart -k gui/$(id -u)/com.39xdgy.stock-screener
```

`KeepAlive` restarts the process if it crashes. The app reads `.env` from the
working directory, so configuration works the same as a manual run. Tip: set
`LOG_FILE` for rotating file logs instead of relying on the launchd redirect.

## Testing

```bash
python3 -m pytest -q
```

The test suite is fully **offline** — yfinance, webhooks and the NASDAQ
directory are stubbed/monkeypatched, so it runs without network access and
never hits Yahoo.

## Universe cache lifecycle

- The candidate universe lives in `stocks_by_market_cap.json` at the repo root
  (path configurable via `STOCKS_CACHE_FILE`). The file is **gitignored** —
  it is a ~788KB regenerable artifact and must never enter git history.
- Bootstrap or rebuild it with `POST /api/v1/universe/refresh` (or the panel
  button). The rebuild downloads the NASDAQ symbol directory, then fetches
  market caps for ~4,000 tickers through yfinance, so expect it to take a
  while. It runs as a background task; only one rebuild runs at a time.
- With the `scheduler` flag on, the cache also refreshes itself weekly.
- Screens **never** rebuild the cache inline. If the cache is missing,
  category-based screens fail fast with HTTP 503 telling you to refresh.
- `GET /api/v1/universe` and `GET /health` report cache age; after
  `UNIVERSE_STALE_AFTER_DAYS` (default 30) the service reports `degraded`
  but keeps serving from the stale cache.

## Configuration

Settings load from environment variables or a `.env` file (see
`.env.example`). List values such as `CORS_ORIGINS` are parsed by
pydantic-settings as JSON.

| Env var | Default | Description |
|---|---|---|
| `API_V1_STR` | `/api/v1` | URL prefix for all v1 API routes. |
| `PROJECT_NAME` | `Stock Left Trading Screener` | Title shown in OpenAPI docs. |
| `HOST` | `0.0.0.0` | Bind address for the uvicorn server. |
| `PORT` | `8002` | Bind port for the uvicorn server. |
| `CORS_ORIGINS` | `["*"]` | Allowed CORS origins (JSON list; credentials are never allowed). |
| `MAX_WORKERS` | `20` | Shared thread pool size for concurrent yfinance downloads. |
| `SCREEN_TIMEOUT_SECONDS` | `600` | Hard wall-clock limit for a single screen run. |
| `PE_FETCH_WORKERS` | `8` | Thread pool size for the slower per-symbol P/E lookups. |
| `BULK_FETCH_CHUNK_SIZE` | `100` | Symbols per batch download when `bulk_fetch` is on. |
| `STOCKS_CACHE_FILE` | `<repo root>/stocks_by_market_cap.json` | Path to the market-cap universe cache. |
| `UNIVERSE_STALE_AFTER_DAYS` | `30` | Cache age in days after which `/health` reports it stale. |
| `API_KEY` | unset | Shared secret for `X-API-Key` when the `auth` flag is on. |
| `ALERT_WEBHOOK_URL` | unset | Discord-compatible webhook for new-entrant alerts. |
| `HISTORY_DB_FILE` | `<repo root>/screener_history.db` | SQLite database for runs, results, schedules. |
| `FEATURE_FLAGS_FILE` | `<repo root>/feature_flags.json` | Persisted feature-flag overrides. |
| `EXCHANGE_TIMEZONE` | `America/New_York` | Timezone for session-close logic and schedule crons. |
| `UNIVERSE_REFRESH_DAY_OF_WEEK` | `sun` | Day for the weekly background universe refresh. |
| `UNIVERSE_REFRESH_TIME` | `08:00` | Local time (HH:MM) for the weekly universe refresh. |
| `LOG_JSON` | `false` | Emit JSON log lines (ts/level/logger/message/request_id). |
| `LOG_FILE` | unset | Also log to this rotating file (10MB × 5 backups). |
| `DEV_RELOAD` | unset | Shell env var (not `.env`): enables uvicorn auto-reload for `python3 -m app.main`. |

## Caveats

- **yfinance is unofficial.** It scrapes Yahoo Finance, which rate-limits
  aggressively and changes without notice. Large scans can hit throttling;
  affected tickers land in `failed_symbols` rather than failing the request.
  Keep `bulk_fetch` on — batched downloads draw far less rate-limiting fire.
- **The in-progress trading day is excluded** from the lookback window until
  the session actually closes. With `market_calendar` on this is
  holiday-aware and respects 13:00 half-day closes; with it off, a 16:00
  weekday heuristic applies.
- **Stale quotes are excluded, not errors.** Symbols whose data stops before
  the latest completed session show up in `stale_data_symbols` so a quiet
  delisting or Yahoo gap can't masquerade as a match.
- **Run diffs require stable parameters.** A run only diffs against earlier
  runs with identical screen parameters (sorting/pagination excluded) — change
  the filters and the next diff starts a new baseline (everything "entered").
- **The history DB and feature flags are local files.** Back up
  `screener_history.db` if your run history matters; both files are
  gitignored.
- **Hourly bars limit lookback.** Yahoo serves hourly data for roughly the
  last 730 days; the request cap of 30 lookback days stays well inside it.
- **Data is delayed and best-effort.** This tool surfaces candidates for
  further research. It is not investment advice.
