from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_app.gates import GateBlockedError  # noqa: E402
from factory_app.orchestrator import RateLimitExhaustedError  # noqa: E402
from factory_app.review_cycle import DEFAULT_MAX_FIX_ITERATIONS, run_fix_cycle  # noqa: E402
from factory_app.state import RUNS_DIR  # noqa: E402


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run Fix (09) -> Deterministic Re-verification (10) -> "
            "Independent Re-review (11) for accepted MUST FIX findings."
        )
    )
    parser.add_argument("change_id", help="Change Request ID, e.g. CR-001")
    parser.add_argument(
        "--max-iterations",
        type=int,
        default=DEFAULT_MAX_FIX_ITERATIONS,
        help="Maximum allowed fix iterations to prevent token-burning loops",
    )
    return parser


def main(
    argv: list[str] | None = None,
    *,
    runs_dir: Path | None = None,
    agent_runner=None,
    verifier=None,
    diff_provider=None,
) -> int:
    parser = _build_parser()
    parsed = parser.parse_args(argv)

    kwargs: dict = {
        "runs_dir": runs_dir or RUNS_DIR,
        "max_iterations": parsed.max_iterations,
    }
    if agent_runner is not None:
        kwargs["agent_runner"] = agent_runner
    if verifier is not None:
        kwargs["verifier"] = verifier
    if diff_provider is not None:
        kwargs["diff_provider"] = diff_provider

    try:
        result = asyncio.run(run_fix_cycle(parsed.change_id, **kwargs))
    except RateLimitExhaustedError as exc:
        raise SystemExit(str(exc)) from None
    except FileNotFoundError as exc:
        raise SystemExit(f"Run not found: {exc}") from exc
    except (ValueError, GateBlockedError) as exc:
        raise SystemExit(f"BLOCKED BY HUMAN GATE: {exc}") from exc

    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
