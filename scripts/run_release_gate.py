from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_app.gates import GateBlockedError  # noqa: E402
from factory_app.release import evaluate_release_readiness, record_release_decision  # noqa: E402
from factory_app.state import RUNS_DIR  # noqa: E402


def main(
    argv: list[str] | None = None,
    *,
    runs_dir: Path | None = None,
) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) < 2:
        raise SystemExit(
            'Usage:\n'
            '  python scripts/run_release_gate.py CR-001 --check\n'
            '  python scripts/run_release_gate.py CR-001 APPROVED "reason"'
        )

    change_id = args[0].strip().upper()
    target_runs_dir = runs_dir or RUNS_DIR

    if args[1] == "--check":
        if len(args) != 2:
            raise SystemExit("Usage: python scripts/run_release_gate.py CR-001 --check")
        result = evaluate_release_readiness(change_id, runs_dir=target_runs_dir)
        print(json.dumps(result, indent=2))
        return 0 if result["ready"] else 1

    if len(args) < 3:
        raise SystemExit(
            'Usage: python scripts/run_release_gate.py CR-001 APPROVED "reason"'
        )

    decision = args[1].strip().upper()
    reason = " ".join(args[2:]).strip()
    try:
        result = record_release_decision(
            change_id,
            decision,
            reason,
            runs_dir=target_runs_dir,
        )
    except (GateBlockedError, ValueError, FileNotFoundError) as exc:
        raise SystemExit(f"BLOCKED BY RELEASE GATE: {exc}") from exc

    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
