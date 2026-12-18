"""Stage 27 demo: real-LLM equipment breakdown -> wake -> concrete action.

Runs a real Stage 22 breakdown/replan flow in an isolated fresh world, then
lets the live Scheduler wake the controller through the pending WorldEvent
queue and asks the configured LLM (OpenCode Go `subq-savant-1.4-free`) to act.
The script records the event journal before/after, the prompt block, the raw
model output, any `[[PRODUCE]]` / `[[DELEGATE]]` actions that were executed,
the resulting production goals, and the ledger audit.

Writes data/experiments/llm_breakdown_wake_demo.{json,md}.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings
from app.models.models import (
    Agent, Agreement, Base, EventLog, Human, Message, ProductionGoal,
    ResourceDeposit, SimulationState, WorldEvent,
)
from app.services.agent_service import AgentService
from app.services.equipment_service import EquipmentService
from app.services.event_journal_service import EventJournalService
from app.services.ledger_service import LedgerService
from app.services.llm_service import llm_service
from app.services.production_service import ProductionService
from app.services.scheduler import Scheduler
from app.services.world_service import WorldService

OUT_JSON = Path("data/experiments/llm_breakdown_wake_demo.json")
OUT_MD = Path("data/experiments/llm_breakdown_wake_demo.md")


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
        description=f"Stage 27 demo stock: {resource}", sim_minute=360,
        meta={"demo_stock": resource},
    )
    await s.commit()


async def _genesis_count(s: AsyncSession) -> int:
    from sqlalchemy import func
    from app.models.models import LedgerTransaction
    return int((await s.execute(
        select(func.count(LedgerTransaction.id))
        .where(LedgerTransaction.kind == "genesis")
    )).scalar_one())


async def run_demo(max_tokens: int | None = None) -> dict:
    tmp = tempfile.mkdtemp(prefix="world_stage27_llm_")
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{os.path.join(tmp, 'demo.db')}"
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    s = Session()
    try:
        s.add(Agent(id=1, name="Controller One", topic="Anthropology",
                    knowledge="Omo subsistence and early metallurgy.", memory=[]))
        await s.commit()
        await WorldService(s).seed_world()
        humans = list((await s.execute(
            select(Human).order_by(Human.id)
        )).scalars().all())
        for resource, qty in (
            ("clay", 500.0), ("cobble", 300.0), ("iron", 10.0),
            ("limestone", 5.0), ("timber", 0.5),
        ):
            await _deliver(s, humans[0], resource, qty)
        svc = ProductionService(s)
        state = (await s.execute(select(SimulationState).limit(1))).scalar_one()
        genesis_before = await _genesis_count(s)

        # Real closed production flow: build the bloomery, schedule a smelt,
        # wear it to the edge, then let the scheduled operation break it and
        # trigger automatic replanning + pending controller events.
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
        old_end = int(smelt_sched["result"]["scheduled_end_minute"])
        furnace = await EquipmentService(s).get_state(1, "bloomery_furnace")
        furnace.condition = 21.0
        furnace.status = "operational"
        await s.commit()
        state.world_minute = old_end
        await s.commit()
        proc = await svc.process_due_operations(old_end, commit=True)
        old_goal = await svc.get_goal(smelt["id"])
        new_goal_id = old_goal["result"].get("replanned_to_goal_id")

        journal = EventJournalService(s)
        journal_before = await journal.journal(1, status="pending", limit=20)
        agent = await s.get(Agent, 1)
        prompt_block_before = await AgentService(s)._production_events_block(
            agent, int(old_end)
        )
        goal_ids_before_wake = {
            int(x) for x in (await s.execute(select(ProductionGoal.id))).scalars().all()
        }

        # Real live wake: Scheduler._tick advances the clock, sees the pending
        # wake event, selects the controller and runs AgentService with the
        # real configured LLM, then marks the events processed.
        random.seed(42)
        old_messages_per_tick = settings.messages_per_tick
        old_sim_minutes = settings.sim_minutes_per_tick
        settings.messages_per_tick = 1
        settings.sim_minutes_per_tick = 1
        captured: list[dict] = []
        captured_actions: list[dict] = []
        original_generate_stream = llm_service.generate_stream
        original_think_and_respond = AgentService.think_and_respond

        async def recording_generate_stream(system_prompt=None, messages=None,
                                            max_tokens=None, on_delta=None):
            started = time.monotonic()
            text = await original_generate_stream(
                system_prompt=system_prompt, messages=messages,
                max_tokens=max_tokens or max_tokens_requested, on_delta=None,
            )
            captured.append({
                "latency_seconds": round(time.monotonic() - started, 2),
                "system_prompt_chars": len(system_prompt or ""),
                "messages_chars": sum(len(m.get("content") or "") for m in (messages or [])),
                "max_tokens": max_tokens or max_tokens_requested,
                "raw_output": text,
            })
            if on_delta:
                on_delta(text)
            return text

        async def recording_think(service_self, agent_arg):
            action = await original_think_and_respond(service_self, agent_arg)
            captured_actions.append(action or {})
            return action

        max_tokens_requested = max_tokens
        llm_service.generate_stream = recording_generate_stream
        AgentService.think_and_respond = recording_think
        try:
            tick_started = time.monotonic()
            await Scheduler()._tick(s)
            tick_seconds = round(time.monotonic() - tick_started, 2)
        finally:
            llm_service.generate_stream = original_generate_stream
            AgentService.think_and_respond = original_think_and_respond
            settings.messages_per_tick = old_messages_per_tick
            settings.sim_minutes_per_tick = old_sim_minutes
            await s.commit()

        await s.refresh(agent)
        journal_after = await journal.journal(1, status="all", limit=20)
        journal_after_pending = await journal.journal(1, status="pending", limit=20)
        prompt_block_after = await AgentService(s)._production_events_block(
            agent, int((await s.execute(select(SimulationState).limit(1))).scalar_one().world_minute)
        )
        new_goals = list((await s.execute(
            select(ProductionGoal)
            .where(ProductionGoal.id.notin_(goal_ids_before_wake))
            .order_by(ProductionGoal.id)
        )).scalars().all())
        new_goals_data = []
        for goal in new_goals:
            details = await svc.get_goal(goal.id)
            new_goals_data.append({
                "id": goal.id,
                "title": goal.title,
                "output_resource": goal.output_resource,
                "output_quantity": goal.output_quantity,
                "output_unit": goal.output_unit,
                "status": goal.status,
                "feasible": bool((goal.feasibility or {}).get("feasible")),
                "blockers": list((goal.feasibility or {}).get("blockers") or [])[:5],
            })
        agreements = list((await s.execute(
            select(Agreement).order_by(Agreement.id)
        )).scalars().all())
        delegation_rows = [
            {
                "id": a.id, "title": a.title,
                "kind": (a.terms or {}).get("kind"),
                "status": (a.terms or {}).get("status"),
                "supplier": (a.terms or {}).get("supplier_agent_name"),
                "output_resource": (a.terms or {}).get("output_resource"),
                "goal_id": (a.terms or {}).get("goal_id"),
            }
            for a in agreements
            if (a.terms or {}).get("kind") == "production_task"
        ]
        messages_after = list((await s.execute(
            select(Message).order_by(Message.id.desc()).limit(5)
        )).scalars().all())
        messages_data = [
            {"id": m.id, "sender_id": m.sender_id, "content": (m.content or "")[:1000]}
            for m in reversed(messages_after)
        ]
        logs = list((await s.execute(
            select(EventLog).where(EventLog.event_type.in_((
                "agent_action", "event_agent_activated",
                "production_goal_replanned", "equipment_broken",
                "production_goal_scheduled",
            ))).order_by(EventLog.id)
        )).scalars().all())
        relevant_logs = [
            {"id": x.id, "event_type": x.event_type, "agent_id": x.agent_id,
             "payload": x.payload or {}}
            for x in logs[-30:]
        ]
        audit = await LedgerService(s).audit()
        genesis_after = await _genesis_count(s)
        wake_action = captured_actions[-1] if captured_actions else {}
        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "model": llm_service.current_model_name(),
            "provider": llm_service.provider_name(),
            "world": "fresh temp SQLite world seeded from app/assets/geo/world_seed.json",
            "breakdown_flow": {
                "build_goal_id": build["id"],
                "smelt_goal_id": smelt["id"],
                "replanned_goal_id": new_goal_id,
                "old_goal_status": old_goal["status"],
                "old_goal_error": old_goal["result"].get("error"),
                "replanned_goals": proc.get("replanned_goals"),
                "replanned_event_count": len(proc.get("replanned_goals") or []),
            },
            "journal_before": journal_before,
            "prompt_before_processing": prompt_block_before,
            "wake": {
                "tick_seconds": tick_seconds,
                "llm_calls": captured,
                "output": captured[-1]["raw_output"] if captured else "",
                "action_type": wake_action.get("type"),
                "production_actions": wake_action.get("production_actions") or [],
                "delegation_actions": wake_action.get("delegation_actions") or [],
                "contract_actions": wake_action.get("contract_actions") or [],
                "order_actions": wake_action.get("order_actions") or [],
                "news_actions": wake_action.get("news_actions") or [],
                "world_orders": wake_action.get("world_orders") or [],
                "travel_orders": wake_action.get("travel_orders") or [],
                "focus_actions": wake_action.get("focus_actions") or [],
                "insight": wake_action.get("insight"),
                "memory_added": wake_action.get("memory_added"),
                "new_goals": new_goals_data,
                "delegations": delegation_rows,
                "messages": messages_data,
                "journal_after": journal_after_pending["summary"],
                "journal_after_all_total": journal_after["total"],
                "prompt_after_processing": prompt_block_after,
                "relevant_logs": relevant_logs,
            },
            "conservation": {
                "balanced": bool(audit.get("balanced")),
                "unproven_production": len(audit.get("unproven_production") or []),
                "negative_accounts": len(audit.get("negative_accounts") or []),
                "genesis_before": genesis_before,
                "genesis_after": genesis_after,
                "genesis_unchanged": genesis_before == genesis_after,
            },
        }
    finally:
        await s.close()
        await engine.dispose()


def write_reports(report: dict) -> None:
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    flow = report["breakdown_flow"]
    wake = report["wake"]
    before = report["journal_before"]["summary"]
    after = wake["journal_after"]
    lines = [
        "# Stage 27 demo: real-LLM breakdown -> wake -> concrete action",
        "",
        f"Model `{report['model']}` via `{report['provider']}` at "
        f"{report['generated_at']} on a {report['world']}.",
        "",
        "## Real breakdown flow",
        "",
        f"- Build goal #{flow['build_goal_id']} verified; smelt goal "
        f"#{flow['smelt_goal_id']} -> **{flow['old_goal_status']}** -> "
        f"replanned goal #{flow['replanned_goal_id']}",
        f"- Error: {flow['old_goal_error']}",
        f"- Event journal before wake: **{before['pending_count']} pending** "
        f"({before['pending_by_type']}), minutes "
        f"{before['earliest_pending_minute']}-{before['latest_pending_minute']}",
        "",
        "## Prompt block before wake",
        "",
        "```text",
        report["prompt_before_processing"],
        "```",
        "",
        f"## Live scheduler wake (tick {wake['tick_seconds']} s, "
        f"{len(wake['llm_calls'])} LLM call(s))",
        "",
    ]
    for i, call in enumerate(wake["llm_calls"], 1):
        lines += [
            f"### LLM call {i}: {call['latency_seconds']} s, "
            f"{call['system_prompt_chars']} system prompt chars",
            "",
            "```text",
            call["raw_output"],
            "```",
            "",
        ]
    goals = wake.get("new_goals") or []
    lines += ["## Executed state changes", ""]
    if wake.get("production_actions"):
        for pa in wake["production_actions"]:
            if pa.get("ok"):
                lines.append(
                    f"- PRODUCE accepted: goal #{pa.get('goal_id')} "
                    f"'{pa.get('title')}' feasible={pa.get('feasible')} "
                    f"status={pa.get('status')}"
                )
            else:
                lines.append(
                    f"- PRODUCE rejected honestly: '{pa.get('title')}' "
                    f"error: {pa.get('error')}"
                )
    if wake.get("delegation_actions"):
        for da in wake["delegation_actions"]:
            lines.append(f"- DELEGATE result: {da}")
    world_orders = wake.get("world_orders") or []
    if world_orders:
        for wo in world_orders:
            if isinstance(wo, dict):
                lines.append(
                    f"- World order: {wo.get('action') or wo.get('kind') or 'plan'} "
                    f"human={wo.get('human') or wo.get('human_id') or ''} "
                    f"ok={wo.get('ok', True)}"
                )
            else:
                lines.append(f"- World order: {wo}")
    focus_actions = wake.get("focus_actions") or []
    if focus_actions:
        for fa in focus_actions:
            if isinstance(fa, dict):
                lines.append(
                    f"- Focus: {fa.get('kind')} = {fa.get('focus') or fa.get('text') or ''} "
                    f"(ok={fa.get('ok', True)})"
                )
            else:
                lines.append(f"- Focus: {fa}")
    if wake.get("insight"):
        lines.append(f"- Insight: {wake['insight']}")
    if goals:
        for g in goals:
            lines.append(
                f"- Production goal #{g['id']} '{g['title']}': "
                f"{g['output_quantity']:g} {g['output_unit']} {g['output_resource']} "
                f"status **{g['status']}**, feasible={g['feasible']}"
                + (f", blockers={g['blockers']}" if g["blockers"] else "")
            )
    else:
        lines.append("- No production goal was created by the wake turn.")
    if wake.get("delegations"):
        for d in wake["delegations"]:
            lines.append(
                f"- Delegated production contract #{d['id']} '{d['title']}': "
                f"{d['output_resource']} -> {d['supplier']} "
                f"[{d['kind']}:{d['status']}]"
            )
    else:
        lines.append("- No delegation contract was created by the wake turn.")
    lines += [
        f"- Pending events after wake: **{after['pending_count']}**; "
        f"processed {after['processed_count']} of {after['total_count']}.",
        "",
        "## Prompt block after wake (events now in recent history)",
        "",
        "```text",
        wake["prompt_after_processing"],
        "```",
        "",
        "## Conservation",
        "",
        f"- Ledger balanced: **{report['conservation']['balanced']}**; "
        f"unproven production: {report['conservation']['unproven_production']}; "
        f"negative accounts: {report['conservation']['negative_accounts']}; "
        f"genesis {report['conservation']['genesis_before']} -> "
        f"{report['conservation']['genesis_after']} "
        f"(unchanged={report['conservation']['genesis_unchanged']}).",
        "",
    ]
    OUT_MD.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-tokens", type=int, default=None)
    args = parser.parse_args()
    os.environ.setdefault("LLM_PROVIDER", "opencode")
    report = asyncio.run(run_demo(args.max_tokens))
    write_reports(report)
    print(f"Saved {OUT_JSON} and {OUT_MD}")
    print(f"Model: {report['model']} via {report['provider']}")
    print(f"Journal before: {report['journal_before']['summary']}")
    print("LLM calls:", len(report["wake"]["llm_calls"]))
    for call in report["wake"]["llm_calls"]:
        print("--- raw output ---")
        print(call["raw_output"][:4000])
    print("New goals:", report["wake"]["new_goals"])
    print("Production actions:", report["wake"]["production_actions"])
    print("Delegations:", report["wake"]["delegations"])
    print("Journal after:", report["wake"]["journal_after"])
    print("Conservation:", report["conservation"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
