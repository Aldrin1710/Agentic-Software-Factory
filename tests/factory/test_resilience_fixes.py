from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from factory_app import orchestrator
from factory_app.agents import coder_agent
from factory_app.gates import record_gate_decision
from factory_app.orchestrator import RateLimitExhaustedError, run_adk_agent, run_coder
from factory_app.review_cycle import record_human_review_decisions, run_fix_cycle
from factory_app.state import init_run, load_state, transition_state
from scripts import run_ui


class _DummyAgent:
    name = "DummyAgent"
    output_key = "dummy_out"


def _seed_fake_product_tree(repo_root: Path) -> tuple[Path, Path]:
    prod_dir = repo_root / "campusflow"
    test_dir = repo_root / "tests" / "product"
    prod_dir.mkdir(parents=True, exist_ok=True)
    test_dir.mkdir(parents=True, exist_ok=True)

    service_py = prod_dir / "service.py"
    test_service_py = test_dir / "test_service.py"
    service_py.write_text("class CampusFlowService:\n    pass\n", encoding="utf-8")
    test_service_py.write_text("def test_baseline():\n    assert True\n", encoding="utf-8")
    return service_py, test_service_py


def test_coder_agent_429_mid_turn_rolls_back_product_and_test_files_before_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_repo = tmp_path / "repo"
    runs_dir = tmp_path / "runs"
    service_py, test_service_py = _seed_fake_product_tree(fake_repo)
    original_service = service_py.read_text(encoding="utf-8")
    original_tests = test_service_py.read_text(encoding="utf-8")

    init_run("CR-001", runs_dir=runs_dir)
    transition_state("CR-001", "IMPLEMENTING", runs_dir=runs_dir)

    async def fake_sleep(_seconds: float) -> None:
        return None

    attempts = 0

    async def flaky_coder_once(_agent: Any, _prompt: str, _initial_state: dict | None) -> str:
        nonlocal attempts
        attempts += 1
        orphan_test = fake_repo / "tests" / "product" / "test_orphan_partial.py"
        orphan_mod = fake_repo / "campusflow" / "subpkg" / "partial_helper.py"

        if attempts == 1:
            # Simulate partial mid-turn edits + new files right before hitting Gemini 429
            service_py.write_text(
                original_service + "\n    def get_summary(self):\n        return {'v': 1}\n",
                encoding="utf-8",
            )
            test_service_py.write_text(
                original_tests + "\ndef test_get_summary():\n    assert True\n",
                encoding="utf-8",
            )
            orphan_test.write_text("def test_half_written():\n    assert True\n", encoding="utf-8")
            orphan_mod.parent.mkdir(parents=True, exist_ok=True)
            orphan_mod.write_text("PARTIAL = True\n", encoding="utf-8")
            raise RuntimeError("429 RESOURCE_EXHAUSTED: quota exceeded, retry in 1s")

        # Attempt 2 MUST see a clean rolled-back tree (preventing duplicate F811 definitions)
        assert service_py.read_text(encoding="utf-8") == original_service
        assert test_service_py.read_text(encoding="utf-8") == original_tests
        assert not orphan_test.exists()
        assert not orphan_mod.exists()
        assert not orphan_mod.parent.exists()

        service_py.write_text(
            original_service + "\n    def get_summary(self):\n        return {'ok': True}\n",
            encoding="utf-8",
        )
        test_service_py.write_text(
            original_tests + "\ndef test_get_summary():\n    assert True\n",
            encoding="utf-8",
        )
        return "## Summary of Changes Mapped to Approved Plan\nImplemented summary cleanly."

    monkeypatch.setattr(orchestrator, "REPO_ROOT", fake_repo)
    monkeypatch.setattr(orchestrator, "RATE_LIMIT_STATE_PATH", tmp_path / "rl.json")
    monkeypatch.setattr(orchestrator.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(orchestrator, "_run_adk_agent_once", flaky_coder_once)
    monkeypatch.setenv("GEMINI_MIN_REQUEST_INTERVAL_SEC", "0.0")
    monkeypatch.setenv("GEMINI_RETRY_ATTEMPTS", "3")
    monkeypatch.setenv("GEMINI_RETRY_BASE_DELAY", "0.1")

    result = asyncio.run(
        run_adk_agent(
            coder_agent,
            "implement CR-001",
            None,
            change_id="CR-001",
            runs_dir=runs_dir,
            stage="coder",
        )
    )

    assert attempts == 2
    assert "Implemented summary cleanly." in result
    assert service_py.read_text(encoding="utf-8").count("def get_summary") == 1
    assert test_service_py.read_text(encoding="utf-8").count("def test_get_summary") == 1
    assert not (fake_repo / "tests" / "product" / "test_orphan_partial.py").exists()
    assert load_state("CR-001", runs_dir=runs_dir)["metrics"]["rate_limit_retries"] == 1


def test_fix_stage_503_exhaustion_rolls_back_tree_before_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_repo = tmp_path / "repo"
    runs_dir = tmp_path / "runs"
    service_py, test_service_py = _seed_fake_product_tree(fake_repo)
    original_service = service_py.read_text(encoding="utf-8")
    original_tests = test_service_py.read_text(encoding="utf-8")

    init_run("CR-001", runs_dir=runs_dir)
    transition_state("CR-001", "FIX_IN_PROGRESS", runs_dir=runs_dir)

    async def fake_sleep(_seconds: float) -> None:
        return None

    async def always_503(_agent: Any, _prompt: str, _initial_state: dict | None) -> str:
        service_py.write_text("# DIRTY PARTIAL EDIT\n", encoding="utf-8")
        (fake_repo / "tests" / "product" / "test_dirty.py").write_text("x = 1\n", encoding="utf-8")
        raise RuntimeError("503 UNAVAILABLE: model experiencing high demand")

    monkeypatch.setattr(orchestrator, "REPO_ROOT", fake_repo)
    monkeypatch.setattr(orchestrator, "RATE_LIMIT_STATE_PATH", tmp_path / "rl.json")
    monkeypatch.setattr(orchestrator.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(orchestrator, "_run_adk_agent_once", always_503)
    monkeypatch.setenv("GEMINI_MIN_REQUEST_INTERVAL_SEC", "0.0")
    monkeypatch.setenv("GEMINI_RETRY_ATTEMPTS", "2")
    monkeypatch.setenv("GEMINI_RETRY_BASE_DELAY", "0.0")

    with pytest.raises(RateLimitExhaustedError):
        asyncio.run(
            run_adk_agent(
                _DummyAgent(),
                "fix prompt",
                None,
                change_id="CR-001",
                runs_dir=runs_dir,
                stage="fix",
            )
        )

    assert service_py.read_text(encoding="utf-8") == original_service
    assert test_service_py.read_text(encoding="utf-8") == original_tests
    assert not (fake_repo / "tests" / "product" / "test_dirty.py").exists()
    state = load_state("CR-001", runs_dir=runs_dir)
    assert state["checkpoint"]["stage"] == "fix"
    assert state["checkpoint"]["reason"] == "RATE_LIMIT_429"


def test_run_coder_verification_recovery_places_priority_header_and_failed_checks_first(
    tmp_path: Path,
) -> None:
    runs_dir = tmp_path / "runs"
    run_dir = init_run("CR-001", runs_dir=runs_dir)
    (run_dir / "02-plan.md").write_text(
        "# Plan\n1. Update campusflow/service.py\n2. Add tests in tests/product/test_service.py\n",
        encoding="utf-8",
    )
    record_gate_decision("CR-001", "plan", "APPROVED", "Approved by Tech Lead", runs_dir=runs_dir)
    (run_dir / "05-verification.txt").write_text(
        "=== DETERMINISTIC VERIFICATION (INITIAL VERIFICATION) ===\n"
        "CHANGE_ID: CR-001\n"
        "OVERALL: FAIL\n\n"
        "--- CHECK 1: PASS (exit=0) ---\n"
        "$ python -m pytest -q\n"
        "STDOUT:\n"
        "135 passed — NOISY_PASSING_OUTPUT_MUST_BE_EXCLUDED\n\n"
        "--- CHECK 2: FAIL (exit=1) ---\n"
        "$ python -m ruff check campusflow tests factory_app scripts\n"
        "STDOUT:\n"
        "F821 Undefined name `missing_symbol` in campusflow/service.py:12:5\n",
        encoding="utf-8",
    )
    transition_state(
        "CR-001",
        "VERIFICATION_FAILED",
        extra_updates={"verification": "FAIL"},
        runs_dir=runs_dir,
    )

    captured_prompts: list[str] = []

    async def fake_runner(_agent: Any, prompt: str, _initial_state: dict | None) -> str:
        captured_prompts.append(prompt)
        return (
            "## Summary of Changes Mapped to Approved Plan\nFixed undefined symbol.\n\n"
            "## Exact Files Modified/Created\n- `campusflow/service.py`\n\n"
            "## Tests Added/Updated\n- `tests/product/test_service.py`\n\n"
            "## Remaining Risks or Blockers\n- None."
        )

    res = asyncio.run(run_coder("CR-001", runs_dir=runs_dir, agent_runner=fake_runner))
    assert res["status"] == "VERIFICATION_RUNNING"
    assert len(captured_prompts) == 1

    prompt = captured_prompts[0]
    assert prompt.startswith("=== VERIFICATION RECOVERY MODE")
    idx_recovery = prompt.index("VERIFICATION RECOVERY MODE")
    idx_fail_block = prompt.index("--- CHECK 2: FAIL (exit=1) ---")
    idx_cr = prompt.index("Change Request:")
    idx_plan = prompt.index("Approved Plan:")
    assert idx_recovery < idx_fail_block < idx_cr < idx_plan

    assert "NOISY_PASSING_OUTPUT_MUST_BE_EXCLUDED" not in prompt
    assert "--- CHECK 1: PASS" not in prompt
    assert "edit_product_file" in prompt
    assert "write_product_file" in prompt
    assert "ok: true" in prompt


def test_run_coder_and_fix_cycle_deterministically_sort_product_imports_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_repo = tmp_path / "repo"
    runs_dir = tmp_path / "runs"
    service_py, test_service_py = _seed_fake_product_tree(fake_repo)

    # Unsorted imports (I001) inside campusflow/ and tests/product/
    unsorted_service = "from pathlib import Path\nimport os\n\nX = (os.name, Path)\n"
    unsorted_test = "from campusflow.service import X\nimport pytest\n\nassert (pytest, X)\n"
    service_py.write_text(unsorted_service, encoding="utf-8")
    test_service_py.write_text(unsorted_test, encoding="utf-8")

    # Unsorted imports OUTSIDE campusflow/ and tests/product/ must never be touched
    outside_dir = fake_repo / "scripts"
    outside_dir.mkdir(parents=True, exist_ok=True)
    outside_py = outside_dir / "untouched.py"
    unsorted_outside = "import sys\nimport os\n\nY = (os.name, sys.version)\n"
    outside_py.write_text(unsorted_outside, encoding="utf-8")

    monkeypatch.setattr(orchestrator, "REPO_ROOT", fake_repo)

    run_dir = init_run("CR-001", runs_dir=runs_dir)
    (run_dir / "02-plan.md").write_text(
        "# Plan\nUpdate campusflow/service.py and tests/product/test_service.py\n",
        encoding="utf-8",
    )
    record_gate_decision("CR-001", "plan", "APPROVED", "Approved", runs_dir=runs_dir)

    async def noop_coder(_agent: Any, _prompt: str, _initial_state: dict | None) -> str:
        return (
            "## Summary of Changes Mapped to Approved Plan\nUpdated.\n\n"
            "## Exact Files Modified/Created\n- `campusflow/service.py`\n\n"
            "## Tests Added/Updated\n- `tests/product/test_service.py`\n\n"
            "## Remaining Risks or Blockers\n- None."
        )

    asyncio.run(run_coder("CR-001", runs_dir=runs_dir, agent_runner=noop_coder))

    sorted_service = service_py.read_text(encoding="utf-8")
    sorted_test = test_service_py.read_text(encoding="utf-8")
    assert sorted_service.index("import os") < sorted_service.index("from pathlib import Path")
    assert sorted_test.index("import pytest") < sorted_test.index("from campusflow.service")
    assert outside_py.read_text(encoding="utf-8") == unsorted_outside

    # Re-introduce unsorted imports and verify run_fix_cycle also normalizes I001 deterministically
    test_service_py.write_text(unsorted_test, encoding="utf-8")
    (run_dir / "05-verification.txt").write_text("OVERALL: PASS\n", encoding="utf-8")
    (run_dir / "06-review-report.md").write_text(
        "- MUST FIX: REV-001 Add boundary check.\n",
        encoding="utf-8",
    )
    transition_state(
        "CR-001",
        "AWAITING_HUMAN_REVIEW",
        extra_updates={"verification": "PASS", "review": "CHANGES_REQUESTED"},
        runs_dir=runs_dir,
    )
    record_human_review_decisions(
        "CR-001",
        [
            {
                "finding_id": "REV-001",
                "severity": "MUST FIX",
                "summary": "Add boundary check.",
                "decision": "ACCEPTED",
                "reason": "Required.",
                "source": "reviewer",
            }
        ],
        runs_dir=runs_dir,
    )

    async def fake_fix_runner(agent: Any, _prompt: str, _initial_state: dict | None) -> str:
        if getattr(agent, "name", "") == "CoderAgent":
            return "Applied boundary check."
        return "Verified.\nREREVIEW_VERDICT: ALL_MUST_FIX_RESOLVED"

    fix_res = asyncio.run(
        run_fix_cycle(
            "CR-001",
            runs_dir=runs_dir,
            agent_runner=fake_fix_runner,
            verifier=lambda: {"ok": True, "results": []},
            diff_provider=lambda: {"ok": True, "diff": ""},
        )
    )
    assert fix_res["ok"] is True
    sorted_test_after_fix = test_service_py.read_text(encoding="utf-8")
    assert sorted_test_after_fix.index("import pytest") < sorted_test_after_fix.index(
        "from campusflow.service"
    )
    assert outside_py.read_text(encoding="utf-8") == unsorted_outside


def test_run_ui_supports_optional_reload_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    default_args = run_ui._build_parser().parse_args([])
    assert default_args.reload is False

    reload_args = run_ui._build_parser().parse_args(["--reload", "--port", "8181"])
    assert reload_args.reload is True
    assert reload_args.port == 8181

    recorded_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def fake_uvicorn_run(*args: Any, **kwargs: Any) -> None:
        recorded_calls.append((args, kwargs))

    monkeypatch.setattr(run_ui.uvicorn, "run", fake_uvicorn_run)

    assert run_ui.main(["--reload", "--port", "8181"]) == 0
    assert len(recorded_calls) == 1
    call_args, call_kwargs = recorded_calls[0]
    assert call_args == ("factory_app.ui_server:app",)
    assert call_kwargs["reload"] is True
    assert call_kwargs["port"] == 8181
    assert str(run_ui.ROOT / "factory_app") in call_kwargs["reload_dirs"]
