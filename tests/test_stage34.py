"""Stage 34 tests: natural cobble hammer/anvil tracking, load/terrain cart
wear, reliability calibration diagnostics and terrain multipliers."""
import asyncio
import os

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.routes import world_equipment_reliability, world_terrain
from app.core.parameters import PARAMETERS, by_group, get as param
from app.core.process_registry import default_registry
from app.models.models import (
    Agent, Base, EquipmentState, EventLog, Human, LedgerTransaction,
    ResourceDeposit,
)
from app.services.equipment_service import (
    EquipmentService, TRACKED_EQUIPMENT, equipment_wear_points,
    load_stress_factor, repair_recipe, resolve_tracked_resource,
)
from app.services.ledger_service import LedgerService
from app.services.production_service import ProductionService
from app.services.terrain_service import (
    region_terrain_factor, route_terrain_avg, terrain_class,
)
from app.services.world_service import WorldService


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="stage34.db"):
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


async def _deliver(s, human, resource, qty):
    ledger = LedgerService(s)
    dep = (await s.execute(
        select(ResourceDeposit).where(ResourceDeposit.resource_type == resource)
        .order_by(ResourceDeposit.id).limit(1)
    )).scalar_one()
    src = await ledger.find_account("deposit", dep.id, resource)
    dst = await ledger.get_or_create_account("human", human.id, resource, dep.unit)
    await ledger.transfer(
        src.id, dst.id, qty, kind="extraction",
        description=f"Stage 34 stock: {resource}", sim_minute=360,
        meta={"test_stock": resource},
    )
    await s.commit()


async def _genesis_count(s):
    return int((await s.execute(
        select(func.count(LedgerTransaction.id)).where(
            LedgerTransaction.kind == "genesis"
        )
    )).scalar_one())


def test_stage34_parameters_terrain_and_natural_tool_recipes(tmp_path):
    assert len(PARAMETERS) == 507
    groups = by_group()
    assert len(groups["equipment"]) == 4
    assert len(groups["logistics"]) == 25  # 3 base + 8 terrain + 9 pack/wage/fee + 5 insurance/spoilage
    assert "cobble_hammer" in TRACKED_EQUIPMENT
    assert "stone_anvil" in TRACKED_EQUIPMENT
    assert len(TRACKED_EQUIPMENT) == 23
    assert equipment_wear_points("cobble_hammer") == 2.5
    assert equipment_wear_points("stone_anvil") == 1.0
    hammer_recipe = repair_recipe("cobble_hammer")
    anvil_recipe = repair_recipe("stone_anvil")
    assert hammer_recipe is not None and anvil_recipe is not None
    assert {(i["resource"], i["amount"], i["unit"])
            for i in hammer_recipe["inputs"]} == {("cobble", 0.75, "kg")}
    assert {(i["resource"], i["amount"], i["unit"])
            for i in anvil_recipe["inputs"]} == {("cobble", 2.0, "kg")}
    assert hammer_recipe["wear_points_per_use"] == 2.5
    assert anvil_recipe["wear_points_per_use"] == 1.0
    for key in (
        "production.cobble_hammer_wear_points_per_use",
        "production.stone_anvil_wear_points_per_use",
        "production.repair_cobble_hammer_cobble_kg",
        "production.repair_stone_anvil_cobble_kg",
        "logistics.terrain_factor_highland",
        "logistics.terrain_factor_riverine",
        "equipment.cart_empty_wear_fraction",
        "equipment.calibration_min_uses",
    ):
        assert key in PARAMETERS
        assert PARAMETERS[key].source and PARAMETERS[key].description
    assert resolve_tracked_resource("cobble", "knap_obsidian_blade") == "cobble_hammer"
    assert resolve_tracked_resource("cobble", "forge_rivet") == "stone_anvil"
    assert resolve_tracked_resource("hand_cart") == "hand_cart"
    assert float(param("logistics.terrain_factor_highland")) > float(
        param("logistics.terrain_factor_grassland")
    )

    async def scenario():
        engine, s, humans = await _setup(tmp_path, "terrain.db")
        try:
            from app.models.models import Region
            regions = list((await s.execute(select(Region).order_by(Region.id))).scalars().all())
            by_code = {r.code: r for r in regions}
            assert terrain_class(by_code["ethiopian_highlands"]) == "highland"
            assert terrain_class(by_code["afar"]) == "arid"
            assert terrain_class(by_code["congo_basin"]) == "forest"
            assert terrain_class(by_code["omo_kibish"]) in ("grassland", "riverine")
            assert region_terrain_factor(by_code["ethiopian_highlands"]) == 1.45
            assert region_terrain_factor(by_code["siberia"]) == 1.25
            assert route_terrain_avg([
                by_code["ethiopian_highlands"], by_code["omo_kibish"]
            ]) == round((1.45 + region_terrain_factor(by_code["omo_kibish"])) / 2, 6)
            api = await world_terrain(session=s)
            assert len(api["regions"]) == 18
            assert all(r["terrain_class"] and r["terrain_factor"] >= 1.0 for r in api["regions"])
            from app.main import app
            paths = app.openapi()["paths"]
            assert "/api/world/terrain" in paths
            assert "/api/world/equipment/reliability" in paths
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())


def test_natural_cobble_tools_wear_break_and_repair_through_planner(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "natural.db")
        try:
            human = humans[0]
            await _deliver(s, human, "iron", 10.0)
            await _deliver(s, human, "cobble", 12.0)
            eq = EquipmentService(s)
            svc = ProductionService(s)
            genesis_before = await _genesis_count(s)

            # Anvil tracking: forging work wears a natural stone anvil.
            anvil_use = await eq.apply_use(
                1, "cobble", 500, process_id="forge_rivet",
            )
            assert anvil_use["resource_type"] == "stone_anvil"
            assert anvil_use["source_resource"] == "cobble"
            assert anvil_use["base_wear"] == 1.0
            assert anvil_use["condition_before"] == 100.0
            assert anvil_use["condition_after"] == 99.0
            assert len(await eq.list_units(1, "stone_anvil")) == 1

            # Real beneficiation production uses the natural cobble hammer.
            deposit = (await s.execute(
                select(ResourceDeposit).where(ResourceDeposit.name == "Omo River fish stock")
            )).scalar_one_or_none()
            assert deposit is not None  # seed sanity
            goal = await svc.plan_goal(
                1, "iron_concentrate", 0.5, "kg",
                {"feed": "crushed_ore"}, ["mass_balance_ok"],
                title="Beneficiate ore with cobble hammer",
            )
            assert goal["report"]["feasible"] is True, goal["report"]["blockers"]
            sched = await svc.schedule_goal(goal["id"])
            done = await svc.process_due_operations(
                sched["result"]["scheduled_end_minute"], commit=True
            )
            assert done["goals_verified"] == [goal["id"]], done
            hammer = await eq.get_state(1, "cobble_hammer", 1)
            assert hammer is not None
            assert hammer.status == "operational"
            assert hammer.use_count == 1
            assert abs(float(hammer.condition) - 97.5) < 1e-6
            # Raw cobble stock was not consumed by using the reusable tool.
            balances = await LedgerService(s).account_balances("human", human.id)
            assert balances["cobble"]["balance"] == 12.0

            # Break the hammer near the critical level and verify that the next
            # production plan includes an explicit ledgered repair task.
            hammer.condition = 21.0
            hammer.status = "operational"
            await s.commit()
            broken = await eq.apply_use(
                1, "cobble", 520, process_id="beneficiate_iron_ore",
            )
            assert broken["resource_type"] == "cobble_hammer"
            assert broken["broken"] is True
            assert abs(broken["condition_after"] - 18.5) < 1e-6
            await s.commit()
            cond = (await eq.load_conditions(1))["cobble_hammer"]
            assert cond["status"] == "broken"
            assert cond["needs_repair"] is True

            enough_iron = (await LedgerService(s).account_balances(
                "human", human.id
            ))["iron"]["balance"]
            assert enough_iron >= 1.0
            repair_goal = await svc.plan_goal(
                1, "iron_concentrate", 2.0, "kg",
                {"feed": "crushed_ore"}, ["mass_balance_ok"],
                title="Beneficiate with broken hammer",
            )
            assert repair_goal["report"]["feasible"] is True, repair_goal["report"]["blockers"]
            assert "repair:cobble_hammer" in repair_goal["report"]["closure_node_keys"]
            repair_op = next(
                op for op in repair_goal["operations"]
                if op["action"] == "maintain_tool"
            )
            assert repair_op["parameters"]["tool_ref"] == "cobble_hammer"
            assert repair_op["parameters"]["inputs"][0]["resource"] == "cobble"
            assert repair_op["parameters"]["inputs"][0]["amount"] == 0.75
            rsched = await svc.schedule_goal(repair_goal["id"])
            rdone = await svc.process_due_operations(
                rsched["result"]["scheduled_end_minute"], commit=True
            )
            assert rdone["goals_verified"] == [repair_goal["id"]], rdone
            final_hammer = await eq.get_state(1, "cobble_hammer", 1)
            assert final_hammer.status == "operational"
            assert final_hammer.repair_count == 1
            assert abs(float(final_hammer.condition) - 97.5) < 1e-6
            assert final_hammer.use_count == 3
            maint_txs = [
                tx for tx in (await s.execute(
                    select(LedgerTransaction).where(
                        LedgerTransaction.kind == "consumption"
                    )
                )).scalars().all()
                if (tx.meta or {}).get("maintenance") is True
            ]
            assert maint_txs
            assert maint_txs[0].meta["tool_ref"] == "cobble_hammer"
            assert maint_txs[0].meta["input_resource"] == "cobble"
            total_cobble = (await LedgerService(s).account_balances(
                "human", human.id
            ))["cobble"]["balance"]
            assert abs(total_cobble - (12.0 - 0.75)) < 1e-6
            logs = list((await s.execute(
                select(EventLog).where(EventLog.event_type == "equipment_repaired")
            )).scalars().all())
            assert any(
                (row.payload or {}).get("resource_type") == "cobble_hammer"
                for row in logs
            )
            assert await _genesis_count(s) == genesis_before
            audit = await LedgerService(s).audit()
            assert audit["balanced"] is True
            assert audit["unproven_production"] == []
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())


def test_reliability_report_calibration_and_api(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "reliability.db")
        try:
            eq = EquipmentService(s)
            rec = await eq.record_produced(1, "stone_axe", 100)
            assert rec["unit_index"] == 1
            state = await eq.get_state(1, "stone_axe", 1)

            # Three full wear/break cycles: 8 uses then failure, repeated twice,
            # then 4 uses + failure = 21 uses and 3 failures.
            for cycle in range(3):
                if cycle:
                    await eq.complete_repair(1, "stone_axe", 200 + cycle)
                    state = await eq.get_state(1, "stone_axe", 1)
                    state.condition = 100.0
                    state.status = "operational"
                    await s.flush()
                uses_before_failure = 8 if cycle < 2 else 5
                for idx in range(uses_before_failure - 1):
                    await eq.apply_use(
                        1, "stone_axe", 300 + cycle * 20 + idx,
                        process_id="saw_ash_blank",
                    )
                state = await eq.get_state(1, "stone_axe", 1)
                # Place right above the critical threshold and let this use
                # fail the unit (3.0 wear from e.g. 22 -> 19).
                if cycle < 2:
                    state.condition = 21.0
                else:
                    state.condition = 22.0
                state.status = "operational"
                await s.flush()
                result = await eq.apply_use(
                    1, "stone_axe", 400 + cycle, process_id="saw_ash_blank",
                )
                assert result["broken"] is True
            state = await eq.get_state(1, "stone_axe", 1)
            assert state.use_count == 21
            assert state.failure_count == 3
            report = await eq.reliability_report(1)
            ref = report["reference"]["stone_axe"]
            assert ref["wear_points_per_use"] == 3.0
            assert abs(ref["reference_uses_to_critical"] - (80.0 / 3.0)) < 1e-3
            obs = report["observed"]["stone_axe"]
            assert obs["uses"] == 21
            assert obs["failures"] == 3
            assert obs["repairs"] == 2
            assert obs["failures_per_100_uses"] == round(100.0 * 3 / 21, 4)
            assert obs["mean_stress_factor"] == 1.0
            assert abs(obs["observed_normalized_wear_per_use"] - 3.0) < 1e-4
            assert abs(obs["calibration_ratio"] - 1.0) < 1e-4
            assert obs["calibration_status"] == "consistent_with_reference"
            assert report["status_counts"]["consistent_with_reference"] == 1
            # Insufficient data is reported explicitly, not fabricated.
            await eq.record_produced(1, "steel_saw", 500)
            await eq.apply_use(1, "steel_saw", 510, process_id="saw_ash_blank")
            report2 = await eq.reliability_report(1)
            saw = report2["observed"]["steel_saw"]
            assert saw["uses"] == 1 and saw["failures"] == 0
            assert saw["calibration_status"] == "insufficient_data"
            api = await world_equipment_reliability(
                controller_agent_id=1, session=s
            )
            assert api["reference"]["cobble_hammer"]["wear_points_per_use"] == 2.5
            assert api["observed"]["stone_axe"]["calibration_status"] == "consistent_with_reference"
            await s.commit()
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())


def test_cart_wear_depends_on_load_and_route_terrain(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "cart_load.db")
        try:
            eq = EquipmentService(s)
            empty_frac = float(param("equipment.cart_empty_wear_fraction"))
            assert empty_frac == 0.45
            half_stress, half_ratio = load_stress_factor(50.0, 100.0)
            assert half_ratio == 0.5
            assert abs(half_stress - (empty_frac + (1.0 - empty_frac) * 0.5)) < 1e-9
            full_stress, full_ratio = load_stress_factor(100.0, 100.0)
            assert full_ratio == 1.0 and full_stress == 1.0
            empty_stress, zero_ratio = load_stress_factor(0.0, 100.0)
            assert zero_ratio == 0.0 and empty_stress == empty_frac

            await eq.record_produced(1, "hand_cart", 100)
            await eq.record_produced(1, "hand_cart", 110)
            # Half-loaded trip on nominal terrain (load ratio 0.5, terrain 1.0).
            half = await eq.apply_use(
                1, "hand_cart", 200, process_id="transport_material",
                unit_index=1, load_mass_kg=50.0, capacity_kg=100.0,
                terrain_factor=1.0,
            )
            assert half["base_wear"] == 2.0
            assert half["load_ratio"] == 0.5
            assert abs(half["wear"] - round(2.0 * half_stress, 3)) < 1e-6
            assert abs(half["condition_after"] - (100.0 - round(2.0 * half_stress, 3))) < 1e-5
            # Full-loaded trip on highland terrain (1.45x multiplier).
            rough = await eq.apply_use(
                1, "hand_cart", 210, process_id="transport_material",
                unit_index=2, load_mass_kg=100.0, capacity_kg=100.0,
                terrain_factor=1.45,
            )
            assert abs(rough["stress_factor"] - 1.45) < 1e-9
            assert abs(rough["wear"] - 2.9) < 1e-6
            assert abs(rough["condition_after"] - 97.1) < 1e-6
            # Same full load on nominal terrain wears less than on highland.
            await eq.record_produced(1, "hand_cart", 120)
            flat = await eq.apply_use(
                1, "hand_cart", 220, process_id="transport_material",
                unit_index=3, load_mass_kg=100.0, capacity_kg=100.0,
                terrain_factor=1.0,
            )
            assert abs(flat["wear"] - 2.0) < 1e-6
            assert flat["wear"] < rough["wear"]
            report = await eq.reliability_report(1)
            cart_obs = report["observed"]["hand_cart"]
            assert cart_obs["load_trips"] == 3
            assert abs(cart_obs["mean_load_mass_kg"] - round(250.0 / 3.0, 3)) < 1e-3
            assert abs(cart_obs["mean_terrain_factor"] - round((1.0 + 1.45 + 1.0) / 3.0, 6)) < 1e-3
            assert abs(cart_obs["calibration_ratio"] - 1.0) < 1e-4
            await s.commit()
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())
