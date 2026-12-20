# Health OS

My health data in one place: WHOOP and YAZIO are synced into Notion every 30 minutes, and token-protected widgets display it back inside my Notion pages.

![The Health OS page in Notion, shown with demo data](docs/notion-page.jpg)

*The Health OS page in Notion. All screenshots here use demo data.*

## Why

My sleep and recovery live in the WHOOP app, my meals in YAZIO, and the rest of my life in Notion. I wanted a single page that tells me how I slept, how hard I trained and what I ate, without opening three apps or copying numbers by hand. Health OS does it on its own, every 30 minutes.

## What happens, step by step

1. **Every 30 minutes**, a GitHub Actions job fetches the latest sleep, recovery, strain, workouts and steps from WHOOP, and the day's meals from YAZIO.
2. **Everything lands in Notion**: one row per day in the Journal, one per night, one per workout and one per food. Running the same day twice never creates a duplicate.

   ![The Journal database, one row per day, filled automatically](docs/journal.jpg)

3. **Meals arrive with their numbers**: quantity, calories, fat, carbs and protein, sorted by meal, in a table that keeps today and the history apart.

   ![Meals logged in YAZIO, as they appear in Notion](docs/food-log.jpg)

4. **The dashboard widget**, embedded in the Notion page, reads these databases through a small token-protected API and draws the week of sleep, plus today's sleep, strain, steps and calories.
5. **Logging a meal does not require opening YAZIO**: I add it to a Notion inbox, and the next run sends it to YAZIO.
6. **If a run fails**, a heartbeat check alerts me by email.

## How it works

```mermaid
flowchart LR
    W["WHOOP API<br>OAuth 2.0"] --> A["GitHub Actions<br>Python, every 30 min"]
    Y["YAZIO<br>app endpoints"] <--> A
    A <--> N[("Notion<br>Journal, Sleep, Activities")]
    A --> H["Healthchecks.io<br>heartbeat"]
    N --> F["Netlify Functions<br>token required"]
    F --> U["Widget<br>embedded in Notion"]
    S["Netlify scheduled<br>function"] -- "workflow_dispatch" --> A
```

| File | Role |
|---|---|
| `whoop_sync.py` | WHOOP to Notion: cycles, sleep (naps included), workouts and steps. Modes: sync, `--backfill`, `--reconcile` (compares, writes nothing), `--doctor` (diagnosis) |
| `whoop_auth.py` | WHOOP OAuth: consent URL, code exchange, rotating refresh token |
| `yazio_sync.py` | YAZIO to Notion: meals, calories, macros and food items |
| `yazio_log.py` | Notion to YAZIO: log a meal from a Notion inbox without opening the app |
| `.github/workflows/sync.yml` | One job for both syncs, then the heartbeat |
| `.github/workflows/setup.yml` | One-off OAuth steps: create the token store, consent, exchange, test |
| `site/netlify/functions/` | Read API for the widget (`health-data`, `sleep-data`) and the scheduled wake-up (`wake-sync`) |
| `site/public/` | The dashboard widget (`index.html`), embedded in Notion |

The dashboard compares each night with the sleep need WHOOP computes for that night, not with a fixed 7 hours: 7h30 is a good night when the need was 7 hours, and a short one when it was 8h40.

## Rules the sync follows

1. **Idempotent.** Every record carries a `Source Key` such as `whoop:sleep:<uuid>`. Running the sync ten times never creates ten rows.
2. **Sliding window, no cursor.** Each run replays the last 7 days, so a three-day outage repairs itself on the next run.
3. **Write only what changed.** `Source Updated At` is compared with WHOOP's `updated_at`, and unchanged rows are left alone.
4. **A missing value is never a zero.** Unscored nights keep empty fields and a `Score State`, so averages stay true.
5. **Dates come from WHOOP's `timezone_offset`**, never from the runner's clock. A night belongs to the day you wake up.

## The hard parts

**A rotating refresh token.** WHOOP invalidates the old refresh token at every refresh. Lose the new one and the chain is broken until a manual re-authorisation. So the token lives in a Notion database (a GitHub secret would be stale after one run), it is written before any other call, the workflow runs one at a time (`concurrency`), the access token is cached, and the refresh request is never retried automatically.

**A scheduler that skips runs.** Under load, GitHub delays or drops scheduled workflows: I measured 5 runs in 16 hours instead of 32. A Netlify scheduled function now triggers the workflow every 30 minutes. The GitHub cron stays as a fallback, and `concurrency` makes the duplicate harmless.

**Silent failures.** Earlier versions died twice without a single error: a Garmin sync that relied on a browser session expired, and a scheduled workflow in a public repository was disabled after 60 days without commits. Hence the official WHOOP API, a Healthchecks.io heartbeat that reports when either sync fails, and the `reconcile` and `doctor` modes. It is also why the live deployment runs from a private copy of this repository: this copy has no schedule.

## Security

1. The widget token lives in the URL fragment (`#k=...`), which browsers never send to a server. It stays out of Netlify logs, `Referer` headers and CDN caches; the widget reads it and sends it in an `Authorization` header.
2. Functions check the token with a constant-time comparison and answer with `no-store`, `noindex` and `no-referrer` headers.
3. Secrets live in GitHub Actions secrets and Netlify environment variables. The GitHub token that triggers the workflow is fine-grained, limited to one repository and to `Actions: write`.
4. WHOOP's API terms forbid using WHOOP data to train or test models and exposing it to third parties. Nothing here sends it to an LLM, and the widget only lives in private Notion pages.

## Run your own

1. Create the Notion databases and an integration, then fill the variables listed in `.env.example`: secrets and variables in GitHub Actions, environment variables in Netlify.
2. Register a WHOOP developer app and run the `setup` workflow: `init-store`, `url`, `exchange`, then `test`.
3. Deploy `site/` on Netlify (`netlify.toml` is ready) and embed `https://<your-site>.netlify.app/index.html#k=<token>` in a Notion page.
4. Add a schedule to `sync.yml` if your repository is private.

YAZIO has no public API: the sync uses the endpoints of the YAZIO app, whose credentials are not committed.

## Stack

Python (`requests`), GitHub Actions, Notion API, WHOOP API v2, Netlify Functions (Node), and HTML, CSS and JavaScript without a framework. The widget interface is in French.

## How it was built

I designed the system, specified each behaviour and tested it against real failures. Most of the code was written with AI coding agents, mainly Claude Code, with design reviews from ChatGPT and Gemini.
