from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_app.gates import GateBlockedError  # noqa: E402
from factory_app.orchestrator import RateLimitExhaustedError  # noqa: E402
from factory_app.security import run_security_review  # noqa: E402
from factory_app.state import RUNS_DIR  # noqa: E402


def _summarize_security(result: dict) -> dict:
    scanners_summary = {
        name: (scan.get("status", "UNKNOWN") if isinstance(scan, dict) else str(scan))
        for name, scan in (result.get("scanners") or {}).items()
    }
    return {
        "change_id": result.get("change_id"),
        "ok": result.get("ok"),
        "status": result.get("status"),
        "security": result.get("security"),
        "blocks_flow": result.get("blocks_flow"),
        "missing_scanners": result.get("missing_scanners", []),
        "scanners": scanners_summary,
        "blocking_reasons": result.get("blocking_reasons", []),
        "security_report": result.get("security_report"),
    }


def main(
    argv: list[str] | None = None,
    *,
    runs_dir: Path | None = None,
    agent_runner=None,
    diff_provider=None,
    scanner_runner=None,
) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        raise SystemExit(
            "Usage: python scripts/run_security.py CR-001 [--deterministic-only] [--verbose]"
        )

    change_id = args[0].strip().upper()
    flags = set(args[1:])
    supported = {"--deterministic-only", "--verbose"}
    unknown = sorted(flags - supported)
    if unknown:
        raise SystemExit(f"Unknown flag(s): {unknown}. Supported: {sorted(supported)}")

    deterministic_only = "--deterministic-only" in flags
    verbose = "--verbose" in flags

    kwargs: dict = {
        "runs_dir": runs_dir or RUNS_DIR,
        "run_security_agent": not deterministic_only,
    }
    if agent_runner is not None:
        kwargs["agent_runner"] = agent_runner
    if diff_provider is not None:
        kwargs["diff_provider"] = diff_provider
    if scanner_runner is not None:
        kwargs["scanner_runner"] = scanner_runner

    try:
        result = asyncio.run(run_security_review(change_id, **kwargs))
    except GateBlockedError as exc:
        raise SystemExit(f"BLOCKED BY GATE: {exc}") from exc
    except RateLimitExhaustedError as exc:
        raise SystemExit(str(exc)) from None
    except FileNotFoundError as exc:
        raise SystemExit(f"Run not found: {exc}") from exc

    output = result if verbose else _summarize_security(result)
    print(json.dumps(output, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
