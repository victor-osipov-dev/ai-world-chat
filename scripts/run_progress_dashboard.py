"""Launch the read-only live progress dashboard for a resumable run.

Example::

    python scripts/run_progress_dashboard.py \
        --run-dir data/runs/ai-emergent-1 --port 8765

Then open http://127.0.0.1:8765 in a browser. The page polls
``/api/progress`` every two seconds and shows the ten-year run progress,
world charts, AI wake turns, messages, events, and ledger/economy panels.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import uvicorn  # noqa: E402

from app.progress_dashboard import create_progress_app  # noqa: E402

DEFAULT_RUN_DIR = ROOT / "data" / "runs" / "main"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", default=str(DEFAULT_RUN_DIR),
                        help="run directory containing world.db, state.json, ...")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--db-ttl", type=float, default=2.5,
                        help="seconds to cache read-only DB snapshots (default 2.5)")
    args = parser.parse_args(argv)

    run_dir = Path(args.run_dir).resolve()
    if not (run_dir / "state.json").exists():
        print(f"warning: {run_dir / 'state.json'} not found; "
              "the dashboard will show missing data until the run exists",
              flush=True)
    app = create_progress_app(run_dir, db_ttl_seconds=args.db_ttl)
    print(f"Progress dashboard for {run_dir}: http://{args.host}:{args.port}",
          flush=True)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
