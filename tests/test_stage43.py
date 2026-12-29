"""Stage 43 tests: immediate critical-event wakes and development-oriented
agent disposition."""
import asyncio
import importlib.util
import os
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncSession, async_sessionmaker, create_async_engine,
)

from app.models.models import Agent, Base, Human, SimulationState, WorldEvent
from app.services.agent_service import AgentService
from app.services.event_journal_service import (
    EventJournalService, event_priority, is_critical_event,
)
from app.services.world_service import WorldService

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "run_resumable_simulation.py"
spec = importlib.util.spec_from_file_location("resumable_sim43", SCRIPT)
resumable = importlib.util.module_from_spec(spec)
spec.loader.exec_module(resumable)


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="stage43.db"):
    db = os.path.join(tmp_path, name)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    s = Session()
    s.add(Agent(id=1, name="Controller One", topic="Anthropology",
                knowledge="k", memory=[]))
    s.add(Agent(id=2, name="Controller Two", topic="Engineering",
                knowledge="k", memory=[]))
    await s.commit()
    await WorldService(s).seed_world()
    state = (await s.execute(select(SimulationState).limit(1))).scalar_one()
    return engine, s, state


def test_critical_event_classification_and_filtered_queue(tmp_path):
    async def scenario():
        engine, s, state = await _setup(tmp_path, "critical_queue.db")
        try:
            minute = int(state.world_minute)
            events = [
                WorldEvent(
                    event_type="human_wake", sim_minute=minute,
                    target_agent_id=1, human_id=1,
                    payload={"human_name": "Aya", "reason": "hunger",
                             "hunger": 95.0, "health": 30.0},
                    wake_controller=True, processed=False,
                ),
                WorldEvent(
                    event_type="human_wake", sim_minute=minute,
                    target_agent_id=1, human_id=2,
                    payload={"human_name": "Kato", "reason": "scheduled_checkpoint",
                             "hunger": 0.0, "health": 100.0},
                    wake_controller=True, processed=False,
                ),
                WorldEvent(
                    event_type="human_death", sim_minute=minute,
                    target_agent_id=1, human_id=3,
                    payload={"human_name": "Omo", "reason": "health_reached_zero"},
                    wake_controller=True, processed=False,
                ),
                WorldEvent(
                    event_type="equipment_broken", sim_minute=minute,
                    target_agent_id=1,
                    payload={"resource_type": "bloomery_furnace", "unit_index": 1},
                    wake_controller=True, processed=False,
                ),
                WorldEvent(
                    event_type="logistics_shipment_dispatched", sim_minute=minute,
                    target_agent_id=1,
                    payload={"shipment_id": 7, "resource": "coal"},
                    wake_controller=True, processed=False,
                ),
            ]
            s.add_all(events)
            await s.commit()

            assert is_critical_event(events[0]) is True   # hunger
            assert is_critical_event(events[1]) is False  # routine checkpoint
            assert is_critical_event(events[2]) is True   # death
            assert is_critical_event(events[3]) is True   # broken equipment
            assert is_critical_event(events[4]) is False  # shipment notice
            assert event_priority(events[0]) == 100
            assert event_priority(events[1]) == 80

            svc = EventJournalService(s)
            full = await svc.global_summary()
            crit = await svc.global_summary(critical_only=True)
            assert full["pending_count"] == 5
            assert crit["pending_count"] == 3
            assert crit["pending_by_type"] == {
                "human_wake": 1, "human_death": 1, "equipment_broken": 1,
            }
            assert crit["pending_by_priority"] == {"critical": 3}
            assert crit["pending_by_controller"][0]["controller_agent_id"] == 1
            assert crit["pending_by_controller"][0]["pending_count"] == 3

            queue = await svc.pending_queue(1, minute=minute, limit=12,
                                            critical_only=True)
            assert queue["summary"]["pending_total"] == 3
            assert {g["event_type"] for g in queue["groups"]} == {
                "human_wake", "human_death", "equipment_broken",
            }
            assert all(g["priority"] == 100 for g in queue["groups"])
            full_queue = await svc.pending_queue(1, minute=minute, limit=12)
            assert full_queue["summary"]["pending_total"] == 5

            agent = await s.get(Agent, 1)
            critical_block = await AgentService(s)._production_events_block(
                agent, minute, critical_only=True
            )
            assert "URGENT CRITICAL EVENTS FOR YOU" in critical_block
            assert "CRITICAL EVENTS FOR YOU" in critical_block
            assert "[P100 critical]" in critical_block
            assert "reason=hunger" in critical_block
            assert "scheduled_checkpoint" not in critical_block
            assert "logistics_shipment_dispatched" not in critical_block
            normal_block = await AgentService(s)._production_events_block(
                agent, minute
            )
            assert "scheduled_checkpoint" in normal_block
            assert "logistics_shipment_dispatched" in normal_block
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())


def test_process_wakes_critical_only_acks_only_critical_events(tmp_path, monkeypatch):
    from app.services.llm_service import llm_service

    monkeypatch.setattr(llm_service, "provider_name", lambda: "test")
    run_dir = tmp_path / "critical-wakes"

    async def scenario():
        state = await resumable.init_run(
            run_dir, humans_per_controller=2, agent_count=2, seed=13
        )
        minute = state["world_minute"]
        engine = resumable._engine(run_dir)
        Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with Session() as session:
            humans = list((await session.execute(
                select(Human).order_by(Human.id)
            )).scalars().all())
            assert len(humans) == 4
            by_controller: dict[int, list[Human]] = {}
            for human in humans:
                by_controller.setdefault(human.controller_agent_id, []).append(human)
            # One routine and one critical event per controller.
            for controller_id, group in by_controller.items():
                session.add(WorldEvent(
                    event_type="human_wake", sim_minute=minute,
                    target_agent_id=controller_id, human_id=group[0].id,
                    payload={"human_name": group[0].name,
                             "reason": "scheduled_checkpoint"},
                    wake_controller=True, processed=False,
                ))
                critical_human = group[1]
                if controller_id == 1:
                    session.add(WorldEvent(
                        event_type="human_wake", sim_minute=minute,
                        target_agent_id=controller_id, human_id=critical_human.id,
                        payload={"human_name": critical_human.name,
                                 "reason": "hunger", "hunger": 95.0,
                                 "health": 30.0},
                        wake_controller=True, processed=False,
                    ))
                else:
                    session.add(WorldEvent(
                        event_type="human_death", sim_minute=minute,
                        target_agent_id=controller_id, human_id=critical_human.id,
                        payload={"human_name": critical_human.name,
                                 "reason": "health_reached_zero"},
                        wake_controller=True, processed=False,
                    ))
            await session.commit()
        await engine.dispose()

        seen: list[tuple[int, bool]] = []

        async def fake_think(self, agent, critical_only=False):
            seen.append((agent.id, bool(critical_only)))
            return {"type": "message", "content": "Handling the emergency."}

        original = AgentService.think_and_respond
        AgentService.think_and_respond = fake_think
        try:
            first = await resumable.process_wakes(
                run_dir, max_turns=4, batch_groups=12, critical_only=True
            )
        finally:
            AgentService.think_and_respond = original

        assert first["critical_only"] is True
        assert first["turns"] == 2
        assert first["events_acknowledged"] == 2
        assert first["critical_pending_before"] == 2
        assert first["critical_pending_after"] == 0
        assert first["pending_before"] == 4
        assert first["pending_after"] == 2
        assert sorted(agent_id for agent_id, flag in seen) == [1, 2]
        assert all(flag for _, flag in seen)
        assert all(row["critical_only"] is True for row in first["results"])

        # Routine checkpoints remain pending and are handled later by a
        # normal full wake turn.
        engine = resumable._engine(run_dir)
        Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with Session() as session:
            rows = list((await session.execute(select(WorldEvent))).scalars().all())
            pending = [e for e in rows if not e.processed]
            assert len(pending) == 2
            assert all((e.payload or {}).get("reason") == "scheduled_checkpoint"
                       for e in pending)
        await engine.dispose()

        seen.clear()

        async def fake_think_normal(self, agent, critical_only=False):
            seen.append((agent.id, bool(critical_only)))
            return {"type": "message", "content": "Routine check."}

        AgentService.think_and_respond = fake_think_normal
        try:
            second = await resumable.process_wakes(
                run_dir, max_turns=4, batch_groups=12
            )
        finally:
            AgentService.think_and_respond = original
        assert second["turns"] == 2
        assert second["events_acknowledged"] == 2
        assert second["pending_after"] == 0
        assert all(not flag for _, flag in seen)

    run(scenario())


def test_prompts_encourage_development_and_urgent_critical_response(tmp_path):
    async def scenario():
        engine, s, state = await _setup(tmp_path, "development_prompt.db")
        try:
            agent = await s.get(Agent, 1)
            context = await AgentService(s).build_context(agent, [])
            prompt = context[0]["content"]
            assert "CRITICAL EVENTS AND DEVELOPMENT" in prompt
            assert "Between crises, do not treat bare survival as the whole purpose" in prompt
            assert "Real development reaches the ledger" in prompt
            assert "require immediate attention in this turn" in prompt
            assert "do not default to inaction" in prompt

            from app.core.config import settings
            assert "more than a caretaker of bare survival" in settings.system_prompt
            assert "learns, invents, builds" in settings.system_prompt
            assert "Critical events" in settings.system_prompt
            assert "immediate attention" in settings.system_prompt
            # Stage 40 autonomy guarantees remain intact.
            assert "No fixed agenda, project list or reply script is required" in prompt
            assert "YOUR TWO PRIMARY GOALS" not in prompt
            assert "GOAL CYCLE is REQUIRED" not in prompt
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())
