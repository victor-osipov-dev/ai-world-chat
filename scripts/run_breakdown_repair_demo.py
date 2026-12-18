"""Stage 22 demo: equipment condition, wear, breakdown, ledgered repair and
automatic replanning.

Fresh isolated seeded world with raw materials delivered through the ledger.
1. Builds a clay-and-stone bloomery furnace (EquipmentState condition 100).
2. Schedules a bloom-iron smelt, sets furnace condition to 21 (one more use
   crosses the critical threshold of 20), and processes the scheduled completion.
   The smelt breaks the furnace; automatic recovery replans the goal, the new
   plan includes `repair:bloomery_furnace`, consumes clay/cobble spare parts
   through ledger consumption transactions, repairs the furnace and completes
   the smelt.
3. Reports conditions, event logs, spare-part consumption, and ledger invariants.

Writes data/experiments/breakdown_repair_demo.{json,md}.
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
    Agent, Base, EventLog, Human, LedgerTransaction, ResourceDeposit, WorldEvent,
)
from app.services.equipment_service import EquipmentService
from app.services.ledger_service import LedgerService
from app.services.production_service import ProductionService
from app.services.world_service import WorldService

OUT_JSON = Path("data/experiments/breakdown_repair_demo.json")
OUT_MD = Path("data/experiments/breakdown_repair_demo.md")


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
        description=f"Stage 22 demo stock: {resource}", sim_minute=360,
        meta={"demo_stock": resource},
    )
    await s.commit()


async def _community_balance(s: AsyncSession, humans: list[Human],
                             resource: str) -> float:
    ledger = LedgerService(s)
    total = 0.0
    for human in humans:
        bal = await ledger.account_balances("human", human.id)
        total += bal.get(resource, {}).get("balance", 0.0)
    return round(total, 6)


async def _genesis_count(s: AsyncSession) -> int:
    return int((await s.execute(
        select(func.count(LedgerTransaction.id))
        .where(LedgerTransaction.kind == "genesis")
    )).scalar_one())


async def run_demo() -> dict:
    tmp = tempfile.mkdtemp(prefix="world_stage22_")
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
            ("clay", 500.0), ("cobble", 300.0), ("iron", 10.0),
            ("limestone", 5.0), ("timber", 0.5),
        ):
            await _deliver(s, human, resource, qty)
        ledger = LedgerService(s)
        equips = EquipmentService(s)
        svc = ProductionService(s)
        genesis_before = await _genesis_count(s)
        clay_before_all = await _community_balance(s, humans, "clay")
        cobble_before_all = await _community_balance(s, humans, "cobble")

        # 1. Build the furnace through the real production goal.
        build_goal = await svc.plan_goal(
            1, "bloomery_furnace", 1, "piece",
            {"type": "clay_stone_bloomery"}, ["structure_ok"],
            title="Build clay-and-stone bloomery",
        )
        build_sched = await svc.schedule_goal(build_goal["id"])
        build_proc = await svc.process_due_operations(
            build_sched["result"]["scheduled_end_minute"], commit=True
        )
        built = await svc.get_goal(build_goal["id"])
        state_after_build = await equips.list_states(1)

        # 2. Prepare a smelt goal, then wear the furnace to condition 21 so the
        #    next production use (wear 2 points) breaks it.
        smelt_goal = await svc.plan_goal(
            1, "bloom_iron", 1, "kg", {"grade": "bloom"}, ["iron_ok"],
            title="Smelt one bloom (furnace will break)",
        )
        smelt_sched = await svc.schedule_goal(smelt_goal["id"])
        old_end = smelt_sched["result"]["scheduled_end_minute"]
        furnace_state = await equips.get_state(1, "bloomery_furnace")
        furnace_state.condition = 21.0
        furnace_state.status = "operational"
        await s.commit()

        breakdown_proc = await svc.process_due_operations(old_end, commit=True)
        old_goal = await svc.get_goal(smelt_goal["id"])
        new_id = old_goal["result"].get("replanned_to_goal_id")
        state_after_breakdown = (await equips.list_states(1))[0]
        new_goal = await svc.get_goal(new_id) if new_id else None

        # 3. Process the replanned goal: repair first, then smelt.
        new_proc = None
        if new_goal is not None and new_goal["status"] in ("scheduled", "in_progress"):
            new_proc = await svc.process_due_operations(
                new_goal["result"]["scheduled_end_minute"], commit=True
            )
        final = await svc.get_goal(new_id) if new_id else None
        state_final = (await equips.list_states(1))[0]
        clay_after_all = await _community_balance(s, humans, "clay")
        cobble_after_all = await _community_balance(s, humans, "cobble")
        logs = list((await s.execute(select(EventLog))).scalars().all())
        event_types = [e.event_type for e in logs]
        world_events = list((await s.execute(
            select(WorldEvent).where(WorldEvent.event_type.in_(
                ("equipment_broken", "equipment_repaired",
                 "production_goal_replanned")
            ))
        )).scalars().all())
        audit = await ledger.audit()
        return {
            "timestamp": datetime.utcnow().isoformat(),
            "world": "fresh temp SQLite world seeded from app/assets/geo/world_seed.json",
            "build": {
                "goal_id": build_goal["id"],
                "status": built["status"],
                "goals_verified": build_proc["goals_verified"],
                "scheduled_end_minute": build_sched["result"]["scheduled_end_minute"],
                "equipment_after_build": state_after_build,
            },
            "breakdown": {
                "old_goal_id": smelt_goal["id"],
                "old_scheduled_end_minute": old_end,
                "condition_before_use": 21.0,
                "process_due": {
                    "goals_verified": breakdown_proc["goals_verified"],
                    "goals_failed": breakdown_proc["goals_failed"],
                    "replanned_goals": breakdown_proc["replanned_goals"],
                },
                "old_goal_status": old_goal["status"],
                "old_goal_error": old_goal["result"].get("error"),
                "equipment_after_breakdown": state_after_breakdown,
                "new_goal_id": new_id,
                "new_goal_status": new_goal["status"] if new_goal else None,
                "new_goal_processes": new_goal["report"]["closure_processes"] if new_goal else [],
                "new_goal_repair_tasks": [
                    {"key": n["key"], "status": n["status"]}
                    for n in (new_goal["nodes"] if new_goal else [])
                    if n["kind"] == "repair"
                ],
                "new_scheduled_end_minute": (
                    new_goal["result"].get("scheduled_end_minute") if new_goal else None
                ),
            },
            "repair_and_finish": {
                "goals_verified": (new_proc or {}).get("goals_verified"),
                "goals_failed": (new_proc or {}).get("goals_failed"),
                "final_goal_status": final["status"] if final else None,
                "final_product_verified": (
                    final["report"]["product_verified"] if final else False
                ),
                "equipment_final": state_final,
                "clay_consumed": round(clay_before_all - clay_after_all, 6),
                "cobble_consumed": round(cobble_before_all - cobble_after_all, 6),
                "event_counts": {
                    key: event_types.count(key)
                    for key in (
                        "equipment_broken", "equipment_repaired",
                        "production_goal_replanned", "equipment_broken",
                    )
                },
                "world_event_types": sorted({e.event_type for e in world_events}),
            },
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
    build = report["build"]
    br = report["breakdown"]
    finish = report["repair_and_finish"]
    led = report["ledger"]
    lines = [
        "# Stage 22 demo: equipment wear, breakdown, ledgered repair and auto-replan",
        "",
        f"Run at {report['timestamp']} on a {report['world']}.",
        "",
        "## Build furnace through a real goal",
        "",
        f"- Goal #{build['goal_id']}: **{build['status']}**, verified **{build['goals_verified']}**",
        f"- Equipment after build: `{build['equipment_after_build']}`",
        "",
        "## Breakdown during scheduled smelt (condition 21, wear 2 → 19 ≤ 20)",
        "",
        f"- Old goal #{br['old_goal_id']} scheduled end {br['old_scheduled_end_minute']}: "
        f"status **{br['old_goal_status']}**, error: {br['old_goal_error']}",
        f"- Process due: replanned **{br['process_due']['replanned_goals']}**, "
        f"failed **{br['process_due']['goals_failed']}**",
        f"- Equipment at breakdown: `{br['equipment_after_breakdown']}`",
        f"- New goal #{br['new_goal_id']}: {br['new_goal_status']}; repair tasks "
        f"{br['new_goal_repair_tasks']}; new end {br['new_scheduled_end_minute']}",
        "",
        "## Repair and completion",
        "",
        f"- New goal verified: **{finish['goals_verified']}**, failed **{finish['goals_failed']}**, "
        f"final status **{finish['final_goal_status']}**, product verified "
        f"**{finish['final_product_verified']}**",
        f"- Equipment final: `{finish['equipment_final']}`",
        f"- Spare parts consumed via ledger: clay **{finish['clay_consumed']} kg**, "
        f"cobble **{finish['cobble_consumed']} kg**",
        f"- Events: {finish['event_counts']}; world events: {finish['world_event_types']}",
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
        "build": report["build"],
        "breakdown": report["breakdown"],
        "finish": report["repair_and_finish"],
        "ledger": report["ledger"],
    }, ensure_ascii=False, indent=2))
