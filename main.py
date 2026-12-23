#!/usr/bin/env python3
"""CLI entry point for Mohsin's Agentic & Google Maps Autopilot.

Examples:
  # 1. Run automated evals (safety policy, memory, Maps address auditing, tracing)
  python3 main.py --mode eval

  # 2. Run live deterministic pipeline right now (no LLM API key required)
  python3 main.py --mode pipeline

  # 3. Run full Gemini ReAct tool-calling loop (requires GEMINI_API_KEY)
  export GEMINI_API_KEY="..."
  python3 main.py --mode agent --interactive
"""

from datetime import datetime, timezone
from typing import Any
import argparse
import sys

from agent.evals import run_eval_suite
from agent.loop import (
    build_default_registry,
    run_deterministic_pipeline,
    run_gemini_agent_loop,
)
from agent.memory import AgentMemory
from agent.policy import ActionPolicyEngine, RunTracer
from agent.types import ToolSpec
from config import AgentConfig, TRACES_DIR


def _cli_human_approver(tool: ToolSpec, args: dict[str, Any]) -> bool:
    print("\n" + "=" * 60)
    print(f"[HUMAN APPROVAL REQUIRED] Tool: {tool.name} (Risk: {tool.risk_level.value})")
    print(f"Arguments: {args}")
    answer = input("Approve this action? [y/N]: ").strip().lower()
    print("=" * 60 + "\n")
    return answer in ("y", "yes")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Mohsin's Agentic & Google Maps Autopilot (Path A Python Agent)"
    )
    parser.add_argument(
        "--mode",
        choices=["pipeline", "agent", "eval"],
        default="pipeline",
        help="Execution mode: 'pipeline' (zero-key live run), 'agent' (Gemini ReAct loop), or 'eval' (test suite).",
    )
    parser.add_argument(
        "--interactive",
        action="store_true",
        help="Allow interactive CLI prompts for MUTATE-tier tools instead of blocking them.",
    )
    parser.add_argument(
        "--no-dedup",
        action="store_true",
        help="Show all matching web swarm items even if seen in prior runs.",
    )
    parser.add_argument(
        "--prompt",
        default=(
            "Run my daily brief: swarm the web for new AI agent & Google Maps news, "
            "check mohsinalvi1-coder.github.io status and reader emails, and prepare my "
            "Google Maps calendar prep for the next 7 days (flagging any missing addresses)."
        ),
        help="Prompt passed to Gemini in --mode agent.",
    )
    args = parser.parse_args()

    if args.mode == "eval":
        return 0 if run_eval_suite() else 1

    config = AgentConfig()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    memory = AgentMemory(config.db_path)
    tracer = RunTracer(TRACES_DIR, run_id)
    policy = ActionPolicyEngine(
        unattended=not args.interactive,
        approver=_cli_human_approver if args.interactive else None,
    )
    registry = build_default_registry(
        config=config, memory=memory, policy=policy, tracer=tracer
    )

    if args.mode == "pipeline":
        brief, out_path = run_deterministic_pipeline(
            config=config,
            registry=registry,
            memory=memory,
            tracer=tracer,
            deduplicate_web=not args.no_dedup,
        )
        print(brief)
        print(f"\nSaved brief -> {out_path}")
        print(f"Saved trace -> {tracer.trace_path}")
        return 0

    brief, out_path = run_gemini_agent_loop(
        config=config,
        registry=registry,
        memory=memory,
        tracer=tracer,
        user_prompt=args.prompt,
    )
    print(brief)
    print(f"\nSaved brief -> {out_path}")
    print(f"Saved trace -> {tracer.trace_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
