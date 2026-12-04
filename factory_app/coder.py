from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from .agents import coder_agent
from .gates import require_plan_approved
from .orchestrator import AgentRunnerFn, _load_repo_context, _run_context, run_adk_agent
from .state import REPO_ROOT, RUNS_DIR, load_state, transition_state

MAX_VERIFICATION_CHARS_FOR_CODER = 8_000

CODER_CONTEXT_FILES = (
    "campusflow/domain.py",
    "campusflow/errors.py",
    "campusflow/repository.py",
    "campusflow/service.py",
    "campusflow/api.py",
    "tests/product/test_service.py",
)


def sort_product_imports(*, repo_root: Path | None = None) -> None:
    """Deterministically sort imports (ruff I001 only) under campusflow/ and tests/product/."""
    root = repo_root or REPO_ROOT
    targets = [rel for rel in ("campusflow", "tests/product") if (root / rel).is_dir()]
    if not targets:
        return
    try:
        subprocess.run(
            [sys.executable, "-m", "ruff", "check", "--select", "I001", "--fix", *targets],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        pass


def _extract_failed_verification_blocks(verif_text: str) -> str:
    """Extract only failing '--- CHECK N: FAIL ...' blocks from 05-verification.txt."""
    pattern = re.compile(r"(?m)^--- CHECK \d+: (PASS|FAIL)\b.*$")
    matches = list(pattern.finditer(verif_text))
    if not matches:
        return verif_text.strip()

    failed_blocks: list[str] = []
    for idx, match in enumerate(matches):
        if match.group(1) != "FAIL":
            continue
        start = match.start()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(verif_text)
        failed_blocks.append(verif_text[start:end].strip())

    if failed_blocks:
        return "\n\n".join(failed_blocks)
    return verif_text.strip()


def select_coder_context_files(
    plan_text: str, *, repo_root: Path = REPO_ROOT
) -> tuple[str, ...]:
    """Extract referenced campusflow/*.py and tests/product/*.py paths from 02-plan.md."""
    normalized_text = plan_text.replace("\\", "/")
    pattern = re.compile(r"\b((?:campusflow|tests/product)/[A-Za-z0-9_./-]+\.py)\b")
    selected: list[str] = []
    seen: set[str] = set()
    for rel in pattern.findall(normalized_text):
        normalized_rel = rel.replace("\\", "/")
        if normalized_rel in seen:
            continue
        if (repo_root / normalized_rel).is_file():
            seen.add(normalized_rel)
            selected.append(normalized_rel)
    if selected:
        return tuple(selected)
    return CODER_CONTEXT_FILES


def _ensure_coder_report_sections(change_id: str, raw_report: str) -> str:
    """Guarantee 04-coder-report.md follows the 4-section contract even on brief LLM replies."""
    text = raw_report.strip()
    required_markers = (
        "summary of changes",
        "exact files",
        "tests added",
        "remaining risks",
    )
    lower = text.lower()
    if all(marker in lower for marker in required_markers):
        return text

    from .tools import get_git_diff

    diff_info = get_git_diff()
    diff_text = diff_info.get("diff", "") if isinstance(diff_info, dict) else ""
    changed_files = sorted(
        {m.group(1).strip() for m in re.finditer(r"(?m)^diff --git a/\S+ b/(\S+)", diff_text)}
    )
    product_files = [f for f in changed_files if f.startswith("campusflow/")]
    test_files = [f for f in changed_files if f.startswith("tests/")]

    files_md = (
        "\n".join(f"- `{p}`" for p in changed_files)
        if changed_files
        else "- (no uncommitted git diff detected under campusflow/ or tests/)"
    )
    tests_md = (
        "\n".join(f"- `{p}`" for p in test_files)
        if test_files
        else "- (see 05-verification.txt for deterministic test execution results)"
    )
    summary_body = text or f"Implemented approved plan for {change_id}."
    if product_files and not any(p in summary_body for p in product_files):
        summary_body += "\n- Updated product modules: " + ", ".join(f"`{p}`" for p in product_files)

    return (
        f"# Coder Report — {change_id}\n\n"
        f"## Summary of Changes Mapped to Approved Plan\n{summary_body}\n\n"
        f"## Exact Files Modified/Created\n{files_md}\n\n"
        f"## Tests Added/Updated\n{tests_md}\n\n"
        f"## Remaining Risks or Blockers\n- None reported by CoderAgent; "
        f"pending deterministic verification (`05-verification.txt`) and independent review."
    )


async def run_coder(
    change_id: str,
    *,
    runs_dir: Path = RUNS_DIR,
    agent_runner: AgentRunnerFn = run_adk_agent,
) -> dict[str, Any]:
    """Run CoderAgent strictly after verifying Human Plan Gate approval."""
    normalized = change_id.strip().upper()
    decision = require_plan_approved(normalized, runs_dir=runs_dir)

    run_dir = runs_dir / normalized
    plan_path = run_dir / "02-plan.md"
    cr_path = run_dir / "00-change-request.md"
    if not plan_path.is_file():
        raise FileNotFoundError(f"Approved plan not found: {plan_path}")

    cr_text = cr_path.read_text(encoding="utf-8")
    plan_text = plan_path.read_text(encoding="utf-8")

    current_state = load_state(normalized, runs_dir=runs_dir)
    verification_path = run_dir / "05-verification.txt"
    is_verification_recovery = (
        current_state.get("status") == "VERIFICATION_FAILED" and verification_path.is_file()
    )

    recovery_section = ""
    extra_updates: dict[str, Any] | None = None
    transition_note = "Starting CoderAgent implementation."
    next_iteration = int(current_state.get("iterations", 0) or 0)
    if is_verification_recovery:
        next_iteration += 1
        extra_updates = {"iterations": next_iteration}
        transition_note = (
            f"Retrying CoderAgent after VERIFICATION_FAILED (iteration {next_iteration})."
        )
        verif_text = _extract_failed_verification_blocks(
            verification_path.read_text(encoding="utf-8")
        )
        if len(verif_text) > MAX_VERIFICATION_CHARS_FOR_CODER:
            verif_text = verif_text[:MAX_VERIFICATION_CHARS_FOR_CODER] + "\n...[TRUNCATED]..."
        recovery_section = (
            f"Previous Deterministic Verification Failure (05-verification.txt):\n"
            f"{verif_text}"
        )

    transition_state(
        normalized,
        "IMPLEMENTING",
        extra_updates=extra_updates,
        actor="CoderAgent",
        note=transition_note,
        runs_dir=runs_dir,
    )

    selected_context_files = select_coder_context_files(plan_text + "\n" + recovery_section)
    coder_context = _load_repo_context(selected_context_files)

    report_contract = (
        "Your final response MUST be a structured Markdown report with these exact 4 sections:\n"
        "## Summary of Changes Mapped to Approved Plan\n"
        "## Exact Files Modified/Created\n"
        "## Tests Added/Updated\n"
        "## Remaining Risks or Blockers\n\n"
    )
    tool_guidance = (
        "Use bounded tools only under campusflow/ and tests/product/. "
        "Never modify docs/REQUIREMENTS.md or docs/SPEC.md and never weaken tests. "
        "Never create temporary, placeholder, stub, or notes files outside the approved plan. "
        "The selected product and test files are already provided below; do NOT call "
        "`list_repo_files` or `read_repo_file` for files already shown here, "
        "but if you need to edit a file under campusflow/ or tests/product/ that is NOT shown "
        "below, read it first with `read_repo_file` before editing.\n\n"
    )

    if is_verification_recovery:
        coder_prompt = (
            f"VERIFICATION RECOVERY MODE for {normalized} (Iteration {next_iteration}):\n"
            f"Your ONLY task right now is to fix the exact deterministic verification failures "
            f"reported in `05-verification.txt` below by calling `edit_product_file` or "
            f"`write_product_file`. Do NOT claim you fixed anything without actually executing "
            f"the edit/write tool on the failing file(s). Keep the existing approved feature "
            f"intact and fix every pytest/ruff error.\n\n"
            f"{recovery_section}\n\n"
            f"{tool_guidance}"
            f"{report_contract}"
            f"Current Product & Test Files:\n{coder_context}\n\n"
            f"Reference — Human plan approval: {decision.get('decision')} by "
            f"{decision.get('recorded_by')} ({decision.get('reason')})\n\n"
            f"Reference — Change Request:\n{cr_text}\n\n"
            f"Reference — Approved Plan:\n{plan_text}"
        )
    else:
        coder_prompt = (
            f"Implement the human-approved plan for {normalized}. "
            f"{tool_guidance}"
            f"{report_contract}"
            f"Human plan approval: {decision.get('decision')} by {decision.get('recorded_by')} "
            f"({decision.get('reason')})\n\n"
            f"Change Request:\n{cr_text}\n\n"
            f"Approved Plan:\n{plan_text}\n\n"
            f"Current Product & Test Files:\n{coder_context}"
        )

    with _run_context(
        change_id=normalized,
        runs_dir=runs_dir,
        stage="coder",
        resume_command=f"uv run python scripts/run_coder.py {normalized}",
    ):
        coder_report = await agent_runner(coder_agent, coder_prompt, None)
    sort_product_imports()
    formatted_report = _ensure_coder_report_sections(normalized, coder_report)
    coder_path = run_dir / "04-coder-report.md"
    coder_path.write_text(formatted_report + "\n", encoding="utf-8")

    state = transition_state(normalized, "VERIFICATION_RUNNING", runs_dir=runs_dir)
    return {
        "change_id": normalized,
        "status": state["status"],
        "coder_report": str(coder_path),
        "plan_decision": decision,
    }
