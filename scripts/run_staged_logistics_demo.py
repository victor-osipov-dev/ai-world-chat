"""Stage 29 demo: staged multi-leg logistics through an intermediate warehouse.

Builds a fresh world, plans 1 kg of Ethiopian Highland coal to Omo Kibish via
the Afar Depression warehouse, then advances the world clock through leg 1
departure (in-transit custody), leg 1 arrival (cargo stored in the Afar
warehouse), leg 2 departure (dispatch from the Afar warehouse only), and
leg 2 arrival (delivery to the Omo Kibish warehouse). Records route legs,
ledger transactions and conservation.

Writes data/experiments/staged_logistics_demo.{json,md}.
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
    Agent, Base, Human, LedgerTransaction, Region,
)
from app.services.ledger_service import LedgerService
from app.services.logistics_service import LogisticsService
from app.services.production_service import ProductionService
from app.services.world_service import WorldService

OUT_JSON = Path("data/experiments/staged_logistics_demo.json")
OUT_MD = Path("data/experiments/staged_logistics_demo.md")


async def _genesis_count(s: AsyncSession) -> int:
    return int((await s.execute(
        select(func.count(LedgerTransaction.id))
        .where(LedgerTransaction.kind == "genesis")
    )).scalar_one())


async def run_demo() -> dict:
    tmp = tempfile.mkdtemp(prefix="world_stage29_")
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{os.path.join(tmp, 'demo.db')}"
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    s = Session()
    try:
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
        human_ids = [h.id for h in humans]
        svc = ProductionService(s)
        logistics = LogisticsService(s)
        ledger = LedgerService(s)
        genesis_before = await _genesis_count(s)

        goal = await svc.plan_goal(
            1, "coal", 1.0, "kg",
            {"grade": "raw", "via": "afar"}, ["coal_quality_ok"],
            title="Staged coal via Afar",
        )
        assert goal["report"]["feasible"] is True, goal["report"]["blockers"]
        logistics_node = next(n for n in goal["nodes"] if n["kind"] == "logistics")
        spec = logistics_node["specification"]["task_spec"]
        scheduled = await svc.schedule_goal(goal["id"])
        transport_ops = [
            op for op in scheduled["operations"]
            if op["action"] == "transport_material"
        ]
        dep1 = int(transport_ops[0]["started_minute"])
        arr1 = int(transport_ops[0]["ended_minute"])
        dep2 = int(transport_ops[1]["started_minute"])
        arr2 = int(transport_ops[1]["ended_minute"])
        shipments = {x["leg_index"]: x for x in await logistics.list_shipments(1)}
        waypoint_warehouse_id = shipments[1]["warehouse_id"]
        home_warehouse_id = shipments[2]["warehouse_id"]

        await svc.process_due_operations(dep1 + 1, commit=True)
        mid1_ships = {x["leg_index"]: x for x in await logistics.list_shipments(1)}
        mid1 = {
            "leg1_status": mid1_ships[1]["status"],
            "leg1_in_transit": mid1_ships[1]["in_transit_balance"],
            "available_stock": await svc._stock_map(human_ids),
            "waypoint_stock": next(
                w for w in await logistics.list_warehouses(1)
                if w["id"] == waypoint_warehouse_id
            )["stock"],
        }
        await svc.process_due_operations(arr1, commit=True)
        at_arr1_ships = {x["leg_index"]: x for x in await logistics.list_shipments(1)}
        warehouses_arr1 = {
            w["id"]: w for w in await logistics.list_warehouses(1)
        }
        staged = {
            "leg1_status": at_arr1_ships[1]["status"],
            "leg1_delivery_tx": at_arr1_ships[1]["delivery_transaction_id"],
            "leg2_status": at_arr1_ships[2]["status"],
            "in_transit": await logistics.in_transit_totals(1),
            "waypoint_warehouse": warehouses_arr1[waypoint_warehouse_id],
            "home_warehouse": warehouses_arr1[home_warehouse_id],
            "available_stock": await svc._stock_map(human_ids),
        }
        await svc.process_due_operations(dep2 + 1, commit=True)
        mid2_ships = {x["leg_index"]: x for x in await logistics.list_shipments(1)}
        mid2 = {
            "leg2_status": mid2_ships[2]["status"],
            "leg2_in_transit": mid2_ships[2]["in_transit_balance"],
            "waypoint_stock": next(
                w for w in await logistics.list_warehouses(1)
                if w["id"] == waypoint_warehouse_id
            )["stock"],
        }
        await svc.process_due_operations(arr2, commit=True)
        final_ships = {x["leg_index"]: x for x in await logistics.list_shipments(1)}
        warehouses_final = {
            w["id"]: w for w in await logistics.list_warehouses(1)
        }
        final_goal = await svc.get_goal(goal["id"])
        audit = await ledger.audit()
        dispatch_txs = list((await s.execute(
            select(LedgerTransaction).where(
                LedgerTransaction.kind == "logistics_dispatch"
            ).order_by(LedgerTransaction.id)
        )).scalars().all())
        delivery_txs = list((await s.execute(
            select(LedgerTransaction).where(
                LedgerTransaction.kind == "logistics_delivery"
            ).order_by(LedgerTransaction.id)
        )).scalars().all())
        return {
            "timestamp": datetime.utcnow().isoformat(),
            "world": "fresh temp SQLite world seeded from app/assets/geo/world_seed.json",
            "route": {
                "goal_id": goal["id"],
                "title": goal["title"],
                "result_requirements": spec["result_requirements"],
                "legs": [
                    {
                        "leg_index": op["parameters"]["leg_index"],
                        "from_region_id": op["parameters"]["from_region_id"],
                        "to_region_id": op["parameters"]["to_region_id"],
                        "distance_km": op["parameters"]["distance_km"],
                        "round_trip_distance_km": op["parameters"]["round_trip_distance_km"],
                        "started_minute": op["started_minute"],
                        "ended_minute": op["ended_minute"],
                        "elapsed_minutes": op["duration_minutes"],
                    }
                    for op in transport_ops
                ],
                "route_id": shipments[1]["route_id"],
                "route_regions": shipments[1]["route_regions"],
            },
            "timeline": {
                "leg1_depart": dep1, "leg1_arrive": arr1,
                "leg2_depart": dep2, "leg2_arrive": arr2,
            },
            "mid_leg1": mid1,
            "staged_at_waypoint": staged,
            "mid_leg2": mid2,
            "final": {
                "goal_status": final_goal["status"],
                "leg1_status": final_ships[1]["status"],
                "leg2_status": final_ships[2]["status"],
                "leg1_delivery_tx": final_ships[1]["delivery_transaction_id"],
                "leg2_delivery_tx": final_ships[2]["delivery_transaction_id"],
                "waypoint_warehouse": warehouses_final[waypoint_warehouse_id],
                "home_warehouse": warehouses_final[home_warehouse_id],
                "available_stock": await svc._stock_map(human_ids),
            },
            "ledger": {
                "balanced": audit["balanced"],
                "unproven_production": len(audit["unproven_production"]),
                "negative_accounts": len(audit["negative_accounts"]),
                "genesis_before": genesis_before,
                "genesis_after": await _genesis_count(s),
                "dispatch_transactions": [
                    {"id": tx.id, **{k: (tx.meta or {}).get(k) for k in (
                        "shipment_id", "leg_index", "legs_total", "source_warehouse_id",
                        "route_id", "from_region_id", "to_region_id",
                    )}}
                    for tx in dispatch_txs
                ],
                "delivery_transactions": [
                    {"id": tx.id, **{k: (tx.meta or {}).get(k) for k in (
                        "shipment_id", "leg_index", "legs_total", "warehouse_id",
                        "route_id", "from_region_id", "to_region_id",
                    )}}
                    for tx in delivery_txs
                ],
            },
        }
    finally:
        await s.close()
        await engine.dispose()


def write_reports(report: dict) -> None:
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    route = report["route"]
    r = route["result_requirements"]
    tl = report["timeline"]
    staged = report["staged_at_waypoint"]
    final = report["final"]
    led = report["ledger"]
    lines = [
        "# Stage 29 demo: staged multi-leg logistics through an intermediate warehouse",
        "",
        f"Run at {report['timestamp']} on a {report['world']}.",
        "",
        "## Route",
        "",
        f"- Goal #{route['goal_id']} '{route['title']}': **{r['leg_count']} legs**, "
        f"route regions {route['route_regions']} "
        f"(waypoints {r['waypoint_region_ids']}), trip_count={r['trip_count']}",
        f"- Route id: `{route['route_id']}`",
        "",
        "| leg | from region | to region | distance km | round trip km | depart | arrive |",
        "|---|---|---|---|---|---|---|",
        *[
            f"| {leg['leg_index']} | {leg['from_region_id']} | {leg['to_region_id']} | "
            f"{leg['distance_km']} | {leg['round_trip_distance_km']} | "
            f"{leg['started_minute']} | {leg['ended_minute']} |"
            for leg in route["legs"]
        ],
        "",
        "## Custody timeline",
        "",
        f"- Leg 1 departs at minute {tl['leg1_depart']}: status "
        f"**{report['mid_leg1']['leg1_status']}**, in-transit "
        f"**{report['mid_leg1']['leg1_in_transit']} kg**, available coal stock "
        f"**{report['mid_leg1']['available_stock'].get('coal', 0.0)} kg**",
        f"- Leg 1 arrives at minute {tl['leg1_arrive']}: status "
        f"**{staged['leg1_status']}** (tx #{staged['leg1_delivery_tx']}); "
        f"Afar intermediate warehouse stock: **{staged['waypoint_warehouse']['stock']}**; "
        f"home warehouse stock: **{staged['home_warehouse']['stock']}**; "
        f"leg 2 status **{staged['leg2_status']}**",
        f"- Leg 2 departs at minute {tl['leg2_depart']}: status "
        f"**{report['mid_leg2']['leg2_status']}**, in-transit "
        f"**{report['mid_leg2']['leg2_in_transit']} kg**, "
        f"Afar warehouse stock after dispatch **{report['mid_leg2']['waypoint_stock']}**",
        f"- Leg 2 arrives at minute {tl['leg2_arrive']}: goal **{final['goal_status']}**, "
        f"home warehouse stock **{final['home_warehouse']['stock']}**, "
        f"Afar warehouse stock **{final['waypoint_warehouse']['stock']}**, "
        f"available coal **{final['available_stock'].get('coal', 0.0)} kg**",
        "",
        "## Ledger",
        "",
        f"- dispatch transactions: {led['dispatch_transactions']}",
        f"- delivery transactions: {led['delivery_transactions']}",
        f"- balanced **{led['balanced']}**, unproven **{led['unproven_production']}**, "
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
        "route": report["route"]["result_requirements"],
        "staged": report["staged_at_waypoint"],
        "final": report["final"],
        "ledger": {k: report["ledger"][k] for k in (
            "balanced", "unproven_production", "negative_accounts",
            "genesis_before", "genesis_after",
        )},
    }, ensure_ascii=False, indent=2))
