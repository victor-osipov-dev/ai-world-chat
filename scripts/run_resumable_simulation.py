"""Resumable long-running simulation with a persistent run directory.

Unlike the isolated experiment scripts (which delete their temporary database),
this harness keeps every run on disk so a long simulation can be stopped,
inspected, updated and continued from the exact world minute where it stopped.

Run layout (under ``data/runs/<name>/`` by default):

- ``world.db``   - the full SQLite world state (ledger, humans, events, ...)
- ``state.json`` - run config, current world minute, chunk history summary
- ``events.jsonl`` - append-only one line per simulated chunk with metrics
- ``report.md``  - regenerated human-readable progress table
- ``world.lock`` - prevents two processes from advancing the same run

Usage (from the project root)::

    # create a run: 100 humans per controller, 2 controllers, seed 42
    python scripts/run_resumable_simulation.py --init --humans 100 --agents 2

    # advance 5 simulated days (safe to stop and rerun later)
    python scripts/run_resumable_simulation.py --days 5

    # inspect progress without running anything
    python scripts/run_resumable_simulation.py --status

The world database is a normal world DB: the web app can be pointed at it
(``DATABASE_URL``) to watch or steer agents while the run is paused.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_RUN_DIR = ROOT / "data" / "runs" / "main"
MINUTES_PER_DAY = 1440
STATE_VERSION = 1


# ---------- helpers ----------
def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _git_commit() -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=ROOT, capture_output=True, text=True, timeout=10,
        ).stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _load_state(run_dir: Path) -> dict | None:
    state_file = run_dir / "state.json"
    if not state_file.exists():
        return None
    return json.loads(state_file.read_text(encoding="utf-8"))


def _save_state(run_dir: Path, state: dict) -> None:
    state["updated_at"] = _now()
    _atomic_write(
        run_dir / "state.json",
        json.dumps(state, ensure_ascii=False, indent=2),
    )


def _append_event(run_dir: Path, entry: dict) -> None:
    with (run_dir / "events.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _acquire_lock(run_dir: Path, force: bool = False) -> Path:
    lock = run_dir / "world.lock"
    if lock.exists() and not force:
        raise RuntimeError(
            f"{lock} exists: another process may be advancing this run "
            f"(use --force if it is stale)"
        )
    lock.write_text(json.dumps({"pid": os.getpid(), "at": _now()}), encoding="utf-8")
    return lock


def _release_lock(lock: Path) -> None:
    try:
        lock.unlink()
    except OSError:
        pass


def _engine(run_dir: Path):
    from sqlalchemy.ext.asyncio import create_async_engine
    db_path = run_dir / "world.db"
    return create_async_engine(
        f"sqlite+aiosqlite:///{db_path}",
        connect_args={"timeout": 30},
    )


def _summary(metrics: dict, advance: dict) -> dict:
    pop = metrics.get("population") or {}
    ineq = metrics.get("inequality") or {}
    econ = metrics.get("economy") or {}
    cons = metrics.get("conservation") or {}
    res = metrics.get("resources") or {}
    demo = advance.get("demography") or {}
    return {
        "alive": pop.get("alive"),
        "dead": pop.get("dead"),
        "avg_health": pop.get("avg_health"),
        "avg_hunger": pop.get("avg_hunger"),
        "food_total": res.get("human_food_total"),
        "water_total": res.get("human_water_total"),
        "gini_food": ineq.get("gini_food"),
        "gini_resources": ineq.get("gini_total_resources"),
        "transactions": econ.get("transactions_total"),
        "balanced": cons.get("balanced"),
        "births": len(demo.get("births") or []),
        "deaths": len(demo.get("deaths") or []),
        "conceptions": len(demo.get("conceptions") or []),
        "events_created": advance.get("events_created"),
    }


def _report(state: dict) -> str:
    cfg = state["config"]
    lines = [
        f"# Resumable simulation {state['run_id']}",
        "",
        f"- humans/controller: **{cfg['humans_per_controller']}** · "
        f"controllers: **{cfg['agent_count']}** · "
        f"total humans seeded: **{cfg.get('total_humans')}** · seed {cfg['seed']}",
        f"- current world minute: **{state['world_minute']}** "
        f"({state['world_minute'] // MINUTES_PER_DAY} simulated days)",
        f"- chunks: **{state['chunk_count']}** · created {state['created_at']} "
        f"· updated {state.get('updated_at')}",
        "",
        "| chunk | day | git | alive | avg health | food | gini food | txs | balanced | births | deaths |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for row in state.get("history") or []:
        lines.append(
            f"| {row['chunk']} | {row['world_minute'] // MINUTES_PER_DAY} "
            f"| {row.get('git')} | {row.get('alive')} | {row.get('avg_health')} "
            f"| {row.get('food_total')} | {row.get('gini_food')} "
            f"| {row.get('transactions')} | {row.get('balanced')} "
            f"| {row.get('births')} | {row.get('deaths')} |"
        )
    lines.append("")
    lines.append(
        "Resume with `python scripts/run_resumable_simulation.py --days N`; "
        "inspect with `--status`. The run database is a normal world DB."
    )
    return "\n".join(lines) + "\n"


# ---------- operations ----------
async def init_run(run_dir: Path, humans_per_controller: int = 10,
                   agent_count: int = 1, seed: int = 42) -> dict:
    import random
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
    from app.models.models import Agent, Base, SimulationState
    from app.services.world_service import WorldService

    run_dir.mkdir(parents=True, exist_ok=True)
    db_path = run_dir / "world.db"
    if db_path.exists():
        raise RuntimeError(f"{db_path} already exists; refusing to re-initialize")
    if humans_per_controller < 2 or humans_per_controller > 100:
        raise ValueError("humans per controller must be between 2 and 100")
    if agent_count < 1 or agent_count > 20:
        raise ValueError("agent count must be between 1 and 20")
    random.seed(seed)
    engine = _engine(run_dir)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with Session() as session:
            for idx in range(agent_count):
                session.add(Agent(
                    name=f"Resumable Controller {idx + 1}",
                    topic="Anthropology",
                    knowledge="Controller for a persistent long-running simulation.",
                    memory=[],
                ))
            await session.commit()
            seed_info = await WorldService(session).seed_world(
                seed_pool_size=humans_per_controller
            )
            await session.commit()
            sim_state = (await session.execute(
                select(SimulationState).limit(1)
            )).scalar_one()
        state = {
            "version": STATE_VERSION,
            "run_id": run_dir.name,
            "created_at": _now(),
            "updated_at": _now(),
            "config": {
                "humans_per_controller": humans_per_controller,
                "agent_count": agent_count,
                "seed": seed,
                "total_humans": humans_per_controller * agent_count,
                "git": _git_commit(),
                "seed_info": seed_info,
            },
            "world_minute": int(sim_state.world_minute),
            "chunk_count": 0,
            "history": [],
        }
        _save_state(run_dir, state)
        _atomic_write(run_dir / "report.md", _report(state))
        return state
    finally:
        await engine.dispose()


async def advance_run(run_dir: Path, days: int = 1, chunk_days: int = 1,
                      force: bool = False) -> dict:
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
    from app.models.models import SimulationState
    from app.services.experiment_service import ExperimentService
    from app.services.world_service import WorldService

    state = _load_state(run_dir)
    if state is None:
        raise RuntimeError(f"No run at {run_dir}; use --init first")
    if days <= 0:
        raise ValueError("days must be positive")
    chunk_days = max(1, min(int(chunk_days), int(days)))
    lock = _acquire_lock(run_dir, force=force)
    engine = _engine(run_dir)
    started = time.monotonic()
    try:
        Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with Session() as session:
            sim_state = (await session.execute(
                select(SimulationState).limit(1)
            )).scalar_one_or_none()
            if sim_state is None:
                raise RuntimeError("World database has no simulation state")
            state["world_minute"] = int(sim_state.world_minute)
            remaining = int(days)
            while remaining > 0:
                step = min(chunk_days, remaining)
                before = int(sim_state.world_minute)
                advance = await WorldService(session).advance_clock(
                    step * MINUTES_PER_DAY
                )
                await session.commit()
                metrics = await ExperimentService(session).metrics()
                summary = _summary(metrics, advance)
                state["chunk_count"] = int(state.get("chunk_count") or 0) + 1
                state["world_minute"] = int(sim_state.world_minute)
                entry = {
                    "chunk": state["chunk_count"],
                    "at": _now(),
                    "git": _git_commit(),
                    "days": step,
                    "world_minute_before": before,
                    "world_minute": state["world_minute"],
                    **summary,
                }
                state.setdefault("history", []).append(entry)
                state["history"] = state["history"][-200:]
                _append_event(run_dir, entry)
                _save_state(run_dir, state)
                _atomic_write(run_dir / "report.md", _report(state))
                print(
                    f"chunk {entry['chunk']}: day {state['world_minute'] // MINUTES_PER_DAY} "
                    f"alive={summary['alive']} health={summary['avg_health']} "
                    f"food={summary['food_total']} balanced={summary['balanced']} "
                    f"births={summary['births']} deaths={summary['deaths']}",
                    flush=True,
                )
                remaining -= step
        return state
    finally:
        await engine.dispose()
        _release_lock(lock)
        _ = started


def read_status(run_dir: Path) -> dict:
    state = _load_state(run_dir)
    if state is None:
        raise RuntimeError(f"No run at {run_dir}; use --init first")
    events = run_dir / "events.jsonl"
    state["event_lines"] = (
        sum(1 for _ in events.open(encoding="utf-8")) if events.exists() else 0
    )
    state["db_bytes"] = (
        (run_dir / "world.db").stat().st_size if (run_dir / "world.db").exists() else 0
    )
    return state


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", default=str(DEFAULT_RUN_DIR))
    parser.add_argument("--init", action="store_true",
                        help="create a new run (refuses if world.db exists)")
    parser.add_argument("--humans", type=int, default=10,
                        help="humans per controller for --init")
    parser.add_argument("--agents", type=int, default=1,
                        help="controller count for --init")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--days", type=int, default=0,
                        help="simulated days to advance this invocation")
    parser.add_argument("--chunk-days", type=int, default=1,
                        help="days per saved checkpoint while advancing")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--force", action="store_true",
                        help="ignore a stale lock file")
    args = parser.parse_args(argv)
    run_dir = Path(args.run_dir).resolve()

    if args.init:
        state = asyncio.run(init_run(
            run_dir, humans_per_controller=args.humans,
            agent_count=args.agents, seed=args.seed,
        ))
        print(f"Initialized {run_dir}: {state['config']['total_humans']} humans, "
              f"world minute {state['world_minute']}")
    if args.days:
        state = asyncio.run(advance_run(
            run_dir, days=args.days, chunk_days=args.chunk_days,
            force=args.force,
        ))
        print(f"Now at day {state['world_minute'] // MINUTES_PER_DAY} "
              f"({state['world_minute']} minutes), {state['chunk_count']} chunks")
    if args.status:
        state = read_status(run_dir)
        cfg = state["config"]
        print(f"Run {state['run_id']}: {cfg['total_humans']} humans "
              f"({cfg['humans_per_controller']} x {cfg['agent_count']} controllers)")
        print(f"World minute {state['world_minute']} "
              f"(day {state['world_minute'] // MINUTES_PER_DAY}), "
              f"{state['chunk_count']} chunks, {state['event_lines']} events, "
              f"{state['db_bytes']} DB bytes")
        for row in (state.get("history") or [])[-5:]:
            print(f"  chunk {row['chunk']} day {row['world_minute'] // MINUTES_PER_DAY}: "
                  f"alive={row.get('alive')} food={row.get('food_total')} "
                  f"balanced={row.get('balanced')} git={row.get('git')}")
    if not (args.init or args.days or args.status):
        parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
