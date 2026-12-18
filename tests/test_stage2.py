"""Stage 2 tests: autonomous routine resolution and strategic directives."""
import asyncio
import os

from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession

from app.models.models import Base, Agent
from app.services.world_service import WorldService
from app.services.routine_service import build_schedule, activity_at
from app.services.agent_service import AgentService


def run(coro):
    return asyncio.run(coro)


async def _make_session(tmp_path):
    db = os.path.join(tmp_path, "test.db")
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    session = Session()
    session.add(Agent(id=1, name="Controller One", topic="Anthropology", knowledge="k", memory=[]))
    await session.commit()
    return engine, session


def test_schedule_builder_and_activity_lookup():
    schedule = build_schedule({"sleep": 8, "foraging": 6, "hunting": 4, "social": 1, "crafting": 3, "rest": 2})
    assert abs(sum(b["hours"] for b in schedule) - 24.0) < 1e-6
    assert schedule[-1]["activity"] == "sleep"
    assert activity_at(schedule, 23) == "sleep"
    assert activity_at(schedule, 2) == "sleep"
    assert activity_at(schedule, 7) == "foraging"
    # shortfall fills rest, overflow scales
    short = build_schedule({"sleep": 8})
    assert abs(sum(b["hours"] for b in short) - 24.0) < 1e-6
    over = build_schedule({"sleep": 30, "foraging": 30})
    assert abs(sum(b["hours"] for b in over) - 24.0) < 1e-6


def test_routine_simulation_keeps_people_alive_and_ledger_balanced(tmp_path):
    async def scenario():
        engine, s = await _make_session(tmp_path)
        try:
            ws = WorldService(s)
            await ws.seed_world()
            res = await ws.advance_clock(7 * 1440)
            routine = res["routine"]
            assert routine["steps"] > 0
            assert routine["gathered"].get("water", 0) > 0
            assert routine["gathered"].get("fish", 0) + routine["gathered"].get("wild_game", 0) > 0
            assert routine["consumed"].get("food", 0) > 0
            assert routine["deaths"] == []
            snap = await ws.snapshot()
            assert snap["conservation"]["balanced"] is True
            for h in snap["humans"]:
                assert h["alive"] is True
                assert h["health"] > 90
                assert h["inventory"]["water"]["balance"] > 0
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_agent_strategic_plan_and_time_plan_directives(tmp_path):
    async def scenario():
        engine, s = await _make_session(tmp_path)
        try:
            s.add(Agent(id=2, name="Other", topic="Art", knowledge="k", memory=[]))
            await s.commit()
            ws = WorldService(s)
            await ws.seed_world()
            svc = AgentService(s)
            # Directives only affect humans controlled by the calling agent.
            orders = await svc._apply_world_directives(
                await svc.get_agent(1),
                [("Aya", "Focus on fishing and community trust.")],
                [("Aya", "sleep=8, foraging=8, hunting=2, social=1, crafting=2, rest=3")],
                [],
            )
            await s.commit()
            assert len(orders) == 2
            humans = await ws.list_humans(controller_agent_id=1)
            aya = next(h for h in humans if h["name"] == "Aya")
            assert aya["strategic_plan"]["summary"].startswith("Focus on fishing")
            assert abs(sum(b["hours"] for b in aya["schedule"]) - 24.0) < 1e-6
            # A human controlled by agent 2 cannot be ordered by agent 1.
            h2 = next(h for h in await ws.list_humans(controller_agent_id=2) if h["name"] == "Kato")
            orders2 = await svc._apply_world_directives(
                await svc.get_agent(1), [("Kato", "should be rejected")], [], [],
            )
            await s.commit()
            assert orders2 == []
            humans2 = await ws.list_humans(controller_agent_id=2)
            kato = next(h for h in humans2 if h["id"] == h2["id"])
            assert not kato["strategic_plan"]["summary"].startswith("should be rejected")
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())
