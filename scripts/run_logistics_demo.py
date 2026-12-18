"""Stage 26 demo: carrying capacity, hand-cart vehicle, in-transit custody and
community warehouses.

1. Plans a 1 kg coal delivery from the Ethiopian Highlands (615.9 km), schedules
   it, advances simulation to mid-trip and verifies cargo sits in a segregated
   in-transit ledger account (not available stock), then advances to arrival and
   verifies delivery into the Omo Kibish community warehouse.
2. Plans a 101 kg coal goal (1 kg already stored + 100 kg from deposit): the
   porter capacity 25 kg splits it into four sequential trips.
3. Builds a wooden hand cart from delivered raw materials through its real
   production chain (bloomery, charcoal, bloom iron, cart assembly), then plans
   the same 101 kg goal again: the 100 kg cart capacity moves the deposit cargo
   in one trip instead of four.
4. Reports ledger audit, genesis conservation and shipment/warehouse metrics.

Writes data/experiments/logistics_demo.{json,md}.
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
    Agent, Base, EventLog, Human, LedgerTransaction, ResourceDeposit,
)
from app.services.ledger_service import LedgerService
from app.services.logistics_service import LogisticsService
from app.services.production_service import ProductionService
from app.services.world_service import WorldService

OUT_JSON = Path("data/experiments/logistics_demo.json")
OUT_MD = Path("data/experiments/logistics_demo.md")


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
        description=f"Stage 26 demo stock: {resource}", sim_minute=360,
        meta={"demo_stock": resource},
    )
    await s.commit()


async def _genesis_count(s: AsyncSession) -> int:
    return int((await s.execute(
        select(func.count(LedgerTransaction.id))
        .where(LedgerTransaction.kind == "genesis")
    )).scalar_one())


def _transport_summary(goal: dict) -> dict:
    ops = [op for op in goal["operations"] if op["action"] == "transport_material"]
    node = next((n for n in goal["nodes"] if n["kind"] == "logistics"), None)
    spec = ((node or {}).get("specification") or {}).get("task_spec") or {}
    return {
        "trip_count": len(ops),
        "amounts": [round(float(op["parameters"]["amount"]), 6) for op in ops],
        "trip_numbers": [int(op["parameters"]["trip_number"]) for op in ops],
        "trips_total": [int(op["parameters"]["trips_total"]) for op in ops],
        "vehicle": (ops[0]["parameters"].get("vehicle_resource") if ops else None),
        "capacity_kg": (ops[0]["parameters"].get("capacity_kg") if ops else None),
        "total_mass_kg": spec.get("result_requirements", {}).get("total_mass_kg"),
        "spec_trip_count": spec.get("result_requirements", {}).get("trip_count"),
    }


async def run_demo() -> dict:
    tmp = tempfile.mkdtemp(prefix="world_stage26_")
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
        human_ids = [h.id for h in humans]
        ledger = LedgerService(s)
        svc = ProductionService(s)
        logistics = LogisticsService(s)
        genesis_before = await _genesis_count(s)

        # 1. In-transit custody and warehouse delivery for 1 kg coal.
        goal1 = await svc.plan_goal(
            1, "coal", 1.0, "kg", {"grade": "raw"}, ["coal_quality_ok"],
            title="Deliver 1 kg coal from Ethiopian Highlands",
        )
        assert goal1["report"]["feasible"] is True, goal1["report"]["blockers"]
        await svc.schedule_goal(goal1["id"])
        current1 = await svc.get_goal(goal1["id"])
        transport1 = next(
            op for op in current1["operations"] if op["action"] == "transport_material"
        )
        depart = int(transport1["started_minute"])
        arrive = int(transport1["ended_minute"])
        mid = await svc.process_due_operations(depart + 10, commit=True)
        ship_mid = (await logistics.list_shipments(1, limit=1))[0]
        stock_mid = await svc._stock_map(human_ids)
        in_transit_mid = await logistics.in_transit_totals(1)
        end_proc = await svc.process_due_operations(arrive, commit=True)
        ship_end = (await logistics.list_shipments(1, limit=1))[0]
        stock_end = await svc._stock_map(human_ids)
        warehouses1 = await logistics.list_warehouses(1)
        final1 = await svc.get_goal(goal1["id"])
        transport_node1 = next(n for n in final1["nodes"] if n["kind"] == "logistics")
        journey = {
            "goal_id": goal1["id"],
            "distance_km": round(float(transport1["parameters"]["distance_km"]), 1),
            "depart_minute": depart,
            "arrive_minute": arrive,
            "mid_shipment": {
                "id": ship_mid["id"],
                "status": ship_mid["status"],
                "in_transit_balance": ship_mid["in_transit_balance"],
                "dispatch_transaction_ids": ship_mid["dispatch_transaction_ids"],
                "available_coal_stock": round(stock_mid.get("coal", 0.0), 6),
                "in_transit_totals": in_transit_mid,
            },
            "mid_shipments_started": mid["shipments_started"],
            "arrival": {
                "status": ship_end["status"],
                "delivered_minute": ship_end["delivered_minute"],
                "delivery_transaction_id": ship_end["delivery_transaction_id"],
                "warehouse_id": ship_end["warehouse_id"],
                "in_transit_balance": ship_end["in_transit_balance"],
                "available_coal_stock": round(stock_end.get("coal", 0.0), 6),
                "verified": goal1["id"] in end_proc["goals_verified"],
                "delivery": transport_node1["extra_data"]["delivery"],
            },
            "warehouses": warehouses1,
        }

        # 2. Bulk plan with porter capacity: 101 kg goal = 1 kg stored + 100 kg
        #    from the distant deposit -> 4 porter trips of 25 kg.
        bulk_porter = await svc.plan_goal(
            1, "coal", 101.0, "kg", {"grade": "raw"}, ["coal_quality_ok"],
            title="Bulk coal with porter capacity", commit=False,
        )
        porter_summary = _transport_summary(bulk_porter)
        # expected deposit cargo is 100 kg after the 1 kg warehouse stock
        assert porter_summary["trip_count"] == 4
        assert porter_summary["amounts"] == [25.0, 25.0, 25.0, 25.0]

        # 3. Build a real hand cart from delivered materials through the
        #    production graph, then plan the same bulk goal with the cart.
        for resource, qty in (
            ("clay", 500.0), ("cobble", 300.0), ("iron", 20.0),
            ("limestone", 10.0), ("timber", 0.5),
        ):
            await _deliver(s, human, resource, qty)
        cart_goal = await svc.plan_goal(
            1, "hand_cart", 1.0, "piece", {"type": "two_wheel_cart"},
            ["cart_rolls_under_load"], title="Build wooden hand cart",
        )
        assert cart_goal["report"]["feasible"] is True, cart_goal["report"]["blockers"]
        cart_sched = await svc.schedule_goal(cart_goal["id"])
        cart_proc = await svc.process_due_operations(
            cart_sched["result"]["scheduled_end_minute"], commit=True
        )
        stocks_after_cart = await svc._stock_map(human_ids)
        cart_txs = [tx for tx in (await s.execute(
            select(LedgerTransaction).where(LedgerTransaction.kind == "production")
        )).scalars().all()
            if (tx.meta or {}).get("process_id") == "build_hand_cart"]
        cart_summary = {
            "goal_id": cart_goal["id"],
            "status": (await svc.get_goal(cart_goal["id"]))["status"],
            "verified": cart_goal["id"] in cart_proc["goals_verified"],
            "feasible": cart_goal["report"]["feasible"],
            "closure_processes": cart_goal["report"]["closure_processes"],
            "operations": len(cart_goal["operations"]),
            "hand_cart_stock": round(stocks_after_cart.get("hand_cart", 0.0), 6),
            "production_transactions": len(cart_txs),
            "process": svc.registry.get("build_hand_cart").as_dict()["outputs"],
            "mass_balance_ok": svc.registry.get("build_hand_cart").mass_balance_ok(),
        }
        bulk_cart = await svc.plan_goal(
            1, "coal", 101.0, "kg", {"grade": "raw"}, ["coal_quality_ok"],
            title="Bulk coal with hand cart", commit=False,
        )
        cart_trip_summary = _transport_summary(bulk_cart)
        assert cart_trip_summary["trip_count"] == 1
        assert cart_trip_summary["vehicle"] == "hand_cart"
        assert cart_trip_summary["amounts"] == [100.0]

        # 4. Metrics / audit.
        audit = await ledger.audit()
        logistics_metrics = await logistics.metrics(1)
        event_counts: dict[str, int] = {}
        for row in (await s.execute(select(EventLog))).scalars().all():
            event_counts[row.event_type] = event_counts.get(row.event_type, 0) + 1
        logistics_txs = list((await s.execute(
            select(LedgerTransaction).where(
                LedgerTransaction.kind.in_((
                    "logistics_dispatch", "logistics_delivery", "logistics_refund",
                ))
            )
        )).scalars().all())
        return {
            "timestamp": datetime.utcnow().isoformat(),
            "world": "fresh temp SQLite world seeded from world_seed.json",
            "journey": journey,
            "porter_bulk_plan": porter_summary,
            "hand_cart_build": cart_summary,
            "hand_cart_bulk_plan": cart_trip_summary,
            "logistics": {
                "cargo_capacity_kg": logistics_metrics["cargo_capacity_kg"],
                "warehouses": logistics_metrics["warehouses"],
                "shipments": logistics_metrics["shipments"],
                "in_transit": logistics_metrics["in_transit"],
            },
            "events": event_counts,
            "logistics_transaction_kinds": sorted({tx.kind for tx in logistics_txs}),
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
    j = report["journey"]
    mid = j["mid_shipment"]
    arr = j["arrival"]
    p = report["porter_bulk_plan"]
    c = report["hand_cart_build"]
    cc = report["hand_cart_bulk_plan"]
    led = report["ledger"]
    lines = [
        "# Stage 26 demo: capacity, hand cart, in-transit custody and warehouses",
        "",
        f"Run at {report['timestamp']} on a {report['world']}.",
        "",
        "## 1 kg coal journey (615.9 km)",
        "",
        f"- Scheduled depart **{j['depart_minute']}**, arrive **{j['arrive_minute']}**; "
        f"distance **{j['distance_km']} km**",
        f"- Mid-trip: shipment #{mid['id']} status **{mid['status']}**, "
        f"in-transit balance **{mid['in_transit_balance']} kg**, available stock "
        f"**{mid['available_coal_stock']} kg**, dispatch txs {mid['dispatch_transaction_ids']}",
        f"- Arrival: status **{arr['status']}**, delivered minute **{arr['delivered_minute']}**, "
        f"warehouse #{arr['warehouse_id']}, delivery tx **{arr['delivery_transaction_id']}**, "
        f"available coal **{arr['available_coal_stock']} kg**, goal verified "
        f"**{arr['verified']}**",
        f"- Ledger transfer in delivery metadata: **{arr['delivery']['ledger_transfer']}**; "
        f"trip {arr['delivery']['trip_number']}/{arr['delivery']['trips_total']}",
        f"- Warehouse stock: {j['warehouses'][0]['stock'] if j['warehouses'] else {}}",
        "",
        "## Porter capacity splits bulk cargo (100 kg from deposit)",
        "",
        f"- Trips: **{p['trip_count']}**, amounts {p['amounts']} kg, vehicle "
        f"**{p['vehicle']}**, capacity **{p['capacity_kg']} kg**, total mass "
        f"**{p['total_mass_kg']} kg**",
        "",
        "## Hand cart built through the real production graph",
        "",
        f"- Goal #{c['goal_id']} status **{c['status']}**, verified **{c['verified']}**, "
        f"operations **{c['operations']}**",
        f"- Closure processes: {c['closure_processes']}",
        f"- Hand-cart stock **{c['hand_cart_stock']} piece**, production transactions "
        f"**{c['production_transactions']}**, mass balance **{c['mass_balance_ok']}**",
        "",
        "## Hand cart bulk plan (same 101 kg goal)",
        "",
        f"- Trips: **{cc['trip_count']}**, amounts {cc['amounts']} kg, vehicle "
        f"**{cc['vehicle']}**, capacity **{cc['capacity_kg']} kg**, total mass "
        f"**{cc['total_mass_kg']} kg**",
        "",
        "## Ledger and events",
        "",
        f"- Logistics transaction kinds: {report['logistics_transaction_kinds']}",
        f"- Event counts: {report['events']}",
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
        "journey": {
            "distance_km": report["journey"]["distance_km"],
            "mid": report["journey"]["mid_shipment"],
            "arrival": {k: report["journey"]["arrival"][k] for k in (
                "status", "delivered_minute", "delivery_transaction_id",
                "warehouse_id", "in_transit_balance", "available_coal_stock",
                "verified",
            )},
            "warehouses": report["journey"]["warehouses"],
        },
        "porter_bulk_plan": report["porter_bulk_plan"],
        "hand_cart_build": {k: report["hand_cart_build"][k] for k in (
            "status", "verified", "closure_processes", "operations",
            "hand_cart_stock", "production_transactions", "mass_balance_ok",
        )},
        "hand_cart_bulk_plan": report["hand_cart_bulk_plan"],
        "events": report["events"],
        "ledger": report["ledger"],
    }, ensure_ascii=False, indent=2))
