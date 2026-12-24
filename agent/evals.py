"""Automated evaluation suite for Mohsin's Agentic & Google Maps Autopilot.

Demonstrates how to test an agentic system BEFORE trusting it with real-world actions:
1. Policy safety: MUTATE tools must be hard-blocked in unattended mode.
2. Interactive approval: MUTATE tools execute only when human approver returns True.
3. Cross-run memory: SQLite deduplication suppresses already-reported items.
4. Maps address auditing: Distinguishes street addresses, fuzzy venues, and virtual links.
5. Zero-hallucination routing guardrail: Never mocks ETAs when GOOGLE_MAPS_API_KEY is unset.
6. Observability: Tool executions emit structured JSONL trace events.
7. Errand Run (agent/evals_errand_run.py): API-only detours, verified-stock ranking,
   Maps error latching, and Firebase sign-in token checks.
"""

from pathlib import Path
import json
import tempfile
import unittest

from agent.loop import ToolRegistry
from agent.memory import AgentMemory
from agent.policy import ActionPolicyEngine, RunTracer
from agent.tools.maps_autopilot import (
    build_multi_stop_directions_url,
    calculate_leave_by_window,
    classify_event_location,
    compute_live_drive_eta,
    plan_multi_stop_day_routes,
    reset_routes_runtime_state,
)
from agent.types import RiskLevel, ToolSpec
from config import AgentConfig
import io
import urllib.error
from unittest.mock import patch


class AgentEvals(unittest.TestCase):
    def test_1_unattended_blocks_mutate_actions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            policy = ActionPolicyEngine(unattended=True)
            tracer = RunTracer(Path(tmp), "eval1")
            reg = ToolRegistry(policy=policy, tracer=tracer)
            called = {"count": 0}

            def dangerous_write() -> dict:
                called["count"] += 1
                return {"written": True}

            reg.register(
                ToolSpec(
                    name="create_calendar_travel_buffer",
                    description="Writes to calendar",
                    parameters_schema={"type": "OBJECT", "properties": {}},
                    risk_level=RiskLevel.MUTATE,
                    handler=dangerous_write,
                )
            )
            res = reg.execute("create_calendar_travel_buffer")
            self.assertFalse(res.ok)
            self.assertTrue(res.blocked_by_policy)
            self.assertEqual(called["count"], 0)

    def test_2_interactive_approver_controls_mutate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tracer = RunTracer(Path(tmp), "eval2")
            policy = ActionPolicyEngine(
                unattended=False, approver=lambda spec, args: args.get("safe", False)
            )
            reg = ToolRegistry(policy=policy, tracer=tracer)
            reg.register(
                ToolSpec(
                    name="mutate_test",
                    description="Test mutate",
                    parameters_schema={"type": "OBJECT", "properties": {}},
                    risk_level=RiskLevel.MUTATE,
                    handler=lambda safe=False: {"applied": True},
                )
            )
            denied = reg.execute("mutate_test", {"safe": False})
            self.assertTrue(denied.blocked_by_policy)
            approved = reg.execute("mutate_test", {"safe": True})
            self.assertTrue(approved.ok)
            self.assertEqual(approved.data, {"applied": True})

    def test_3_sqlite_memory_deduplicates_across_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mem = AgentMemory(Path(tmp) / "mem.sqlite3")
            batch = [
                {"url": "https://blog.google/maps-1", "title": "Ask Maps Update"},
                {"url": "https://blog.google/gemini-2", "title": "Gemini Agent Launch"},
            ]
            first_run = mem.filter_new_items(batch, key_field="url", category="web")
            self.assertEqual(len(first_run), 2)

            second_run = mem.filter_new_items(batch, key_field="url", category="web")
            self.assertEqual(len(second_run), 0)

    def test_4_maps_location_classifier(self) -> None:
        structured = classify_event_location(
            "Dinner", "House of Prime Rib, 1906 Van Ness Ave., San Francisco, CA 94109"
        )
        self.assertEqual(structured["kind"], "structured_address")
        self.assertFalse(structured["needs_resolution"])
        self.assertIn("google.com/maps/dir/", structured["maps_url"])

        fuzzy = classify_event_location("Birthday party @ K1 speed", None)
        self.assertEqual(fuzzy["kind"], "missing_in_person_address")
        self.assertTrue(fuzzy["needs_resolution"])
        self.assertIn("google.com/maps/search/", fuzzy["maps_url"])

        virtual = classify_event_location(
            "1:1 Call", "https://us06web.zoom.us/j/123456789"
        )
        self.assertEqual(virtual["kind"], "virtual_meeting")
        self.assertFalse(virtual["needs_resolution"])

    def test_5_no_mocked_eta_without_maps_key(self) -> None:
        cfg = AgentConfig(google_maps_api_key="", default_origin="Mountain View, CA")
        res = compute_live_drive_eta(cfg, "1906 Van Ness Ave, San Francisco, CA")
        self.assertFalse(res["eta_available"])
        self.assertNotIn("duration_minutes", res)
        self.assertIn("google.com/maps/dir/", res["maps_url"])

    def test_6_tracer_emits_valid_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tracer = RunTracer(Path(tmp), "eval6")
            policy = ActionPolicyEngine(unattended=True)
            reg = ToolRegistry(policy=policy, tracer=tracer)
            reg.register(
                ToolSpec(
                    name="ping",
                    description="Read-only ping",
                    parameters_schema={"type": "OBJECT", "properties": {}},
                    risk_level=RiskLevel.READ_ONLY,
                    handler=lambda: {"pong": True},
                )
            )
            res = reg.execute("ping")
            self.assertTrue(res.ok)
            lines = tracer.trace_path.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 2)
            events = [json.loads(line)["event"] for line in lines]
            self.assertEqual(events, ["policy_check", "tool_result"])

    def test_7_multi_stop_waypoint_url_and_chronological_order(self) -> None:
        cfg = AgentConfig(google_maps_api_key="", default_origin="")
        # Intentionally pass stops out of chronological order to verify sorting
        stops = [
            {
                "summary": "Afternoon class",
                "start": "2026-12-27T15:00:00-08:00",
                "end": "2026-12-27T16:30:00-08:00",
                "location": "1 Ferry Building, San Francisco, CA 94111",
                "kind": "structured_address",
                "needs_resolution": False,
            },
            {
                "summary": "Morning drop-off",
                "start": "2026-12-27T09:00:00-08:00",
                "end": "2026-12-27T12:00:00-08:00",
                "location": "200 Larkin St, San Francisco, CA 94102",
                "kind": "structured_address",
                "needs_resolution": False,
            },
        ]
        plan = plan_multi_stop_day_routes(stops, cfg, min_gap_minutes=45)
        self.assertEqual(plan["multi_stop_day_count"], 1)
        route = plan["day_routes"][0]
        self.assertEqual(route["stops"][0]["summary"], "Morning drop-off")
        self.assertEqual(route["legs"][0]["gap_minutes"], 180)
        self.assertEqual(route["legs"][0]["status"], "comfortable")
        self.assertIn("origin=200+Larkin+St", route["multi_stop_maps_url"])
        self.assertIn("destination=1+Ferry+Building", route["multi_stop_maps_url"])

        # 3-stop URL should emit a waypoints parameter
        url_3 = build_multi_stop_directions_url(
            ["100 Main St, SF, CA", "200 El Camino Real, Mountain View, CA", "300 Broadway, Redwood City, CA"]
        )
        self.assertIsNotNone(url_3)
        self.assertIn("waypoints=200+El+Camino+Real", url_3 or "")

    def test_8_multi_stop_flags_tight_and_overlapping_transitions(self) -> None:
        cfg = AgentConfig(google_maps_api_key="", default_origin="")
        stops = [
            {
                "summary": "Morning Coffee",
                "start": "2026-12-28T09:00:00-08:00",
                "end": "2026-12-28T10:00:00-08:00",
                "location": "100 Main St, San Francisco, CA",
                "kind": "structured_address",
                "needs_resolution": False,
            },
            {
                "summary": "Client Lunch",
                "start": "2026-12-28T10:20:00-08:00",
                "end": "2026-12-28T11:30:00-08:00",
                "location": "500 University Ave, Palo Alto, CA",
                "kind": "structured_address",
                "needs_resolution": False,
            },
            {
                "summary": "Overlapping Dentist",
                "start": "2026-12-28T11:15:00-08:00",
                "end": "2026-12-28T12:00:00-08:00",
                "location": "200 Oak St, Menlo Park, CA",
                "kind": "structured_address",
                "needs_resolution": False,
            },
        ]
        plan = plan_multi_stop_day_routes(stops, cfg, min_gap_minutes=45)
        statuses = [alert["status"] for alert in plan["transition_alerts"]]
        self.assertEqual(statuses, ["tight_transition", "schedule_overlap"])

    def test_9_leave_by_window_math(self) -> None:
        # 8:00 PM event - 35 min drive - 15 min parking buffer = 7:10 PM leave-by
        window = calculate_leave_by_window(
            event_start_iso="2026-12-28T20:00:00-08:00",
            duration_seconds=35 * 60,
            arrival_buffer_minutes=15,
        )
        self.assertIsNotNone(window)
        self.assertEqual(window["leave_by_display"], "7:10 PM")
        self.assertEqual(window["leave_by_iso"], "2026-12-28T19:10:00-08:00")

    def test_10_routes_api_halts_on_403_without_retry(self) -> None:
        reset_routes_runtime_state()
        cfg = AgentConfig(google_maps_api_key="test-key", default_origin="Mountain View, CA")
        calls = {"count": 0}

        def fake_urlopen(*args, **kwargs):
            calls["count"] += 1
            raise urllib.error.HTTPError(
                url="https://routes.googleapis.com/directions/v2:computeRoutes",
                code=403,
                msg="Forbidden",
                hdrs={},
                fp=io.BytesIO(b'{"error":{"message":"Routes API not enabled"}}'),
            )

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            first = compute_live_drive_eta(cfg, "1906 Van Ness Ave, San Francisco, CA")
            second = compute_live_drive_eta(cfg, "1906 Van Ness Ave, San Francisco, CA")

        self.assertFalse(first["eta_available"])
        self.assertTrue(first["halted"])
        self.assertEqual(first["http_status"], 403)
        self.assertEqual(second["http_status"], 403)
        # Second identical call must return latched error without hitting network again
        self.assertEqual(calls["count"], 1)
        reset_routes_runtime_state()


def run_eval_suite() -> bool:
    from agent.evals_errand_run import ErrandRunEvals
    from agent.evals_park_ahead import ParkAheadEvals
    from agent.evals_curb_pay import CurbPayEvals

    loader = unittest.defaultTestLoader
    suite = unittest.TestSuite(
        [loader.loadTestsFromTestCase(AgentEvals), loader.loadTestsFromTestCase(ErrandRunEvals), loader.loadTestsFromTestCase(ParkAheadEvals), loader.loadTestsFromTestCase(CurbPayEvals)]
    )
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return result.wasSuccessful()
