"""Core data types for tool schemas, risk tiers, results, and traces."""

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable


class RiskLevel(str, Enum):
    """Action risk tiers — the foundation of safe Agentic Actions.

    - READ_ONLY: Pure observation; safe to run autonomously on a schedule.
    - DRAFT: Creates a reversible artifact (e.g. Gmail draft) for human review.
    - MUTATE: External side-effect (e.g. calendar write, email send, PR);
              MUST pass through a Human-in-the-Loop (HITL) approval gate.
    """

    READ_ONLY = "read_only"
    DRAFT = "draft"
    MUTATE = "mutate"


@dataclass
class ToolSpec:
    """Declarative tool definition exposed to the LLM and policy engine."""

    name: str
    description: str
    parameters_schema: dict[str, Any]
    risk_level: RiskLevel
    handler: Callable[..., dict[str, Any]]

    def to_gemini_declaration(self) -> dict[str, Any]:
        """Convert into the exact JSON schema expected by Gemini function calling."""
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters_schema,
        }


@dataclass
class ToolResult:
    tool_name: str
    ok: bool
    data: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    blocked_by_policy: bool = False
    latency_ms: int = 0
