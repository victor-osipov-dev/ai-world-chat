"""Stage 23 demo: production/equipment events become agent-visible context.

Runs a real Stage 22 breakdown/replan flow, then captures the controller's
PRODUCTION, EQUIPMENT AND PENDING EVENTS prompt block before and after event
processing. Shows that the woken agent sees equipment_broken and
production_goal_replanned with concrete goal IDs/reasons, its production goals
and equipment condition, and that processed events stay visible as recent
history.

Writes data/experiments/event_awareness_demo.{json,md}.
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

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models.models import (
    Agent, Base, Human, ResourceDeposit, SimulationState,
)
from app.services.agent_service import AgentService
from app.services.equipment_service import EquipmentService
from app.services.ledger_service import LedgerService
from app.services.production_service import ProductionService
from app.services.world_service import WorldService

OUT_JSON = Path("data/experiments/event_awareness_demo.json")
OUT_MD = Path("data/experiments/event_awareness_demo.md")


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
        description=f"Stage 23 demo stock: {resource}", sim_minute=360,
        meta={"demo_stock": resource},
    )
    await s.commit()


async def run_demo() -> dict:
    tmp = tempfile.mkdtemp(prefix="world_stage23_")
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
        for resource, qty in (
            ("clay", 500.0), ("cobble", 300.0), ("iron", 10.0),
            ("limestone", 5.0), ("timber", 0.5),
        ):
            await _deliver(s, humans[0], resource, qty)
        svc = ProductionService(s)
        state = (await s.execute(select(SimulationState).limit(1))).scalar_one()

        build = await svc.plan_goal(
            1, "bloomery_furnace", 1, "piece",
            {"type": "clay_stone_bloomery"}, ["structure_ok"],
            title="Build clay-and-stone bloomery",
        )
        build_sched = await svc.schedule_goal(build["id"])
        await svc.process_due_operations(
            build_sched["result"]["scheduled_end_minute"], commit=True
        )
        smelt = await svc.plan_goal(
            1, "bloom_iron", 1, "kg", {"grade": "bloom"}, ["iron_ok"],
            title="Smelt one bloom",
        )
        smelt_sched = await svc.schedule_goal(smelt["id"])
        old_end = smelt_sched["result"]["scheduled_end_minute"]
        furnace = await EquipmentService(s).get_state(1, "bloomery_furnace")
        furnace.condition = 21.0
        furnace.status = "operational"
        await s.commit()
        # Advance the world clock to the scheduled completion minute as the
        # live scheduler does before processing due operations.
        state.world_minute = int(old_end)
        await s.commit()
        proc = await svc.process_due_operations(old_end, commit=True)
        old_goal = await svc.get_goal(smelt["id"])
        new_id = old_goal["result"].get("replanned_to_goal_id")

        agent = await s.get(Agent, 1)
        prompt_before_mark = await AgentService(s)._production_events_block(
            agent, int(old_end)
        )
        world = WorldService(s)
        marked = await world.mark_events_processed(1, int(old_end))
        await s.commit()
        prompt_after_mark = await AgentService(s)._production_events_block(
            agent, int(old_end)
        )
        # A direct snapshot of the actual full prompt section for the report.
        sim_block = await AgentService(s)._simulation_block(agent)
        return {
            "timestamp": datetime.utcnow().isoformat(),
            "world": "fresh temp SQLite world seeded from app/assets/geo/world_seed.json",
            "breakdown_flow": {
                "build_goal_id": build["id"],
                "old_smelt_goal_id": smelt["id"],
                "old_goal_status": old_goal["status"],
                "old_goal_error": old_goal["result"].get("error"),
                "new_goal_id": new_id,
                "replanned_goals": proc["replanned_goals"],
            },
            "prompt_before_processing": prompt_before_mark,
            "events_marked_processed": marked,
            "prompt_after_processing": prompt_after_mark,
            "full_simulation_block_contains_events": (
                "PRODUCTION, EQUIPMENT AND PENDING EVENTS" in sim_block
                and "equipment_broken" in sim_block
            ),
        }
    finally:
        await s.close()
        await engine.dispose()


def write_reports(report: dict) -> None:
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    flow = report["breakdown_flow"]
    lines = [
        "# Stage 23 demo: production/equipment events in the agent prompt",
        "",
        f"Run at {report['timestamp']} on a {report['world']}.",
        "",
        "## Real breakdown flow",
        "",
        f"- Build goal #{flow['build_goal_id']} verified; smelt goal "
        f"#{flow['old_smelt_goal_id']} -> **{flow['old_goal_status']}** -> "
        f"replanned goal #{flow['new_goal_id']}",
        f"- Error shown to controller: {flow['old_goal_error']}",
        "",
        "## Prompt block BEFORE marking events processed",
        "",
        "```text",
        report["prompt_before_processing"],
        "```",
        "",
        f"Events marked processed by `mark_events_processed`: **{report['events_marked_processed']}**",
        "",
        "## Prompt block AFTER processing (history retained)",
        "",
        "```text",
        report["prompt_after_processing"],
        "```",
        "",
        f"- Full simulation block contains events: "
        f"**{report['full_simulation_block_contains_events']}**",
        "",
    ]
    OUT_MD.write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    report = asyncio.run(run_demo())
    write_reports(report)
    print(f"Saved {OUT_JSON} and {OUT_MD}")
    print(report["prompt_before_processing"])
