"""Stage 22 tests: reusable equipment condition/wear, ledgered repair tasks,
breakdown during scheduled use and automatic replan/repair (including a
delegated production contract surviving the breakdown).
"""
import asyncio
import os

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.task_spec import TaskSpec
from app.models.models import (
    Agent, Agreement, Base, EquipmentState, EventLog, Human, LedgerTransaction,
    ProductionWorkBlock, ResourceDeposit, WorldEvent,
)
from app.services.contract_service import ContractService
from app.services.equipment_service import EquipmentService
from app.services.ledger_service import LedgerService
from app.services.production_service import ProductionService
from app.services.world_service import WorldService


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="stage22.db", two_agents=False):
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
        description=f"Stage 22 stock: {resource}", sim_minute=360,
        meta={"test_stock": resource},
    )
    await s.commit()


async def _deliver_smelt_inputs(s: AsyncSession, human: Human) -> None:
    for resource, qty in (
        ("clay", 500.0), ("cobble", 300.0), ("iron", 10.0),
        ("limestone", 5.0), ("timber", 0.5),
    ):
        await _deliver(s, human, resource, qty)


async def _build_bloomery_furnace(s: AsyncSession, controller_agent_id: int,
                                  human: Human) -> dict:
    svc = ProductionService(s)
    goal = await svc.plan_goal(
        controller_agent_id, "bloomery_furnace", 1, "piece",
        {"type": "clay_stone_bloomery"}, ["structure_ok"],
        title="Build clay-and-stone bloomery",
    )
    assert goal["report"]["feasible"] is True, goal["report"]["blockers"]
    scheduled = await svc.schedule_goal(goal["id"])
    proc = await svc.process_due_operations(
        scheduled["result"]["scheduled_end_minute"], commit=True
    )
    assert goal["id"] in proc["goals_verified"]
    return goal


async def _genesis_count(s: AsyncSession) -> int:
    return int((await s.execute(
        select(func.count(LedgerTransaction.id))
        .where(LedgerTransaction.kind == "genesis")
    )).scalar_one())


def test_building_and_using_equipment_tracks_condition_and_wear(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "wear.db")
        try:
            human = humans[0]
            await _deliver_smelt_inputs(s, human)
            ledger = LedgerService(s)
            svc = ProductionService(s)
            genesis_before = await _genesis_count(s)

            await _build_bloomery_furnace(s, 1, human)
            state = await EquipmentService(s).get_state(1, "bloomery_furnace")
            assert state is not None
            assert state.status == "operational"
            assert state.condition == 100.0
            assert state.use_count == 0

            smelt = await svc.plan_goal(
                1, "bloom_iron", 1, "kg", {"grade": "bloom"}, ["iron_ok"],
                title="Smelt one bloom",
            )
            assert smelt["report"]["feasible"] is True, smelt["report"]["blockers"]
            assert "build_bloomery_furnace" not in smelt["report"]["closure_processes"]
            assert smelt["report"]["checks"]["equipment_operational"]["ok"] is True
            scheduled = await svc.schedule_goal(smelt["id"])
            proc = await svc.process_due_operations(
                scheduled["result"]["scheduled_end_minute"], commit=True
            )
            assert smelt["id"] in proc["goals_verified"]
            final = await svc.get_goal(smelt["id"])
            assert final["report"]["product_verified"] is True
            await s.refresh(state)
            assert state.status == "operational"
            assert abs((state.condition or 0.0) - 98.0) < 1e-6
            assert state.use_count == 1
            smelt_records = [
                record for record in (final["result"].get("operations") or [])
                if record.get("process_id") == "smelt_bloomery"
                and record.get("action") == "smelt"
            ]
            assert len(smelt_records) == 1
            usage = smelt_records[0]["equipment_usage"]
            assert usage and usage[0]["resource_type"] == "bloomery_furnace"
            assert usage[0]["condition_before"] == 100.0
            assert usage[0]["condition_after"] == 98.0

            audit = await ledger.audit()
            assert audit["balanced"] is True
            assert audit["unproven_production"] == []
            assert await _genesis_count(s) == genesis_before
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_broken_equipment_creates_repair_task_that_consumes_spare_parts(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "repair.db")
        try:
            human = humans[0]
            await _deliver_smelt_inputs(s, human)
            ledger = LedgerService(s)
            svc = ProductionService(s)
            await _build_bloomery_furnace(s, 1, human)
            furnace_state = await EquipmentService(s).get_state(1, "bloomery_furnace")
            furnace_state.condition = 15.0
            furnace_state.status = "broken"
            await s.commit()

            clay_before = (await ledger.account_balances("human", human.id))["clay"]["balance"]
            cobble_before = (await ledger.account_balances("human", human.id))["cobble"]["balance"]
            genesis_before = await _genesis_count(s)

            smelt = await svc.plan_goal(
                1, "bloom_iron", 1, "kg", {"grade": "bloom"}, ["iron_ok"],
                title="Smelt with broken furnace",
            )
            report = smelt["report"]
            assert smelt["status"] == "planned"
            assert report["feasible"] is True, report["blockers"]
            assert report["ready_to_execute"] is True
            assert report["checks"]["equipment_operational"]["ok"] is True
            assert "repair:bloomery_furnace" in report["closure_node_keys"]
            repair_node = next(n for n in smelt["nodes"] if n["key"] == "repair:bloomery_furnace")
            assert repair_node["kind"] == "repair"
            assert repair_node["status"] == "planned"
            repair_spec = TaskSpec.from_dict(repair_node["specification"]["task_spec"])
            assert repair_spec.is_executable()
            repair_op = next(
                op for op in smelt["operations"]
                if op["action"] == "maintain_tool"
            )
            assert repair_op["process_id"] == "repair:bloomery_furnace"
            assert repair_op["parameters"]["tool_ref"] == "bloomery_furnace"
            assert repair_op["duration_minutes"] == 24 * 60
            assert repair_op["parameters"]["labor_minutes"] == 8 * 60
            assert len(repair_op["parameters"]["spare_parts"]) == 2

            scheduled = await svc.schedule_goal(smelt["id"])
            repair_blocks = [
                b for b in scheduled["work_blocks"]
                if b["operation_id"] == repair_op["id"]
            ]
            assert repair_blocks
            assert sum(b["labor_minutes"] for b in repair_blocks) == 8 * 60
            proc = await svc.process_due_operations(
                scheduled["result"]["scheduled_end_minute"], commit=True
            )
            assert smelt["id"] in proc["goals_verified"]
            final = await svc.get_goal(smelt["id"])
            assert final["status"] == "verified"
            assert final["report"]["product_verified"] is True

            await s.refresh(furnace_state)
            assert furnace_state.status == "operational"
            assert abs((furnace_state.condition or 0.0) - 98.0) < 1e-6
            assert furnace_state.repair_count == 1
            # Repair consumed spare parts through the ledger; equipment stock
            # itself was not duplicated.
            balances = await ledger.account_balances("human", human.id)
            assert abs(balances["clay"]["balance"] - (clay_before - 35.0)) < 1e-6
            assert abs(balances["cobble"]["balance"] - (cobble_before - 15.0)) < 1e-6
            furnace_stock = 0.0
            for human_row in humans:
                human_balances = await ledger.account_balances("human", human_row.id)
                furnace_stock += human_balances.get("bloomery_furnace", {}).get(
                    "balance", 0.0
                )
            assert abs(furnace_stock - 1.0) < 1e-6
            consumed = list((await s.execute(
                select(LedgerTransaction).where(
                    LedgerTransaction.kind == "consumption",
                    LedgerTransaction.description.like("%spare part%"),
                )
            )).scalars().all())
            assert consumed and all(
                (tx.meta or {}).get("maintenance") is True and
                (tx.meta or {}).get("tool_ref") == "bloomery_furnace"
                for tx in consumed
            )
            logs = list((await s.execute(
                select(EventLog).where(EventLog.event_type == "equipment_repaired")
            )).scalars().all())
            assert len(logs) == 1
            audit = await ledger.audit()
            assert audit["balanced"] is True
            assert audit["unproven_production"] == []
            assert audit["negative_accounts"] == []
            assert await _genesis_count(s) == genesis_before
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_breakdown_during_scheduled_use_replans_and_repairs(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "breakdown.db")
        try:
            human = humans[0]
            await _deliver_smelt_inputs(s, human)
            ledger = LedgerService(s)
            svc = ProductionService(s)
            await _build_bloomery_furnace(s, 1, human)
            furnace_state = await EquipmentService(s).get_state(1, "bloomery_furnace")
            # One more use (wear 2) crosses the critical threshold of 20.
            furnace_state.condition = 21.0
            furnace_state.status = "operational"
            await s.commit()
            genesis_before = await _genesis_count(s)

            smelt = await svc.plan_goal(
                1, "bloom_iron", 1, "kg", {"grade": "bloom"}, ["iron_ok"],
                title="Smelt one bloom (will break)",
            )
            scheduled = await svc.schedule_goal(smelt["id"])
            old_end = scheduled["result"]["scheduled_end_minute"]
            res = await svc.process_due_operations(old_end, commit=True)
            assert res["goals_failed"] == []
            assert res["replanned_goals"]
            old = await svc.get_goal(smelt["id"])
            assert old["status"] == "replanned"
            assert "broke down" in old["result"]["error"]
            assert "bloomery_furnace" in old["result"]["error"]
            new_id = old["result"]["replanned_to_goal_id"]
            assert new_id in res["replanned_goals"]
            await s.refresh(furnace_state)
            assert furnace_state.status == "broken"

            new_goal = await svc.get_goal(new_id)
            assert new_goal["status"] in ("scheduled", "in_progress")
            assert new_goal["result"]["replanned_from_goal_id"] == smelt["id"]
            assert new_goal["report"]["feasible"] is True
            assert new_goal["report"]["checks"]["equipment_operational"]["ok"] is True
            assert "repair:bloomery_furnace" in new_goal["report"]["closure_node_keys"]
            assert any(op["action"] == "maintain_tool"
                       for op in new_goal["operations"])
            new_end = new_goal["result"]["scheduled_end_minute"]
            assert new_end > old_end

            res2 = await svc.process_due_operations(new_end, commit=True)
            assert new_id in res2["goals_verified"]
            assert res2["goals_failed"] == []
            final = await svc.get_goal(new_id)
            assert final["status"] == "verified"
            assert final["report"]["product_verified"] is True
            await s.refresh(furnace_state)
            assert furnace_state.status == "operational"
            assert abs((furnace_state.condition or 0.0) - 98.0) < 1e-6
            assert furnace_state.failure_count == 1
            assert furnace_state.repair_count == 1

            logs = list((await s.execute(select(EventLog))).scalars().all())
            event_types = [e.event_type for e in logs]
            assert event_types.count("equipment_broken") == 1
            assert event_types.count("equipment_repaired") == 1
            assert event_types.count("production_goal_replanned") == 1
            world_events = list((await s.execute(
                select(WorldEvent).where(WorldEvent.event_type.in_(
                    ("equipment_broken", "equipment_repaired",
                     "production_goal_replanned")
                ))
            )).scalars().all())
            assert {e.event_type for e in world_events} >= {
                "equipment_broken", "equipment_repaired",
            }
            assert all(e.target_agent_id == 1 for e in world_events)
            audit = await ledger.audit()
            assert audit["balanced"] is True
            assert audit["unproven_production"] == []
            assert audit["negative_accounts"] == []
            assert await _genesis_count(s) == genesis_before
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_delegated_contract_survives_equipment_breakdown_and_repair(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "contract_breakdown.db", two_agents=True)
        try:
            client = humans[0]
            supplier_humans = [h for h in humans if h.controller_agent_id == 2]
            supplier_human = supplier_humans[0]
            await _deliver(s, client, "fish", 5.0)
            await _deliver_smelt_inputs(s, supplier_human)
            ledger = LedgerService(s)
            svc = ProductionService(s)
            await _build_bloomery_furnace(s, 2, supplier_human)
            furnace_state = await EquipmentService(s).get_state(2, "bloomery_furnace")
            furnace_state.condition = 21.0
            furnace_state.status = "operational"
            await s.commit()
            genesis_before = await _genesis_count(s)

            cs = ContractService(s)
            proposed = await cs.create_production_contract(
                1, client.name, 2, "bloom_iron", 1.0, "kg",
                {"grade": "bloom"}, ["iron_ok"],
                title="Bloom iron with breakdown", deadline_hours=720.0,
                payment_resource="fish", payment_amount=2.0,
            )
            agreement_id = proposed["agreement_id"]
            signed = await cs.sign(agreement_id, 2)
            assert signed["status"] == "active"
            assert signed["terms"]["scheduled"] is True
            old_goal_id = signed["goal_id"]
            old_goal = await svc.get_goal(old_goal_id)
            old_end = old_goal["result"]["scheduled_end_minute"]

            res = await svc.process_due_operations(old_end, commit=True)
            assert res["replanned_goals"]
            agreement = await s.get(Agreement, agreement_id)
            terms = agreement.terms
            assert terms["status"] == "active"
            new_goal_id = terms["goal_id"]
            assert new_goal_id != old_goal_id
            assert terms["replans"][-1]["to_goal_id"] == new_goal_id
            new_goal = await svc.get_goal(new_goal_id)
            assert new_goal["status"] in ("scheduled", "in_progress")
            assert any(op["action"] == "maintain_tool"
                       for op in new_goal["operations"])

            res2 = await svc.process_due_operations(
                new_goal["result"]["scheduled_end_minute"], commit=True
            )
            assert new_goal_id in res2["goals_verified"]
            await s.refresh(agreement)
            terms = agreement.terms
            assert terms["status"] == "completed"
            assert terms["delivery"]["resource"] == "bloom_iron"
            assert abs(float(terms["delivery"]["quantity"]) - 1.0) < 1e-6
            assert terms["payment"]["amount"] == 2.0
            assert terms["payment_locked"] is False
            received = await ledger.account_balances("human", client.id)
            assert abs(received.get("bloom_iron", {}).get("balance", 0.0) - 1.0) < 1e-4
            escrow = await ledger.find_account("production_escrow", agreement_id, "fish")
            assert abs(float(escrow.balance or 0.0)) < 1e-6
            await s.refresh(furnace_state)
            assert furnace_state.status == "operational"
            assert abs((furnace_state.condition or 0.0) - 98.0) < 1e-6
            assert furnace_state.repair_count == 1
            audit = await ledger.audit()
            assert audit["balanced"] is True
            assert audit["unproven_production"] == []
            assert audit["negative_accounts"] == []
            assert await _genesis_count(s) == genesis_before
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())
