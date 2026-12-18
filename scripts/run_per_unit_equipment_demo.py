"""Stage 25 demo: per-unit equipment reliability for community workshop machines.

1. Builds TWO clay-and-stone bloomery furnaces (quantity 2) and verifies two
   separate physical units (#1, #2) with independent condition/wear counters.
2. Breaks unit #1 by real wear; plans and executes a bloom smelt using remaining
   unit #2 without scheduling a repair task.
3. Breaks unit #2; plans a second smelt, observes the automatic batched repair
   task for both broken units #1 and #2 (spare parts via ledger) and executes
   repair + smelt. No duplicate equipment unit is minted.
4. Reports the expanded tracked-equipment catalog (industrial machinery and
   steel hand tools) with registered wear classes and overhaul recipes.

Writes data/experiments/per_unit_equipment_demo.{json,md}.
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

from app.core.parameters import (
    EQUIPMENT_WEAR_CLASSES, INDUSTRIAL_EQUIPMENT_SPECS, PARAMETERS,
)
from app.models.models import (
    Agent, Base, EventLog, Human, LedgerTransaction, ResourceDeposit, WorldEvent,
)
from app.services.equipment_service import (
    EquipmentService, TRACKED_EQUIPMENT, equipment_wear_points, repair_recipe,
)
from app.services.ledger_service import LedgerService
from app.services.production_service import ProductionService
from app.services.world_service import WorldService

OUT_JSON = Path("data/experiments/per_unit_equipment_demo.json")
OUT_MD = Path("data/experiments/per_unit_equipment_demo.md")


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
        description=f"Stage 25 demo stock: {resource}", sim_minute=360,
        meta={"demo_stock": resource},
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
        if acc is None or float(acc.balance or 0.0) <= 1e-12:
            continue
        take = min(float(acc.balance or 0.0), remaining)
        await ledger.consume(
            acc.id, take, description=f"Stage 25 demo consumption of {resource}",
            sim_minute=500,
        )
        remaining -= take
    await s.commit()


async def _genesis_count(s: AsyncSession) -> int:
    return int((await s.execute(
        select(func.count(LedgerTransaction.id))
        .where(LedgerTransaction.kind == "genesis")
    )).scalar_one())


def _units_snapshot(units: list[dict]) -> list[dict]:
    return [{
        "unit_index": u["unit_index"],
        "status": u["status"],
        "condition": u["condition"],
        "use_count": u["use_count"],
        "failure_count": u["failure_count"],
        "repair_count": u["repair_count"],
    } for u in units]


async def run_demo() -> dict:
    tmp = tempfile.mkdtemp(prefix="world_stage25_")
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
        human = humans[0]
        for resource, qty in (
            ("clay", 1200.0), ("cobble", 1000.0), ("iron", 50.0),
            ("limestone", 20.0), ("timber", 2.0), ("coal", 10.0),
        ):
            await _deliver(s, human, resource, qty)
        ledger = LedgerService(s)
        svc = ProductionService(s)
        eq = EquipmentService(s)
        genesis_before = await _genesis_count(s)

        # 1. Build two furnaces.
        build = await svc.plan_goal(
            1, "bloomery_furnace", 2, "piece",
            {"type": "clay_stone_bloomery"}, ["structure_ok"],
            title="Build two clay-and-stone bloomeries",
        )
        build_sched = await svc.schedule_goal(build["id"])
        build_proc = await svc.process_due_operations(
            build_sched["result"]["scheduled_end_minute"], commit=True
        )
        units_after_build = _units_snapshot(await eq.list_units(1, "bloomery_furnace"))
        stocks_after_build = await svc._stock_map([h.id for h in humans])

        # 2. Break unit #1 by wear; smelt on remaining unit #2.
        u1 = await eq.get_state(1, "bloomery_furnace", 1)
        u1.condition = 21.0
        u1.status = "operational"
        await s.commit()
        break1 = await eq.apply_use(
            1, "bloomery_furnace", 400, process_id="smelt_bloomery", unit_index=1,
        )
        await s.commit()
        smelt1 = await svc.plan_goal(
            1, "bloom_iron", 1, "kg", {"grade": "bloom"}, ["iron_ok"],
            title="Smelt with remaining unit #2",
        )
        smelt1_sched = await svc.schedule_goal(smelt1["id"])
        smelt1_proc = await svc.process_due_operations(
            smelt1_sched["result"]["scheduled_end_minute"], commit=True
        )
        units_after_smelt1 = _units_snapshot(
            await eq.list_units(1, "bloomery_furnace")
        )

        # 3. Consume first bloom, break unit #2, then repair #1 and smelt again.
        await _consume_from_humans(s, humans, "bloom_iron", 1.0)
        u2 = await eq.get_state(1, "bloomery_furnace", 2)
        u2.condition = 21.0
        u2.status = "operational"
        await s.commit()
        break2 = await eq.apply_use(
            1, "bloomery_furnace", 520, process_id="smelt_bloomery", unit_index=2,
        )
        await s.commit()
        smelt2 = await svc.plan_goal(
            1, "bloom_iron", 1, "kg", {"grade": "bloom"}, ["iron_ok"],
            title="Smelt after both units broke",
        )
        repair_node = next(
            (n for n in smelt2["nodes"] if n["key"] == "repair:bloomery_furnace"),
            None,
        )
        repair_op = next(
            (op for op in smelt2["operations"] if op["action"] == "maintain_tool"),
            None,
        )
        smelt2_sched = await svc.schedule_goal(smelt2["id"])
        smelt2_proc = await svc.process_due_operations(
            smelt2_sched["result"]["scheduled_end_minute"], commit=True
        )
        units_final = _units_snapshot(await eq.list_units(1, "bloomery_furnace"))
        stocks_final = await svc._stock_map([h.id for h in humans])

        # Ledger/event summary.
        audit = await ledger.audit()
        event_rows = list((await s.execute(select(EventLog))).scalars().all())
        event_counts: dict[str, int] = {}
        for row in event_rows:
            event_counts[row.event_type] = event_counts.get(row.event_type, 0) + 1
        world_events = list((await s.execute(select(WorldEvent))).scalars().all())
        world_types = sorted({e.event_type for e in world_events})
        spare_txs = [
            tx for tx in (await s.execute(
                select(LedgerTransaction).where(LedgerTransaction.kind == "consumption")
            )).scalars().all()
            if (tx.meta or {}).get("maintenance") is True
        ]

        # 4. Catalog of tracked industrial machinery and steel hand tools.
        catalog = []
        for resource in TRACKED_EQUIPMENT:
            recipe = repair_recipe(resource)
            catalog.append({
                "resource": resource,
                "tracked": True,
                "wear_points_per_use": equipment_wear_points(resource),
                "repair_inputs": [
                    {"resource": i["resource"], "amount": i["amount"],
                     "unit": i["unit"]}
                    for i in (recipe or {}).get("inputs", [])
                ],
                "repair_elapsed_hours": (recipe or {}).get("elapsed_hours"),
                "repair_labor_hours": (recipe or {}).get("labor_hours"),
                "repair_method": (recipe or {}).get("method"),
            })

        return {
            "timestamp": datetime.utcnow().isoformat(),
            "world": "fresh temp SQLite world seeded from world_seed.json",
            "build": {
                "goal_id": build["id"],
                "status": (await svc.get_goal(build["id"]))["status"],
                "goals_verified": build_proc["goals_verified"],
                "units": units_after_build,
                "furnace_stock": round(stocks_after_build.get("bloomery_furnace", 0.0), 6),
            },
            "first_breakdown": {
                "usage": break1,
                "smelt_goal_id": smelt1["id"],
                "smelt_feasible": smelt1["report"]["feasible"],
                "repair_planned": "repair:bloomery_furnace" in smelt1["report"]["closure_node_keys"],
                "smelt_verified": smelt1["id"] in smelt1_proc["goals_verified"],
                "units": units_after_smelt1,
            },
            "second_breakdown_and_repair": {
                "usage": break2,
                "smelt_goal_id": smelt2["id"],
                "smelt_feasible": smelt2["report"]["feasible"],
                "repair_planned": repair_node is not None,
                "repair_target_unit": (
                    (repair_node or {}).get("extra_data", {}).get("unit_index")
                ),
                "repair_target_units": (
                    (repair_node or {}).get("extra_data", {}).get("unit_indices")
                ),
                "repair_unit_count": (
                    (repair_node or {}).get("extra_data", {}).get("unit_count")
                ),
                "repair_operation_unit": (
                    ((repair_op or {}).get("parameters") or {}).get("unit_index")
                ),
                "repair_operation_units": (
                    ((repair_op or {}).get("parameters") or {}).get("unit_indices")
                ),
                "repair_elapsed_hours": (
                    ((repair_op or {}).get("parameters") or {}).get("elapsed_minutes", 0) / 60.0
                ),
                "smelt_verified": smelt2["id"] in smelt2_proc["goals_verified"],
                "spare_part_consumption_transactions": len(spare_txs),
                "units": units_final,
                "furnace_stock": round(stocks_final.get("bloomery_furnace", 0.0), 6),
            },
            "events": {
                "event_log_counts": event_counts,
                "world_event_types": world_types,
            },
            "ledger": {
                "balanced": audit["balanced"],
                "production_transactions": audit["production_transactions"],
                "unproven_production": len(audit["unproven_production"]),
                "negative_accounts": len(audit["negative_accounts"]),
                "genesis_before": genesis_before,
                "genesis_after": await _genesis_count(s),
            },
            "equipment_catalog": {
                "tracked_count": len(TRACKED_EQUIPMENT),
                "wear_classes": EQUIPMENT_WEAR_CLASSES,
                "industrial_machines": sorted(INDUSTRIAL_EQUIPMENT_SPECS.keys()),
                "steel_hand_tools": ["steel_saw", "rivet_hammer"],
                "items": catalog,
                "parameter_count": len(PARAMETERS),
            },
        }
    finally:
        await s.close()
        await engine.dispose()


def write_reports(report: dict) -> None:
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    b = report["build"]
    f = report["first_breakdown"]
    s = report["second_breakdown_and_repair"]
    led = report["ledger"]
    cat = report["equipment_catalog"]
    lines = [
        "# Stage 25 demo: per-unit equipment reliability and industrial overhaul",
        "",
        f"Run at {report['timestamp']} on a {report['world']}.",
        "",
        "## Two independently tracked bloomery furnaces",
        "",
        f"- Build goal **{b['status']}**, stock **{b['furnace_stock']} piece**",
        f"- Units after build: {b['units']}",
        "",
        "## Breakdown of unit #1, smelt with unit #2",
        "",
        f"- Wear use: unit #{f['usage']['unit_index']} "
        f"{f['usage']['condition_before']} → {f['usage']['condition_after']} "
        f"(broken **{f['usage']['broken']}**)",
        f"- Smelt goal #{f['smelt_goal_id']}: feasible **{f['smelt_feasible']}**, "
        f"repair planned **{f['repair_planned']}**, verified **{f['smelt_verified']}**",
        f"- Units after smelt: {f['units']}",
        "",
        "## Both units broken, automatic batched repair of units #1 and #2",
        "",
        f"- Wear use: unit #{s['usage']['unit_index']} "
        f"{s['usage']['condition_before']} → {s['usage']['condition_after']} "
        f"(broken **{s['usage']['broken']}**)",
        f"- Smelt goal #{s['smelt_goal_id']}: feasible **{s['smelt_feasible']}**, "
        f"repair planned **{s['repair_planned']}** for units "
        f"**{s.get('repair_target_units') or [s['repair_target_unit']]}** "
        f"({s['repair_elapsed_hours']:.1f} h elapsed), "
        f"verified **{s['smelt_verified']}**",
        f"- Spare-part consumption transactions: "
        f"**{s['spare_part_consumption_transactions']}**; furnace stock "
        f"**{s['furnace_stock']} piece** (no duplicate unit minted)",
        f"- Final units: {s['units']}",
        "",
        "## Equipment catalog",
        "",
        f"- Tracked equipment types: **{cat['tracked_count']}** "
        f"(industrial machines {len(cat['industrial_machines'])}, "
        f"steel hand tools {cat['steel_hand_tools']})",
        f"- Wear classes: "
        f"{ {k: v['points_per_use'] for k, v in cat['wear_classes'].items()} }",
        f"- Parameter registry: **{cat['parameter_count']}** parameters",
        "",
        "## Events and ledger",
        "",
        f"- Event log counts: {report['events']['event_log_counts']}",
        f"- World event types: {report['events']['world_event_types']}",
        f"- Ledger balanced **{led['balanced']}**, production txs "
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
        "build": report["build"],
        "first_breakdown": report["first_breakdown"],
        "second_breakdown_and_repair": report["second_breakdown_and_repair"],
        "events": report["events"],
        "ledger": report["ledger"],
        "catalog": {
            "tracked_count": report["equipment_catalog"]["tracked_count"],
            "wear_classes": {
                k: v["points_per_use"]
                for k, v in report["equipment_catalog"]["wear_classes"].items()
            },
            "industrial_machines": report["equipment_catalog"]["industrial_machines"],
            "parameter_count": report["equipment_catalog"]["parameter_count"],
        },
    }, ensure_ascii=False, indent=2))
