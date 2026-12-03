from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import os
import random
import re
import sys
import time
from collections.abc import Awaitable, Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from google.adk.runners import InMemoryRunner
from google.genai import types

from .agents import coder_agent, intake_agent, planner_agent
from .gates import GATE_OWNERS, record_gate_decision, require_plan_approved
from .state import (
    CR_DIR,
    REPO_ROOT,
    RUNS_DIR,
    get_run_dir,
    init_run,
    load_state,
    record_runtime_event,
    transition_state,
)

AgentRunnerFn = Callable[[Any, str, dict[str, Any] | None], Awaitable[str]]
GatePromptFn = Callable[[str, str, str], tuple[str, str]]

RATE_LIMIT_STATE_PATH = REPO_ROOT / "factory_app" / ".adk" / "rate_limit_state.json"
MAX_VERIFICATION_CHARS_FOR_CODER = 8_000

_ACTIVE_RUN_CONTEXT: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "active_run_context", default=None
)


class RateLimitExhaustedError(RuntimeError):
    """Raised when Gemini API 429 retries are exhausted and a safe checkpoint was saved."""


@contextlib.contextmanager
def _run_context(
    *,
    change_id: str,
    runs_dir: Path,
    stage: str,
    resume_command: str,
) -> Iterator[None]:
    token = _ACTIVE_RUN_CONTEXT.set(
        {
            "change_id": change_id,
            "runs_dir": runs_dir,
            "stage": stage,
            "resume_command": resume_command,
        }
    )
    try:
        yield
    finally:
        _ACTIVE_RUN_CONTEXT.reset(token)

PAUSE_GATE_MAP: dict[str, tuple[str, str]] = {
    "CLARIFICATION_REQUIRED": ("requirements", "01-intake-report.md"),
    "AWAITING_PLAN_APPROVAL": ("plan", "02-plan.md"),
    "AWAITING_HUMAN_REVIEW": ("review", "06-review-report.md"),
    "AWAITING_RELEASE_GATE": ("release", "traceability.md"),
}

TERMINAL_OR_BLOCKED_STATUSES = {
    "PLAN_REJECTED",
    "VERIFICATION_FAILED",
    "RELEASE_BLOCKED",
    "READY_FOR_HUMAN_MERGE",
}

INTAKE_CONTEXT_DOCS = ("docs/REQUIREMENTS.md", "docs/SPEC.md", "docs/REPO_MAP.md")
PLANNER_CONTEXT_DOCS = (
    "docs/REQUIREMENTS.md",
    "docs/SPEC.md",
    "docs/ARCHITECTURE.md",
    "docs/REPO_MAP.md",
)
CODER_CONTEXT_FILES = (
    "campusflow/domain.py",
    "campusflow/errors.py",
    "campusflow/repository.py",
    "campusflow/service.py",
    "campusflow/api.py",
    "tests/product/test_service.py",
)


def select_coder_context_files(
    plan_text: str, *, repo_root: Path = REPO_ROOT
) -> tuple[str, ...]:
    """Extract referenced campusflow/*.py and tests/product/*.py paths from 02-plan.md."""
    normalized_text = plan_text.replace("\\", "/")
    pattern = re.compile(r"\b((?:campusflow|tests/product)/[A-Za-z0-9_./-]+\.py)\b")
    selected: list[str] = []
    seen: set[str] = set()
    for rel in pattern.findall(normalized_text):
        normalized_rel = rel.replace("\\", "/")
        if normalized_rel in seen:
            continue
        if (repo_root / normalized_rel).is_file():
            seen.add(normalized_rel)
            selected.append(normalized_rel)
    if selected:
        return tuple(selected)
    return CODER_CONTEXT_FILES


def _load_repo_context(relative_paths: tuple[str, ...]) -> str:
    """Pre-load small reference docs to minimize redundant tool-call round trips."""
    sections: list[str] = []
    for rel in relative_paths:
        path = REPO_ROOT / rel
        if path.is_file():
            content = path.read_text(encoding="utf-8").strip()
            sections.append(f"--- {rel} ---\n{content}")
    return "\n\n".join(sections)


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


def _is_rate_limit_error(exc: BaseException) -> bool:
    """Detect Gemini API rate-limit / temporary unavailability errors eligible for backoff retry."""
    message = f"{type(exc).__name__}: {exc}".lower()
    markers = (
        "429",
        "resource_exhausted",
        "rate limit",
        "too many requests",
        "quota",
        "503",
        "unavailable",
        "high demand",
    )
    return any(marker in message for marker in markers)


async def _run_adk_agent_once(
    agent: Any,
    prompt: str,
    initial_state: dict[str, Any] | None = None,
) -> str:
    app_name = "campusflow_factory"
    user_id = "factory_orchestrator"
    runner = InMemoryRunner(agent=agent, app_name=app_name)
    session = await runner.session_service.create_session(
        app_name=app_name,
        user_id=user_id,
        state=dict(initial_state or {}),
    )
    message = types.Content(role="user", parts=[types.Part.from_text(text=prompt)])

    chunks: list[str] = []
    final_chunks: list[str] = []
    async for event in runner.run_async(
        user_id=user_id,
        session_id=session.id,
        new_message=message,
    ):
        if not (event.content and event.content.parts):
            continue
        has_function_call = any(
            getattr(part, "function_call", None) is not None for part in event.content.parts
        )
        event_texts = [
            part.text
            for part in event.content.parts
            if getattr(part, "text", None) and not getattr(part, "thought", False)
        ]
        if not event_texts:
            continue
        if not has_function_call:
            chunks.extend(event_texts)
        is_final = getattr(event, "is_final_response", None)
        if callable(is_final) and is_final():
            final_chunks = event_texts

    if final_chunks:
        return "\n".join(final_chunks).strip()

    updated = await runner.session_service.get_session(
        app_name=app_name,
        user_id=user_id,
        session_id=session.id,
    )
    output_key = getattr(agent, "output_key", None)
    if updated and output_key and updated.state.get(output_key):
        return str(updated.state[output_key]).strip()
    return "\n".join(chunks).strip()


def _get_min_request_interval_sec() -> float:
    raw = os.getenv("GEMINI_MIN_REQUEST_INTERVAL_SEC")
    if raw is not None and raw.strip() != "":
        return max(0.0, float(raw))
    if os.getenv("PYTEST_CURRENT_TEST"):
        return 0.0
    return 5.0


async def _pace_before_request(
    min_interval: float,
    *,
    state_path: Path | None = None,
) -> float:
    """Space outbound Gemini requests across process runs using rate_limit_state.json."""
    if min_interval <= 0.0:
        return 0.0
    path = state_path or RATE_LIMIT_STATE_PATH
    waited = 0.0
    now = time.time()
    if path.is_file():
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            last_ts = float(payload.get("last_request_ts", 0.0))
            remaining = min_interval - (now - last_ts)
            if remaining > 0.0:
                await asyncio.sleep(remaining)
                waited = remaining
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            pass

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"last_request_ts": time.time()}, indent=2),
        encoding="utf-8",
    )
    return waited


def _extract_retry_delay(exc: BaseException, fallback: float) -> float:
    """Honor Gemini API retryDelay hint (e.g. 'retryDelay': '35s') plus small jitter."""
    if fallback == 0.0:
        return 0.0
    jitter = random.uniform(0.1, 0.5)
    text = str(exc)
    match = re.search(r"retry\s+in\s+(\d+(?:\.\d+)?)s", text, re.IGNORECASE) or re.search(
        r"retryDelay['\"]?\s*:\s*['\"]?(\d+(?:\.\d+)?)s", text, re.IGNORECASE
    )
    if match:
        return min(65.0, float(match.group(1)) + 1.0 + jitter)
    return fallback + jitter


async def run_adk_agent(
    agent: Any,
    prompt: str,
    initial_state: dict[str, Any] | None = None,
    *,
    change_id: str | None = None,
    runs_dir: Path | None = None,
    stage: str | None = None,
    resume_command: str | None = None,
) -> str:
    """Run a single Google ADK LlmAgent in an isolated session with pacing & 429 backoff."""
    max_attempts = max(1, int(os.getenv("GEMINI_RETRY_ATTEMPTS", "3")))
    base_delay = max(0.0, float(os.getenv("GEMINI_RETRY_BASE_DELAY", "2.0")))
    min_interval = _get_min_request_interval_sec()

    ctx = _ACTIVE_RUN_CONTEXT.get() or {}
    effective_change_id = change_id or ctx.get("change_id")
    effective_runs_dir = runs_dir or ctx.get("runs_dir") or RUNS_DIR
    effective_stage = stage or ctx.get("stage") or getattr(agent, "name", "adk_agent")
    effective_resume_cmd = (
        resume_command
        or ctx.get("resume_command")
        or (
            f"uv run python scripts/run_factory.py {effective_change_id}"
            if effective_change_id
            else "uv run python scripts/run_factory.py <CR-ID>"
        )
    )

    def _has_state_file() -> bool:
        if not effective_change_id:
            return False
        try:
            run_dir = get_run_dir(effective_change_id, runs_dir=effective_runs_dir)
        except ValueError:
            return False
        return (run_dir / "factory-state.json").is_file()

    adk_workflow_logger = logging.getLogger("google_adk.google.adk.workflow")
    prev_adk_log_level = adk_workflow_logger.level
    adk_workflow_logger.setLevel(logging.CRITICAL)

    retries_done = 0
    last_exc: Exception | None = None
    try:
        for attempt in range(max_attempts):
            await _pace_before_request(min_interval)
            try:
                result = await _run_adk_agent_once(agent, prompt, initial_state)
                if retries_done > 0:
                    print(
                        f"[RECOVERED] {effective_stage} succeeded after "
                        f"{retries_done} backoff retry(ies).",
                        file=sys.stderr,
                        flush=True,
                    )
                    if _has_state_file():
                        record_runtime_event(
                            effective_change_id,
                            event_type="RATE_LIMIT_RETRY_RECOVERED",
                            stage=effective_stage,
                            actor="orchestrator",
                            note=f"Recovered after {retries_done} Gemini 429 retry(ies).",
                            rate_limit_retries_delta=retries_done,
                            runs_dir=effective_runs_dir,
                        )
                return result
            except Exception as exc:
                if not _is_rate_limit_error(exc):
                    raise
                last_exc = exc
                if attempt + 1 >= max_attempts:
                    checkpoint = {
                        "stage": effective_stage,
                        "reason": "RATE_LIMIT_429",
                        "resume_command": effective_resume_cmd,
                        "attempts": max_attempts,
                        "recorded_at": datetime.now(timezone.utc).isoformat(),
                    }
                    if _has_state_file():
                        record_runtime_event(
                            effective_change_id,
                            event_type="RATE_LIMIT_429",
                            stage=effective_stage,
                            actor="orchestrator",
                            note=(
                                f"Gemini API 429 exhausted after {max_attempts} attempt(s). "
                                f"Resume with: {effective_resume_cmd}"
                            ),
                            rate_limit_retries_delta=retries_done,
                            checkpoint=checkpoint,
                            runs_dir=effective_runs_dir,
                        )
                    state_line = (
                        f"State preserved safely in runs/{effective_change_id}/factory-state.json."
                        if effective_change_id
                        else "State preserved safely."
                    )
                    raise RateLimitExhaustedError(
                        f"[CHECKPOINT SAVED] Gemini API 429/503 exhausted during {effective_stage} "
                        f"after {max_attempts} attempt(s).\n"
                        f"{state_line}\n"
                        f"Resume with: {effective_resume_cmd}"
                    ) from exc
                retries_done += 1
                delay = _extract_retry_delay(exc, base_delay * (2**attempt))
                print(
                    f"[BACKOFF] Gemini API 429/503 during {effective_stage} "
                    f"(attempt {attempt + 1}/{max_attempts}). Retrying in {delay:.1f}s...",
                    file=sys.stderr,
                    flush=True,
                )
                await asyncio.sleep(delay)
    finally:
        adk_workflow_logger.setLevel(prev_adk_log_level)

    raise RateLimitExhaustedError(
        f"[CHECKPOINT SAVED] Agent execution failed after retries.\n"
        f"Resume with: {effective_resume_cmd}"
    ) from last_exc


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


async def run_coder(
    change_id: str,
    *,
    runs_dir: Path = RUNS_DIR,
    agent_runner: AgentRunnerFn = run_adk_agent,
) -> dict[str, Any]:
    """Run CoderAgent strictly after verifying Human Plan Gate approval."""
    normalized = change_id.strip().upper()
    decision = require_plan_approved(normalized, runs_dir=runs_dir)

    run_dir = runs_dir / normalized
    plan_path = run_dir / "02-plan.md"
    cr_path = run_dir / "00-change-request.md"
    if not plan_path.is_file():
        raise FileNotFoundError(f"Approved plan not found: {plan_path}")

    cr_text = cr_path.read_text(encoding="utf-8")
    plan_text = plan_path.read_text(encoding="utf-8")

    current_state = load_state(normalized, runs_dir=runs_dir)
    verification_path = run_dir / "05-verification.txt"
    is_verification_recovery = (
        current_state.get("status") == "VERIFICATION_FAILED" and verification_path.is_file()
    )

    recovery_section = ""
    extra_updates: dict[str, Any] | None = None
    transition_note = "Starting CoderAgent implementation."
    if is_verification_recovery:
        next_iteration = int(current_state.get("iterations", 0) or 0) + 1
        extra_updates = {"iterations": next_iteration}
        transition_note = (
            f"Retrying CoderAgent after VERIFICATION_FAILED (iteration {next_iteration})."
        )
        verif_text = verification_path.read_text(encoding="utf-8").strip()
        if len(verif_text) > MAX_VERIFICATION_CHARS_FOR_CODER:
            verif_text = verif_text[:MAX_VERIFICATION_CHARS_FOR_CODER] + "\n...[TRUNCATED]..."
        recovery_section = (
            f"\n\nPrevious Deterministic Verification Failure (05-verification.txt):\n"
            f"Fix the failing checks below without weakening tests or altering requirements.\n"
            f"{verif_text}"
        )

    transition_state(
        normalized,
        "IMPLEMENTING",
        extra_updates=extra_updates,
        actor="CoderAgent",
        note=transition_note,
        runs_dir=runs_dir,
    )

    selected_context_files = select_coder_context_files(plan_text + "\n" + recovery_section)
    coder_context = _load_repo_context(selected_context_files)
    coder_prompt = (
        f"Implement the human-approved plan for {normalized}. "
        f"Use bounded tools only under campusflow/ and tests/product/. "
        f"Never modify docs/REQUIREMENTS.md or docs/SPEC.md and never weaken tests. "
        f"Never create temporary, placeholder, stub, or notes files outside the approved plan. "
        f"The selected product and test files are already provided below; do NOT call "
        f"`list_repo_files` or `read_repo_file` for files already shown here, "
        f"but if you need to edit a file under campusflow/ or tests/product/ that is NOT shown "
        f"below, read it first with `read_repo_file` before editing.\n\n"
        f"Human plan approval: {decision.get('decision')} by {decision.get('recorded_by')} "
        f"({decision.get('reason')})\n\n"
        f"Change Request:\n{cr_text}\n\n"
        f"Approved Plan:\n{plan_text}"
        f"{recovery_section}\n\n"
        f"Current Product & Test Files:\n{coder_context}"
    )
    with _run_context(
        change_id=normalized,
        runs_dir=runs_dir,
        stage="coder",
        resume_command=f"uv run python scripts/run_coder.py {normalized}",
    ):
        coder_report = await agent_runner(coder_agent, coder_prompt, None)
    coder_path = run_dir / "04-coder-report.md"
    coder_path.write_text(coder_report + "\n", encoding="utf-8")

    state = transition_state(normalized, "VERIFICATION_RUNNING", runs_dir=runs_dir)
    return {
        "change_id": normalized,
        "status": state["status"],
        "coder_report": str(coder_path),
        "plan_decision": decision,
    }


def default_console_gate_prompt(change_id: str, gate: str, artifact_rel: str) -> tuple[str, str]:
    """Prompt the human gate owner interactively in the terminal."""
    owner = GATE_OWNERS.get(gate, "Human Owner")
    print(f"\n=== HUMAN GATE: {gate.upper()} ({change_id}) ===")
    print(f"Owner   : {owner}")
    print(f"Review  : {artifact_rel}")
    decision = (
        input("Decision [APPROVED / MODIFIED / REJECTED / DEFERRED / PAUSE]: ").strip().upper()
    )
    if not decision or decision == "PAUSE":
        return "PAUSE", ""
    reason = input("Reason (required): ").strip()
    return decision, reason


async def run_factory(
    change_id: str,
    *,
    runs_dir: Path = RUNS_DIR,
    cr_dir: Path = CR_DIR,
    agent_runner: AgentRunnerFn = run_adk_agent,
    verifier: Callable[[], dict[str, Any]] | None = None,
    diff_provider: Callable[[], dict[str, Any]] | None = None,
    security_scanner: Callable[[], dict[str, Any]] | None = None,
    run_test_analyst: bool = True,
    run_security: bool = True,
    run_evidence_agent: bool | None = None,
    interactive: bool = False,
    prompt_fn: GatePromptFn = default_console_gate_prompt,
    max_steps: int = 10,
) -> dict[str, Any]:
    """Master pause/resume orchestrator driven by runs/<CR-ID>/factory-state.json."""
    from .evidence import run_evidence_packaging
    from .release import record_release_decision
    from .review import run_independent_review
    from .review_cycle import run_fix_cycle
    from .security import run_security_review
    from .tools import get_git_diff, run_baseline_verification, run_security_scans
    from .verification import run_verification

    active_verifier = verifier or run_baseline_verification
    active_diff_provider = diff_provider or get_git_diff
    active_security_scanner = security_scanner or run_security_scans
    active_run_evidence_agent = (
        run_test_analyst if run_evidence_agent is None else run_evidence_agent
    )

    normalized = change_id.strip().upper()
    run_dir = get_run_dir(normalized, runs_dir=runs_dir)
    if not (run_dir / "factory-state.json").is_file():
        init_run(normalized, runs_dir=runs_dir, cr_dir=cr_dir)

    executed_steps: list[str] = []

    for _ in range(max_steps):
        state = load_state(normalized, runs_dir=runs_dir)
        status = state.get("status", "INTAKE_PENDING")

        if status in TERMINAL_OR_BLOCKED_STATUSES:
            return {
                "change_id": normalized,
                "status": status,
                "paused": False,
                "executed_steps": executed_steps,
                "message": f"Factory stopped at status {status}.",
            }

        if status in PAUSE_GATE_MAP:
            gate, artifact = PAUSE_GATE_MAP[status]
            artifact_path = str(run_dir / artifact)
            next_action = (
                f"python scripts/record_review_decisions.py {normalized} --approve-clean "
                f'--reason "<reason>"'
                if gate == "review"
                else f'python scripts/approve_gate.py {normalized} {gate} APPROVED "<reason>"'
            )
            if not interactive:
                return {
                    "change_id": normalized,
                    "status": status,
                    "paused": True,
                    "waiting_gate": gate,
                    "gate_owner": GATE_OWNERS.get(gate, "Human Owner"),
                    "review_artifact": artifact_path,
                    "executed_steps": executed_steps,
                    "next_action": next_action,
                }

            decision, reason = prompt_fn(normalized, gate, artifact_path)
            if decision == "PAUSE":
                return {
                    "change_id": normalized,
                    "status": status,
                    "paused": True,
                    "waiting_gate": gate,
                    "gate_owner": GATE_OWNERS.get(gate, "Human Owner"),
                    "review_artifact": artifact_path,
                    "executed_steps": executed_steps,
                    "next_action": next_action,
                }

            if gate == "release":
                record_release_decision(
                    normalized,
                    decision,
                    reason,
                    runs_dir=runs_dir,
                )
            else:
                record_gate_decision(
                    normalized,
                    gate,
                    decision,
                    reason,
                    runs_dir=runs_dir,
                )
            executed_steps.append(f"human_gate:{gate}:{decision}")
            continue

        if status == "INTAKE_PENDING":
            await run_planning(
                normalized,
                runs_dir=runs_dir,
                cr_dir=cr_dir,
                agent_runner=agent_runner,
            )
            executed_steps.append("planning")
            continue

        if status == "PLANNING":
            if (run_dir / "01-intake-report.md").is_file():
                await run_planner(
                    normalized,
                    runs_dir=runs_dir,
                    agent_runner=agent_runner,
                )
                executed_steps.append("planner")
            else:
                await run_planning(
                    normalized,
                    runs_dir=runs_dir,
                    cr_dir=cr_dir,
                    agent_runner=agent_runner,
                )
                executed_steps.append("planning")
            continue

        if status == "IMPLEMENTING":
            await run_coder(
                normalized,
                runs_dir=runs_dir,
                agent_runner=agent_runner,
            )
            executed_steps.append("coder")
            continue

        if status == "VERIFICATION_RUNNING":
            await run_verification(
                normalized,
                runs_dir=runs_dir,
                verifier=active_verifier,
                agent_runner=agent_runner,
                diff_provider=active_diff_provider,
                run_test_analyst=run_test_analyst,
            )
            executed_steps.append("verification")
            continue

        if status == "INDEPENDENT_REVIEW":
            await run_independent_review(
                normalized,
                runs_dir=runs_dir,
                agent_runner=agent_runner,
                diff_provider=active_diff_provider,
                transition_to_human_review=not run_security,
            )
            executed_steps.append("independent_review")
            if run_security:
                await run_security_review(
                    normalized,
                    runs_dir=runs_dir,
                    agent_runner=agent_runner,
                    diff_provider=active_diff_provider,
                    scanner_runner=active_security_scanner,
                    run_security_agent=run_test_analyst,
                    transition_to_human_review=True,
                )
                executed_steps.append("security_review")
            continue

        if status == "FIX_IN_PROGRESS":
            await run_fix_cycle(
                normalized,
                runs_dir=runs_dir,
                agent_runner=agent_runner,
                verifier=active_verifier,
                diff_provider=active_diff_provider,
                security_scanner=active_security_scanner if run_security else None,
            )
            executed_steps.append("fix_cycle")
            continue

        if status == "EVIDENCE_PACKAGING":
            evidence_result = await run_evidence_packaging(
                normalized,
                runs_dir=runs_dir,
                agent_runner=agent_runner,
                diff_provider=active_diff_provider,
                run_evidence_agent=active_run_evidence_agent,
                transition_to_release_gate=True,
            )
            executed_steps.append("evidence_packaging")
            if not evidence_result["ok"]:
                return {
                    "change_id": normalized,
                    "status": evidence_result["status"],
                    "paused": True,
                    "executed_steps": executed_steps,
                    "release_readiness": evidence_result["release_readiness"],
                    "blocking_reasons": evidence_result["blocking_reasons"],
                    "message": (
                        "Evidence packaging completed with NOT_READY; "
                        "Release Gate remains blocked."
                    ),
                }
            continue

        return {
            "change_id": normalized,
            "status": status,
            "paused": True,
            "executed_steps": executed_steps,
            "message": f"Stage {status!r} reached; awaiting downstream handler.",
        }

    final_state = load_state(normalized, runs_dir=runs_dir)
    return {
        "change_id": normalized,
        "status": final_state.get("status"),
        "paused": True,
        "executed_steps": executed_steps,
        "message": f"Stopped after reaching max_steps={max_steps}.",
    }
