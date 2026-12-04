from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from factory_app.orchestrator import RateLimitExhaustedError
from factory_app.ui_server import create_ui_app


def _seed_workspace(tmp_path: Path) -> tuple[Path, Path]:
    cr_dir = tmp_path / "change_requests"
    runs_dir = tmp_path / "runs"
    cr_dir.mkdir(parents=True, exist_ok=True)
    runs_dir.mkdir(parents=True, exist_ok=True)

    (cr_dir / "CR-001-waitlist.md").write_text(
        "# CR-001 — Event Waitlist\n\n"
        "## Goal\nQueue users when capacity is full.\n\n"
        "## Acceptance Criteria\n- AC-CR001.1: FIFO waitlist.\n",
        encoding="utf-8",
    )
    (cr_dir / "CR-005-ambiguous-priority.md").write_text(
        "# CR-005 — Priority Registration\n\n"
        "## Goal\nGive priority to important users on popular events.\n",
        encoding="utf-8",
    )
    return cr_dir, runs_dir


def _passing_verifier() -> dict[str, Any]:
    return {
        "ok": True,
        "results": [
            {
                "command": "python -m pytest -q",
                "returncode": 0,
                "stdout": "12 passed",
                "stderr": "",
            },
            {
                "command": "python -m ruff check",
                "returncode": 0,
                "stdout": "All checks passed!",
                "stderr": "",
            },
        ],
    }


def _passing_scanner() -> dict[str, Any]:
    return {
        "ok": True,
        "status": "PASS",
        "blocks_flow": False,
        "blocking_reasons": [],
        "missing_scanners": [],
        "severity_counts": {"CRITICAL": 0, "HIGH": 0, "MEDIUM": 0, "LOW": 0, "INFO": 0},
        "scanners": {
            "semgrep": {
                "category": "SAST",
                "status": "PASS",
                "available": True,
                "returncode": 0,
                "blocks_flow": False,
                "severity_counts": {"CRITICAL": 0, "HIGH": 0, "MEDIUM": 0, "LOW": 0, "INFO": 0},
                "findings": [],
            },
            "pip-audit": {
                "category": "SCA",
                "status": "PASS",
                "available": True,
                "returncode": 0,
                "blocks_flow": False,
                "severity_counts": {"CRITICAL": 0, "HIGH": 0, "MEDIUM": 0, "LOW": 0, "INFO": 0},
                "findings": [],
            },
            "gitleaks": {
                "category": "SECRET_SCAN",
                "status": "PASS",
                "available": True,
                "returncode": 0,
                "blocks_flow": False,
                "severity_counts": {"CRITICAL": 0, "HIGH": 0, "MEDIUM": 0, "LOW": 0, "INFO": 0},
                "findings": [],
            },
        },
    }


def _fake_diff_provider() -> dict[str, Any]:
    return {
        "ok": True,
        "diff": (
            "diff --git a/campusflow/service.py b/campusflow/service.py\n"
            "--- a/campusflow/service.py\n"
            "+++ b/campusflow/service.py\n"
            "@@ -1,2 +1,3 @@\n"
            "+# scoped service change\n"
        ),
        "truncated": False,
        "stderr": "",
    }


def test_root_html_and_static_assets_load(tmp_path: Path) -> None:
    cr_dir, runs_dir = _seed_workspace(tmp_path)
    app = create_ui_app(runs_dir=runs_dir, cr_dir=cr_dir)
    client = TestClient(app)

    root_resp = client.get("/")
    assert root_resp.status_code == 200
    assert "text/html" in root_resp.headers["content-type"]
    assert "Agentic Software Factory Control Panel" in root_resp.text
    assert "/static/styles.css" in root_resp.text
    assert "/static/app.js" in root_resp.text

    css_resp = client.get("/static/styles.css")
    assert css_resp.status_code == 200
    assert "--bg-canvas" in css_resp.text

    js_resp = client.get("/static/app.js")
    assert js_resp.status_code == 200
    assert "renderMarkdownSafe" in js_resp.text


def test_start_list_runs_read_artifacts_and_block_path_traversal(tmp_path: Path) -> None:
    cr_dir, runs_dir = _seed_workspace(tmp_path)
    secret_file = tmp_path / ".env"
    secret_file.write_text("GOOGLE_API_KEY=TOP_SECRET_DO_NOT_LEAK\n", encoding="utf-8")

    app = create_ui_app(runs_dir=runs_dir, cr_dir=cr_dir, diff_provider=_fake_diff_provider)
    client = TestClient(app)

    # Start CR-001 run
    create_resp = client.post("/api/runs", json={"change_id": "CR-001"})
    assert create_resp.status_code == 201
    assert create_resp.json()["state"]["status"] == "INTAKE_PENDING"

    # Re-starting an existing run must be blocked with 409
    dup_resp = client.post("/api/runs", json={"change_id": "CR-001"})
    assert dup_resp.status_code == 409

    # List runs
    list_resp = client.get("/api/runs")
    assert list_resp.status_code == 200
    runs = list_resp.json()["runs"]
    assert len(runs) == 1
    assert runs[0]["change_id"] == "CR-001"
    assert runs[0]["status"] == "INTAKE_PENDING"

    # Read run detail and legitimate artifacts
    detail_resp = client.get("/api/runs/CR-001")
    assert detail_resp.status_code == 200
    artifact_names = [a["name"] for a in detail_resp.json()["artifacts"]]
    assert "00-change-request.md" in artifact_names
    assert "factory-state.json" in artifact_names

    cr_art = client.get("/api/runs/CR-001/artifacts/00-change-request.md")
    assert cr_art.status_code == 200
    assert "Event Waitlist" in cr_art.json()["content"]

    state_art = client.get("/api/runs/CR-001/artifact", params={"name": "factory-state.json"})
    assert state_art.status_code == 200
    assert state_art.json()["parsed_json"]["change_id"] == "CR-001"

    # Path traversal & disallowed file attempts must be rejected
    traversal_attempts = [
        "../.env",
        "../../.env",
        "..\\..\\.env",
        "subdir/file.md",
        ".hidden.md",
        "script.py",
    ]
    for bad_name in traversal_attempts:
        resp = client.get("/api/runs/CR-001/artifact", params={"name": bad_name})
        assert resp.status_code == 400, f"Expected 400 for {bad_name!r}, got {resp.status_code}"
        assert "TOP_SECRET_DO_NOT_LEAK" not in resp.text

    encoded_resp = client.get("/api/runs/CR-001/artifacts/%2e%2e%2f.env")
    assert encoded_resp.status_code in {400, 404}
    assert "TOP_SECRET_DO_NOT_LEAK" not in encoded_resp.text

    # Symlink inside run directory pointing outside must be blocked
    symlink_path = runs_dir / "CR-001" / "leak.txt"
    symlink_path.symlink_to(secret_file)
    sym_resp = client.get("/api/runs/CR-001/artifacts/leak.txt")
    assert sym_resp.status_code == 400
    assert "TOP_SECRET_DO_NOT_LEAK" not in sym_resp.text


def test_create_new_change_request_and_gate_blocking_enforcement(tmp_path: Path) -> None:
    cr_dir, runs_dir = _seed_workspace(tmp_path)

    async def fake_agent_runner(_agent: Any, _prompt: str, _state: dict | None = None) -> str:
        return "UNEXPECTED_AGENT_CALL"

    app = create_ui_app(
        runs_dir=runs_dir,
        cr_dir=cr_dir,
        agent_runner=fake_agent_runner,
        verifier=_passing_verifier,
        scanner_runner=_passing_scanner,
        diff_provider=_fake_diff_provider,
    )
    client = TestClient(app)

    # Create a brand-new CR (e.g. surprise defense CR-006)
    new_cr_resp = client.post(
        "/api/change-requests",
        json={
            "change_id": "CR-006",
            "slug": "organizer-notes",
            "content": "# CR-006 — Organizer Notes\n\n## Goal\nAdd notes.\n",
            "start_run": True,
        },
    )
    assert new_cr_resp.status_code == 201
    assert (cr_dir / "CR-006-organizer-notes.md").is_file()
    assert (runs_dir / "CR-006" / "00-change-request.md").is_file()

    # Overwriting an existing CR must be rejected with 409
    overwrite_cr = client.post(
        "/api/change-requests",
        json={
            "change_id": "CR-001",
            "slug": "waitlist",
            "content": "# Attempted overwrite\n",
            "start_run": False,
        },
    )
    assert overwrite_cr.status_code == 409

    # Gate block 1: Running Planner before Intake produces 409
    assert client.post("/api/runs/CR-006/planner").status_code == 409

    # Gate block 2: Approving Plan before 02-plan.md exists produces 409
    plan_early = client.post(
        "/api/runs/CR-006/gates/plan",
        json={"decision": "APPROVED", "reason": "Premature approval"},
    )
    assert plan_early.status_code == 409
    assert plan_early.json()["error_code"] == "GATE_BLOCKED"

    # Gate block 3: Running Coder before Plan Gate approval produces 409
    coder_early = client.post("/api/runs/CR-006/coder")
    assert coder_early.status_code == 409
    assert "plan" in coder_early.json()["detail"].lower()

    # Gate block 4: Running Reviewer or Security before Verification passes produces 409
    assert client.post("/api/runs/CR-006/review").status_code == 409
    assert client.post("/api/runs/CR-006/security").status_code == 409

    # Gate block 5: Approving Release before readiness passes produces 409
    rel_early = client.post(
        "/api/runs/CR-006/release",
        json={"decision": "APPROVED", "reason": "Try bypass"},
    )
    assert rel_early.status_code == 409

    # Trying to bypass /release via generic /gates/release is rejected with 400
    bypass_gate = client.post(
        "/api/runs/CR-006/gates/release",
        json={"decision": "APPROVED", "reason": "Try generic endpoint"},
    )
    assert bypass_gate.status_code == 400


def test_full_step_by_step_human_gates_and_fix_cycle_flow(tmp_path: Path) -> None:
    cr_dir, runs_dir = _seed_workspace(tmp_path)

    review_call_count = 0

    async def scripted_agent_runner(
        agent: Any, _prompt: str, _initial_state: dict[str, Any] | None = None
    ) -> str:
        nonlocal review_call_count
        name = getattr(agent, "name", "")
        if name == "IntakeAgent":
            return (
                "# Intake Report\nAmbiguous priority rule.\n"
                "RECOMMENDATION: HUMAN_CLARIFICATION_REQUIRED"
            )
        if name == "PlannerAgent":
            return (
                "# Scoped Plan\n"
                "Update `campusflow/service.py` and `tests/product/test_service.py`."
            )
        if name == "CoderAgent":
            return (
                "## Summary of Changes Mapped to Approved Plan\nImplemented priority queue.\n\n"
                "## Exact Files Modified/Created\n- `campusflow/service.py`\n\n"
                "## Tests Added/Updated\n- `tests/product/test_service.py`\n\n"
                "## Remaining Risks or Blockers\n- None."
            )
        if name == "ReviewerAgent":
            review_call_count += 1
            if review_call_count == 1:
                return "- [MUST FIX] Missing negative test for non-priority tie-breaking."
            return "All accepted findings verified.\nREREVIEW_VERDICT: ALL_MUST_FIX_RESOLVED"
        return "ADVISORY_RECOMMENDATION: READY"

    app = create_ui_app(
        runs_dir=runs_dir,
        cr_dir=cr_dir,
        agent_runner=scripted_agent_runner,
        verifier=_passing_verifier,
        scanner_runner=_passing_scanner,
        diff_provider=_fake_diff_provider,
    )
    client = TestClient(app)

    # 1. Start CR-005
    assert client.post("/api/runs", json={"change_id": "CR-005"}).status_code == 201

    # 2. Intake stops at CLARIFICATION_REQUIRED
    intake_resp = client.post("/api/runs/CR-005/intake")
    assert intake_resp.status_code == 200
    assert intake_resp.json()["state"]["status"] == "CLARIFICATION_REQUIRED"

    # Planner and Plan Gate must be blocked while CLARIFICATION_REQUIRED
    assert client.post("/api/runs/CR-005/planner").status_code == 409
    assert (
        client.post(
            "/api/runs/CR-005/gates/plan",
            json={"decision": "APPROVED", "reason": "Blocked by clarification"},
        ).status_code
        == 409
    )

    # Empty reason on human gate must be rejected with 400
    assert (
        client.post(
            "/api/runs/CR-005/gates/requirements",
            json={"decision": "APPROVED", "reason": "   "},
        ).status_code
        == 400
    )

    # 2b. Product Owner resolves ambiguity on 'requirements' gate
    req_gate = client.post(
        "/api/runs/CR-005/gates/requirements",
        json={
            "decision": "APPROVED",
            "reason": "Server-side priority set with FIFO tie-breaker.",
            "recorded_by": "Product Owner",
        },
    )
    assert req_gate.status_code == 200
    assert req_gate.json()["state"]["status"] == "PLANNING"

    # 3. Planner generates 02-plan.md -> AWAITING_PLAN_APPROVAL
    plan_resp = client.post("/api/runs/CR-005/planner")
    assert plan_resp.status_code == 200
    assert plan_resp.json()["state"]["status"] == "AWAITING_PLAN_APPROVAL"

    # 4. Tech Lead approves 'plan' gate -> IMPLEMENTING
    plan_gate = client.post(
        "/api/runs/CR-005/gates/plan",
        json={
            "decision": "APPROVED",
            "reason": "Plan respects API -> Service -> Repository.",
            "recorded_by": "Tech Lead",
        },
    )
    assert plan_gate.status_code == 200
    assert plan_gate.json()["state"]["status"] == "IMPLEMENTING"

    # 5. Coder runs -> VERIFICATION_RUNNING
    coder_resp = client.post("/api/runs/CR-005/coder")
    assert coder_resp.status_code == 200
    assert coder_resp.json()["state"]["status"] == "VERIFICATION_RUNNING"

    # 6. Verification (deterministic_only) -> INDEPENDENT_REVIEW
    verif_resp = client.post(
        "/api/runs/CR-005/verification",
        json={"deterministic_only": True},
    )
    assert verif_resp.status_code == 200
    assert verif_resp.json()["state"]["verification"] == "PASS"
    assert verif_resp.json()["state"]["status"] == "INDEPENDENT_REVIEW"

    # 7. Reviewer & Security (deterministic_only)
    rev_resp = client.post("/api/runs/CR-005/review")
    assert rev_resp.status_code == 200
    assert rev_resp.json()["state"]["review"] == "CHANGES_REQUESTED"

    sec_resp = client.post("/api/runs/CR-005/security", json={"deterministic_only": True})
    assert sec_resp.status_code == 200
    assert sec_resp.json()["state"]["security"] == "PASS"
    assert sec_resp.json()["state"]["status"] == "AWAITING_HUMAN_REVIEW"

    # 8. Human Reviewer accepts MUST FIX -> FIX_IN_PROGRESS
    triage_fix = client.post(
        "/api/runs/CR-005/review-decisions",
        json={
            "approve_clean": False,
            "reason": "Accepting MUST FIX test gap for fix cycle.",
            "recorded_by": "Human Reviewer",
            "findings": [
                {
                    "finding_id": "REV-001",
                    "severity": "MUST FIX",
                    "decision": "ACCEPTED",
                    "summary": "Missing negative test for non-priority tie-breaking.",
                    "reason": "Required by NFR-02.",
                    "source": "reviewer",
                }
            ],
        },
    )
    assert triage_fix.status_code == 200
    assert triage_fix.json()["state"]["status"] == "FIX_IN_PROGRESS"

    # 9. Fix Cycle (09 -> 10 -> 11) -> returns to AWAITING_HUMAN_REVIEW with PASS
    fix_resp = client.post("/api/runs/CR-005/fix-cycle", json={"rerun_security": True})
    assert fix_resp.status_code == 200
    assert fix_resp.json()["state"]["status"] == "AWAITING_HUMAN_REVIEW"
    assert fix_resp.json()["state"]["review"] == "PASS"

    # 8b. Human Reviewer approves clean after re-review -> EVIDENCE_PACKAGING
    triage_clean = client.post(
        "/api/runs/CR-005/review-decisions",
        json={
            "approve_clean": True,
            "reason": "Verified 09, 10, and 11-rereview.md resolved all MUST FIX items.",
            "recorded_by": "Human Reviewer",
            "findings": [],
        },
    )
    assert triage_clean.status_code == 200
    assert triage_clean.json()["state"]["status"] == "EVIDENCE_PACKAGING"

    # 10. Evidence Packaging (deterministic_only) -> AWAITING_RELEASE_GATE
    evid_resp = client.post("/api/runs/CR-005/evidence", json={"deterministic_only": True})
    assert evid_resp.status_code == 200
    assert evid_resp.json()["state"]["status"] == "AWAITING_RELEASE_GATE"

    # 11a. Live Release Readiness Check (--check)
    check_resp = client.get("/api/runs/CR-005/release-check")
    assert check_resp.status_code == 200
    assert check_resp.json()["ready"] is True
    assert check_resp.json()["blockers"] == []

    # 11b. Release Manager approves -> READY_FOR_HUMAN_MERGE (auto_merge=False)
    rel_resp = client.post(
        "/api/runs/CR-005/release",
        json={
            "decision": "APPROVED",
            "reason": "All human gates, verification, security, and traceability verified.",
            "recorded_by": "Release Manager",
        },
    )
    assert rel_resp.status_code == 200
    assert rel_resp.json()["state"]["status"] == "READY_FOR_HUMAN_MERGE"
    assert rel_resp.json()["result"]["auto_merge"] is False

    # Terminal state protection: further automated stages are blocked with 409
    post_terminal = client.post(
        "/api/runs/CR-005/evidence",
        json={"deterministic_only": True},
    )
    assert post_terminal.status_code == 409


def test_rate_limit_429_and_per_run_concurrency_lock(tmp_path: Path) -> None:
    cr_dir, runs_dir = _seed_workspace(tmp_path)

    async def rate_limited_runner(
        _agent: Any, _prompt: str, _state: dict[str, Any] | None = None
    ) -> str:
        raise RateLimitExhaustedError("[CHECKPOINT SAVED] Simulated Gemini 429")

    app_429 = create_ui_app(
        runs_dir=runs_dir,
        cr_dir=cr_dir,
        agent_runner=rate_limited_runner,
    )
    client_429 = TestClient(app_429)
    client_429.post("/api/runs", json={"change_id": "CR-001"})

    resp_429 = client_429.post("/api/runs/CR-001/intake")
    assert resp_429.status_code == 429
    assert resp_429.json()["error_code"] == "RATE_LIMIT_EXHAUSTED"

    # Verify per-change_id asyncio.Lock blocks concurrent double-clicks on the same run
    started_event = asyncio.Event()
    release_event = asyncio.Event()

    async def slow_runner(
        _agent: Any, _prompt: str, _state: dict[str, Any] | None = None
    ) -> str:
        started_event.set()
        await release_event.wait()
        return "RECOMMENDATION: PROCEED"

    app_lock = create_ui_app(runs_dir=runs_dir, cr_dir=cr_dir, agent_runner=slow_runner)

    async def _exercise_lock() -> None:
        from httpx import ASGITransport, AsyncClient

        transport = ASGITransport(app=app_lock)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            task1 = asyncio.create_task(ac.post("/api/runs/CR-001/intake"))
            await started_event.wait()

            # Second simultaneous call on CR-001 must immediately return 409
            dup = await ac.post("/api/runs/CR-001/intake")
            assert dup.status_code == 409

            release_event.set()
            first = await task1
            assert first.status_code == 200

    asyncio.run(_exercise_lock())


def test_context_roles_git_diff_verification_retry_and_cli_parser(tmp_path: Path) -> None:
    from scripts.run_ui import _build_parser

    parsed_default = _build_parser().parse_args([])
    assert parsed_default.host == "127.0.0.1"
    assert parsed_default.port == 8080

    parsed_custom = _build_parser().parse_args(["--port", "9090"])
    assert parsed_custom.port == 9090

    cr_dir, runs_dir = _seed_workspace(tmp_path)
    verif_attempts = 0

    def flaky_verifier() -> dict[str, Any]:
        nonlocal verif_attempts
        verif_attempts += 1
        if verif_attempts == 1:
            return {
                "ok": False,
                "results": [
                    {
                        "command": "python -m pytest -q",
                        "returncode": 1,
                        "stdout": "1 failed",
                        "stderr": "",
                    }
                ],
            }
        return _passing_verifier()

    async def fast_runner(
        agent: Any, _prompt: str, _state: dict[str, Any] | None = None
    ) -> str:
        name = getattr(agent, "name", "")
        if name == "IntakeAgent":
            return "Clear scope.\nRECOMMENDATION: PROCEED"
        if name == "PlannerAgent":
            return "# Plan\nEdit `campusflow/service.py`."
        return "Implemented changes."

    app = create_ui_app(
        runs_dir=runs_dir,
        cr_dir=cr_dir,
        agent_runner=fast_runner,
        verifier=flaky_verifier,
        scanner_runner=_passing_scanner,
        diff_provider=_fake_diff_provider,
    )
    client = TestClient(app)

    ctx = client.get("/api/context")
    assert ctx.status_code == 200
    roles = ctx.json()["roles"]
    assert roles["requirements"]["role"] == "Product Owner"
    assert roles["plan"]["role"] == "Tech Lead"
    assert roles["review"]["role"] == "Human Reviewer"
    assert roles["release"]["role"] == "Release Manager"

    diff_resp = client.get("/api/git/diff")
    assert diff_resp.status_code == 200
    assert "campusflow/service.py" in diff_resp.json()["diff"]

    # Exercise VERIFICATION_FAILED -> Coder retry -> Verification PASS loop
    client.post("/api/runs", json={"change_id": "CR-001"})
    assert client.post("/api/runs/CR-001/intake").json()["state"]["status"] == "PLANNING"
    assert (
        client.post("/api/runs/CR-001/planner").json()["state"]["status"]
        == "AWAITING_PLAN_APPROVAL"
    )
    client.post(
        "/api/runs/CR-001/gates/plan",
        json={"decision": "APPROVED", "reason": "Approved by TL"},
    )
    client.post("/api/runs/CR-001/coder")

    v1 = client.post("/api/runs/CR-001/verification", json={"deterministic_only": True})
    assert v1.status_code == 200
    assert v1.json()["state"]["status"] == "VERIFICATION_FAILED"

    # Retry Coder from VERIFICATION_FAILED increments iterations
    retry_coder = client.post("/api/runs/CR-001/coder")
    assert retry_coder.status_code == 200
    assert retry_coder.json()["state"]["iterations"] == 1

    v2 = client.post("/api/runs/CR-001/verification", json={"deterministic_only": True})
    assert v2.status_code == 200
    assert v2.json()["state"]["status"] == "INDEPENDENT_REVIEW"

