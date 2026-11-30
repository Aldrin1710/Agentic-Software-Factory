from __future__ import annotations

import json
from pathlib import Path

import pytest

from factory_app.gates import GateBlockedError, record_gate_decision
from factory_app.release import (
    evaluate_release_readiness,
    record_release_decision,
    require_release_ready,
)
from factory_app.state import init_run, load_state, transition_state
from scripts import run_release_gate as run_release_gate_cli


def _prepare_complete_run(
    tmp_path: Path,
    change_id: str = "CR-001",
    *,
    use_reverification: bool = False,
) -> Path:
    run_dir = init_run(change_id, runs_dir=tmp_path)
    (run_dir / "01-intake-report.md").write_text("RECOMMENDATION: PROCEED\n", encoding="utf-8")
    (run_dir / "02-plan.md").write_text("# Plan\nUpdate service.py.\n", encoding="utf-8")
    record_gate_decision(change_id, "plan", "APPROVED", "Plan approved by TL", runs_dir=tmp_path)

    ver_file = "10-reverification.txt" if use_reverification else "05-verification.txt"
    (run_dir / ver_file).write_text(
        f"=== DETERMINISTIC VERIFICATION ===\nCHANGE_ID: {change_id}\nOVERALL: PASS\n",
        encoding="utf-8",
    )
    (run_dir / "06-review-report.md").write_text("# Review\nNO FINDINGS\n", encoding="utf-8")
    (run_dir / "07-security-report.md").write_text(
        f"=== SECURITY GATE ===\nCHANGE_ID: {change_id}\nOVERALL: PASS\n",
        encoding="utf-8",
    )
    transition_state(
        change_id,
        "AWAITING_HUMAN_REVIEW",
        extra_updates={"verification": "PASS", "security": "PASS", "review": "PASS"},
        runs_dir=tmp_path,
    )
    record_gate_decision(
        change_id,
        "review",
        "APPROVED",
        "All findings addressed",
        runs_dir=tmp_path,
    )
    (run_dir / "traceability.md").write_text(
        "# Traceability\n- AC-CR001.1 -> campusflow/service.py -> PASS\n",
        encoding="utf-8",
    )
    (run_dir / "factory-run.json").write_text(
        json.dumps({"change_id": change_id, "status": "AWAITING_RELEASE_GATE"}, indent=2),
        encoding="utf-8",
    )
    transition_state(change_id, "AWAITING_RELEASE_GATE", runs_dir=tmp_path)
    return run_dir


def test_release_gate_approves_when_all_evidence_and_gates_pass(tmp_path: Path):
    run_dir = _prepare_complete_run(tmp_path, "CR-001")

    readiness = require_release_ready("CR-001", runs_dir=tmp_path)
    assert readiness["ready"] is True
    assert readiness["blockers"] == []

    result = record_release_decision(
        "CR-001",
        "APPROVED",
        "All gates, security checks, and traceability verified by Release Manager",
        runs_dir=tmp_path,
    )
    assert result["status"] == "READY_FOR_HUMAN_MERGE"
    assert result["auto_merge"] is False

    decision_path = run_dir / "12-release-decision.json"
    assert decision_path.is_file()
    saved = json.loads(decision_path.read_text(encoding="utf-8"))
    assert saved["decision"] == "APPROVED"
    assert saved["final_status"] == "READY_FOR_HUMAN_MERGE"
    assert saved["auto_merge"] is False
    assert load_state("CR-001", runs_dir=tmp_path)["status"] == "READY_FOR_HUMAN_MERGE"


def test_release_gate_uses_reverification_after_fix_cycle(tmp_path: Path):
    _prepare_complete_run(tmp_path, "CR-003", use_reverification=True)

    readiness = evaluate_release_readiness("CR-003", runs_dir=tmp_path)
    assert readiness["ready"] is True
    assert readiness["checks"]["verification"]["artifact"] == "10-reverification.txt"


@pytest.mark.parametrize(
    "missing_file",
    ["07-security-report.md", "06-review-report.md", "traceability.md", "factory-run.json"],
)
def test_release_gate_blocks_when_required_artifact_missing(tmp_path: Path, missing_file: str):
    run_dir = _prepare_complete_run(tmp_path, "CR-001")
    (run_dir / missing_file).unlink()

    with pytest.raises(GateBlockedError):
        record_release_decision(
            "CR-001", "APPROVED", "Attempt premature release", runs_dir=tmp_path
        )

    assert load_state("CR-001", runs_dir=tmp_path)["status"] == "AWAITING_RELEASE_GATE"


def test_release_gate_blocks_when_security_or_verification_not_pass(tmp_path: Path):
    _prepare_complete_run(tmp_path, "CR-001")
    transition_state(
        "CR-001",
        "AWAITING_RELEASE_GATE",
        extra_updates={"security": "BLOCKED"},
        runs_dir=tmp_path,
    )

    with pytest.raises(GateBlockedError):
        require_release_ready("CR-001", runs_dir=tmp_path)


def test_release_gate_allows_rejection_to_release_blocked(tmp_path: Path):
    run_dir = _prepare_complete_run(tmp_path, "CR-001")
    (run_dir / "traceability.md").unlink()

    result = record_release_decision(
        "CR-001",
        "REJECTED",
        "Missing traceability matrix",
        runs_dir=tmp_path,
    )
    assert result["status"] == "RELEASE_BLOCKED"
    assert load_state("CR-001", runs_dir=tmp_path)["status"] == "RELEASE_BLOCKED"


def test_run_release_gate_cli_check_and_approve(tmp_path: Path, capsys):
    _prepare_complete_run(tmp_path, "CR-001")

    check_code = run_release_gate_cli.main(["CR-001", "--check"], runs_dir=tmp_path)
    assert check_code == 0
    check_payload = json.loads(capsys.readouterr().out)
    assert check_payload["ready"] is True

    approve_code = run_release_gate_cli.main(
        ["CR-001", "APPROVED", "Ready for manual merge"],
        runs_dir=tmp_path,
    )
    assert approve_code == 0
    approve_payload = json.loads(capsys.readouterr().out)
    assert approve_payload["status"] == "READY_FOR_HUMAN_MERGE"
    assert approve_payload["auto_merge"] is False
