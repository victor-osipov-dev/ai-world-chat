"""Stage 19 demo: steel bayonet-shovel chain on an isolated fresh world.

1. Plans the goal from scratch: builds a 99-node/124-edge bootstrap graph,
   marks the unknown ore-grade as a research task and distant deposits as
   pending logistics; the industrial BF-BOF route is recorded as an unreachable
   OR alternative (no free factories/equipment).
2. Delivers the four distant raw materials through the ledger (representing
   prior trade/transport) and executes the bootstrap route end-to-end:
   bloomery -> forging/heat treatment -> ash handle (with 270-day air drying)
   -> linseed-oil coating -> final assembly and verification.

Writes data/experiments/shovel_demo.{json,md}.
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

from app.models.models import Agent, Base, Human, LedgerTransaction, ResourceDeposit
from app.services.ledger_service import LedgerService
from app.services.production_service import ProductionService
from app.services.world_service import WorldService

OUT_JSON = Path("data/experiments/shovel_demo.json")
OUT_MD = Path("data/experiments/shovel_demo.md")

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


async def run_demo() -> dict:
    tmp = tempfile.mkdtemp(prefix="world_shovel_demo_")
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
        svc = ProductionService(s)

        scratch = await svc.plan_goal(
            1, "shovel", 1, "piece", REQUIREMENTS, VERIFICATION,
            title="Bayonet shovel (from scratch)",
        )
        scratch_summary = {
            "goal_id": scratch["id"],
            "status": scratch["status"],
            "feasible": scratch["report"]["feasible"],
            "design_complete": scratch["report"]["design_complete"],
            "nodes": len(scratch["nodes"]),
            "edges": len(scratch["edges"]),
            "operations": len(scratch["operations"]),
            "processes": sorted({
                n["key"].split(":", 1)[1] for n in scratch["nodes"]
                if n["kind"] == "process"
            }),
            "shared_consumers": {
                target: sorted({
                    next(n["key"] for n in scratch["nodes"] if n["id"] == e["source_node_id"])
                    for e in scratch["edges"]
                    if any(n["id"] == e["target_node_id"] and n["key"] == target
                           for n in scratch["nodes"])
                    and e["relation"] == "uses" and e["selected"]
                })
                for target in ("product:forge_hearth", "product:bloomery_furnace",
                               "product:stone_axe")
            },
            "process_alternatives": next(
                n["extra_data"].get("process_alternatives", [])
                for n in scratch["nodes"] if n["key"] == "product:shovel_blade"
            ),
            "blockers": scratch["report"]["blockers"],
        }

        ledger = LedgerService(s)
        human = (await s.execute(
            select(Human).order_by(Human.id).limit(1)
        )).scalar_one()
        delivery = {}
        for resource, qty in (
            ("iron", 30.0), ("limestone", 10.0),
            ("ash_timber", 10.0), ("flax_seed", 3.0),
        ):
            dep = (await s.execute(
                select(ResourceDeposit).where(ResourceDeposit.resource_type == resource)
                .order_by(ResourceDeposit.id).limit(1)
            )).scalar_one()
            source = await ledger.find_account("deposit", dep.id, resource)
            target = await ledger.get_or_create_account(
                "human", human.id, resource, dep.unit
            )
            await ledger.transfer(
                source.id, target.id, qty, kind="extraction",
                description=f"Shovel demo delivery: {resource}",
                sim_minute=360, meta={"purpose": "shovel_demo_delivery"},
            )
            delivery[resource] = {"quantity": qty, "deposit": dep.name}
        await s.commit()

        genesis_before = (await s.execute(
            select(func.count(LedgerTransaction.id))
            .where(LedgerTransaction.kind == "genesis")
        )).scalar_one()
        goal = await svc.plan_goal(
            1, "shovel", 1, "piece", REQUIREMENTS, VERIFICATION,
            title="Bayonet shovel (delivered materials)",
        )
        plan_summary = {
            "goal_id": goal["id"],
            "status": goal["status"],
            "feasible": goal["report"]["feasible"],
            "ready_to_execute": goal["report"]["ready_to_execute"],
            "nodes": len(goal["nodes"]),
            "edges": len(goal["edges"]),
            "operations": len(goal["operations"]),
            "blockers": goal["report"]["blockers"],
        }
        executed = await svc.execute_goal(goal["id"])
        genesis_after = (await s.execute(
            select(func.count(LedgerTransaction.id))
            .where(LedgerTransaction.kind == "genesis")
        )).scalar_one()
        audit = await ledger.audit()
        humans = list((await s.execute(select(Human))).scalars().all())
        stocks = await svc._stock_map([h.id for h in humans])
        ops = executed["result"].get("operations", [])
        drying = next(
            (op for op in ops if op["process_id"] == "air_dry_ash_blank"
             and op["action"] == "dry"), None
        )
        crew_ops = [
            {"process_id": op["process_id"], "action": op["action"],
             "crew": len(op.get("crew", [])),
             "elapsed_minutes": op["duration_minutes"],
             "labor_minutes": op.get("labor_minutes")}
            for op in ops if len(op.get("crew", [])) > 1
        ]
        summary_ops = [
            {"process_id": op["process_id"], "action": op["action"],
             "actor": op.get("actor_name"), "elapsed_minutes": op["duration_minutes"],
             "labor_minutes": op.get("labor_minutes"),
             "crew": len(op.get("crew", []))}
            for op in ops if op["action"] in (
                "build_structure", "smelt", "forge_metal", "dry",
                "press_extract", "assemble_parts",
            )
        ]
        return {
            "timestamp": datetime.utcnow().isoformat(),
            "world": "fresh temp SQLite world seeded from app/assets/geo/world_seed.json",
            "from_scratch_plan": scratch_summary,
            "delivered_materials": delivery,
            "delivered_plan": plan_summary,
            "execution": {
                "goal_status": executed["status"],
                "result": {
                    k: executed["result"].get(k) for k in (
                        "produced_resource", "produced_quantity",
                        "verification_passed", "simulated_minutes",
                        "operations_count", "verified_minute",
                    )
                },
                "report_stages": executed["report"]["stages"],
                "checks": {k: v["ok"] for k, v in executed["report"]["checks"].items()},
                "drying_operation": {
                    "elapsed_minutes": drying["duration_minutes"] if drying else None,
                    "elapsed_days": round(drying["duration_minutes"] / 1440.0, 2) if drying else None,
                    "labor_minutes": drying.get("labor_minutes") if drying else None,
                },
                "crew_operations": crew_ops,
                "key_operations": summary_ops,
            },
            "ledger": {
                "genesis_before": genesis_before,
                "genesis_after": genesis_after,
                "balanced": audit["balanced"],
                "production_transactions": audit["production_transactions"],
                "unproven_production": audit["unproven_production"],
                "negative_accounts": audit["negative_accounts"],
                "transaction_count": audit["transaction_count"],
            },
            "community_stocks": {k: round(v, 6) for k, v in sorted(stocks.items())},
        }
    finally:
        await s.close()
        await engine.dispose()


def write_reports(report: dict) -> None:
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    scratch = report["from_scratch_plan"]
    plan = report["delivered_plan"]
    ex = report["execution"]
    ledger = report["ledger"]
    lines = [
        "# Stage 19 demo: steel bayonet-shovel production chain",
        "",
        f"Run at {report['timestamp']} on a {report['world']}.",
        "",
        "## From-scratch plan (bootstrap route, gaps explicit)",
        "",
        f"- Status: **{scratch['status']}**, feasible: **{scratch['feasible']}**, "
        f"design complete: **{scratch['design_complete']}**",
        f"- Graph: **{scratch['nodes']} nodes**, **{scratch['edges']} edges**, "
        f"**{scratch['operations']} atomic operations**, **{len(scratch['processes'])} processes**",
        f"- Shared systems: forge hearth serves "
        f"{', '.join(scratch['shared_consumers']['product:forge_hearth'])}; "
        f"bloomery -> {', '.join(scratch['shared_consumers']['product:bloomery_furnace'])}; "
        f"stone axe -> {', '.join(scratch['shared_consumers']['product:stone_axe'])}",
        f"- Blockers: " + "; ".join(scratch["blockers"]),
        "",
        "Process alternatives for `shovel_blade`:",
        "",
        "| process | tech level | reachable | selected | blockers |",
        "|---|---|---|---|---|",
    ]
    for alt in scratch["process_alternatives"]:
        lines.append(
            f"| {alt['process_id']} | {alt['tech_level']} | {alt['reachable']} | "
            f"{alt['selected']} | {'; '.join(alt.get('blockers', []))} |"
        )
    lines += [
        "",
        "## Execution with delivered raw materials",
        "",
        "Delivered via ledger transfers (no genesis): " + ", ".join(
            f"{k}={v['quantity']}" for k, v in report["delivered_materials"].items()
        ),
        "",
        f"- Plan feasible: **{plan['feasible']}**, ready: **{plan['ready_to_execute']}**, "
        f"graph **{plan['nodes']} nodes / {plan['edges']} edges / {plan['operations']} ops**",
        f"- Execution status: **{ex['goal_status']}**, produced: "
        f"**{ex['result']['produced_quantity']} {ex['result']['produced_resource']}**, "
        f"verification passed: **{ex['result']['verification_passed']}**",
        f"- Elapsed simulation time: **{ex['result']['simulated_minutes']} min** "
        f"(~{round(ex['result']['simulated_minutes'] / 1440.0, 1)} days), "
        f"operations: **{ex['result']['operations_count']}**",
        f"- Air-drying operation: **{ex['drying_operation']['elapsed_days']} days** elapsed, "
        f"only **{ex['drying_operation']['labor_minutes']} min** of direct labour",
        f"- Stages: " + ", ".join(f"{k}={v}" for k, v in ex["report_stages"].items()),
        "",
        "Crew operations (more than one human):",
        "",
        "| process | action | crew | elapsed min | labour min |",
        "|---|---|---|---|---|",
    ]
    for op in ex["crew_operations"]:
        lines.append(
            f"| {op['process_id']} | {op['action']} | {op['crew']} | "
            f"{op['elapsed_minutes']} | {op['labor_minutes']} |"
        )
    lines += [
        "",
        "Key operations:",
        "",
        "| process | action | lead actor | elapsed min | labour min | crew |",
        "|---|---|---|---|---|---|",
    ]
    for op in ex["key_operations"]:
        lines.append(
            f"| {op['process_id']} | {op['action']} | {op['actor']} | "
            f"{round(op['elapsed_minutes'], 1)} | {round(op['labor_minutes'], 1)} | {op['crew']} |"
        )
    lines += [
        "",
        "## Ledger and stocks",
        "",
        f"- Genesis transactions before/after: **{ledger['genesis_before']} → "
        f"{ledger['genesis_after']}** (no new genesis)",
        f"- Balanced: **{ledger['balanced']}**, production transactions: "
        f"**{ledger['production_transactions']}**, unproven: "
        f"**{len(ledger['unproven_production'])}**, negative accounts: "
        f"**{len(ledger['negative_accounts'])}**",
        "- Key stocks after: " + ", ".join(
            f"`{k}`={v}" for k, v in report["community_stocks"].items()
            if k in ("shovel", "stone_axe", "cobble", "charcoal_volatiles",
                     "bloomery_slag", "forge_scale", "water", "ash_sawdust",
                     "ash_wood_waste", "linseed_oil", "flax_cake")
        ),
        "",
    ]
    OUT_MD.write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    report = asyncio.run(run_demo())
    write_reports(report)
    print(f"Saved {OUT_JSON} and {OUT_MD}")
    print(json.dumps({
        "from_scratch": {
            "status": report["from_scratch_plan"]["status"],
            "nodes": report["from_scratch_plan"]["nodes"],
            "edges": report["from_scratch_plan"]["edges"],
            "ops": report["from_scratch_plan"]["operations"],
            "processes": len(report["from_scratch_plan"]["processes"]),
            "blockers": report["from_scratch_plan"]["blockers"],
        },
        "execution": report["execution"]["result"],
        "ledger": report["ledger"],
    }, ensure_ascii=False, indent=2))
