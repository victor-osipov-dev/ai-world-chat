"""Stage 29 tests: staged multi-leg logistics through intermediate warehouses,
real-region route selection, staged custody and route refunds."""
import asyncio
import os

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.migrator import has_column, run_migrations
from app.models.models import (
    Agent, Base, Human, LedgerTransaction, LogisticsShipment, Region,
)
from app.services.ledger_service import LedgerService
from app.services.logistics_service import LogisticsService
from app.services.production_service import ProductionError, ProductionService
from app.services.world_service import WorldService


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="stage29.db"):
    db = os.path.join(tmp_path, name)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    s = Session()
    s.add(Agent(id=1, name="Controller One", topic="Anthropology",
                knowledge="k", memory=[]))
    await s.commit()
    await WorldService(s).seed_world()
    humans = list((await s.execute(
        select(Human).order_by(Human.id)
    )).scalars().all())
    regions = {
        r.code: r for r in (await s.execute(select(Region))).scalars().all()
    }
    return engine, s, humans, regions


async def _genesis_count(s: AsyncSession) -> int:
    return int((await s.execute(
        select(func.count(LedgerTransaction.id))
        .where(LedgerTransaction.kind == "genesis")
    )).scalar_one())


def test_migration_6_adds_multileg_shipment_columns_idempotently(tmp_path):
    async def scenario():
        db = os.path.join(tmp_path, "legacy_shipments.db")
        engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
                await conn.execute(text(
                    "DROP INDEX IF EXISTS ix_logistics_shipments_route_id"
                ))
                # SQLite supports DROP COLUMN; remove the new columns to mimic
                # a pre-Stage-29 database.
                for column in ("route_id", "legs_total", "leg_index"):
                    await conn.execute(text(
                        f"ALTER TABLE logistics_shipments DROP COLUMN {column}"
                    ))
                assert not await has_column(
                    conn, "logistics_shipments", "leg_index"
                )
                assert not await has_column(
                    conn, "logistics_shipments", "legs_total"
                )
                assert not await has_column(
                    conn, "logistics_shipments", "route_id"
                )
            first = await run_migrations(engine)
            assert 6 in first["applied"]
            async with engine.begin() as conn:
                assert await has_column(conn, "logistics_shipments", "leg_index")
                assert await has_column(conn, "logistics_shipments", "legs_total")
                assert await has_column(conn, "logistics_shipments", "route_id")
                indexes = {
                    str(row[1]) for row in (await conn.execute(text(
                        "PRAGMA index_list(logistics_shipments)"
                    ))).all()
                }
                assert "ix_logistics_shipments_route_id" in indexes
            second = await run_migrations(engine)
            assert second["applied"] == []
            assert 6 in second["skipped"]
        finally:
            await engine.dispose()
    run(scenario())


def test_two_leg_coal_route_stages_cargo_at_intermediate_warehouse(tmp_path):
    async def scenario():
        engine, s, humans, regions = await _setup(tmp_path, "two_leg.db")
        try:
            svc = ProductionService(s)
            ledger = LedgerService(s)
            logistics = LogisticsService(s)
            human_ids = [h.id for h in humans]
            genesis_before = await _genesis_count(s)
            ethiopia = regions["ethiopian_highlands"].id
            afar = regions["afar"].id
            home = regions["omo_kibish"].id

            goal = await svc.plan_goal(
                1, "coal", 1.0, "kg",
                {"grade": "raw", "via": "afar"}, ["coal_quality_ok"],
                title="Staged coal through Afar",
            )
            assert goal["report"]["feasible"] is True, goal["report"]["blockers"]
            logistics_node = next(
                n for n in goal["nodes"] if n["kind"] == "logistics"
            )
            spec = logistics_node["specification"]["task_spec"]
            reqs = spec["result_requirements"]
            assert reqs["leg_count"] == 2
            assert reqs["route_regions"] == [ethiopia, afar, home]
            assert reqs["waypoint_region_ids"] == [afar]
            assert reqs["staging"] is True
            assert reqs["trip_count"] == 1
            assert len(spec["operations"]) == 2
            op1, op2 = spec["operations"]
            assert op1["parameters"]["leg_index"] == 1
            assert op2["parameters"]["leg_index"] == 2
            assert op1["parameters"]["from_region_id"] == ethiopia
            assert op1["parameters"]["to_region_id"] == afar
            assert op2["parameters"]["from_region_id"] == afar
            assert op2["parameters"]["to_region_id"] == home
            assert op1["parameters"]["legs_total"] == 2
            assert op2["parameters"]["source_warehouse_required"] is True
            assert op1["parameters"]["route_id"] == op2["parameters"]["route_id"]
            assert 276.0 < op1["parameters"]["distance_km"] < 277.0
            assert 891.0 < op2["parameters"]["distance_km"] < 892.0

            scheduled = await svc.schedule_goal(goal["id"])
            ops = scheduled["operations"]
            transport_ops = [
                op for op in ops if op["action"] == "transport_material"
            ]
            assert len(transport_ops) == 2
            dep1 = int(transport_ops[0]["started_minute"])
            arr1 = int(transport_ops[0]["ended_minute"])
            dep2 = int(transport_ops[1]["started_minute"])
            arr2 = int(transport_ops[1]["ended_minute"])
            assert arr1 > dep1 and arr2 > dep2
            assert dep2 > arr1  # there is a real staging interval at Afar

            shipments = await logistics.list_shipments(1)
            assert len(shipments) == 2
            by_leg = {x["leg_index"]: x for x in shipments}
            assert by_leg[1]["status"] == "planned"
            assert by_leg[2]["status"] == "planned"
            assert by_leg[1]["legs_total"] == 2
            assert by_leg[2]["legs_total"] == 2
            assert by_leg[1]["from_region_id"] == ethiopia
            assert by_leg[1]["to_region_id"] == afar
            assert by_leg[2]["from_region_id"] == afar
            assert by_leg[2]["to_region_id"] == home
            assert by_leg[1]["route_id"] == by_leg[2]["route_id"]
            assert by_leg[1]["route_regions"] == [ethiopia, afar, home]
            assert by_leg[1]["warehouse_id"] != by_leg[2]["warehouse_id"]
            waypoint_warehouse_id = by_leg[1]["warehouse_id"]

            # At leg-1 departure, cargo is extracted then in-transit (not in
            # the warehouse and not in available stock).
            at_dep1 = await svc.process_due_operations(dep1 + 1, commit=True)
            assert at_dep1["shipments_started"]
            assert at_dep1["shipments_started"][0]["leg_index"] == 1
            shipments = await logistics.list_shipments(1)
            by_leg = {x["leg_index"]: x for x in shipments}
            assert by_leg[1]["status"] == "in_transit"
            assert by_leg[1]["in_transit_balance"] == 1.0
            assert (await logistics.in_transit_totals(1)).get("coal") == 1.0
            assert abs((await svc._stock_map(human_ids)).get("coal", 0.0)) < 1e-9
            warehouses = {
                w["id"]: w for w in await logistics.list_warehouses(1)
            }
            assert warehouses[waypoint_warehouse_id]["stock"] == {}

            # Leg 1 arrives at Afar and stages 1 kg in the intermediate
            # warehouse; leg 2 has not departed yet.
            at_arr1 = await svc.process_due_operations(arr1, commit=True)
            assert at_arr1["goals_verified"] == []
            shipments = await logistics.list_shipments(1)
            by_leg = {x["leg_index"]: x for x in shipments}
            assert by_leg[1]["status"] == "delivered"
            assert by_leg[1]["in_transit_balance"] == 0.0
            assert by_leg[1]["delivery_transaction_id"] is not None
            assert by_leg[2]["status"] == "planned"
            assert (await logistics.in_transit_totals(1)).get("coal", 0.0) == 0.0
            warehouses = {
                w["id"]: w for w in await logistics.list_warehouses(1)
            }
            staged = warehouses[waypoint_warehouse_id]["stock"]["coal"]
            assert staged["balance"] == 1.0
            assert staged["unit"] == "kg"
            # Final home warehouse is still empty at this point.
            final_warehouse_id = by_leg[2]["warehouse_id"]
            assert "coal" not in warehouses[final_warehouse_id]["stock"]

            # Leg 2 departs specifically from the staging warehouse.
            at_dep2 = await svc.process_due_operations(dep2 + 1, commit=True)
            assert at_dep2["shipments_started"]
            started = at_dep2["shipments_started"][0]
            assert started["shipment_id"] == by_leg[2]["id"]
            assert started["leg_index"] == 2
            shipments = await logistics.list_shipments(1)
            by_leg = {x["leg_index"]: x for x in shipments}
            assert by_leg[2]["status"] == "in_transit"
            assert by_leg[2]["in_transit_balance"] == 1.0
            assert by_leg[1]["status"] == "delivered"
            warehouses = {
                w["id"]: w for w in await logistics.list_warehouses(1)
            }
            assert warehouses[waypoint_warehouse_id]["stock"] == {}
            assert abs((await svc._stock_map(human_ids)).get("coal", 0.0)) < 1e-9

            # Final arrival moves custody into the home warehouse and verifies.
            at_arr2 = await svc.process_due_operations(arr2, commit=True)
            assert at_arr2["goals_verified"] == [goal["id"]]
            assert at_arr2["goals_failed"] == []
            assert at_arr2["pending_operations"] == 0
            shipments = await logistics.list_shipments(1)
            by_leg = {x["leg_index"]: x for x in shipments}
            assert by_leg[2]["status"] == "delivered"
            assert by_leg[2]["in_transit_balance"] == 0.0
            warehouses = {
                w["id"]: w for w in await logistics.list_warehouses(1)
            }
            assert warehouses[final_warehouse_id]["stock"]["coal"]["balance"] == 1.0
            assert warehouses[waypoint_warehouse_id]["stock"] == {}
            assert (await logistics.in_transit_totals(1)).get("coal", 0.0) == 0.0
            assert abs(
                (await svc._stock_map(human_ids)).get("coal", 0.0) - 1.0
            ) < 1e-9

            final = await svc.get_goal(goal["id"])
            assert final["status"] == "verified"
            logistics_final = next(
                n for n in final["nodes"] if n["kind"] == "logistics"
            )
            deliveries = logistics_final["extra_data"]["deliveries"]
            assert len(deliveries) == 2
            assert [d["leg_index"] for d in deliveries] == [1, 2]
            assert deliveries[0]["to_region_id"] == afar
            assert deliveries[1]["to_region_id"] == home
            assert deliveries[1]["warehouse_id"] == final_warehouse_id
            assert deliveries[1]["delivery_transaction_id"] is not None

            # Ledger transactions carry route/leg metadata; leg 2 dispatch is
            # explicitly sourced from the intermediate warehouse account.
            dispatch_txs = list((await s.execute(
                select(LedgerTransaction).where(
                    LedgerTransaction.kind == "logistics_dispatch"
                ).order_by(LedgerTransaction.id)
            )).scalars().all())
            assert len(dispatch_txs) == 2
            assert [tx.meta["leg_index"] for tx in dispatch_txs] == [1, 2]
            assert dispatch_txs[0].meta["source_warehouse_id"] is None
            assert dispatch_txs[1].meta["source_warehouse_id"] == waypoint_warehouse_id
            assert dispatch_txs[1].meta["route_id"] == by_leg[2]["route_id"]
            assert dispatch_txs[1].description.startswith("Dispatch shipment")
            delivery_txs = list((await s.execute(
                select(LedgerTransaction).where(
                    LedgerTransaction.kind == "logistics_delivery"
                ).order_by(LedgerTransaction.id)
            )).scalars().all())
            assert len(delivery_txs) == 2
            assert [tx.meta["leg_index"] for tx in delivery_txs] == [1, 2]
            assert delivery_txs[0].meta["warehouse_id"] == waypoint_warehouse_id
            assert delivery_txs[1].meta["warehouse_id"] == final_warehouse_id

            audit = await ledger.audit()
            assert audit["balanced"] is True
            assert audit["unproven_production"] == []
            assert audit["negative_accounts"] == []
            assert await _genesis_count(s) == genesis_before
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_staging_route_selects_existing_warehouses_and_splits_trips_by_legs(tmp_path):
    async def scenario():
        engine, s, humans, regions = await _setup(tmp_path, "auto_route.db")
        try:
            svc = ProductionService(s)
            logistics = LogisticsService(s)
            ethiopia = regions["ethiopian_highlands"].id
            afar = regions["afar"].id
            lake_victoria = regions["lake_victoria"].id
            home = regions["omo_kibish"].id

            # Two existing controller regional warehouses are candidates.
            afar_wh = await logistics.get_or_create_warehouse(1, afar)
            lake_wh = await logistics.get_or_create_warehouse(1, lake_victoria)
            await s.commit()
            assert afar_wh.id != lake_wh.id

            # 30 kg coal needs 2 porter trips x 2 legs = 4 operations.
            goal = await svc.plan_goal(
                1, "coal", 30.0, "kg",
                {"grade": "raw", "staging": "true", "max_leg_km": 900},
                ["coal_quality_ok"], title="Relay coal via existing warehouse",
            )
            assert goal["report"]["feasible"] is True, goal["report"]["blockers"]
            lnode = next(n for n in goal["nodes"] if n["kind"] == "logistics")
            spec = lnode["specification"]["task_spec"]
            reqs = spec["result_requirements"]
            # Shortest feasible existing-warehouse path is Ethiopian Highlands
            # -> Afar (276.3 km) -> Omo Kibish (891.3 km), both <= 900 km.
            assert reqs["route_regions"] == [ethiopia, afar, home]
            assert reqs["waypoint_region_ids"] == [afar]
            assert reqs["leg_count"] == 2
            assert reqs["trip_count"] == 2
            ops = spec["operations"]
            assert len(ops) == 4
            assert [op["parameters"]["trip_number"] for op in ops] == [1, 1, 2, 2]
            assert [op["parameters"]["leg_index"] for op in ops] == [1, 2, 1, 2]
            assert [op["parameters"]["amount"] for op in ops] == [25.0, 25.0, 5.0, 5.0]
            assert all(op["parameters"]["legs_total"] == 2 for op in ops)
            assert all(op["parameters"]["vehicle_resource"] == "porter"
                       for op in ops)

            # Tight max_leg_km makes that warehouse path infeasible, so the
            # planner falls back to the direct route.
            direct = await svc.plan_goal(
                1, "coal", 2.0, "kg",
                {"grade": "raw", "staging": "true", "max_leg_km": 800},
                ["coal_quality_ok"], title="Direct fallback",
            )
            direct_spec = next(
                n for n in direct["nodes"] if n["kind"] == "logistics"
            )["specification"]["task_spec"]
            assert direct_spec["result_requirements"]["leg_count"] == 1
            assert direct_spec["result_requirements"]["route_regions"] == [ethiopia, home]
            assert direct_spec["result_requirements"]["staging"] is False

            # Explicit multi-waypoint route is honored in order.
            multi = await svc.plan_goal(
                1, "coal", 1.0, "kg",
                {"grade": "raw", "via": "afar,lake_victoria"},
                ["coal_quality_ok"], title="Coal via two warehouses",
            )
            multi_spec = next(
                n for n in multi["nodes"] if n["kind"] == "logistics"
            )["specification"]["task_spec"]
            assert multi_spec["result_requirements"]["route_regions"] == [
                ethiopia, afar, lake_victoria, home,
            ]
            assert multi_spec["result_requirements"]["leg_count"] == 3
            assert len(multi_spec["operations"]) == 3

            # Unknown waypoints are rejected rather than silently ignored.
            try:
                await svc.plan_goal(
                    1, "coal", 1.0, "kg",
                    {"grade": "raw", "via": "atlantis"},
                    ["coal_quality_ok"], title="Bad staging region",
                )
                assert False, "unknown staging region must fail planning"
            except ProductionError as exc:
                assert "Unknown staging waypoint" in str(exc)
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_cancelling_goal_refunds_staged_cargo_from_intermediate_warehouse(tmp_path):
    async def scenario():
        engine, s, humans, regions = await _setup(tmp_path, "staged_refund.db")
        try:
            svc = ProductionService(s)
            ledger = LedgerService(s)
            logistics = LogisticsService(s)
            human_ids = [h.id for h in humans]
            genesis_before = await _genesis_count(s)
            afar = regions["afar"].id
            home = regions["omo_kibish"].id

            goal = await svc.plan_goal(
                1, "coal", 1.0, "kg",
                {"grade": "raw", "via": "afar"}, ["coal_quality_ok"],
                title="Cancel staged coal",
            )
            await svc.schedule_goal(goal["id"])
            current = await svc.get_goal(goal["id"])
            transport_ops = [
                op for op in current["operations"]
                if op["action"] == "transport_material"
            ]
            dep1 = int(transport_ops[0]["started_minute"])
            arr1 = int(transport_ops[0]["ended_minute"])
            await svc.process_due_operations(dep1 + 1, commit=True)
            await svc.process_due_operations(arr1, commit=True)
            shipments = await logistics.list_shipments(1)
            by_leg = {x["leg_index"]: x for x in shipments}
            assert by_leg[1]["status"] == "delivered"
            assert by_leg[2]["status"] == "planned"
            waypoint_warehouse_id = by_leg[1]["warehouse_id"]
            warehouses = {
                w["id"]: w for w in await logistics.list_warehouses(1)
            }
            assert warehouses[waypoint_warehouse_id]["stock"]["coal"]["balance"] == 1.0
            assert abs(
                (await svc._stock_map(human_ids)).get("coal", 0.0) - 1.0
            ) < 1e-9

            # Cancel while the cargo is staged between legs.
            from app.models.models import SimulationState
            state = (await s.execute(select(SimulationState).limit(1))).scalar_one()
            state.world_minute = arr1 + 100
            await s.commit()
            cancelled = await svc.cancel_goal(
                goal["id"], reason="staged cancellation test"
            )
            assert cancelled["status"] == "cancelled"
            shipments = await logistics.list_shipments(1)
            by_leg = {x["leg_index"]: x for x in shipments}
            assert by_leg[2]["status"] == "cancelled"
            assert by_leg[2]["in_transit_balance"] == 0.0
            assert by_leg[1]["status"] == "delivered"  # leg 1 had arrived
            assert by_leg[1]["staged_refund_transaction_id"] is not None
            assert by_leg[1]["staged_refunded_quantity"] == 1.0
            assert by_leg[1]["extra_data"]["staged_refund_warehouse_id"] == waypoint_warehouse_id
            warehouses = {
                w["id"]: w for w in await logistics.list_warehouses(1)
            }
            assert warehouses[waypoint_warehouse_id]["stock"] == {}
            assert "coal" not in warehouses[home]["stock"] if home in warehouses else True
            # Cargo is back in available community stock, ledger balanced.
            assert abs(
                (await svc._stock_map(human_ids)).get("coal", 0.0) - 1.0
            ) < 1e-9
            refund_txs = list((await s.execute(
                select(LedgerTransaction).where(
                    LedgerTransaction.kind == "logistics_refund"
                ).order_by(LedgerTransaction.id)
            )).scalars().all())
            assert len(refund_txs) == 1
            meta = refund_txs[0].meta
            assert meta["phase"] == "staged_refund"
            assert meta["shipment_id"] == by_leg[1]["id"]
            assert meta["warehouse_id"] == waypoint_warehouse_id
            assert meta["leg_index"] == 1 and meta["legs_total"] == 2
            assert meta["reason"] == "staged cancellation test"
            # No active shipments remain for the cancelled goal.
            assert not list((await s.execute(
                select(LogisticsShipment).where(
                    LogisticsShipment.goal_id == goal["id"],
                    LogisticsShipment.status.in_(("planned", "in_transit")),
                )
            )).scalars().all())
            audit = await ledger.audit()
            assert audit["balanced"] is True
            assert audit["unproven_production"] == []
            assert audit["negative_accounts"] == []
            assert await _genesis_count(s) == genesis_before
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())
