"""Stage 25 tests: per-unit equipment rows, wear classes, overhaul recipes for
industrial machinery and steel hand tools, migration and multi-unit recovery."""
import asyncio
import os

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.parameters import (
    INDUSTRIAL_EQUIPMENT_SPECS, PARAMETERS,
)
from app.core.migrator import has_column, run_migrations
from app.models.models import (
    Agent, Base, EquipmentState, Human, LedgerTransaction, ResourceDeposit,
)
from app.services.equipment_service import (
    EquipmentService, TRACKED_EQUIPMENT, equipment_wear_points,
    is_tracked_equipment, repair_recipe,
)
from app.services.ledger_service import LedgerService
from app.services.production_service import ProductionService
from app.services.world_service import WorldService


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="stage25.db"):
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


async def _deliver(s: AsyncSession, human: Human, resource: str, qty: float) -> None:
    ledger = LedgerService(s)
    dep = (await s.execute(
        select(ResourceDeposit).where(ResourceDeposit.resource_type == resource)
        .order_by(ResourceDeposit.id).limit(1)
    )).scalar_one()
    src = await ledger.find_account("deposit", dep.id, resource)
    dst = await ledger.get_or_create_account("human", human.id, resource, dep.unit)
    await ledger.transfer(
        src.id, dst.id, qty, kind="extraction",
        description=f"Stage 25 stock: {resource}", sim_minute=360,
        meta={"test_stock": resource},
    )
    await s.commit()


async def _consume_from_humans(s: AsyncSession, humans: list[Human],
                               resource: str, qty: float) -> None:
    ledger = LedgerService(s)
    remaining = float(qty)
    for human in humans:
        if remaining <= 1e-12:
            break
        acc = await ledger.find_account("human", human.id, resource)
        if acc is None:
            continue
        have = float(acc.balance or 0.0)
        if have <= 1e-12:
            continue
        take = min(have, remaining)
        await ledger.consume(
            acc.id, take, description=f"Stage 25 test consumption of {resource}",
            sim_minute=500,
        )
        remaining -= take
    assert remaining <= 1e-9, f"could not consume {qty} {resource}"
    await s.commit()


def test_multiple_units_tracked_and_broken_unit_recovery_uses_each_unit(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "per_unit.db")
        try:
            human = humans[0]
            for resource, qty in (
                ("clay", 1200.0), ("cobble", 1000.0), ("iron", 50.0),
                ("limestone", 20.0), ("timber", 2.0), ("coal", 10.0),
            ):
                await _deliver(s, human, resource, qty)
            ledger = LedgerService(s)
            svc = ProductionService(s)
            eq = EquipmentService(s)
            genesis_before = (await s.execute(
                select(LedgerTransaction.id).where(LedgerTransaction.kind == "genesis")
            )).scalars().all()

            build = await svc.plan_goal(
                1, "bloomery_furnace", 2, "piece",
                {"type": "clay_stone_bloomery"}, ["structure_ok"],
                title="Build two clay-and-stone bloomeries",
            )
            assert build["report"]["feasible"] is True, build["report"]["blockers"]
            scheduled = await svc.schedule_goal(build["id"])
            proc = await svc.process_due_operations(
                scheduled["result"]["scheduled_end_minute"], commit=True
            )
            assert build["id"] in proc["goals_verified"]
            units = await eq.list_units(1, "bloomery_furnace")
            assert [u["unit_index"] for u in units] == [1, 2]
            assert all(u["condition"] == 100.0 and u["status"] == "operational"
                       for u in units)
            assert all(u["use_count"] == 0 and u["repair_count"] == 0 for u in units)
            stocks = await svc._stock_map([h.id for h in humans])
            assert abs(stocks.get("bloomery_furnace", 0.0) - 2.0) < 1e-6

            # Break unit #1 through a real use; unit #2 remains available.
            u1 = await eq.get_state(1, "bloomery_furnace", 1)
            u1.condition = 21.0
            u1.status = "operational"
            await s.commit()
            break_use = await eq.apply_use(
                1, "bloomery_furnace", 400, process_id="smelt_bloomery",
                unit_index=1,
            )
            assert break_use["broken"] is True
            assert break_use["unit_index"] == 1
            assert break_use["condition_before"] == 21.0
            assert break_use["condition_after"] == 19.0
            assert break_use["units_total"] == 2 and break_use["units_operational"] == 1
            await s.commit()

            smelt1 = await svc.plan_goal(
                1, "bloom_iron", 1, "kg", {"grade": "bloom"}, ["iron_ok"],
                title="Smelt with remaining unit #2",
            )
            report1 = smelt1["report"]
            assert report1["feasible"] is True, report1["blockers"]
            # One operational unit means no repair task is required yet.
            assert "repair:bloomery_furnace" not in report1["closure_node_keys"]
            assert report1["checks"]["equipment_operational"]["ok"] is True
            sched1 = await svc.schedule_goal(smelt1["id"])
            proc1 = await svc.process_due_operations(
                sched1["result"]["scheduled_end_minute"], commit=True
            )
            assert proc1["goals_verified"] == [smelt1["id"]]
            assert proc1["goals_failed"] == []
            by_index = {u["unit_index"]: u for u in await eq.list_units(1, "bloomery_furnace")}
            assert by_index[1]["status"] == "broken"
            assert by_index[1]["condition"] == 19.0
            assert by_index[1]["failure_count"] == 1
            assert by_index[2]["status"] == "operational"
            assert abs(by_index[2]["condition"] - 98.0) < 1e-6
            assert by_index[2]["use_count"] == 1

            # Consume the first bloom so the next goal must smelt again.
            await _consume_from_humans(s, humans, "bloom_iron", 1.0)
            u2 = await eq.get_state(1, "bloomery_furnace", 2)
            u2.condition = 15.0
            u2.status = "broken"
            await s.commit()

            smelt2 = await svc.plan_goal(
                1, "bloom_iron", 1, "kg", {"grade": "bloom"}, ["iron_ok"],
                title="Smelt after both units broke",
            )
            report2 = smelt2["report"]
            assert report2["feasible"] is True, report2["blockers"]
            assert "repair:bloomery_furnace" in report2["closure_node_keys"]
            repair_node = next(
                n for n in smelt2["nodes"] if n["key"] == "repair:bloomery_furnace"
            )
            assert repair_node["specification"]["unit_index"] == 1
            assert repair_node["specification"]["unit_indices"] == [1, 2]
            assert repair_node["specification"]["unit_count"] == 2
            assert repair_node["extra_data"]["unit_index"] == 1
            assert repair_node["extra_data"]["unit_indices"] == [1, 2]
            repair_op = next(
                op for op in smelt2["operations"] if op["action"] == "maintain_tool"
            )
            assert repair_op["parameters"]["tool_ref"] == "bloomery_furnace"
            assert repair_op["parameters"]["unit_index"] == 1
            assert repair_op["parameters"]["unit_indices"] == [1, 2]
            assert repair_op["parameters"]["unit_count"] == 2
            # One batch repair task scales spare parts and time by unit count.
            repair_inputs = {
                item["resource"]: item["amount"]
                for item in repair_op["parameters"]["inputs"]
            }
            assert repair_inputs["clay"] == 70.0
            assert repair_inputs["cobble"] == 30.0
            assert repair_op["parameters"]["elapsed_minutes"] == 48.0 * 60.0
            sched2 = await svc.schedule_goal(smelt2["id"])
            proc2 = await svc.process_due_operations(
                sched2["result"]["scheduled_end_minute"], commit=True
            )
            assert proc2["goals_verified"] == [smelt2["id"]]
            assert proc2["goals_failed"] == []
            final_units = {u["unit_index"]: u for u in await eq.list_units(1, "bloomery_furnace")}
            assert len(final_units) == 2  # no duplicate unit minted by repair
            assert final_units[1]["status"] == "operational"
            assert abs(final_units[1]["condition"] - 98.0) < 1e-6
            assert final_units[1]["repair_count"] == 1
            assert final_units[1]["failure_count"] == 1
            assert final_units[1]["use_count"] == 2
            assert final_units[2]["status"] == "operational"
            assert final_units[2]["condition"] == 100.0
            assert final_units[2]["repair_count"] == 1
            assert final_units[2]["use_count"] == 1
            stocks = await svc._stock_map([h.id for h in humans])
            assert abs(stocks.get("bloomery_furnace", 0.0) - 2.0) < 1e-6

            audit = await ledger.audit()
            assert audit["balanced"] is True
            assert audit["unproven_production"] == []
            assert audit["negative_accounts"] == []
            genesis_after = (await s.execute(
                select(LedgerTransaction.id).where(LedgerTransaction.kind == "genesis")
            )).scalars().all()
            assert genesis_after == genesis_before
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_industrial_machinery_and_steel_hand_tools_are_tracked_units(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "industrial_units.db")
        try:
            expected = set(INDUSTRIAL_EQUIPMENT_SPECS) | {
                "forge_hearth", "bloomery_furnace", "steel_saw",
                "stone_axe", "hand_cart", "cobble_hammer", "stone_anvil",
                "pack_animal",
            }
            assert set(TRACKED_EQUIPMENT) == expected
            assert len(TRACKED_EQUIPMENT) == 23
            for resource in sorted(expected):
                assert is_tracked_equipment(resource), resource
                recipe = repair_recipe(resource)
                assert recipe is not None, resource
                assert recipe["inputs"], resource
                assert recipe["elapsed_minutes"] > 0 and recipe["labor_minutes"] > 0
                assert recipe["skill"]["toolmaking"] > 0
                assert recipe["wear_points_per_use"] > 0
                for item in recipe["inputs"]:
                    assert item["amount"] > 0
                    assert item["parameter"] in PARAMETERS
            assert equipment_wear_points("bloomery_furnace") == 2.0
            assert equipment_wear_points("caster_rolling_mill") == 1.5
            assert equipment_wear_points("steel_saw") == 4.0
            for key in (
                "production.repair_blast_furnace_clay_kg",
                "production.repair_blast_furnace_cobble_kg",
                "production.repair_blast_furnace_bloom_iron_kg",
                "production.repair_steel_saw_steel_sheet_kg",
                "production.steel_saw_wear_points_per_use",
            ):
                assert key in PARAMETERS

            eq = EquipmentService(s)
            rec1 = await eq.record_produced(1, "blast_furnace", 100, goal_id=1)
            rec2 = await eq.record_produced(1, "blast_furnace", 110, goal_id=2)
            assert rec1["unit_index"] == 1 and rec2["unit_index"] == 2
            u1 = await eq.get_state(1, "blast_furnace", 1)
            u1.condition = 21.0
            u1.status = "operational"
            await s.commit()
            usage = await eq.apply_use(
                1, "blast_furnace", 120, process_id="smelt_blast_furnace",
                unit_index=1,
            )
            assert usage["broken"] is True
            assert usage["unit_index"] == 1
            assert abs(usage["condition_after"] - 19.0) < 1e-6
            conditions = await eq.load_conditions(1)
            state = conditions["blast_furnace"]
            assert state["needs_repair"] is False
            assert state["status"] == "degraded"
            assert state["units_total"] == 2
            assert state["units_operational"] == 1
            assert state["units_broken"] == 1
            assert state["repair_unit_index"] is None

            saw = await eq.record_produced(1, "steel_saw", 130)
            assert saw["unit_index"] == 1
            saw_use = await eq.apply_use(
                1, "steel_saw", 140, process_id="saw_ash_blank",
            )
            assert saw_use["unit_index"] == 1
            assert abs(saw_use["condition_after"] - 96.0) < 1e-6

            # Repair only broken unit #1; unit #2 and inventory stay untouched.
            repair = await eq.complete_repair(
                1, "blast_furnace", 150, unit_index=1,
                consumed_inputs=[{"resource": "clay", "amount": 50.0, "unit": "kg"}],
            )
            assert repair["unit_index"] == 1
            assert repair["condition_after"] == 100.0
            assert repair["repair_count"] == 1
            u2 = await eq.get_state(1, "blast_furnace", 2)
            assert u1.status == "operational" and u1.condition == 100.0
            assert u1.repair_count == 1
            assert u2.status == "operational" and u2.condition == 100.0
            assert u2.repair_count == 0
            states = await eq.list_states(1)
            assert any(st["unit_key"] == "blast_furnace#2" for st in states)
            assert any(st["unit_key"] == "steel_saw#1" for st in states)
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_per_unit_equipment_migration_preserves_legacy_rows(tmp_path):
    async def scenario():
        db = os.path.join(tmp_path, "legacy_equipment.db")
        engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
                await conn.execute(text("DROP TABLE equipment_states"))
                await conn.execute(text(
                    "CREATE TABLE equipment_states ("
                    "id INTEGER NOT NULL PRIMARY KEY, "
                    "controller_agent_id INTEGER NOT NULL, "
                    "resource_type VARCHAR(80) NOT NULL, "
                    "condition FLOAT, "
                    "status VARCHAR(20), "
                    "acquired_minute INTEGER, "
                    "last_used_minute INTEGER, "
                    "last_service_minute INTEGER, "
                    "use_count INTEGER, "
                    "failure_count INTEGER, "
                    "repair_count INTEGER, "
                    "extra_data JSON, "
                    "created_at DATETIME, "
                    "updated_at DATETIME, "
                    "CONSTRAINT uq_equipment_state_controller_resource "
                    "UNIQUE (controller_agent_id, resource_type))"
                ))
                await conn.execute(text(
                    "INSERT INTO equipment_states "
                    "(id, controller_agent_id, resource_type, condition, status, "
                    " acquired_minute, use_count, failure_count, repair_count, "
                    " extra_data, created_at, updated_at) VALUES "
                    "(1, 1, 'bloomery_furnace', 55.0, 'operational', 10, 3, 0, 1, "
                    " '{}', datetime('now'), datetime('now'))"
                ))
                assert not await has_column(conn, "equipment_states", "unit_index")
            first = await run_migrations(engine)
            assert 4 in first["applied"]
            async with engine.begin() as conn:
                assert await has_column(conn, "equipment_states", "unit_index")
                row = (await conn.execute(text(
                    "SELECT unit_index, condition, status, use_count, repair_count "
                    "FROM equipment_states WHERE id = 1"
                ))).one()
                assert tuple(row) == (1, 55.0, "operational", 3, 1)
                indexes = {
                    str(r[1]) for r in (await conn.execute(text(
                        "PRAGMA index_list(equipment_states)"
                    ))).all()
                }
                assert "uq_equipment_state_controller_resource_unit" in indexes
            second = await run_migrations(engine)
            assert second["applied"] == []
            assert 4 in second["skipped"]
        finally:
            await engine.dispose()
    run(scenario())
