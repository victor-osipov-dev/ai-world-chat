"""Stage 12 tests: android workers, energy bounds and conserved labor."""
import asyncio
import os

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession

from app.models.models import (
    Agent, Android, Base, EventLog, Human, LedgerTransaction, ResourceDeposit,
    WorldEvent,
)
from app.services.android_service import ANDROID_BUILD_COST, AndroidError, AndroidService
from app.services.experiment_service import run_scenario_experiment
from app.services.ledger_service import LedgerService
from app.services.scenario_service import ScenarioService
from app.services.world_service import WorldService


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="androids.db"):
    db = os.path.join(tmp_path, name)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    s = Session()
    s.add(Agent(id=1, name="Controller One", topic="Technology", knowledge="k", memory=[]))
    await s.commit()
    await WorldService(s).seed_world()
    return engine, s


async def _deposit_balance(s, resource):
    deposit = (await s.execute(
        select(ResourceDeposit).where(ResourceDeposit.resource_type == resource)
        .order_by(ResourceDeposit.id).limit(1)
    )).scalar_one()
    account = await LedgerService(s).find_account("deposit", deposit.id, resource)
    return deposit, float(account.balance or 0.0)


async def _human_totals(s, resources):
    ledger = LedgerService(s)
    humans = list((await s.execute(select(Human))).scalars().all())
    total = 0.0
    for human in humans:
        for resource in resources:
            account = await ledger.find_account("human", human.id, resource)
            if account:
                total += float(account.balance or 0.0)
    return round(total, 6)


def test_android_settings_and_preset(tmp_path):
    async def scenario():
        engine, s = await _setup(tmp_path, "settings.db")
        try:
            svc = ScenarioService(s)
            defaults = await svc.get_settings()
            assert defaults["androids.enabled"] is True
            assert defaults["androids.count_per_controller"] == 0
            assert defaults["androids.max_per_controller"] == 1
            assert defaults["androids.labor_equivalent"] == 0.5

            applied = await svc.apply_preset("androids")
            assert applied == {"androids.count_per_controller": 1}
            assert (await svc.get_settings())["androids.count_per_controller"] == 1

            with pytest.raises(ValueError):
                await svc.set_settings({"androids.count_per_controller": -1})
            with pytest.raises(ValueError):
                await svc.set_settings({"androids.typo": 1})
            assert "androids" in [row["name"] for row in ScenarioService.catalog()]
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_building_an_android_consumes_materials_through_the_ledger(tmp_path):
    async def scenario():
        engine, s = await _setup(tmp_path, "build.db")
        try:
            svc = AndroidService(s)
            genesis_before = int((await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "genesis")
            )).scalar_one())
            human_count = int((await s.execute(select(func.count(Human.id)))).scalar_one())
            before = {
                resource: (await _deposit_balance(s, resource))[1]
                for resource in ANDROID_BUILD_COST
            }

            created = await svc.create_android(1, region_code="omo_kibish")
            assert created["controller_agent_id"] == 1
            assert created["energy"] == 100.0
            assert created["status"] == "working"
            assert created["labor_equivalent"] == 0.5

            android = await s.get(Android, created["id"])
            assert android is not None and android.operational is True
            assert android.region_id is not None

            for resource, amount in ANDROID_BUILD_COST.items():
                after = (await _deposit_balance(s, resource))[1]
                assert abs((before[resource] - after) - amount) < 1e-6
                factory = await LedgerService(s).find_account(
                    "android_factory", 1, resource
                )
                assert factory is None or abs(float(factory.balance or 0.0)) < 1e-9

            # No new humans and no new genesis: materials, not people, were used.
            assert int((await s.execute(select(func.count(Human.id)))).scalar_one()) == human_count
            genesis_after = int((await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "genesis")
            )).scalar_one())
            assert genesis_after == genesis_before
            audit = await LedgerService(s).audit()
            assert audit["balanced"] is True and audit["negative_accounts"] == []

            logs = int((await s.execute(
                select(func.count(EventLog.id)).where(EventLog.event_type == "android_built")
            )).scalar_one())
            assert logs == 1

            with pytest.raises(AndroidError):
                await svc.create_android(1, name=created["name"])
            with pytest.raises(AndroidError):
                await svc.create_android(999)
            with pytest.raises(AndroidError):
                await svc.create_android(1, region_code="not_a_region")

            await ScenarioService(s).set_settings({"androids.max_per_controller": 1})
            with pytest.raises(AndroidError):
                await svc.create_android(1)
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_android_labor_is_energy_bounded_and_conserved(tmp_path):
    async def scenario():
        engine, s = await _setup(tmp_path, "labor.db")
        try:
            await ScenarioService(s).set_settings({
                "androids.work_rate_per_hour": 1.0,
                "androids.energy_per_work_hour": 2.0,
                "androids.recharge_per_hour": 5.0,
            })
            svc = AndroidService(s)
            created = await svc.create_android(1)
            resources = ("water", "fish", "wild_game")
            humans_before = await _human_totals(s, resources)
            deposits_before = {
                r: (await _deposit_balance(s, r))[1] for r in resources
            }

            first = await svc.advance(360, 360 + 24 * 60)
            await s.commit()
            assert first["androids"] == 1
            assert first["worked_hours"] == 24.0
            assert first["produced"]
            android = await s.get(Android, created["id"])
            assert android.energy == 52.0
            assert android.status == "working"
            produced_total = round(sum(first["produced"].values()), 6)
            assert produced_total > 0
            assert android.total_produced == produced_total
            humans_after = await _human_totals(s, resources)
            assert abs((humans_after - humans_before) - produced_total) < 1e-4
            for resource, amount in first["produced"].items():
                deposits_after = (await _deposit_balance(s, resource))[1]
                assert abs((deposits_before[resource] - deposits_after) - amount) < 1e-4

            # 26 more hours exactly drain the remaining 52 energy.
            second = await svc.advance(360 + 24 * 60, 360 + 50 * 60)
            await s.commit()
            assert second["depleted"] == 1
            android = await s.get(Android, created["id"])
            assert android.energy == 0.0
            assert android.status == "depleted"
            events = int((await s.execute(
                select(func.count(WorldEvent.id))
                .where(WorldEvent.event_type == "android_depleted")
            )).scalar_one())
            assert events == 1

            # Idle time recharges without consuming resources.
            third = await svc.advance(360 + 50 * 60, 360 + 60 * 60)
            await s.commit()
            android = await s.get(Android, created["id"])
            assert android.energy == 50.0
            assert android.status == "recharging"
            assert third["produced"] == {}

            metrics = await svc.metrics()
            assert metrics["total"] == 1
            assert metrics["total_produced"] > produced_total
            humans_alive = int((await s.execute(
                select(func.count(Human.id)).where(Human.alive == True)
            )).scalar_one())
            lm = metrics["labor_market"]
            assert lm["human_workers"] == humans_alive
            assert lm["android_equivalent_workers"] == 0.5
            assert lm["effective_workers"] == humans_alive + 0.5
            assert abs(lm["android_share"] - 0.5 / (humans_alive + 0.5)) < 1e-4

            work_logs = int((await s.execute(
                select(func.count(EventLog.id)).where(EventLog.event_type == "android_work")
            )).scalar_one())
            assert work_logs >= 2
            assert (await LedgerService(s).audit())["balanced"] is True
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_android_scenario_experiment(tmp_path):
    async def scenario():
        report = await run_scenario_experiment(
            "androids", days=1, agent_count=1, random_seed=42, pool_size=2,
        )
        baseline, variant = report["baseline"], report["variant"]
        assert report["runs"]["variant"]["config"]["androids_created"] == 1
        assert baseline["androids"] == 0
        assert variant["androids"] == 1
        assert variant["effective_workers"] > baseline["effective_workers"]
        assert variant["android_share"] > 0
        assert variant["android_produced"] > 0
        assert variant["alive"] == baseline["alive"] == 2
        assert baseline["ledger_balanced"] is True
        assert variant["ledger_balanced"] is True
    run(scenario())
