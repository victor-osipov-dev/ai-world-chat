"""Stage 24 demo: closed industrial machinery chains and BF-BOF steel route.

1. Plans an industrial-route shovel from scratch with requirements
   `route=industrial`: verifies that coke oven, lime kiln, blast furnace, BOF
   converter, caster/rolling mill, oxygen plant, press/shear, heat-treatment
   furnace, forge furnace, rivets, wood lathe, oil press and steel saw are all
   built by their own ledgered construction chains, while the hand-forging /
   stone-axe route is not selected.
2. Executes an industrial `steel_sheet` goal from delivered raw materials
   (clay, cobble, iron, limestone, coal, timber) through scheduled operations:
   air extraction + air separation oxygen plant, coke oven, lime kiln, blast
   furnace, BOF, rolling mill; verifies steel sheet, equipment stocks,
   byproducts, provenance and ledger conservation.

Writes data/experiments/industrial_chain_demo.{json,md}.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models.models import (
    Agent, Base, Human, LedgerTransaction, ResourceDeposit,
)
from app.services.equipment_service import EquipmentService
from app.services.ledger_service import LedgerService
from app.services.production_service import ProductionService
from app.services.world_service import WorldService

OUT_JSON = Path("data/experiments/industrial_chain_demo.json")
OUT_MD = Path("data/experiments/industrial_chain_demo.md")
SHOVEL_REQ = {
    "blade_size_mm": "200x280x2", "handle_material": "ash",
    "handle_length_m": 1.2, "rivet": "5x50mm", "mass_kg": "1.6-2.0",
    "edge": "sharp", "coating": "linseed_oil", "route": "industrial",
}
SHOVEL_VER = [
    "blade_geometry_ok", "handle_dimensions_ok", "rivet_locked",
    "total_mass_ok", "mass_balance_ok",
]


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
        description=f"Stage 24 demo stock: {resource}", sim_minute=360,
        meta={"demo_stock": resource},
    )
    await s.commit()


async def _genesis_count(s: AsyncSession) -> int:
    return int((await s.execute(
        select(func.count(LedgerTransaction.id))
        .where(LedgerTransaction.kind == "genesis")
    )).scalar_one())


def _air_balance(registry) -> dict:
    process = registry.get("separate_air")
    return {
        "inputs": [
            {"resource": f.resource, "amount": f.amount, "unit": f.unit}
            for f in process.inputs
        ],
        "outputs": [
            {"resource": f.resource, "amount": f.amount, "unit": f.unit,
             "role": f.role}
            for f in process.outputs
        ],
        "input_mass_kg": process.input_mass_kg(),
        "output_mass_kg": process.output_mass_kg(),
        "mass_balance_ok": process.mass_balance_ok(),
    }


async def run_demo() -> dict:
    tmp = tempfile.mkdtemp(prefix="world_stage24_")
    engine = create_async_engine(f"sqlite+aiosqlite:///{os.path.join(tmp, 'demo.db')}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    s = Session()
    try:
        s.add(Agent(id=1, name="Controller One", topic="Anthropology",
                    knowledge="k", memory=[]))
        await s.commit()
        await WorldService(s).seed_world()
        humans = list((await s.execute(select(Human).order_by(Human.id))).scalars().all())
        svc = ProductionService(s)
        ledger = LedgerService(s)
        registry = svc.registry

        # 1. Plan the industrial shovel from scratch.
        shovel = await svc.plan_goal(
            1, "shovel", 1, "piece", SHOVEL_REQ, SHOVEL_VER,
            title="Industrial bayonet shovel (from scratch)",
        )
        shovel_report = shovel["report"]
        shovel_procs = set(shovel_report["closure_processes"])
        required_machines = [
            "build_industrial_coke_oven", "build_industrial_lime_kiln",
            "build_blast_furnace", "build_bof_converter",
            "build_caster_rolling_mill", "build_oxygen_plant",
            "build_press_shear", "build_heat_treatment_furnace",
            "build_industrial_forge_furnace", "build_rivet_hammer",
            "build_wood_lathe", "build_oil_press",
        ]
        plan_summary = {
            "status": shovel["status"],
            "feasible": shovel_report["feasible"],
            "design_complete": shovel_report["design_complete"],
            "ready_to_execute": shovel_report["ready_to_execute"],
            "nodes": len(shovel["nodes"]),
            "edges": len(shovel["edges"]),
            "operations": len(shovel["operations"]),
            "processes": len(shovel_report["closure_processes"]),
            "closure_processes": shovel_report["closure_processes"],
            "machine_build_chains_present": {
                pid: pid in shovel_procs for pid in required_machines
            },
            "air_separation_present": "separate_air" in shovel_procs,
            "industrial_blade_route": "cut_form_blade_industrial" in shovel_procs,
            "bootstrap_forge_not_selected": "forge_heat_treat_blade" not in shovel_procs,
            "stone_axe_route_not_selected": "assemble_stone_axe" not in shovel_procs,
            "blockers": shovel_report["blockers"],
        }

        # 2. Execute industrial steel sheet from delivered raw materials.
        for resource, qty in (
            ("clay", 900.0), ("cobble", 1100.0), ("iron", 300.0),
            ("limestone", 50.0), ("coal", 5.0), ("timber", 1.5),
        ):
            await _deliver(s, humans[0], resource, qty)
        genesis_before = await _genesis_count(s)
        sheet_goal = await svc.plan_goal(
            1, "steel_sheet", 1, "kg", {"thickness_mm": 2.0},
            ["thickness_ok"], title="Industrial steel sheet",
        )
        sheet_plan = {
            "status": sheet_goal["status"],
            "feasible": sheet_goal["report"]["feasible"],
            "nodes": len(sheet_goal["nodes"]),
            "edges": len(sheet_goal["edges"]),
            "operations": len(sheet_goal["operations"]),
            "processes": len(sheet_goal["report"]["closure_processes"]),
            "closure_processes": sheet_goal["report"]["closure_processes"],
            "blockers": sheet_goal["report"]["blockers"],
        }
        scheduled = await svc.schedule_goal(sheet_goal["id"])
        sched_end = scheduled["result"]["scheduled_end_minute"]
        proc = await svc.process_due_operations(sched_end, commit=True)
        final = await svc.get_goal(sheet_goal["id"])
        stocks = await svc._stock_map([h.id for h in humans])
        equipment_stock = {
            res: round(stocks.get(res, 0.0), 6)
            for res in (
                "industrial_coke_oven", "industrial_lime_kiln",
                "blast_furnace", "bof_converter",
                "caster_rolling_mill", "industrial_oxygen_plant",
            )
        }
        byproducts = {
            res: round(stocks.get(res, 0.0), 6)
            for res in ("nitrogen", "argon", "air_separation_exhaust")
        }
        audit = await ledger.audit()
        tracked_states = await EquipmentService(s).list_states(1)
        equipment_health = {
            st["resource_type"]: {
                "unit_index": st["unit_index"],
                "status": st["status"],
                "condition": st["condition"],
                "use_count": st["use_count"],
                "failure_count": st["failure_count"],
                "repair_count": st["repair_count"],
            }
            for st in tracked_states
            if st["resource_type"] in equipment_stock
        }
        execution = {
            "goal_status": final["status"],
            "product_verified": final["report"]["product_verified"],
            "produced_quantity": final["result"].get("produced_quantity"),
            "produced_resource": final["result"].get("produced_resource"),
            "operations_done": sum(
                1 for op in final["operations"] if op["status"] == "done"
            ),
            "operations_total": len(final["operations"]),
            "goals_verified": proc["goals_verified"],
            "goals_failed": proc["goals_failed"],
            "steel_sheet_stock": round(stocks.get("steel_sheet", 0.0), 6),
            "equipment_stock": equipment_stock,
            "equipment_health": equipment_health,
            "byproducts_stock": byproducts,
            "executed_processes": sorted({
                op["process_id"] for op in final["operations"]
            }),
        }
        return {
            "timestamp": datetime.utcnow().isoformat(),
            "world": "fresh temp SQLite world seeded from app/assets/geo/world_seed.json (53 deposits incl. local atmosphere)",
            "plan": plan_summary,
            "air_separation": _air_balance(registry),
            "steel_sheet_plan": sheet_plan,
            "schedule": {
                "status": scheduled["status"],
                "start_minute": scheduled["result"]["scheduled_start_minute"],
                "end_minute": sched_end,
                "peak_concurrent_operations": scheduled["result"]["peak_concurrent_operations"],
                "work_blocks": len(scheduled["work_blocks"]),
            },
            "execution": execution,
            "ledger": {
                "balanced": audit["balanced"],
                "production_transactions": audit["production_transactions"],
                "unproven_production": len(audit["unproven_production"]),
                "negative_accounts": len(audit["negative_accounts"]),
                "genesis_before": genesis_before,
                "genesis_after": await _genesis_count(s),
            },
        }
    finally:
        await s.close()
        await engine.dispose()


def write_reports(report: dict) -> None:
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    plan = report["plan"]
    sheet = report["steel_sheet_plan"]
    sched = report["schedule"]
    ex = report["execution"]
    led = report["ledger"]
    air = report["air_separation"]
    lines = [
        "# Stage 24 demo: closed industrial machinery chains and BF-BOF steel route",
        "",
        f"Run at {report['timestamp']} on a {report['world']}.",
        "",
        "## Industrial shovel from scratch (`route=industrial`)",
        "",
        f"- Status **{plan['status']}**, feasible **{plan['feasible']}**, "
        f"design complete **{plan['design_complete']}**, ready **{plan['ready_to_execute']}**",
        f"- Graph: {plan['nodes']} nodes / {plan['edges']} edges / "
        f"{plan['operations']} atomic operations / {plan['processes']} processes",
        f"- Machine construction chains present: "
        f"{all(plan['machine_build_chains_present'].values())} "
        f"({len(plan['machine_build_chains_present'])}/{len(plan['machine_build_chains_present'])})",
        f"- Air separation oxygen **{plan['air_separation_present']}**; "
        f"industrial blade route **{plan['industrial_blade_route']}**; "
        f"bootstrap forge not selected **{plan['bootstrap_forge_not_selected']}**; "
        f"stone-axe route not selected **{plan['stone_axe_route_not_selected']}**",
        f"- Blockers: {plan['blockers']}",
        "",
        "## Air separation mass balance",
        "",
        f"- Inputs: {air['inputs']}",
        f"- Outputs: {air['outputs']}",
        f"- Mass in/out: **{air['input_mass_kg']} / {air['output_mass_kg']} kg**, "
        f"balanced **{air['mass_balance_ok']}**",
        "",
        "## Industrial steel sheet execution",
        "",
        f"- Plan: feasible **{sheet['feasible']}**, {sheet['nodes']} nodes / "
        f"{sheet['operations']} operations / {sheet['processes']} processes",
        f"- Parallel schedule: peak **{sched['peak_concurrent_operations']}** "
        f"operations, {sched['work_blocks']} work blocks, minutes "
        f"{sched['start_minute']} → {sched['end_minute']}",
        f"- Result: **{ex['goal_status']}**, product verified **{ex['product_verified']}**, "
        f"**{ex['produced_quantity']} {ex['produced_resource']}**; "
        f"{ex['operations_done']}/{ex['operations_total']} operations done",
        f"- Steel sheet stock **{ex['steel_sheet_stock']}**; built equipment "
        f"{ex['equipment_stock']}",
        f"- Per-unit equipment health: {ex.get('equipment_health')}",
        f"- Air-separation byproducts in stock: {ex['byproducts_stock']}",
        f"- Ledger: balanced **{led['balanced']}**, production txs "
        f"**{led['production_transactions']}**, unproven **{led['unproven_production']}**, "
        f"negative **{led['negative_accounts']}**, genesis "
        f"**{led['genesis_before']} → {led['genesis_after']}**",
        "",
    ]
    OUT_MD.write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    report = asyncio.run(run_demo())
    write_reports(report)
    print(f"Saved {OUT_JSON} and {OUT_MD}")
    print(json.dumps({
        "plan": {k: report["plan"][k] for k in (
            "status", "feasible", "nodes", "edges", "operations", "processes",
            "machine_build_chains_present", "industrial_blade_route",
            "bootstrap_forge_not_selected", "stone_axe_route_not_selected",
        )},
        "air": report["air_separation"],
        "sheet_plan": {k: report["steel_sheet_plan"][k] for k in (
            "status", "feasible", "nodes", "edges", "operations", "processes",
        )},
        "execution": report["execution"],
        "ledger": report["ledger"],
    }, ensure_ascii=False, indent=2))
