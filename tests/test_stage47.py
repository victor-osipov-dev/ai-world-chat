"""Stage 47 tests: anti-stall production guidance, widow re-pairing and estates."""
import asyncio
import os

from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncSession, async_sessionmaker, create_async_engine,
)

from app.models.models import Account, Agent, Base, EventLog, Human
from app.services.agent_service import AgentService
from app.services.demography_service import DemographyService
from app.services.ledger_service import LedgerService
from app.services.production_service import ProductionService
from app.services.scenario_service import ScenarioService
from app.services.world_service import WorldService


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="stage47.db", seed=True):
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
    if seed:
        await WorldService(s).seed_world()
    humans = list((await s.execute(select(Human).order_by(Human.id))).scalars().all())
    return engine, s, humans


def test_production_followup_shows_missing_prereq_chain_not_invented_tests(tmp_path):
    async def scenario():
        engine, s, _ = await _setup(tmp_path, "followup_chain.db")
        try:
            prod = ProductionService(s)
            goal = await prod.plan_goal(
                2, "cordage", 10.0, "m", {"plant_fiber": 5},
                ["length_measured"],
                title="fiber cordage trial",
            )
            executed = await prod.execute_goal(goal["id"], commit=True)
            assert executed["status"] == "verified"
            agent = await s.get(Agent, 2)
            prompt = (await AgentService(s).build_context(agent, []))[0]["content"]
            assert "PRODUCTION FOLLOW-UP" in prompt
            assert "You hold cordage" in prompt
            assert "assemble_stone_axe" in prompt
            # Missing intermediates are named together with their producer.
            assert "wood_shaft -> shape_wood_shaft" in prompt
            assert "obsidian_flake -> knap_obsidian_flake" in prompt
            assert "next executable" in prompt
            # The old ambiguity that led to an invented load test is gone.
            assert "test/use it" not in prompt
            assert "never invent a measurement protocol" in prompt
            assert "not a real precondition" in prompt
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())


def test_widow_with_dead_spouse_can_form_new_pair_and_conceive(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "widow_remarry.db")
        try:
            woman = next(
                h for h in humans
                if h.controller_agent_id == 1 and (h.sex or "").lower() == "female"
            )
            man = next(
                h for h in humans
                if h.id != woman.id and (h.sex or "").lower() == "male"
            )
            others = [h for h in humans if h.id not in (woman.id, man.id)]
            dead_spouses = others[:2]
            for person in dead_spouses:
                person.alive = False
            for person in others:
                if person not in dead_spouses:
                    person.alive = False
            woman.alive = man.alive = True
            woman.mother_id = woman.father_id = None
            man.mother_id = man.father_id = None
            woman.spouse_id = dead_spouses[0].id
            man.spouse_id = dead_spouses[1].id
            woman.health = man.health = 100.0
            woman.age_years, man.age_years = 25.0, 28.0
            woman.region_id = man.region_id = dead_spouses[0].region_id
            await s.commit()

            await ScenarioService(s).set_settings({
                "demography.fertility_multiplier": 1.0,
                "demography.base_conception_chance": 1.0,
                "demography.gestation_days": 280.0,
                "demography.mortality_multiplier": 0.0,
            })
            summary = await DemographyService(s).simulate(0, 1440)
            assert len(summary["conceptions"]) == 1
            assert summary["conceptions"][0]["mother_id"] == woman.id
            assert summary["conceptions"][0]["father_id"] == man.id
            assert woman.spouse_id == man.id
            assert man.spouse_id == woman.id
            assert (woman.strategic_plan or {}).get("pregnancy")
            await s.commit()
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())


def test_estate_moves_dead_holdings_to_spouse_then_community(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "estate.db")
        try:
            ledger = LedgerService(s)
            controller_one = [h for h in humans if h.controller_agent_id == 1]
            # Case A: already-dead person (legacy save) with a living spouse.
            dead = controller_one[0]
            spouse = controller_one[1]
            for h in humans:
                h.mother_id = None
                h.father_id = None
            dead.alive = False
            dead.spouse_id = spouse.id
            spouse.spouse_id = dead.id
            dead.region_id = spouse.region_id
            await ledger.genesis("human", dead.id, "wild_game", 10.0, unit="kg",
                                 sim_minute=0, description="test estate food")
            await ledger.genesis("human", dead.id, "cordage", 3.0, unit="m",
                                 sim_minute=0, description="test estate cordage")
            await s.commit()
            spouse_before = await ledger.account_balances("human", spouse.id)
            await ScenarioService(s).set_settings({
                "demography.fertility_multiplier": 0.0,
                "demography.mortality_multiplier": 0.0,
            })
            first = await DemographyService(s).simulate(0, 1440)
            assert any(r["human_id"] == dead.id for r in first["inheritances"])
            dead_after = await ledger.account_balances("human", dead.id)
            assert all(v["balance"] == 0.0 for v in dead_after.values())
            spouse_after = await ledger.account_balances("human", spouse.id)
            assert round(
                spouse_after["wild_game"]["balance"]
                - spouse_before.get("wild_game", {}).get("balance", 0.0), 6
            ) == 10.0
            assert round(
                spouse_after["cordage"]["balance"]
                - spouse_before.get("cordage", {}).get("balance", 0.0), 6
            ) == 3.0
            estate_logs = list((await s.execute(
                select(EventLog).where(EventLog.event_type == "estate_settled")
            )).scalars().all())
            assert any((log.payload or {}).get("human_id") == dead.id for log in estate_logs)

            # Case B: no spouse/children/parents -> same-controller community split.
            dead2 = controller_one[2]
            dead2.alive = False
            dead2.spouse_id = None
            dead2.mother_id = dead2.father_id = None
            dead2.region_id = spouse.region_id
            dead2.controller_agent_id = 1
            community = [
                h for h in humans
                if h.alive and h.controller_agent_id == 1
                and h.region_id == dead2.region_id
                and h.id not in (dead.id, dead2.id)
            ]
            assert len(community) >= 2
            before = {
                h.id: (await ledger.account_balances("human", h.id))
                .get("wild_game", {}).get("balance", 0.0)
                for h in community
            }
            await ledger.genesis("human", dead2.id, "wild_game", 9.0, unit="kg",
                                 sim_minute=1440, description="test community estate")
            await s.commit()
            second = await DemographyService(s).simulate(1440, 2 * 1440)
            assert any(r["human_id"] == dead2.id for r in second["inheritances"])
            dead2_after = await ledger.account_balances("human", dead2.id)
            assert all(v["balance"] == 0.0 for v in dead2_after.values())
            share = round(9.0 / len(community), 6)
            for h in community:
                after = (await ledger.account_balances("human", h.id)) \
                    .get("wild_game", {}).get("balance", 0.0)
                assert abs((after - before[h.id]) - share) < 1e-4
            audit = await ledger.audit()
            assert audit["balanced"] is True
            assert audit["negative_accounts"] == []
            await s.commit()
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())
