from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from factory_app import agents
from factory_app.gates import GateBlockedError, record_gate_decision, require_human_gate
from factory_app.orchestrator import run_factory
from factory_app.review_cycle import (
    ReviewFindingDecision,
    parse_rereview_verdict,
    parse_review_findings,
    record_human_review_decisions,
    require_fix_authorized,
    run_fix_cycle,
)
from factory_app.state import init_run, load_state, transition_state
from factory_app.verification import run_verification
from scripts import record_review_decisions as record_review_cli
from scripts import run_fix_cycle as run_fix_cycle_cli


def _passing_verifier() -> dict:
    return {
        "ok": True,
        "results": [
            {
                "command": "python -m pytest -q",
                "returncode": 0,
                "stdout": "35 passed, 1 xfailed in 1.10s\n",
                "stderr": "",
            },
            {
                "command": "python -m ruff check campusflow tests factory_app scripts",
                "returncode": 0,
                "stdout": "All checks passed!\n",
                "stderr": "",
            },
        ],
    }


def _failing_verifier() -> dict:
    return {
        "ok": False,
        "results": [
            {
                "command": "python -m pytest -q",
                "returncode": 1,
                "stdout": "FAILED tests/product/test_service.py::test_waitlist_promotion\n",
                "stderr": "",
            }
        ],
    }


def _prepare_reviewed_run(tmp_path: Path, change_id: str = "CR-001") -> Path:
    run_dir = init_run(change_id, runs_dir=tmp_path)
    (run_dir / "01-intake-report.md").write_text(
        "Clear CR.\nRECOMMENDATION: PROCEED\n",
        encoding="utf-8",
    )
    (run_dir / "02-plan.md").write_text(
        "# Plan\n1. Add FIFO waitlist in campusflow/service.py.\n",
        encoding="utf-8",
    )
    record_gate_decision(
        change_id,
        "plan",
        "APPROVED",
        "Approved by Tech Lead",
        runs_dir=tmp_path,
    )
    asyncio.run(
        run_verification(
            change_id,
            runs_dir=tmp_path,
            verifier=_passing_verifier,
            run_test_analyst=False,
        )
    )
    (run_dir / "06-review-report.md").write_text(
        "# Independent Review Report\n\n"
        "## MUST FIX\n"
        "- REV-001: Cancellation promotes last waiting user instead of FIFO first user.\n\n"
        "## SHOULD FIX\n"
        "- REV-002: Add docstring to waitlist promotion helper.\n\n"
        "## OPTIONAL\n"
        "- REV-003: Rename local variable for clarity.\n",
        encoding="utf-8",
    )
    transition_state(
        change_id,
        "AWAITING_HUMAN_REVIEW",
        extra_updates={"review": "COMPLETED"},
        runs_dir=tmp_path,
    )
    return run_dir


def test_parse_review_findings_extracts_must_should_optional():
    report = (
        "# Review\n"
        "## MUST FIX\n"
        "- REV-001: Waitlist is LIFO instead of FIFO.\n"
        "## SHOULD FIX\n"
        "- Missing boundary test for capacity=1.\n"
        "- [OPTIONAL] Minor naming improvement.\n"
    )
    parsed = parse_review_findings(report)
    assert len(parsed) == 3
    assert parsed[0]["finding_id"] == "REV-001"
    assert parsed[0]["severity"] == "MUST FIX"
    assert parsed[1]["severity"] == "SHOULD FIX"
    assert parsed[2]["severity"] == "OPTIONAL"


def test_human_review_decisions_with_must_fix_generates_08_md_and_enters_fix_in_progress(
    tmp_path: Path,
):
    run_dir = _prepare_reviewed_run(tmp_path, "CR-001")

    result = record_human_review_decisions(
        "CR-001",
        [
            ReviewFindingDecision(
                finding_id="REV-001",
                severity="MUST FIX",
                summary="Cancellation promotes last waiting user instead of FIFO first user.",
                decision="ACCEPTED",
                reason="Violates AC-CR001.3 and AC-CR001.4.",
            ),
            ReviewFindingDecision(
                finding_id="REV-002",
                severity="SHOULD FIX",
                summary="Add docstring to waitlist promotion helper.",
                decision="DEFERRED",
                reason="Non-blocking polish deferred to follow-up.",
            ),
        ],
        overall_reason="Accepted FIFO bug as MUST FIX before release.",
        runs_dir=tmp_path,
    )

    assert result["status"] == "FIX_IN_PROGRESS"
    assert result["gate_decision"] == "MODIFIED"
    assert len(result["accepted_must_fix"]) == 1
    assert result["accepted_must_fix"][0]["finding_id"] == "REV-001"

    md_path = run_dir / "08-human-review-decisions.md"
    json_path = run_dir / "08-human-review-decisions.json"
    assert md_path.is_file()
    assert json_path.is_file()

    md_text = md_path.read_text(encoding="utf-8")
    assert "Erick Ricardo Vega Nolasco (Human Reviewer)" in md_text
    assert "REV-001" in md_text
    assert "ACCEPTED" in md_text
    assert "FIX_IN_PROGRESS" in md_text

    state = load_state("CR-001", runs_dir=tmp_path)
    assert state["status"] == "FIX_IN_PROGRESS"
    assert state["human_gates"]["review"] == "MODIFIED"


def test_human_review_decisions_without_accepted_must_fix_approves_to_evidence_packaging(
    tmp_path: Path,
):
    _prepare_reviewed_run(tmp_path, "CR-001")

    result = record_human_review_decisions(
        "CR-001",
        [
            {
                "finding_id": "REV-003",
                "severity": "OPTIONAL",
                "summary": "Rename local variable.",
                "decision": "DEFERRED",
                "reason": "Cosmetic only.",
            }
        ],
        overall_reason="No blocking findings remain.",
        runs_dir=tmp_path,
    )

    assert result["status"] == "EVIDENCE_PACKAGING"
    assert result["gate_decision"] == "APPROVED"
    assert result["accepted_must_fix"] == []

    state = load_state("CR-001", runs_dir=tmp_path)
    assert state["status"] == "EVIDENCE_PACKAGING"
    assert state["human_gates"]["review"] == "APPROVED"
    verified = require_human_gate("CR-001", "review", runs_dir=tmp_path)
    assert verified["decision"] == "APPROVED"


def test_human_review_decisions_blocked_without_06_review_report_or_verification(tmp_path: Path):
    run_dir = init_run("CR-001", runs_dir=tmp_path)
    (run_dir / "02-plan.md").write_text("# Plan\n", encoding="utf-8")
    record_gate_decision("CR-001", "plan", "APPROVED", "Approved", runs_dir=tmp_path)

    # Blocked when deterministic verification has not passed yet.
    with pytest.raises(GateBlockedError, match="verification has not passed"):
        record_human_review_decisions("CR-001", [], overall_reason="Premature", runs_dir=tmp_path)

    # Pass verification, but still missing 06-review-report.md -> blocked.
    asyncio.run(
        run_verification(
            "CR-001",
            runs_dir=tmp_path,
            verifier=_passing_verifier,
            run_test_analyst=False,
        )
    )
    with pytest.raises(GateBlockedError, match="06-review-report.md"):
        record_human_review_decisions("CR-001", [], overall_reason="No review", runs_dir=tmp_path)


def test_fix_cycle_end_to_end_with_must_fix_generates_09_10_11_and_returns_to_human_review(
    tmp_path: Path,
):
    run_dir = _prepare_reviewed_run(tmp_path, "CR-001")
    record_human_review_decisions(
        "CR-001",
        [
            ReviewFindingDecision(
                finding_id="REV-001",
                severity="MUST FIX",
                summary="Promote first waiting user in FIFO order.",
                decision="ACCEPTED",
                reason="Required by AC-CR001.3.",
            )
        ],
        overall_reason="Must fix FIFO promotion before merge.",
        runs_dir=tmp_path,
    )

    calls: list[tuple[str, dict | None, str]] = []

    async def fake_runner(agent, prompt, initial_state):
        calls.append((agent.name, initial_state, prompt))
        if agent.name == "CoderAgent":
            assert "REV-001" in prompt
            return "Updated promotion query in campusflow/service.py to ORDER BY id ASC."
        if agent.name == "ReviewerAgent":
            # Reviewer must run isolated with no shared Coder state and read-only tools only.
            assert initial_state is None
            assert "OVERALL: PASS" in prompt
            assert "08-human-review-decisions.md" in prompt
            assert "REV-001" in prompt
            return (
                "Verified FIFO query in diff and passing deterministic tests.\n"
                "REREVIEW_VERDICT: ALL_MUST_FIX_RESOLVED"
            )
        raise AssertionError(f"Unexpected agent: {agent.name}")

    result = asyncio.run(
        run_fix_cycle(
            "CR-001",
            runs_dir=tmp_path,
            agent_runner=fake_runner,
            verifier=_passing_verifier,
            diff_provider=lambda: {
                "ok": True,
                "diff": "+ORDER BY id ASC",
                "truncated": False,
            },
        )
    )

    assert [name for name, _, _ in calls] == ["CoderAgent", "ReviewerAgent"]
    assert result["ok"] is True
    assert result["status"] == "AWAITING_HUMAN_REVIEW"
    assert result["iterations"] == 1
    assert result["rereview_verdict"] == "ALL_MUST_FIX_RESOLVED"

    assert (run_dir / "09-fix-report.md").is_file()
    assert (run_dir / "10-reverification.txt").is_file()
    assert (run_dir / "11-rereview.md").is_file()
    assert "OVERALL: PASS" in (run_dir / "10-reverification.txt").read_text(encoding="utf-8")
    assert "ALL_MUST_FIX_RESOLVED" in (run_dir / "11-rereview.md").read_text(encoding="utf-8")

    # Factory must never auto-approve the human review gate after re-review.
    state = load_state("CR-001", runs_dir=tmp_path)
    assert state["status"] == "AWAITING_HUMAN_REVIEW"
    assert state["review"] == "PASS"
    assert state["human_gates"]["review"] == "MODIFIED"
    assert state["iterations"] == 1

    # ReviewerAgent remains strictly read-only.
    reviewer_tools = {t.__name__ for t in agents.reviewer_agent.tools}
    assert "write_product_file" not in reviewer_tools
    assert "edit_product_file" not in reviewer_tools

    # Human Reviewer explicitly approves after inspecting 11-rereview.md.
    final_review = record_human_review_decisions(
        "CR-001",
        [],
        overall_reason="Verified 10-reverification.txt and 11-rereview.md; all MUST FIX resolved.",
        runs_dir=tmp_path,
    )
    assert final_review["status"] == "EVIDENCE_PACKAGING"
    assert load_state("CR-001", runs_dir=tmp_path)["human_gates"]["review"] == "APPROVED"


def test_fix_cycle_stops_when_reverification_fails_and_skips_rereview(tmp_path: Path):
    run_dir = _prepare_reviewed_run(tmp_path, "CR-001")
    record_human_review_decisions(
        "CR-001",
        [
            ReviewFindingDecision(
                finding_id="REV-001",
                severity="MUST FIX",
                summary="Fix FIFO promotion.",
                decision="ACCEPTED",
                reason="Blocking defect.",
            )
        ],
        runs_dir=tmp_path,
    )

    called_agents: list[str] = []

    async def fake_runner(agent, prompt, initial_state):
        called_agents.append(agent.name)
        return "Attempted fix."

    result = asyncio.run(
        run_fix_cycle(
            "CR-001",
            runs_dir=tmp_path,
            agent_runner=fake_runner,
            verifier=_failing_verifier,
        )
    )

    assert called_agents == ["CoderAgent"]
    assert result["ok"] is False
    assert result["status"] == "VERIFICATION_FAILED"
    assert result["rereview_report"] is None
    assert (run_dir / "09-fix-report.md").is_file()
    assert (run_dir / "10-reverification.txt").is_file()
    assert "OVERALL: FAIL" in (run_dir / "10-reverification.txt").read_text(encoding="utf-8")
    assert not (run_dir / "11-rereview.md").exists()

    state = load_state("CR-001", runs_dir=tmp_path)
    assert state["status"] == "VERIFICATION_FAILED"
    assert state["verification"] == "FAIL"
    assert state["iterations"] == 1


def test_fix_cycle_blocked_without_accepted_must_fix_or_when_max_iterations_reached(tmp_path: Path):
    _prepare_reviewed_run(tmp_path, "CR-001")

    # Approved review with no accepted MUST FIX cannot enter fix cycle.
    record_human_review_decisions("CR-001", [], overall_reason="Clean review", runs_dir=tmp_path)
    with pytest.raises(GateBlockedError):
        require_fix_authorized("CR-001", runs_dir=tmp_path)

    # Set up accepted MUST FIX and verify max_iterations cap blocks runaway loops.
    record_human_review_decisions(
        "CR-001",
        [
            ReviewFindingDecision(
                finding_id="REV-001",
                severity="MUST FIX",
                summary="Fix bug.",
                decision="ACCEPTED",
                reason="Required.",
            )
        ],
        runs_dir=tmp_path,
    )
    transition_state(
        "CR-001",
        "FIX_IN_PROGRESS",
        extra_updates={"iterations": 3},
        runs_dir=tmp_path,
    )

    async def unused_runner(agent, prompt, initial_state):
        raise AssertionError("Should not invoke LLM when iteration limit is reached")

    with pytest.raises(GateBlockedError, match="limit reached"):
        asyncio.run(
            run_fix_cycle(
                "CR-001",
                runs_dir=tmp_path,
                agent_runner=unused_runner,
                max_iterations=3,
            )
        )


def test_cli_scripts_record_review_decisions_and_run_fix_cycle(tmp_path: Path, capsys):
    _prepare_reviewed_run(tmp_path, "CR-003")

    code_record = record_review_cli.main(
        [
            "CR-003",
            "--finding",
            "REV-001|MUST FIX|ACCEPTED|Duplicate check missing in service|Required by AC-CR003.2",
            "--reason",
            "Fix duplicate registration guard in service layer.",
        ],
        runs_dir=tmp_path,
    )
    assert code_record == 0
    rec_payload = json.loads(capsys.readouterr().out)
    assert rec_payload["status"] == "FIX_IN_PROGRESS"

    async def fake_runner(agent, prompt, initial_state):
        if agent.name == "CoderAgent":
            return "Added duplicate check in campusflow/service.py."
        return "Verified fix.\nREREVIEW_VERDICT: ALL_MUST_FIX_RESOLVED"

    code_fix = run_fix_cycle_cli.main(
        ["CR-003"],
        runs_dir=tmp_path,
        agent_runner=fake_runner,
        verifier=_passing_verifier,
        diff_provider=lambda: {"ok": True, "diff": "+raise DuplicateError()", "truncated": False},
    )
    assert code_fix == 0
    fix_payload = json.loads(capsys.readouterr().out)
    assert fix_payload["status"] == "AWAITING_HUMAN_REVIEW"
    assert fix_payload["rereview_verdict"] == "ALL_MUST_FIX_RESOLVED"


def test_parse_rereview_verdict_defaults_safely():
    assert (
        parse_rereview_verdict("Looks good.\nREREVIEW_VERDICT: ALL_MUST_FIX_RESOLVED")
        == "ALL_MUST_FIX_RESOLVED"
    )
    assert (
        parse_rereview_verdict("Still broken.\nREREVIEW_VERDICT: REMAINING_MUST_FIX")
        == "REMAINING_MUST_FIX"
    )
    assert parse_rereview_verdict("Ambiguous summary without verdict") == "REMAINING_MUST_FIX"


def test_parse_security_report_findings_maps_critical_and_high_to_must_fix():
    security_report = (
        "# Security Report\n"
        "- [CRITICAL] SEC-001: SQL interpolation detected in repository query.\n"
        "- [HIGH] Missing authorization check in cancel endpoint.\n"
        "- [MEDIUM] Verbose exception message.\n"
        "- [LOW] Minor header hardening.\n"
    )
    parsed = parse_review_findings(security_report, default_source="security")
    assert [(item["finding_id"], item["severity"]) for item in parsed] == [
        ("SEC-001", "MUST FIX"),
        ("SEC-002", "MUST FIX"),
        ("SEC-003", "SHOULD FIX"),
        ("SEC-004", "OPTIONAL"),
    ]


def test_run_factory_executes_fix_cycle_and_includes_security_report_in_rereview(tmp_path: Path):
    run_dir = _prepare_reviewed_run(tmp_path, "CR-001")
    (run_dir / "07-security-report.md").write_text(
        "# Security Gate Report\nOVERALL: BLOCKED\n- [HIGH] SEC-001: Unchecked input.\n",
        encoding="utf-8",
    )

    record_human_review_decisions(
        "CR-001",
        [
            ReviewFindingDecision(
                finding_id="REV-001",
                severity="MUST FIX",
                summary="Promote first waiting user in FIFO order.",
                decision="ACCEPTED",
                reason="Required by AC-CR001.3.",
            ),
            ReviewFindingDecision(
                finding_id="SEC-001",
                severity="MUST FIX",
                summary="Validate input in service layer.",
                decision="ACCEPTED",
                reason="Required by security gate.",
                source="security",
            ),
        ],
        overall_reason="Accepted review and security MUST FIX items.",
        runs_dir=tmp_path,
    )

    seen_prompts: dict[str, str] = {}

    async def fake_runner(agent, prompt, initial_state):
        seen_prompts[agent.name] = prompt
        if agent.name == "CoderAgent":
            return "Fixed FIFO ordering and input validation in campusflow/service.py."
        if agent.name == "ReviewerAgent":
            return (
                "Verified both REV-001 and SEC-001 in diff and tests.\n"
                "REREVIEW_VERDICT: ALL_MUST_FIX_RESOLVED"
            )
        raise AssertionError(f"Unexpected agent: {agent.name}")

    result = asyncio.run(
        run_factory(
            "CR-001",
            runs_dir=tmp_path,
            agent_runner=fake_runner,
            verifier=_passing_verifier,
            diff_provider=lambda: {"ok": True, "diff": "+validate_user_id()", "truncated": False},
        )
    )

    assert result["status"] == "AWAITING_HUMAN_REVIEW"
    assert result["paused"] is True
    assert result["waiting_gate"] == "review"
    assert "fix_cycle" in result["executed_steps"]
    assert "campusflow/service.py" in seen_prompts["CoderAgent"]
    assert "07-security-report.md" in seen_prompts["ReviewerAgent"]
    assert "SEC-001" in seen_prompts["ReviewerAgent"]
    assert (run_dir / "09-fix-report.md").is_file()
    assert (run_dir / "10-reverification.txt").is_file()
    assert (run_dir / "11-rereview.md").is_file()
