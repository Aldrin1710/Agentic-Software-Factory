from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .agents import planner_agent
from .intake import run_intake
from .orchestrator import AgentRunnerFn, _load_repo_context, _run_context, run_adk_agent
from .state import CR_DIR, RUNS_DIR, get_run_dir, load_state, transition_state

PLANNER_CONTEXT_DOCS = (
    "docs/REQUIREMENTS.md",
    "docs/SPEC.md",
    "docs/ARCHITECTURE.md",
    "docs/REPO_MAP.md",
)


async def run_planner(
    change_id: str,
    *,
    runs_dir: Path = RUNS_DIR,
    agent_runner: AgentRunnerFn = run_adk_agent,
) -> dict[str, Any]:
    """Run PlannerAgent alone using an existing 01-intake-report.md."""
    normalized = change_id.strip().upper()
    run_dir = get_run_dir(normalized, runs_dir=runs_dir)
    state = load_state(normalized, runs_dir=runs_dir)
    if state.get("status") == "CLARIFICATION_REQUIRED":
        raise RuntimeError(
            f"Cannot run PlannerAgent for {normalized}: requirements clarification is required."
        )

    intake_path = run_dir / "01-intake-report.md"
    if not intake_path.is_file():
        raise FileNotFoundError(f"Intake report not found: {intake_path}")

    cr_text = (run_dir / "00-change-request.md").read_text(encoding="utf-8")
    intake_report = intake_path.read_text(encoding="utf-8")

    req_decision_section = ""
    req_decision_path = run_dir / "human-requirements-decision.json"
    if req_decision_path.is_file():
        req_payload = json.loads(req_decision_path.read_text(encoding="utf-8"))
        req_decision_section = (
            f"\n\nProduct Owner Requirements Clarification ({req_decision_path.name}):\n"
            f"- Decision: {req_payload.get('decision', 'UNKNOWN')}\n"
            f"- Recorded By: {req_payload.get('recorded_by', 'Product Owner')}\n"
            f"- Clarified Policy / Reason: {req_payload.get('reason', '')}\n"
            f"You MUST follow this Product Owner clarification as authoritative policy "
            f"and produce the scoped implementation plan without requesting clarification again."
        )

    planner_context = _load_repo_context(PLANNER_CONTEXT_DOCS)
    planner_prompt = (
        f"Create a scoped implementation plan for Change Request {normalized} using the "
        f"intake report and repository docs below. Do not write code. "
        f"Only call read_repo_file if you need to inspect a specific Python file in "
        f"campusflow/ or tests/. "
        f"Output ONLY the final structured Markdown plan with no scratchpad narration or "
        f"meta-commentary.\n\n"
        f"Change Request ({normalized}):\n{cr_text}"
        f"{req_decision_section}\n\n"
        f"Repository Context:\n{planner_context}"
    )
    with _run_context(
        change_id=normalized,
        runs_dir=runs_dir,
        stage="planner",
        resume_command=f"uv run python scripts/run_planner.py {normalized}",
    ):
        plan_report = await agent_runner(
            planner_agent,
            planner_prompt,
            {"intake_report": intake_report},
        )
    plan_path = run_dir / "02-plan.md"
    plan_path.write_text(plan_report + "\n", encoding="utf-8")

    if "STOP: HUMAN_CLARIFICATION_REQUIRED" in plan_report.upper():
        updated = transition_state(
            normalized,
            "CLARIFICATION_REQUIRED",
            gate_updates={"requirements": "CLARIFICATION_REQUIRED"},
            runs_dir=runs_dir,
        )
        return {
            "change_id": normalized,
            "status": updated["status"],
            "recommendation": "HUMAN_CLARIFICATION_REQUIRED",
            "intake_report": str(intake_path),
            "plan_report": str(plan_path),
        }

    updated = transition_state(
        normalized,
        "AWAITING_PLAN_APPROVAL",
        runs_dir=runs_dir,
    )
    return {
        "change_id": normalized,
        "status": updated["status"],
        "recommendation": "PROCEED",
        "intake_report": str(intake_path),
        "plan_report": str(plan_path),
    }


async def run_planning(
    change_id: str,
    *,
    runs_dir: Path = RUNS_DIR,
    cr_dir: Path = CR_DIR,
    agent_runner: AgentRunnerFn = run_adk_agent,
) -> dict[str, Any]:
    """Run Change Request -> Intake -> (stop on ambiguity) -> Planner -> Human Plan Gate."""
    intake_result = await run_intake(
        change_id,
        runs_dir=runs_dir,
        cr_dir=cr_dir,
        agent_runner=agent_runner,
    )
    if intake_result["recommendation"] != "PROCEED":
        return intake_result
    return await run_planner(
        change_id,
        runs_dir=runs_dir,
        agent_runner=agent_runner,
    )
