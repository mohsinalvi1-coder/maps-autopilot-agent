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

## Your local data

`data/`, `traces/`, `outputs/`, and `.env` can contain personal calendar, email, and location
details. They're gitignored. Don't commit them or paste them into issues.
