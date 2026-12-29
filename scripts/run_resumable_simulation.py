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

    # process pending wake events with the configured real LLM controllers
    # (does not advance the clock; only acknowledged batches are marked done)
    python scripts/run_resumable_simulation.py --process-wakes --max-wake-turns 60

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

# Deterministic, distinct controller identities for --agents 1..20. Each has a
# different role and background so resumable runs do not start with identical
# clones answering from the same perspective.
CONTROLLER_PROFILES: tuple[tuple[str, str, str], ...] = (
    ("Amina Koroma", "Anthropology",
     "Field anthropologist focused on kinship, oral history, and exchange customs in small-scale societies."),
    ("Bekele Tadesse", "Agronomy",
     "Smallholder agronomist with practical experience in soil fertility, seed saving, and rain-fed crop planning."),
    ("Chen Wei", "Hydrology",
     "Hydrologist who studies wells, storage, water quality, and seasonal scarcity."),
    ("Daria Petrova", "Ecology",
     "Ecologist trained in savanna vegetation, wildlife, and disturbance and recovery dynamics."),
    ("Elif Yilmaz", "Craft Technology",
     "Materials artisan versed in stone, bone, fiber, clay, and early metallurgy."),
    ("Farid Haddad", "Logistics",
     "Supply planner interested in transport costs, storage losses, and route reliability."),
    ("Grace Mwangi", "Community Health",
     "Community health worker focused on nutrition, sanitation, injury care, and maternal health."),
    ("Hiroshi Sato", "Engineering",
     "Mechanical engineer who thinks in tolerances, maintenance, and repairable tools."),
    ("Ines Duarte", "Economics",
     "Political economist studying exchange, credit, price formation, and risk."),
    ("Jamal Osei", "Geology",
     "Field geologist familiar with ore deposits, sedimentary strata, and mineral assays."),
    ("Kavya Nair", "Ethnobotany",
     "Ethnobotanist tracking useful plants, seasonality, and food preservation."),
    ("Lars Andersen", "Meteorology",
     "Climate observer interested in rainfall patterns, temperature swings, and drought risk."),
    ("Maya Cohen", "Demography",
     "Demographer who studies households, fertility, mortality, and age structure."),
    ("Nadia Rahman", "Shelter and Construction",
     "Shelter builder focused on local materials, ventilation, and durable construction."),
    ("Omar Diallo", "Animal Husbandry",
     "Pastoralist and herd manager tracking fodder, water, breeding, and animal health."),
    ("Priya Desai", "Accounting",
     "Bookkeeper who thinks in double-entry balances, provenance, and audit trails."),
    ("Quentin Laurent", "History of Technology",
     "Historian of technology and institutions, attentive to precedent and failure."),
    ("Rosa Alvarez", "Food Science",
     "Food technologist interested in spoilage, preservation, and safe storage."),
    ("Sven Johansson", "Forestry",
     "Forester trained in wood properties, sustainable harvest, and charcoal production."),
    ("Tariq Aziz", "Negotiation and Mediation",
     "Mediator experienced in negotiation, agreements, and monitoring commitments."),
)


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
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import create_async_engine
    db_path = run_dir / "world.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}",
        connect_args={"timeout": 30},
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _sqlite_pragmas(dbapi_connection, connection_record):
        # WAL lets the read-only progress dashboard query committed state while
        # a long simulation chunk is still writing its transaction.
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.execute("PRAGMA synchronous=NORMAL")
        finally:
            cursor.close()

    return engine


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
    ]
    wake_turns = int(state.get("wake_turns") or 0)
    if wake_turns:
        lines.append(
            f"- AI wake processing: **{wake_turns}** turn(s), "
            f"**{int(state.get('wakes_processed') or 0)}** event(s) acknowledged"
        )
    wake_retry_turns = int(state.get("wake_retry_turns") or 0)
    if wake_retry_turns:
        lines.append(
            f"- AI wake retries: **{wake_retry_turns}** batch(es) re-run with "
            "the real provider after local-fallback replies"
        )
    lines += [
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
                name, topic, knowledge = CONTROLLER_PROFILES[idx % len(CONTROLLER_PROFILES)]
                session.add(Agent(
                    name=name,
                    topic=topic,
                    knowledge=knowledge,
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
                # metrics() evaluates diagnostic personal goals with
                # commit=False; persist those updates before the session ends.
                await session.commit()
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


def _compact_value(value, depth: int = 0):
    """Make action results JSON-serializable and bounded in size."""
    if depth > 4:
        return "..."
    if isinstance(value, str):
        return value if len(value) <= 1200 else value[:1200] + "…"
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        return {
            str(k): _compact_value(v, depth + 1)
            for k, v in list(value.items())[:40]
        }
    if isinstance(value, (list, tuple)):
        return [_compact_value(v, depth + 1) for v in list(value)[:30]]
    return str(value)[:500]


def _compact_wake_action(action: dict | None) -> dict | None:
    if not action:
        return None
    keep = (
        "type", "content", "insight", "next_agent",
        "memory_added", "duplicate_skipped", "private_note", "name", "purpose",
        "edit_id", "world_orders", "travel_orders", "contract_actions",
        "focus_actions", "news_actions", "order_actions", "production_actions",
        "delegation_actions", "production_execution_actions",
        "program_builds", "scratchpad_updates", "steps_used",
    )
    return {
        key: _compact_value(action[key])
        for key in keep
        if key in action and action[key] not in (None, [], "", {})
    }


def _wake_append(run_dir: Path, entry: dict) -> None:
    with (run_dir / "wake_results.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")


async def process_wakes(run_dir: Path, max_turns: int = 60,
                        batch_groups: int = 12,
                        force: bool = False,
                        critical_only: bool = False) -> dict:
    """Process pending wake events with the real LLM controllers.

    Each turn shows the controller the next batch of pending groups (the same
    bounded queue window used by the scheduler prompt), lets
    ``AgentService.think_and_respond`` run the configured LLM and execute its
    markers against the real world, then acknowledges only the events that
    were shown in that turn. Unseen events stay pending. With
    ``critical_only=True`` only urgent events (deaths, severe hunger/health,
    broken equipment, defaults/breaches) are shown and acknowledged, so
    controllers can react immediately while routine checkpoints stay queued.
    In ``opencode`` mode the provider is strict: no silent local/mock fallback
    is allowed, and a failed call is retried a few times before the events
    stay pending. The run clock is not advanced; every turn is appended to
    ``wake_results.jsonl`` and the run state/report is updated atomically.
    """
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
    from app.models.models import Agent, SimulationState
    from app.services.agent_service import AgentService
    from app.services.event_journal_service import EventJournalService
    from app.services.llm_service import llm_service

    state = _load_state(run_dir)
    if state is None:
        raise RuntimeError(f"No run at {run_dir}; use --init first")
    if max_turns <= 0:
        max_turns = 60
    # AgentService._production_events_block shows at most 12 pending groups;
    # never acknowledge more groups than the controller actually saw.
    batch_groups = max(1, min(int(batch_groups), 12))
    if (llm_service.provider_name() == "opencode"
            and not llm_service.opencode_available()):
        raise RuntimeError(
            "llm_provider=opencode but OPENCODE_GO_API_KEY is not set; "
            "refusing to process wake batches without the real provider"
        )
    lock = _acquire_lock(run_dir, force=force)
    engine = _engine(run_dir)
    turns: list[dict] = []
    processed_total = 0
    original_try_opencode = llm_service._try_opencode
    if llm_service.provider_name() == "opencode":
        async def strict_try_opencode(system_prompt, messages, max_tokens=None):
            if not llm_service.opencode_available():
                raise RuntimeError("OPENCODE_GO_API_KEY is not set")
            return await llm_service._opencode_generate(
                system_prompt, messages, max_tokens
            )
        # Do not silently fall back to a local/mock model while processing
        # durable wake batches: failures leave events pending for a retry.
        llm_service._try_opencode = strict_try_opencode
    try:
        Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with Session() as session:
            sim_state = (await session.execute(
                select(SimulationState).limit(1)
            )).scalar_one_or_none()
            if sim_state is None:
                raise RuntimeError("World database has no simulation state")
            state["world_minute"] = int(sim_state.world_minute)
            world_minute = int(sim_state.world_minute)
            journal = EventJournalService(session)
            turns_by_agent: dict[int, int] = {}
            base_turn = int(state.get("wake_turns") or 0)
            summary_before = await journal.global_summary()
            pending_before_all = int(summary_before["pending_count"])
            critical_before = await journal.global_summary(critical_only=True)
            critical_before_all = int(critical_before["pending_count"])

            while len(turns) < max_turns:
                full_now = await journal.global_summary()
                if critical_only:
                    summary_now = await journal.global_summary(critical_only=True)
                else:
                    summary_now = full_now
                if int(summary_now["pending_count"]) <= 0:
                    break
                candidates = [
                    row for row in (summary_now.get("pending_by_controller") or [])
                    if row.get("controller_agent_id") is not None
                    and int(row.get("pending_count") or 0) > 0
                ]
                if not candidates:
                    break
                # Fair round robin: least turns so far, then controller id.
                candidates.sort(key=lambda r: (
                    turns_by_agent.get(int(r["controller_agent_id"]), 0),
                    int(r["controller_agent_id"]),
                ))
                agent_id = int(candidates[0]["controller_agent_id"])
                agent = await session.get(Agent, agent_id)
                if agent is None:
                    break
                agent_name = agent.name
                queue = await journal.pending_queue(
                    agent_id, minute=world_minute, limit=batch_groups,
                    critical_only=critical_only,
                )
                groups = queue["groups"]
                event_ids = sorted({
                    int(eid) for group in groups for eid in (group.get("event_ids") or [])
                })
                if not event_ids:
                    break
                # Consistent global counter before/after the turn (queue
                # summary is controller-scoped and was previously mixed with
                # global summary.pending_count in logs).
                pending_before = int(full_now["pending_count"])
                turn_number = base_turn + len(turns) + 1
                llm_calls: list[dict] = []
                original_generate_stream = llm_service.generate_stream
                started = time.monotonic()

                async def recording_generate_stream(
                    system_prompt=None, messages=None, max_tokens=None,
                    on_delta=None,
                ):
                    call_started = time.monotonic()
                    text = await original_generate_stream(
                        system_prompt=system_prompt, messages=messages,
                        max_tokens=max_tokens, on_delta=None,
                    )
                    llm_calls.append({
                        "latency_seconds": round(time.monotonic() - call_started, 2),
                        "system_prompt_chars": len(system_prompt or ""),
                        "messages_chars": sum(
                            len(m.get("content") or "") for m in (messages or [])
                        ),
                        "max_tokens": max_tokens,
                        "raw_output": (text or "")[:8000],
                    })
                    if on_delta:
                        on_delta(text)
                    return text

                error = None
                action = None
                attempt_errors: list[str] = []
                retry_delays = (10, 30, 60)
                for attempt in range(1, len(retry_delays) + 2):
                    error = None
                    llm_service.generate_stream = recording_generate_stream
                    try:
                        if critical_only:
                            action = await AgentService(session).think_and_respond(
                                agent, critical_only=True
                            )
                        else:
                            action = await AgentService(session).think_and_respond(agent)
                        break
                    except Exception as exc:  # leave events pending for a retry
                        error = f"{type(exc).__name__}: {exc}"
                        attempt_errors.append(error)
                        try:
                            await session.rollback()
                            # rollback expires ORM instances: reload before retry
                            agent = await session.get(Agent, agent_id)
                            if agent is None:
                                break
                        except Exception:
                            pass
                        if attempt <= len(retry_delays):
                            await asyncio.sleep(retry_delays[attempt - 1])
                    finally:
                        llm_service.generate_stream = original_generate_stream
                latency = round(time.monotonic() - started, 2)

                acknowledged = 0
                if error is None:
                    ack = await journal.acknowledge(
                        agent_id, event_ids=event_ids, commit=False
                    )
                    await session.commit()
                    acknowledged = int(ack.get("acknowledged") or 0)
                    processed_total += acknowledged
                    turns_by_agent[agent_id] = turns_by_agent.get(agent_id, 0) + 1
                pending_after = int((await journal.global_summary())["pending_count"])
                entry = {
                    "turn": turn_number,
                    "status": "failed" if error is not None else "ok",
                    "at": _now(),
                    "model": llm_service.current_model_name(),
                    "provider": llm_service.provider_name(),
                    "agent_id": agent_id,
                    "agent_name": agent_name,
                    "world_minute": world_minute,
                    "groups_shown": len(groups),
                    "human_names_shown": [
                        (g.get("payload") or {}).get("human_name")
                        for g in groups
                        if (g.get("payload") or {}).get("human_name")
                    ][:20],
                    "pending_before": pending_before,
                    "events_acknowledged": acknowledged,
                    "pending_after": pending_after,
                    "critical_only": bool(critical_only),
                    "latency_seconds": latency,
                    "llm_calls": llm_calls,
                    "action": _compact_wake_action(action) if action else None,
                    "error": error,
                    "attempt_errors": attempt_errors,
                }
                if error is not None:
                    # Leave events pending; stop instead of burning turns.
                    _wake_append(run_dir, entry)
                    print(
                        f"wake turn {turn_number}: {agent_name} failed after "
                        f"{len(attempt_errors)} attempt(s): {error}",
                        flush=True,
                    )
                    break
                turns.append(entry)
                _wake_append(run_dir, entry)
                state["wake_turns"] = int(state.get("wake_turns") or 0) + 1
                state["wakes_processed"] = int(state.get("wakes_processed") or 0) + acknowledged
                wake_history = list(state.get("wake_history") or [])
                wake_history.append({
                    "turn": turn_number,
                    "at": entry["at"],
                    "agent_id": agent_id,
                    "agent_name": agent_name,
                    "groups_shown": len(groups),
                    "events_acknowledged": acknowledged,
                    "pending_after": pending_after,
                    "action_type": (entry["action"] or {}).get("type"),
                    "critical_only": bool(critical_only),
                    "latency_seconds": latency,
                    "error": error,
                })
                state["wake_history"] = wake_history[-100:]
                _save_state(run_dir, state)
                _atomic_write(run_dir / "report.md", _report(state))
                action_name = (entry["action"] or {}).get("type") or "none"
                print(
                    f"wake turn {turn_number}: {agent_name} shown={len(groups)} "
                    f"acked={acknowledged} pending={pending_before}->{pending_after} "
                    f"action={action_name} {latency}s",
                    flush=True,
                )
            summary_after = await journal.global_summary()
            critical_after = await journal.global_summary(critical_only=True)
            return {
                "run_id": state.get("run_id"),
                "model": llm_service.current_model_name(),
                "provider": llm_service.provider_name(),
                "critical_only": bool(critical_only),
                "turns": len(turns),
                "events_acknowledged": processed_total,
                "pending_before": pending_before_all,
                "pending_after": int(summary_after["pending_count"]),
                "critical_pending_before": critical_before_all,
                "critical_pending_after": int(critical_after["pending_count"]),
                "results": turns,
            }
    finally:
        llm_service._try_opencode = original_try_opencode
        await engine.dispose()
        _release_lock(lock)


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
    parser.add_argument("--process-wakes", action="store_true",
                        help="process pending wake events with the configured "
                             "LLM controllers (does not advance the clock)")
    parser.add_argument("--critical-only", action="store_true",
                        help="with --process-wakes, process only critical "
                             "events (death, severe hunger/health, broken "
                             "equipment, defaults/breaches)")
    parser.add_argument("--max-wake-turns", type=int, default=60,
                        help="limit AI wake turns in one invocation (default 60)")
    parser.add_argument("--wake-batch-groups", type=int, default=12,
                        help="pending event groups shown per AI turn "
                             "(default 12, capped at the prompt window of 12)")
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
    if args.process_wakes:
        wake = asyncio.run(process_wakes(
            run_dir, max_turns=args.max_wake_turns,
            batch_groups=args.wake_batch_groups, force=args.force,
            critical_only=args.critical_only,
        ))
        print(
            f"Wakes processed by {wake['model']} via {wake['provider']}: "
            f"{wake['turns']} turn(s), {wake['events_acknowledged']} event(s), "
            f"pending {wake['pending_before']} -> {wake['pending_after']}"
        )
    if args.status:
        state = read_status(run_dir)
        cfg = state["config"]
        print(f"Run {state['run_id']}: {cfg['total_humans']} humans "
              f"({cfg['humans_per_controller']} x {cfg['agent_count']} controllers)")
        print(f"World minute {state['world_minute']} "
              f"(day {state['world_minute'] // MINUTES_PER_DAY}), "
              f"{state['chunk_count']} chunks, {state['event_lines']} events, "
              f"{state['db_bytes']} DB bytes")
        if state.get("wake_turns"):
            print(f"  AI wakes: {state['wake_turns']} turn(s), "
                  f"{state.get('wakes_processed', 0)} event(s) acknowledged"
                  + (f", {state['wake_retry_turns']} retry batch(es)"
                     if state.get("wake_retry_turns") else ""))
        for row in (state.get("history") or [])[-5:]:
            print(f"  chunk {row['chunk']} day {row['world_minute'] // MINUTES_PER_DAY}: "
                  f"alive={row.get('alive')} food={row.get('food_total')} "
                  f"balanced={row.get('balanced')} git={row.get('git')}")
    if not (args.init or args.days or args.status or args.process_wakes):
        parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
