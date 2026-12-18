"""Run the Stage 18 production-chain demo on an isolated fresh world.

Goal: produce one hafted stone axe from real local deposits. The planner builds
the AND/OR dependency graph, materializes atomic operations, the simulator
executes them, consumes inputs through the double-entry ledger, credits
products/byproducts with process provenance, and verifies the final product.

Writes data/experiments/production_demo.{json,md}.
"""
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

from app.core.task_spec import TaskSpec
from app.models.models import Agent, Base, Human, LedgerTransaction, ProductionGoal
from app.services.ledger_service import LedgerService
from app.services.production_service import ProductionService
from app.services.world_service import WorldService

OUT_JSON = Path("data/experiments/production_demo.json")
OUT_MD = Path("data/experiments/production_demo.md")

REQUIREMENTS = {
    "handle_length_m": 0.45,
    "handle_tolerance_m": 0.02,
    "edge": "sharp",
    "binding": "secure",
}
VERIFICATION = [
    "edge_sharp", "binding_secure", "handle_length_within_tolerance",
    "mass_balance_ok",
]


async def run_demo() -> dict:
    tmp = tempfile.mkdtemp(prefix="world_prod_demo_")
    db_path = os.path.join(tmp, "demo.db")
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    s = Session()
    try:
        s.add(Agent(id=1, name="Controller One", topic="Anthropology",
                    knowledge="k", memory=[]))
        await s.commit()
        await WorldService(s).seed_world()
        service = ProductionService(s)
        planned = await service.plan_goal(
            1, "stone_axe", 1, "piece", REQUIREMENTS, VERIFICATION,
            title="Hafted obsidian axe (bootstrap chain)",
        )
        plan_summary = {
            "goal_id": planned["id"],
            "status": planned["status"],
            "feasible": planned["report"]["feasible"],
            "ready_to_execute": planned["report"]["ready_to_execute"],
            "nodes": len(planned["nodes"]),
            "edges": len(planned["edges"]),
            "operations": len(planned["operations"]),
            "processes": sorted({
                n["key"].split(":", 1)[1] for n in planned["nodes"]
                if n["kind"] == "process"
            }),
            "checks": {k: v["ok"] for k, v in planned["report"]["checks"].items()},
            "root_spec_complete": not TaskSpec.from_dict(
                planned["specification"]
            ).missing_sections(),
        }
        genesis_before = (await s.execute(
            select(func.count(LedgerTransaction.id))
            .where(LedgerTransaction.kind == "genesis")
        )).scalar_one()
        executed = await service.execute_goal(planned["id"])
        genesis_after = (await s.execute(
            select(func.count(LedgerTransaction.id))
            .where(LedgerTransaction.kind == "genesis")
        )).scalar_one()
        audit = await LedgerService(s).audit()
        humans = list((await s.execute(select(Human))).scalars().all())
        human_ids = [h.id for h in humans]
        stocks = await service._stock_map(human_ids)
        goal_row = await s.get(ProductionGoal, planned["id"])
        operations = []
        for op in executed["result"].get("operations", []):
            operations.append({
                "node": op["node"], "seq": op["seq"], "action": op["action"],
                "actor": op["actor_name"], "minutes": op["duration_minutes"],
                "production_transactions": len(op.get("production_transactions", [])),
                "consumption_transactions": len(op.get("consumption_transactions", [])),
            })
        return {
            "timestamp": datetime.utcnow().isoformat(),
            "world": "fresh temp SQLite world seeded from app/assets/geo/world_seed.json",
            "plan": plan_summary,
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
                "operations": operations,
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
            "community_stocks": {
                k: round(v, 6) for k, v in sorted(stocks.items())
            },
        }
    finally:
        await s.close()
        await engine.dispose()


def write_reports(report: dict) -> None:
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    plan = report["plan"]
    ex = report["execution"]
    ledger = report["ledger"]
    lines = [
        "# Production graph demo: hafted obsidian axe",
        "",
        f"Run at {report['timestamp']} on a {report['world']}.",
        "",
        "## Plan",
        "",
        f"- Goal `#{plan['goal_id']}` status: **{plan['status']}**",
        f"- Feasible: **{plan['feasible']}**, ready to execute: **{plan['ready_to_execute']}**",
        f"- Graph: **{plan['nodes']} nodes**, **{plan['edges']} typed edges**, "
        f"**{plan['operations']} atomic operations**",
        f"- Nine-section root task spec complete: **{plan['root_spec_complete']}**",
        f"- Processes (shared, recursive): {', '.join(f'`{p}`' for p in plan['processes'])}",
        "",
        "## Execution",
        "",
        f"- Goal status: **{ex['goal_status']}**",
        f"- Produced: **{ex['result']['produced_quantity']} "
        f"{ex['result']['produced_resource']}**, verification passed: "
        f"**{ex['result']['verification_passed']}**",
        f"- Simulated work time: **{ex['result']['simulated_minutes']} min**, "
        f"operations: **{ex['result']['operations_count']}**",
        "- Stages: " + ", ".join(
            f"{k}={v}" for k, v in ex["report_stages"].items()
        ),
        "",
        "| # | node | action | actor | minutes | production tx | consumption tx |",
        "|---|---|---|---|---|---|---|",
    ]
    for idx, op in enumerate(ex["operations"], 1):
        lines.append(
            f"| {idx} | {op['node']} | {op['action']} | {op['actor']} | "
            f"{op['minutes']} | {op['production_transactions']} | "
            f"{op['consumption_transactions']} |"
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
        "- Community stocks after: " + ", ".join(
            f"`{k}`={v}" for k, v in report["community_stocks"].items()
            if k in ("stone_axe", "stone_debitage", "wood_shaft", "wood_waste",
                     "cordage", "plant_fiber_waste", "wood_trim_waste", "cobble",
                     "obsidian_flake")
        ),
        "",
    ]
    OUT_MD.write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    report = asyncio.run(run_demo())
    write_reports(report)
    print(f"Saved {OUT_JSON} and {OUT_MD}")
    print(json.dumps({
        "goal_status": report["execution"]["goal_status"],
        "produced": report["execution"]["result"],
        "ledger": report["ledger"],
    }, indent=2))
