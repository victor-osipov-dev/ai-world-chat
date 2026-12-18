"""Stage 10 tests: demography (ageing, births, deaths) and scenario settings."""
import asyncio
import os
import random

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession

from app.models.models import (
    Agent, Base, EventLog, Human, LedgerTransaction, SimulationState, WorldEvent,
)
from app.services.demography_service import DemographyService
from app.services.experiment_service import ExperimentService, run_scenario_experiment
from app.services.ledger_service import LedgerService
from app.services.scenario_service import ScenarioService
from app.services.world_service import WorldService


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="demography.db"):
    db = os.path.join(tmp_path, name)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    s = Session()
    s.add(Agent(id=1, name="Controller One", topic="Anthropology", knowledge="k", memory=[]))
    await s.commit()
    await WorldService(s).seed_world()
    humans = list((await s.execute(select(Human).order_by(Human.id))).scalars().all())
    return engine, s, humans


def test_scenario_settings_defaults_validation_and_presets(tmp_path):
    async def scenario():
        engine, s, _ = await _setup(tmp_path, "settings.db")
        try:
            svc = ScenarioService(s)
            defaults = await svc.get_settings()
            assert defaults["demography.enabled"] is True
            assert defaults["demography.fertility_multiplier"] == 1.0
            assert defaults["demography.gestation_days"] == 280.0
            assert defaults["demography.max_births_per_step"] == 50

            applied = await svc.set_settings({
                "demography.fertility_multiplier": 0.01,
                "demography.gestation_days": 30,
            })
            assert applied == {
                "demography.fertility_multiplier": 0.01,
                "demography.gestation_days": 30.0,
            }
            # Persisted for a new service instance.
            fresh = await ScenarioService(s).get_settings()
            assert fresh["demography.fertility_multiplier"] == 0.01
            assert fresh["demography.gestation_days"] == 30.0

            for bad in (
                {"demography.typo": 1},
                {"demography.fertility_multiplier": -1},
                {"demography.base_conception_chance": 2},
                {"demography.gestation_days": 900},
                {"demography.max_mother_age": 200},
                {"demography.enabled": "yes"},
            ):
                with pytest.raises(ValueError):
                    await svc.set_settings(bad)
            with pytest.raises(ValueError):
                await svc.apply_preset("no_such_scenario")

            await svc.apply_preset("birth_rate_minimum")
            assert (await svc.get_settings())["demography.fertility_multiplier"] == 0.01
            names = [row["name"] for row in ScenarioService.catalog()]
            assert "baseline" in names and "birth_rate_minimum" in names

            removed = await svc.reset()
            assert removed == 2
            assert (await svc.get_settings())["demography.fertility_multiplier"] == 1.0
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_births_inherit_controller_and_are_ledger_conserved(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "births.db")
        try:
            await ScenarioService(s).set_settings({
                "demography.fertility_multiplier": 1000.0,
                "demography.base_conception_chance": 0.5,
                "demography.gestation_days": 0.0,
                "demography.mortality_multiplier": 0.0,
            })
            genesis_before = int((await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "genesis")
            )).scalar_one())
            random.seed(7)
            dem = DemographyService(s)
            first = await dem.simulate(0, 1440)
            assert first["enabled"] is True
            assert first["births"] == []
            assert len(first["conceptions"]) == 6  # six adult women

            second = await dem.simulate(1440, 2 * 1440)
            assert len(second["births"]) == 6
            await s.commit()

            for birth in second["births"]:
                child = await s.get(Human, birth["human_id"])
                assert child.alive is True
                assert child.controller_agent_id == 1
                assert child.age_years == 0.0
                assert child.birth_minute == 2 * 1440
                assert child.name in {
                    h.name for h in (await s.execute(select(Human))).scalars().all()
                }

            birth_events = int((await s.execute(
                select(func.count(WorldEvent.id)).where(WorldEvent.event_type == "human_birth")
            )).scalar_one())
            assert birth_events == 6
            birth_logs = int((await s.execute(
                select(func.count(EventLog.id)).where(EventLog.event_type == "human_birth")
            )).scalar_one())
            assert birth_logs == 6

            # No resource was minted: no new genesis transactions, ledger balanced.
            genesis_after = int((await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "genesis")
            )).scalar_one())
            assert genesis_after == genesis_before
            audit = await LedgerService(s).audit()
            assert audit["balanced"] is True
            assert audit["negative_accounts"] == []
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_mortality_and_minimum_fertility(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "mortality.db")
        try:
            svc = ScenarioService(s)
            await svc.set_settings({
                "demography.mortality_multiplier": 1000.0,
                "demography.fertility_multiplier": 0.0,
            })
            random.seed(11)
            summary = await DemographyService(s).simulate(0, 30 * 1440)
            assert summary["deaths"], "high mortality must kill someone in 30 days"
            dead_ids = {d["human_id"] for d in summary["deaths"]}
            for death in summary["deaths"]:
                assert death["age_years"] >= 15
                human = await s.get(Human, death["human_id"])
                assert human.alive is False
                assert human.health == 0.0
            death_events = int((await s.execute(
                select(func.count(WorldEvent.id)).where(WorldEvent.event_type == "human_death")
            )).scalar_one())
            assert death_events == len(dead_ids)
            await s.commit()
            assert (await LedgerService(s).audit())["balanced"] is True
        finally:
            await s.close()
            await engine.dispose()

        engine, s, humans = await _setup(tmp_path, "min_fertility.db")
        try:
            await ScenarioService(s).set_settings({
                "demography.fertility_multiplier": 0.01,
                "demography.mortality_multiplier": 0.0,
            })
            random.seed(123)
            summary = await DemographyService(s).simulate(0, 365 * 1440)
            assert summary["conceptions"] == []
            assert summary["births"] == []
            assert summary["population_after"] == summary["population_before"] == 12
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_advance_clock_runs_demography_and_metrics_include_it(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "advance.db")
        try:
            metrics = await ExperimentService(s).metrics()
            demo = metrics["demography"]
            assert demo["adults"] == 12 and demo["children"] == 0 and demo["elders"] == 0
            assert demo["births"] == 0 and demo["deaths"] == 0
            assert demo["avg_age"] > 0 and demo["pregnant"] == 0

            await ScenarioService(s).set_settings({
                "demography.fertility_multiplier": 1000.0,
                "demography.base_conception_chance": 0.5,
                "demography.gestation_days": 0.0,
                "demography.mortality_multiplier": 0.0,
            })
            random.seed(5)
            ws = WorldService(s)
            first = await ws.advance_clock(1440)
            assert first["demography"]["enabled"] is True
            assert len(first["demography"]["conceptions"]) == 6
            second = await ws.advance_clock(1440)
            assert len(second["demography"]["births"]) == 6

            metrics = await ExperimentService(s).metrics()
            assert metrics["population"]["alive"] == 18
            assert metrics["demography"]["births"] == 6
            assert metrics["demography"]["children"] == 6
            assert metrics["conservation"]["balanced"] is True
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_scenario_experiment_compares_baseline_and_variant(tmp_path):
    async def scenario():
        report = await run_scenario_experiment(
            "birth_rate_minimum", days=7, agent_count=1, random_seed=42, pool_size=2,
        )
        assert report["scenario"] == "birth_rate_minimum"
        assert report["config"]["pool_size"] == 2
        baseline = report["runs"]["baseline"]
        variant = report["runs"]["variant"]
        assert baseline["config"]["scenario"] is None
        assert variant["config"]["scenario"] == "birth_rate_minimum"
        assert variant["config"]["scenario_settings"]["demography.fertility_multiplier"] == 0.01
        assert baseline["metrics"]["conservation"]["balanced"] is True
        assert variant["metrics"]["conservation"]["balanced"] is True
        assert report["baseline"]["alive"] == report["variant"]["alive"] == 2
        assert report["delta"]["alive"] == 0
        assert "births" in report["delta"]
    run(scenario())
