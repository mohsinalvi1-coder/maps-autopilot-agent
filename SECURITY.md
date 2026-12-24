# Security Policy

## Reporting a vulnerability

Please **don't open a public issue** for security problems. Use GitHub's
[private vulnerability reporting](../../security/advisories/new) for this repository instead.
I'll acknowledge reports within 7 days.

## What this project does to stay safe

- **No secrets in the repo.** API keys are read from environment variables or a gitignored `.env`.
  See `.env.example`.
- **Risk tiers on every tool.** Each tool is `READ_ONLY`, `DRAFT`, or `MUTATE`.
  `MUTATE` tools (for example, creating calendar events) are hard-blocked in unattended runs
  and need explicit `y` approval in `--interactive` mode.
- **Nothing is sent on your behalf.** Email tools only create drafts; they never send.
- **Every decision is logged.** Policy checks and tool calls are written as JSONL to `traces/`
  (gitignored, since traces can contain calendar and email metadata).
- **No made-up data.** Without a Maps key, the agent returns a Google Maps link instead of a
  guessed ETA. Routes API errors (400/403/429) stop further calls instead of retrying.

## Curb Pay web app & actuation

- **Sign-in required.** Every `/api/curb/*` request needs a Google ID token. The server checks
  its signature, audience, issuer, and expiry, plus a verified email in `ALLOWED_EMAILS`.
- **Daily cap** per user (`DAILY_PLAN_LIMIT`), so a leaked session can't run up API costs.
- **The Maps key stays on the server.** The browser never sees it. Restrict it to
  Places API (New) and Routes API.
- **Hard stops before payment.** `agent/tools/park_actuate.py` enforces code-level blocks on payment buttons, card iframes, password fields, and anti-bot gates, and runs headed using your own local Chrome profile.
- **Device-local personal data.** Your license plate, optional Gemini key, and Gmail OAuth access token stay on your device (never stored or logged server-side; `data/car_profile.json` and `data/browser_profile/` are gitignored).
- **Location is used only when you tap "Use my location"**, and only for that request.
- **Strict Content Security Policy**: no inline scripts. API results are rendered as text, never HTML.
- **Read-only**: it never buys, reserves, or adds to a cart.

## Your local data

`data/`, `traces/`, `outputs/`, and `.env` can contain personal calendar, email, and location
details. They're gitignored. Don't commit them or paste them into issues.
