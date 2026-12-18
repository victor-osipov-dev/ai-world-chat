"""Stage 15 tests: family/kinship links in demography and the schema migration."""
import asyncio
import os
import random

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession

from app.core.migrator import has_column, rebuild_table, run_migrations, table_columns
from app.models.models import Agent, Base, Human
from app.services.demography_service import DemographyService
from app.services.experiment_service import ExperimentService
from app.services.scenario_service import ScenarioService
from app.services.world_service import WorldService


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="kinship.db"):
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


async def _high_fertility(s):
    await ScenarioService(s).set_settings({
        "demography.fertility_multiplier": 1000.0,
        "demography.base_conception_chance": 0.5,
        "demography.gestation_days": 0.0,
        "demography.mortality_multiplier": 0.0,
    })


def test_births_record_parents_and_form_pair_bonds(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "births.db")
        try:
            await _high_fertility(s)
            random.seed(9)
            dem = DemographyService(s)
            first = await dem.simulate(0, 1440)
            assert len(first["conceptions"]) == 6
            mothers = [h for h in humans if h.strategic_plan and h.strategic_plan.get("pregnancy")]
            assert len(mothers) == 6
            for mother in mothers:
                spouse = next((h for h in humans if h.id == mother.spouse_id), None)
                assert spouse is not None
                assert spouse.spouse_id == mother.id
                assert (mother.strategic_plan.get("pregnancy") or {}).get("father_id") == spouse.id

            second = await dem.simulate(1440, 2 * 1440)
            assert len(second["births"]) == 6
            await s.commit()
            for birth in second["births"]:
                child = await s.get(Human, birth["human_id"])
                assert child.mother_id == birth["mother_id"]
                assert child.father_id == birth["father_id"]
                assert child.mother_id is not None and child.father_id is not None
                assert child.mother_id != child.father_id

            metrics = await ExperimentService(s).metrics()
            family = metrics["family"]
            assert family["births_with_known_parents"] == 6
            assert family["couples"] == 6
            assert family["partnered_adults"] == 12
            assert family["distinct_mothers"] == 6
            assert family["avg_children_per_mother"] == 1.0
            assert family["largest_sibship"] == 1
            assert family["orphans"] == 0
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_close_kin_do_not_conceive(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "kin.db")
        try:
            # Everyone shares the same (non-existent) parents: all pairs are kin.
            for human in humans:
                human.mother_id = 999
                human.father_id = 998
            await s.commit()
            await _high_fertility(s)
            random.seed(3)
            summary = await DemographyService(s).simulate(0, 5 * 1440)
            assert summary["conceptions"] == []
            assert summary["births"] == []
            assert all(h.spouse_id is None for h in humans)
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_family_migration_adds_columns_and_is_idempotent(tmp_path):
    async def scenario():
        db = os.path.join(tmp_path, "legacy_family.db")
        engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            first = await run_migrations(engine)
            assert 3 in first["applied"]
            # Rebuild `humans` without the kinship columns to emulate a legacy
            # database (SQLite cannot DROP a column used in a self-FK).
            async with engine.begin() as conn:
                columns = await table_columns(conn, "humans")
                keep = [c for c in columns
                        if c["name"] not in ("mother_id", "father_id", "spouse_id")]
                definitions = []
                for column in keep:
                    definition = f'{column["name"]} {column["type"]}'
                    if column["pk"]:
                        definition += " PRIMARY KEY"
                    if column["notnull"]:
                        definition += " NOT NULL"
                    if column["default"] is not None:
                        definition += f" DEFAULT {column['default']}"
                    definitions.append(definition)
                await rebuild_table(
                    conn, "humans", "CREATE TABLE humans (" + ", ".join(definitions) + ")",
                    {column["name"]: column["name"] for column in keep},
                )
                await conn.execute(text("DELETE FROM schema_migrations WHERE version = 3"))
                assert not await has_column(conn, "humans", "mother_id")

            second = await run_migrations(engine)
            assert second["applied"] == [3]
            assert 1 in second["skipped"] and 2 in second["skipped"]
            async with engine.begin() as conn:
                for column in ("mother_id", "father_id", "spouse_id"):
                    assert await has_column(conn, "humans", column)

            third = await run_migrations(engine)
            assert third["applied"] == []
            assert 3 in third["skipped"]
        finally:
            await engine.dispose()
    run(scenario())
