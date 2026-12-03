from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .agents import evidence_agent
from .gates import find_gate_decision_file
from .orchestrator import (
    AgentRunnerFn,
    _load_repo_context,
    parse_intake_recommendation,
    run_adk_agent,
)
from .review import parse_review_findings
from .review_cycle import parse_rereview_verdict
from .state import REPO_ROOT, RUNS_DIR, default_metrics, get_run_dir, load_state, transition_state
from .tools import (
    SEVERITY_LEVELS,
    edit_product_file,
    get_git_diff,
    list_repo_files,
    read_repo_file,
    run_baseline_verification,
    run_gitleaks_scan,
    run_pip_audit_scan,
    run_semgrep_scan,
    write_product_file,
    write_run_evidence,
)

DiffProviderFn = Callable[[], dict[str, Any]]

SCHEMA_VERSION = "1.0"
EVIDENCE_CONTEXT_DOCS = ("docs/REQUIREMENTS.md", "docs/SPEC.md")
MAX_DIFF_CHARS_FOR_EVIDENCE = 6_000

ALLOWED_EVIDENCE_TOOLS = {
    list_repo_files.__name__,
    read_repo_file.__name__,
}
FORBIDDEN_EVIDENCE_TOOLS = {
    write_product_file.__name__,
    edit_product_file.__name__,
    write_run_evidence.__name__,
    run_baseline_verification.__name__,
    run_semgrep_scan.__name__,
    run_pip_audit_scan.__name__,
    run_gitleaks_scan.__name__,
}

GATE_NAMES = ("requirements", "plan", "review", "release")


def _assert_evidence_agent_least_privilege() -> None:
    """Enforce least privilege: EvidenceAgent must remain strictly read-only."""
    tool_names = {getattr(tool, "__name__", str(tool)) for tool in evidence_agent.tools}
    forbidden = sorted(tool_names & FORBIDDEN_EVIDENCE_TOOLS)
    if forbidden:
        raise RuntimeError(
            f"EvidenceAgent must be strictly read-only; forbidden tools detected: {forbidden}"
        )
    unexpected = sorted(tool_names - ALLOWED_EVIDENCE_TOOLS)
    if unexpected:
        raise RuntimeError(
            f"EvidenceAgent violates least privilege; unexpected tools detected: {unexpected}"
        )


def _read_text_if_exists(path: Path) -> str | None:
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8")


def _read_json_if_exists(path: Path | None) -> tuple[dict[str, Any] | None, str | None]:
    if path is None or not path.is_file():
        return None, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return None, f"Invalid JSON in {path.name}: {exc}"
    if not isinstance(data, dict):
        return None, f"Expected JSON object in {path.name}"
    return data, None


def _escape_md_cell(value: str) -> str:
    return value.replace("\n", " ").replace("|", "\\|").strip()


def parse_verification_artifact(path: Path) -> dict[str, Any]:
    """Parse deterministic verification metrics from 05-verification.txt / 10-reverification.txt."""
    text = _read_text_if_exists(path)
    if text is None:
        return {
            "present": False,
            "file": path.name,
            "overall": "NOT_RUN",
            "timestamp_utc": None,
            "checks": [],
            "pytest_summary": None,
            "ruff_passed": None,
            "has_test_analyst_report": False,
        }

    overall_match = re.search(r"(?m)^OVERALL:\s*(PASS|FAIL)\b", text)
    overall = overall_match.group(1) if overall_match else "UNKNOWN"

    ts_match = re.search(r"(?m)^TIMESTAMP_UTC:\s*(.+)$", text)
    timestamp_utc = ts_match.group(1).strip() if ts_match else None

    checks: list[dict[str, Any]] = []
    check_pattern = re.compile(
        r"(?m)^--- CHECK (\d+): (PASS|FAIL) \(exit=(-?\d+)\) ---\n\$ (.+)$"
    )
    matches = list(check_pattern.finditer(text))
    pytest_summary: str | None = None
    ruff_passed: bool | None = None

    for idx, match in enumerate(matches):
        check_num = int(match.group(1))
        check_status = match.group(2)
        exit_code = int(match.group(3))
        command = match.group(4).strip()

        body_start = match.end()
        body_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        body = text[body_start:body_end]

        if "pytest" in command.lower():
            summary_matches = re.findall(
                r"(?m)^.*\b\d+\s+(?:passed|failed|error|errors|skipped|xfailed)\b.*$",
                body,
            )
            if summary_matches:
                pytest_summary = summary_matches[-1].strip().strip("=").strip()
        if "ruff" in command.lower():
            ruff_passed = check_status == "PASS"

        checks.append(
            {
                "index": check_num,
                "command": command,
                "status": check_status,
                "exit_code": exit_code,
            }
        )

    return {
        "present": True,
        "file": path.name,
        "overall": overall,
        "timestamp_utc": timestamp_utc,
        "checks": checks,
        "pytest_summary": pytest_summary,
        "ruff_passed": ruff_passed,
        "has_test_analyst_report": "=== TEST ANALYST REPORT" in text,
    }


def parse_security_artifact(path: Path) -> dict[str, Any]:
    """Parse real deterministic security metrics from 07-security-report.md without fabrication."""
    text = _read_text_if_exists(path)
    if text is None:
        return {
            "present": False,
            "file": path.name,
            "overall": "NOT_RUN",
            "blocks_flow": None,
            "timestamp_utc": None,
            "missing_scanners": [],
            "severity_counts": None,
            "scanners": {},
            "agent_review_executed": False,
            "agent_findings": None,
        }

    overall_match = re.search(r"(?m)^OVERALL:\s*(PASS|BLOCKED|INCOMPLETE)\b", text)
    overall = overall_match.group(1) if overall_match else "UNKNOWN"

    blocks_match = re.search(r"(?m)^BLOCKS_FLOW:\s*(true|false)\b", text, re.IGNORECASE)
    blocks_flow: bool | None = (
        blocks_match.group(1).lower() == "true" if blocks_match else None
    )

    ts_match = re.search(r"(?m)^TIMESTAMP_UTC:\s*(.+)$", text)
    timestamp_utc = ts_match.group(1).strip() if ts_match else None

    severity_counts: dict[str, int] | None = None
    agg_match = re.search(r"(?m)^Aggregate severity counts:\s*(.+)$", text)
    if agg_match:
        parsed_counts: dict[str, int] = {}
        for level in SEVERITY_LEVELS:
            lvl_match = re.search(rf"\b{level}=(\d+)\b", agg_match.group(1))
            if lvl_match:
                parsed_counts[level] = int(lvl_match.group(1))
        if parsed_counts:
            severity_counts = parsed_counts

    scanners: dict[str, dict[str, Any]] = {}
    row_pattern = re.compile(
        r"(?m)^\|\s*`([^`]+)`\s*\|\s*([^|]+?)\s*\|\s*`([^`]+)`\s*\|\s*`(True|False)`\s*\|"
        r"\s*`([^`]+)`\s*\|\s*`(True|False)`\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\|"
        r"\s*(\d+)\s*\|\s*(\d+)\s*\|$"
    )
    for row in row_pattern.finditer(text):
        name = row.group(1).strip()
        raw_exit = row.group(5).strip()
        scanners[name] = {
            "category": row.group(2).strip(),
            "status": row.group(3).strip(),
            "available": row.group(4) == "True",
            "returncode": int(raw_exit) if re.fullmatch(r"-?\d+", raw_exit) else None,
            "blocks_flow": row.group(6) == "True",
            "severity_counts": {
                "CRITICAL": int(row.group(7)),
                "HIGH": int(row.group(8)),
                "MEDIUM": int(row.group(9)),
                "LOW": int(row.group(10)),
                "INFO": int(row.group(11)),
            },
        }

    missing_scanners: list[str] = []
    missing_section = re.search(
        r"(?ms)^## Missing External Scanners\s*\n(.*?)(?:^## |\Z)", text
    )
    if missing_section:
        missing_scanners = re.findall(r"`([^`]+)`", missing_section.group(1))

    agent_review_executed = False
    agent_findings: dict[str, int] | None = None
    agent_section = re.search(
        r"(?ms)^## Independent SecurityAgent Review\s*\n(.*?)(?:^## |\Z)", text
    )
    if agent_section:
        body = agent_section.group(1).strip()
        if body and "--deterministic-only" not in body:
            agent_review_executed = True
        parsed_line = re.search(
            r"Parsed SecurityAgent findings:\s*CRITICAL=(\d+),\s*HIGH=(\d+),\s*"
            r"MEDIUM=(\d+),\s*LOW=(\d+),\s*MUST_FIX=(\d+)",
            body,
        )
        if parsed_line:
            agent_findings = {
                "CRITICAL": int(parsed_line.group(1)),
                "HIGH": int(parsed_line.group(2)),
                "MEDIUM": int(parsed_line.group(3)),
                "LOW": int(parsed_line.group(4)),
                "MUST_FIX": int(parsed_line.group(5)),
            }

    return {
        "present": True,
        "file": path.name,
        "overall": overall,
        "blocks_flow": blocks_flow,
        "timestamp_utc": timestamp_utc,
        "missing_scanners": missing_scanners,
        "severity_counts": severity_counts,
        "scanners": scanners,
        "agent_review_executed": agent_review_executed,
        "agent_findings": agent_findings,
    }


def parse_review_artifacts(change_id: str, run_dir: Path, *, runs_dir: Path) -> dict[str, Any]:
    """Parse real independent review, human triage, and re-review artifacts from disk."""
    review_path = run_dir / "06-review-report.md"
    review_text = _read_text_if_exists(review_path)
    initial_report: dict[str, Any] = {
        "present": review_text is not None,
        "file": review_path.name,
        "findings": parse_review_findings(review_text) if review_text is not None else None,
    }

    review_json_path = find_gate_decision_file(change_id, "review", runs_dir=runs_dir)
    review_payload, json_error = _read_json_if_exists(review_json_path)
    review_md_path = run_dir / "08-human-review-decisions.md"
    markdown_present = review_md_path.is_file()

    if review_payload is None:
        human_triage: dict[str, Any] = {
            "present": False,
            "file": review_json_path.name if review_json_path else None,
            "markdown_present": markdown_present,
            "gate_decision": "PENDING",
            "accepted_must_fix_ids": [],
            "triaged_count": None,
            "decision_counts": None,
            "requires_markdown": False,
            "error": json_error,
        }
    else:
        raw_findings = review_payload.get("findings")
        findings_list = raw_findings if isinstance(raw_findings, list) else None
        decision_counts: dict[str, int] | None = None
        if findings_list is not None:
            decision_counts = {"ACCEPTED": 0, "DEFERRED": 0, "REJECTED": 0}
            for item in findings_list:
                if isinstance(item, dict):
                    dec = str(item.get("decision", "")).strip().upper()
                    if dec in decision_counts:
                        decision_counts[dec] += 1
        accepted_ids = [
            str(fid) for fid in (review_payload.get("accepted_must_fix_ids") or [])
        ]
        requires_md = bool(
            review_payload.get("markdown_report") or findings_list is not None
        )
        human_triage = {
            "present": True,
            "file": review_json_path.name if review_json_path else None,
            "markdown_present": markdown_present,
            "gate_decision": str(review_payload.get("decision") or "UNKNOWN").strip().upper(),
            "accepted_must_fix_ids": accepted_ids,
            "triaged_count": len(findings_list) if findings_list is not None else 0,
            "decision_counts": decision_counts,
            "requires_markdown": requires_md,
            "error": None,
        }

    rereview_path = run_dir / "11-rereview.md"
    rereview_text = _read_text_if_exists(rereview_path)
    if rereview_text is None:
        rereview: dict[str, Any] = {
            "present": False,
            "file": rereview_path.name,
            "verdict": "NOT_RUN",
            "findings": None,
        }
    else:
        rereview = {
            "present": True,
            "file": rereview_path.name,
            "verdict": parse_rereview_verdict(rereview_text),
            "findings": parse_review_findings(rereview_text),
        }

    return {
        "initial_report": initial_report,
        "human_triage": human_triage,
        "rereview": rereview,
    }


def collect_human_gate_evidence(
    change_id: str,
    state: dict[str, Any],
    run_dir: Path,
    *,
    runs_dir: Path,
) -> dict[str, dict[str, Any]]:
    """Cross-check factory-state.json human gates against real on-disk decision JSON files."""
    normalized_id = change_id.strip().upper()
    state_gates = state.get("human_gates") or {}
    current_status = str(state.get("status") or "INTAKE_PENDING")

    intake_text = _read_text_if_exists(run_dir / "01-intake-report.md")
    intake_recommendation = (
        parse_intake_recommendation(intake_text) if intake_text is not None else None
    )

    result: dict[str, dict[str, Any]] = {}
    for gate in GATE_NAMES:
        state_status = str(state_gates.get(gate, "PENDING")).strip().upper()
        evidence_path = find_gate_decision_file(normalized_id, gate, runs_dir=runs_dir)
        payload, parse_error = _read_json_if_exists(evidence_path)

        recorded_decision: str | None = None
        recorded_by: str | None = None
        recorded_at: str | None = None
        reason: str | None = None
        json_valid = False
        note: str | None = parse_error

        if payload is not None:
            raw_id = payload.get("change_id")
            raw_gate = payload.get("gate")
            raw_decision = str(payload.get("decision") or "").strip().upper() or None
            raw_reason = str(payload.get("reason") or "").strip() or None
            recorded_decision = raw_decision
            recorded_by = str(payload.get("recorded_by") or "").strip() or None
            recorded_at = str(payload.get("recorded_at") or "").strip() or None
            reason = raw_reason

            id_ok = raw_id is None or str(raw_id).strip().upper() == normalized_id
            gate_ok = raw_gate is None or str(raw_gate).strip().lower() == gate
            json_valid = bool(id_ok and gate_ok and raw_decision and raw_reason)
            if not json_valid:
                note = f"Integrity check failed for {evidence_path.name}" if evidence_path else note

        if gate == "requirements":
            if (
                current_status == "CLARIFICATION_REQUIRED"
                or state_status == "CLARIFICATION_REQUIRED"
            ):
                verified = False
                note = note or "Product Owner clarification is still required."
            elif payload is not None:
                verified = bool(
                    json_valid
                    and recorded_decision in {"APPROVED", "MODIFIED"}
                    and state_status == recorded_decision
                )
            elif state_status == "APPROVED" and intake_recommendation == "PROCEED":
                verified = True
                note = (
                    "IntakeAgent recommended PROCEED (no ambiguity; PO clarification file "
                    "not required)."
                )
            else:
                verified = False
                if intake_recommendation == "HUMAN_CLARIFICATION_REQUIRED":
                    note = (
                        "Intake report flagged HUMAN_CLARIFICATION_REQUIRED without a "
                        "recorded Product Owner decision JSON."
                    )
        else:
            verified = bool(
                payload is not None
                and json_valid
                and recorded_decision == state_status
                and state_status == "APPROVED"
            )

        result[gate] = {
            "state_status": state_status,
            "evidence_file": evidence_path.name if evidence_path else None,
            "recorded_decision": recorded_decision,
            "recorded_by": recorded_by,
            "recorded_at": recorded_at,
            "reason": reason,
            "verified": verified,
            "note": note,
        }

    return result


def collect_artifact_inventory(
    change_id: str,
    run_dir: Path,
    state: dict[str, Any],
    review_info: dict[str, Any],
    *,
    runs_dir: Path,
) -> dict[str, Any]:
    """Build deterministic inventory of present and missing run artifacts under runs/<CR-ID>/."""
    normalized_id = change_id.strip().upper()
    status = str(state.get("status") or "INTAKE_PENDING")

    intake_text = _read_text_if_exists(run_dir / "01-intake-report.md")
    intake_needs_clarification = (
        status == "CLARIFICATION_REQUIRED"
        or str((state.get("human_gates") or {}).get("requirements", "")).upper()
        == "CLARIFICATION_REQUIRED"
        or (
            intake_text is not None
            and parse_intake_recommendation(intake_text) != "PROCEED"
        )
    )

    fix_cycle_triggered = (
        status == "FIX_IN_PROGRESS"
        or bool(review_info["human_triage"].get("accepted_must_fix_ids"))
        or any(
            (run_dir / name).is_file()
            for name in ("09-fix-report.md", "10-reverification.txt", "11-rereview.md")
        )
    )
    review_md_required = bool(review_info["human_triage"].get("requires_markdown"))

    plan_file = find_gate_decision_file(normalized_id, "plan", runs_dir=runs_dir)
    review_json_file = find_gate_decision_file(normalized_id, "review", runs_dir=runs_dir)
    release_file = find_gate_decision_file(normalized_id, "release", runs_dir=runs_dir)
    req_file = find_gate_decision_file(normalized_id, "requirements", runs_dir=runs_dir)

    specs: list[tuple[str, Path | None, bool]] = [
        ("factory-state.json", run_dir / "factory-state.json", True),
        ("00-change-request.md", run_dir / "00-change-request.md", True),
        ("01-intake-report.md", run_dir / "01-intake-report.md", True),
        ("human-requirements-decision.json", req_file, intake_needs_clarification),
        ("02-plan.md", run_dir / "02-plan.md", True),
        ("03-human-plan-decision.json", plan_file, True),
        ("04-coder-report.md", run_dir / "04-coder-report.md", True),
        ("05-verification.txt", run_dir / "05-verification.txt", True),
        ("06-review-report.md", run_dir / "06-review-report.md", True),
        ("07-security-report.md", run_dir / "07-security-report.md", True),
        ("08-human-review-decisions.json", review_json_file, True),
        (
            "08-human-review-decisions.md",
            run_dir / "08-human-review-decisions.md",
            review_md_required,
        ),
        ("09-fix-report.md", run_dir / "09-fix-report.md", fix_cycle_triggered),
        ("10-reverification.txt", run_dir / "10-reverification.txt", fix_cycle_triggered),
        ("11-rereview.md", run_dir / "11-rereview.md", fix_cycle_triggered),
        ("12-release-decision.json", release_file, False),
    ]

    inventory: dict[str, dict[str, Any]] = {}
    present: list[str] = []
    missing: list[str] = []
    missing_required: list[str] = []

    for canonical_name, resolved_path, required in specs:
        exists = bool(resolved_path is not None and resolved_path.is_file())
        inventory[canonical_name] = {
            "present": exists,
            "required": required,
            "file": resolved_path.name if exists and resolved_path is not None else None,
            "size_bytes": (
                resolved_path.stat().st_size if exists and resolved_path is not None else None
            ),
        }
        if exists:
            present.append(canonical_name)
        else:
            missing.append(canonical_name)
            if required:
                missing_required.append(canonical_name)

    return {
        "inventory": inventory,
        "present": present,
        "missing": missing,
        "missing_required": missing_required,
        "fix_cycle_detected": fix_cycle_triggered,
    }


def extract_code_and_test_evidence(
    run_dir: Path,
    diff_info: dict[str, Any] | None,
    *,
    repo_root: Path = REPO_ROOT,
) -> dict[str, Any]:
    """Extract verifiable code and test paths from real git diff and existing repo citations."""
    diff_text = diff_info.get("diff", "") if isinstance(diff_info, dict) else ""
    diff_ok = bool(diff_info.get("ok", False)) if isinstance(diff_info, dict) else False

    diff_code: set[str] = set()
    diff_tests: set[str] = set()
    for match in re.finditer(r"(?m)^diff --git a/(\S+) b/(\S+)", diff_text):
        path_str = match.group(2).strip()
        if path_str.startswith("campusflow/"):
            diff_code.add(path_str)
        elif path_str.startswith("tests/"):
            diff_tests.add(path_str)

    cited_code: set[str] = set()
    cited_tests: set[str] = set()
    path_pattern = re.compile(r"\b((?:campusflow|tests)/[A-Za-z0-9_./-]+\.py)\b")
    for report_name in ("04-coder-report.md", "09-fix-report.md", "02-plan.md"):
        text = _read_text_if_exists(run_dir / report_name)
        if not text:
            continue
        for candidate in path_pattern.findall(text):
            if (repo_root / candidate).is_file():
                if candidate.startswith("campusflow/"):
                    cited_code.add(candidate)
                elif candidate.startswith("tests/"):
                    cited_tests.add(candidate)

    return {
        "git_diff_available": bool(diff_ok and diff_text.strip()),
        "code_files": sorted(diff_code),
        "test_files": sorted(diff_tests),
        "report_cited_code_files": sorted(cited_code),
        "report_cited_test_files": sorted(cited_tests),
    }


def parse_change_request_criteria(
    change_id: str,
    cr_text: str | None,
    *,
    is_clarification_required: bool = False,
) -> list[dict[str, str]]:
    """Extract verifiable acceptance criteria / requirement references from 00-change-request.md."""
    normalized_id = change_id.strip().upper()
    if not cr_text:
        return [
            {
                "id": normalized_id,
                "description": "Missing 00-change-request.md artifact",
                "ambiguous": "true",
            }
        ]

    if is_clarification_required:
        return [
            {
                "id": normalized_id,
                "description": (
                    "Ambiguous / unresolved scope — Product Owner clarification required "
                    "(see 01-intake-report.md)"
                ),
                "ambiguous": "true",
            }
        ]

    criteria: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    ac_pattern = re.compile(
        r"(?m)^\s*[-*]\s*(?:\*\*)?((?:AC|FR|NFR)-[A-Za-z0-9._-]+)(?:\*\*)?\s*[:\-—]\s*(.+)$"
    )
    for match in ac_pattern.finditer(cr_text):
        crit_id = match.group(1).strip()
        desc = match.group(2).strip()
        if crit_id not in seen_ids:
            seen_ids.add(crit_id)
            criteria.append({"id": crit_id, "description": desc, "ambiguous": "false"})

    if not criteria:
        title_match = re.search(r"(?m)^#\s+(.+)$", cr_text)
        title = title_match.group(1).strip() if title_match else normalized_id
        criteria.append({"id": normalized_id, "description": title, "ambiguous": "false"})

    return criteria


def evaluate_release_readiness(
    state: dict[str, Any],
    artifacts: dict[str, Any],
    verification: dict[str, Any],
    review_section: dict[str, Any],
    security: dict[str, Any],
    human_gates: dict[str, dict[str, Any]],
) -> tuple[str, list[str]]:
    """Deterministically evaluate READY vs NOT_READY for Release Manager review."""
    reasons: list[str] = []
    status = str(state.get("status") or "INTAKE_PENDING")

    if status == "CLARIFICATION_REQUIRED" or (
        human_gates["requirements"]["state_status"] == "CLARIFICATION_REQUIRED"
    ):
        reasons.append(
            "Requirements clarification is required (Product Owner decision pending)."
        )
    elif not human_gates["requirements"]["verified"]:
        reasons.append(
            "Requirements gate is not verified (missing PROCEED intake or PO decision JSON)."
        )

    if status in {"PLAN_REJECTED", "VERIFICATION_FAILED", "RELEASE_BLOCKED"}:
        reasons.append(f"Factory run is in blocked/rejected status: {status}.")

    if artifacts["missing_required"]:
        reasons.append(
            "Missing required run artifact(s): " + ", ".join(artifacts["missing_required"]) + "."
        )

    if not human_gates["plan"]["verified"]:
        reasons.append(
            f"Human plan gate is not verified APPROVED "
            f"(state={human_gates['plan']['state_status']}, "
            f"file={human_gates['plan']['evidence_file'] or 'MISSING'})."
        )

    effective_verif = verification["effective_overall"]
    state_verif = verification["state_verdict"]
    if effective_verif != "PASS" or state_verif != "PASS":
        reasons.append(
            f"Deterministic verification has not passed "
            f"(state={state_verif}, artifact={effective_verif})."
        )

    if security["overall"] != "PASS" or security["state_verdict"] != "PASS":
        reasons.append(
            f"Security gate has not passed "
            f"(state={security['state_verdict']}, artifact={security['overall']})."
        )

    if not human_gates["review"]["verified"]:
        reasons.append(
            f"Human review gate is not verified APPROVED "
            f"(state={human_gates['review']['state_status']}, "
            f"file={human_gates['review']['evidence_file'] or 'MISSING'})."
        )

    if artifacts["fix_cycle_detected"]:
        rereview_verdict = review_section["rereview"]["verdict"]
        if rereview_verdict != "ALL_MUST_FIX_RESOLVED":
            reasons.append(
                f"Fix cycle re-review verdict is {rereview_verdict}; "
                f"expected ALL_MUST_FIX_RESOLVED."
            )

    if human_gates["release"]["state_status"] == "REJECTED":
        reasons.append("Human release gate decision is REJECTED.")

    verdict = "READY" if not reasons else "NOT_READY"
    return verdict, reasons


def parse_advisory_recommendation(report_text: str) -> str:
    """Extract READY vs NOT_READY from EvidenceAgent's advisory output."""
    upper = report_text.upper()
    explicit = re.findall(
        r"ADVISORY_RECOMMENDATION\s*:\s*(NOT[\s_]+READY|READY)",
        upper,
    )
    if explicit:
        return "NOT_READY" if "NOT" in explicit[-1] else "READY"
    if "NOT_READY" in upper or "NOT READY" in upper:
        return "NOT_READY"
    if "READY" in upper:
        return "READY"
    return "NOT_READY"


def build_traceability_rows(
    criteria: list[dict[str, str]],
    artifacts: dict[str, Any],
    verification: dict[str, Any],
    review_section: dict[str, Any],
    security: dict[str, Any],
    human_gates: dict[str, dict[str, Any]],
    code_and_tests: dict[str, Any],
) -> list[dict[str, str]]:
    """Build deterministic traceability rows solely from verifiable run and repo evidence."""
    inv = artifacts["inventory"]

    task_refs = [
        name
        for name in ("02-plan.md", "04-coder-report.md", "09-fix-report.md")
        if inv[name]["present"]
    ]
    change_task_cell = (
        ", ".join(f"`{name}`" for name in task_refs) if task_refs else "N/A (NOT_RUN)"
    )

    if code_and_tests["code_files"]:
        code_cell = ", ".join(f"`{p}`" for p in code_and_tests["code_files"])
    elif code_and_tests["report_cited_code_files"]:
        code_cell = (
            ", ".join(f"`{p}`" for p in code_and_tests["report_cited_code_files"])
            + " (cited)"
        )
    else:
        code_cell = "NOT_RUN" if not inv["04-coder-report.md"]["present"] else "N/A (no diff/files)"

    verif_src = verification["effective_source"]
    verif_tag = f"`{verif_src}`: {verification['effective_overall']}" if verif_src else "NOT_RUN"
    if code_and_tests["test_files"]:
        test_paths = ", ".join(f"`{p}`" for p in code_and_tests["test_files"])
        test_cell = f"{test_paths} ({verif_tag})"
    elif code_and_tests["report_cited_test_files"]:
        test_paths = ", ".join(f"`{p}`" for p in code_and_tests["report_cited_test_files"])
        test_cell = f"{test_paths} (cited; {verif_tag})"
    else:
        test_cell = verif_tag

    rev_parts: list[str] = []
    if review_section["initial_report"]["present"]:
        findings = review_section["initial_report"]["findings"] or {}
        rev_parts.append(
            f"`06-review-report.md` (state={review_section['state_verdict']}, "
            f"MUST_FIX={findings.get('must_fix', 0)})"
        )
    else:
        rev_parts.append("Review: NOT_RUN")

    if security["present"]:
        rev_parts.append(f"`07-security-report.md` ({security['overall']})")
    else:
        rev_parts.append("Security: NOT_RUN")

    if review_section["rereview"]["present"]:
        rev_parts.append(f"`11-rereview.md` ({review_section['rereview']['verdict']})")
    review_sec_cell = "; ".join(rev_parts)

    gate_parts: list[str] = []
    for gate in GATE_NAMES:
        g = human_gates[gate]
        if gate == "requirements" and g["state_status"] == "APPROVED" and not g["evidence_file"]:
            gate_parts.append("requirements: PROCEED")
        elif g["evidence_file"]:
            gate_parts.append(f"{gate}: `{g['state_status']}` (`{g['evidence_file']}`)")
        else:
            gate_parts.append(f"{gate}: `{g['state_status']}`")
    human_cell = "; ".join(gate_parts)

    rows: list[dict[str, str]] = []
    for item in criteria:
        if item.get("ambiguous") == "true":
            rows.append(
                {
                    "requirement_ac": f"`{item['id']}`: {item['description']}",
                    "change_task": "N/A (stopped at intake)",
                    "code": "NOT_RUN",
                    "test": "NOT_RUN",
                    "review_security": "NOT_RUN",
                    "human_decision": human_cell,
                }
            )
        else:
            rows.append(
                {
                    "requirement_ac": f"`{item['id']}`: {item['description']}",
                    "change_task": change_task_cell,
                    "code": code_cell,
                    "test": test_cell,
                    "review_security": review_sec_cell,
                    "human_decision": human_cell,
                }
            )
    return rows


def build_factory_run_summary(
    *,
    change_id: str,
    generated_at: str,
    mode: str,
    source_status: str,
    factory_status: str,
    release_readiness: str,
    blocking_reasons: list[str],
    state: dict[str, Any],
    artifacts: dict[str, Any],
    verification: dict[str, Any],
    review_section: dict[str, Any],
    security: dict[str, Any],
    human_gates: dict[str, dict[str, Any]],
    code_and_tests: dict[str, Any],
    evidence_agent_meta: dict[str, Any],
) -> dict[str, Any]:
    """Construct the deterministic, auditable runs/<CR-ID>/factory-run.json payload."""
    raw_metrics = state.get("metrics")
    merged_metrics = default_metrics()
    if isinstance(raw_metrics, dict):
        merged_metrics.update(raw_metrics)
    raw_history = state.get("history")
    timeline = list(raw_history) if isinstance(raw_history, list) else []

    return {
        "schema_version": SCHEMA_VERSION,
        "change_id": change_id,
        "generated_at": generated_at,
        "mode": mode,
        "source_status": source_status,
        "factory_status": factory_status,
        "release_readiness": release_readiness,
        "blocking_reasons": blocking_reasons,
        "iterations": int(state.get("iterations", 0) or 0),
        "timestamps": {
            "run_created_at": state.get("created_at"),
            "run_updated_at": state.get("updated_at"),
            "evidence_generated_at": generated_at,
        },
        "timeline": timeline,
        "metrics": merged_metrics,
        "artifacts": {
            "inventory": artifacts["inventory"],
            "present": artifacts["present"],
            "missing": artifacts["missing"],
            "missing_required": artifacts["missing_required"],
        },
        "verification": verification,
        "review": review_section,
        "security": security,
        "human_gates": human_gates,
        "code_and_tests": code_and_tests,
        "evidence_agent": evidence_agent_meta,
    }


def render_traceability_markdown(
    summary: dict[str, Any],
    traceability_rows: list[dict[str, str]],
    *,
    agent_summary: str | None,
) -> str:
    """Render runs/<CR-ID>/traceability.md strictly from verifiable run evidence."""
    change_id = summary["change_id"]
    lines = [
        f"# Traceability & Evidence Report ({change_id})",
        "",
        f"CHANGE_ID: {change_id}",
        f"TIMESTAMP_UTC: {summary['generated_at']}",
        f"FACTORY_STATUS: {summary['factory_status']}",
        f"RELEASE_READINESS: {summary['release_readiness']}",
        f"MODE: {summary['mode']}",
        f"ITERATIONS: {summary['iterations']}",
        "",
        "## Traceability Matrix",
        "",
        (
            "| Requirement / AC | Change Task | Code | Test | "
            "Review/Security evidence | Human decision |"
        ),
        "|---|---|---|---|---|---|",
    ]

    for row in traceability_rows:
        lines.append(
            f"| {_escape_md_cell(row['requirement_ac'])} "
            f"| {_escape_md_cell(row['change_task'])} "
            f"| {_escape_md_cell(row['code'])} "
            f"| {_escape_md_cell(row['test'])} "
            f"| {_escape_md_cell(row['review_security'])} "
            f"| {_escape_md_cell(row['human_decision'])} |"
        )

    lines.extend(
        [
            "",
            "## Artifact Inventory",
            "",
            "| Artifact | Status | Required | Resolved File | Size (bytes) |",
            "|---|---|---|---|---:|",
        ]
    )
    for name, meta in summary["artifacts"]["inventory"].items():
        status_label = "PRESENT" if meta["present"] else "MISSING"
        req_label = "yes" if meta["required"] else "no"
        resolved = f"`{meta['file']}`" if meta["file"] else "N/A"
        size_label = str(meta["size_bytes"]) if meta["size_bytes"] is not None else "N/A"
        lines.append(
            f"| `{name}` | `{status_label}` | {req_label} | {resolved} | {size_label} |"
        )

    verif = summary["verification"]
    rev = summary["review"]
    sec = summary["security"]

    lines.extend(
        [
            "",
            "## Verification, Review & Security Summary",
            "",
            f"- **Verification (state / effective):** `{verif['state_verdict']}` / "
            f"`{verif['effective_overall']}`",
            f"  - Initial (`05-verification.txt`): `{verif['initial']['overall']}`"
            + (
                f" ({verif['initial']['pytest_summary']})"
                if verif["initial"].get("pytest_summary")
                else ""
            ),
            f"  - Re-verification (`10-reverification.txt`): `{verif['reverification']['overall']}`"
            + (
                f" ({verif['reverification']['pytest_summary']})"
                if verif["reverification"].get("pytest_summary")
                else ""
            ),
            f"- **Independent Review (state):** `{rev['state_verdict']}`",
        ]
    )
    if rev["initial_report"]["present"] and rev["initial_report"]["findings"] is not None:
        fnd = rev["initial_report"]["findings"]
        lines.append(
            f"  - Initial (`06-review-report.md`): MUST_FIX={fnd['must_fix']}, "
            f"SHOULD_FIX={fnd['should_fix']}, OPTIONAL={fnd['optional']} (total={fnd['total']})"
        )
    else:
        lines.append("  - Initial (`06-review-report.md`): `NOT_RUN`")
    if rev["human_triage"]["present"]:
        lines.append(
            f"  - Human Triage (`{rev['human_triage']['file']}`): "
            f"`{rev['human_triage']['gate_decision']}` "
            f"(triaged={rev['human_triage']['triaged_count']}, "
            f"accepted_must_fix={len(rev['human_triage']['accepted_must_fix_ids'])})"
        )
    else:
        lines.append("  - Human Triage (`08-human-review-decisions.json`): `PENDING`")
    lines.append(f"  - Re-review (`11-rereview.md`): `{rev['rereview']['verdict']}`")

    lines.append(
        f"- **Security Gate (state / artifact):** `{sec['state_verdict']}` / `{sec['overall']}`"
    )
    if sec["present"] and sec["severity_counts"] is not None:
        counts_str = ", ".join(
            f"{lvl}={sec['severity_counts'].get(lvl, 0)}" for lvl in SEVERITY_LEVELS
        )
        lines.append(f"  - Deterministic Severity Counts: {counts_str}")
        if sec["missing_scanners"]:
            lines.append(
                "  - Missing Scanners: " + ", ".join(f"`{s}`" for s in sec["missing_scanners"])
            )
    elif not sec["present"]:
        lines.append("  - Security Report (`07-security-report.md`): `NOT_RUN`")

    lines.extend(
        [
            "",
            "## Human Gate Decisions",
            "",
            (
                "| Gate | State | Verified | Evidence File | Decision | "
                "Recorded By | Timestamp (UTC) | Reason |"
            ),
            "|---|---|---|---|---|---|---|---|",
        ]
    )
    for gate in GATE_NAMES:
        g = summary["human_gates"][gate]
        lines.append(
            f"| `{gate}` | `{g['state_status']}` | `{g['verified']}` "
            f"| `{g['evidence_file'] or 'N/A'}` "
            f"| `{g['recorded_decision'] or 'N/A'}` "
            f"| {_escape_md_cell(g['recorded_by'] or 'N/A')} "
            f"| `{g['recorded_at'] or 'N/A'}` "
            f"| {_escape_md_cell(g['reason'] or g['note'] or 'N/A')} |"
        )

    lines.extend(
        [
            "",
            "## Release Readiness & Blocking Reasons",
            "",
            f"- **Deterministic Readiness:** `{summary['release_readiness']}`",
            "- **Human Release Ownership:** Automated evidence packaging never approves "
            "`READY_FOR_HUMAN_MERGE` and never performs a git merge. Final release approval "
            "requires the human Release Manager (`scripts/approve_gate.py "
            f"{change_id} release APPROVED \"<reason>\"`).",
        ]
    )
    if summary["blocking_reasons"]:
        lines.append("- **Blocking Reasons:**")
        for reason in summary["blocking_reasons"]:
            lines.append(f"  - {reason}")
    else:
        lines.append("- **Blocking Reasons:** None.")

    lines.extend(["", "## Execution Timeline", ""])
    timeline = summary.get("timeline") or []
    if timeline:
        lines.extend(
            [
                "| Timestamp (UTC) | From | To | Actor | Note |",
                "|---|---|---|---|---|",
            ]
        )
        for entry in timeline:
            ts = _escape_md_cell(str(entry.get("timestamp") or "N/A"))
            from_st = _escape_md_cell(str(entry.get("from_status") or "N/A"))
            to_st = _escape_md_cell(str(entry.get("to_status") or "N/A"))
            actor = _escape_md_cell(str(entry.get("actor") or "factory"))
            note = _escape_md_cell(str(entry.get("note") or ""))
            lines.append(f"| `{ts}` | `{from_st}` | `{to_st}` | {actor} | {note} |")
    else:
        lines.append("_No state transitions recorded._")

    lines.extend(["", "## EvidenceAgent Advisory Summary", ""])
    if agent_summary is not None:
        lines.append(agent_summary.strip() or "ADVISORY_RECOMMENDATION: NOT_READY")
    else:
        lines.append("_Skipped (--deterministic-only mode)._")

    return "\n".join(lines).rstrip() + "\n"


def build_evidence_prompt(
    change_id: str,
    deterministic_summary: dict[str, Any],
    repo_context: str,
    diff_text: str,
) -> str:
    """Build a strictly read-only prompt for EvidenceAgent in an isolated session."""
    bounded_diff = diff_text.strip() or "(no uncommitted git diff)"
    if len(bounded_diff) > MAX_DIFF_CHARS_FOR_EVIDENCE:
        bounded_diff = bounded_diff[:MAX_DIFF_CHARS_FOR_EVIDENCE] + "\n...[TRUNCATED]..."

    compact_json = json.dumps(deterministic_summary, indent=2)
    return (
        f"Produce a concise, auditable EvidenceAgent advisory summary for Change Request "
        f"{change_id} in strict read-only mode.\n"
        f"Rules:\n"
        f"1. NEVER fabricate missing artifacts, test results, scanner outputs, or human "
        f"approvals. Report missing items explicitly as MISSING / NOT_RUN / PENDING / N/A.\n"
        f"2. NEVER approve release or claim merge readiness beyond advisory status; "
        f"only the human Release Manager decides the Release Gate.\n"
        f"3. Deterministic packaging already consolidated the on-disk artifacts below and "
        f"will write `factory-run.json` and `traceability.md`; only call `read_repo_file` "
        f"if you genuinely need to verify a specific file detail.\n"
        f"4. End with a standalone line: `ADVISORY_RECOMMENDATION: READY` or "
        f"`ADVISORY_RECOMMENDATION: NOT_READY`.\n\n"
        f"Deterministic Evidence Snapshot ({change_id}):\n```json\n{compact_json}\n```\n\n"
        f"Repository Reference Docs:\n{repo_context}\n\n"
        f"Git Diff (bounded):\n{bounded_diff}"
    )


async def run_evidence_packaging(
    change_id: str,
    *,
    runs_dir: Path = RUNS_DIR,
    agent_runner: AgentRunnerFn = run_adk_agent,
    diff_provider: DiffProviderFn = get_git_diff,
    run_evidence_agent: bool = True,
    transition_to_release_gate: bool = True,
) -> dict[str, Any]:
    """Consolidate verifiable run artifacts into factory-run.json and traceability.md.

    - Operates deterministically from real files under runs/<CR-ID>/.
    - Never fabricates missing artifacts, metrics, or human approvals.
    - Transitions EVIDENCE_PACKAGING -> AWAITING_RELEASE_GATE via state.transition_state(...)
      only when deterministic release readiness is READY.
    - Preserves current status for incomplete, blocked, or clarification-required runs.
    - Never approves release or performs automatic merge.
    """
    _assert_evidence_agent_least_privilege()

    normalized = change_id.strip().upper()
    run_dir = get_run_dir(normalized, runs_dir=runs_dir)
    state = load_state(normalized, runs_dir=runs_dir)
    source_status = str(state.get("status") or "INTAKE_PENDING")

    generated_at = datetime.now(timezone.utc).isoformat()
    cr_text = _read_text_if_exists(run_dir / "00-change-request.md")

    initial_verif = parse_verification_artifact(run_dir / "05-verification.txt")
    reverif = parse_verification_artifact(run_dir / "10-reverification.txt")
    if reverif["present"]:
        effective_overall = reverif["overall"]
        effective_source: str | None = reverif["file"]
    elif initial_verif["present"]:
        effective_overall = initial_verif["overall"]
        effective_source = initial_verif["file"]
    else:
        effective_overall = "NOT_RUN"
        effective_source = None

    verification = {
        "state_verdict": str(state.get("verification") or "NOT_RUN").strip().upper(),
        "effective_overall": effective_overall,
        "effective_source": effective_source,
        "initial": initial_verif,
        "reverification": reverif,
    }

    parsed_review = parse_review_artifacts(normalized, run_dir, runs_dir=runs_dir)
    review_section = {
        "state_verdict": str(state.get("review") or "NOT_RUN").strip().upper(),
        **parsed_review,
    }

    parsed_security = parse_security_artifact(run_dir / "07-security-report.md")
    security = {
        "state_verdict": str(state.get("security") or "NOT_RUN").strip().upper(),
        **parsed_security,
    }

    human_gates = collect_human_gate_evidence(normalized, state, run_dir, runs_dir=runs_dir)
    artifacts = collect_artifact_inventory(
        normalized, run_dir, state, parsed_review, runs_dir=runs_dir
    )

    diff_info = diff_provider() if diff_provider is not None else {"ok": False, "diff": ""}
    diff_text = diff_info.get("diff", "") if isinstance(diff_info, dict) else ""
    code_and_tests = extract_code_and_test_evidence(run_dir, diff_info)

    release_readiness, blocking_reasons = evaluate_release_readiness(
        state,
        artifacts,
        verification,
        review_section,
        security,
        human_gates,
    )

    is_clarification_required = (
        source_status == "CLARIFICATION_REQUIRED"
        or human_gates["requirements"]["state_status"] == "CLARIFICATION_REQUIRED"
    )
    criteria = parse_change_request_criteria(
        normalized,
        cr_text,
        is_clarification_required=is_clarification_required,
    )
    traceability_rows = build_traceability_rows(
        criteria,
        artifacts,
        verification,
        review_section,
        security,
        human_gates,
        code_and_tests,
    )

    # Transition state coherently before emitting final artifacts:
    # Only EVIDENCE_PACKAGING + READY unlocks AWAITING_RELEASE_GATE.
    updated_state = dict(state)
    if source_status == "EVIDENCE_PACKAGING":
        if release_readiness == "READY" and transition_to_release_gate:
            updated_state = transition_state(
                normalized,
                "AWAITING_RELEASE_GATE",
                extra_updates={"evidence": "READY"},
                runs_dir=runs_dir,
            )
        else:
            updated_state = transition_state(
                normalized,
                "EVIDENCE_PACKAGING",
                extra_updates={"evidence": release_readiness},
                runs_dir=runs_dir,
            )

    factory_status = str(updated_state.get("status") or source_status)
    mode = "agent" if run_evidence_agent else "deterministic-only"

    preview_agent_meta = {
        "executed": False,
        "advisory_recommendation": "SKIPPED",
        "summary_section": "traceability.md#evidenceagent-advisory-summary",
    }
    summary = build_factory_run_summary(
        change_id=normalized,
        generated_at=generated_at,
        mode=mode,
        source_status=source_status,
        factory_status=factory_status,
        release_readiness=release_readiness,
        blocking_reasons=blocking_reasons,
        state=updated_state,
        artifacts=artifacts,
        verification=verification,
        review_section=review_section,
        security=security,
        human_gates=human_gates,
        code_and_tests=code_and_tests,
        evidence_agent_meta=preview_agent_meta,
    )

    agent_summary: str | None = None
    if run_evidence_agent:
        repo_context = _load_repo_context(EVIDENCE_CONTEXT_DOCS)
        prompt = build_evidence_prompt(normalized, summary, repo_context, diff_text)
        # Fresh isolated session (initial_state=None) — read-only EvidenceAgent.
        agent_summary = await agent_runner(evidence_agent, prompt, None)
        summary["evidence_agent"] = {
            "executed": True,
            "advisory_recommendation": parse_advisory_recommendation(agent_summary),
            "summary_section": "traceability.md#evidenceagent-advisory-summary",
        }

    factory_run_path = run_dir / "factory-run.json"
    factory_run_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    traceability_md = render_traceability_markdown(
        summary,
        traceability_rows,
        agent_summary=agent_summary,
    )
    traceability_path = run_dir / "traceability.md"
    traceability_path.write_text(traceability_md, encoding="utf-8")

    return {
        "change_id": normalized,
        "ok": release_readiness == "READY",
        "status": factory_status,
        "source_status": source_status,
        "release_readiness": release_readiness,
        "blocking_reasons": blocking_reasons,
        "mode": mode,
        "factory_run_json": str(factory_run_path),
        "traceability_md": str(traceability_path),
        "missing_required_artifacts": artifacts["missing_required"],
        "evidence_agent": summary["evidence_agent"],
    }
