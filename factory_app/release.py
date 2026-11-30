from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .gates import (
    GateBlockedError,
    record_gate_decision,
    require_human_gate,
    require_plan_approved,
    require_security_passed,
    require_verification_passed,
)
from .state import RUNS_DIR, get_run_dir, load_state

ALLOWED_RELEASE_DECISIONS = {"APPROVED", "REJECTED", "DEFERRED"}


def _select_verification_filename(run_dir: Path) -> str:
    """Use 10-reverification.txt when a fix cycle ran; otherwise 05-verification.txt."""
    if (run_dir / "10-reverification.txt").is_file():
        return "10-reverification.txt"
    return "05-verification.txt"


def evaluate_release_readiness(
    change_id: str,
    *,
    runs_dir: Path = RUNS_DIR,
) -> dict[str, Any]:
    """Audit all mandatory gates and evidence artifacts prior to human release approval."""
    normalized = change_id.strip().upper()
    run_dir = get_run_dir(normalized, runs_dir=runs_dir)
    checks: dict[str, Any] = {}
    blockers: list[str] = []

    # 1. Human Plan Gate
    try:
        plan_decision = require_plan_approved(normalized, runs_dir=runs_dir)
        checks["plan_gate"] = {"ok": True, "recorded_by": plan_decision.get("recorded_by")}
    except (GateBlockedError, FileNotFoundError) as exc:
        checks["plan_gate"] = {"ok": False, "error": str(exc)}
        blockers.append(str(exc))

    # 2. Deterministic Verification (initial or re-verification)
    verification_file = _select_verification_filename(run_dir)
    try:
        ver_path = require_verification_passed(
            normalized,
            runs_dir=runs_dir,
            report_filename=verification_file,
        )
        checks["verification"] = {"ok": True, "artifact": ver_path.name}
    except (GateBlockedError, FileNotFoundError) as exc:
        checks["verification"] = {"ok": False, "artifact": verification_file, "error": str(exc)}
        blockers.append(str(exc))

    # 3. Deterministic Security Gate
    try:
        sec_path = require_security_passed(normalized, runs_dir=runs_dir)
        checks["security"] = {"ok": True, "artifact": sec_path.name}
    except (GateBlockedError, FileNotFoundError) as exc:
        checks["security"] = {"ok": False, "error": str(exc)}
        blockers.append(str(exc))

    # 4. Independent Review + Human Review Gate
    review_report = run_dir / "06-review-report.md"
    if not review_report.is_file():
        msg = f"Missing independent review report '06-review-report.md' for {normalized}."
        checks["review_gate"] = {"ok": False, "error": msg}
        blockers.append(msg)
    else:
        try:
            review_decision = require_human_gate(
                normalized,
                "review",
                allowed_decisions={"APPROVED"},
                runs_dir=runs_dir,
            )
            checks["review_gate"] = {
                "ok": True,
                "recorded_by": review_decision.get("recorded_by"),
                "rereview_present": (run_dir / "11-rereview.md").is_file(),
            }
        except (GateBlockedError, FileNotFoundError) as exc:
            checks["review_gate"] = {"ok": False, "error": str(exc)}
            blockers.append(str(exc))

    # 5. Traceability & Structured Run Evidence (F5.1)
    traceability_path = run_dir / "traceability.md"
    if traceability_path.is_file() and traceability_path.read_text(encoding="utf-8").strip():
        checks["traceability"] = {"ok": True, "artifact": traceability_path.name}
    else:
        msg = f"Missing or empty 'traceability.md' for {normalized}."
        checks["traceability"] = {"ok": False, "error": msg}
        blockers.append(msg)

    factory_run_path = run_dir / "factory-run.json"
    if not factory_run_path.is_file():
        msg = f"Missing structured run log 'factory-run.json' for {normalized}."
        checks["factory_run"] = {"ok": False, "error": msg}
        blockers.append(msg)
    else:
        try:
            payload = json.loads(factory_run_path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("factory-run.json must contain a JSON object")
            checks["factory_run"] = {"ok": True, "artifact": factory_run_path.name}
        except (json.JSONDecodeError, ValueError) as exc:
            msg = f"Invalid 'factory-run.json' for {normalized}: {exc}"
            checks["factory_run"] = {"ok": False, "error": msg}
            blockers.append(msg)

    return {
        "change_id": normalized,
        "ready": len(blockers) == 0,
        "checks": checks,
        "blockers": blockers,
    }


def require_release_ready(
    change_id: str,
    *,
    runs_dir: Path = RUNS_DIR,
) -> dict[str, Any]:
    """Raise GateBlockedError unless every release prerequisite is verified."""
    readiness = evaluate_release_readiness(change_id, runs_dir=runs_dir)
    if not readiness["ready"]:
        joined = "; ".join(readiness["blockers"])
        raise GateBlockedError(
            f"Release Gate blocked for {readiness['change_id']}: {joined}"
        )
    return readiness


def record_release_decision(
    change_id: str,
    decision: str,
    reason: str,
    *,
    runs_dir: Path = RUNS_DIR,
    recorded_by: str | None = None,
) -> dict[str, Any]:
    """Record the human Release Gate decision (12-release-decision.json).

    Maximum automated state is READY_FOR_HUMAN_MERGE; merges are never automatic.
    """
    normalized = change_id.strip().upper()
    normalized_decision = decision.strip().upper()
    if normalized_decision not in ALLOWED_RELEASE_DECISIONS:
        raise ValueError(
            f"Invalid release decision {decision!r}; expected one of "
            f"{sorted(ALLOWED_RELEASE_DECISIONS)}"
        )

    readiness = evaluate_release_readiness(normalized, runs_dir=runs_dir)
    if normalized_decision == "APPROVED" and not readiness["ready"]:
        joined = "; ".join(readiness["blockers"])
        raise GateBlockedError(
            f"Cannot approve release for {normalized}; unresolved blockers: {joined}"
        )

    evidence, decision_path = record_gate_decision(
        normalized,
        "release",
        normalized_decision,
        reason,
        runs_dir=runs_dir,
        recorded_by=recorded_by,
    )
    state = load_state(normalized, runs_dir=runs_dir)

    enriched = {
        **evidence,
        "final_status": state["status"],
        "auto_merge": False,
        "readiness_checks": readiness["checks"],
    }
    decision_path.write_text(json.dumps(enriched, indent=2), encoding="utf-8")

    return {
        "change_id": normalized,
        "status": state["status"],
        "decision": normalized_decision,
        "auto_merge": False,
        "decision_file": str(decision_path),
        "readiness": readiness,
    }
