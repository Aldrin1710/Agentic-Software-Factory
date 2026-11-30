from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from factory_app import agents, evidence, tools
from factory_app.gates import record_gate_decision
from factory_app.orchestrator import run_factory
from factory_app.review_cycle import record_human_review_decisions
from factory_app.state import init_run, load_state, save_state, transition_state
from scripts import run_evidence as run_evidence_cli


def _make_passing_verification_text(change_id: str, label: str = "INITIAL VERIFICATION") -> str:
    return (
        f"=== DETERMINISTIC VERIFICATION ({label}) ===\n"
        f"CHANGE_ID: {change_id}\n"
        "TIMESTAMP_UTC: 2026-11-30T05:00:00+00:00\n"
        "OVERALL: PASS\n\n"
        "--- CHECK 1: PASS (exit=0) ---\n"
        "$ python -m pytest -q\n"
        "STDOUT:\n"
        "67 passed, 1 xfailed in 0.45s\n\n"
        "--- CHECK 2: PASS (exit=0) ---\n"
        "$ python -m ruff check campusflow tests factory_app scripts\n"
        "STDOUT:\n"
        "All checks passed!\n\n"
        "=== TEST ANALYST REPORT (ADVISORY — NOT VERIFICATION) ===\n"
        "No missing negative or boundary tests detected.\n"
    )


def _make_security_report_text(
    change_id: str,
    *,
    overall: str = "PASS",
    blocks_flow: bool = False,
) -> str:
    status_cell = "PASS" if overall == "PASS" else "FAIL"
    high_count = 0 if overall == "PASS" else 1
    return (
        f"# Security Gate Report ({change_id})\n\n"
        f"CHANGE_ID: {change_id}\n"
        "TIMESTAMP_UTC: 2026-11-30T05:05:00+00:00\n"
        f"OVERALL: {overall}\n"
        f"BLOCKS_FLOW: {'true' if blocks_flow else 'false'}\n\n"
        "## Deterministic Scanner Evidence\n\n"
        "### Summary by Scanner\n\n"
        "| Scanner | Category | Status | Available | Exit | Blocks Flow | "
        "CRIT | HIGH | MED | LOW | INFO |\n"
        "|---|---|---|---|---:|---|---:|---:|---:|---:|---:|\n"
        f"| `semgrep` | SAST | `{status_cell}` | `True` | `0` | `{blocks_flow}` | "
        f"0 | {high_count} | 0 | 0 | 0 |\n"
        "| `pip-audit` | SCA | `PASS` | `True` | `0` | `False` | 0 | 0 | 0 | 0 | 0 |\n"
        "| `gitleaks` | SECRET_SCAN | `PASS` | `True` | `0` | `False` | 0 | 0 | 0 | 0 | 0 |\n\n"
        f"Aggregate severity counts: CRITICAL=0, HIGH={high_count}, MEDIUM=0, LOW=0, INFO=0\n\n"
        "## Independent SecurityAgent Review\n\n"
        "NO FINDINGS\n\n"
        "Parsed SecurityAgent findings: CRITICAL=0, HIGH=0, MEDIUM=0, LOW=0, MUST_FIX=0\n"
    )


def _prepare_complete_run(
    tmp_path: Path,
    change_id: str = "CR-001",
    *,
    use_f32_review_decisions: bool = True,
    security_overall: str = "PASS",
    include_fix_cycle: bool = False,
    rereview_verdict: str = "ALL_MUST_FIX_RESOLVED",
) -> Path:
    run_dir = init_run(change_id, runs_dir=tmp_path)
    (run_dir / "01-intake-report.md").write_text(
        f"# Intake Report ({change_id})\nClear acceptance criteria.\nRECOMMENDATION: PROCEED\n",
        encoding="utf-8",
    )
    transition_state(
        change_id,
        "PLANNING",
        gate_updates={"requirements": "APPROVED"},
        runs_dir=tmp_path,
    )
    (run_dir / "02-plan.md").write_text(
        "# Plan\n1. Update campusflow/service.py.\n"
        "2. Add tests in tests/product/test_service.py.\n",
        encoding="utf-8",
    )
    transition_state(change_id, "AWAITING_PLAN_APPROVAL", runs_dir=tmp_path)
    record_gate_decision(
        change_id,
        "plan",
        "APPROVED",
        "Plan validated by Tech Lead",
        runs_dir=tmp_path,
    )
    (run_dir / "04-coder-report.md").write_text(
        "# Coder Report\nUpdated campusflow/service.py and tests/product/test_service.py.\n",
        encoding="utf-8",
    )
    (run_dir / "05-verification.txt").write_text(
        _make_passing_verification_text(change_id),
        encoding="utf-8",
    )
    (run_dir / "06-review-report.md").write_text(
        f"# Independent Review ({change_id})\nNO FINDINGS\n",
        encoding="utf-8",
    )
    (run_dir / "07-security-report.md").write_text(
        _make_security_report_text(
            change_id,
            overall=security_overall,
            blocks_flow=(security_overall == "BLOCKED"),
        ),
        encoding="utf-8",
    )
    transition_state(
        change_id,
        "AWAITING_HUMAN_REVIEW",
        extra_updates={
            "verification": "PASS",
            "review": "PASS",
            "security": security_overall,
        },
        runs_dir=tmp_path,
    )

    if include_fix_cycle:
        (run_dir / "09-fix-report.md").write_text(
            f"# Fix Report — {change_id} (Iteration 1)\n"
            "Fixed waitlist FIFO order in campusflow/service.py.\n",
            encoding="utf-8",
        )
        (run_dir / "10-reverification.txt").write_text(
            _make_passing_verification_text(change_id, label="RE-VERIFICATION ITERATION 1"),
            encoding="utf-8",
        )
        (run_dir / "11-rereview.md").write_text(
            f"# Independent Re-review — {change_id} (Iteration 1)\n"
            f"Verified fix and regression tests.\n"
            f"REREVIEW_VERDICT: {rereview_verdict}\n",
            encoding="utf-8",
        )
        transition_state(
            change_id,
            "AWAITING_HUMAN_REVIEW",
            extra_updates={
                "verification": "PASS",
                "review": (
                    "PASS"
                    if rereview_verdict == "ALL_MUST_FIX_RESOLVED"
                    else "CHANGES_REQUESTED"
                ),
                "iterations": 1,
            },
            runs_dir=tmp_path,
        )

    if use_f32_review_decisions:
        record_human_review_decisions(
            change_id,
            [],
            overall_reason="Clean review approved for evidence packaging",
            runs_dir=tmp_path,
        )
    else:
        record_gate_decision(
            change_id,
            "review",
            "APPROVED",
            "Approved directly via approve_gate",
            runs_dir=tmp_path,
        )

    return run_dir


def _sample_diff_provider() -> dict:
    return {
        "ok": True,
        "diff": (
            "diff --git a/campusflow/service.py b/campusflow/service.py\n"
            "--- a/campusflow/service.py\n"
            "+++ b/campusflow/service.py\n"
            "@@ -1,2 +1,3 @@\n"
            "+# waitlist logic\n"
            "diff --git a/tests/product/test_service.py b/tests/product/test_service.py\n"
            "--- a/tests/product/test_service.py\n"
            "+++ b/tests/product/test_service.py\n"
            "@@ -1,2 +1,3 @@\n"
            "+# waitlist tests\n"
        ),
        "truncated": False,
    }


def test_evidence_agent_enforces_strict_read_only_least_privilege(monkeypatch):
    tool_names = {t.__name__ for t in agents.evidence_agent.tools}
    assert tool_names == {"list_repo_files", "read_repo_file"}
    assert not (tool_names & evidence.FORBIDDEN_EVIDENCE_TOOLS)

    # Runtime guardrail must reject any write tool or scanner added to EvidenceAgent.
    monkeypatch.setattr(
        evidence.evidence_agent,
        "tools",
        [*agents.READ_TOOLS, tools.write_product_file],
    )
    with pytest.raises(RuntimeError, match="forbidden tools"):
        evidence._assert_evidence_agent_least_privilege()

    monkeypatch.setattr(
        evidence.evidence_agent,
        "tools",
        [*agents.READ_TOOLS, tools.write_run_evidence],
    )
    with pytest.raises(RuntimeError, match="forbidden tools"):
        evidence._assert_evidence_agent_least_privilege()


def test_write_run_evidence_blocks_path_traversal_and_protected_files():
    traversal_cases = [
        ("CR-001/../../docs", "REQUIREMENTS.md"),
        ("CR-001/../CR-002", "traceability.md"),
        ("../campusflow", "service.py"),
        ("campusflow", "service.py"),
        ("CR-001", "../outside.md"),
        ("CR-001", "sub/file.md"),
        ("CR-001", ".env.txt"),
        ("CR-001", "hack.py"),
    ]
    for bad_id, bad_name in traversal_cases:
        res = tools.write_run_evidence(bad_id, bad_name, "blocked")
        assert res["ok"] is False, f"Expected failure for ({bad_id!r}, {bad_name!r})"

    protected_files = [
        "factory-state.json",
        "00-change-request.md",
        "03-human-plan-decision.json",
        "08-human-review-decisions.json",
        "12-release-decision.json",
        "human-requirements-decision.json",
    ]
    for protected in protected_files:
        res = tools.write_run_evidence("CR-001", protected, '{"tampered": true}')
        assert res["ok"] is False, f"Expected overwrite block for {protected!r}"
        assert "protected" in res["error"]


def test_complete_run_generates_traceability_and_factory_run_and_transitions_state(
    tmp_path: Path,
):
    run_dir = _prepare_complete_run(tmp_path, "CR-001")
    captured: dict = {}

    async def fake_runner(agent, prompt, initial_state):
        captured["agent_name"] = agent.name
        captured["initial_state"] = initial_state
        captured["prompt"] = prompt
        return (
            "All artifacts 00-08 verified with PASS verification and PASS security.\n"
            "ADVISORY_RECOMMENDATION: READY"
        )

    result = asyncio.run(
        evidence.run_evidence_packaging(
            "CR-001",
            runs_dir=tmp_path,
            agent_runner=fake_runner,
            diff_provider=_sample_diff_provider,
            run_evidence_agent=True,
        )
    )

    assert captured["agent_name"] == "EvidenceAgent"
    assert captured["initial_state"] is None
    assert result["ok"] is True
    assert result["release_readiness"] == "READY"
    assert result["source_status"] == "EVIDENCE_PACKAGING"
    assert result["status"] == "AWAITING_RELEASE_GATE"

    # Contract strictly emits factory-run.json and traceability.md (no evidence-summary.md).
    factory_run_path = run_dir / "factory-run.json"
    traceability_path = run_dir / "traceability.md"
    assert factory_run_path.is_file()
    assert traceability_path.is_file()
    assert not (run_dir / "evidence-summary.md").exists()

    summary = json.loads(factory_run_path.read_text(encoding="utf-8"))
    assert summary["change_id"] == "CR-001"
    assert summary["mode"] == "agent"
    assert summary["factory_status"] == "AWAITING_RELEASE_GATE"
    assert summary["release_readiness"] == "READY"
    assert summary["blocking_reasons"] == []
    assert summary["iterations"] == 0
    assert summary["artifacts"]["missing_required"] == []
    assert summary["verification"]["effective_overall"] == "PASS"
    assert summary["verification"]["initial"]["pytest_summary"] == "67 passed, 1 xfailed in 0.45s"
    assert summary["verification"]["initial"]["ruff_passed"] is True
    assert summary["review"]["initial_report"]["findings"]["must_fix"] == 0
    assert summary["security"]["overall"] == "PASS"
    assert summary["security"]["severity_counts"]["CRITICAL"] == 0
    assert summary["human_gates"]["requirements"]["verified"] is True
    assert summary["human_gates"]["plan"]["verified"] is True
    assert summary["human_gates"]["review"]["verified"] is True
    assert summary["human_gates"]["release"]["state_status"] == "PENDING"
    assert summary["code_and_tests"]["code_files"] == ["campusflow/service.py"]
    assert summary["code_and_tests"]["test_files"] == ["tests/product/test_service.py"]
    assert summary["evidence_agent"]["executed"] is True
    assert summary["evidence_agent"]["advisory_recommendation"] == "READY"

    traceability_text = traceability_path.read_text(encoding="utf-8")
    assert (
        "| Requirement / AC | Change Task | Code | Test | "
        "Review/Security evidence | Human decision |"
    ) in traceability_text
    assert "`AC-CR001.1`" in traceability_text
    assert "`AC-CR001.5`" in traceability_text
    assert "`campusflow/service.py`" in traceability_text
    assert "`tests/product/test_service.py`" in traceability_text
    assert "## EvidenceAgent Advisory Summary" in traceability_text
    assert "ADVISORY_RECOMMENDATION: READY" in traceability_text

    # State transitioned coherently via transition_state (never auto-merged).
    state = load_state("CR-001", runs_dir=tmp_path)
    assert state["status"] == "AWAITING_RELEASE_GATE"
    assert state["evidence"] == "READY"
    assert state["human_gates"]["release"] == "PENDING"


def test_deterministic_only_mode_skips_evidence_agent_and_stays_auditable(tmp_path: Path):
    run_dir = _prepare_complete_run(tmp_path, "CR-001")

    async def should_not_call_llm(agent, prompt, initial_state):
        raise AssertionError("EvidenceAgent must not be invoked in --deterministic-only mode")

    result = asyncio.run(
        evidence.run_evidence_packaging(
            "CR-001",
            runs_dir=tmp_path,
            agent_runner=should_not_call_llm,
            diff_provider=_sample_diff_provider,
            run_evidence_agent=False,
        )
    )

    assert result["ok"] is True
    assert result["mode"] == "deterministic-only"
    assert result["status"] == "AWAITING_RELEASE_GATE"
    summary = json.loads((run_dir / "factory-run.json").read_text(encoding="utf-8"))
    assert summary["evidence_agent"]["executed"] is False
    assert summary["evidence_agent"]["advisory_recommendation"] == "SKIPPED"
    traceability_text = (run_dir / "traceability.md").read_text(encoding="utf-8")
    assert "_Skipped (--deterministic-only mode)._" in traceability_text


def test_review_gate_markdown_requirement_matches_f32_contract(tmp_path: Path):
    # Case 1: direct approve_gate approval (JSON only) must NOT trigger a false NOT_READY.
    run_dir = _prepare_complete_run(tmp_path, "CR-001", use_f32_review_decisions=False)
    assert not (run_dir / "08-human-review-decisions.md").exists()

    res_direct = asyncio.run(
        evidence.run_evidence_packaging(
            "CR-001",
            runs_dir=tmp_path,
            diff_provider=_sample_diff_provider,
            run_evidence_agent=False,
        )
    )
    assert res_direct["ok"] is True
    assert res_direct["release_readiness"] == "READY"
    summary_direct = json.loads((run_dir / "factory-run.json").read_text(encoding="utf-8"))
    review_md_entry = summary_direct["artifacts"]["inventory"]["08-human-review-decisions.md"]
    assert review_md_entry["required"] is False

    # Case 2: F3.2 review triage JSON references markdown report, but .md is deleted -> NOT_READY.
    run_dir_f32 = _prepare_complete_run(tmp_path, "CR-003", use_f32_review_decisions=True)
    (run_dir_f32 / "08-human-review-decisions.md").unlink()

    res_missing_md = asyncio.run(
        evidence.run_evidence_packaging(
            "CR-003",
            runs_dir=tmp_path,
            diff_provider=_sample_diff_provider,
            run_evidence_agent=False,
        )
    )
    assert res_missing_md["ok"] is False
    assert "08-human-review-decisions.md" in res_missing_md["missing_required_artifacts"]
    assert load_state("CR-003", runs_dir=tmp_path)["status"] == "EVIDENCE_PACKAGING"


def test_fix_and_rereview_cycle_is_reconstructed_accurately(tmp_path: Path):
    run_dir = _prepare_complete_run(
        tmp_path,
        "CR-001",
        include_fix_cycle=True,
        rereview_verdict="ALL_MUST_FIX_RESOLVED",
    )

    result = asyncio.run(
        evidence.run_evidence_packaging(
            "CR-001",
            runs_dir=tmp_path,
            diff_provider=_sample_diff_provider,
            run_evidence_agent=False,
        )
    )
    assert result["ok"] is True
    assert result["status"] == "AWAITING_RELEASE_GATE"

    summary = json.loads((run_dir / "factory-run.json").read_text(encoding="utf-8"))
    assert summary["iterations"] == 1
    assert summary["verification"]["effective_source"] == "10-reverification.txt"
    assert summary["verification"]["reverification"]["overall"] == "PASS"
    assert summary["review"]["rereview"]["verdict"] == "ALL_MUST_FIX_RESOLVED"
    assert summary["artifacts"]["inventory"]["09-fix-report.md"]["required"] is True
    assert summary["artifacts"]["inventory"]["10-reverification.txt"]["required"] is True
    assert summary["artifacts"]["inventory"]["11-rereview.md"]["required"] is True

    traceability_text = (run_dir / "traceability.md").read_text(encoding="utf-8")
    assert "`09-fix-report.md`" in traceability_text
    assert "`10-reverification.txt`: PASS" in traceability_text
    assert "`11-rereview.md` (ALL_MUST_FIX_RESOLVED)" in traceability_text

    # Remaining MUST FIX in 11-rereview.md must block release readiness.
    _prepare_complete_run(
        tmp_path,
        "CR-002",
        include_fix_cycle=True,
        rereview_verdict="REMAINING_MUST_FIX",
    )
    blocked = asyncio.run(
        evidence.run_evidence_packaging(
            "CR-002",
            runs_dir=tmp_path,
            diff_provider=_sample_diff_provider,
            run_evidence_agent=False,
        )
    )
    assert blocked["ok"] is False
    assert blocked["release_readiness"] == "NOT_READY"
    assert any("REMAINING_MUST_FIX" in reason for reason in blocked["blocking_reasons"])
    assert load_state("CR-002", runs_dir=tmp_path)["status"] == "EVIDENCE_PACKAGING"


def test_ambiguous_cr005_run_never_fabricates_data_metrics_or_approvals(tmp_path: Path):
    run_dir = init_run("CR-005", runs_dir=tmp_path)
    (run_dir / "01-intake-report.md").write_text(
        "# Intake Report: CR-005\n"
        "Ambiguous priority criteria.\n"
        "RECOMMENDATION: HUMAN_CLARIFICATION_REQUIRED\n",
        encoding="utf-8",
    )
    transition_state(
        "CR-005",
        "CLARIFICATION_REQUIRED",
        gate_updates={"requirements": "CLARIFICATION_REQUIRED"},
        runs_dir=tmp_path,
    )

    result = asyncio.run(
        evidence.run_evidence_packaging(
            "CR-005",
            runs_dir=tmp_path,
            diff_provider=lambda: {"ok": True, "diff": "", "truncated": False},
            run_evidence_agent=False,
        )
    )

    assert result["ok"] is False
    assert result["release_readiness"] == "NOT_READY"
    assert result["status"] == "CLARIFICATION_REQUIRED"
    assert load_state("CR-005", runs_dir=tmp_path)["status"] == "CLARIFICATION_REQUIRED"

    summary = json.loads((run_dir / "factory-run.json").read_text(encoding="utf-8"))
    assert summary["factory_status"] == "CLARIFICATION_REQUIRED"
    assert summary["release_readiness"] == "NOT_READY"
    assert summary["iterations"] == 0

    # Zero fabricated verification/review/security metrics.
    assert summary["verification"]["state_verdict"] == "NOT_RUN"
    assert summary["verification"]["effective_overall"] == "NOT_RUN"
    assert summary["verification"]["initial"]["present"] is False
    assert summary["review"]["state_verdict"] == "NOT_RUN"
    assert summary["review"]["initial_report"]["present"] is False
    assert summary["review"]["initial_report"]["findings"] is None
    assert summary["review"]["human_triage"]["present"] is False
    assert summary["review"]["human_triage"]["gate_decision"] == "PENDING"
    assert summary["security"]["state_verdict"] == "NOT_RUN"
    assert summary["security"]["present"] is False
    assert summary["security"]["overall"] == "NOT_RUN"
    assert summary["security"]["severity_counts"] is None

    # Zero fabricated approvals.
    assert summary["human_gates"]["requirements"]["state_status"] == "CLARIFICATION_REQUIRED"
    assert summary["human_gates"]["requirements"]["verified"] is False
    for gate in ("plan", "review", "release"):
        assert summary["human_gates"][gate]["state_status"] == "PENDING"
        assert summary["human_gates"][gate]["evidence_file"] is None
        assert summary["human_gates"][gate]["recorded_decision"] is None
        assert summary["human_gates"][gate]["verified"] is False

    assert "human-requirements-decision.json" in summary["artifacts"]["missing_required"]
    assert "02-plan.md" in summary["artifacts"]["missing_required"]
    assert "05-verification.txt" in summary["artifacts"]["missing_required"]

    traceability_text = (run_dir / "traceability.md").read_text(encoding="utf-8")
    assert "RELEASE_READINESS: NOT_READY" in traceability_text
    assert "CLARIFICATION_REQUIRED" in traceability_text
    assert "NOT_RUN" in traceability_text
    assert "`MISSING`" in traceability_text

    # Defense-in-depth: forged requirements=APPROVED without PO decision JSON still cannot verify.
    forged = load_state("CR-005", runs_dir=tmp_path)
    forged["status"] = "PLANNING"
    forged["human_gates"]["requirements"] = "APPROVED"
    save_state("CR-005", forged, runs_dir=tmp_path)

    forged_gates = evidence.collect_human_gate_evidence(
        "CR-005", forged, run_dir, runs_dir=tmp_path
    )
    assert forged_gates["requirements"]["verified"] is False


def test_incomplete_or_security_blocked_run_cannot_transition_to_release_gate(tmp_path: Path):
    _prepare_complete_run(tmp_path, "CR-001", security_overall="BLOCKED")

    result = asyncio.run(
        evidence.run_evidence_packaging(
            "CR-001",
            runs_dir=tmp_path,
            diff_provider=_sample_diff_provider,
            run_evidence_agent=False,
        )
    )

    assert result["ok"] is False
    assert result["release_readiness"] == "NOT_READY"
    assert result["status"] == "EVIDENCE_PACKAGING"
    assert any("Security gate" in reason for reason in result["blocking_reasons"])
    assert load_state("CR-001", runs_dir=tmp_path)["status"] == "EVIDENCE_PACKAGING"


def test_run_factory_integrates_evidence_packaging_and_pauses_before_release_gate(
    tmp_path: Path,
):
    run_dir = _prepare_complete_run(tmp_path, "CR-001")
    called: list[str] = []

    async def fake_runner(agent, prompt, initial_state):
        called.append(agent.name)
        return "Consolidated all artifacts cleanly.\nADVISORY_RECOMMENDATION: READY"

    res = asyncio.run(
        run_factory(
            "CR-001",
            runs_dir=tmp_path,
            agent_runner=fake_runner,
            diff_provider=_sample_diff_provider,
        )
    )

    assert called == ["EvidenceAgent"]
    assert "evidence_packaging" in res["executed_steps"]
    assert res["status"] == "AWAITING_RELEASE_GATE"
    assert res["paused"] is True
    assert res["waiting_gate"] == "release"
    assert res["review_artifact"].endswith("traceability.md")
    assert "approve_gate.py CR-001 release APPROVED" in res["next_action"]
    assert (run_dir / "factory-run.json").is_file()
    assert (run_dir / "traceability.md").is_file()
    # Must never auto-merge or advance to READY_FOR_HUMAN_MERGE.
    assert load_state("CR-001", runs_dir=tmp_path)["status"] == "AWAITING_RELEASE_GATE"


def test_run_evidence_cli_exit_codes_and_flags(tmp_path: Path, capsys):
    _prepare_complete_run(tmp_path, "CR-001")
    code_ok = run_evidence_cli.main(
        ["CR-001", "--deterministic-only"],
        runs_dir=tmp_path,
        diff_provider=_sample_diff_provider,
    )
    assert code_ok == 0
    payload_ok = json.loads(capsys.readouterr().out)
    assert payload_ok["release_readiness"] == "READY"
    assert payload_ok["status"] == "AWAITING_RELEASE_GATE"

    # Incomplete CR-005 returns exit code 1 (NOT_READY) without fabricating evidence.
    init_run("CR-005", runs_dir=tmp_path)
    transition_state(
        "CR-005",
        "CLARIFICATION_REQUIRED",
        gate_updates={"requirements": "CLARIFICATION_REQUIRED"},
        runs_dir=tmp_path,
    )
    code_not_ready = run_evidence_cli.main(
        ["CR-005", "--deterministic-only"],
        runs_dir=tmp_path,
        diff_provider=lambda: {"ok": True, "diff": "", "truncated": False},
    )
    assert code_not_ready == 1
    payload_not_ready = json.loads(capsys.readouterr().out)
    assert payload_not_ready["release_readiness"] == "NOT_READY"
    assert payload_not_ready["status"] == "CLARIFICATION_REQUIRED"

    with pytest.raises(SystemExit, match="Unknown flag"):
        run_evidence_cli.main(["CR-001", "--bogus"], runs_dir=tmp_path)
