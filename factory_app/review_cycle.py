from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .agents import coder_agent, reviewer_agent
from .coder import sort_product_imports
from .gates import (
    GATE_OWNERS,
    GateBlockedError,
    record_gate_decision,
    require_plan_approved,
    require_verification_passed,
)
from .orchestrator import (
    CODER_CONTEXT_FILES,
    AgentRunnerFn,
    _load_repo_context,
    _run_context,
    run_adk_agent,
    select_coder_context_files,
)
from .review import _assert_reviewer_is_read_only
from .state import RUNS_DIR, get_run_dir, load_state, transition_state
from .tools import get_git_diff, run_baseline_verification
from .verification import (
    MAX_DIFF_CHARS_FOR_PROMPT,
    DiffProviderFn,
    VerifierFn,
    format_verification_report,
)

VALID_SEVERITIES = {"MUST FIX", "SHOULD FIX", "OPTIONAL"}
VALID_FINDING_DECISIONS = {"ACCEPTED", "MODIFIED", "DEFERRED", "REJECTED"}
ACTIONABLE_FINDING_DECISIONS = {"ACCEPTED", "MODIFIED"}
VALID_SOURCES = {"reviewer", "security"}
DEFAULT_MAX_FIX_ITERATIONS = 3
SecurityScannerFn = Callable[[], dict[str, Any]]
REREVIEW_CONTEXT_DOCS = (
    "docs/REQUIREMENTS.md",
    "docs/SPEC.md",
    "docs/ARCHITECTURE.md",
)


@dataclass(frozen=True)
class ReviewFindingDecision:
    """Auditable Human Reviewer triage decision for a single review or security finding."""

    finding_id: str
    severity: str
    summary: str
    decision: str
    reason: str
    source: str = "reviewer"

    def normalized(self) -> ReviewFindingDecision:
        finding_id = self.finding_id.strip()
        severity = re.sub(r"\s+", " ", self.severity.strip().upper())
        summary = self.summary.strip()
        decision = self.decision.strip().upper()
        reason = self.reason.strip()
        source = self.source.strip().lower() or "reviewer"

        if not finding_id:
            raise ValueError("Finding decision requires a non-empty finding_id")
        if severity not in VALID_SEVERITIES:
            raise ValueError(
                f"Invalid severity {severity!r}; expected one of {sorted(VALID_SEVERITIES)}"
            )
        if not summary:
            raise ValueError(f"Finding {finding_id!r} requires a non-empty summary")
        if decision not in VALID_FINDING_DECISIONS:
            raise ValueError(
                f"Invalid decision {decision!r}; expected one of {sorted(VALID_FINDING_DECISIONS)}"
            )
        if not reason:
            raise ValueError(f"Finding {finding_id!r} requires a non-empty human reason")
        if source not in VALID_SOURCES:
            raise ValueError(
                f"Invalid source {source!r}; expected one of {sorted(VALID_SOURCES)}"
            )

        return ReviewFindingDecision(
            finding_id=finding_id,
            severity=severity,
            summary=summary,
            decision=decision,
            reason=reason,
            source=source,
        )

    def to_dict(self) -> dict[str, str]:
        return {
            "finding_id": self.finding_id,
            "source": self.source,
            "severity": self.severity,
            "summary": self.summary,
            "decision": self.decision,
            "reason": self.reason,
        }

    @classmethod
    def from_raw(cls, item: ReviewFindingDecision | dict[str, Any]) -> ReviewFindingDecision:
        if isinstance(item, ReviewFindingDecision):
            return item.normalized()
        return cls(
            finding_id=str(item.get("finding_id", "")),
            severity=str(item.get("severity", "")),
            summary=str(item.get("summary", "")),
            decision=str(item.get("decision", "")),
            reason=str(item.get("reason", "")),
            source=str(item.get("source", "reviewer")),
        ).normalized()


def parse_review_findings(
    report_text: str,
    *,
    default_source: str = "reviewer",
) -> list[dict[str, str]]:
    """Deterministically extract review/security findings mapped to MUST/SHOULD/OPTIONAL."""
    findings: list[dict[str, str]] = []
    current_severity: str | None = None
    counter = 0

    severity_pattern = re.compile(
        r"\b(MUST\s+FIX|SHOULD\s+FIX|OPTIONAL|CRITICAL|HIGH|MEDIUM|LOW)\b",
        re.IGNORECASE,
    )
    explicit_id_pattern = re.compile(r"\b((?:REV|SEC|FINDING)-\d+)\b", re.IGNORECASE)

    def _normalize_severity(raw_label: str) -> str | None:
        token = re.sub(r"\s+", " ", raw_label.strip().upper())
        if token in VALID_SEVERITIES:
            return token
        if default_source == "security":
            return {
                "CRITICAL": "MUST FIX",
                "HIGH": "MUST FIX",
                "MEDIUM": "SHOULD FIX",
                "LOW": "OPTIONAL",
            }.get(token)
        return None

    for raw_line in report_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        # Section heading such as "## MUST FIX" or "### SHOULD FIX"
        if line.startswith("#"):
            match = severity_pattern.search(line)
            current_severity = _normalize_severity(match.group(1)) if match else None
            continue

        inline_match = severity_pattern.search(line)
        is_bullet = line.startswith(("-", "*")) or bool(re.match(r"^\d+[.)]\s+", line))

        severity: str | None = None
        if inline_match:
            severity = _normalize_severity(inline_match.group(1))
        elif is_bullet and current_severity:
            severity = current_severity

        if not severity:
            continue

        cleaned = re.sub(r"^[-*]\s+|^\d+[.)]\s+", "", line).strip()
        cleaned = re.sub(
            r"^[\[*]*\s*(?:MUST\s+FIX|SHOULD\s+FIX|OPTIONAL|CRITICAL|HIGH|MEDIUM|LOW)"
            r"\s*[\]*]*\s*[:\-—]*\s*",
            "",
            cleaned,
            flags=re.IGNORECASE,
        ).strip()
        if not cleaned or cleaned.lower() in {"none", "none.", "n/a", "no findings"}:
            continue

        counter += 1
        id_match = explicit_id_pattern.search(cleaned)
        if id_match:
            finding_id = id_match.group(1).upper()
            summary = cleaned.replace(id_match.group(0), "", 1).lstrip(":-— ").strip() or cleaned
        else:
            prefix = "SEC" if default_source == "security" else "REV"
            finding_id = f"{prefix}-{counter:03d}"
            summary = cleaned

        findings.append(
            {
                "finding_id": finding_id,
                "source": default_source,
                "severity": severity,
                "summary": summary,
            }
        )

    return findings


def render_human_review_decisions_md(
    change_id: str,
    decisions: Sequence[ReviewFindingDecision],
    *,
    gate_decision: str,
    next_status: str,
    overall_reason: str,
    recorded_by: str,
    recorded_at: str,
) -> str:
    """Render auditable Markdown report for 08-human-review-decisions.md."""
    accepted_must_fix = [
        d
        for d in decisions
        if d.severity == "MUST FIX" and d.decision in ACTIONABLE_FINDING_DECISIONS
    ]

    lines = [
        f"# Human Review Decisions — {change_id}",
        "",
        f"- **Change ID:** {change_id}",
        f"- **Human Reviewer:** {recorded_by}",
        f"- **Recorded At (UTC):** {recorded_at}",
        f"- **Overall Review Gate Decision:** `{gate_decision}`",
        f"- **Resulting Factory Status:** `{next_status}`",
        f"- **Rationale:** {overall_reason}",
        "",
        "## Finding Triage",
        "",
    ]

    if decisions:
        lines.extend(
            [
                "| ID | Source | Severity | Decision | Summary | Human Reason |",
                "|---|---|---|---|---|---|",
            ]
        )
        for item in decisions:
            summary = item.summary.replace("|", "\\|")
            reason = item.reason.replace("|", "\\|")
            lines.append(
                f"| `{item.finding_id}` | {item.source} | **{item.severity}** | "
                f"`{item.decision}` | {summary} | {reason} |"
            )
    else:
        lines.append("_No review findings required triage._")

    lines.extend(["", "## Accepted MUST FIX Findings", ""])
    if accepted_must_fix:
        for item in accepted_must_fix:
            lines.append(
                f"- **{item.finding_id}** ({item.source}): {item.summary} "
                f"— _Reason: {item.reason}_"
            )
    else:
        lines.append("_None. No fix iteration required._")

    return "\n".join(lines).rstrip() + "\n"


def record_human_review_decisions(
    change_id: str,
    decisions: Sequence[ReviewFindingDecision | dict[str, Any]],
    *,
    overall_reason: str = "",
    recorded_by: str | None = None,
    runs_dir: Path = RUNS_DIR,
) -> dict[str, Any]:
    """Record Human Reviewer triage decisions into 08-human-review-decisions.md & .json."""
    normalized_id = change_id.strip().upper()
    require_verification_passed(normalized_id, runs_dir=runs_dir)

    run_dir = get_run_dir(normalized_id, runs_dir=runs_dir)
    review_report_path = run_dir / "06-review-report.md"
    if not review_report_path.is_file():
        raise GateBlockedError(
            f"Cannot record human review decisions for {normalized_id}: "
            f"missing independent review report {review_report_path.name}."
        )

    normalized_decisions = [ReviewFindingDecision.from_raw(item) for item in decisions]
    accepted_must_fix = [
        item
        for item in normalized_decisions
        if item.severity == "MUST FIX" and item.decision in ACTIONABLE_FINDING_DECISIONS
    ]

    if accepted_must_fix:
        gate_decision = "MODIFIED"
        resolved_reason = (
            overall_reason.strip()
            or f"Accepted {len(accepted_must_fix)} MUST FIX finding(s) requiring fix cycle."
        )
    else:
        gate_decision = "APPROVED"
        resolved_reason = (
            overall_reason.strip()
            or "No accepted MUST FIX findings; approved for evidence packaging."
        )

    reviewer_name = recorded_by or GATE_OWNERS["review"]
    evidence, json_path = record_gate_decision(
        normalized_id,
        "review",
        gate_decision,
        resolved_reason,
        runs_dir=runs_dir,
        recorded_by=reviewer_name,
    )

    state = load_state(normalized_id, runs_dir=runs_dir)
    evidence["findings"] = [item.to_dict() for item in normalized_decisions]
    evidence["accepted_must_fix_ids"] = [item.finding_id for item in accepted_must_fix]
    evidence["markdown_report"] = "08-human-review-decisions.md"
    json_path.write_text(json.dumps(evidence, indent=2), encoding="utf-8")

    md_content = render_human_review_decisions_md(
        normalized_id,
        normalized_decisions,
        gate_decision=gate_decision,
        next_status=state["status"],
        overall_reason=resolved_reason,
        recorded_by=reviewer_name,
        recorded_at=evidence["recorded_at"],
    )
    md_path = run_dir / "08-human-review-decisions.md"
    md_path.write_text(md_content, encoding="utf-8")

    return {
        "change_id": normalized_id,
        "status": state["status"],
        "gate_decision": gate_decision,
        "accepted_must_fix": [item.to_dict() for item in accepted_must_fix],
        "markdown_path": str(md_path),
        "json_path": str(json_path),
    }


def require_fix_authorized(change_id: str, *, runs_dir: Path = RUNS_DIR) -> dict[str, Any]:
    """Ensure a fix cycle only executes after Human Reviewer accepted >= 1 MUST FIX finding."""
    normalized_id = change_id.strip().upper()
    require_plan_approved(normalized_id, runs_dir=runs_dir)

    state = load_state(normalized_id, runs_dir=runs_dir)
    if state.get("status") not in {"FIX_IN_PROGRESS", "VERIFICATION_FAILED"}:
        raise GateBlockedError(
            f"Fix cycle for {normalized_id} is not authorized in status {state.get('status')!r}; "
            f"expected 'FIX_IN_PROGRESS' (or retry from 'VERIFICATION_FAILED')."
        )

    run_dir = get_run_dir(normalized_id, runs_dir=runs_dir)
    md_path = run_dir / "08-human-review-decisions.md"
    json_path = run_dir / "08-human-review-decisions.json"
    if not md_path.is_file() or not json_path.is_file():
        raise GateBlockedError(
            f"Missing human review decision artifacts (08-human-review-decisions.md/.json) "
            f"for {normalized_id}."
        )

    payload = json.loads(json_path.read_text(encoding="utf-8"))
    accepted = [
        item
        for item in payload.get("findings", [])
        if item.get("severity") == "MUST FIX"
        and item.get("decision") in ACTIONABLE_FINDING_DECISIONS
    ]
    if not accepted:
        raise GateBlockedError(
            f"No accepted MUST FIX findings recorded for {normalized_id}; "
            f"fix cycle is not authorized."
        )

    return {
        "decision_payload": payload,
        "accepted_must_fix": accepted,
        "decisions_md": md_path.read_text(encoding="utf-8"),
    }


def parse_rereview_verdict(report_text: str) -> str:
    """Deterministically extract ALL_MUST_FIX_RESOLVED vs REMAINING_MUST_FIX from 11-rereview.md."""
    upper = report_text.upper()
    explicit = re.findall(
        r"REREVIEW_VERDICT\s*:\s*(ALL_MUST_FIX_RESOLVED|REMAINING_MUST_FIX)",
        upper,
    )
    if explicit:
        return explicit[-1]
    if "REMAINING_MUST_FIX" in upper:
        return "REMAINING_MUST_FIX"
    if "ALL_MUST_FIX_RESOLVED" in upper:
        return "ALL_MUST_FIX_RESOLVED"
    return "REMAINING_MUST_FIX"


def _build_fix_prompt(
    change_id: str,
    cr_text: str,
    plan_text: str,
    accepted_must_fix: list[dict[str, Any]],
    coder_context: str = "",
    previous_reverification: str = "",
) -> str:
    findings_lines = "\n".join(
        f"- [{item['finding_id']}] ({item.get('source', 'reviewer')}): "
        f"{item['summary']} | Human reason: {item['reason']}"
        for item in accepted_must_fix
    )
    recovery_section = ""
    if previous_reverification.strip():
        recovery_section = (
            "\n\nPrevious Re-verification Failure (10-reverification.txt):\n"
            "Fix every failing check below without weakening tests or altering requirements.\n"
            f"{previous_reverification.strip()[:8_000]}"
        )
    context_section = (
        f"\n\nCurrent Product & Test Files:\n{coder_context}" if coder_context.strip() else ""
    )
    return (
        f"Fix ONLY the accepted MUST FIX findings for Change Request {change_id}. "
        f"Use bounded write tools strictly under `campusflow/` and `tests/product/`. "
        f"Never edit `docs/REQUIREMENTS.md` or `docs/SPEC.md`, never weaken or delete "
        f"existing tests, and add regression tests proving each accepted MUST FIX is resolved. "
        f"Do NOT call `list_repo_files` or `read_repo_file` for files already shown below, "
        f"but if you edit a file under `campusflow/` or `tests/product/` that is NOT shown "
        f"below, read it first with `read_repo_file` and preserve existing tests. "
        f"Keep your fix report concise.\n\n"
        f"Accepted MUST FIX Findings:\n{findings_lines}\n\n"
        f"Change Request ({change_id}):\n{cr_text}\n\n"
        f"Approved Plan:\n{plan_text}"
        f"{recovery_section}"
        f"{context_section}"
    )


def _build_rereview_prompt(
    change_id: str,
    cr_text: str,
    review_report: str,
    decisions_md: str,
    reverification_text: str,
    diff_text: str,
    repo_context: str,
    security_report: str = "",
) -> str:
    bounded_diff = diff_text.strip() or "(no uncommitted git diff in campusflow/ or tests/)"
    if len(bounded_diff) > MAX_DIFF_CHARS_FOR_PROMPT:
        bounded_diff = bounded_diff[:MAX_DIFF_CHARS_FOR_PROMPT] + "\n...[TRUNCATED]..."
    security_section = ""
    if security_report.strip():
        bounded_security = security_report.strip()[:6_000]
        security_section = f"\n\nSecurity Report (07-security-report.md):\n{bounded_security}"
    return (
        f"Perform an INDEPENDENT READ-ONLY re-review for Change Request {change_id}. "
        f"Do NOT trust Coder claims as proof; verify every accepted MUST FIX finding against "
        f"the actual code diff, repository requirements/architecture, and the deterministic "
        f"re-verification output below. The core repository docs are already included below; "
        f"only call read tools if you genuinely need another file. Keep your report concise.\n\n"
        f"End your report with an exact standalone line containing either:\n"
        f"REREVIEW_VERDICT: ALL_MUST_FIX_RESOLVED\n"
        f"or\n"
        f"REREVIEW_VERDICT: REMAINING_MUST_FIX\n\n"
        f"Change Request ({change_id}):\n{cr_text}\n\n"
        f"Original Review Report (06-review-report.md):\n{review_report}"
        f"{security_section}\n\n"
        f"Human Reviewer Decisions (08-human-review-decisions.md):\n{decisions_md}\n\n"
        f"Deterministic Re-verification (10-reverification.txt):\n{reverification_text}\n\n"
        f"Current Git Diff (bounded):\n{bounded_diff}\n\n"
        f"Repository Context:\n{repo_context}"
    )


async def run_fix_cycle(
    change_id: str,
    *,
    runs_dir: Path = RUNS_DIR,
    agent_runner: AgentRunnerFn = run_adk_agent,
    verifier: VerifierFn = run_baseline_verification,
    diff_provider: DiffProviderFn = get_git_diff,
    security_scanner: SecurityScannerFn | None = None,
    max_iterations: int = DEFAULT_MAX_FIX_ITERATIONS,
) -> dict[str, Any]:
    """Execute Fix (09) -> Deterministic Re-verification (10) -> Independent Re-review (11)."""
    normalized_id = change_id.strip().upper()
    authorized = require_fix_authorized(normalized_id, runs_dir=runs_dir)

    state = load_state(normalized_id, runs_dir=runs_dir)
    current_iterations = int(state.get("iterations", 0))
    if current_iterations >= max_iterations:
        raise GateBlockedError(
            f"Fix cycle limit reached for {normalized_id} "
            f"({current_iterations}/{max_iterations} iterations); human intervention required."
        )
    next_iteration = current_iterations + 1

    run_dir = get_run_dir(normalized_id, runs_dir=runs_dir)
    cr_text = (run_dir / "00-change-request.md").read_text(encoding="utf-8")
    plan_text = (run_dir / "02-plan.md").read_text(encoding="utf-8")
    review_report_path = run_dir / "06-review-report.md"
    review_report = (
        review_report_path.read_text(encoding="utf-8") if review_report_path.is_file() else ""
    )
    security_report_path = run_dir / "07-security-report.md"
    security_report = (
        security_report_path.read_text(encoding="utf-8") if security_report_path.is_file() else ""
    )

    # Step 1: Scoped fix by CoderAgent (09-fix-report.md)
    previous_reverification = ""
    prev_reverification_path = run_dir / "10-reverification.txt"
    if state.get("status") == "VERIFICATION_FAILED" and prev_reverification_path.is_file():
        previous_reverification = prev_reverification_path.read_text(encoding="utf-8")

    transition_state(normalized_id, "FIX_IN_PROGRESS", runs_dir=runs_dir)
    dynamic_sources = "\n".join(
        [
            plan_text,
            review_report,
            security_report,
            *(
                f"{item.get('summary', '')} {item.get('reason', '')}"
                for item in authorized["accepted_must_fix"]
            ),
            previous_reverification,
        ]
    )
    fix_context_files = tuple(
        dict.fromkeys([*CODER_CONTEXT_FILES, *select_coder_context_files(dynamic_sources)])
    )
    coder_context = _load_repo_context(fix_context_files)
    fix_prompt = _build_fix_prompt(
        normalized_id,
        cr_text,
        plan_text,
        authorized["accepted_must_fix"],
        coder_context=coder_context,
        previous_reverification=previous_reverification,
    )
    with _run_context(
        change_id=normalized_id,
        runs_dir=runs_dir,
        stage="fix",
        resume_command=f"uv run python scripts/run_fix_cycle.py {normalized_id}",
    ):
        fix_report = await agent_runner(coder_agent, fix_prompt, None)
    sort_product_imports()
    fix_path = run_dir / "09-fix-report.md"
    fix_path.write_text(
        f"# Fix Report — {normalized_id} (Iteration {next_iteration})\n\n"
        f"{fix_report.strip()}\n",
        encoding="utf-8",
    )

    # Step 2: Blocking deterministic re-verification (10-reverification.txt)
    transition_state(normalized_id, "VERIFICATION_RUNNING", runs_dir=runs_dir)
    verification_result = verifier()
    passed = bool(verification_result.get("ok", False))
    reverification_text = format_verification_report(
        normalized_id,
        verification_result,
        label=f"RE-VERIFICATION ITERATION {next_iteration}",
    )
    reverification_path = run_dir / "10-reverification.txt"
    reverification_path.write_text(reverification_text, encoding="utf-8")

    if not passed:
        failed_state = transition_state(
            normalized_id,
            "VERIFICATION_FAILED",
            extra_updates={
                "verification": "FAIL",
                "iterations": next_iteration,
            },
            runs_dir=runs_dir,
        )
        return {
            "change_id": normalized_id,
            "ok": False,
            "status": failed_state["status"],
            "iterations": next_iteration,
            "fix_report": str(fix_path),
            "reverification_report": str(reverification_path),
            "rereview_report": None,
            "rereview_verdict": None,
        }

    # Step 2b: Optional deterministic security re-scan (updates 07-security-report.md & state)
    updated_security_verdict: str | None = None
    if security_scanner is not None:
        from .security import format_security_report

        scan_summary = security_scanner()
        blocking_reasons = list(scan_summary.get("blocking_reasons") or [])
        blocks_flow = bool(scan_summary.get("blocks_flow", False))
        missing_scanners = list(scan_summary.get("missing_scanners") or [])

        if blocks_flow:
            updated_security_verdict = "BLOCKED"
        elif missing_scanners or scan_summary.get("status") == "INCOMPLETE":
            updated_security_verdict = "INCOMPLETE"
        else:
            updated_security_verdict = "PASS"

        empty_agent_findings = {
            "CRITICAL": 0,
            "HIGH": 0,
            "MEDIUM": 0,
            "LOW": 0,
            "MUST_FIX": 0,
            "total": 0,
            "blocks_flow": False,
        }
        security_report = format_security_report(
            normalized_id,
            scan_summary,
            overall_verdict=updated_security_verdict,
            blocks_flow=blocks_flow,
            blocking_reasons=blocking_reasons,
            agent_report=None,
            agent_findings=empty_agent_findings,
        )
        security_report_path.write_text(security_report, encoding="utf-8")

    # Step 3: Independent read-only re-review in an isolated session (11-rereview.md)
    _assert_reviewer_is_read_only()
    diff_info = diff_provider()
    diff_text = diff_info.get("diff", "") if isinstance(diff_info, dict) else ""
    repo_context = _load_repo_context(REREVIEW_CONTEXT_DOCS)
    rereview_prompt = _build_rereview_prompt(
        normalized_id,
        cr_text,
        review_report,
        authorized["decisions_md"],
        reverification_text,
        diff_text,
        repo_context,
        security_report=security_report,
    )
    # initial_state=None enforces strict isolation from CoderAgent context.
    rereview_report = await agent_runner(reviewer_agent, rereview_prompt, None)
    rereview_path = run_dir / "11-rereview.md"
    rereview_path.write_text(
        f"# Independent Re-review — {normalized_id} (Iteration {next_iteration})\n"
        f"- Recorded At (UTC): {datetime.now(timezone.utc).isoformat()}\n\n"
        f"{rereview_report.strip()}\n",
        encoding="utf-8",
    )

    verdict = parse_rereview_verdict(rereview_report)
    review_status = "PASS" if verdict == "ALL_MUST_FIX_RESOLVED" else "CHANGES_REQUESTED"
    final_extra_updates: dict[str, Any] = {
        "verification": "PASS",
        "review": review_status,
        "iterations": next_iteration,
    }
    if updated_security_verdict is not None:
        final_extra_updates["security"] = updated_security_verdict
    final_state = transition_state(
        normalized_id,
        "AWAITING_HUMAN_REVIEW",
        extra_updates=final_extra_updates,
        actor="ReviewerAgent",
        note=f"Completed fix cycle iteration {next_iteration} (verdict={verdict}).",
        runs_dir=runs_dir,
    )
    return {
        "change_id": normalized_id,
        "ok": True,
        "status": final_state["status"],
        "iterations": next_iteration,
        "fix_report": str(fix_path),
        "reverification_report": str(reverification_path),
        "rereview_report": str(rereview_path),
        "rereview_verdict": verdict,
        "security": final_state.get("security"),
    }
