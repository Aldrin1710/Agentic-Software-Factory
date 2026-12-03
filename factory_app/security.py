from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .agents import security_agent
from .gates import require_plan_approved, require_verification_passed
from .orchestrator import AgentRunnerFn, _load_repo_context, run_adk_agent
from .state import RUNS_DIR, get_run_dir, transition_state
from .tools import (
    SEVERITY_LEVELS,
    edit_product_file,
    get_git_diff,
    list_repo_files,
    read_repo_file,
    run_gitleaks_scan,
    run_pip_audit_scan,
    run_security_scans,
    run_semgrep_scan,
    write_product_file,
    write_run_evidence,
)

DiffProviderFn = Callable[[], dict[str, Any]]
SecurityScannerFn = Callable[[], dict[str, Any]]

SECURITY_CONTEXT_DOCS = (
    "docs/REQUIREMENTS.md",
    "docs/SPEC.md",
    "docs/ARCHITECTURE.md",
)
MAX_DIFF_CHARS_FOR_SECURITY = 12_000

ALLOWED_SECURITY_TOOLS = {
    list_repo_files.__name__,
    read_repo_file.__name__,
    run_semgrep_scan.__name__,
    run_pip_audit_scan.__name__,
    run_gitleaks_scan.__name__,
}
FORBIDDEN_SECURITY_TOOLS = {
    write_product_file.__name__,
    edit_product_file.__name__,
    write_run_evidence.__name__,
}


def _assert_security_agent_least_privilege() -> None:
    """Enforce least privilege: SecurityAgent must stay strictly read-only + security scanners."""
    tool_names = {getattr(tool, "__name__", str(tool)) for tool in security_agent.tools}
    forbidden = sorted(tool_names & FORBIDDEN_SECURITY_TOOLS)
    if forbidden:
        raise RuntimeError(
            f"SecurityAgent must be read-only; forbidden write tools detected: {forbidden}"
        )
    unexpected = sorted(tool_names - ALLOWED_SECURITY_TOOLS)
    if unexpected:
        raise RuntimeError(
            f"SecurityAgent violates least privilege; unexpected tools detected: {unexpected}"
        )


def parse_security_findings(report: str) -> dict[str, Any]:
    """Deterministically count severity-tagged findings in SecurityAgent's analysis."""
    critical = len(re.findall(r"(?im)(?:\[\s*CRITICAL\s*\]|^(?:[-*]\s*)?CRITICAL\s*:)", report))
    high = len(re.findall(r"(?im)(?:\[\s*HIGH\s*\]|^(?:[-*]\s*)?HIGH\s*:)", report))
    medium = len(re.findall(r"(?im)(?:\[\s*MEDIUM\s*\]|^(?:[-*]\s*)?MEDIUM\s*:)", report))
    low = len(re.findall(r"(?im)(?:\[\s*LOW\s*\]|^(?:[-*]\s*)?LOW\s*:)", report))
    must_fix = len(re.findall(r"(?im)(?:\[\s*MUST\s+FIX\s*\]|^(?:[-*]\s*)?MUST\s+FIX\s*:)", report))
    blocks_flow = (critical > 0) or (high > 0) or (must_fix > 0)
    return {
        "CRITICAL": critical,
        "HIGH": high,
        "MEDIUM": medium,
        "LOW": low,
        "MUST_FIX": must_fix,
        "total": critical + high + medium + low + must_fix,
        "blocks_flow": blocks_flow,
    }


def format_deterministic_scanner_evidence(scan_summary: dict[str, Any]) -> str:
    """Render deterministic scanner outputs into a factual Markdown evidence section."""
    scanners = scan_summary.get("scanners") or {}
    totals = scan_summary.get("severity_counts") or {}
    lines = [
        "### Summary by Scanner",
        "",
        (
            "| Scanner | Category | Status | Available | Exit | Blocks Flow | "
            "CRIT | HIGH | MED | LOW | INFO |"
        ),
        "|---|---|---|---|---:|---|---:|---:|---:|---:|---:|",
    ]
    for name in ("semgrep", "pip-audit", "gitleaks"):
        scan = scanners.get(name)
        if not isinstance(scan, dict):
            continue
        counts = scan.get("severity_counts") or {}
        rc = scan.get("returncode")
        rc_label = "N/A" if rc is None else str(rc)
        lines.append(
            f"| `{name}` | {scan.get('category', 'SECURITY')} | `{scan.get('status', 'UNKNOWN')}` "
            f"| `{bool(scan.get('available', False))}` | `{rc_label}` "
            f"| `{bool(scan.get('blocks_flow', False))}` "
            f"| {counts.get('CRITICAL', 0)} | {counts.get('HIGH', 0)} "
            f"| {counts.get('MEDIUM', 0)} | {counts.get('LOW', 0)} | {counts.get('INFO', 0)} |"
        )

    lines.extend([
        "",
        "Aggregate severity counts: "
        + ", ".join(f"{level}={int(totals.get(level, 0))}" for level in SEVERITY_LEVELS),
        "",
    ])

    for name in ("semgrep", "pip-audit", "gitleaks"):
        scan = scanners.get(name)
        if not isinstance(scan, dict):
            continue
        lines.append(f"### Scanner Detail: `{name}`")
        lines.append(f"- **Status**: `{scan.get('status', 'UNKNOWN')}`")
        lines.append(f"- **Command**: `{scan.get('command', name)}`")
        if scan.get("error"):
            lines.append(f"- **Note / Error**: {scan['error']}")
        findings = scan.get("findings") or []
        if not findings:
            if scan.get("status") == "NOT_INSTALLED":
                lines.append("- **Findings**: Scanner not installed; no findings fabricated.")
            else:
                lines.append("- **Findings**: None")
        else:
            lines.append(f"- **Findings ({len(findings)})**:")
            for item in findings[:50]:
                sev = item.get("severity", "INFO")
                rule_id = item.get("rule_id", "unknown")
                file_ref = item.get("file") or "<unknown>"
                line_ref = f":{item['line']}" if item.get("line") is not None else ""
                msg = str(item.get("message") or "").strip()
                lines.append(f"  - `[{sev}]` `{rule_id}` (`{file_ref}{line_ref}`): {msg}")
        lines.append("")

    return "\n".join(lines).rstrip()


def format_security_report(
    change_id: str,
    scan_summary: dict[str, Any],
    *,
    overall_verdict: str,
    blocks_flow: bool,
    blocking_reasons: list[str],
    agent_report: str | None,
    agent_findings: dict[str, Any],
) -> str:
    """Render runs/<CR-ID>/07-security-report.md combining deterministic + independent review."""
    normalized = change_id.strip().upper()
    timestamp = datetime.now(timezone.utc).isoformat()
    missing_scanners = list(scan_summary.get("missing_scanners") or [])

    lines = [
        f"# Security Gate Report ({normalized})",
        "",
        f"CHANGE_ID: {normalized}",
        f"TIMESTAMP_UTC: {timestamp}",
        f"OVERALL: {overall_verdict}",
        f"BLOCKS_FLOW: {'true' if blocks_flow else 'false'}",
        "",
    ]

    if blocking_reasons:
        lines.append("## Blocking Reasons")
        for reason in blocking_reasons:
            lines.append(f"- {reason}")
        lines.append("")

    if missing_scanners:
        lines.append("## Missing External Scanners")
        lines.append(
            "The following deterministic scanners were not installed in this environment "
            "(results were NOT fabricated): "
            + ", ".join(f"`{name}`" for name in missing_scanners)
        )
        lines.append("")

    lines.append("## Deterministic Scanner Evidence")
    lines.append("")
    lines.append(format_deterministic_scanner_evidence(scan_summary))
    lines.append("")
    lines.append("## Independent SecurityAgent Review")
    lines.append("")
    if agent_report is not None:
        lines.append(agent_report.strip() or "NO FINDINGS")
        lines.append("")
        lines.append(
            "Parsed SecurityAgent findings: "
            f"CRITICAL={agent_findings['CRITICAL']}, HIGH={agent_findings['HIGH']}, "
            f"MEDIUM={agent_findings['MEDIUM']}, LOW={agent_findings['LOW']}, "
            f"MUST_FIX={agent_findings['MUST_FIX']}"
        )
    else:
        lines.append("_Skipped (--deterministic-only mode)._")

    return "\n".join(lines).rstrip() + "\n"


def build_security_review_prompt(
    change_id: str,
    cr_text: str,
    repo_context: str,
    diff_text: str,
    verification_text: str,
    scanner_evidence_md: str,
) -> str:
    """Build an isolated security review prompt (never includes CoderAgent report or session)."""
    bounded_diff = diff_text.strip() or "(no uncommitted git diff in campusflow/ or tests/)"
    if len(bounded_diff) > MAX_DIFF_CHARS_FOR_SECURITY:
        bounded_diff = bounded_diff[:MAX_DIFF_CHARS_FOR_SECURITY] + "\n...[TRUNCATED]..."

    return (
        f"Perform an INDEPENDENT SECURITY REVIEW for Change Request {change_id} in strict "
        f"read-only mode.\n"
        f"You are isolated from CoderAgent: do NOT assume any unverified Coder claims and "
        f"base every conclusion strictly on primary artifacts and real deterministic scanner "
        f"outputs below. Deterministic scanners ALREADY ran; do NOT re-run them and NEVER "
        f"fabricate scanner results or expose secret values. Only call `read_repo_file` if you "
        f"genuinely need to inspect an additional file.\n\n"
        f"Review explicitly:\n"
        f"1. Input handling, validation, and injection risks (SQLi, command/path injection).\n"
        f"2. Secrets/PII exposure and redaction.\n"
        f"3. Dependency vulnerabilities (SCA) and SAST findings from deterministic scanners.\n"
        f"4. Least-privilege tool permissions and prompt-injection exposure.\n"
        f"5. Authorization, privilege escalation, IDOR, and untrusted client-supplied "
        f"identity/role inputs (e.g. trusting client headers/flags such as X-Is-Admin or "
        f"client-provided owner_id without server-side verification).\n\n"
        f"Format every finding starting with `[CRITICAL]`, `[HIGH]`, `[MEDIUM]`, `[LOW]`, or "
        f"`[MUST FIX]` with exact file/scanner evidence citations. "
        f"Never dismiss a concrete security gap (missing access control on a role-restricted "
        f"operation, unmitigated injection/output-escaping risk, or over-exposed data) as "
        f"`NO FINDINGS` just because other unrelated endpoints are public or tests pass; "
        f"every concrete security gap identified in your analysis MUST carry an explicit severity "
        f"tag, and reserve `NO FINDINGS` strictly for when no real security gaps exist.\n\n"
        f"Change Request ({change_id}):\n{cr_text}\n\n"
        f"Repository Reference Docs:\n{repo_context}\n\n"
        f"Git Diff (bounded):\n{bounded_diff}\n\n"
        f"Deterministic Verification Evidence:\n{verification_text}\n\n"
        f"Deterministic Security Scanner Evidence:\n{scanner_evidence_md}"
    )


async def run_security_review(
    change_id: str,
    *,
    runs_dir: Path = RUNS_DIR,
    agent_runner: AgentRunnerFn = run_adk_agent,
    diff_provider: DiffProviderFn = get_git_diff,
    scanner_runner: SecurityScannerFn = run_security_scans,
    verification_filename: str = "05-verification.txt",
    output_filename: str = "07-security-report.md",
    run_security_agent: bool = True,
    transition_to_human_review: bool = True,
) -> dict[str, Any]:
    """Run deterministic security scanners and isolated read-only SecurityAgent after Verification.

    Records 'security' verdict ('PASS', 'BLOCKED', or 'INCOMPLETE') in factory-state.json via
    state.transition_state. When transition_to_human_review=True, transitions status to
    AWAITING_HUMAN_REVIEW so Human Gate 2 can triage findings and trigger the Fix cycle while
    require_security_passed blocks release until security == 'PASS'.
    """
    _assert_security_agent_least_privilege()

    normalized = change_id.strip().upper()
    require_plan_approved(normalized, runs_dir=runs_dir)
    verification_path = require_verification_passed(
        normalized,
        runs_dir=runs_dir,
        report_filename=verification_filename,
    )

    run_dir = get_run_dir(normalized, runs_dir=runs_dir)
    cr_path = run_dir / "00-change-request.md"
    cr_text = cr_path.read_text(encoding="utf-8") if cr_path.is_file() else ""
    verification_text = verification_path.read_text(encoding="utf-8")
    repo_context = _load_repo_context(SECURITY_CONTEXT_DOCS)

    diff_info = diff_provider()
    diff_text = diff_info.get("diff", "") if isinstance(diff_info, dict) else ""

    scan_summary = scanner_runner()
    scanner_evidence_md = format_deterministic_scanner_evidence(scan_summary)

    agent_report: str | None = None
    agent_findings = {
        "CRITICAL": 0,
        "HIGH": 0,
        "MEDIUM": 0,
        "LOW": 0,
        "MUST_FIX": 0,
        "total": 0,
        "blocks_flow": False,
    }
    if run_security_agent:
        prompt = build_security_review_prompt(
            normalized,
            cr_text,
            repo_context,
            diff_text,
            verification_text,
            scanner_evidence_md,
        )
        # Fresh isolated session (initial_state=None) — zero shared context with CoderAgent.
        agent_report = await agent_runner(security_agent, prompt, None)
        agent_findings = parse_security_findings(agent_report)

    blocking_reasons = list(scan_summary.get("blocking_reasons") or [])
    if agent_findings["blocks_flow"]:
        blocking_reasons.append(
            "SecurityAgent reported blocking findings "
            f"(CRITICAL={agent_findings['CRITICAL']}, HIGH={agent_findings['HIGH']}, "
            f"MUST_FIX={agent_findings['MUST_FIX']})"
        )

    deterministic_blocked = bool(scan_summary.get("blocks_flow", False))
    blocks_flow = deterministic_blocked or bool(agent_findings["blocks_flow"])
    missing_scanners = list(scan_summary.get("missing_scanners") or [])

    if blocks_flow:
        security_verdict = "BLOCKED"
    elif missing_scanners or scan_summary.get("status") == "INCOMPLETE":
        security_verdict = "INCOMPLETE"
    else:
        security_verdict = "PASS"

    report_text = format_security_report(
        normalized,
        scan_summary,
        overall_verdict=security_verdict,
        blocks_flow=blocks_flow,
        blocking_reasons=blocking_reasons,
        agent_report=agent_report,
        agent_findings=agent_findings,
    )
    report_path = run_dir / output_filename
    report_path.write_text(report_text, encoding="utf-8")

    next_status = "AWAITING_HUMAN_REVIEW" if transition_to_human_review else "INDEPENDENT_REVIEW"
    state = transition_state(
        normalized,
        next_status,
        extra_updates={"security": security_verdict},
        runs_dir=runs_dir,
    )

    return {
        "change_id": normalized,
        "ok": security_verdict == "PASS",
        "status": state["status"],
        "security": security_verdict,
        "blocks_flow": blocks_flow,
        "blocking_reasons": blocking_reasons,
        "missing_scanners": missing_scanners,
        "security_report": str(report_path),
        "severity_counts": scan_summary.get("severity_counts", {}),
        "scanners": scan_summary.get("scanners", {}),
        "agent_findings": agent_findings,
    }
