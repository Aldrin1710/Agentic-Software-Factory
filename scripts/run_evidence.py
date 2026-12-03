from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_app.evidence import run_evidence_packaging  # noqa: E402
from factory_app.gates import GateBlockedError  # noqa: E402
from factory_app.orchestrator import RateLimitExhaustedError  # noqa: E402
from factory_app.state import RUNS_DIR  # noqa: E402


def main(
    argv: list[str] | None = None,
    *,
    runs_dir: Path | None = None,
    agent_runner=None,
    diff_provider=None,
) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args or len(args) > 2:
        raise SystemExit(
            "Usage: python scripts/run_evidence.py CR-001 [--deterministic-only]"
        )

    change_id = args[0].strip().upper()
    deterministic_only = False
    if len(args) == 2:
        if args[1] != "--deterministic-only":
            raise SystemExit(
                f"Unknown flag: {args[1]!r}. Supported flag: --deterministic-only"
            )
        deterministic_only = True

    kwargs: dict = {
        "runs_dir": runs_dir or RUNS_DIR,
        "run_evidence_agent": not deterministic_only,
    }
    if agent_runner is not None:
        kwargs["agent_runner"] = agent_runner
    if diff_provider is not None:
        kwargs["diff_provider"] = diff_provider

    try:
        result = asyncio.run(run_evidence_packaging(change_id, **kwargs))
    except GateBlockedError as exc:
        raise SystemExit(f"BLOCKED BY GATE: {exc}") from exc
    except RateLimitExhaustedError as exc:
        raise SystemExit(str(exc)) from None
    except (FileNotFoundError, ValueError) as exc:
        raise SystemExit(f"Run error: {exc}") from exc

    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
