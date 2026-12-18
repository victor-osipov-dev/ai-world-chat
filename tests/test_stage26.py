"""Stage 26 tests: porter load capacity, hand-cart vehicle, in-transit custody
and deliveries into regional community warehouses."""
import asyncio
import os

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.parameters import PARAMETERS, get as param
from app.models.models import (
    Agent, Base, Human, LedgerTransaction, LogisticsShipment, ResourceDeposit,
)
from app.services.ledger_service import LedgerService
from app.services.logistics_service import LogisticsService
from app.services.production_service import ProductionService
from app.services.world_service import WorldService


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="stage26.db"):
    db = os.path.join(tmp_path, name)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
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
        description=f"Stage 26 stock: {resource}", sim_minute=360,
        meta={"test_stock": resource},
    )
    await s.commit()


def test_transport_moves_cargo_through_in_transit_custody_to_warehouse(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "transit.db")
        try:
            svc = ProductionService(s)
            ledger = LedgerService(s)
            logistics = LogisticsService(s)
            human_ids = [h.id for h in humans]
            genesis_before = await _genesis_count(s)

            goal = await svc.plan_goal(
                1, "coal", 1.0, "kg", {"grade": "raw"}, ["coal_quality_ok"],
                title="Deliver distant coal",
            )
            assert goal["status"] == "planned"
            report = goal["report"]
            assert report["feasible"] is True, report["blockers"]
            ops = [op for op in goal["operations"] if op["action"] == "transport_material"]
            assert len(ops) == 1
            p = ops[0]["parameters"]
            spec = next(
                n for n in goal["nodes"] if n["kind"] == "logistics"
            )["specification"]["task_spec"]
            assert spec["result_requirements"]["trip_count"] == 1
            assert spec["result_requirements"]["total_mass_kg"] == 1.0
            assert spec["result_requirements"]["vehicle_resource"] == "porter"
            assert p["capacity_kg"] == param("logistics.porter_carry_capacity_kg")
            assert p["load_mass_kg"] == 1.0

            scheduled = await svc.schedule_goal(goal["id"])
            assert scheduled["status"] == "scheduled"
            current = await svc.get_goal(goal["id"])
            transport = next(
                op for op in current["operations"] if op["action"] == "transport_material"
            )
            depart = int(transport["started_minute"])
            arrive = int(transport["ended_minute"])
            assert arrive > depart

            shipments = await logistics.list_shipments(1)
            assert len(shipments) == 1
            ship = shipments[0]
            assert ship["status"] == "planned"
            assert ship["operation_id"] == transport["id"]
            assert ship["depart_minute"] == depart
            assert ship["arrive_minute"] == arrive
            assert ship["mass_kg"] == 1.0
            assert ship["porter_human_id"] is not None
            assert ship["warehouse_id"] is not None

            # At departure cargo leaves available stock and enters segregated
            # in-transit custody (unavailable to production).
            mid = await svc.process_due_operations(depart + 10, commit=True)
            assert mid["shipments_started"] and \
                mid["shipments_started"][0]["shipment_id"] == ship["id"]
            shipments = await logistics.list_shipments(1)
            ship = shipments[0]
            assert ship["status"] == "in_transit"
            assert ship["in_transit_balance"] == 1.0
            assert ship["dispatch_transaction_ids"]
            assert (await logistics.in_transit_totals(1)).get("coal") == 1.0
            stocks_mid = await svc._stock_map(human_ids)
            assert abs(stocks_mid.get("coal", 0.0)) < 1e-9
            warehouses = await logistics.list_warehouses(1)
            assert len(warehouses) == 1
            assert warehouses[0]["stock"] == {}

            # Arrival moves custody balance into the destination warehouse.
            done = await svc.process_due_operations(arrive, commit=True)
            assert done["goals_verified"] == [goal["id"]]
            assert done["goals_failed"] == []
            assert done["pending_operations"] == 0
            shipments = await logistics.list_shipments(1)
            ship = shipments[0]
            assert ship["status"] == "delivered"
            assert ship["in_transit_balance"] == 0.0
            assert ship["delivery_transaction_id"] is not None
            assert ship["delivered_minute"] == arrive
            assert (await logistics.in_transit_totals(1)).get("coal", 0.0) == 0.0
            stocks_end = await svc._stock_map(human_ids)
            assert abs(stocks_end.get("coal", 0.0) - 1.0) < 1e-9
            warehouses = await logistics.list_warehouses(1)
            wh_coal = warehouses[0]["stock"]["coal"]
            assert wh_coal["balance"] == 1.0
            assert wh_coal["unit"] == "kg"

            final = await svc.get_goal(goal["id"])
            assert final["status"] == "verified"
            logistics_node = next(n for n in final["nodes"] if n["kind"] == "logistics")
            delivery = logistics_node["extra_data"]["delivery"]
            assert delivery["delivery_verified"] is True
            assert delivery["ledger_transfer"] is True
            assert delivery["shipment_id"] == ship["id"]
            assert delivery["warehouse_id"] == ship["warehouse_id"]
            assert delivery["dispatch_transaction_ids"]
            assert delivery["delivery_transaction_id"] == ship["delivery_transaction_id"]

            txs = list((await s.execute(
                select(LedgerTransaction).where(
                    LedgerTransaction.kind.in_(("logistics_dispatch", "logistics_delivery"))
                )
            )).scalars().all())
            assert {tx.kind for tx in txs} == {"logistics_dispatch", "logistics_delivery"}
            assert all((tx.meta or {}).get("shipment_id") == ship["id"] for tx in txs)
            assert all((tx.meta or {}).get("porter_human_id") for tx in txs)

            metrics = await logistics.metrics(1)
            assert metrics["cargo_capacity_kg"]["porter"] == 25.0
            assert metrics["cargo_capacity_kg"]["hand_cart"] == 100.0
            assert metrics["warehouses"] and metrics["shipments"]
            assert metrics["in_transit"] == {}

            audit = await ledger.audit()
            assert audit["balanced"] is True
            assert audit["unproven_production"] == []
            assert audit["negative_accounts"] == []
            assert await _genesis_count(s) == genesis_before
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_porter_capacity_splits_cargo_into_multiple_trips(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "capacity.db")
        try:
            svc = ProductionService(s)
            goal = await svc.plan_goal(
                1, "coal", 100.0, "kg", {"grade": "raw"}, ["coal_quality_ok"],
                title="Bulk coal transport by porter",
                commit=False,
            )
            report = goal["report"]
            assert report["feasible"] is True, report["blockers"]
            transport_ops = [
                op for op in goal["operations"] if op["action"] == "transport_material"
            ]
            assert len(transport_ops) == 4  # 100 kg / 25 kg porter capacity
            assert [op["parameters"]["trip_number"] for op in transport_ops] == [1, 2, 3, 4]
            assert all(op["parameters"]["trips_total"] == 4 for op in transport_ops)
            assert all(op["parameters"]["amount"] == 25.0 for op in transport_ops)
            assert all(op["parameters"]["load_mass_kg"] == 25.0 for op in transport_ops)
            assert all(op["parameters"]["capacity_kg"] == 25.0 for op in transport_ops)
            assert all(op["parameters"]["vehicle_resource"] == "porter"
                       for op in transport_ops)
            assert sum(op["parameters"]["amount"] for op in transport_ops) == 100.0
            logistics_node = next(n for n in goal["nodes"] if n["kind"] == "logistics")
            spec = logistics_node["specification"]["task_spec"]
            assert len(spec["operations"]) == 4
            assert spec["result_requirements"]["trip_count"] == 4
            assert spec["result_requirements"]["total_mass_kg"] == 100.0
            assert spec["result_requirements"]["capacity_kg"] == 25.0
            assert spec["result_requirements"]["vehicle_resource"] == "porter"
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_hand_cart_process_and_capacity_reduce_trips(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "hand_cart.db")
        try:
            svc = ProductionService(s)
            ledger = LedgerService(s)
            process = svc.registry.get("build_hand_cart")
            assert process is not None and process.verified is True
            assert process.mass_balance_ok() is True
            assert process.input_mass_kg() == process.output_mass_kg()
            assert process.output_mass_kg() == 14.5
            for key in (
                "production.hand_cart_timber_m3",
                "production.hand_cart_bloom_iron_kg",
                "production.hand_cart_build_elapsed_hours",
                "production.hand_cart_build_labor_hours",
                "logistics.hand_cart_capacity_kg",
            ):
                assert key in PARAMETERS
            validation = svc.registry.validate_all()
            assert validation["valid"] is True

            # Build the hand cart through its real material/labour chain:
            # delivered raw materials -> bloomery + charcoal -> bloom iron ->
            # ledgered cart production. No free vehicle is minted.
            human = humans[0]
            for resource, qty in (
                ("clay", 500.0), ("cobble", 300.0), ("iron", 20.0),
                ("limestone", 10.0), ("timber", 0.5),
            ):
                await _deliver(s, human, resource, qty)
            genesis_before = await _genesis_count(s)
            cart_goal = await svc.plan_goal(
                1, "hand_cart", 1.0, "piece", {"type": "two_wheel_cart"},
                ["cart_rolls_under_load"], title="Build hand cart",
            )
            assert cart_goal["report"]["feasible"] is True, cart_goal["report"]["blockers"]
            assert "build_hand_cart" in cart_goal["report"]["closure_processes"]
            scheduled = await svc.schedule_goal(cart_goal["id"])
            result = await svc.process_due_operations(
                scheduled["result"]["scheduled_end_minute"], commit=True
            )
            assert result["goals_verified"] == [cart_goal["id"]]
            stocks = await svc._stock_map([h.id for h in humans])
            assert abs(stocks.get("hand_cart", 0.0) - 1.0) < 1e-9
            cart_tx = [tx for tx in (await s.execute(
                select(LedgerTransaction).where(LedgerTransaction.kind == "production")
            )).scalars().all()
                if (tx.meta or {}).get("process_id") == "build_hand_cart"]
            assert cart_tx and (cart_tx[0].meta or {}).get("inputs")
            assert await _genesis_count(s) == genesis_before

            goal = await svc.plan_goal(
                1, "coal", 100.0, "kg", {"grade": "raw"}, ["coal_quality_ok"],
                title="Bulk coal transport by hand cart", commit=False,
            )
            assert goal["report"]["feasible"] is True, goal["report"]["blockers"]
            transport_ops = [
                op for op in goal["operations"] if op["action"] == "transport_material"
            ]
            assert len(transport_ops) == 1  # 100 kg fits one 100 kg hand-cart trip
            p = transport_ops[0]["parameters"]
            assert p["amount"] == 100.0
            assert p["trip_number"] == 1 and p["trips_total"] == 1
            assert p["vehicle_resource"] == "hand_cart"
            assert p["capacity_kg"] == 100.0
            spec = next(
                n for n in goal["nodes"] if n["kind"] == "logistics"
            )["specification"]["task_spec"]
            assert spec["result_requirements"]["trip_count"] == 1
            assert spec["result_requirements"]["vehicle_resource"] == "hand_cart"
            assert spec["result_requirements"]["capacity_kg"] == 100.0
            audit = await ledger.audit()
            assert audit["balanced"] is True
            assert audit["unproven_production"] == []
            assert audit["negative_accounts"] == []
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_cancelled_goal_refunds_in_transit_cargo_to_available_stock(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "refund.db")
        try:
            svc = ProductionService(s)
            ledger = LedgerService(s)
            logistics = LogisticsService(s)
            human_ids = [h.id for h in humans]
            goal = await svc.plan_goal(
                1, "coal", 1.0, "kg", {"grade": "raw"}, ["coal_quality_ok"],
                title="Cancel coal shipment",
            )
            await svc.schedule_goal(goal["id"])
            current = await svc.get_goal(goal["id"])
            transport = next(
                op for op in current["operations"] if op["action"] == "transport_material"
            )
            mid = await svc.process_due_operations(
                int(transport["started_minute"]) + 10, commit=True
            )
            assert mid["shipments_started"]
            ship = (await logistics.list_shipments(1))[0]
            assert ship["status"] == "in_transit"
            assert ship["in_transit_balance"] == 1.0
            assert abs((await svc._stock_map(human_ids)).get("coal", 0.0)) < 1e-9

            cancelled = await svc.cancel_goal(goal["id"], reason="test cancellation")
            assert cancelled["status"] == "cancelled"
            ship = (await logistics.list_shipments(1))[0]
            assert ship["status"] == "cancelled"
            assert ship["in_transit_balance"] == 0.0
            assert ship["extra_data"]["refund_transaction_id"] is not None
            assert ship["extra_data"]["refunded_quantity"] == 1.0
            assert (await logistics.in_transit_totals(1)).get("coal", 0.0) == 0.0
            stocks = await svc._stock_map(human_ids)
            assert abs(stocks.get("coal", 0.0) - 1.0) < 1e-9
            refund_txs = list((await s.execute(
                select(LedgerTransaction).where(
                    LedgerTransaction.kind == "logistics_refund"
                )
            )).scalars().all())
            assert len(refund_txs) == 1
            assert refund_txs[0].meta["shipment_id"] == ship["id"]
            assert refund_txs[0].meta["reason"] == "test cancellation"
            audit = await ledger.audit()
            assert audit["balanced"] is True
            assert audit["unproven_production"] == []
            assert audit["negative_accounts"] == []
            # No stale active shipment rows remain for the cancelled goal.
            assert not list((await s.execute(
                select(LogisticsShipment).where(
                    LogisticsShipment.goal_id == goal["id"],
                    LogisticsShipment.status.in_(("planned", "in_transit")),
                )
            )).scalars().all())
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())
