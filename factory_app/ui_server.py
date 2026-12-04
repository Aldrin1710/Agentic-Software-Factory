from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .evidence import run_evidence_packaging
from .gates import GATE_OWNERS, GateBlockedError, record_gate_decision
from .orchestrator import (
    AgentRunnerFn,
    RateLimitExhaustedError,
    run_adk_agent,
    run_coder,
    run_intake,
    run_planner,
)
from .release import evaluate_release_readiness, record_release_decision
from .review import run_independent_review
from .review_cycle import (
    DEFAULT_MAX_FIX_ITERATIONS,
    parse_review_findings,
    record_human_review_decisions,
    run_fix_cycle,
)
from .security import run_security_review
from .state import (
    CR_DIR,
    REPO_ROOT,
    RUNS_DIR,
    _ensure_state_tracking,
    default_metrics,
    find_change_request,
    get_run_dir,
    load_state,
)
from .tools import (
    VALID_CHANGE_ID_RE,
    get_git_diff,
    run_baseline_verification,
    run_security_scans,
)
from .verification import run_verification

UI_STATIC_DIR = Path(__file__).resolve().parent / "ui"
VALID_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
ALLOWED_ARTIFACT_EXTENSIONS = {".md", ".json", ".txt"}
DIRECT_HUMAN_GATES = {"requirements", "plan"}

HUMAN_ROLE_DIRECTORY: dict[str, dict[str, str]] = {
    "requirements": {
        "gate": "requirements",
        "role": GATE_OWNERS["requirements"],
        "member": "Giuseph Alexis Chan Torres",
        "responsibility": (
            "Validates functional scope against docs/REQUIREMENTS.md and resolves "
            "ambiguous Change Requests."
        ),
    },
    "plan": {
        "gate": "plan",
        "role": GATE_OWNERS["plan"],
        "member": "Aldrin Enrique Novelo Góngora",
        "responsibility": (
            "Reviews 02-plan.md for architecture compliance (API -> Service -> Repository) "
            "before CoderAgent runs."
        ),
    },
    "review": {
        "gate": "review",
        "role": GATE_OWNERS["review"],
        "member": "Erick Ricardo Vega Nolasco",
        "responsibility": (
            "Triages findings from ReviewerAgent and SecurityAgent "
            "(accept MUST FIX, modify, defer, or reject)."
        ),
    },
    "release": {
        "gate": "release",
        "role": GATE_OWNERS["release"],
        "member": "Aldrin Enrique Novelo Góngora (rotates with Giuseph & Erick)",
        "responsibility": (
            "Audits traceability.md and factory-run.json and records the final release "
            "decision (READY_FOR_HUMAN_MERGE)."
        ),
    },
}


class StartRunRequest(BaseModel):
    change_id: str = Field(..., min_length=4, max_length=32)


class CreateChangeRequestPayload(BaseModel):
    change_id: str = Field(..., min_length=4, max_length=32)
    slug: str = Field(..., min_length=2, max_length=64)
    content: str = Field(..., min_length=10, max_length=40_000)
    start_run: bool = True


class DeterministicOptionPayload(BaseModel):
    deterministic_only: bool = False


class ReviewRunPayload(BaseModel):
    is_rereview: bool = False


class GateDecisionPayload(BaseModel):
    decision: str
    reason: str
    recorded_by: str | None = None


class FindingDecisionItemPayload(BaseModel):
    finding_id: str
    severity: str
    decision: str
    summary: str
    reason: str
    source: str = "reviewer"


class ReviewDecisionsPayload(BaseModel):
    approve_clean: bool = False
    reason: str
    recorded_by: str | None = None
    findings: list[FindingDecisionItemPayload] = Field(default_factory=list)


class FixCyclePayload(BaseModel):
    rerun_security: bool = False
    max_iterations: int = Field(default=DEFAULT_MAX_FIX_ITERATIONS, ge=1, le=10)


class ReleaseDecisionPayload(BaseModel):
    decision: str
    reason: str
    recorded_by: str | None = None


def _normalize_change_id(raw: str) -> str:
    cleaned = str(raw or "").strip().upper()
    if not VALID_CHANGE_ID_RE.fullmatch(cleaned):
        raise ValueError(
            f"Invalid change_id {raw!r}; expected strict CR-<ID> format (e.g. 'CR-001')."
        )
    return cleaned


def _extract_markdown_title(text: str, fallback: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            heading = stripped.lstrip("#").strip()
            if heading:
                return heading
    return fallback


def _classify_artifact_kind(filename: str) -> str:
    suffix = Path(filename).suffix.lower()
    if suffix == ".md":
        return "markdown"
    if suffix == ".json":
        return "json"
    return "text"


def _run_readonly_git(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    """Execute strictly read-only git inspection commands (never merge, push, or commit)."""
    allowed_subcommands = {"branch", "diff", "status"}
    if not args or args[0] not in allowed_subcommands:
        raise ValueError(f"Disallowed git subcommand: {args[:1]}")
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )


def _get_git_branch(repo_root: Path) -> str:
    try:
        proc = _run_readonly_git(["branch", "--show-current"], cwd=repo_root)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    if proc.returncode != 0:
        return "unknown"
    return proc.stdout.strip() or "HEAD (detached)"


def _get_git_diff_stat(repo_root: Path) -> dict[str, Any]:
    branch = _get_git_branch(repo_root)
    stat_text = ""
    status_text = ""
    try:
        stat_proc = _run_readonly_git(["diff", "HEAD", "--stat"], cwd=repo_root)
        if stat_proc.returncode != 0:
            stat_proc = _run_readonly_git(["diff", "--stat"], cwd=repo_root)
        stat_text = (stat_proc.stdout or "").strip()
        status_proc = _run_readonly_git(["status", "--short"], cwd=repo_root)
        status_text = (status_proc.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return {
        "branch": branch,
        "stat": stat_text,
        "status_short": status_text,
        "has_changes": bool(stat_text or status_text),
    }


def _filter_security_text_for_triage(report_text: str) -> str:
    """Extract only SecurityAgent narrative lines and avoid summary metadata/tables."""
    marker = "## Independent SecurityAgent Review"
    idx = report_text.find(marker)
    section = report_text[idx + len(marker) :] if idx != -1 else report_text
    cleaned_lines: list[str] = []
    for line in section.splitlines():
        stripped = line.strip()
        if not stripped:
            cleaned_lines.append("")
            continue
        if stripped.startswith("|"):
            continue
        if stripped.startswith(("Aggregate severity counts:", "Parsed SecurityAgent findings:")):
            continue
        if stripped.startswith("- **Deterministic ") or stripped.startswith("- **Overall "):
            continue
        cleaned_lines.append(line)
    return "\n".join(cleaned_lines)


def _filter_review_text_for_triage(report_text: str) -> str:
    """Skip Markdown summary tables so bullet findings are not duplicated."""
    return "\n".join(
        line for line in report_text.splitlines() if not line.lstrip().startswith("|")
    )


def _extract_candidate_findings(run_dir: Path) -> list[dict[str, str]]:
    """Collect candidate findings from 06-review-report.md and 07-security-report.md."""
    candidates: list[dict[str, str]] = []
    review_path = run_dir / "06-review-report.md"
    if review_path.is_file():
        review_text = _filter_review_text_for_triage(review_path.read_text(encoding="utf-8"))
        candidates.extend(parse_review_findings(review_text, default_source="reviewer"))

    security_path = run_dir / "07-security-report.md"
    if security_path.is_file():
        sec_text = _filter_security_text_for_triage(security_path.read_text(encoding="utf-8"))
        candidates.extend(parse_review_findings(sec_text, default_source="security"))

    return candidates


def _list_run_artifacts(run_dir: Path) -> list[dict[str, Any]]:
    if not run_dir.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for entry in sorted(run_dir.iterdir(), key=lambda p: p.name):
        if entry.name.startswith(".") or entry.is_symlink() or not entry.is_file():
            continue
        if entry.suffix.lower() not in ALLOWED_ARTIFACT_EXTENSIONS:
            continue
        stat = entry.stat()
        items.append(
            {
                "name": entry.name,
                "size_bytes": stat.st_size,
                "modified_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
                "kind": _classify_artifact_kind(entry.name),
            }
        )
    return items


def _resolve_safe_artifact_path(runs_dir: Path, change_id: str, filename: str) -> Path:
    """Resolve an artifact strictly inside runs/<CR-ID>/ with path-traversal protection."""
    normalized_id = _normalize_change_id(change_id)
    raw_name = str(filename or "").strip()
    if (
        not raw_name
        or raw_name.startswith(".")
        or "/" in raw_name
        or "\\" in raw_name
        or ".." in raw_name
        or "\x00" in raw_name
    ):
        raise ValueError(f"Invalid artifact filename: {filename!r}")

    if Path(raw_name).suffix.lower() not in ALLOWED_ARTIFACT_EXTENSIONS:
        raise ValueError(f"Unsupported artifact extension for {filename!r}")

    runs_root = runs_dir.resolve()
    run_dir = (runs_root / normalized_id).resolve()
    if run_dir.parent != runs_root:
        raise ValueError("change_id escapes runs directory")
    if not run_dir.is_dir():
        raise FileNotFoundError(f"Run directory not found for {normalized_id}")

    candidate = run_dir / raw_name
    if candidate.is_symlink():
        raise ValueError("Symlink artifacts are not allowed")
    resolved = candidate.resolve()
    if resolved.parent != run_dir:
        raise ValueError("Artifact path escapes run directory")
    if not resolved.is_file():
        raise FileNotFoundError(f"Artifact {raw_name!r} not found in {normalized_id}")
    return resolved


def _assert_not_terminal_merge_state(state: dict[str, Any]) -> None:
    if state.get("status") == "READY_FOR_HUMAN_MERGE":
        raise GateBlockedError(
            f"Run {state.get('change_id')} has already reached READY_FOR_HUMAN_MERGE. "
            f"Automated steps are finished; final merge is exclusively human."
        )


def _start_new_run(change_id: str, *, runs_dir: Path, cr_dir: Path) -> dict[str, Any]:
    """Initialize runs/<CR-ID>/ matching scripts/start_run.py without overwriting existing runs."""
    normalized = _normalize_change_id(change_id)
    source = find_change_request(normalized, cr_dir=cr_dir)
    run_dir = get_run_dir(normalized, runs_dir=runs_dir)
    if run_dir.exists():
        raise GateBlockedError(f"Run already exists for {normalized}: {run_dir.name}")

    run_dir.mkdir(parents=True, exist_ok=False)
    shutil.copy2(source, run_dir / "00-change-request.md")
    state = {
        "change_id": normalized,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "status": "INTAKE_PENDING",
        "human_gates": {
            "requirements": "PENDING",
            "plan": "PENDING",
            "review": "PENDING",
            "release": "PENDING",
        },
        "verification": "NOT_RUN",
        "review": "NOT_RUN",
        "security": "NOT_RUN",
        "iterations": 0,
        "history": [],
        "metrics": default_metrics(),
    }
    (run_dir / "factory-state.json").write_text(json.dumps(state, indent=2), encoding="utf-8")
    return state


def create_ui_app(
    *,
    repo_root: Path = REPO_ROOT,
    runs_dir: Path | None = None,
    cr_dir: Path | None = None,
    static_dir: Path = UI_STATIC_DIR,
    agent_runner: AgentRunnerFn | None = None,
    verifier: Callable[[], dict[str, Any]] | None = None,
    scanner_runner: Callable[[], dict[str, Any]] | None = None,
    diff_provider: Callable[[], dict[str, Any]] | None = None,
) -> FastAPI:
    """Create the local Agentic Software Factory Control Panel FastAPI application."""
    effective_runs_dir = (runs_dir or RUNS_DIR).resolve()
    effective_cr_dir = (cr_dir or CR_DIR).resolve()
    effective_repo_root = repo_root.resolve()
    effective_agent_runner = agent_runner or run_adk_agent
    effective_verifier = verifier or run_baseline_verification
    effective_scanner = scanner_runner or run_security_scans
    effective_diff_provider = diff_provider or get_git_diff

    app = FastAPI(
        title="Agentic Software Factory Control Panel",
        version="0.1.0",
        docs_url="/api/docs",
        redoc_url=None,
    )

    run_locks: dict[str, asyncio.Lock] = {}

    def _get_lock(change_id: str) -> asyncio.Lock:
        normalized = _normalize_change_id(change_id)
        lock = run_locks.get(normalized)
        if lock is None:
            lock = asyncio.Lock()
            run_locks[normalized] = lock
        return lock

    def _safe_load_state_or_none(change_id: str) -> dict[str, Any] | None:
        try:
            normalized = _normalize_change_id(change_id)
            state = load_state(normalized, runs_dir=effective_runs_dir)
            _ensure_state_tracking(state)
            return state
        except (FileNotFoundError, ValueError, json.JSONDecodeError):
            return None

    def _require_run_state(change_id: str) -> tuple[str, Path, dict[str, Any]]:
        try:
            normalized = _normalize_change_id(change_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            state = load_state(normalized, runs_dir=effective_runs_dir)
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=404,
                detail=f"Run not found for {normalized}.",
            ) from exc
        _ensure_state_tracking(state)
        run_dir = get_run_dir(normalized, runs_dir=effective_runs_dir)
        return normalized, run_dir, state

    @app.exception_handler(GateBlockedError)
    async def _handle_gate_blocked(_request: Any, exc: GateBlockedError) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={
                "error_code": "GATE_BLOCKED",
                "detail": str(exc),
                "resumable": True,
            },
        )

    @app.exception_handler(RateLimitExhaustedError)
    async def _handle_rate_limit(_request: Any, exc: RateLimitExhaustedError) -> JSONResponse:
        return JSONResponse(
            status_code=429,
            content={
                "error_code": "RATE_LIMIT_EXHAUSTED",
                "detail": str(exc),
                "resumable": True,
            },
        )

    if static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="ui_static")

    @app.get("/", include_in_schema=False)
    async def serve_index() -> FileResponse:
        index_path = static_dir / "index.html"
        if not index_path.is_file():
            raise HTTPException(status_code=404, detail="Control Panel UI assets not found.")
        return FileResponse(index_path, media_type="text/html")

    @app.get("/api/context")
    async def get_context() -> dict[str, Any]:
        crs: list[dict[str, Any]] = []
        if effective_cr_dir.is_dir():
            for path in sorted(effective_cr_dir.glob("CR-*.md")):
                if not path.is_file() or path.is_symlink():
                    continue
                match = re.match(r"^(CR-[A-Z0-9]+)-(.+)\.md$", path.name, re.IGNORECASE)
                if not match:
                    continue
                cid = match.group(1).upper()
                text = path.read_text(encoding="utf-8")
                title = _extract_markdown_title(text, path.stem)
                has_run = (effective_runs_dir / cid / "factory-state.json").is_file()
                crs.append(
                    {
                        "change_id": cid,
                        "filename": path.name,
                        "slug": match.group(2),
                        "title": title,
                        "has_run": has_run,
                    }
                )
        return {
            "roles": HUMAN_ROLE_DIRECTORY,
            "git": _get_git_diff_stat(effective_repo_root),
            "change_requests": crs,
        }

    @app.get("/api/git/diff")
    async def get_git_diff_view() -> dict[str, Any]:
        stat_info = _get_git_diff_stat(effective_repo_root)
        diff_result = effective_diff_provider()
        return {
            **stat_info,
            "diff": diff_result.get("diff", "") if isinstance(diff_result, dict) else "",
            "truncated": bool(diff_result.get("truncated", False))
            if isinstance(diff_result, dict)
            else False,
        }

    @app.get("/api/runs")
    async def list_runs() -> dict[str, Any]:
        runs: list[dict[str, Any]] = []
        if effective_runs_dir.is_dir():
            for entry in sorted(effective_runs_dir.iterdir(), key=lambda p: p.name):
                if not entry.is_dir() or entry.name.startswith(".") or entry.is_symlink():
                    continue
                state_path = entry / "factory-state.json"
                if not state_path.is_file():
                    continue
                try:
                    state = json.loads(state_path.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    continue
                if not isinstance(state, dict):
                    continue
                _ensure_state_tracking(state)
                cid = str(state.get("change_id") or entry.name).upper()
                cr_file = entry / "00-change-request.md"
                title = cid
                if cr_file.is_file():
                    title = _extract_markdown_title(cr_file.read_text(encoding="utf-8"), cid)
                lock = run_locks.get(cid)
                runs.append(
                    {
                        "change_id": cid,
                        "title": title,
                        "status": state.get("status", "UNKNOWN"),
                        "created_at": state.get("created_at"),
                        "updated_at": state.get("updated_at"),
                        "human_gates": state.get("human_gates", {}),
                        "verification": state.get("verification", "NOT_RUN"),
                        "review": state.get("review", "NOT_RUN"),
                        "security": state.get("security", "NOT_RUN"),
                        "iterations": state.get("iterations", 0),
                        "metrics": state.get("metrics", default_metrics()),
                        "checkpoint": state.get("checkpoint"),
                        "busy": bool(lock and lock.locked()),
                    }
                )
        return {"runs": runs}

    @app.post("/api/runs", status_code=201)
    async def start_run_endpoint(payload: StartRunRequest) -> dict[str, Any]:
        try:
            normalized = _normalize_change_id(payload.change_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        lock = _get_lock(normalized)
        if lock.locked():
            raise GateBlockedError(f"Run {normalized} already has an operation in progress.")

        async with lock:
            try:
                state = _start_new_run(
                    normalized,
                    runs_dir=effective_runs_dir,
                    cr_dir=effective_cr_dir,
                )
            except FileNotFoundError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"change_id": normalized, "state": state}

    @app.post("/api/change-requests", status_code=201)
    async def create_change_request_endpoint(
        payload: CreateChangeRequestPayload,
    ) -> dict[str, Any]:
        try:
            normalized = _normalize_change_id(payload.change_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if normalized.count("-") != 1:
            raise HTTPException(
                status_code=400,
                detail="change_id must use standard CR-XXX format (e.g. 'CR-006').",
            )

        cleaned_slug = payload.slug.strip().lower()
        if not VALID_SLUG_RE.fullmatch(cleaned_slug):
            raise HTTPException(
                status_code=400,
                detail="Invalid slug; use lowercase letters, digits, and hyphens only.",
            )

        cleaned_content = payload.content.strip()
        if not cleaned_content:
            raise HTTPException(status_code=400, detail="Change Request content cannot be empty.")

        effective_cr_dir.mkdir(parents=True, exist_ok=True)
        existing_matches = list(effective_cr_dir.glob(f"{normalized}-*.md"))
        if existing_matches:
            raise GateBlockedError(
                f"Change Request for {normalized} already exists: {existing_matches[0].name}"
            )

        cr_filename = f"{normalized}-{cleaned_slug}.md"
        cr_path = (effective_cr_dir / cr_filename).resolve()
        if cr_path.parent != effective_cr_dir:
            raise HTTPException(status_code=400, detail="Invalid Change Request destination path.")

        cr_path.write_text(cleaned_content + "\n", encoding="utf-8")

        state: dict[str, Any] | None = None
        if payload.start_run:
            lock = _get_lock(normalized)
            if lock.locked():
                raise GateBlockedError(f"Run {normalized} already has an operation in progress.")
            async with lock:
                state = _start_new_run(
                    normalized,
                    runs_dir=effective_runs_dir,
                    cr_dir=effective_cr_dir,
                )

        return {
            "change_id": normalized,
            "filename": cr_filename,
            "run_started": payload.start_run,
            "state": state,
        }

    @app.get("/api/runs/{change_id}")
    async def get_run_detail(change_id: str) -> dict[str, Any]:
        normalized, run_dir, state = _require_run_state(change_id)
        lock = run_locks.get(normalized)
        artifacts = _list_run_artifacts(run_dir)
        detected_findings = _extract_candidate_findings(run_dir)

        recorded_review_decisions: dict[str, Any] | None = None
        review_json_path = run_dir / "08-human-review-decisions.json"
        if review_json_path.is_file():
            try:
                recorded_review_decisions = json.loads(review_json_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                recorded_review_decisions = None

        readiness = evaluate_release_readiness(normalized, runs_dir=effective_runs_dir)
        cr_path = run_dir / "00-change-request.md"
        title = (
            _extract_markdown_title(cr_path.read_text(encoding="utf-8"), normalized)
            if cr_path.is_file()
            else normalized
        )

        return {
            "change_id": normalized,
            "title": title,
            "busy": bool(lock and lock.locked()),
            "state": state,
            "artifacts": artifacts,
            "detected_findings": detected_findings,
            "recorded_review_decisions": recorded_review_decisions,
            "release_readiness": readiness,
            "roles": HUMAN_ROLE_DIRECTORY,
        }

    def _serve_artifact(change_id: str, filename: str) -> dict[str, Any]:
        try:
            resolved = _resolve_safe_artifact_path(effective_runs_dir, change_id, filename)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        content = resolved.read_text(encoding="utf-8")
        kind = _classify_artifact_kind(resolved.name)
        parsed_json: Any = None
        if kind == "json":
            try:
                parsed_json = json.loads(content)
            except json.JSONDecodeError:
                parsed_json = None

        return {
            "change_id": change_id.strip().upper(),
            "name": resolved.name,
            "kind": kind,
            "size_bytes": resolved.stat().st_size,
            "content": content,
            "parsed_json": parsed_json,
        }

    @app.get("/api/runs/{change_id}/artifact")
    async def get_run_artifact_by_query(
        change_id: str,
        name: str = Query(..., description="Artifact filename inside runs/<CR-ID>/"),
    ) -> dict[str, Any]:
        return _serve_artifact(change_id, name)

    @app.get("/api/runs/{change_id}/artifacts/{filename:path}")
    async def get_run_artifact_by_path(change_id: str, filename: str) -> dict[str, Any]:
        return _serve_artifact(change_id, filename)

    @app.get("/api/runs/{change_id}/release-check")
    async def check_release_readiness_endpoint(change_id: str) -> dict[str, Any]:
        normalized, _, _ = _require_run_state(change_id)
        return evaluate_release_readiness(normalized, runs_dir=effective_runs_dir)

    async def _run_exclusive_stage(
        change_id: str,
        action: Callable[[str, Path, dict[str, Any]], Any],
    ) -> dict[str, Any]:
        normalized, run_dir, state = _require_run_state(change_id)
        lock = _get_lock(normalized)
        if lock.locked():
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Run {normalized} already has a stage in progress. "
                    f"Wait for it to finish before starting another step."
                ),
            )

        async with lock:
            fresh_state = load_state(normalized, runs_dir=effective_runs_dir)
            _ensure_state_tracking(fresh_state)
            _assert_not_terminal_merge_state(fresh_state)
            result = await action(normalized, run_dir, fresh_state)
            updated_state = _safe_load_state_or_none(normalized)
            return {
                "change_id": normalized,
                "result": result,
                "state": updated_state,
            }

    @app.post("/api/runs/{change_id}/intake")
    async def trigger_intake(change_id: str) -> dict[str, Any]:
        async def _op(normalized: str, _run_dir: Path, state: dict[str, Any]) -> dict[str, Any]:
            if state.get("status") != "INTAKE_PENDING":
                raise GateBlockedError(
                    f"IntakeAgent can only run from INTAKE_PENDING "
                    f"(current status: {state.get('status')!r})."
                )
            return await run_intake(
                normalized,
                runs_dir=effective_runs_dir,
                cr_dir=effective_cr_dir,
                agent_runner=effective_agent_runner,
            )

        return await _run_exclusive_stage(change_id, _op)

    @app.post("/api/runs/{change_id}/planner")
    async def trigger_planner(change_id: str) -> dict[str, Any]:
        async def _op(normalized: str, run_dir: Path, state: dict[str, Any]) -> dict[str, Any]:
            status = state.get("status")
            if status == "CLARIFICATION_REQUIRED":
                raise GateBlockedError(
                    f"Cannot run PlannerAgent for {normalized}: Product Owner clarification "
                    f"is required in gate 'requirements'."
                )
            if not (run_dir / "01-intake-report.md").is_file():
                raise GateBlockedError(
                    f"Cannot run PlannerAgent for {normalized}: missing 01-intake-report.md "
                    f"(run IntakeAgent first)."
                )
            if status not in {"PLANNING", "AWAITING_PLAN_APPROVAL"}:
                raise GateBlockedError(
                    f"PlannerAgent is not allowed from status {status!r}; expected 'PLANNING'."
                )
            return await run_planner(
                normalized,
                runs_dir=effective_runs_dir,
                agent_runner=effective_agent_runner,
            )

        return await _run_exclusive_stage(change_id, _op)

    @app.post("/api/runs/{change_id}/gates/{gate}")
    async def record_human_gate_endpoint(
        change_id: str,
        gate: str,
        payload: GateDecisionPayload,
    ) -> dict[str, Any]:
        normalized_gate = gate.strip().lower()
        if normalized_gate not in DIRECT_HUMAN_GATES:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Gate {gate!r} is not supported on this endpoint. "
                    f"Use 'requirements' or 'plan' here, '/review-decisions' for review triage, "
                    f"and '/release' for the release gate."
                ),
            )

        cleaned_reason = payload.reason.strip()
        if not cleaned_reason:
            raise HTTPException(
                status_code=400,
                detail="Human gate decision requires a non-empty reason.",
            )

        async def _op(normalized: str, _run_dir: Path, state: dict[str, Any]) -> dict[str, Any]:
            status = state.get("status")
            if normalized_gate == "requirements" and status not in {
                "CLARIFICATION_REQUIRED",
                "INTAKE_PENDING",
            }:
                raise GateBlockedError(
                    f"Requirements gate for {normalized} is only open during intake / "
                    f"clarification (current status: {status!r})."
                )
            if normalized_gate == "plan" and status not in {
                "AWAITING_PLAN_APPROVAL",
                "PLAN_REJECTED",
            }:
                # Delegate to record_gate_decision first if 02-plan.md or clarification blocks it,
                # otherwise block out-of-stage mutations.
                if status in {"CLARIFICATION_REQUIRED", "INTAKE_PENDING", "PLANNING"}:
                    pass
                else:
                    raise GateBlockedError(
                        f"Plan gate for {normalized} cannot be modified in status {status!r}."
                    )
            try:
                evidence, decision_path = record_gate_decision(
                    normalized,
                    normalized_gate,
                    payload.decision,
                    cleaned_reason,
                    runs_dir=effective_runs_dir,
                    recorded_by=(payload.recorded_by or "").strip() or None,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return {
                "evidence": evidence,
                "decision_file": decision_path.name,
            }

        return await _run_exclusive_stage(change_id, _op)

    @app.post("/api/runs/{change_id}/coder")
    async def trigger_coder(change_id: str) -> dict[str, Any]:
        async def _op(normalized: str, _run_dir: Path, state: dict[str, Any]) -> dict[str, Any]:
            status = state.get("status")
            # Let run_coder enforce require_plan_approved first so unapproved plans always raise
            # the canonical GateBlockedError from factory_app.gates.
            if state.get("human_gates", {}).get("plan") == "APPROVED" and status not in {
                "IMPLEMENTING",
                "VERIFICATION_FAILED",
                "VERIFICATION_RUNNING",
            }:
                raise GateBlockedError(
                    f"CoderAgent is not allowed in status {status!r}; expected 'IMPLEMENTING' "
                    f"or 'VERIFICATION_FAILED'."
                )
            return await run_coder(
                normalized,
                runs_dir=effective_runs_dir,
                agent_runner=effective_agent_runner,
            )

        return await _run_exclusive_stage(change_id, _op)

    @app.post("/api/runs/{change_id}/verification")
    async def trigger_verification(
        change_id: str,
        payload: DeterministicOptionPayload | None = None,
    ) -> dict[str, Any]:
        deterministic_only = bool(payload.deterministic_only) if payload else False

        async def _op(normalized: str, _run_dir: Path, state: dict[str, Any]) -> dict[str, Any]:
            status = state.get("status")
            if state.get("human_gates", {}).get("plan") == "APPROVED" and status not in {
                "IMPLEMENTING",
                "VERIFICATION_RUNNING",
                "VERIFICATION_FAILED",
                "INDEPENDENT_REVIEW",
            }:
                raise GateBlockedError(
                    f"Verification is not allowed in status {status!r}."
                )
            return await run_verification(
                normalized,
                runs_dir=effective_runs_dir,
                verifier=effective_verifier,
                agent_runner=effective_agent_runner,
                diff_provider=effective_diff_provider,
                run_test_analyst=not deterministic_only,
            )

        return await _run_exclusive_stage(change_id, _op)

    @app.post("/api/runs/{change_id}/review")
    async def trigger_review(
        change_id: str,
        payload: ReviewRunPayload | None = None,
    ) -> dict[str, Any]:
        is_rereview = bool(payload.is_rereview) if payload else False

        async def _op(normalized: str, run_dir: Path, _state: dict[str, Any]) -> dict[str, Any]:
            verif_file = (
                "10-reverification.txt"
                if (is_rereview or (run_dir / "10-reverification.txt").is_file())
                else "05-verification.txt"
            )
            output_file = "11-rereview.md" if is_rereview else "06-review-report.md"
            return await run_independent_review(
                normalized,
                runs_dir=effective_runs_dir,
                agent_runner=effective_agent_runner,
                diff_provider=effective_diff_provider,
                verification_filename=verif_file,
                output_filename=output_file,
                is_rereview=is_rereview,
            )

        return await _run_exclusive_stage(change_id, _op)

    @app.post("/api/runs/{change_id}/security")
    async def trigger_security(
        change_id: str,
        payload: DeterministicOptionPayload | None = None,
    ) -> dict[str, Any]:
        deterministic_only = bool(payload.deterministic_only) if payload else False

        async def _op(normalized: str, run_dir: Path, _state: dict[str, Any]) -> dict[str, Any]:
            verif_file = (
                "10-reverification.txt"
                if (run_dir / "10-reverification.txt").is_file()
                else "05-verification.txt"
            )
            return await run_security_review(
                normalized,
                runs_dir=effective_runs_dir,
                agent_runner=effective_agent_runner,
                diff_provider=effective_diff_provider,
                scanner_runner=effective_scanner,
                verification_filename=verif_file,
                run_security_agent=not deterministic_only,
            )

        return await _run_exclusive_stage(change_id, _op)

    @app.post("/api/runs/{change_id}/review-decisions")
    async def record_review_decisions_endpoint(
        change_id: str,
        payload: ReviewDecisionsPayload,
    ) -> dict[str, Any]:
        cleaned_reason = payload.reason.strip()
        if not cleaned_reason:
            raise HTTPException(
                status_code=400,
                detail="Human Reviewer triage requires a non-empty overall reason.",
            )
        if not payload.findings and not payload.approve_clean:
            raise HTTPException(
                status_code=400,
                detail="Provide at least one finding decision or enable approve_clean.",
            )

        async def _op(normalized: str, _run_dir: Path, _state: dict[str, Any]) -> dict[str, Any]:
            raw_findings = [item.model_dump() for item in payload.findings]
            try:
                return record_human_review_decisions(
                    normalized,
                    raw_findings,
                    overall_reason=cleaned_reason,
                    recorded_by=(payload.recorded_by or "").strip() or None,
                    runs_dir=effective_runs_dir,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        return await _run_exclusive_stage(change_id, _op)

    @app.post("/api/runs/{change_id}/fix-cycle")
    async def trigger_fix_cycle(
        change_id: str,
        payload: FixCyclePayload | None = None,
    ) -> dict[str, Any]:
        opts = payload or FixCyclePayload()

        async def _op(normalized: str, _run_dir: Path, _state: dict[str, Any]) -> dict[str, Any]:
            return await run_fix_cycle(
                normalized,
                runs_dir=effective_runs_dir,
                agent_runner=effective_agent_runner,
                verifier=effective_verifier,
                diff_provider=effective_diff_provider,
                security_scanner=effective_scanner if opts.rerun_security else None,
                max_iterations=opts.max_iterations,
            )

        return await _run_exclusive_stage(change_id, _op)

    @app.post("/api/runs/{change_id}/evidence")
    async def trigger_evidence(
        change_id: str,
        payload: DeterministicOptionPayload | None = None,
    ) -> dict[str, Any]:
        deterministic_only = bool(payload.deterministic_only) if payload else False

        async def _op(normalized: str, _run_dir: Path, _state: dict[str, Any]) -> dict[str, Any]:
            return await run_evidence_packaging(
                normalized,
                runs_dir=effective_runs_dir,
                agent_runner=effective_agent_runner,
                diff_provider=effective_diff_provider,
                run_evidence_agent=not deterministic_only,
            )

        return await _run_exclusive_stage(change_id, _op)

    @app.post("/api/runs/{change_id}/release")
    async def record_release_endpoint(
        change_id: str,
        payload: ReleaseDecisionPayload,
    ) -> dict[str, Any]:
        cleaned_reason = payload.reason.strip()
        if not cleaned_reason:
            raise HTTPException(
                status_code=400,
                detail="Release Manager decision requires a non-empty reason.",
            )

        async def _op(normalized: str, _run_dir: Path, _state: dict[str, Any]) -> dict[str, Any]:
            try:
                return record_release_decision(
                    normalized,
                    payload.decision,
                    cleaned_reason,
                    runs_dir=effective_runs_dir,
                    recorded_by=(payload.recorded_by or "").strip() or None,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        return await _run_exclusive_stage(change_id, _op)

    return app


app = create_ui_app()
