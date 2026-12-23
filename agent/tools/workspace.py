"""Workspace adapters for Google Calendar, Gmail, and GitHub via connected CLIs."""

from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo
import json
import subprocess

from agent.tools.maps_autopilot import (
    classify_event_location,
    compute_live_drive_eta,
    plan_multi_stop_day_routes,
)
from config import AgentConfig


def _run_cli(cmd: list[str], timeout: int = 20) -> tuple[bool, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode == 0, proc.stdout.strip(), proc.stderr.strip()
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        return False, "", str(exc)


def fetch_calendar_maps_prep(
    config: AgentConfig, days_ahead: int = 7
) -> dict[str, Any]:
    """Scan all configured calendars, audit locations, and attach Maps links/ETAs."""
    tz = ZoneInfo(config.timezone)
    now = datetime.now(tz)
    start_iso = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    end_iso = (now + timedelta(days=days_ahead)).replace(
        hour=23, minute=59, second=59, microsecond=0
    ).isoformat()

    stops: list[dict[str, Any]] = []
    needs_attention: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    for cal in config.calendars:
        ok, out, err = _run_cli(
            [
                "gcalendar",
                "readonly",
                "events",
                "--cal",
                cal.calendar_id,
                "--start",
                start_iso,
                "--end",
                end_iso,
                "--max",
                "40",
                "--json",
            ]
        )
        if not ok:
            errors.append({"calendar": cal.label, "error": err or out})
            continue
        try:
            events = json.loads(out) if out else []
        except json.JSONDecodeError as exc:
            errors.append({"calendar": cal.label, "error": f"JSON parse error: {exc}"})
            continue

        for ev in events:
            summary = ev.get("summary", "(Untitled)")
            start = (ev.get("start") or {}).get("dateTime") or (ev.get("start") or {}).get("date")
            end = (ev.get("end") or {}).get("dateTime") or (ev.get("end") or {}).get("date")
            location = ev.get("location")
            audit = classify_event_location(summary, location)

            record: dict[str, Any] = {
                "calendar": cal.label,
                "summary": summary,
                "start": start,
                "end": end,
                "location": location,
                **audit,
            }
            if audit["kind"] == "structured_address" and location:
                record["routing"] = compute_live_drive_eta(
                    config, location, event_start_iso=start
                )

            if audit["kind"] != "no_location" and audit["kind"] != "virtual_meeting":
                stops.append(record)
            if audit["needs_resolution"]:
                needs_attention.append(record)

            # Flag unresponded calendar items
            for att in ev.get("attendees", []):
                if att.get("self") and att.get("responseStatus") == "needsAction":
                    needs_attention.append(
                        {
                            "calendar": cal.label,
                            "summary": summary,
                            "start": start,
                            "kind": "needs_rsvp",
                            "note": "Your RSVP status is still 'needsAction'.",
                        }
                    )

    stops.sort(key=lambda s: str(s.get("start") or ""))
    return {
        "window": {"start": start_iso, "end": end_iso, "timezone": config.timezone},
        "location_stops": stops,
        "needs_attention": needs_attention,
        "errors": errors,
    }


def plan_calendar_multi_stop_routes(
    config: AgentConfig, days_ahead: int = 10, min_gap_minutes: int = 45
) -> dict[str, Any]:
    """Fetch upcoming calendar stops and group multi-stop days into waypoint routes."""
    prep = fetch_calendar_maps_prep(config=config, days_ahead=days_ahead)
    plan = plan_multi_stop_day_routes(
        stops=prep.get("location_stops", []),
        config=config,
        min_gap_minutes=min_gap_minutes,
    )
    return {
        "window": prep.get("window"),
        **plan,
        "calendar_errors": prep.get("errors", []),
    }


def _parse_gmail_table(raw: str) -> list[dict[str, str]]:
    """Parse `gmail readonly search` fixed-width table output using the dashed header line."""
    lines = [ln for ln in raw.splitlines() if ln.strip()]
    if len(lines) < 3:
        return []
    sep = lines[1]
    spans: list[tuple[int, int]] = []
    i = 0
    while i < len(sep):
        if sep[i] == "-":
            start = i
            while i < len(sep) and sep[i] == "-":
                i += 1
            spans.append((start, i))
        else:
            i += 1
    if len(spans) < 4:
        return []

    rows: list[dict[str, str]] = []
    for line in lines[2:]:
        id_val = line[spans[0][0] : spans[0][1]].strip()
        from_val = line[spans[1][0] : spans[1][1]].strip()
        subj_val = line[spans[2][0] : spans[2][1]].strip()
        date_val = line[spans[3][0] :].strip()
        if id_val:
            rows.append(
                {"id": id_val, "from": from_val, "subject": subj_val, "date": date_val}
            )
    return rows


def fetch_website_and_trip_emails(
    config: AgentConfig, days_back: int = 14
) -> dict[str, Any]:
    """Search Gmail with strict promo-filtering for website inquiries and trip confirmations."""
    website_query = (
        f'("{config.website_email_subject_tag}" OR "mohsinalvi1-coder.github.io" '
        f'OR from:notifications@github.com) -category:promotions -category:social newer_than:{days_back}d'
    )
    trip_query = (
        '(confirmation OR itinerary OR reservation OR "booking confirmation" OR flight OR hotel) '
        f'-category:promotions -category:social -"unsubscribe" newer_than:{days_back}d'
    )

    ok_w, out_w, err_w = _run_cli(
        ["gmail", "readonly", "search", website_query, "--max", "8"]
    )
    ok_t, out_t, err_t = _run_cli(
        ["gmail", "readonly", "search", trip_query, "--max", "8"]
    )

    return {
        "website_emails": _parse_gmail_table(out_w) if ok_w else [],
        "website_error": None if ok_w else (err_w or out_w),
        "trip_emails": _parse_gmail_table(out_t) if ok_t else [],
        "trip_error": None if ok_t else (err_t or out_t),
    }


def fetch_github_website_status(config: AgentConfig) -> dict[str, Any]:
    """Check latest push, Pages build status, open PRs, and open issues via gh CLI."""
    repo = config.github_repo
    ok_repo, out_repo, err_repo = _run_cli(
        ["gh", "repo", "view", repo, "--json", "name,pushedAt,updatedAt,url"]
    )
    ok_runs, out_runs, err_runs = _run_cli(
        [
            "gh",
            "run",
            "list",
            "-R",
            repo,
            "--limit",
            "3",
            "--json",
            "databaseId,workflowName,status,conclusion,createdAt",
        ]
    )
    ok_prs, out_prs, _ = _run_cli(
        ["gh", "pr", "list", "-R", repo, "--state", "open", "--limit", "5", "--json", "number,title,url"]
    )
    ok_issues, out_issues, _ = _run_cli(
        ["gh", "issue", "list", "-R", repo, "--state", "open", "--limit", "5", "--json", "number,title,url"]
    )

    return {
        "repo": json.loads(out_repo) if ok_repo and out_repo else {"error": err_repo},
        "recent_deployments": json.loads(out_runs) if ok_runs and out_runs else {"error": err_runs},
        "open_prs": json.loads(out_prs) if ok_prs and out_prs else [],
        "open_issues": json.loads(out_issues) if ok_issues and out_issues else [],
    }


def create_gmail_draft(to: str, subject: str, body_md: str) -> dict[str, Any]:
    """DRAFT-tier tool: stages a Gmail draft for human review without sending."""
    ok, out, err = _run_cli(
        [
            "gmail",
            "mutate",
            "create-draft",
            "--to",
            to,
            "--subject",
            subject,
            "--md",
            "--body",
            body_md,
        ]
    )
    return {"created": ok, "output": out, "error": None if ok else err}


def create_calendar_travel_buffer(
    summary: str, start_iso: str, end_iso: str, location: str = ""
) -> dict[str, Any]:
    """MUTATE-tier tool: adds a solo travel buffer block to the primary calendar.

    Protected by ActionPolicyEngine (blocked in unattended mode; requires human
    approval in interactive mode).
    """
    cmd = [
        "gcalendar",
        "mutate",
        "create",
        "--summary",
        summary,
        "--start",
        start_iso,
        "--end",
        end_iso,
        "--send-updates",
        "none",
    ]
    if location:
        cmd.extend(["--location", location])
    ok, out, err = _run_cli(cmd)
    return {"created": ok, "output": out, "error": None if ok else err}
