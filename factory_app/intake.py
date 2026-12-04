from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .agents import intake_agent
from .orchestrator import AgentRunnerFn, _load_repo_context, _run_context, run_adk_agent
from .state import CR_DIR, RUNS_DIR, init_run, transition_state

INTAKE_CONTEXT_DOCS = ("docs/REQUIREMENTS.md", "docs/SPEC.md", "docs/REPO_MAP.md")


def parse_intake_recommendation(report: str) -> str:
    """Deterministically extract PROCEED vs HUMAN_CLARIFICATION_REQUIRED from intake report."""
    upper = report.upper()
    explicit = re.findall(
        r"RECOMMENDATION\s*:\s*(HUMAN_CLARIFICATION_REQUIRED|PROCEED)",
        upper,
    )
    if explicit:
        return explicit[-1]
    if "HUMAN_CLARIFICATION_REQUIRED" in upper:
        return "HUMAN_CLARIFICATION_REQUIRED"
    if "PROCEED" in upper:
        return "PROCEED"
    return "HUMAN_CLARIFICATION_REQUIRED"


async def run_intake(
    change_id: str,
    *,
    runs_dir: Path = RUNS_DIR,
    cr_dir: Path = CR_DIR,
    agent_runner: AgentRunnerFn = run_adk_agent,
) -> dict[str, Any]:
    """Run IntakeAgent alone and persist 01-intake-report.md."""
    normalized = change_id.strip().upper()
    run_dir = init_run(normalized, runs_dir=runs_dir, cr_dir=cr_dir)
    cr_text = (run_dir / "00-change-request.md").read_text(encoding="utf-8")

    intake_context = _load_repo_context(INTAKE_CONTEXT_DOCS)
    intake_prompt = (
        f"Analyze Change Request {normalized} and produce the intake report. "
        f"Do not design the implementation and do not modify files. "
        f"The core repository docs are already included below; only use read tools if you "
        f"genuinely need another file.\n\n"
        f"Change Request ({normalized}):\n{cr_text}\n\n"
        f"Repository Context:\n{intake_context}"
    )
    with _run_context(
        change_id=normalized,
        runs_dir=runs_dir,
        stage="intake",
        resume_command=f"uv run python scripts/run_intake.py {normalized}",
    ):
        intake_report = await agent_runner(intake_agent, intake_prompt, None)
    intake_path = run_dir / "01-intake-report.md"
    intake_path.write_text(intake_report + "\n", encoding="utf-8")

    recommendation = parse_intake_recommendation(intake_report)
    if recommendation != "PROCEED":
        state = transition_state(
            normalized,
            "CLARIFICATION_REQUIRED",
            gate_updates={"requirements": "CLARIFICATION_REQUIRED"},
            runs_dir=runs_dir,
        )
        return {
            "change_id": normalized,
            "status": state["status"],
            "recommendation": recommendation,
            "intake_report": str(intake_path),
            "plan_report": None,
        }

    state = transition_state(
        normalized,
        "PLANNING",
        gate_updates={"requirements": "APPROVED"},
        runs_dir=runs_dir,
    )
    return {
        "change_id": normalized,
        "status": state["status"],
        "recommendation": recommendation,
        "intake_report": str(intake_path),
        "plan_report": None,
    }
