"""Stage 28 tests: android removal/migration, natural stone-axe and hand-cart
per-unit wear, and batched multi-unit repair."""
import asyncio
import os

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.parameters import (
    PARAMETERS, by_group, get as param,
)
from app.core.process_registry import default_registry
from app.core.migrator import run_migrations
from app.models.models import (
    Account, Agent, Base, EquipmentState, EventLog, Human, LedgerTransaction,
    ResourceDeposit, WorldEvent,
)
from app.services.equipment_service import (
    EquipmentService, TRACKED_EQUIPMENT, equipment_wear_points, repair_recipe,
)
from app.services.ledger_service import LedgerService
from app.services.production_service import ProductionService
from app.services.scenario_service import SCENARIO_DEFAULTS, SCENARIO_PRESETS
from app.services.world_service import WorldService


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="stage28.db"):
    db = os.path.join(tmp_path, name)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    s = Session()
    s.add(Agent(id=1, name="Controller One", topic="Anthropology",
                knowledge="k", memory=[]))
    await s.commit()
    await WorldService(s).seed_world()
    humans = list((await s.execute(select(Human).order_by(Human.id))).scalars().all())
    return engine, s, humans


async def _genesis_count(s: AsyncSession) -> int:
    return int((await s.execute(
        select(func.count(LedgerTransaction.id))
        .where(LedgerTransaction.kind == "genesis")
    )).scalar_one())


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
        description=f"Stage 28 stock: {resource}", sim_minute=360,
        meta={"test_stock": resource},
    )
    await s.commit()


async def _consume_available(s: AsyncSession, resource: str, qty: float) -> None:
    ledger = LedgerService(s)
    accounts = list((await s.execute(
        select(Account).where(
            Account.owner_type.in_(("human", "warehouse")),
            Account.resource_type == resource,
            Account.balance > 1e-9,
        ).order_by(Account.id)
    )).scalars().all())
    remaining = float(qty)
    for acc in accounts:
        if remaining <= 1e-9:
            break
        take = min(remaining, float(acc.balance or 0.0))
        await ledger.consume(
            acc.id, take, description=f"Stage 28 test consumption of {resource}",
            sim_minute=690,
        )
        remaining -= take
    assert remaining <= 1e-9, f"could not consume {qty} {resource}"
    await s.commit()


def test_android_feature_removed_and_migration_drops_legacy_table(tmp_path):
    import app.models.models as models
    from app.main import app

    assert not hasattr(models, "Android")
    assert "androids" not in Base.metadata.tables
    assert not any(key.startswith("android.") for key in PARAMETERS)
    assert "android" not in by_group()
    assert not any(key.startswith("androids.") for key in SCENARIO_DEFAULTS)
    assert "androids" not in SCENARIO_PRESETS
    assert "/api/world/androids" not in app.openapi()["paths"]

    async def scenario():
        db = os.path.join(tmp_path, "legacy_android.db")
        engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
                await conn.execute(text(
                    "CREATE TABLE androids ("
                    "id INTEGER PRIMARY KEY, name VARCHAR(100) NOT NULL, "
                    "controller_agent_id INTEGER, energy FLOAT)"
                ))
                await conn.execute(text(
                    "INSERT INTO androids (id, name, controller_agent_id, energy) "
                    "VALUES (1, 'legacy-android', 1, 50.0)"
                ))
            first = await run_migrations(engine)
            assert 5 in first["applied"]
            assert first["current"] >= 5
            async with engine.begin() as conn:
                exists = (await conn.execute(text(
                    "SELECT name FROM sqlite_master "
                    "WHERE type='table' AND name='androids'"
                ))).scalar_one_or_none()
                assert exists is None
                history = (await conn.execute(text(
                    "SELECT version, name FROM schema_migrations ORDER BY version"
                ))).all()
                assert (5, "drop_androids") in [(int(r[0]), str(r[1])) for r in history]
            second = await run_migrations(engine)
            assert second["applied"] == []
            assert 5 in second["skipped"]
        finally:
            await engine.dispose()
    run(scenario())


def test_stone_axe_is_tracked_worn_and_repaired_through_planner(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "stone_axe.db")
        try:
            svc = ProductionService(s)
            eq = EquipmentService(s)
            ledger = LedgerService(s)
            human = humans[0]
            genesis_before = await _genesis_count(s)

            req = {
                "handle_length_m": 0.45, "handle_tolerance_m": 0.02,
                "edge": "sharp", "binding": "secure",
            }
            ver = ["edge_sharp", "binding_secure",
                   "handle_length_within_tolerance", "mass_balance_ok"]
            assert "stone_axe" in TRACKED_EQUIPMENT
            assert equipment_wear_points("stone_axe") == 3.0
            recipe = repair_recipe("stone_axe")
            assert recipe is not None
            assert {(i["resource"], i["unit"], i["amount"]) for i in recipe["inputs"]} == {
                ("cobble", "kg", 0.5), ("cordage", "m", 0.25),
            }

            build = await svc.plan_goal(
                1, "stone_axe", 1, "piece", req, ver,
                title="Hafted obsidian axe",
            )
            assert build["report"]["feasible"] is True, build["report"]["blockers"]
            sched = await svc.schedule_goal(build["id"])
            done = await svc.process_due_operations(
                sched["result"]["scheduled_end_minute"], commit=True
            )
            assert done["goals_verified"] == [build["id"]]
            units = await eq.list_units(1, "stone_axe")
            assert len(units) == 1
            assert units[0]["unit_index"] == 1
            assert units[0]["condition"] == 100.0
            assert units[0]["status"] == "operational"
            assert units[0]["use_count"] == 0

            # Set the edge close to failure, then wear it through one real
            # woodworking/tool use; 3.0 points takes 21 -> 18 and breaks it.
            state = await eq.get_state(1, "stone_axe", 1)
            state.condition = 21.0
            state.status = "operational"
            await s.commit()
            broken = await eq.apply_use(
                1, "stone_axe", 500, process_id="saw_ash_blank", unit_index=1
            )
            assert broken["broken"] is True
            assert broken["unit_index"] == 1
            assert broken["condition_before"] == 21.0
            assert broken["condition_after"] == 18.0
            assert broken["wear"] == 3.0
            await s.commit()
            conditions = await eq.load_conditions(1)
            assert conditions["stone_axe"]["status"] == "broken"
            assert conditions["stone_axe"]["needs_repair"] is True
            assert conditions["stone_axe"]["repair_unit_indices"] == [1]
            broken_logs = list((await s.execute(
                select(EventLog).where(EventLog.event_type == "equipment_broken")
            )).scalars().all())
            assert any(
                (row.payload or {}).get("resource_type") == "stone_axe"
                and (row.payload or {}).get("unit_index") == 1
                for row in broken_logs
            )

            # The next woodworking goal sees the broken axe, adds an explicit
            # repair:stone_axe task (cobble + cordage through the ledger), then
            # uses the repaired axe and wears it again.
            for resource, qty in (
                ("ash_timber", 20.0), ("cobble", 5.0), ("plant_fiber", 2.0),
            ):
                await _deliver(s, human, resource, qty)
            cut = await svc.plan_goal(
                1, "green_ash_blank", 1, "kg", {"blank": "green_ash"},
                ["mass_balance_ok", "saw_waste_recorded"],
                title="Saw green ash blank with repaired stone axe",
            )
            assert cut["report"]["feasible"] is True, cut["report"]["blockers"]
            assert "repair:stone_axe" in cut["report"]["closure_node_keys"]
            repair_node = next(
                n for n in cut["nodes"] if n["key"] == "repair:stone_axe"
            )
            assert repair_node["specification"]["unit_index"] == 1
            assert repair_node["specification"]["unit_indices"] == [1]
            assert repair_node["specification"]["unit_count"] == 1
            repair_op = next(
                op for op in cut["operations"] if op["action"] == "maintain_tool"
            )
            inputs_by_resource = {
                item["resource"]: item
                for item in repair_op["parameters"]["inputs"]
            }
            assert inputs_by_resource["cobble"]["amount"] == 0.5
            assert inputs_by_resource["cobble"]["unit"] == "kg"
            assert inputs_by_resource["cordage"]["amount"] == 0.25
            assert inputs_by_resource["cordage"]["unit"] == "m"
            assert repair_op["parameters"]["unit_indices"] == [1]
            assert repair_op["parameters"]["elapsed_minutes"] == 1.5 * 60.0

            cut_sched = await svc.schedule_goal(cut["id"])
            cut_done = await svc.process_due_operations(
                cut_sched["result"]["scheduled_end_minute"], commit=True
            )
            assert cut_done["goals_verified"] == [cut["id"]]
            assert cut_done["goals_failed"] == []
            final = await eq.get_state(1, "stone_axe", 1)
            assert final.status == "operational"
            assert abs(float(final.condition) - 97.0) < 1e-6  # repaired 100, then used
            assert final.repair_count == 1
            assert final.use_count == 2
            assert final.failure_count == 1
            assert len(await eq.list_units(1, "stone_axe")) == 1
            stocks = await svc._stock_map([h.id for h in humans])
            assert stocks.get("green_ash_blank", 0.0) > 0
            maint_txs = list((await s.execute(
                select(LedgerTransaction).where(
                    LedgerTransaction.kind == "consumption"
                )
            )).scalars().all())
            maint_txs = [
                tx for tx in maint_txs
                if (tx.meta or {}).get("maintenance") is True
                and (tx.meta or {}).get("tool_ref") == "stone_axe"
            ]
            assert any((tx.meta or {}).get("input_resource") == "cobble" for tx in maint_txs)
            assert any((tx.meta or {}).get("input_resource") == "cordage" for tx in maint_txs)
            audit = await ledger.audit()
            assert audit["balanced"] is True
            assert audit["unproven_production"] == []
            assert audit["negative_accounts"] == []
            assert await _genesis_count(s) == genesis_before
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_hand_cart_is_tracked_worn_and_repaired_for_logistics(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "hand_cart.db")
        try:
            svc = ProductionService(s)
            eq = EquipmentService(s)
            ledger = LedgerService(s)
            human = humans[0]
            for resource, qty in (
                ("clay", 500.0), ("cobble", 300.0), ("iron", 20.0),
                ("limestone", 10.0), ("timber", 0.5),
            ):
                await _deliver(s, human, resource, qty)
            genesis_before = await _genesis_count(s)
            assert "hand_cart" in TRACKED_EQUIPMENT
            assert equipment_wear_points("hand_cart") == 2.0
            recipe = repair_recipe("hand_cart")
            assert recipe is not None
            assert {(i["resource"], i["unit"], i["amount"]) for i in recipe["inputs"]} == {
                ("timber", "m3", 0.005), ("bloom_iron", "kg", 0.35),
            }

            build = await svc.plan_goal(
                1, "hand_cart", 1.0, "piece", {"type": "two_wheel_cart"},
                ["cart_rolls_under_load"], title="Build hand cart",
            )
            assert build["report"]["feasible"] is True, build["report"]["blockers"]
            build_sched = await svc.schedule_goal(build["id"])
            build_done = await svc.process_due_operations(
                build_sched["result"]["scheduled_end_minute"], commit=True
            )
            assert build_done["goals_verified"] == [build["id"]]
            cart_units = await eq.list_units(1, "hand_cart")
            assert len(cart_units) == 1
            assert cart_units[0]["unit_index"] == 1
            assert cart_units[0]["condition"] == 100.0

            # First 100 kg trip uses hand_cart #1 (100 -> 98).
            trip1 = await svc.plan_goal(
                1, "coal", 100.0, "kg", {"grade": "raw"}, ["coal_quality_ok"],
                title="Coal trip with cart #1",
            )
            assert trip1["report"]["feasible"] is True, trip1["report"]["blockers"]
            op1 = next(op for op in trip1["operations"]
                       if op["action"] == "transport_material")
            assert op1["parameters"]["vehicle_resource"] == "hand_cart"
            from app.services.equipment_service import load_stress_factor
            expected_stress = (
                load_stress_factor(
                    op1["parameters"]["load_mass_kg"],
                    op1["parameters"]["capacity_kg"],
                )[0] * op1["parameters"]["terrain_factor"]
            )
            expected_trip_wear = round(2.0 * expected_stress, 6)
            trip1_sched = await svc.schedule_goal(trip1["id"])
            trip1_done = await svc.process_due_operations(
                trip1_sched["result"]["scheduled_end_minute"], commit=True
            )
            assert trip1_done["goals_verified"] == [trip1["id"]]
            state = await eq.get_state(1, "hand_cart", 1)
            assert state.status == "operational"
            assert abs(float(state.condition) - (100.0 - expected_trip_wear)) < 1e-5
            assert state.use_count == 1
            # Consume the delivered coal so the next 100 kg goal really has to
            # haul fresh coal from the distant deposit with the hand cart.
            await _consume_available(s, "coal", 100.0)

            # Break the cart near the critical threshold (21 -> 19).
            state.condition = 21.0
            state.status = "operational"
            await s.commit()
            broken = await eq.apply_use(
                1, "hand_cart", 700, process_id="transport_material",
                unit_index=1,
            )
            assert broken["broken"] is True
            assert broken["condition_after"] == 19.0
            await s.commit()

            # The next 100 kg trip must repair the cart first (ledgered timber
            # and bloom iron), then use it; both operations happen in one goal.
            trip2 = await svc.plan_goal(
                1, "coal", 100.0, "kg", {"grade": "raw"}, ["coal_quality_ok"],
                title="Coal trip after cart breakdown",
            )
            assert trip2["report"]["feasible"] is True, trip2["report"]["blockers"]
            assert "repair:hand_cart" in trip2["report"]["closure_node_keys"]
            repair_node = next(
                n for n in trip2["nodes"] if n["key"] == "repair:hand_cart"
            )
            assert repair_node["specification"]["unit_indices"] == [1]
            repair_op = next(
                op for op in trip2["operations"] if op["action"] == "maintain_tool"
            )
            repair_inputs = {
                item["resource"]: item for item in repair_op["parameters"]["inputs"]
            }
            assert repair_inputs["timber"]["amount"] == 0.005
            assert repair_inputs["bloom_iron"]["amount"] == 0.35
            transport_op = next(
                op for op in trip2["operations"]
                if op["action"] == "transport_material"
            )
            assert transport_op["parameters"]["vehicle_resource"] == "hand_cart"
            trip2_sched = await svc.schedule_goal(trip2["id"])
            trip2_done = await svc.process_due_operations(
                trip2_sched["result"]["scheduled_end_minute"], commit=True
            )
            assert trip2_done["goals_verified"] == [trip2["id"]]
            assert trip2_done["goals_failed"] == []
            final = await eq.get_state(1, "hand_cart", 1)
            assert final.status == "operational"
            assert abs(float(final.condition) - (100.0 - expected_trip_wear)) < 1e-5
            assert final.repair_count == 1
            assert final.use_count == 3
            assert final.failure_count == 1
            assert len(await eq.list_units(1, "hand_cart")) == 1
            maint_txs = [
                tx for tx in (await s.execute(
                    select(LedgerTransaction).where(
                        LedgerTransaction.kind == "consumption"
                    )
                )).scalars().all()
                if (tx.meta or {}).get("maintenance") is True
                and (tx.meta or {}).get("tool_ref") == "hand_cart"
            ]
            assert {tx.meta.get("input_resource") for tx in maint_txs} == {
                "timber", "bloom_iron",
            }
            assert all(tx.meta.get("equipment_unit_index") == 1 for tx in maint_txs)
            audit = await ledger.audit()
            assert audit["balanced"] is True
            assert audit["unproven_production"] == []
            assert audit["negative_accounts"] == []
            assert await _genesis_count(s) == genesis_before
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_batched_group_repair_restores_all_broken_units_in_one_task(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "group_repair.db")
        try:
            eq = EquipmentService(s)
            for minute in (100, 110, 120):
                rec = await eq.record_produced(1, "stone_axe", minute)
                assert rec["unit_index"] in (1, 2, 3)
            await s.commit()
            assert len(await eq.list_units(1, "stone_axe")) == 3

            # Break #1 and #3; #2 remains usable -> degraded, no repair needed.
            for idx in (1, 3):
                row = await eq.get_state(1, "stone_axe", idx)
                row.condition = 21.0
                row.status = "operational"
            await s.commit()
            u1 = await eq.apply_use(1, "stone_axe", 200, unit_index=1)
            u3 = await eq.apply_use(1, "stone_axe", 210, unit_index=3)
            assert u1["broken"] and u3["broken"]
            await s.commit()
            cond = (await eq.load_conditions(1))["stone_axe"]
            assert cond["status"] == "degraded"
            assert cond["needs_repair"] is False
            assert cond["repair_unit_index"] is None
            assert cond["repair_unit_indices"] == [1, 3]
            assert cond["units_broken"] == 2 and cond["units_operational"] == 1

            # Break #2 too -> all three unusable; one grouped repair task covers
            # all three units and returns a per-unit breakdown.
            row = await eq.get_state(1, "stone_axe", 2)
            row.condition = 15.0
            row.status = "broken"
            await s.commit()
            cond = (await eq.load_conditions(1))["stone_axe"]
            assert cond["status"] == "broken"
            assert cond["needs_repair"] is True
            assert cond["repair_unit_index"] == 1
            assert cond["repair_unit_indices"] == [1, 2, 3]

            repaired = await eq.complete_repair(
                1, "stone_axe", 300, actor_human_id=humans[0].id,
                goal_id=77, node_id=88,
                consumed_inputs=[{"resource": "cobble", "amount": 1.5, "unit": "kg"}],
                unit_indices=[1, 2, 3],
            )
            assert repaired["unit_indices"] == [1, 2, 3]
            assert repaired["unit_count"] == 3
            assert repaired["unit_index"] == 1
            assert repaired["repaired_units"] == [
                {"unit_index": 1, "condition_before": 18.0,
                 "condition_after": 100.0, "status": "operational",
                 "repair_count": 1},
                {"unit_index": 2, "condition_before": 15.0,
                 "condition_after": 100.0, "status": "operational",
                 "repair_count": 1},
                {"unit_index": 3, "condition_before": 18.0,
                 "condition_after": 100.0, "status": "operational",
                 "repair_count": 1},
            ]
            final_units = await eq.list_units(1, "stone_axe")
            assert len(final_units) == 3
            assert all(u["status"] == "operational" and u["condition"] == 100.0
                       for u in final_units)
            assert all(u["repair_count"] == 1 for u in final_units)
            cond_after = (await eq.load_conditions(1))["stone_axe"]
            assert cond_after["status"] == "operational"
            assert cond_after["needs_repair"] is False
            assert cond_after["repair_unit_indices"] == []
            repaired_logs = [
                row for row in (await s.execute(
                    select(EventLog).where(EventLog.event_type == "equipment_repaired")
                )).scalars().all()
                if (row.payload or {}).get("resource_type") == "stone_axe"
            ]
            assert len(repaired_logs) == 3
            assert all((row.payload or {}).get("group_unit_indices") == [1, 2, 3]
                       for row in repaired_logs)
            world_events = list((await s.execute(
                select(WorldEvent).where(WorldEvent.event_type == "equipment_repaired")
            )).scalars().all())
            assert len(world_events) == 3
            assert all((e.payload or {}).get("group_unit_indices") == [1, 2, 3]
                       for e in world_events)
            assert len(list((await s.execute(
                select(EquipmentState).where(EquipmentState.resource_type == "stone_axe")
            )).scalars().all())) == 3
            # Register/metadata checks
            assert default_registry().validate_all()["valid"] is True
            assert "production.repair_hand_cart_timber_m3" in PARAMETERS
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())
