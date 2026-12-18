"""Stage 20 tests: clock-scheduled production with work blocks and delegated
production contracts (escrow, delivery/payment settlement, deadline breach).
"""
import asyncio
import os

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.parameters import get as param
from app.models.models import (
    Agent, Agreement, Base, EventLog, Human, LedgerTransaction, ProductionGoal,
    ProductionOperation, ProductionWorkBlock, ResourceDeposit, WorldEvent,
)
from app.services.contract_service import ContractError, ContractService
from app.services.cooperation_service import CooperationService
from app.services.ledger_service import LedgerService
from app.services.production_service import ProductionError, ProductionService
from app.services.world_service import WorldService


def run(coro):
    return asyncio.run(coro)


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


async def _setup(tmp_path, name="stage20.db", two_agents=False):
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
        description=f"Stage 20 delivery: {resource}", sim_minute=360,
        meta={"test_delivery": resource},
    )
    await s.commit()


def test_schedule_goal_places_work_blocks_and_clock_executes_autonomously(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "schedule.db")
        try:
            svc = ProductionService(s)
            ledger = LedgerService(s)
            goal = await svc.plan_goal(1, "stone_axe", 1, "piece", AXE_REQ, AXE_VER)
            scheduled = await svc.schedule_goal(goal["id"])
            assert scheduled["status"] == "scheduled"
            assert scheduled["report"]["scheduled"] is True
            assert scheduled["report"]["ready_to_execute"] is False
            start = scheduled["result"]["scheduled_start_minute"]
            end = scheduled["result"]["scheduled_end_minute"]
            assert start == 360
            assert end > start
            assert all(op["status"] == "scheduled" for op in scheduled["operations"])
            blocks = scheduled["work_blocks"]
            assert blocks and all(b["status"] == "scheduled" for b in blocks)

            work_start = int(param("production.work_window_start_hour") * 60)
            work_len = int(param("production.work_window_hours") * 60)
            per_human_day: dict[tuple[int, int], float] = {}
            per_human_blocks: dict[int, list[tuple[int, int]]] = {}
            for b in blocks:
                assert b["end_minute"] > b["start_minute"]
                assert abs((b["end_minute"] - b["start_minute"]) - b["labor_minutes"]) < 1e-4
                day = b["start_minute"] // 1440
                in_day = b["start_minute"] % 1440
                assert work_start <= in_day
                assert b["end_minute"] <= day * 1440 + work_start + work_len
                per_human_day[(b["human_id"], day)] = (
                    per_human_day.get((b["human_id"], day), 0.0) + b["labor_minutes"]
                )
                per_human_blocks.setdefault(b["human_id"], []).append(
                    (b["start_minute"], b["end_minute"])
                )
            assert all(v <= work_len + 1e-6 for v in per_human_day.values())
            for intervals in per_human_blocks.values():
                intervals.sort()
                for (s1, e1), (s2, e2) in zip(intervals, intervals[1:]):
                    assert e1 <= s2 + 1e-6, "work blocks of one human must not overlap"

            genesis_before = (await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "genesis")
            )).scalar_one()
            ws = WorldService(s)
            # 3 hours pass: some parallel operations complete, but the whole
            # axe chain is not done yet.
            partial = await ws.advance_clock(180)
            prod = partial["production"]
            assert prod["completed_operations"]
            assert goal["id"] not in prod["goals_verified"]
            mid = await svc.get_goal(goal["id"])
            assert mid["status"] in ("scheduled", "in_progress")
            assert 0 < len(mid["result"].get("operations", [])) < len(mid["operations"])
            assert any(b["status"] == "done" for b in mid["work_blocks"])
            # More time passes: the production system completes autonomously.
            done = await ws.advance_clock(2 * 1440)
            assert goal["id"] in done["production"]["goals_verified"]
            final = await svc.get_goal(goal["id"])
            assert final["status"] == "verified"
            assert final["report"]["product_verified"] is True
            assert all(b["status"] == "done" for b in final["work_blocks"])
            stocks = await svc._stock_map([h.id for h in humans])
            assert abs(stocks.get("stone_axe", 0.0) - 1.0) < 1e-4
            genesis_after = (await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "genesis")
            )).scalar_one()
            assert genesis_after == genesis_before
            audit = await ledger.audit()
            assert audit["balanced"] is True
            assert audit["production_transactions"] > 0
            assert audit["unproven_production"] == []
            logs = list((await s.execute(
                select(EventLog).where(EventLog.event_type.in_(
                    ("production_goal_scheduled", "production_goal_verified")
                ))
            )).scalars().all())
            assert {e.event_type for e in logs} == {
                "production_goal_scheduled", "production_goal_verified"
            }
            events = list((await s.execute(
                select(WorldEvent).where(WorldEvent.event_type == "production_goal_verified")
            )).scalars().all())
            assert any(e.target_agent_id == 1 and e.processed is False for e in events)
            try:
                await svc.schedule_goal(goal["id"])
                assert False, "verified goal cannot be scheduled again"
            except ProductionError:
                pass
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_shovel_schedule_separates_drying_elapsed_time_from_ten_minute_work_block(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "shovel_schedule.db")
        try:
            for res, qty in (("iron", 30.0), ("limestone", 10.0),
                             ("ash_timber", 10.0), ("flax_seed", 3.0)):
                await _deliver(s, humans[0], res, qty)
            svc = ProductionService(s)
            goal = await svc.plan_goal(1, "shovel", 1, "piece", SHOVEL_REQ, SHOVEL_VER)
            scheduled = await svc.schedule_goal(goal["id"])
            assert scheduled["status"] == "scheduled"
            span = (scheduled["result"]["scheduled_end_minute"]
                    - scheduled["result"]["scheduled_start_minute"])
            assert span >= 270 * 1440
            dry_op = next(o for o in scheduled["operations"]
                          if o["process_id"] == "air_dry_ash_blank" and o["action"] == "dry")
            assert dry_op["duration_minutes"] == 270 * 1440.0
            assert dry_op["parameters"]["labor_minutes"] == 10.0
            crew = dry_op["parameters"]["scheduled_crew"]
            assert sum(c["labor_minutes"] for c in crew) == 10.0
            dry_blocks = [b for b in scheduled["work_blocks"]
                          if b["operation_id"] == dry_op["id"]]
            assert sum(b["labor_minutes"] for b in dry_blocks) == 10.0
            assert all(b["end_minute"] - b["start_minute"] <= 10.0 + 1e-6
                       for b in dry_blocks)
            # Advance only two days: early work completes, drying keeps the goal pending.
            res = await WorldService(s).advance_clock(2 * 1440)
            assert res["production"]["completed_operations"]
            mid = await svc.get_goal(goal["id"])
            assert mid["status"] in ("scheduled", "in_progress")
            assert mid["report"]["product_produced"] is False
            assert res["production"]["pending_operations"] > 0
            assert (await LedgerService(s).audit())["balanced"] is True
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_delegated_production_contract_delivers_output_and_releases_escrow(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "delegate.db", two_agents=True)
        try:
            client = humans[0]
            assert client.controller_agent_id == 1
            supplier_humans = [h for h in humans if h.controller_agent_id == 2]
            assert len(supplier_humans) == 6
            await _deliver(s, client, "fish", 5.0)
            ledger = LedgerService(s)
            client_fish_before = float(
                (await ledger.find_account("human", client.id, "fish")).balance
            )
            assert abs(client_fish_before - 5.0) < 1e-6

            cs = ContractService(s)
            proposed = await cs.create_production_contract(
                1, client.name, 2, "stone_axe", 1, "piece", AXE_REQ, AXE_VER,
                title="Axe for fish", deadline_hours=168.0,
                payment_resource="fish", payment_amount=2.0,
            )
            assert proposed["status"] == "proposed"
            assert proposed["terms"]["payment_locked"] is True
            agreement_id = proposed["agreement_id"]
            escrow = await ledger.find_account("production_escrow", agreement_id, "fish")
            assert abs(float(escrow.balance) - 2.0) < 1e-6
            assert abs(float(
                (await ledger.find_account("human", client.id, "fish")).balance
            ) - 3.0) < 1e-6
            assert (await ledger.audit())["balanced"] is True

            signed = await cs.sign(agreement_id, 2)
            assert signed["ok"] is True
            assert signed["status"] == "active"
            goal_id = signed["goal_id"]
            assert signed["terms"]["scheduled"] is True
            goal = await ProductionService(s).get_goal(goal_id)
            assert goal["controller_agent_id"] == 2
            assert goal["status"] == "scheduled"
            supplier_ids = {h.id for h in supplier_humans}
            assert goal["work_blocks"]
            assert {b["human_id"] for b in goal["work_blocks"]} <= supplier_ids

            genesis_before = (await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "genesis")
            )).scalar_one()
            adv = await WorldService(s).advance_clock(3 * 1440)
            assert goal_id in adv["production"]["goals_verified"]
            agreement = await s.get(Agreement, agreement_id)
            terms = agreement.terms
            assert terms["status"] == "completed"
            assert terms["payment_locked"] is False
            assert terms["delivery"]["resource"] == "stone_axe"
            assert terms["delivery"]["quantity"] == 1.0
            assert terms["delivery"]["to_human_id"] == client.id
            assert terms["payment"]["amount"] == 2.0

            client_stock = await ledger.account_balances("human", client.id)
            assert abs(client_stock.get("stone_axe", {}).get("balance", 0.0) - 1.0) < 1e-4
            assert escrow is not None
            await s.refresh(escrow)
            assert abs(float(escrow.balance or 0.0)) < 1e-6
            recipient_id = terms["payment_recipient_human_id"]
            assert recipient_id in supplier_ids
            supplier_bal = await ledger.account_balances("human", recipient_id)
            assert supplier_bal.get("fish", {}).get("balance", 0.0) >= 2.0 - 1e-6
            supplier_output_left = 0.0
            for h in supplier_humans:
                bal = await ledger.account_balances("human", h.id)
                supplier_output_left += bal.get("stone_axe", {}).get("balance", 0.0)
            assert supplier_output_left == 0.0
            payment_txs = list((await s.execute(
                select(LedgerTransaction).where(LedgerTransaction.kind.in_(
                    ("production_delivery", "production_payment")
                ))
            )).scalars().all())
            assert {tx.kind for tx in payment_txs} == {
                "production_delivery", "production_payment"
            }
            logs = list((await s.execute(
                select(EventLog).where(EventLog.event_type == "production_contract_completed")
            )).scalars().all())
            assert len(logs) == 1
            events = list((await s.execute(
                select(WorldEvent).where(
                    WorldEvent.event_type == "production_contract_completed"
                )
            )).scalars().all())
            assert {e.target_agent_id for e in events} == {1, 2}
            genesis_after = (await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "genesis")
            )).scalar_one()
            assert genesis_after == genesis_before
            audit = await ledger.audit()
            assert audit["balanced"] is True
            assert audit["negative_accounts"] == []
            assert audit["unproven_production"] == []
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_delegate_marker_proposes_ledger_backed_production_contract(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "marker_delegate.db", two_agents=True)
        try:
            client = humans[0]
            await _deliver(s, client, "fish", 5.0)
            agent = await s.get(Agent, 1)
            text = (
                "I delegate the axe production to the other workshop.\n"
                "[[DELEGATE: Axe order | client=" + client.name + "; supplier=2; "
                "output=stone_axe; quantity=1; unit=piece; "
                "requirements=handle_length_m=0.45, edge=sharp, binding=secure; "
                "verify=edge_sharp, binding_secure; deadline_hours=168; "
                "payment_resource=fish; payment_amount=2]]"
            )
            result = await CooperationService(s).execute_directives(agent, text)
            assert result["errors"] == []
            assert len(result["directives"]["delegates"]) == 1
            actions = result["actions"]["delegation_actions"]
            assert len(actions) == 1 and actions[0]["ok"] is True
            assert actions[0]["status"] == "proposed"
            agreement = await s.get(Agreement, actions[0]["agreement_id"])
            assert agreement.terms["kind"] == "production_task"
            assert agreement.terms["supplier_agent_id"] == 2
            assert agreement.terms["payment_locked"] is True
            escrow = await LedgerService(s).find_account(
                "production_escrow", agreement.id, "fish"
            )
            assert abs(float(escrow.balance) - 2.0) < 1e-6
            assert any("delegated production contract" in m.get("content", "")
                       for m in result["memory"])
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_production_contract_deadline_breach_refunds_escrow_and_cancels_work(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "breach.db", two_agents=True)
        try:
            client = humans[0]
            await _deliver(s, client, "fish", 5.0)
            ledger = LedgerService(s)
            cs = ContractService(s)
            proposed = await cs.create_production_contract(
                1, client.name, 2, "stone_axe", 1, "piece", AXE_REQ, AXE_VER,
                title="Rush axe", deadline_hours=0.01,
                payment_resource="fish", payment_amount=2.0,
            )
            agreement_id = proposed["agreement_id"]
            signed = await cs.sign(agreement_id, 2)
            assert signed["status"] == "active"
            goal_id = signed["goal_id"]
            escrow = await ledger.find_account("production_escrow", agreement_id, "fish")
            assert abs(float(escrow.balance) - 2.0) < 1e-6
            adv = await WorldService(s).advance_clock(1)
            assert agreement_id in adv["production_contracts"]["breached"]
            agreement = await s.get(Agreement, agreement_id)
            assert agreement.terms["status"] == "breached"
            assert agreement.terms["error"] == "contract deadline exceeded"
            assert agreement.terms.get("refund", {}).get("amount") == 2.0
            await s.refresh(escrow)
            assert abs(float(escrow.balance or 0.0)) < 1e-6
            client_fish = (await ledger.account_balances("human", client.id)).get(
                "fish", {}
            ).get("balance", 0.0)
            assert client_fish >= 5.0 - 1e-4
            goal = await ProductionService(s).get_goal(goal_id)
            assert goal["status"] == "failed"
            assert goal["report"]["product_produced"] is False
            blocks = list((await s.execute(
                select(ProductionWorkBlock).where(ProductionWorkBlock.goal_id == goal_id)
            )).scalars().all())
            assert blocks and all(b.status == "cancelled" for b in blocks)
            assert (await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "production_escrow_refund")
            )).scalar_one() == 1
            assert (await ledger.audit())["balanced"] is True
            logs = list((await s.execute(
                select(EventLog).where(EventLog.event_type == "production_contract_breached")
            )).scalars().all())
            assert len(logs) == 1
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())
