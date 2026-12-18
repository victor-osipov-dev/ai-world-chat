"""Stage 21 tests: parallel DAG scheduling, executable research/logistics
tasks, automatic rescheduling on actor death and replanning on input deficit
(including delegated-production contract continuity).
"""
import asyncio
import os
from collections import defaultdict

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models.models import (
    Agent, Agreement, Base, EventLog, Human, LedgerTransaction,
    ProductionWorkBlock, ResourceDeposit, WorldEvent,
)
from app.services.contract_service import ContractService
from app.services.ledger_service import LedgerService
from app.services.production_service import ProductionService
from app.services.world_service import WorldService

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


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="stage21.db", two_agents=False):
    db = os.path.join(tmp_path, name)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    s = Session()
    s.add(Agent(id=1, name="Controller One", topic="Anthropology", knowledge="k", memory=[]))
    if two_agents:
        s.add(Agent(id=2, name="Controller Two", topic="Engineering", knowledge="k", memory=[]))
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
        description=f"Stage 21 delivery: {resource}", sim_minute=360,
        meta={"test_delivery": resource},
    )
    await s.commit()


def test_parallel_schedule_runs_independent_branches_concurrently(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "parallel.db")
        try:
            svc = ProductionService(s)
            goal = await svc.plan_goal(1, "stone_axe", 1, "piece", AXE_REQ, AXE_VER)
            scheduled = await svc.schedule_goal(goal["id"])
            res = scheduled["result"]
            assert res["peak_concurrent_operations"] >= 2
            # Independent first operations start at the same minute on
            # different people instead of being serialized one after another.
            first_blocks = [
                b for b in scheduled["work_blocks"] if b["start_minute"] == 360
            ]
            assert len({b["human_id"] for b in first_blocks}) >= 2
            assert len({b["operation_id"] for b in first_blocks}) >= 2
            # Work limits still hold per human/day and blocks never overlap.
            work_len = 8 * 60
            per_day = defaultdict(float)
            per_human = defaultdict(list)
            for b in scheduled["work_blocks"]:
                assert b["start_minute"] % 1440 >= 360
                day = b["start_minute"] // 1440
                assert b["end_minute"] <= day * 1440 + 360 + work_len
                per_day[(b["human_id"], day)] += b["labor_minutes"]
                per_human[b["human_id"]].append((b["start_minute"], b["end_minute"]))
            assert all(v <= work_len + 1e-6 for v in per_day.values())
            for intervals in per_human.values():
                intervals.sort()
                for (s1, e1), (s2, e2) in zip(intervals, intervals[1:]):
                    assert e1 <= s2
            # Operations still carry durations and concrete verification.
            assert all(op["duration_minutes"] > 0 for op in scheduled["operations"])
            assert all(op["verification"].get("criteria")
                       for op in scheduled["operations"])
            assert (await LedgerService(s).audit())["balanced"] is True
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_from_scratch_shovel_research_and_logistics_execute_end_to_end(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "from_scratch.db")
        try:
            svc = ProductionService(s)
            ledger = LedgerService(s)
            goal = await svc.plan_goal(
                1, "shovel", 1, "piece", SHOVEL_REQ, SHOVEL_VER,
                title="Bayonet shovel (from scratch)",
            )
            report = goal["report"]
            assert goal["status"] == "planned"
            assert report["feasible"] is True
            assert report["ready_to_execute"] is True, report["blockers"]
            task_ops = [
                op for op in goal["operations"]
                if op["action"] in ("research_assay", "transport_material")
            ]
            assert sum(op["action"] == "research_assay" for op in task_ops) == 1
            assert sum(op["action"] == "transport_material" for op in task_ops) >= 4
            assert len(goal["operations"]) >= 60

            iron_dep = (await s.execute(
                select(ResourceDeposit).where(ResourceDeposit.resource_type == "iron")
                .order_by(ResourceDeposit.id).limit(1)
            )).scalar_one()
            iron_acc = await ledger.find_account("deposit", iron_dep.id, "iron")
            iron_before = float(iron_acc.balance or 0.0)
            extract_op = next(
                op for op in goal["operations"]
                if op["process_id"] == "extract_iron_ore"
                and op["action"] == "extract_from_deposit"
            )
            extract_amount = float(extract_op["parameters"]["amount"])
            genesis_before = (await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "genesis")
            )).scalar_one()

            scheduled = await svc.schedule_goal(goal["id"])
            assert scheduled["status"] == "scheduled"
            assert scheduled["result"]["scheduled_end_minute"] > 360
            assert scheduled["result"]["peak_concurrent_operations"] >= 2
            end = scheduled["result"]["scheduled_end_minute"]
            proc = await svc.process_due_operations(end, commit=True)
            assert proc["goals_verified"] == [goal["id"]]
            assert proc["goals_failed"] == []
            assert proc["pending_operations"] == 0

            final = await svc.get_goal(goal["id"])
            assert final["status"] == "verified"
            assert final["report"]["product_verified"] is True
            assert final["result"]["produced_quantity"] == 1.0
            assert all(op["status"] == "done" for op in final["operations"])

            research_nodes = [n for n in final["nodes"] if n["kind"] == "research"]
            assert research_nodes and all(n["status"] == "done" for n in research_nodes)
            result = research_nodes[0]["extra_data"]["research_result"]
            assert result["measurements"]["fe_percent"]["value"] == 50.0
            assert result["measurements"]["fe_percent"]["uncertainty"] == 2.0
            assert result["measurements"]["moisture_percent"]["value"] == 5.0
            logistics_nodes = [n for n in final["nodes"] if n["kind"] == "logistics"]
            assert len(logistics_nodes) >= 4
            assert all(n["status"] == "done" for n in logistics_nodes)
            assert all((n["extra_data"].get("delivery") or {}).get("delivery_verified")
                       for n in logistics_nodes)

            await s.refresh(iron_acc)
            iron_after = float(iron_acc.balance or 0.0)
            # Extraction moved the ore once; transport relocated it without
            # extracting a second time.
            assert abs((iron_before - iron_after) - extract_amount) < 1e-5
            genesis_after = (await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "genesis")
            )).scalar_one()
            assert genesis_after == genesis_before
            audit = await ledger.audit()
            assert audit["balanced"] is True
            assert audit["unproven_production"] == []
            assert audit["negative_accounts"] == []
            assert audit["production_transactions"] > 0

            logs = list((await s.execute(select(EventLog))).scalars().all())
            types = [e.event_type for e in logs]
            assert types.count("production_research_completed") == 1
            assert types.count("production_logistics_delivered") >= 4
            assert types.count("production_goal_verified") == 1
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_actor_death_reschedules_pending_work_to_living_humans(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "actor_death.db")
        try:
            svc = ProductionService(s)
            ledger = LedgerService(s)
            goal = await svc.plan_goal(1, "stone_axe", 1, "piece", AXE_REQ, AXE_VER)
            scheduled = await svc.schedule_goal(goal["id"])
            genesis_before = (await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "genesis")
            )).scalar_one()
            first = min(
                scheduled["operations"],
                key=lambda op: (op["ended_minute"], op["id"]),
            )
            dead_id = first["actor_human_id"]
            dead = await s.get(Human, dead_id)
            dead.alive = False
            await s.commit()

            first_due = first["ended_minute"]
            res = await svc.process_due_operations(first_due, commit=True)
            assert res["rescheduled_goals"] == [goal["id"]]
            assert res["replanned_goals"] == []
            assert res["goals_failed"] == []
            mid = await svc.get_goal(goal["id"])
            assert mid["status"] in ("scheduled", "in_progress")
            assert mid["result"]["recovery_attempts"] == 1
            assert mid["result"]["recovery_history"][-1]["action"] == "rescheduled"
            new_end = mid["result"]["scheduled_end_minute"]
            assert new_end > first_due

            final_proc = await svc.process_due_operations(new_end, commit=True)
            assert final_proc["goals_verified"] == [goal["id"]]
            assert final_proc["goals_failed"] == []
            final = await svc.get_goal(goal["id"])
            assert final["status"] == "verified"
            assert all(op["actor_human_id"] != dead_id for op in final["operations"])
            assert all(b["human_id"] != dead_id for b in final["work_blocks"]
                       if b["status"] in ("scheduled", "done"))
            audit = await ledger.audit()
            assert audit["balanced"] is True
            assert audit["negative_accounts"] == []
            assert audit["unproven_production"] == []
            genesis_after = (await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "genesis")
            )).scalar_one()
            assert genesis_after == genesis_before
            logs = list((await s.execute(
                select(EventLog).where(EventLog.event_type == "production_goal_rescheduled")
            )).scalars().all())
            assert len(logs) == 1
            events = list((await s.execute(
                select(WorldEvent).where(WorldEvent.event_type == "production_goal_rescheduled")
            )).scalars().all())
            assert any(e.target_agent_id == 1 and e.processed is False for e in events)
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_input_deficit_replans_from_current_stocks_and_verifies(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "replan.db")
        try:
            ledger = LedgerService(s)
            await _deliver(s, humans[0], "obsidian", 0.55)
            svc = ProductionService(s)
            goal = await svc.plan_goal(1, "stone_axe", 1, "piece", AXE_REQ, AXE_VER)
            assert "gather_obsidian" not in goal["report"]["closure_processes"]
            scheduled = await svc.schedule_goal(goal["id"])
            genesis_before = (await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "genesis")
            )).scalar_one()
            # Another actor consumes the stored obsidian after scheduling.
            acc = await ledger.find_account("human", humans[0].id, "obsidian")
            await ledger.consume(
                acc.id, 0.55, description="External use of stored obsidian",
                sim_minute=365, initiator_agent_id=1,
            )
            await s.commit()

            old_end = scheduled["result"]["scheduled_end_minute"]
            res = await svc.process_due_operations(old_end, commit=True)
            assert res["goals_failed"] == []
            assert res["replanned_goals"]
            old = await svc.get_goal(goal["id"])
            assert old["status"] == "replanned"
            new_id = old["result"]["replanned_to_goal_id"]
            assert new_id in res["replanned_goals"]
            assert "Not enough obsidian" in old["result"]["error"]
            assert old["result"]["recovery_history"][-1]["action"] == "replanned"

            new_goal = await svc.get_goal(new_id)
            assert new_goal["status"] in ("scheduled", "in_progress")
            assert new_goal["result"]["replanned_from_goal_id"] == goal["id"]
            assert new_goal["report"]["feasible"] is True
            assert "gather_obsidian" in new_goal["report"]["closure_processes"]
            new_end = new_goal["result"]["scheduled_end_minute"]
            res2 = await svc.process_due_operations(new_end, commit=True)
            assert new_id in res2["goals_verified"]
            final = await svc.get_goal(new_id)
            assert final["status"] == "verified"
            assert final["report"]["product_verified"] is True

            audit = await ledger.audit()
            assert audit["balanced"] is True
            assert audit["unproven_production"] == []
            assert audit["negative_accounts"] == []
            genesis_after = (await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "genesis")
            )).scalar_one()
            assert genesis_after == genesis_before
            logs = list((await s.execute(
                select(EventLog).where(EventLog.event_type == "production_goal_replanned")
            )).scalars().all())
            assert len(logs) == 1
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_delegated_contract_follows_replanned_goal_and_settles(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "contract_replan.db", two_agents=True)
        try:
            client = humans[0]
            supplier_humans = [h for h in humans if h.controller_agent_id == 2]
            assert supplier_humans
            supplier_human = supplier_humans[0]
            await _deliver(s, client, "fish", 5.0)
            await _deliver(s, supplier_human, "obsidian", 0.55)
            ledger = LedgerService(s)
            cs = ContractService(s)
            proposed = await cs.create_production_contract(
                1, client.name, 2, "stone_axe", 1, "piece", AXE_REQ, AXE_VER,
                title="Axe with replan", deadline_hours=240.0,
                payment_resource="fish", payment_amount=2.0,
            )
            agreement_id = proposed["agreement_id"]
            signed = await cs.sign(agreement_id, 2)
            assert signed["status"] == "active"
            assert signed["terms"]["scheduled"] is True
            old_goal_id = signed["goal_id"]
            old_goal = await ProductionService(s).get_goal(old_goal_id)
            old_end = old_goal["result"]["scheduled_end_minute"]
            genesis_before = (await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "genesis")
            )).scalar_one()

            # Obsidian disappears after the supplier's goal was scheduled.
            acc = await ledger.find_account("human", supplier_human.id, "obsidian")
            await ledger.consume(
                acc.id, 0.55, description="Supplier obsidian used elsewhere",
                sim_minute=365, initiator_agent_id=2,
            )
            await s.commit()

            res = await ProductionService(s).process_due_operations(old_end, commit=True)
            assert res["replanned_goals"]
            agreement = await s.get(Agreement, agreement_id)
            terms = agreement.terms
            assert terms["status"] == "active"
            new_goal_id = terms["goal_id"]
            assert new_goal_id != old_goal_id
            assert new_goal_id in res["replanned_goals"]
            assert terms["replans"][-1]["from_goal_id"] == old_goal_id
            assert terms["replans"][-1]["to_goal_id"] == new_goal_id
            new_goal = await ProductionService(s).get_goal(new_goal_id)
            assert new_goal["status"] in ("scheduled", "in_progress")
            new_end = new_goal["result"]["scheduled_end_minute"]

            res2 = await ProductionService(s).process_due_operations(new_end, commit=True)
            assert new_goal_id in res2["goals_verified"]
            await s.refresh(agreement)
            terms = agreement.terms
            assert terms["status"] == "completed"
            assert terms["delivery"]["resource"] == "stone_axe"
            assert terms["delivery"]["quantity"] == 1.0
            assert terms["payment"]["amount"] == 2.0
            assert terms["payment_locked"] is False
            received = await ledger.account_balances("human", client.id)
            assert abs(received.get("stone_axe", {}).get("balance", 0.0) - 1.0) < 1e-4
            escrow = await ledger.find_account("production_escrow", agreement_id, "fish")
            assert abs(float(escrow.balance or 0.0)) < 1e-6
            recipient_id = terms["payment_recipient_human_id"]
            assert recipient_id in {h.id for h in supplier_humans}
            recipient_bal = await ledger.account_balances("human", recipient_id)
            assert recipient_bal.get("fish", {}).get("balance", 0.0) >= 2.0 - 1e-6

            audit = await ledger.audit()
            assert audit["balanced"] is True
            assert audit["unproven_production"] == []
            assert audit["negative_accounts"] == []
            genesis_after = (await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "genesis")
            )).scalar_one()
            assert genesis_after == genesis_before
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())
