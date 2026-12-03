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
from factory_app.state import RUNS_DIR  # noqa: E402
from factory_app.verification import run_verification  # noqa: E402


def _summarize_verification(result: dict) -> dict:
    checks = []
    for entry in result.get("results", []):
        cmd = str(entry.get("command", "")).lower()
        name = "pytest" if "pytest" in cmd else ("ruff" if "ruff" in cmd else "check")
        rc = entry.get("returncode")
        checks.append({
            "check": name,
            "status": "PASS" if rc == 0 else "FAIL",
            "returncode": rc,
        })
    return {
        "change_id": result.get("change_id"),
        "ok": result.get("ok"),
        "status": result.get("status"),
        "verification": result.get("verification"),
        "checks": checks,
        "test_analyst_ran": result.get("test_analysis") is not None,
        "verification_report": result.get("verification_report"),
    }


def main(
    argv: list[str] | None = None,
    *,
    runs_dir: Path | None = None,
    verifier=None,
    agent_runner=None,
) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        raise SystemExit(
            "Usage: python scripts/run_verification.py CR-001 [--deterministic-only] [--verbose]"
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
        "run_test_analyst": not deterministic_only,
    }
    if verifier is not None:
        kwargs["verifier"] = verifier
    if agent_runner is not None:
        kwargs["agent_runner"] = agent_runner

    try:
        result = asyncio.run(run_verification(change_id, **kwargs))
    except GateBlockedError as exc:
        raise SystemExit(f"BLOCKED BY HUMAN GATE: {exc}") from exc
    except RateLimitExhaustedError as exc:
        raise SystemExit(str(exc)) from None
    except FileNotFoundError as exc:
        raise SystemExit(f"Run not found: {exc}") from exc

    output = result if verbose else _summarize_verification(result)
    print(json.dumps(output, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
