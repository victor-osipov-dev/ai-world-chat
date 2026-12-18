"""Stage 19 tests: steel bayonet-shovel chain, bootstrap vs industrial routes,
elapsed-time vs labour-time operations, research and logistics gaps, execution.
"""
import asyncio
import os

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.process_registry import DEFAULT_REGISTRY
from app.core.processes_shovel import (
    BLADE_MASS, DRIED_BLANK_MASS, GREEN_BLANK_MASS, HANDLE_MASS, RIVET_MASS,
    SHOVEL_MASS,
)
from app.core.task_spec import TaskSpec
from app.core.atomic_actions import validate_operation
from app.models.models import (
    Agent, Base, Human, LedgerTransaction, ResourceDeposit,
)
from app.services.ledger_service import LedgerService
from app.services.production_service import ProductionError, ProductionService
from app.services.world_service import WorldService


def run(coro):
    return asyncio.run(coro)


REQUIREMENTS = {
    "blade_size_mm": "200x280x2",
    "handle_material": "ash",
    "handle_length_m": 1.2,
    "rivet": "5x50mm",
    "mass_kg": "1.6-2.0",
    "edge": "sharp",
    "coating": "linseed_oil",
}
VERIFICATION = [
    "blade_geometry_ok", "handle_dimensions_ok", "rivet_locked",
    "total_mass_ok", "mass_balance_ok",
]


async def _setup(tmp_path, name="shovel.db"):
    db = os.path.join(tmp_path, name)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    s = Session()
    s.add(Agent(id=1, name="Controller One", topic="Anthropology", knowledge="k", memory=[]))
    await s.commit()
    await WorldService(s).seed_world()
    return engine, s


async def _deliver_raw_materials(s: AsyncSession, human: Human) -> None:
    ledger = LedgerService(s)
    for resource, qty in (
        ("iron", 30.0), ("limestone", 10.0), ("ash_timber", 10.0), ("flax_seed", 3.0)
    ):
        deposit = (await s.execute(
            select(ResourceDeposit).where(ResourceDeposit.resource_type == resource)
            .order_by(ResourceDeposit.id).limit(1)
        )).scalar_one()
        source = await ledger.find_account("deposit", deposit.id, resource)
        target = await ledger.get_or_create_account(
            "human", human.id, resource, deposit.unit
        )
        await ledger.transfer(
            source.id, target.id, qty, kind="extraction",
            description=f"Stage 19 test delivery: {resource}",
            sim_minute=360, meta={"test_delivery": resource},
        )
    await s.commit()


def test_shovel_registry_processes_parameters_and_masses():
    validation = DEFAULT_REGISTRY.validate_all()
    assert validation["valid"] is True, validation
    assert validation["count"] >= 30
    required = {
        "extract_iron_ore", "beneficiate_iron_ore", "carbonize_charcoal",
        "crush_limestone", "build_bloomery_furnace", "smelt_bloomery",
        "forge_heat_treat_blade", "forge_rivet", "saw_ash_blank",
        "air_dry_ash_blank", "turn_ash_handle", "press_flaxseed_oil",
        "oil_ash_handle", "coat_blade", "assemble_shovel",
        "coke_from_coal", "calcine_lime", "smelt_blast_furnace",
        "refine_bof", "cast_roll_steel_sheet", "cut_form_blade_industrial",
    }
    for pid in required:
        process = DEFAULT_REGISTRY.get(pid)
        assert process is not None, pid
        assert process.verified is True
        assert process.mass_balance_ok(), pid
        assert process.sources and process.controls and process.limits
        assert process.constraints and process.applicability

    # Geometry-derived masses land in the specified 1.6-2.0 kg range.
    assert 1.6 <= SHOVEL_MASS <= 2.0, SHOVEL_MASS
    assert 0.85 <= BLADE_MASS <= 0.95
    assert 0.75 <= HANDLE_MASS <= 0.90
    assert 0.005 <= RIVET_MASS <= 0.010
    assert HANDLE_MASS < DRIED_BLANK_MASS < GREEN_BLANK_MASS

    # Hybrid timing is explicit: passive drying is long elapsed, short labour.
    dry_proc = DEFAULT_REGISTRY.get("air_dry_ash_blank")
    dry_op = dry_proc.operations[0]
    assert dry_op.minutes_per_batch == 270.0 * 1440.0
    assert dry_op.labor_minutes_per_batch == 10.0
    assert dry_op.kind == "transform"
    assert dry_op.action == "dry"
    # Bootstrap and industrial route both present; blade has two verified routes.
    blade_routes = {
        p.id for p in DEFAULT_REGISTRY.producing("shovel_blade")
        if p.verified
    }
    assert blade_routes == {"forge_heat_treat_blade", "cut_form_blade_industrial"}
    assert DEFAULT_REGISTRY.get("forge_heat_treat_blade").tech_level < \
        DEFAULT_REGISTRY.get("cut_form_blade_industrial").tech_level


def test_shovel_plan_from_scratch_builds_bootstrap_graph_with_executable_tasks(tmp_path):
    async def scenario():
        engine, s = await _setup(tmp_path)
        try:
            svc = ProductionService(s)
            goal = await svc.plan_goal(
                1, "shovel", 1, "piece", REQUIREMENTS, VERIFICATION,
                title="Bayonet shovel (from scratch)",
            )
            report = goal["report"]
            assert goal["status"] == "planned"
            assert report["design_complete"] is True
            assert report["feasible"] is True
            assert report["ready_to_execute"] is True
            # Unknown ore grade -> explicit executable research assay; distant
            # deposits -> explicit executable transport tasks.
            assert report["checks"]["research_resolved"]["ok"] is True
            assert report["checks"]["logistics_ready"]["ok"] is True
            assert report["blockers"] == []
            assert report["checks"]["dependency_closure"]["ok"] is True
            assert report["checks"]["atomic_instructions_defined"]["ok"] is True
            assert report["checks"]["quality_control_defined"]["ok"] is True

            nodes = {n["key"]: n for n in goal["nodes"]}
            processes = {
                k.split(":", 1)[1] for k, n in nodes.items() if n["kind"] == "process"
            }
            for pid in (
                "extract_iron_ore", "beneficiate_iron_ore", "smelt_bloomery",
                "forge_heat_treat_blade", "forge_rivet", "air_dry_ash_blank",
                "turn_ash_handle", "press_flaxseed_oil", "oil_ash_handle",
                "coat_blade", "assemble_shovel", "build_forge_hearth",
                "build_bloomery_furnace", "assemble_stone_axe",
            ):
                assert pid in processes, pid
            # Planner chose bootstrap routes, not unreachable industrial ones.
            for pid in ("coke_from_coal", "smelt_blast_furnace", "refine_bof",
                        "cast_roll_steel_sheet", "cut_form_blade_industrial"):
                assert pid not in processes, pid

            # The industrial alternative is now reachable too, but default
            # registry order (bootstrap-first) still selects the hand-forged route.
            blade_alts = nodes["product:shovel_blade"]["extra_data"]["process_alternatives"]
            by_id = {a["process_id"]: a for a in blade_alts}
            assert by_id["forge_heat_treat_blade"]["selected"] is True
            assert by_id["cut_form_blade_industrial"]["selected"] is False
            assert by_id["cut_form_blade_industrial"]["reachable"] is True
            assert not by_id["cut_form_blade_industrial"].get("blockers")

            # Shared systems are not duplicated: one forge hearth serves blade +
            # rivet, one bloomery, one charcoal producer, one stone axe tool.
            assert len([n for n in goal["nodes"]
                        if n["key"] == "process:build_forge_hearth"]) == 1
            assert len([n for n in goal["nodes"]
                        if n["key"] == "process:build_bloomery_furnace"]) == 1
            assert len([n for n in goal["nodes"]
                        if n["key"] == "process:carbonize_charcoal"]) == 1
            assert len([n for n in goal["nodes"]
                        if n["key"] == "process:assemble_stone_axe"]) == 1
            node_by_id = {n["id"]: n for n in goal["nodes"]}
            forge_consumers = {
                node_by_id[e["source_node_id"]]["key"]
                for e in goal["edges"]
                if node_by_id[e["target_node_id"]]["key"] == "product:forge_hearth"
                and e["relation"] == "uses" and e["selected"]
            }
            assert {"process:forge_heat_treat_blade", "process:forge_rivet"} <= forge_consumers
            assert "air_dry_ash_blank" in processes
            assert "saw_ash_blank" in processes

            # Research and logistics are explicit executable task operations.
            research = [n for n in goal["nodes"] if n["kind"] == "research"]
            logistics = [n for n in goal["nodes"] if n["kind"] == "logistics"]
            assert research and all(n["status"] == "needed" for n in research)
            assert len(logistics) >= 4
            assert any("iron" in n["label"] for n in research)
            assert any("ash_timber" in n["label"] for n in logistics)
            assert TaskSpec.from_dict(research[0]["specification"]["task_spec"]).is_executable()
            research_ops = [
                op for op in goal["operations"] if op["action"] == "research_assay"
            ]
            logistics_ops = [
                op for op in goal["operations"] if op["action"] == "transport_material"
            ]
            assert len(research_ops) == 1
            assert len(logistics_ops) >= 4
            assert all(op["parameters"].get("deposit_id") for op in logistics_ops)

            # Every process has an executable nine-section task spec and all
            # operations have concrete params / verification.
            assert not TaskSpec.from_dict(goal["specification"]).missing_sections()
            for node in goal["nodes"]:
                if node["kind"] == "process":
                    spec = TaskSpec.from_dict(node["specification"]["task_spec"])
                    assert not spec.missing_sections(), node["key"]
                if node["kind"] == "logistics":
                    spec = TaskSpec.from_dict(node["specification"]["task_spec"])
                    assert not spec.missing_sections(), node["key"]
            assert len(goal["operations"]) >= 50
            for op in goal["operations"]:
                assert validate_operation(op["action"], op["parameters"]) == [], \
                    (op["node_id"], op["action"], op["parameters"])
                assert op["preconditions"]
                assert op["verification"].get("criteria")
                assert op["duration_minutes"] > 0
                assert "labor_minutes" in op["parameters"]
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_modern_industrial_route_is_closed_with_built_equipment(tmp_path):
    async def scenario():
        engine, s = await _setup(tmp_path, "modern.db")
        try:
            svc = ProductionService(s)
            goal = await svc.plan_goal(
                1, "steel_sheet", 1, "kg", {"thickness_mm": 2.0}, ["thickness_ok"]
            )
            assert goal["status"] == "planned"
            report = goal["report"]
            assert report["feasible"] is True, report["blockers"]
            assert report["design_complete"] is True
            assert report["blockers"] == []
            assert report["checks"]["equipment_operational"]["ok"] is True
            processes = set(report["closure_processes"])
            for pid in (
                "coke_from_coal", "calcine_lime", "smelt_blast_furnace",
                "refine_bof", "separate_air", "extract_air",
                "cast_roll_steel_sheet",
                "build_industrial_coke_oven", "build_industrial_lime_kiln",
                "build_blast_furnace", "build_bof_converter",
                "build_oxygen_plant", "build_caster_rolling_mill",
            ):
                assert pid in processes, pid
            nodes = {n["key"]: n for n in goal["nodes"]}
            assert "product:steel_sheet" in nodes
            assert nodes["product:steel_sheet"]["status"] == "planned"
            # Equipment is an explicit product built by its own chain.
            assert nodes["product:caster_rolling_mill"]["status"] == "planned"
            assert "process:build_caster_rolling_mill" in nodes
            assert nodes["product:coke"]["status"] == "planned"

            coke_goal = await svc.plan_goal(
                1, "coke", 1, "kg", {"grade": "metallurgical"}, ["fixed_carbon_ok"]
            )
            assert coke_goal["status"] == "planned"
            assert coke_goal["report"]["feasible"] is True
            assert "build_industrial_coke_oven" in coke_goal["report"]["closure_processes"]
            assert "build_bloomery_furnace" in coke_goal["report"]["closure_processes"]
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_shovel_execution_from_delivered_materials(tmp_path):
    async def scenario():
        engine, s = await _setup(tmp_path, "execute.db")
        try:
            humans = list((await s.execute(
                select(Human).where(Human.alive == True).order_by(Human.id)  # noqa: E712
            )).scalars().all())
            await _deliver_raw_materials(s, humans[0])
            ledger = LedgerService(s)
            before_energy = {h.id: h.energy for h in humans}
            before_hunger = {h.id: h.hunger for h in humans}
            genesis_before = (await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "genesis")
            )).scalar_one()

            svc = ProductionService(s)
            goal = await svc.plan_goal(
                1, "shovel", 1, "piece", REQUIREMENTS, VERIFICATION,
                title="Executable bayonet shovel",
            )
            report = goal["report"]
            assert report["feasible"] is True
            assert report["ready_to_execute"] is True, report["blockers"]

            result = await svc.execute_goal(goal["id"])
            assert result["status"] == "verified"
            rep = result["report"]
            assert rep["product_produced"] is True
            assert rep["product_verified"] is True
            assert rep["feasible"] is True
            assert result["result"]["produced_quantity"] == 1.0
            assert result["result"]["verification_passed"] is True
            # Passive drying dominates elapsed time: at least 270 days.
            assert result["result"]["simulated_minutes"] >= 270 * 1440
            assert result["result"]["operations_count"] == len(result["operations"])
            assert all(op["status"] == "done" for op in result["operations"])

            # Drying separates elapsed time from human labour; large build used a crew.
            dry_ops = [op for op in result["result"]["operations"]
                       if op["process_id"] == "air_dry_ash_blank"
                       and op["action"] == "dry"]
            assert len(dry_ops) == 1
            assert dry_ops[0]["duration_minutes"] == 270 * 1440.0
            assert dry_ops[0]["labor_minutes"] == 10.0
            assert len(dry_ops[0]["crew"]) >= 1
            build_ops = [op for op in result["result"]["operations"]
                         if op["process_id"] == "build_bloomery_furnace"
                         and op["action"] == "build_structure"]
            assert build_ops and len(build_ops[0]["crew"]) >= 2
            assert build_ops[0]["duration_minutes"] > build_ops[0]["labor_minutes"]

            stocks = await svc._stock_map([h.id for h in humans])
            assert abs(stocks.get("shovel", 0.0) - 1.0) < 1e-4
            assert abs(stocks.get("stone_axe", 0.0) - 1.0) < 1e-4
            assert abs(stocks.get("cobble", 0.0) - 1.5) < 1e-4
            # Final shovel mass equals component masses (mass balance).
            assert abs(SHOVEL_MASS - (BLADE_MASS + HANDLE_MASS + RIVET_MASS + 0.08)) < 1e-5

            genesis_after = (await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "genesis")
            )).scalar_one()
            assert genesis_after == genesis_before
            audit = await ledger.audit()
            assert audit["balanced"] is True
            assert audit["negative_accounts"] == []
            assert audit["unproven_production"] == []
            assert audit["production_transactions"] >= 30
            assert any(h.energy < before_energy[h.id] for h in humans)
            assert any(h.hunger > before_hunger[h.id] for h in humans)
            assert all(h.alive for h in humans)

            # Verified goal cannot be executed again / minted twice.
            try:
                await svc.execute_goal(goal["id"])
                assert False, "verified shovel goal must not re-execute"
            except ProductionError:
                pass
            stocks_again = await svc._stock_map([h.id for h in humans])
            assert abs(stocks_again.get("shovel", 0.0) - 1.0) < 1e-6
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())
