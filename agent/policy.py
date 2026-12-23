"""Human-in-the-Loop (HITL) policy gate and JSONL observability tracer."""

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
import json

from agent.types import RiskLevel, ToolSpec


@dataclass
class PolicyDecision:
    allowed: bool
    reason: str


class ActionPolicyEngine:
    """Separates safe observation from side-effecting actions.

    In unattended/scheduled mode, MUTATE tools are hard-blocked and logged so the
    agent can *propose* actions without ever surprising the user.
    In interactive mode, MUTATE tools prompt a human approver callback.
    """

    def __init__(
        self,
        unattended: bool = True,
        approver: Callable[[ToolSpec, dict[str, Any]], bool] | None = None,
    ):
        self.unattended = unattended
        self.approver = approver

    def evaluate(self, tool: ToolSpec, args: dict[str, Any]) -> PolicyDecision:
        if tool.risk_level == RiskLevel.READ_ONLY:
            return PolicyDecision(True, "Read-only tool auto-approved.")

        if tool.risk_level == RiskLevel.DRAFT:
            return PolicyDecision(
                True, "Draft-tier tool allowed (reversible artifact, no external send)."
            )

        # RiskLevel.MUTATE
        if self.unattended:
            return PolicyDecision(
                False,
                f"Blocked '{tool.name}' in unattended mode (MUTATE requires human approval).",
            )

        if self.approver is None:
            return PolicyDecision(
                False,
                f"Blocked '{tool.name}' because no human approver is configured.",
            )

        approved = self.approver(tool, args)
        if approved:
            return PolicyDecision(True, f"Human approved MUTATE tool '{tool.name}'.")
        return PolicyDecision(False, f"Human declined MUTATE tool '{tool.name}'.")


class RunTracer:
    """Writes structured JSONL execution traces for debugging and evals."""

    def __init__(self, traces_dir: Path, run_id: str):
        traces_dir.mkdir(parents=True, exist_ok=True)
        self.run_id = run_id
        self.trace_path = traces_dir / f"run_{run_id}.jsonl"

    def log(self, event_type: str, payload: dict[str, Any]) -> None:
        record = {
            "ts_utc": datetime.now(timezone.utc).isoformat(),
            "run_id": self.run_id,
            "event": event_type,
            **payload,
        }
        with self.trace_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, default=str) + "\n")
