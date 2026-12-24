# Maps Autopilot Agent

[![evals](https://github.com/mohsinalvi1-coder/maps-autopilot-agent/actions/workflows/evals.yml/badge.svg)](https://github.com/mohsinalvi1-coder/maps-autopilot-agent/actions/workflows/evals.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

A small, readable AI agent that gets your week ready for travel. It reads your calendar, flags
events with vague or missing addresses ("breakfast in RWC"), builds Google Maps links and
multi-stop routes, works out when to leave using live traffic, and writes a daily brief.

It's written in plain Python 3.12 with **no third-party dependencies**, so you can see every
layer of an agent (tool schemas, the approval gate, memory, tracing, the LLM loop, evals)
without a framework hiding how it works.

> Personal project. Views and code are my own and don't represent any employer.

## New: Errand Run (phone web app)

Tell it where you're driving and what you need ("pharmacy", "HDMI cable", "hardware store").
It finds places that are **open now along your route**, works out how many minutes each one
adds, checks **Best Buy stock** when you ask, shows **parking** options, and hands the whole
trip to the Google Maps app with one tap.

| Step | Data source |
| :--- | :--- |
| Your route, with and without traffic | Routes API (Compute Routes) |
| Open places along the route, with real detour times | Places API (New) Text Search with search along route and routing summaries |
| Parking at each chosen stop | Place Details (New) `parkingOptions` |
| Best stop order | Routes API waypoint optimization |
| In-store stock | Best Buy's official Products and Stores APIs |

What it won't do: buy, reserve, or add to a cart. Other stores show **"Stock not verified"**
because they don't offer a public stock API, and it never guesses.

Code: [`agent/tools/errand_run.py`](agent/tools/errand_run.py),
[`agent/tools/bestbuy.py`](agent/tools/bestbuy.py), [`web/`](web/).

### Run it

```bash
# .env needs GOOGLE_MAPS_API_KEY (Places API (New) + Routes API) and ALLOWED_EMAILS
python3 -m web.server
```

Sign-in uses Firebase Authentication with Google. Put your Firebase web config in
`firebase-applet-config.json` (gitignored) or the `FIREBASE_*` variables in
[.env.example](.env.example). The server checks every request's Google ID token and only
accepts emails in `ALLOWED_EMAILS`.

It's a Python standard-library server, so it deploys to Cloud Run from source with the
included `Procfile`. Set `GOOGLE_MAPS_API_KEY` and `ALLOWED_EMAILS` on the service.

To check stock, get a free key at [developer.bestbuy.com](https://developer.bestbuy.com/) and
paste it in the app's Settings. It stays on your phone and is sent only with your own requests.

## Why you can trust it

| Guarantee | How it's enforced |
| :--- | :--- |
| It can't change things without you | Every tool has a risk tier (`READ_ONLY`, `DRAFT`, `MUTATE`). `MUTATE` is blocked in unattended runs and needs your `y` in `--interactive` mode. |
| It never sends email | Gmail access is search plus *draft* only. |
| It doesn't make up ETAs | With no Maps key it gives a Maps link, not a guessed time. |
| It doesn't spam APIs | Maps API errors (400/403/429) stop further calls for that run. |
| "In stock" means Best Buy said so | Only stores Best Buy's availability API returns are marked in stock, and a verified store never sends you more than 25 minutes out of your way. |
| Only you can use your deployment | Every Errand Run request needs a verified Google sign-in from an allowlisted email, with a daily cap. |
| You can audit every step | Each policy decision and tool call is logged as JSONL in `traces/`. |
| The guarantees stay true | 19 automated evals run in CI on every push and pull request. |

See [SECURITY.md](SECURITY.md) for how to report a problem.

## Quick start

```bash
git clone https://github.com/mohsinalvi1-coder/maps-autopilot-agent
cd maps-autopilot-agent

# 1. Run the eval suite: no keys, no network
python3 main.py --mode eval

# 2. Run the tool pipeline without an LLM
python3 main.py --mode pipeline

# 3. Run the full Gemini tool-calling loop
cp .env.example .env   # then add GEMINI_API_KEY
python3 main.py --mode agent --interactive
```

All settings are in [.env.example](.env.example). Add `GOOGLE_MAPS_API_KEY` and `HOME_ORIGIN`
for live traffic ETAs (Routes API v2).

### Requirements

- Python 3.12+
- Calendar, Gmail, and GitHub tools call the `gcalendar`, `gmail`, and `gh` command-line tools.
  If those aren't installed, the tools report an error in the brief and everything else still runs.

## How it's built

| File | Concept | What it does |
| :--- | :--- | :--- |
| [`agent/types.py`](agent/types.py) | Tool schemas and risk tiers | Each tool declares its risk tier and a JSON schema. |
| [`agent/policy.py`](agent/policy.py) | Approval gate and tracing | Blocks or asks about `MUTATE` actions and logs every decision. |
| [`agent/memory.py`](agent/memory.py) | Persistent memory (SQLite) | Remembers items it has seen, so each brief only shows what's new. |
| [`agent/tools/web_swarm.py`](agent/tools/web_swarm.py) | Parallel web fetch | Fetches public RSS/Atom feeds at the same time, filters by topic, and removes duplicates. |
| [`agent/tools/maps_autopilot.py`](agent/tools/maps_autopilot.py) | Places and routing | Classifies event locations, builds Maps links and multi-stop routes, and calls the Routes API for leave-by times. |
| [`agent/tools/workspace.py`](agent/tools/workspace.py) | Calendar, Gmail, GitHub | Reads calendars, searches Gmail (skipping promotions), creates drafts, and checks a GitHub repo. |
| [`agent/loop.py`](agent/loop.py) | ReAct loop | Calls the Gemini REST API directly, capped by `max_agent_steps`. |
| [`agent/tools/errand_run.py`](agent/tools/errand_run.py) | Errand planner | Route, search along route, detour math, ranking, parking, and the Maps hand-off link. |
| [`agent/tools/bestbuy.py`](agent/tools/bestbuy.py) | Retailer API | Finds the product and the stores Best Buy reports in stock, then matches them to Google Places. |
| [`web/`](web/) | Phone web app | Standard-library HTTP server, Google ID token checks, and a no-framework client. |
| [`agent/evals_errand_run.py`](agent/evals_errand_run.py) | Errand Run evals | Ranking, stock matching, error latching, and sign-in token checks, all offline. |
| [`agent/evals.py`](agent/evals.py) | Evals | Tests the approval gate, memory, location classifier, no-fake-ETA rule, route math, API error handling, and tracing. |

## Outputs

Everything below is gitignored because it can contain personal calendar and email details.

- `outputs/brief_<timestamp>.md`: the daily brief
- `traces/run_<timestamp>.jsonl`: a structured log of every step
- `data/memory.sqlite3`: memory used to skip items already seen

## Contributing

Issues and pull requests are welcome. Please run `python3 main.py --mode eval` before you open a PR.

## License

[MIT](LICENSE)
