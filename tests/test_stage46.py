"""Stage 46 tests: dependent children excluded from production labor and
production follow-up opportunities derived from live stock/processes."""
import asyncio
import os

from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncSession, async_sessionmaker, create_async_engine,
)

from app.models.models import Agent, Base, Human, ProductionGoal
from app.services.agent_service import AgentService
from app.services.ledger_service import LedgerService
from app.services.production_service import ProductionService
from app.services.world_service import WorldService


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="stage46.db"):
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
    return engine, s


def test_dependent_child_excluded_from_production_crew_and_output(tmp_path):
    async def scenario():
        engine, s = await _setup(tmp_path, "child_labor.db")
        try:
            # Make the dependent child look maximally attractive to a naive
            # picker: high skills, high energy, alive, same controller.
            mom = (await s.execute(
                select(Human).where(Human.controller_agent_id == 2).limit(1)
            )).scalars().first()
            child = Human(
                name="TamuTest",
                controller_agent_id=2,
                region_id=mom.region_id,
                sex="female",
                age_years=0.3,
                alive=True,
                health=100.0,
                hunger=0.0,
                energy=100.0,
                skills={"toolmaking": 1.0, "foraging": 1.0},
                mother_id=mom.id,
            )
            s.add(child)
            await s.commit()
            await s.refresh(child)

            prod = ProductionService(s)
            goal = await prod.plan_goal(
                2, "cordage", 10.0, "m", {"plant_fiber": 5},
                ["length_measured", "strength_checked"],
                title="adult crew cordage trial",
            )
            report = goal["report"]
            assert report["ready_to_execute"] is True
            assert child.id not in report["eligible_humans"]
            assert len(report["eligible_humans"]) >= 1

            executed = await prod.execute_goal(goal["id"], commit=True)
            assert executed["status"] == "verified"
            result = executed.get("result") or {}
            assert result.get("verification_passed") is True
            assert result.get("produced_quantity") == 10.0
            crew_ids = []
            for record in result.get("operations") or []:
                for member in record.get("crew") or []:
                    crew_ids.append(member.get("human_id"))
            assert crew_ids and child.id not in crew_ids

            ledger = LedgerService(s)
            child_cordage = await ledger.find_account("human", child.id, "cordage")
            assert child_cordage is None or float(child_cordage.balance or 0.0) == 0.0
            # An adult crew member owns the verified cordage.
            adult_holders = list((await s.execute(
                select(Human).where(
                    Human.controller_agent_id == 2,
                    Human.alive == True,  # noqa: E712
                    Human.id != child.id,
                )
            )).scalars().all())
            total_adult_cordage = 0.0
            for adult in adult_holders:
                acc = await ledger.find_account("human", adult.id, "cordage")
                if acc:
                    total_adult_cordage += float(acc.balance or 0.0)
            assert total_adult_cordage >= 10.0 - 1e-6
            await s.refresh(child)
            assert child.energy == 100.0
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())


def test_production_followup_block_derives_next_steps_from_stock(tmp_path):
    async def scenario():
        engine, s = await _setup(tmp_path, "followup.db")
        try:
            prod = ProductionService(s)
            goal = await prod.plan_goal(
                2, "cordage", 10.0, "m", {"plant_fiber": 5},
                ["length_measured", "strength_checked"],
                title="fiber cordage trial",
            )
            executed = await prod.execute_goal(goal["id"], commit=True)
            assert executed["status"] == "verified"
            agent = await s.get(Agent, 2)
            svc = AgentService(s)
            prompt = (await svc.build_context(agent, []))[0]["content"]
            assert "PRODUCTION FOLLOW-UP" in prompt
            assert "You hold cordage" in prompt
            assert "assemble_stone_axe" in prompt
            assert "Inputs available now:" in prompt
            assert "plant_fiber" in prompt
            assert "After a verified product" in prompt
            assert "[[EXECUTE_PRODUCTION: <goal_id>]]" in prompt
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())
