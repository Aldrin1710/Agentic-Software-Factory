from __future__ import annotations

import argparse
import sys
from pathlib import Path

import uvicorn

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_app.ui_server import app  # noqa: E402


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Launch the local Agentic Software Factory Control Panel web UI."
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind host (defaults to 127.0.0.1 for local-only access)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8080,
        help="Port to serve the Control Panel on (default: 8080)",
    )
    parser.add_argument(
        "--reload",
        action="store_true",
        help="Auto-reload server when factory_app/ files change during development",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    parsed = parser.parse_args(argv)
    print(
        f"Agentic Software Factory Control Panel -> http://{parsed.host}:{parsed.port}"
    )
    if parsed.reload:
        uvicorn.run(
            "factory_app.ui_server:app",
            host=parsed.host,
            port=parsed.port,
            log_level="info",
            reload=True,
            reload_dirs=[str(ROOT / "factory_app")],
        )
    else:
        uvicorn.run(app, host=parsed.host, port=parsed.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
