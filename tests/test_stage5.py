"""Stage 5 tests: 2..100 humans per controller, metrics and experiments."""
import asyncio
import os

from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession

from app.core.config import settings
from app.models.models import Base, Agent, Human, LedgerTransaction, ProgramRun
from app.services.world_service import WorldService
from app.services.routine_service import FOOD_RESOURCES
from app.services.ledger_service import LedgerService
from app.services.contract_service import ContractService
from app.services.program_service import ProgramService
from app.services.experiment_service import (
    ExperimentService, gini, run_population_experiment,
)


def run(coro):
    return asyncio.run(coro)


async def _fresh_session(tmp_path, agent_count=2, name="test.db"):
    db = os.path.join(tmp_path, name)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    session = Session()
    for idx in range(agent_count):
        session.add(Agent(
            name=f"Controller {idx + 1}", topic="Anthropology",
            knowledge="k", memory=[],
        ))
    await session.commit()
    return engine, session


def test_seed_pool_sizes_and_extra_humans_are_provisioned_from_deposits(tmp_path):
    async def scenario():
        # pool=2 with 2 controllers -> exactly 2 curated humans each.
        engine, s = await _fresh_session(tmp_path, 2, "pool2.db")
        try:
            ws = WorldService(s)
            created = await ws.seed_world(seed_pool_size=2)
            assert created["humans"] == 4
            humans = list((await s.execute(select(Human).order_by(Human.id))).scalars().all())
            assert [h.controller_agent_id for h in humans] == [1, 2, 1, 2]
            assert len({h.name for h in humans}) == 4
            audit = await LedgerService(s).audit()
            assert audit["balanced"] is True

            try:
                await ws.seed_world(seed_pool_size=101)
                assert False, "pool size above max must fail"
            except ValueError:
                pass
            try:
                await ws.seed_world(seed_pool_size=1)
                assert False, "pool size below min must fail"
            except ValueError:
                pass
        finally:
            await s.close()
            await engine.dispose()

        # pool=15 with 1 controller -> 12 seed humans + 3 extra humans;
        # extras get starter food/water via extraction from real deposits.
        engine, s = await _fresh_session(tmp_path, 1, "pool15.db")
        try:
            before_genesis = (await s.execute(
                select(func.count(LedgerTransaction.id)).where(LedgerTransaction.kind == "genesis")
            )).scalar_one()
            ws = WorldService(s)
            created = await ws.seed_world(seed_pool_size=15)
            assert created["humans"] == 15
            humans = list((await s.execute(select(Human).order_by(Human.id))).scalars().all())
            assert len(humans) == 15 and all(h.controller_agent_id == 1 for h in humans)
            assert len({h.name for h in humans}) == 15
            extra = humans[12:]
            ledger = LedgerService(s)
            for h in extra:
                inv = await ledger.account_balances("human", h.id)
                food = sum(inv.get(res, {}).get("balance", 0) for res in FOOD_RESOURCES)
                assert food > 0
                assert inv.get("water", {}).get("balance", 0) > 0
            # 53 deposits + 12 seed humans * 3 starting resources = 89 genesis txs;
            # the 3 extra humans must NOT add genesis transactions.
            genesis_count = (await s.execute(
                select(func.count(LedgerTransaction.id)).where(LedgerTransaction.kind == "genesis")
            )).scalar_one()
            assert before_genesis == 0
            assert genesis_count == 53 + 12 * 3
            extraction_count = (await s.execute(
                select(func.count(LedgerTransaction.id)).where(LedgerTransaction.kind == "extraction")
            )).scalar_one()
            assert extraction_count >= 3 * 2
            audit = await ledger.audit()
            assert audit["balanced"] is True
            assert audit["negative_accounts"] == []
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_grow_controller_pool_preserves_conservation_and_limits(tmp_path):
    async def scenario():
        engine, s = await _fresh_session(tmp_path, 2, "pool_grow.db")
        try:
            ws = WorldService(s)
            await ws.seed_world()  # 12 curated humans -> 6 per controller
            ledger = LedgerService(s)
            before_audit = await ledger.audit()
            before_genesis = (await s.execute(
                select(func.count(LedgerTransaction.id)).where(LedgerTransaction.kind == "genesis")
            )).scalar_one()
            before_extract = (await s.execute(
                select(func.count(LedgerTransaction.id)).where(LedgerTransaction.kind == "extraction")
            )).scalar_one()
            before_count = (await s.execute(
                select(func.count(Human.id)).where(Human.controller_agent_id == 1)
            )).scalar_one()
            assert before_count == 6

            res = await ws.set_controller_pool_size(1, 8)
            assert res["previous"] == 6 and res["target"] == 8
            assert res["living_humans"] == 8
            assert len(res["spawned"]) == 2
            after_count = (await s.execute(
                select(func.count(Human.id)).where(
                    Human.controller_agent_id == 1, Human.alive == True
                )
            )).scalar_one()
            assert after_count == 8

            new_humans = [await s.get(Human, row["id"]) for row in res["spawned"]]
            for h in new_humans:
                inv = await ledger.account_balances("human", h.id)
                food = sum(inv.get(res, {}).get("balance", 0) for res in FOOD_RESOURCES)
                assert food > 0
                assert inv.get("water", {}).get("balance", 0) > 0
                assert h.region_id == (await s.get(Human, 1)).region_id

            after_genesis = (await s.execute(
                select(func.count(LedgerTransaction.id)).where(LedgerTransaction.kind == "genesis")
            )).scalar_one()
            after_extract = (await s.execute(
                select(func.count(LedgerTransaction.id)).where(LedgerTransaction.kind == "extraction")
            )).scalar_one()
            assert after_genesis == before_genesis
            assert after_extract > before_extract
            after_audit = await ledger.audit()
            assert after_audit["balanced"] is True
            # Resource totals per type are unchanged by provisioning transfers.
            assert after_audit["per_resource_net"] == before_audit["per_resource_net"]
            assert after_audit["per_resource_in_circulation"] == before_audit["per_resource_in_circulation"]

            # Shrinking living pool is rejected; bounds and missing agent validated.
            for bad_agent, bad_size in [(1, 7), (1, 1), (1, 101), (999, 10)]:
                try:
                    await ws.set_controller_pool_size(bad_agent, bad_size)
                    assert False, f"pool update ({bad_agent}, {bad_size}) must fail"
                except ValueError:
                    pass

            # Per-controller hard cap is enforced by spawn_human.
            old_max = settings.humans_per_controller_max
            try:
                settings.humans_per_controller_max = 8
                existing = {h.name for h in (await s.execute(select(Human))).scalars().all()}
                try:
                    await ws.spawn_human(1, existing_names=existing)
                    assert False, "spawn above cap must fail"
                except ValueError as e:
                    assert "maximum" in str(e).lower()
            finally:
                settings.humans_per_controller_max = old_max
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_gini_and_world_metrics(tmp_path):
    assert gini([]) == 0.0
    assert gini([5.0, 5.0]) == 0.0
    assert abs(gini([0.0, 10.0]) - 0.5) < 1e-6
    assert abs(gini([0.0, 0.0, 10.0]) - 0.6667) < 1e-3
    assert 0.0 <= gini([1.0, 4.0, 9.0]) <= 1.0

    async def scenario():
        engine, s = await _fresh_session(tmp_path, 2, "metrics.db")
        try:
            ws = WorldService(s)
            await ws.seed_world(seed_pool_size=2)
            await ws.advance_clock(24 * 60)
            metrics = await ExperimentService(s).metrics()
            pop = metrics["population"]
            assert pop["total"] == 4 and pop["alive"] == 4 and pop["dead"] == 0
            assert pop["survival_rate"] == 1.0
            assert pop["avg_health"] > 50 and pop["avg_hunger"] < 80
            assert len(metrics["controllers"]) == 2
            assert all(c["living"] == 2 and c["dead"] == 0 for c in metrics["controllers"])
            assert metrics["resources"]["human_food_total"] > 0
            assert metrics["resources"]["human_water_total"] > 0
            for key in ("gini_food", "gini_water", "gini_total_resources"):
                assert 0.0 <= metrics["inequality"][key] <= 1.0
            assert metrics["economy"]["transactions_total"] > 0
            assert metrics["economy"]["transactions_by_kind"].get("consumption", 0) > 0
            assert metrics["contracts"]["total"] == 0
            assert metrics["institutions"]["programs"] == 0
            assert metrics["conservation"]["balanced"] is True

            # Trade + program activity shows up in institutional metrics.
            humans = list((await s.execute(select(Human).order_by(Human.id))).scalars().all())
            aya, kato = humans[0], humans[1]
            contract = ContractService(s)
            res = await contract.create_trade(
                1, aya.name, "food", 1.0, kato.name, "water", 2.0, "Metrics trade",
            )
            assert res["status"] == "proposed"
            signed = await contract.sign(res["agreement_id"], 2)
            assert signed["status"] == "completed"

            ps = ProgramService(s)
            prog = await ps.create_program(1, "MetricsProgram", "prints hi", "print('hi')")
            run_res = await ps.run_program(prog.id, agent_id=1)
            assert run_res["status"] == "success"

            metrics2 = await ExperimentService(s).metrics()
            assert metrics2["contracts"]["trades"] == {
                "total": 1, "proposed": 0, "completed": 1,
            }
            assert metrics2["institutions"]["programs"] == 1
            assert metrics2["institutions"]["program_versions"] == 1
            assert metrics2["institutions"]["program_runs"] == 1
            assert metrics2["institutions"]["program_success_rate"] == 1.0
            assert metrics2["conservation"]["balanced"] is True
            assert metrics2["economy"]["transactions_by_kind"].get("trade", 0) >= 2
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_population_experiment_runner_for_multiple_pool_sizes():
    async def scenario():
        small = await run_population_experiment(pool_size=2, days=1, agent_count=1, random_seed=7)
        assert small["config"]["total_humans"] == 2
        assert small["metrics"]["population"]["total"] == 2
        assert small["metrics"]["population"]["alive"] == 2
        assert len(small["metrics"]["controllers"]) == 1
        assert small["metrics"]["controllers"][0]["living"] == 2
        assert small["metrics"]["conservation"]["balanced"] is True
        assert small["duration_seconds"] >= 0

        medium = await run_population_experiment(pool_size=5, days=1, agent_count=2, random_seed=7)
        assert medium["config"]["total_humans"] == 10
        assert medium["metrics"]["population"]["total"] == 10
        assert medium["metrics"]["population"]["alive"] == 10
        assert sorted(c["living"] for c in medium["metrics"]["controllers"]) == [5, 5]
        assert medium["metrics"]["conservation"]["balanced"] is True
        assert medium["metrics"]["economy"]["transactions_total"] > small["metrics"]["economy"]["transactions_total"]

        try:
            await run_population_experiment(pool_size=101, days=1)
            assert False, "experiment above max pool must fail"
        except ValueError:
            pass
        try:
            await run_population_experiment(pool_size=2, days=0)
            assert False, "zero-day experiment must fail"
        except ValueError:
            pass
    run(scenario())
