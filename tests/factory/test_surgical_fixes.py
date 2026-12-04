from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest

from factory_app import orchestrator
from factory_app.evidence import run_evidence_packaging
from factory_app.gates import record_gate_decision
from factory_app.orchestrator import (
    CODER_CONTEXT_FILES,
    RateLimitExhaustedError,
    _get_min_request_interval_sec,
    run_adk_agent,
    run_coder,
    run_planner,
    select_coder_context_files,
)
from factory_app.review_cycle import record_human_review_decisions, run_fix_cycle
from factory_app.state import (
    REPO_ROOT,
    init_run,
    load_state,
    record_runtime_event,
    transition_state,
)


def _passing_verifier() -> dict:
    return {
        "ok": True,
        "results": [
            {
                "command": "python -m pytest -q",
                "returncode": 0,
                "stdout": "10 passed",
                "stderr": "",
            }
        ],
    }


def _passing_security_scanner() -> dict:
    empty_counts = {"CRITICAL": 0, "HIGH": 0, "MEDIUM": 0, "LOW": 0, "INFO": 0}
    scanners = {}
    for tool, category in (
        ("semgrep", "SAST"),
        ("pip-audit", "SCA"),
        ("gitleaks", "SECRET_SCAN"),
    ):
        scanners[tool] = {
            "tool": tool,
            "category": category,
            "ok": True,
            "available": True,
            "status": "PASS",
            "blocks_flow": False,
            "command": tool,
            "returncode": 0,
            "severity_counts": dict(empty_counts),
            "findings": [],
            "error": None,
            "stderr": "",
        }
    return {
        "ok": True,
        "status": "PASS",
        "blocks_flow": False,
        "blocking_reasons": [],
        "missing_scanners": [],
        "severity_counts": dict(empty_counts),
        "scanners": scanners,
    }


class _DummyAgent:
    name = "DummyAgent"
    output_key = "dummy_out"


# --- Fix 1: 429 protection, proactive pacing, checkpointing & .env.example ---


def test_min_request_interval_defaults_for_pytest_and_runtime(monkeypatch):
    monkeypatch.delenv("GEMINI_MIN_REQUEST_INTERVAL_SEC", raising=False)
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "test_case")
    assert _get_min_request_interval_sec() == 0.0

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    assert _get_min_request_interval_sec() == 5.0

    monkeypatch.setenv("GEMINI_MIN_REQUEST_INTERVAL_SEC", "2.5")
    assert _get_min_request_interval_sec() == 2.5


def test_run_adk_agent_proactive_pacing_persists_timestamp(tmp_path: Path, monkeypatch):
    state_file = tmp_path / "rate_limit_state.json"
    state_file.write_text(json.dumps({"last_request_ts": time.time()}), encoding="utf-8")

    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    async def fake_once(agent, prompt, initial_state):
        return "ok"

    monkeypatch.setattr(orchestrator, "RATE_LIMIT_STATE_PATH", state_file)
    monkeypatch.setattr(orchestrator.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(orchestrator, "_run_adk_agent_once", fake_once)
    monkeypatch.setenv("GEMINI_MIN_REQUEST_INTERVAL_SEC", "5.0")

    result = asyncio.run(run_adk_agent(_DummyAgent(), "hello", None))
    assert result == "ok"
    assert len(slept) == 1
    assert 0.0 < slept[0] <= 5.0
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert "last_request_ts" in saved


def test_run_adk_agent_429_exhaustion_records_checkpoint_without_corrupting_status(
    tmp_path: Path, monkeypatch
):
    init_run("CR-001", runs_dir=tmp_path)
    transition_state("CR-001", "PLANNING", runs_dir=tmp_path)

    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    async def always_429(agent, prompt, initial_state):
        raise RuntimeError("429 RESOURCE_EXHAUSTED: retry in 4s")

    monkeypatch.setattr(orchestrator, "RATE_LIMIT_STATE_PATH", tmp_path / "rl.json")
    monkeypatch.setattr(orchestrator.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(orchestrator, "_run_adk_agent_once", always_429)
    monkeypatch.setenv("GEMINI_MIN_REQUEST_INTERVAL_SEC", "0.0")
    monkeypatch.setenv("GEMINI_RETRY_ATTEMPTS", "3")
    monkeypatch.setenv("GEMINI_RETRY_BASE_DELAY", "1.0")

    with pytest.raises(RateLimitExhaustedError, match="scripts/run_planner.py CR-001"):
        asyncio.run(
            run_adk_agent(
                _DummyAgent(),
                "plan prompt",
                None,
                change_id="CR-001",
                runs_dir=tmp_path,
                stage="planner",
                resume_command="uv run python scripts/run_planner.py CR-001",
            )
        )

    assert len(slept) == 2
    assert all(delay >= 5.0 for delay in slept)  # retryDelay 4s + 1s + jitter

    state = load_state("CR-001", runs_dir=tmp_path)
    assert state["status"] == "PLANNING"
    assert state["metrics"]["rate_limit_retries"] == 2
    assert state["checkpoint"]["stage"] == "planner"
    assert state["checkpoint"]["reason"] == "RATE_LIMIT_429"
    assert "scripts/run_planner.py CR-001" in state["checkpoint"]["resume_command"]


def test_env_example_documents_rate_limit_settings():
    content = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    assert 'GEMINI_MIN_REQUEST_INTERVAL_SEC="5.0"' in content
    assert 'GEMINI_RETRY_ATTEMPTS="3"' in content
    assert 'GEMINI_RETRY_BASE_DELAY="2.0"' in content


# --- Fix 2: CR-005 resumption after PO clarification ---


def test_requirements_modified_transitions_to_planning_and_injects_po_policy(tmp_path: Path):
    run_dir = init_run("CR-005", runs_dir=tmp_path)
    (run_dir / "01-intake-report.md").write_text(
        "Ambiguous priority.\nRECOMMENDATION: HUMAN_CLARIFICATION_REQUIRED\n",
        encoding="utf-8",
    )
    transition_state(
        "CR-005",
        "CLARIFICATION_REQUIRED",
        gate_updates={"requirements": "CLARIFICATION_REQUIRED"},
        runs_dir=tmp_path,
    )

    record_gate_decision(
        "CR-005",
        "requirements",
        "MODIFIED",
        "Use strict FIFO waitlist ordering; no VIP priority.",
        runs_dir=tmp_path,
    )
    assert load_state("CR-005", runs_dir=tmp_path)["status"] == "PLANNING"

    captured_prompts: list[str] = []

    async def fake_runner(agent, prompt, initial_state):
        captured_prompts.append(prompt)
        return "# Plan\nUpdate campusflow/service.py and tests/product/test_service.py."

    result = asyncio.run(run_planner("CR-005", runs_dir=tmp_path, agent_runner=fake_runner))
    assert result["status"] == "AWAITING_PLAN_APPROVAL"
    assert len(captured_prompts) == 1
    assert "MODIFIED" in captured_prompts[0]
    assert "Use strict FIFO waitlist ordering; no VIP priority." in captured_prompts[0]


# --- Fix 3: VERIFICATION_FAILED recovery & bounded coder context ---


def test_select_coder_context_files_extracts_referenced_paths_with_fallback():
    plan = "Modify `campusflow/service.py` and add tests in `tests/product/test_service.py`."
    selected = select_coder_context_files(plan)
    assert selected == ("campusflow/service.py", "tests/product/test_service.py")

    fallback = select_coder_context_files("General refactor with no explicit file paths.")
    assert fallback == CODER_CONTEXT_FILES


def test_run_coder_recovers_from_verification_failed_and_scopes_context(tmp_path: Path):
    run_dir = init_run("CR-001", runs_dir=tmp_path)
    (run_dir / "02-plan.md").write_text(
        "# Plan\n1. Update campusflow/service.py\n2. Add test in tests/product/test_service.py\n",
        encoding="utf-8",
    )
    record_gate_decision("CR-001", "plan", "APPROVED", "Approved by TL", runs_dir=tmp_path)
    (run_dir / "05-verification.txt").write_text(
        "OVERALL: FAIL\nAssertionError: expected waitlist promotion\n",
        encoding="utf-8",
    )
    transition_state(
        "CR-001",
        "VERIFICATION_FAILED",
        extra_updates={"verification": "FAIL"},
        runs_dir=tmp_path,
    )

    captured_prompts: list[str] = []

    async def fake_runner(agent, prompt, initial_state):
        captured_prompts.append(prompt)
        return "# Coder Report\nFixed waitlist promotion."

    res = asyncio.run(run_coder("CR-001", runs_dir=tmp_path, agent_runner=fake_runner))
    assert res["status"] == "VERIFICATION_RUNNING"
    assert load_state("CR-001", runs_dir=tmp_path)["iterations"] == 1
    assert len(captured_prompts) == 1
    prompt = captured_prompts[0]
    assert prompt.startswith("VERIFICATION RECOVERY MODE")
    assert "edit_product_file" in prompt
    assert "AssertionError: expected waitlist promotion" in prompt
    assert prompt.index("AssertionError: expected waitlist promotion") < prompt.index(
        "Reference — Approved Plan:"
    )
    assert "--- campusflow/service.py ---" in prompt
    assert "--- tests/product/test_service.py ---" in prompt
    assert "--- campusflow/api.py ---" not in prompt


def test_extracted_stage_modules_are_reexported_from_orchestrator():
    from factory_app import coder, intake, planner

    assert intake.run_intake is orchestrator.run_intake
    assert planner.run_planner is orchestrator.run_planner
    assert planner.run_planning is orchestrator.run_planning
    assert coder.run_coder is orchestrator.run_coder


def test_coder_429_retry_performs_atomic_rollback_of_product_trees(tmp_path: Path, monkeypatch):
    fake_repo = tmp_path / "repo"
    (fake_repo / "campusflow").mkdir(parents=True)
    (fake_repo / "tests" / "product").mkdir(parents=True)
    service_file = fake_repo / "campusflow" / "service.py"
    service_file.write_text("ORIGINAL = 1\n", encoding="utf-8")
    temp_new_file = fake_repo / "tests" / "product" / "test_temp_orphan.py"

    monkeypatch.setattr(orchestrator, "REPO_ROOT", fake_repo)
    monkeypatch.setattr(orchestrator, "RATE_LIMIT_STATE_PATH", tmp_path / "rl.json")
    monkeypatch.setenv("GEMINI_MIN_REQUEST_INTERVAL_SEC", "0.0")
    monkeypatch.setenv("GEMINI_RETRY_ATTEMPTS", "2")
    monkeypatch.setenv("GEMINI_RETRY_BASE_DELAY", "0.0")

    attempts = 0
    seen_on_retry: list[tuple[str, bool]] = []

    class _FakeCoder:
        name = "CoderAgent"
        output_key = "coder_report"

    async def fake_once(agent, prompt, initial_state):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            service_file.write_text("ORIGINAL = 1\nDIRTY_PARTIAL = 2\n", encoding="utf-8")
            temp_new_file.write_text("# orphan\n", encoding="utf-8")
            raise RuntimeError("429 RESOURCE_EXHAUSTED: retry in 1s")
        seen_on_retry.append((service_file.read_text(encoding="utf-8"), temp_new_file.exists()))
        service_file.write_text("ORIGINAL = 1\nCLEAN_FINAL = 3\n", encoding="utf-8")
        return "# Coder Report\nDone."

    monkeypatch.setattr(orchestrator, "_run_adk_agent_once", fake_once)

    res = asyncio.run(run_adk_agent(_FakeCoder(), "implement", None, stage="coder"))
    assert "Done." in res
    assert attempts == 2
    assert seen_on_retry == [("ORIGINAL = 1\n", False)]
    assert service_file.read_text(encoding="utf-8") == "ORIGINAL = 1\nCLEAN_FINAL = 3\n"
    assert not temp_new_file.exists()


def test_verification_recovery_extracts_only_failed_blocks(tmp_path: Path):
    run_dir = init_run("CR-001", runs_dir=tmp_path)
    (run_dir / "02-plan.md").write_text(
        "# Plan\n1. Update campusflow/service.py\n",
        encoding="utf-8",
    )
    record_gate_decision("CR-001", "plan", "APPROVED", "Approved", runs_dir=tmp_path)
    (run_dir / "05-verification.txt").write_text(
        "OVERALL: FAIL\n"
        "--- CHECK 1: PASS (exit=0) ---\n$ pytest -q\n10 passed\n"
        "--- CHECK 2: FAIL (exit=1) ---\n$ ruff check\nF811 Redefinition of unused `foo`\n",
        encoding="utf-8",
    )
    transition_state(
        "CR-001",
        "VERIFICATION_FAILED",
        extra_updates={"verification": "FAIL"},
        runs_dir=tmp_path,
    )

    captured: list[str] = []

    async def fake_runner(agent, prompt, initial_state):
        captured.append(prompt)
        return "# Coder Report\nFixed F811."

    asyncio.run(run_coder("CR-001", runs_dir=tmp_path, agent_runner=fake_runner))
    assert len(captured) == 1
    prompt = captured[0]
    assert prompt.startswith("VERIFICATION RECOVERY MODE")
    assert "F811 Redefinition of unused `foo`" in prompt
    assert "--- CHECK 1: PASS" not in prompt


# --- Fix 4: history[], metrics, record_runtime_event & evidence timeline ---


def test_state_history_metrics_and_evidence_timeline(tmp_path: Path):
    run_dir = init_run("CR-001", runs_dir=tmp_path)
    (run_dir / "01-intake-report.md").write_text("RECOMMENDATION: PROCEED\n", encoding="utf-8")
    transition_state(
        "CR-001",
        "PLANNING",
        gate_updates={"requirements": "APPROVED"},
        actor="IntakeAgent",
        note="Intake cleared",
        runs_dir=tmp_path,
    )
    record_runtime_event(
        "CR-001",
        event_type="RATE_LIMIT_429",
        stage="planner",
        note="Simulated 429 retry",
        rate_limit_retries_delta=1,
        checkpoint={"stage": "planner", "reason": "RATE_LIMIT_429"},
        runs_dir=tmp_path,
    )
    transition_state(
        "CR-001",
        "VERIFICATION_RUNNING",
        extra_updates={"verification": "PASS"},
        actor="Verification",
        note="Baseline passed",
        runs_dir=tmp_path,
    )

    state = load_state("CR-001", runs_dir=tmp_path)
    assert state["status"] == "VERIFICATION_RUNNING"
    assert len(state["history"]) == 3
    assert state["history"][0]["from_status"] == "INTAKE_PENDING"
    assert state["history"][0]["to_status"] == "PLANNING"
    assert state["history"][1]["from_status"] == "PLANNING"
    assert state["history"][1]["to_status"] == "PLANNING"
    assert state["metrics"]["rate_limit_retries"] == 1
    assert state["metrics"]["verification_runs"] == 1
    assert state["metrics"]["verification_passes"] == 1

    asyncio.run(
        run_evidence_packaging(
            "CR-001",
            runs_dir=tmp_path,
            diff_provider=lambda: {"ok": True, "diff": ""},
            run_evidence_agent=False,
        )
    )
    factory_run = json.loads((run_dir / "factory-run.json").read_text(encoding="utf-8"))
    assert len(factory_run["timeline"]) == 3
    assert factory_run["metrics"]["rate_limit_retries"] == 1
    assert factory_run["metrics"]["verification_passes"] == 1

    traceability_md = (run_dir / "traceability.md").read_text(encoding="utf-8")
    assert "## Execution Timeline" in traceability_md
    assert "Intake cleared" in traceability_md
    assert "Simulated 429 retry" in traceability_md


# --- Fix 5: MODIFIED triage & security rescan in run_fix_cycle ---


def test_modified_must_fix_authorizes_fix_cycle_and_reruns_security_scanner(tmp_path: Path):
    run_dir = init_run("CR-001", runs_dir=tmp_path)
    (run_dir / "02-plan.md").write_text("# Plan\nUpdate service.", encoding="utf-8")
    record_gate_decision("CR-001", "plan", "APPROVED", "Plan approved", runs_dir=tmp_path)
    (run_dir / "05-verification.txt").write_text("OVERALL: PASS\n", encoding="utf-8")
    (run_dir / "06-review-report.md").write_text(
        "- MUST FIX: REV-001 Validate event capacity.\n",
        encoding="utf-8",
    )
    (run_dir / "07-security-report.md").write_text("OVERALL: BLOCKED\n", encoding="utf-8")
    transition_state(
        "CR-001",
        "AWAITING_HUMAN_REVIEW",
        extra_updates={
            "verification": "PASS",
            "review": "CHANGES_REQUESTED",
            "security": "BLOCKED",
        },
        runs_dir=tmp_path,
    )

    triage = record_human_review_decisions(
        "CR-001",
        [
            {
                "finding_id": "REV-001",
                "severity": "MUST FIX",
                "summary": "Validate event capacity.",
                "decision": "MODIFIED",
                "reason": "Fix with stricter boundary check <= 0.",
                "source": "reviewer",
            }
        ],
        runs_dir=tmp_path,
    )
    assert triage["status"] == "FIX_IN_PROGRESS"
    assert len(triage["accepted_must_fix"]) == 1

    scanner_calls = 0

    def fake_scanner() -> dict:
        nonlocal scanner_calls
        scanner_calls += 1
        return _passing_security_scanner()

    async def fake_runner(agent, prompt, initial_state):
        if agent.name == "CoderAgent":
            return "# Fix\nAdded capacity validation."
        return "# Re-review\nVerified.\nREREVIEW_VERDICT: ALL_MUST_FIX_RESOLVED"

    result = asyncio.run(
        run_fix_cycle(
            "CR-001",
            runs_dir=tmp_path,
            agent_runner=fake_runner,
            verifier=_passing_verifier,
            diff_provider=lambda: {"ok": True, "diff": "diff --git a/campusflow/service.py"},
            security_scanner=fake_scanner,
        )
    )
    assert result["ok"] is True
    assert result["security"] == "PASS"
    assert scanner_calls == 1
    assert load_state("CR-001", runs_dir=tmp_path)["security"] == "PASS"
    assert "OVERALL: PASS" in (run_dir / "07-security-report.md").read_text(encoding="utf-8")


# --- Fix 6: Release Gate consistency in --interactive mode ---
