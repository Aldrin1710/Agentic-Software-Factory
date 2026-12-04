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

from .state import (
    REPO_ROOT,
    RUNS_DIR,
    get_run_dir,
    record_runtime_event,
)

AgentRunnerFn = Callable[[Any, str, dict[str, Any] | None], Awaitable[str]]
GatePromptFn = Callable[[str, str, str], tuple[str, str]]

RATE_LIMIT_STATE_PATH = REPO_ROOT / "factory_app" / ".adk" / "rate_limit_state.json"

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


def _load_repo_context(relative_paths: tuple[str, ...]) -> str:
    """Pre-load small reference docs to minimize redundant tool-call round trips."""
    sections: list[str] = []
    for rel in relative_paths:
        path = REPO_ROOT / rel
        if path.is_file():
            content = path.read_text(encoding="utf-8").strip()
            sections.append(f"--- {rel} ---\n{content}")
    return "\n\n".join(sections)


def _snapshot_product_trees(repo_root: Path | None = None) -> dict[Path, bytes]:
    """Capture an in-memory snapshot of campusflow/ and tests/product/ files."""
    root = repo_root or REPO_ROOT
    snapshot: dict[Path, bytes] = {}
    for rel_dir in ("campusflow", "tests/product"):
        base = root / rel_dir
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if not path.is_file():
                continue
            if "__pycache__" in path.parts or path.suffix == ".pyc":
                continue
            snapshot[path] = path.read_bytes()
    return snapshot


def _restore_product_trees(
    snapshot: dict[Path, bytes], *, repo_root: Path | None = None
) -> None:
    """Restore campusflow/ and tests/product/ to a prior snapshot, removing new files."""
    root = repo_root or REPO_ROOT
    for rel_dir in ("campusflow", "tests/product"):
        base = root / rel_dir
        if not base.is_dir():
            continue
        for path in list(base.rglob("*")):
            if not path.is_file():
                continue
            if "__pycache__" in path.parts or path.suffix == ".pyc":
                continue
            if path not in snapshot:
                path.unlink(missing_ok=True)
    for path, content in snapshot.items():
        if not path.exists() or path.read_bytes() != content:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)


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
            f"uv run python scripts/show_run.py {effective_change_id}"
            if effective_change_id
            else "uv run python scripts/show_run.py <CR-ID>"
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

    should_snapshot = (
        getattr(agent, "name", "") == "CoderAgent" or effective_stage in {"coder", "fix"}
    )

    retries_done = 0
    last_exc: Exception | None = None
    try:
        for attempt in range(max_attempts):
            await _pace_before_request(min_interval)
            snapshot = _snapshot_product_trees() if should_snapshot else None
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
                if snapshot is not None:
                    _restore_product_trees(snapshot)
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


# Lazy re-exports of extracted stage runners & helpers (PEP 562) to preserve
# backward compatibility without circular imports regardless of import order.
_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "CODER_CONTEXT_FILES": ("coder", "CODER_CONTEXT_FILES"),
    "MAX_VERIFICATION_CHARS_FOR_CODER": ("coder", "MAX_VERIFICATION_CHARS_FOR_CODER"),
    "_ensure_coder_report_sections": ("coder", "_ensure_coder_report_sections"),
    "run_coder": ("coder", "run_coder"),
    "select_coder_context_files": ("coder", "select_coder_context_files"),
    "INTAKE_CONTEXT_DOCS": ("intake", "INTAKE_CONTEXT_DOCS"),
    "parse_intake_recommendation": ("intake", "parse_intake_recommendation"),
    "run_intake": ("intake", "run_intake"),
    "PLANNER_CONTEXT_DOCS": ("planner", "PLANNER_CONTEXT_DOCS"),
    "run_planner": ("planner", "run_planner"),
    "run_planning": ("planner", "run_planning"),
}


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    module = __import__(f"{__package__}.{module_name}", fromlist=[attr_name])
    value = getattr(module, attr_name)
    globals()[name] = value
    return value
