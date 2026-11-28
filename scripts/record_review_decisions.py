from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_app.gates import GateBlockedError  # noqa: E402
from factory_app.review_cycle import (  # noqa: E402
    ReviewFindingDecision,
    record_human_review_decisions,
)
from factory_app.state import RUNS_DIR  # noqa: E402


def _parse_finding_spec(raw: str) -> ReviewFindingDecision:
    parts = raw.split("|")
    if len(parts) not in {5, 6}:
        raise ValueError(
            "Each --finding must use format "
            "'ID|SEVERITY|DECISION|SUMMARY|REASON' or 'ID|SEVERITY|DECISION|SUMMARY|REASON|SOURCE'"
        )
    finding_id, severity, decision, summary, reason = parts[:5]
    source = parts[5] if len(parts) == 6 else "reviewer"
    return ReviewFindingDecision(
        finding_id=finding_id,
        severity=severity,
        decision=decision,
        summary=summary,
        reason=reason,
        source=source,
    ).normalized()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Record Human Reviewer triage decisions into "
            "runs/<CR-ID>/08-human-review-decisions.md and .json."
        )
    )
    parser.add_argument("change_id", help="Change Request ID, e.g. CR-001")
    parser.add_argument(
        "--finding",
        action="append",
        default=[],
        help="Finding decision in format 'ID|SEVERITY|DECISION|SUMMARY|REASON[|SOURCE]'",
    )
    parser.add_argument(
        "--decisions-file",
        type=Path,
        default=None,
        help="JSON file containing a list of finding decision objects",
    )
    parser.add_argument(
        "--approve-clean",
        action="store_true",
        help="Approve review with zero findings requiring fixes",
    )
    parser.add_argument(
        "--reason",
        default="",
        help="Overall rationale for the review gate decision",
    )
    parser.add_argument(
        "--reviewer",
        default=None,
        help="Override Human Reviewer display name (defaults to GATE_OWNERS['review'])",
    )
    return parser


def main(argv: list[str] | None = None, *, runs_dir: Path | None = None) -> int:
    parser = _build_parser()
    parsed = parser.parse_args(argv)

    decisions: list[ReviewFindingDecision | dict] = []
    if parsed.decisions_file is not None:
        raw_items = json.loads(parsed.decisions_file.read_text(encoding="utf-8"))
        if not isinstance(raw_items, list):
            raise SystemExit("Decisions JSON file must contain a JSON array of findings.")
        decisions.extend(raw_items)

    try:
        for spec in parsed.finding:
            decisions.append(_parse_finding_spec(spec))
    except ValueError as exc:
        raise SystemExit(f"Invalid --finding argument: {exc}") from exc

    if not decisions and not parsed.approve_clean:
        raise SystemExit(
            "Provide at least one --finding / --decisions-file or pass --approve-clean."
        )

    try:
        result = record_human_review_decisions(
            parsed.change_id,
            decisions,
            overall_reason=parsed.reason,
            recorded_by=parsed.reviewer,
            runs_dir=runs_dir or RUNS_DIR,
        )
    except FileNotFoundError as exc:
        raise SystemExit(f"Run not found: {exc}") from exc
    except (ValueError, GateBlockedError) as exc:
        raise SystemExit(f"BLOCKED BY HUMAN GATE: {exc}") from exc

    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
