"""Stage 24 tests: industrial machinery construction chains, air/oxygen
production and the closed BF-BOF steel route (including route preference)."""
import asyncio
import os

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models.models import (
    Agent, Base, Human, LedgerTransaction, ResourceDeposit,
)
from app.services.equipment_service import EquipmentService
from app.services.ledger_service import LedgerService
from app.services.production_service import ProductionService
from app.services.world_service import WorldService

ANNEX_REQ = {"blade_size_mm": "200x280x2", "handle_material": "ash",
             "handle_length_m": 1.2, "rivet": "5x50mm", "mass_kg": "1.6-2.0",
             "edge": "sharp", "coating": "linseed_oil"}
ANNEX_VER = [
    "blade_geometry_ok", "handle_dimensions_ok", "rivet_locked",
    "total_mass_ok", "mass_balance_ok",
]


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="stage24.db"):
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
        description=f"Stage 24 industrial stock: {resource}", sim_minute=360,
        meta={"test_stock": resource},
    )
    await s.commit()


def test_heavy_processes_validate_and_auto_route_selection(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "registry.db")
        try:
            svc = ProductionService(s)
            registry = svc.registry
            ids = {p.id for p in registry.all()}
            for pid in (
                "extract_air", "separate_air", "forge_steel_saw",
                "build_industrial_coke_oven", "build_industrial_lime_kiln",
                "build_blast_furnace", "build_bof_converter",
                "build_caster_rolling_mill", "build_press_shear",
                "build_heat_treatment_furnace", "build_oxygen_plant",
                "build_wood_lathe", "build_oil_press",
            ):
                assert pid in ids, pid
            validation = registry.validate_all()
            assert validation["valid"] is True
            for process in registry.all():
                if process.id in ("extract_air", "separate_air") or \
                        process.id.startswith("build_"):
                    assert process.mass_balance_ok(), process.id
                    assert process.sources and process.controls and process.limits
                    assert process.constraints
            sep = registry.get("separate_air")
            inputs = sum(f.mass_kg for f in sep.inputs)
            outputs = sum(f.mass_kg for f in sep.outputs)
            assert abs(inputs - outputs) < 1e-9
            assert any(f.resource == "oxygen" and f.amount > 0 for f in sep.outputs)
            assert any("oxygen_plant" == s.slot for s in sep.equipment)

            # Default bootstrap choice vs explicit industrial route choice.
            default_blade = await svc.plan_goal(
                1, "shovel_blade", 1, "piece",
                {"blade_size_mm": "200x280x2"}, ["blade_ok"],
                title="Default blade route",
            )
            industrial_blade = await svc.plan_goal(
                1, "shovel_blade", 1, "piece",
                {"blade_size_mm": "200x280x2", "route": "industrial"},
                ["blade_ok"], title="Industrial blade route",
            )
            assert default_blade["report"]["feasible"] is True
            assert industrial_blade["report"]["feasible"] is True
            assert "forge_heat_treat_blade" in default_blade["report"]["closure_processes"]
            assert "cut_form_blade_industrial" not in default_blade["report"]["closure_processes"]
            industrial_procs = set(industrial_blade["report"]["closure_processes"])
            assert "cut_form_blade_industrial" in industrial_procs
            assert "forge_heat_treat_blade" not in industrial_procs
            assert "build_press_shear" in industrial_procs
            assert "build_heat_treatment_furnace" in industrial_procs
            assert "build_caster_rolling_mill" in industrial_procs
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_industrial_route_planning_from_scratch_is_closed(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "industrial_plan.db")
        try:
            svc = ProductionService(s)
            for resource, unit, requirements, verification in (
                ("coke", "kg", {"grade": "metallurgical"}, ["fixed_carbon_ok"]),
                ("quicklime", "kg", {"purity": "flux"}, ["lime_ok"]),
                ("oxygen", "kg", {"purity": "industrial"}, ["o2_ok"]),
                ("pig_iron", "kg", {"grade": "steelmaking"}, ["pig_ok"]),
                ("crude_steel", "kg", {"grade": "plain_carbon"}, ["steel_ok"]),
                ("steel_sheet", "kg", {"thickness_mm": 2.0}, ["sheet_ok"]),
            ):
                goal = await svc.plan_goal(
                    1, resource, 1, unit, requirements, verification,
                    title=f"Plan {resource}",
                )
                report = goal["report"]
                assert goal["status"] == "planned", resource
                assert report["feasible"] is True, (resource, report["blockers"])
                assert report["design_complete"] is True
                assert report["blockers"] == [], resource
                assert report["checks"]["equipment_operational"]["ok"] is True
                procs = set(report["closure_processes"])
                if resource in ("pig_iron", "crude_steel", "steel_sheet"):
                    assert "build_blast_furnace" in procs
                    assert "build_industrial_coke_oven" in procs
                    assert "smelt_blast_furnace" in procs
                if resource in ("crude_steel", "steel_sheet"):
                    assert "separate_air" in procs
                    assert "build_oxygen_plant" in procs
                    assert "build_bof_converter" in procs
                    assert "build_industrial_lime_kiln" in procs
                if resource == "steel_sheet":
                    assert "build_caster_rolling_mill" in procs
                    assert "cast_roll_steel_sheet" in procs
                if resource == "oxygen":
                    assert "extract_air" in procs

            req = {**ANNEX_REQ, "route": "industrial"}
            shovel = await svc.plan_goal(
                1, "shovel", 1, "piece", req, ANNEX_VER,
                title="Industrial shovel from scratch",
            )
            report = shovel["report"]
            assert shovel["status"] == "planned"
            assert report["feasible"] is True, report["blockers"]
            procs = set(report["closure_processes"])
            for pid in (
                "build_industrial_coke_oven", "build_industrial_lime_kiln",
                "build_blast_furnace", "build_bof_converter",
                "build_caster_rolling_mill", "build_oxygen_plant",
                "build_press_shear", "build_heat_treatment_furnace",
                "build_industrial_forge_furnace", "build_rivet_hammer",
                "build_wood_lathe", "build_oil_press",
                "separate_air", "refine_bof", "cast_roll_steel_sheet",
                "cut_form_blade_industrial", "forge_steel_saw",
            ):
                assert pid in procs, pid
            assert "forge_heat_treat_blade" not in procs
            assert "assemble_stone_axe" not in procs
            assert len(shovel["operations"]) >= 85
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_industrial_steel_sheet_execution_through_ledger(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "industrial_execute.db")
        try:
            human = humans[0]
            for resource, qty in (
                ("clay", 900.0), ("cobble", 1100.0), ("iron", 300.0),
                ("limestone", 50.0), ("coal", 5.0), ("timber", 1.5),
            ):
                await _deliver(s, human, resource, qty)
            ledger = LedgerService(s)
            svc = ProductionService(s)
            genesis_before = (await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "genesis")
            )).scalar_one()

            goal = await svc.plan_goal(
                1, "steel_sheet", 1, "kg", {"thickness_mm": 2.0},
                ["thickness_ok"], title="Industrial steel sheet execution",
            )
            assert goal["report"]["feasible"] is True, goal["report"]["blockers"]
            scheduled = await svc.schedule_goal(goal["id"])
            scheduled_end = scheduled["result"]["scheduled_end_minute"]
            proc = await svc.process_due_operations(scheduled_end, commit=True)
            assert proc["goals_verified"] == [goal["id"]]
            assert proc["goals_failed"] == []
            assert proc["pending_operations"] == 0

            final = await svc.get_goal(goal["id"])
            assert final["status"] == "verified"
            assert final["report"]["product_verified"] is True
            assert final["result"]["produced_quantity"] == 1.0
            assert all(op["status"] == "done" for op in final["operations"])
            executed_processes = {
                op["process_id"] for op in final["operations"]
            }
            for pid in (
                "separate_air", "extract_air", "coke_from_coal",
                "calcine_lime", "smelt_blast_furnace", "refine_bof",
                "cast_roll_steel_sheet", "build_blast_furnace",
                "build_bof_converter", "build_caster_rolling_mill",
                "build_oxygen_plant",
            ):
                assert pid in executed_processes, pid

            stocks = await svc._stock_map([h.id for h in humans])
            assert abs(stocks.get("steel_sheet", 0.0) - 1.0) < 1e-5
            for equipment in (
                "industrial_coke_oven", "industrial_lime_kiln",
                "blast_furnace", "bof_converter",
                "caster_rolling_mill", "industrial_oxygen_plant",
            ):
                assert abs(stocks.get(equipment, 0.0) - 1.0) < 1e-6, equipment
            # Stage 25: each built industrial machine is a tracked physical unit
            # and has wear recorded from its production uses.
            states = await EquipmentService(s).list_states(1)
            by_resource = {
                st["resource_type"]: st for st in states
                if st["resource_type"] in (
                    "industrial_coke_oven", "industrial_lime_kiln",
                    "blast_furnace", "bof_converter",
                    "caster_rolling_mill", "industrial_oxygen_plant",
                )
            }
            assert set(by_resource) == {
                "industrial_coke_oven", "industrial_lime_kiln",
                "blast_furnace", "bof_converter",
                "caster_rolling_mill", "industrial_oxygen_plant",
            }
            for resource, st in by_resource.items():
                assert st["unit_index"] == 1, resource
                assert st["status"] == "operational", resource
                assert st["use_count"] >= 1, resource
                assert st["condition"] < 100.0, resource
                assert st["failure_count"] == 0, resource
            # Air-separation byproducts remain tracked in inventory.
            assert stocks.get("nitrogen", 0.0) > 0
            assert stocks.get("argon", 0.0) > 0
            assert stocks.get("air_separation_exhaust", 0.0) > 0

            audit = await ledger.audit()
            assert audit["balanced"] is True
            assert audit["unproven_production"] == []
            assert audit["negative_accounts"] == []
            assert audit["production_transactions"] > 0
            genesis_after = (await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "genesis")
            )).scalar_one()
            assert genesis_after == genesis_before
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())
