"""Stage 21 demo: parallel DAG scheduling, executable research/logistics tasks
and automatic recovery (reschedule on actor death, replan on input deficit).

Each scenario runs in a fresh isolated seeded SQLite world. Due operations are
processed at their scheduled completion minutes with the same
`ProductionService.process_due_operations` call that `WorldService.advance_clock`
uses (the routine survival loop is skipped for speed; ledger conservation and
scheduling invariants are real).

Writes data/experiments/parallel_recovery_demo.{json,md}.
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
from app.services.ledger_service import LedgerService
from app.services.production_service import ProductionService
from app.services.world_service import WorldService

OUT_JSON = Path("data/experiments/parallel_recovery_demo.json")
OUT_MD = Path("data/experiments/parallel_recovery_demo.md")
AXE_REQ = {"handle_length_m": 0.45, "edge": "sharp", "binding": "secure"}
AXE_VER = ["edge_sharp", "binding_secure"]
SHOVEL_REQ = {
    "blade_size_mm": "200x280x2", "handle_material": "ash",
    "handle_length_m": 1.2, "rivet": "5x50mm", "mass_kg": "1.6-2.0",
    "edge": "sharp", "coating": "linseed_oil",
}
SHOVEL_VER = [
    "blade_geometry_ok", "handle_dimensions_ok", "rivet_locked",
    "total_mass_ok", "mass_balance_ok",
]


async def _new_world(prefix: str):
    tmp = tempfile.mkdtemp(prefix=prefix)
    engine = create_async_engine(f"sqlite+aiosqlite:///{os.path.join(tmp, 'demo.db')}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    s = Session()
    s.add(Agent(id=1, name="Controller One", topic="Anthropology", knowledge="k", memory=[]))
    await s.commit()
    await WorldService(s).seed_world()
    humans = list((await s.execute(select(Human).order_by(Human.id))).scalars().all())
    return engine, s, humans


async def _genesis_count(s: AsyncSession) -> int:
    return int((await s.execute(
        select(func.count(LedgerTransaction.id))
        .where(LedgerTransaction.kind == "genesis")
    )).scalar_one())


async def _ledger_summary(s: AsyncSession, genesis_before: int) -> dict:
    audit = await LedgerService(s).audit()
    return {
        "balanced": audit["balanced"],
        "production_transactions": audit["production_transactions"],
        "unproven_production": len(audit["unproven_production"]),
        "negative_accounts": len(audit["negative_accounts"]),
        "genesis_before": genesis_before,
        "genesis_after": await _genesis_count(s),
    }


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
        description=f"Stage 21 demo stock: {resource}", sim_minute=360,
        meta={"demo_delivery": resource},
    )
    await s.commit()


async def scenario_from_scratch() -> dict:
    engine, s, humans = await _new_world("world_stage21_scratch_")
    try:
        svc = ProductionService(s)
        ledger = LedgerService(s)
        planned = await svc.plan_goal(
            1, "shovel", 1, "piece", SHOVEL_REQ, SHOVEL_VER,
            title="Bayonet shovel (from scratch)",
        )
        task_ops = [
            op for op in planned["operations"]
            if op["action"] in ("research_assay", "transport_material")
        ]
        iron_dep = (await s.execute(
            select(ResourceDeposit).where(ResourceDeposit.resource_type == "iron")
            .order_by(ResourceDeposit.id).limit(1)
        )).scalar_one()
        iron_acc = await ledger.find_account("deposit", iron_dep.id, "iron")
        iron_before = float(iron_acc.balance or 0.0)
        extraction = next(
            op for op in planned["operations"]
            if op["process_id"] == "extract_iron_ore"
            and op["action"] == "extract_from_deposit"
        )
        genesis_before = await _genesis_count(s)
        scheduled = await svc.schedule_goal(planned["id"])
        end = scheduled["result"]["scheduled_end_minute"]
        proc = await svc.process_due_operations(end, commit=True)
        final = await svc.get_goal(planned["id"])
        await s.refresh(iron_acc)
        research = [n for n in final["nodes"] if n["kind"] == "research"]
        logistics = [n for n in final["nodes"] if n["kind"] == "logistics"]
        event_types = [e.event_type for e in
                       (await s.execute(select(EventLog))).scalars().all()]
        return {
            "plan": {
                "status": planned["status"], "feasible": planned["report"]["feasible"],
                "ready_to_execute": planned["report"]["ready_to_execute"],
                "nodes": len(planned["nodes"]), "edges": len(planned["edges"]),
                "operations": len(planned["operations"]),
                "research_operations": sum(
                    op["action"] == "research_assay" for op in task_ops
                ),
                "logistics_operations": sum(
                    op["action"] == "transport_material" for op in task_ops
                ),
                "processes": len(planned["report"]["closure_processes"]),
            },
            "schedule": {
                "status": scheduled["status"],
                "start_minute": scheduled["result"]["scheduled_start_minute"],
                "end_minute": end,
                "span_days": round((end - scheduled["result"]["scheduled_start_minute"]) / 1440, 1),
                "peak_concurrent_operations": scheduled["result"]["peak_concurrent_operations"],
                "work_blocks": len(scheduled["work_blocks"]),
            },
            "execution": {
                "goal_status": final["status"],
                "product_verified": final["report"]["product_verified"],
                "operations_completed": len(proc["completed_operations"]),
                "completed_operations": len(final["result"].get("operations") or []),
                "goals_verified": proc["goals_verified"],
                "goals_failed": proc["goals_failed"],
                "rescheduled_goals": proc["rescheduled_goals"],
                "replanned_goals": proc["replanned_goals"],
                "research": [{
                    "status": n["status"],
                    "measurements": n["extra_data"].get("research_result", {}).get("measurements"),
                    "uncertainty": n["extra_data"].get("research_result", {}).get("uncertainty"),
                } for n in research],
                "logistics": [{
                    "status": n["status"],
                    "resource": (n["extra_data"].get("delivery") or {}).get("resource"),
                    "amount": (n["extra_data"].get("delivery") or {}).get("amount"),
                    "distance_km": n["specification"].get("distance_km"),
                } for n in logistics],
                "iron_deposit_decrease": round(iron_before - float(iron_acc.balance or 0.0), 6),
                "iron_extraction_amount": round(float(extraction["parameters"]["amount"]), 6),
                "research_completed_events": event_types.count("production_research_completed"),
                "logistics_delivered_events": event_types.count("production_logistics_delivered"),
            },
            "ledger": await _ledger_summary(s, genesis_before),
        }
    finally:
        await s.close()
        await engine.dispose()


async def scenario_actor_death() -> dict:
    engine, s, humans = await _new_world("world_stage21_actor_")
    try:
        svc = ProductionService(s)
        planned = await svc.plan_goal(1, "stone_axe", 1, "piece", AXE_REQ, AXE_VER,
                                      title="Stone axe under actor loss")
        genesis_before = await _genesis_count(s)
        scheduled = await svc.schedule_goal(planned["id"])
        first = min(scheduled["operations"], key=lambda op: (op["ended_minute"], op["id"]))
        dead_id = first["actor_human_id"]
        dead = await s.get(Human, dead_id)
        dead_name = dead.name
        dead.alive = False
        await s.commit()
        first_due = first["ended_minute"]
        res = await svc.process_due_operations(first_due, commit=True)
        mid = await svc.get_goal(planned["id"])
        new_end = mid["result"].get("scheduled_end_minute")
        final_res = None
        if mid["status"] in ("scheduled", "in_progress"):
            final_res = await svc.process_due_operations(new_end, commit=True)
        final = await svc.get_goal(planned["id"])
        rescheduled_logs = len(list((await s.execute(
            select(EventLog).where(EventLog.event_type == "production_goal_rescheduled")
        )).scalars().all()))
        rescheduled_events = len(list((await s.execute(
            select(WorldEvent).where(WorldEvent.event_type == "production_goal_rescheduled")
        )).scalars().all()))
        return {
            "first_operation": {
                "process_id": first["process_id"], "action": first["action"],
                "started_minute": first["started_minute"], "ended_minute": first["ended_minute"],
                "actor_human_id": dead_id, "actor_name": dead_name,
            },
            "after_death_due": {
                "rescheduled_goals": res["rescheduled_goals"],
                "replanned_goals": res["replanned_goals"],
                "goals_failed": res["goals_failed"],
                "goal_status": mid["status"],
                "recovery_attempts": mid["result"].get("recovery_attempts"),
                "recovery_history": mid["result"].get("recovery_history"),
                "new_scheduled_end_minute": new_end,
            },
            "final": {
                "goal_status": final["status"],
                "product_verified": final["report"]["product_verified"],
                "goals_verified": (final_res or {}).get("goals_verified"),
                "goals_failed": (final_res or {}).get("goals_failed"),
                "dead_actor_retained": any(
                    op["actor_human_id"] == dead_id for op in final["operations"]
                ),
                "rescheduled_event_logs": rescheduled_logs,
                "rescheduled_world_events": rescheduled_events,
            },
            "ledger": await _ledger_summary(s, genesis_before),
        }
    finally:
        await s.close()
        await engine.dispose()


async def scenario_deficit_replan() -> dict:
    engine, s, humans = await _new_world("world_stage21_replan_")
    try:
        ledger = LedgerService(s)
        await _deliver(s, humans[0], "obsidian", 0.55)
        svc = ProductionService(s)
        planned = await svc.plan_goal(1, "stone_axe", 1, "piece", AXE_REQ, AXE_VER,
                                      title="Stone axe under obsidian deficit")
        original_processes = planned["report"]["closure_processes"]
        genesis_before = await _genesis_count(s)
        scheduled = await svc.schedule_goal(planned["id"])
        old_end = scheduled["result"]["scheduled_end_minute"]
        acc = await ledger.find_account("human", humans[0].id, "obsidian")
        await ledger.consume(acc.id, 0.55, description="External obsidian use",
                             sim_minute=365, initiator_agent_id=1)
        await s.commit()
        res = await svc.process_due_operations(old_end, commit=True)
        old = await svc.get_goal(planned["id"])
        new_id = old["result"].get("replanned_to_goal_id")
        new_goal = await svc.get_goal(new_id) if new_id else None
        final_res = None
        new_end = new_goal["result"].get("scheduled_end_minute") if new_goal else None
        if new_goal and new_end is not None and new_goal["status"] in ("scheduled", "in_progress"):
            final_res = await svc.process_due_operations(new_end, commit=True)
        final = await svc.get_goal(new_id) if new_id else None
        replan_logs = len(list((await s.execute(
            select(EventLog).where(EventLog.event_type == "production_goal_replanned")
        )).scalars().all()))
        return {
            "original_goal": {
                "id": planned["id"], "scheduled_end_minute": old_end,
                "processes": original_processes,
                "used_stored_obsidian": "gather_obsidian" not in original_processes,
            },
            "after_deficit": {
                "replanned_goals": res["replanned_goals"],
                "old_status": old["status"],
                "old_error": old["result"].get("error"),
                "replanned_to_goal_id": new_id,
                "recovery_history": old["result"].get("recovery_history"),
                "new_goal_status": new_goal["status"] if new_goal else None,
                "new_goal_feasible": new_goal["report"]["feasible"] if new_goal else None,
                "new_scheduled_end_minute": new_end,
                "new_processes": new_goal["report"]["closure_processes"] if new_goal else [],
            },
            "final": {
                "goal_id": new_id,
                "goal_status": final["status"] if final else None,
                "product_verified": final["report"]["product_verified"] if final else False,
                "goals_verified": (final_res or {}).get("goals_verified"),
                "goals_failed": (final_res or {}).get("goals_failed"),
                "replanned_from_goal_id": final["result"].get("replanned_from_goal_id") if final else None,
                "replan_event_logs": replan_logs,
            },
            "ledger": await _ledger_summary(s, genesis_before),
        }
    finally:
        await s.close()
        await engine.dispose()


async def run_demo() -> dict:
    return {
        "timestamp": datetime.utcnow().isoformat(),
        "world": "fresh temp SQLite world seeded from app/assets/geo/world_seed.json",
        "from_scratch_shovel": await scenario_from_scratch(),
        "actor_death_reschedule": await scenario_actor_death(),
        "deficit_replan": await scenario_deficit_replan(),
    }


def write_reports(report: dict) -> None:
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    scratch = report["from_scratch_shovel"]
    death = report["actor_death_reschedule"]
    replan = report["deficit_replan"]
    lines = [
        "# Stage 21 demo: parallel scheduling, executable tasks and automatic recovery",
        "",
        f"Run at {report['timestamp']} on a {report['world']}.",
        "",
        "## From-scratch shovel (research + logistics as executable operations)",
        "",
        f"- Plan: {scratch['plan']['nodes']} nodes / {scratch['plan']['edges']} edges / "
        f"{scratch['plan']['operations']} atomic ops, feasible **{scratch['plan']['feasible']}**, "
        f"ready **{scratch['plan']['ready_to_execute']}**",
        f"- Task ops: {scratch['plan']['research_operations']} research assay, "
        f"{scratch['plan']['logistics_operations']} transport trips",
        f"- Parallel schedule: **{scratch['schedule']['peak_concurrent_operations']}** concurrent "
        f"operations peak, {scratch['schedule']['work_blocks']} work blocks, "
        f"{scratch['schedule']['span_days']} simulated days "
        f"({scratch['schedule']['start_minute']} → {scratch['schedule']['end_minute']})",
        f"- Execution: goal **{scratch['execution']['goal_status']}**, product verified "
        f"**{scratch['execution']['product_verified']}**, "
        f"{scratch['execution']['completed_operations']} ops processed",
        f"- Research: {scratch['execution']['research']}",
        f"- Logistics delivered: {len(scratch['execution']['logistics'])} trips; "
        f"iron deposit decreased {scratch['execution']['iron_deposit_decrease']} kg vs "
        f"extraction {scratch['execution']['iron_extraction_amount']} kg (moved once)",
        f"- Ledger: balanced **{scratch['ledger']['balanced']}**, production txs "
        f"**{scratch['ledger']['production_transactions']}**, unproven "
        f"**{scratch['ledger']['unproven_production']}**, genesis "
        f"**{scratch['ledger']['genesis_before']} → {scratch['ledger']['genesis_after']}**",
        "",
        "## Actor death during scheduled work",
        "",
        f"- First operation `{death['first_operation']['process_id']}` "
        f"(actor #{death['first_operation']['actor_human_id']} "
        f"{death['first_operation']['actor_name']}) lost its actor before completion",
        f"- Recovery: rescheduled goals **{death['after_death_due']['rescheduled_goals']}**, "
        f"attempts {death['after_death_due']['recovery_attempts']}, new end "
        f"{death['after_death_due']['new_scheduled_end_minute']}",
        f"- Final: goal **{death['final']['goal_status']}**, product verified "
        f"**{death['final']['product_verified']}**, dead actor retained "
        f"**{death['final']['dead_actor_retained']}**, rescheduled event logs "
        f"{death['final']['rescheduled_event_logs']}",
        f"- Ledger: balanced **{death['ledger']['balanced']}**, genesis "
        f"**{death['ledger']['genesis_before']} → {death['ledger']['genesis_after']}**",
        "",
        "## Obsidian deficit after scheduling",
        "",
        f"- Original goal #{replan['original_goal']['id']} used stored obsidian: "
        f"**{replan['original_goal']['used_stored_obsidian']}**; scheduled end "
        f"{replan['original_goal']['scheduled_end_minute']}",
        f"- External use removed the stock → old goal **{replan['after_deficit']['old_status']}**, "
        f"new goal #{replan['after_deficit']['replanned_to_goal_id']} "
        f"({replan['after_deficit']['new_goal_status']}, feasible "
        f"{replan['after_deficit']['new_goal_feasible']})",
        f"- Error: {replan['after_deficit']['old_error']}",
        f"- New plan includes `gather_obsidian`: "
        f"**{'gather_obsidian' in replan['after_deficit']['new_processes']}**",
        f"- Final new goal: **{replan['final']['goal_status']}**, product verified "
        f"**{replan['final']['product_verified']}**, verified list "
        f"**{replan['final']['goals_verified']}**",
        f"- Ledger: balanced **{replan['ledger']['balanced']}**, genesis "
        f"**{replan['ledger']['genesis_before']} → {replan['ledger']['genesis_after']}**, "
        f"unproven **{replan['ledger']['unproven_production']}**",
        "",
    ]
    OUT_MD.write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    report = asyncio.run(run_demo())
    write_reports(report)
    print(f"Saved {OUT_JSON} and {OUT_MD}")
    print(json.dumps({
        "from_scratch": {
            "plan": report["from_scratch_shovel"]["plan"],
            "schedule": report["from_scratch_shovel"]["schedule"],
            "execution": {
                k: report["from_scratch_shovel"]["execution"][k]
                for k in ("goal_status", "product_verified", "operations_completed")
            },
            "ledger": report["from_scratch_shovel"]["ledger"],
        },
        "actor_death": report["actor_death_reschedule"]["final"],
        "deficit_replan": {
            "old_status": report["deficit_replan"]["after_deficit"]["old_status"],
            "new_goal": report["deficit_replan"]["after_deficit"]["replanned_to_goal_id"],
            "final": report["deficit_replan"]["final"],
            "ledger": report["deficit_replan"]["ledger"],
        },
    }, ensure_ascii=False, indent=2))
