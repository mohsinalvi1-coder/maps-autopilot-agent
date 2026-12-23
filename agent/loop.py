"""Agent tool registry, deterministic pipeline runner, and Gemini ReAct tool-calling loop."""

from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import json
import time
import urllib.error
import urllib.request

from agent.memory import AgentMemory
from agent.policy import ActionPolicyEngine, RunTracer
from agent.tools.maps_autopilot import compute_live_drive_eta
from agent.tools.web_swarm import swarm_web_updates
from agent.tools.workspace import (
    create_calendar_travel_buffer,
    create_gmail_draft,
    fetch_calendar_maps_prep,
    fetch_github_website_status,
    fetch_website_and_trip_emails,
    plan_calendar_multi_stop_routes,
)
from agent.types import RiskLevel, ToolResult, ToolSpec
from config import AgentConfig, OUTPUTS_DIR


SYSTEM_INSTRUCTION = """You are Mohsin's personal Agentic & Google Maps Autopilot.
Your job is to gather fresh signal across the web, Gmail, Google Calendar, and GitHub,
and deliver an actionable daily brief.

Hard rules:
1. NEVER fabricate or guess traffic ETAs, addresses, or URLs. If live routing is unavailable,
   state that transparently and provide the deterministic Google Maps URL instead.
2. Always respect tool risk tiers. If a MUTATE action is blocked by policy, report it cleanly
   as a proposed action awaiting human approval.
3. Highlight fuzzy or missing street addresses on upcoming calendar events so Mohsin can pin them.
4. Keep output crisp, structured, and actionable."""


class ToolRegistry:
    """Central dispatcher that enforces HITL policy and records traces for every tool call."""

    def __init__(
        self,
        policy: ActionPolicyEngine,
        tracer: RunTracer,
    ):
        self.policy = policy
        self.tracer = tracer
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        self._tools[spec.name] = spec

    def declarations(self) -> list[dict[str, Any]]:
        return [spec.to_gemini_declaration() for spec in self._tools.values()]

    def execute(self, name: str, args: dict[str, Any] | None = None) -> ToolResult:
        args = args or {}
        spec = self._tools.get(name)
        if spec is None:
            result = ToolResult(tool_name=name, ok=False, error=f"Unknown tool: {name}")
            self.tracer.log("tool_error", {"tool": name, "args": args, "error": result.error})
            return result

        decision = self.policy.evaluate(spec, args)
        self.tracer.log(
            "policy_check",
            {
                "tool": name,
                "risk_level": spec.risk_level.value,
                "allowed": decision.allowed,
                "reason": decision.reason,
                "args": args,
            },
        )
        if not decision.allowed:
            return ToolResult(
                tool_name=name,
                ok=False,
                blocked_by_policy=True,
                error=decision.reason,
            )

        t0 = time.monotonic()
        try:
            data = spec.handler(**args)
            latency_ms = int((time.monotonic() - t0) * 1000)
            self.tracer.log(
                "tool_result",
                {"tool": name, "ok": True, "latency_ms": latency_ms},
            )
            return ToolResult(tool_name=name, ok=True, data=data, latency_ms=latency_ms)
        except Exception as exc:  # noqa: BLE001
            latency_ms = int((time.monotonic() - t0) * 1000)
            self.tracer.log(
                "tool_result",
                {"tool": name, "ok": False, "latency_ms": latency_ms, "error": str(exc)},
            )
            return ToolResult(
                tool_name=name, ok=False, error=str(exc), latency_ms=latency_ms
            )


def build_default_registry(
    config: AgentConfig,
    memory: AgentMemory,
    policy: ActionPolicyEngine,
    tracer: RunTracer,
) -> ToolRegistry:
    """Register all read-only, draft, and mutate tools with explicit JSON schemas."""
    registry = ToolRegistry(policy=policy, tracer=tracer)

    registry.register(
        ToolSpec(
            name="swarm_web_updates",
            description="Concurrently fetch configured AI, agentic, and Google Maps RSS feeds and return only unseen relevant items.",
            parameters_schema={
                "type": "OBJECT",
                "properties": {
                    "max_items": {"type": "INTEGER", "description": "Max items to return (default 10)."},
                    "deduplicate": {"type": "BOOLEAN", "description": "Skip URLs already seen in SQLite memory."},
                },
            },
            risk_level=RiskLevel.READ_ONLY,
            handler=lambda max_items=10, deduplicate=True: swarm_web_updates(
                config=config, memory=memory, max_items=max_items, deduplicate=deduplicate
            ),
        )
    )

    registry.register(
        ToolSpec(
            name="fetch_calendar_maps_prep",
            description="Scan Personal and Family Google Calendars, audit event locations for missing/fuzzy addresses, and attach Google Maps links or live Routes API ETAs.",
            parameters_schema={
                "type": "OBJECT",
                "properties": {
                    "days_ahead": {"type": "INTEGER", "description": "Number of days ahead to scan (default 7)."},
                },
            },
            risk_level=RiskLevel.READ_ONLY,
            handler=lambda days_ahead=7: fetch_calendar_maps_prep(
                config=config, days_ahead=days_ahead
            ),
        )
    )

    registry.register(
        ToolSpec(
            name="fetch_website_and_trip_emails",
            description="Search Gmail (excluding promos/newsletters) for website reader inquiries and non-newsletter travel/reservation confirmations.",
            parameters_schema={
                "type": "OBJECT",
                "properties": {
                    "days_back": {"type": "INTEGER", "description": "Lookback window in days (default 14)."},
                },
            },
            risk_level=RiskLevel.READ_ONLY,
            handler=lambda days_back=14: fetch_website_and_trip_emails(
                config=config, days_back=days_back
            ),
        )
    )

    registry.register(
        ToolSpec(
            name="fetch_github_website_status",
            description="Check latest commit push, GitHub Pages build status, open PRs, and open issues for mohsinalvi1-coder.github.io.",
            parameters_schema={"type": "OBJECT", "properties": {}},
            risk_level=RiskLevel.READ_ONLY,
            handler=lambda: fetch_github_website_status(config=config),
        )
    )

    registry.register(
        ToolSpec(
            name="compute_live_drive_eta",
            description=(
                "Compute live traffic-aware drive ETA, traffic delay, and leave-by timestamp "
                "via Google Maps Routes API v2 (returns deep link without mocked ETA if key/origin unset)."
            ),
            parameters_schema={
                "type": "OBJECT",
                "properties": {
                    "destination": {"type": "STRING", "description": "Destination street address."},
                    "origin": {"type": "STRING", "description": "Optional starting address."},
                    "event_start_iso": {
                        "type": "STRING",
                        "description": "Optional RFC3339 event start time to compute leave-by timestamp.",
                    },
                    "arrival_buffer_minutes": {
                        "type": "INTEGER",
                        "description": "Minutes before event start to arrive/park (default 15).",
                    },
                },
                "required": ["destination"],
            },
            risk_level=RiskLevel.READ_ONLY,
            handler=lambda destination, origin=None, event_start_iso=None, arrival_buffer_minutes=15: compute_live_drive_eta(
                config=config,
                destination=destination,
                origin=origin,
                event_start_iso=event_start_iso,
                arrival_buffer_minutes=arrival_buffer_minutes,
            ),
        )
    )

    registry.register(
        ToolSpec(
            name="plan_multi_stop_day_routes",
            description=(
                "Group same-day physical calendar stops into chronologically ordered "
                "multi-waypoint Google Maps routes, compute gaps between consecutive stops, "
                "and flag tight transitions or overlaps."
            ),
            parameters_schema={
                "type": "OBJECT",
                "properties": {
                    "days_ahead": {
                        "type": "INTEGER",
                        "description": "Number of days ahead to scan (default 10).",
                    },
                    "min_gap_minutes": {
                        "type": "INTEGER",
                        "description": "Minimum comfortable gap between stops in minutes (default 45).",
                    },
                },
            },
            risk_level=RiskLevel.READ_ONLY,
            handler=lambda days_ahead=10, min_gap_minutes=45: plan_calendar_multi_stop_routes(
                config=config, days_ahead=days_ahead, min_gap_minutes=min_gap_minutes
            ),
        )
    )

    registry.register(
        ToolSpec(
            name="create_gmail_draft",
            description="DRAFT-tier action: Stage a Gmail draft for Mohsin to review before sending.",
            parameters_schema={
                "type": "OBJECT",
                "properties": {
                    "to": {"type": "STRING"},
                    "subject": {"type": "STRING"},
                    "body_md": {"type": "STRING"},
                },
                "required": ["to", "subject", "body_md"],
            },
            risk_level=RiskLevel.DRAFT,
            handler=create_gmail_draft,
        )
    )

    registry.register(
        ToolSpec(
            name="create_calendar_travel_buffer",
            description="MUTATE-tier action (requires human approval): Create a solo travel buffer block on Mohsin's primary calendar.",
            parameters_schema={
                "type": "OBJECT",
                "properties": {
                    "summary": {"type": "STRING"},
                    "start_iso": {"type": "STRING", "description": "RFC3339 start timestamp."},
                    "end_iso": {"type": "STRING", "description": "RFC3339 end timestamp."},
                    "location": {"type": "STRING"},
                },
                "required": ["summary", "start_iso", "end_iso"],
            },
            risk_level=RiskLevel.MUTATE,
            handler=create_calendar_travel_buffer,
        )
    )

    return registry


def run_deterministic_pipeline(
    config: AgentConfig,
    registry: ToolRegistry,
    memory: AgentMemory,
    tracer: RunTracer,
    deduplicate_web: bool = True,
) -> tuple[str, Path]:
    """Run all read-only tools deterministically (no LLM key required) and render a Markdown brief."""
    tracer.log("pipeline_start", {"mode": "pipeline"})

    web = registry.execute(
        "swarm_web_updates", {"max_items": 8, "deduplicate": deduplicate_web}
    )
    cal = registry.execute("fetch_calendar_maps_prep", {"days_ahead": 10})
    multi_stop = registry.execute(
        "plan_multi_stop_day_routes", {"days_ahead": 10, "min_gap_minutes": 45}
    )
    mail = registry.execute("fetch_website_and_trip_emails", {"days_back": 14})
    gh = registry.execute("fetch_github_website_status", {})

    lines: list[str] = [
        f"# Daily Agentic & Google Maps Autopilot Brief ({datetime.now().strftime('%Y-%m-%d %H:%M')})",
        "",
        "## 1. Web Swarm (New Relevant Updates)",
    ]
    web_items = web.data.get("items", []) if web.ok else []
    if web_items:
        for item in web_items:
            kws = ", ".join(item.get("matched_keywords", [])[:4])
            lines.append(
                f"- **[{item['title']}]({item['url']})** — _{item['source']}_ (tags: `{kws}`)"
            )
    else:
        lines.append("- No brand-new unseen feed items since the last run (SQLite memory deduplicated prior items).")
    if web.data.get("feed_errors"):
        lines.append(f"- _Feed warnings_: {len(web.data['feed_errors'])} feed(s) could not be fetched.")

    lines.extend(["", "## 2. Website Pulse (`mohsinalvi1-coder.github.io`)"])
    repo = gh.data.get("repo", {}) if gh.ok else {}
    runs = gh.data.get("recent_deployments", []) if gh.ok else []
    prs = gh.data.get("open_prs", []) if gh.ok else []
    issues = gh.data.get("open_issues", []) if gh.ok else []
    latest_run = runs[0] if isinstance(runs, list) and runs else {}
    lines.append(f"- **Last push:** `{repo.get('pushedAt', 'unknown')}` | **Latest Pages build:** `{latest_run.get('conclusion', 'unknown')}`")
    lines.append(f"- **Open PRs:** {len(prs)} | **Open Issues:** {len(issues)}")
    for pr in prs:
        lines.append(f"  - PR #{pr['number']}: [{pr['title']}]({pr['url']})")

    website_emails = mail.data.get("website_emails", []) if mail.ok else []
    trip_emails = mail.data.get("trip_emails", []) if mail.ok else []
    if website_emails:
        lines.append(f"- **Website Gmail hits:** {len(website_emails)}")
        for msg in website_emails[:5]:
            lines.append(f"  - `{msg.get('date', '')}` **{msg.get('subject', '(No subject)')}** — {msg.get('from', '')}")
    else:
        lines.append("- **Website Gmail hits:** None in lookback window.")
    if trip_emails:
        lines.append(f"- **Travel/booking Gmail hits:** {len(trip_emails)}")
        for msg in trip_emails[:5]:
            lines.append(f"  - `{msg.get('date', '')}` **{msg.get('subject', '(No subject)')}** — {msg.get('from', '')}")

    lines.extend(["", "## 3. Google Maps Autopilot (Next 10 Days)"])
    stops = cal.data.get("location_stops", []) if cal.ok else []
    if stops:
        for stop in stops:
            flag = " **[NEEDS ADDRESS PIN]**" if stop.get("needs_resolution") else ""
            loc_str = stop.get("location") or "(no street address)"
            link = stop.get("maps_url")
            link_md = f" — [Open in Google Maps]({link})" if link else ""
            eta_str = ""
            routing = stop.get("routing")
            if isinstance(routing, dict) and routing.get("eta_available"):
                delay = routing.get("traffic_delay_minutes", 0)
                delay_txt = f", +{delay}m traffic" if delay else ""
                leave_txt = (
                    f", leave by {routing['leave_by_display']}"
                    if routing.get("leave_by_display")
                    else ""
                )
                eta_str = f" (~{routing['duration_minutes']} min / {routing['distance_miles']} mi{delay_txt}{leave_txt})"
            lines.append(
                f"- `{stop.get('start')}` **{stop.get('summary')}** ({stop.get('calendar')}): {loc_str}{eta_str}{flag}{link_md}"
            )
    else:
        lines.append("- No physical location stops found in the window.")

    day_routes = multi_stop.data.get("day_routes", []) if multi_stop.ok else []
    if day_routes:
        lines.extend(["", "### Multi-Stop Day Routes"])
        for dr in day_routes:
            route_link = (
                f" — [Open Multi-Stop Route in Google Maps]({dr['multi_stop_maps_url']})"
                if dr.get("multi_stop_maps_url")
                else " — _(pin missing addresses to generate full route)_"
            )
            lines.append(f"- **{dr['date']}** ({dr['stop_count']} stops){route_link}")
            for leg in dr.get("legs", []):
                gap = leg.get("gap_minutes")
                gap_txt = f"{gap} min gap" if gap is not None else "timing unknown"
                lines.append(
                    f"  - {leg['from_summary']} → {leg['to_summary']} (`{gap_txt}`, status: `{leg['status']}`)"
                )

    attention = cal.data.get("needs_attention", []) if cal.ok else []
    alerts = multi_stop.data.get("transition_alerts", []) if multi_stop.ok else []
    if attention or alerts:
        lines.extend(["", "## 4. Actionable Flags (Awaiting Your Approval)"])
        for alert in alerts:
            lines.append(
                f"- **[TRANSITION ALERT — {alert['date']}]** {alert['from']} → {alert['to']}: {alert['note']}"
            )
        for item in attention:
            lines.append(f"- **{item.get('summary')}** (`{item.get('start')}`): {item.get('note')}")

    brief_md = "\n".join(lines) + "\n"
    OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = OUTPUTS_DIR / f"brief_{tracer.run_id}.md"
    out_path.write_text(brief_md, encoding="utf-8")
    memory.record_run(tracer.run_id, "pipeline", str(out_path))
    tracer.log("pipeline_complete", {"output_path": str(out_path)})
    return brief_md, out_path


def _call_gemini_rest(
    api_key: str,
    model: str,
    contents: list[dict[str, Any]],
    declarations: list[dict[str, Any]],
) -> dict[str, Any]:
    """Raw Gemini REST call (no SDK needed) so you can inspect the exact tool-calling wire format."""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    payload = {
        "systemInstruction": {"parts": [{"text": SYSTEM_INSTRUCTION}]},
        "contents": contents,
        "tools": [{"functionDeclarations": declarations}],
        "generationConfig": {"temperature": 0.2},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Gemini API HTTP {exc.code}: {detail}") from exc


def run_gemini_agent_loop(
    config: AgentConfig,
    registry: ToolRegistry,
    memory: AgentMemory,
    tracer: RunTracer,
    user_prompt: str,
) -> tuple[str, Path]:
    """True ReAct tool-calling loop powered by Gemini function calling.

    Each step:
      1. Send conversation + tool schemas to Gemini.
      2. If Gemini emits functionCall(s), run them through ActionPolicyEngine + RunTracer.
      3. Feed functionResponse(s) back into the conversation until Gemini emits final text
         or max_agent_steps is reached.
    """
    if not config.gemini_api_key:
        raise RuntimeError(
            "GEMINI_API_KEY is not set. Export GEMINI_API_KEY to run --mode agent, "
            "or use --mode pipeline to run all tools deterministically without an LLM key."
        )

    contents: list[dict[str, Any]] = [
        {"role": "user", "parts": [{"text": user_prompt}]}
    ]
    declarations = registry.declarations()
    final_text = ""

    for step in range(1, config.max_agent_steps + 1):
        tracer.log("llm_step_start", {"step": step, "model": config.gemini_model})
        try:
            response = _call_gemini_rest(
                config.gemini_api_key, config.gemini_model, contents, declarations
            )
        except urllib.error.URLError as exc:
            tracer.log("llm_error", {"step": step, "error": str(exc)})
            raise

        candidates = response.get("candidates", [])
        if not candidates:
            final_text = "Model returned no candidates."
            break

        model_content = candidates[0].get("content", {})
        parts = model_content.get("parts", [])
        contents.append(model_content)

        tool_calls = [p["functionCall"] for p in parts if "functionCall" in p]
        text_parts = [p["text"] for p in parts if "text" in p]

        if not tool_calls:
            final_text = "\n".join(text_parts).strip()
            tracer.log("llm_final_answer", {"step": step, "chars": len(final_text)})
            break

        # Execute each requested tool through the HITL policy gate & return results
        response_parts: list[dict[str, Any]] = []
        for call in tool_calls:
            tool_name = call["name"]
            tool_args = call.get("args") or {}
            res = registry.execute(tool_name, tool_args)
            response_parts.append(
                {
                    "functionResponse": {
                        "name": tool_name,
                        "response": {
                            "ok": res.ok,
                            "blocked_by_policy": res.blocked_by_policy,
                            "data": res.data,
                            "error": res.error,
                        },
                    }
                }
            )

        contents.append({"role": "user", "parts": response_parts})
    else:
        final_text = (
            f"Stopped after reaching max_agent_steps={config.max_agent_steps}. "
            f"Inspect trace at {tracer.trace_path}."
        )
        tracer.log("max_steps_reached", {"max_steps": config.max_agent_steps})

    OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = OUTPUTS_DIR / f"agent_brief_{tracer.run_id}.md"
    out_path.write_text(final_text + "\n", encoding="utf-8")
    memory.record_run(tracer.run_id, "agent", str(out_path))
    return final_text, out_path
