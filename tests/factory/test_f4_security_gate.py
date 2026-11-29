from __future__ import annotations

import asyncio
import inspect
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory_app import agents, security, tools
from factory_app.gates import GateBlockedError, record_gate_decision, require_security_passed
from factory_app.state import init_run, load_state, save_state, transition_state
from scripts import run_security as run_security_cli


def _prepare_verified_run(
    tmp_path: Path,
    change_id: str = "CR-001",
    *,
    verification_ok: bool = True,
    write_verification_file: bool = True,
) -> Path:
    run_dir = init_run(change_id, runs_dir=tmp_path)
    (run_dir / "02-plan.md").write_text("# Plan\nUpdate service.py and tests.\n", encoding="utf-8")
    record_gate_decision(
        change_id,
        "plan",
        "APPROVED",
        "Plan approved by Tech Lead",
        runs_dir=tmp_path,
    )
    verdict = "PASS" if verification_ok else "FAIL"
    if write_verification_file:
        (run_dir / "05-verification.txt").write_text(
            f"=== DETERMINISTIC VERIFICATION ===\nCHANGE_ID: {change_id}\nOVERALL: {verdict}\n",
            encoding="utf-8",
        )
    transition_state(
        change_id,
        "INDEPENDENT_REVIEW" if verification_ok else "VERIFICATION_FAILED",
        extra_updates={"verification": verdict},
        runs_dir=tmp_path,
    )
    return run_dir


def _make_clean_scan_summary() -> dict:
    empty = {"CRITICAL": 0, "HIGH": 0, "MEDIUM": 0, "LOW": 0, "INFO": 0}
    scanners = {
        name: {
            "tool": name,
            "category": cat,
            "ok": True,
            "available": True,
            "status": "PASS",
            "blocks_flow": False,
            "command": name,
            "returncode": 0,
            "severity_counts": dict(empty),
            "findings": [],
            "error": None,
            "stderr": "",
        }
        for name, cat in (
            ("semgrep", "SAST"),
            ("pip-audit", "SCA"),
            ("gitleaks", "SECRET_SCAN"),
        )
    }
    return {
        "ok": True,
        "status": "PASS",
        "blocks_flow": False,
        "blocking_reasons": [],
        "missing_scanners": [],
        "severity_counts": dict(empty),
        "scanners": scanners,
    }


def test_security_agent_enforces_strict_least_privilege_and_adk_tool_signatures():
    tool_names = {t.__name__ for t in agents.security_agent.tools}
    expected = {
        "list_repo_files",
        "read_repo_file",
        "run_semgrep_scan",
        "run_pip_audit_scan",
        "run_gitleaks_scan",
    }
    forbidden = {
        tools.write_product_file.__name__,
        tools.edit_product_file.__name__,
        tools.write_run_evidence.__name__,
    }
    assert tool_names == expected
    assert not (tool_names & forbidden)

    # Ensure exposed security scanner signatures avoid tuple annotations/defaults for ADK/Gemini.
    for fn in (tools.run_semgrep_scan, tools.run_pip_audit_scan, tools.run_gitleaks_scan):
        sig = inspect.signature(fn)
        for param in sig.parameters.values():
            assert not isinstance(param.default, tuple)
            assert "tuple" not in str(param.annotation).lower()


def test_security_gate_runtime_check_rejects_write_tools(monkeypatch):
    monkeypatch.setattr(
        security.security_agent,
        "tools",
        [*agents.READ_TOOLS, tools.write_product_file],
    )
    with pytest.raises(RuntimeError, match="forbidden write tools"):
        security._assert_security_agent_least_privilege()


def test_security_review_blocked_when_verification_not_passed(tmp_path: Path):
    _prepare_verified_run(tmp_path, "CR-001", verification_ok=False)
    scanner_called = False

    def spy_scanner() -> dict:
        nonlocal scanner_called
        scanner_called = True
        return _make_clean_scan_summary()

    async def should_not_run(agent, prompt, initial_state):
        raise AssertionError("SecurityAgent must not run before Verification passes")

    with pytest.raises(GateBlockedError, match="verification has not passed"):
        asyncio.run(
            security.run_security_review(
                "CR-001",
                runs_dir=tmp_path,
                agent_runner=should_not_run,
                scanner_runner=spy_scanner,
            )
        )
    assert scanner_called is False
    assert not (tmp_path / "CR-001" / "07-security-report.md").exists()


def test_security_review_blocked_when_verification_not_run_at_all(tmp_path: Path):
    run_dir = init_run("CR-001", runs_dir=tmp_path)
    (run_dir / "02-plan.md").write_text("# Plan\nUpdate service.\n", encoding="utf-8")
    record_gate_decision("CR-001", "plan", "APPROVED", "OK", runs_dir=tmp_path)

    with pytest.raises(GateBlockedError):
        asyncio.run(
            security.run_security_review(
                "CR-001",
                runs_dir=tmp_path,
                scanner_runner=_make_clean_scan_summary,
                run_security_agent=False,
            )
        )


def test_semgrep_scan_parses_blocking_high_nonblocking_warning_and_not_installed(monkeypatch):
    # 1. Tool not installed -> clean NOT_INSTALLED without fabricated results
    monkeypatch.setattr(tools, "_resolve_executable", lambda name: None)
    missing = tools.run_semgrep_scan()
    assert missing["status"] == "NOT_INSTALLED"
    assert missing["available"] is False
    assert missing["ok"] is False
    assert missing["findings"] == []

    # 2. Blocking ERROR/HIGH finding
    monkeypatch.setattr(tools, "_resolve_executable", lambda name: "/usr/local/bin/semgrep")
    semgrep_high_payload = {
        "results": [
            {
                "check_id": "python.lang.security.audit.formatted-sql-query",
                "path": "campusflow/repository.py",
                "start": {"line": 42},
                "extra": {
                    "severity": "ERROR",
                    "message": "Possible SQL injection via string formatting.",
                    "metadata": {},
                },
            }
        ],
        "errors": [],
    }
    monkeypatch.setattr(
        tools.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0,
            stdout=json.dumps(semgrep_high_payload),
            stderr="",
        ),
    )
    high_res = tools.run_semgrep_scan()
    assert high_res["status"] == "FAIL"
    assert high_res["blocks_flow"] is True
    assert high_res["severity_counts"]["HIGH"] == 1
    assert len(high_res["findings"]) == 1
    assert high_res["findings"][0]["file"] == "campusflow/repository.py"

    # 3. Non-blocking WARNING/MEDIUM finding
    semgrep_warn_payload = {
        "results": [
            {
                "check_id": "python.lang.best-practice.open-never-closed",
                "path": "scripts/show_run.py",
                "start": {"line": 8},
                "extra": {
                    "severity": "WARNING",
                    "message": "Consider using context manager.",
                    "metadata": {},
                },
            }
        ],
        "errors": [],
    }
    monkeypatch.setattr(
        tools.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0,
            stdout=json.dumps(semgrep_warn_payload),
            stderr="",
        ),
    )
    warn_res = tools.run_semgrep_scan()
    assert warn_res["status"] == "PASS"
    assert warn_res["ok"] is True
    assert warn_res["blocks_flow"] is False
    assert warn_res["severity_counts"]["MEDIUM"] == 1
    assert len(warn_res["findings"]) == 1


def test_pip_audit_scan_parses_vulnerabilities_and_missing_tool(monkeypatch):
    monkeypatch.setattr(tools, "_build_pip_audit_command", lambda: None)
    missing = tools.run_pip_audit_scan()
    assert missing["status"] == "NOT_INSTALLED"
    assert missing["available"] is False
    assert missing["findings"] == []

    monkeypatch.setattr(
        tools,
        "_build_pip_audit_command",
        lambda: ["pip-audit", "--format", "json", "--progress-spinner", "off"],
    )
    vuln_payload = {
        "dependencies": [
            {
                "name": "starlette",
                "version": "0.37.0",
                "vulns": [
                    {
                        "id": "GHSA-xxxx-yyyy-zzzz",
                        "aliases": ["CVE-2026-0001"],
                        "fix_versions": ["0.40.0"],
                        "description": "Multipart DoS vulnerability",
                    }
                ],
            }
        ],
        "fixes": [],
    }
    monkeypatch.setattr(
        tools.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=1,
            stdout=json.dumps(vuln_payload),
            stderr="",
        ),
    )
    res = tools.run_pip_audit_scan()
    assert res["status"] == "FAIL"
    assert res["blocks_flow"] is True
    assert res["severity_counts"]["HIGH"] == 1
    assert res["findings"][0]["rule_id"] == "GHSA-xxxx-yyyy-zzzz"
    assert res["findings"][0]["package"] == "starlette"

    # Runtime/network failure with exit=1 and empty stdout must report ERROR, never false PASS.
    monkeypatch.setattr(
        tools.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="requests.exceptions.ConnectionError: Failed to resolve pypi.org",
        ),
    )
    err_res = tools.run_pip_audit_scan()
    assert err_res["status"] == "ERROR"
    assert err_res["ok"] is False
    assert err_res["blocks_flow"] is True


def test_gitleaks_scan_blocks_on_real_secret_and_never_exposes_secret_value(monkeypatch):
    monkeypatch.setattr(tools, "_resolve_executable", lambda name: "/opt/homebrew/bin/gitleaks")
    raw_secret_value = "AIzaSyFAKE_DO_NOT_LEAK_THIS_SECRET_123456"
    gitleaks_payload = [
        {
            "RuleID": "gcp-api-key",
            "Description": "GCP API key detected",
            "File": "campusflow/api.py",
            "StartLine": 12,
            "Commit": "abcdef1234567890",
            "Secret": raw_secret_value,
            "Match": f"API_KEY = '{raw_secret_value}'",
        }
    ]

    def fake_run(command, **kwargs):
        # Return finding only on first pass, empty list on subsequent passes.
        if "--no-git" not in command:
            return SimpleNamespace(returncode=1, stdout=json.dumps(gitleaks_payload), stderr="")
        return SimpleNamespace(returncode=0, stdout="[]", stderr="")

    monkeypatch.setattr(tools.subprocess, "run", fake_run)
    res = tools.run_gitleaks_scan(targets=["campusflow"])

    assert res["status"] == "FAIL"
    assert res["ok"] is False
    assert res["blocks_flow"] is True
    assert res["severity_counts"]["CRITICAL"] == 1
    assert len(res["findings"]) == 1
    assert res["findings"][0]["secret"] == "[REDACTED]"
    assert raw_secret_value not in json.dumps(res)


def test_security_review_isolates_context_from_coder_and_passes_cleanly(tmp_path: Path):
    run_dir = _prepare_verified_run(tmp_path, "CR-003", verification_ok=True)
    # Plant a Coder report; SecurityAgent must NEVER receive it.
    (run_dir / "04-coder-report.md").write_text(
        "CODER_INTERNAL_REASONING_NEVER_LEAK_TO_SECURITY: trust me, it is secure!\n",
        encoding="utf-8",
    )

    captured: dict = {}

    async def fake_runner(agent, prompt, initial_state):
        captured["agent_name"] = agent.name
        captured["prompt"] = prompt
        captured["initial_state"] = initial_state
        return "# Security Analysis\nNO FINDINGS\n"

    result = asyncio.run(
        security.run_security_review(
            "CR-003",
            runs_dir=tmp_path,
            agent_runner=fake_runner,
            diff_provider=lambda: {"ok": True, "diff": "diff --git a/campusflow/service.py"},
            scanner_runner=_make_clean_scan_summary,
        )
    )

    assert captured["agent_name"] == "SecurityAgent"
    assert captured["initial_state"] is None
    assert "CODER_INTERNAL_REASONING_NEVER_LEAK_TO_SECURITY" not in captured["prompt"]
    assert "CR-003" in captured["prompt"]
    assert "diff --git a/campusflow/service.py" in captured["prompt"]
    assert "OVERALL: PASS" in captured["prompt"]
    assert "semgrep" in captured["prompt"]

    assert result["ok"] is True
    assert result["security"] == "PASS"
    assert result["blocks_flow"] is False
    assert result["status"] == "AWAITING_HUMAN_REVIEW"

    report_path = run_dir / "07-security-report.md"
    assert report_path.is_file()
    report_text = report_path.read_text(encoding="utf-8")
    assert "CHANGE_ID: CR-003" in report_text
    assert "OVERALL: PASS" in report_text
    assert "BLOCKS_FLOW: false" in report_text
    assert "## Deterministic Scanner Evidence" in report_text
    assert "## Independent SecurityAgent Review" in report_text

    state = load_state("CR-003", runs_dir=tmp_path)
    assert state["security"] == "PASS"
    assert state["status"] == "AWAITING_HUMAN_REVIEW"
    assert require_security_passed("CR-003", runs_dir=tmp_path) == report_path


def test_security_review_blocks_on_high_or_secret_even_if_llm_says_no_findings(tmp_path: Path):
    run_dir = _prepare_verified_run(tmp_path, "CR-002", verification_ok=True)
    blocking_scan = _make_clean_scan_summary()
    blocking_scan["ok"] = False
    blocking_scan["status"] = "BLOCKED"
    blocking_scan["blocks_flow"] = True
    blocking_scan["blocking_reasons"] = [
        "gitleaks: gitleaks reported 1 blocking finding(s)",
        "semgrep: semgrep reported 1 blocking finding(s)",
    ]
    blocking_scan["severity_counts"]["CRITICAL"] = 1
    blocking_scan["severity_counts"]["HIGH"] = 1
    blocking_scan["scanners"]["gitleaks"]["ok"] = False
    blocking_scan["scanners"]["gitleaks"]["status"] = "FAIL"
    blocking_scan["scanners"]["gitleaks"]["blocks_flow"] = True
    blocking_scan["scanners"]["gitleaks"]["returncode"] = 1
    blocking_scan["scanners"]["gitleaks"]["severity_counts"]["CRITICAL"] = 1
    blocking_scan["scanners"]["gitleaks"]["findings"] = [
        {
            "rule_id": "generic-api-key",
            "severity": "CRITICAL",
            "message": "Potential secret detected (secret redacted)",
            "file": "campusflow/api.py",
            "line": 9,
            "secret": "[REDACTED]",
        }
    ]
    blocking_scan["scanners"]["semgrep"]["ok"] = False
    blocking_scan["scanners"]["semgrep"]["status"] = "FAIL"
    blocking_scan["scanners"]["semgrep"]["blocks_flow"] = True
    blocking_scan["scanners"]["semgrep"]["severity_counts"]["HIGH"] = 1
    blocking_scan["scanners"]["semgrep"]["findings"] = [
        {
            "rule_id": "python.lang.security.audit.sqli",
            "severity": "HIGH",
            "message": "Unsanitized SQL query",
            "file": "campusflow/repository.py",
            "line": 22,
        }
    ]

    async def overly_optimistic_llm(agent, prompt, initial_state):
        return "NO FINDINGS"

    result = asyncio.run(
        security.run_security_review(
            "CR-002",
            runs_dir=tmp_path,
            agent_runner=overly_optimistic_llm,
            diff_provider=lambda: {"ok": True, "diff": ""},
            scanner_runner=lambda: blocking_scan,
        )
    )

    assert result["ok"] is False
    assert result["security"] == "BLOCKED"
    assert result["blocks_flow"] is True
    # Transitions to AWAITING_HUMAN_REVIEW so Human Gate 2 can triage and trigger Fix cycle.
    assert result["status"] == "AWAITING_HUMAN_REVIEW"

    state = load_state("CR-002", runs_dir=tmp_path)
    assert state["security"] == "BLOCKED"
    assert state["status"] == "AWAITING_HUMAN_REVIEW"

    report_text = (run_dir / "07-security-report.md").read_text(encoding="utf-8")
    assert "OVERALL: BLOCKED" in report_text
    assert "BLOCKS_FLOW: true" in report_text
    assert "generic-api-key" in report_text
    assert "python.lang.security.audit.sqli" in report_text

    # Release gate must be blocked when security is BLOCKED.
    with pytest.raises(GateBlockedError, match="Security gate has not passed"):
        require_security_passed("CR-002", runs_dir=tmp_path)


def test_security_review_handles_missing_scanner_as_incomplete_without_fabricating(tmp_path: Path):
    run_dir = _prepare_verified_run(tmp_path, "CR-001", verification_ok=True)
    incomplete_scan = _make_clean_scan_summary()
    incomplete_scan["ok"] = False
    incomplete_scan["status"] = "INCOMPLETE"
    incomplete_scan["missing_scanners"] = ["semgrep"]
    incomplete_scan["scanners"]["semgrep"] = {
        "tool": "semgrep",
        "category": "SAST",
        "ok": False,
        "available": False,
        "status": "NOT_INSTALLED",
        "blocks_flow": False,
        "command": "semgrep",
        "returncode": None,
        "severity_counts": {"CRITICAL": 0, "HIGH": 0, "MEDIUM": 0, "LOW": 0, "INFO": 0},
        "findings": [],
        "error": "semgrep is not installed in this environment",
        "stderr": "",
    }

    code = run_security_cli.main(
        ["CR-001", "--deterministic-only"],
        runs_dir=tmp_path,
        scanner_runner=lambda: incomplete_scan,
    )
    assert code == 1

    state = load_state("CR-001", runs_dir=tmp_path)
    assert state["security"] == "INCOMPLETE"

    report_text = (run_dir / "07-security-report.md").read_text(encoding="utf-8")
    assert "OVERALL: INCOMPLETE" in report_text
    assert "NOT_INSTALLED" in report_text
    assert "no findings fabricated" in report_text

    with pytest.raises(GateBlockedError):
        require_security_passed("CR-001", runs_dir=tmp_path)


def test_require_security_passed_rejects_forged_state_or_missing_report(tmp_path: Path):
    run_dir = _prepare_verified_run(tmp_path, "CR-001", verification_ok=True)
    state = load_state("CR-001", runs_dir=tmp_path)
    state["security"] = "PASS"
    save_state("CR-001", state, runs_dir=tmp_path)

    with pytest.raises(GateBlockedError, match="Missing security gate artifact"):
        require_security_passed("CR-001", runs_dir=tmp_path)

    (run_dir / "07-security-report.md").write_text(
        "# Security Gate Report (CR-001)\nOVERALL: BLOCKED\n",
        encoding="utf-8",
    )
    with pytest.raises(GateBlockedError, match="OVERALL: PASS"):
        require_security_passed("CR-001", runs_dir=tmp_path)
