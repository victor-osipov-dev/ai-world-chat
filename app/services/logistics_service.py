"""Location-aware logistics: warehouses, in-transit custody and shipments.

A shipment is one porter trip. At departure, cargo is moved through the
double-entry ledger from available community stock (living humans and
controller warehouses) into a dedicated ``in_transit`` custody account owned by
the shipment; in-transit material is accounted for but unavailable to
production. On arrival it is transferred from custody into the destination
region's community warehouse account. No material is minted, duplicated or
silently teleported: dispatch and delivery are explicit ledger transactions.
"""
from __future__ import annotations

from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.core.parameters import get as param
from app.models.models import (
    Account, EventLog, Human, LogisticsShipment, ProductionGoal,
    ProductionOperation, Region, Warehouse,
)
from app.services.ledger_service import EPS, LedgerService, LedgerError


class LogisticsError(ValueError):
    pass


def _round(value: float, digits: int = 6) -> float:
    return round(float(value or 0.0), digits)


class LogisticsService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.ledger = LedgerService(session)

    # ---------- warehouses / accounts ----------
    async def get_or_create_warehouse(self, controller_agent_id: int,
                                      region_id: int) -> Warehouse:
        if region_id is None:
            raise LogisticsError("Destination region is required for a warehouse")
        warehouse = (await self.session.execute(
            select(Warehouse).where(
                Warehouse.controller_agent_id == int(controller_agent_id),
                Warehouse.region_id == int(region_id),
            )
        )).scalar_one_or_none()
        if warehouse is not None:
            return warehouse
        region = await self.session.get(Region, int(region_id))
        name = (f"{region.name if region else 'Region ' + str(region_id)} "
                "community warehouse")
        warehouse = Warehouse(
            controller_agent_id=int(controller_agent_id),
            region_id=int(region_id),
            name=name[:160],
        )
        self.session.add(warehouse)
        await self.session.flush()
        return warehouse

    async def warehouse_ids(self, controller_agent_id: int) -> list[int]:
        rows = (await self.session.execute(
            select(Warehouse.id).where(
                Warehouse.controller_agent_id == int(controller_agent_id)
            )
        )).scalars().all()
        return [int(x) for x in rows]

    async def community_accounts(self, controller_agent_id: int,
                                 resource_type: str) -> list[Account]:
        """Available community stock accounts: living humans first, then warehouses."""
        human_ids = list((await self.session.execute(
            select(Human.id).where(
                Human.controller_agent_id == int(controller_agent_id),
                Human.alive == True,  # noqa: E712
            ).order_by(Human.id)
        )).scalars().all())
        accounts: list[Account] = []
        if human_ids:
            accounts.extend(list((await self.session.execute(
                select(Account).where(
                    Account.owner_type == "human",
                    Account.owner_id.in_(human_ids),
                    Account.resource_type == resource_type,
                    Account.balance > EPS,
                ).order_by(Account.id)
            )).scalars().all()))
        wh_ids = await self.warehouse_ids(controller_agent_id)
        if wh_ids:
            accounts.extend(list((await self.session.execute(
                select(Account).where(
                    Account.owner_type == "warehouse",
                    Account.owner_id.in_(wh_ids),
                    Account.resource_type == resource_type,
                    Account.balance > EPS,
                ).order_by(Account.id)
            )).scalars().all()))
        return accounts

    async def _refund_account(self, controller_agent_id: int,
                              resource_type: str, unit: str) -> Account:
        living = (await self.session.execute(
            select(Human).where(
                Human.controller_agent_id == int(controller_agent_id),
                Human.alive == True,  # noqa: E712
            ).order_by(Human.id).limit(1)
        )).scalar_one_or_none()
        if living is not None:
            return await self.ledger.get_or_create_account(
                "human", living.id, resource_type, unit
            )
        any_human = (await self.session.execute(
            select(Human).where(
                Human.controller_agent_id == int(controller_agent_id)
            ).order_by(Human.id).limit(1)
        )).scalar_one_or_none()
        if any_human is not None:
            return await self.ledger.get_or_create_account(
                "human", any_human.id, resource_type, unit
            )
        wh_ids = await self.warehouse_ids(controller_agent_id)
        if wh_ids:
            return await self.ledger.get_or_create_account(
                "warehouse", wh_ids[0], resource_type, unit
            )
        raise LogisticsError(
            f"Controller {controller_agent_id} has no account to receive refund"
        )

    # ---------- shipment lifecycle ----------
    async def get_shipment_for_operation(self,
                                         operation_id: int) -> LogisticsShipment | None:
        return (await self.session.execute(
            select(LogisticsShipment).where(
                LogisticsShipment.operation_id == int(operation_id)
            ).order_by(LogisticsShipment.id.desc()).limit(1)
        )).scalar_one_or_none()

    async def ensure_shipment_for_operation(
        self, goal: ProductionGoal, op: ProductionOperation,
        depart_minute: int | None = None,
        arrive_minute: int | None = None,
        porter_human_id: int | None = None,
    ) -> LogisticsShipment:
        params = dict(op.parameters or {})
        resource = str(params.get("resource") or "")
        if not resource:
            raise LogisticsError(f"Transport operation {op.id} has no resource")
        unit = str(params.get("unit") or "unit")
        quantity = float(params.get("amount") or 0.0)
        if quantity <= 0:
            raise LogisticsError(f"Transport operation {op.id} has no cargo amount")
        mass_kg = float(params.get("load_mass_kg", params.get("mass_kg", 0.0)) or 0.0)
        to_region_id = params.get("to_region_id")
        if to_region_id is None:
            raise LogisticsError(
                f"Transport operation {op.id} has no destination region"
            )
        warehouse = await self.get_or_create_warehouse(
            goal.controller_agent_id, int(to_region_id)
        )
        depart = depart_minute
        if depart is None:
            depart = params.get("scheduled_start_minute")
        if depart is None:
            depart = op.started_minute
        arrive = arrive_minute
        if arrive is None:
            arrive = params.get("scheduled_end_minute")
        if arrive is None:
            arrive = op.ended_minute
        depart = int(depart if depart is not None else 0)
        arrive = int(max(depart, arrive if arrive is not None else depart))
        porter = (porter_human_id if porter_human_id is not None else
                  params.get("scheduled_lead_human_id") or op.actor_human_id)
        vehicle = str(params.get("vehicle_resource") or "porter")
        capacity_kg = float(params.get("capacity_kg") or 0.0)
        trip_number = int(params.get("trip_number") or 1)
        trips_total = int(params.get("trips_total") or 1)
        from_region_id = params.get("from_region_id")
        deposit_id = params.get("deposit_id")

        shipment = await self.get_shipment_for_operation(op.id)
        if shipment is None:
            shipment = LogisticsShipment(
                goal_id=goal.id, node_id=op.node_id, operation_id=op.id,
                controller_agent_id=goal.controller_agent_id,
                resource_type=resource, unit=unit, quantity=quantity,
                mass_kg=mass_kg,
                from_region_id=int(from_region_id) if from_region_id is not None else None,
                to_region_id=int(to_region_id),
                deposit_id=int(deposit_id) if deposit_id is not None else None,
                warehouse_id=warehouse.id,
                porter_human_id=int(porter) if porter is not None else None,
                vehicle_resource=vehicle, capacity_kg=capacity_kg,
                trip_number=trip_number, trips_total=trips_total,
                depart_minute=depart, arrive_minute=arrive,
                status="planned", extra_data={},
            )
            self.session.add(shipment)
            await self.session.flush()
            return shipment

        if shipment.status == "cancelled":
            shipment.status = "planned"
            shipment.started_minute = None
            shipment.delivered_minute = None
            shipment.extra_data = {}
        if shipment.status in ("planned", "in_transit"):
            shipment.warehouse_id = warehouse.id
            shipment.porter_human_id = int(porter) if porter is not None else None
            shipment.depart_minute = depart
            shipment.arrive_minute = arrive
            if shipment.status == "planned":
                shipment.quantity = quantity
                shipment.mass_kg = mass_kg
                shipment.vehicle_resource = vehicle
                shipment.capacity_kg = capacity_kg
                shipment.trip_number = trip_number
                shipment.trips_total = trips_total
                shipment.from_region_id = (
                    int(from_region_id) if from_region_id is not None else None
                )
                shipment.to_region_id = int(to_region_id)
                shipment.deposit_id = (
                    int(deposit_id) if deposit_id is not None else None
                )
                shipment.resource_type = resource
                shipment.unit = unit
        await self.session.flush()
        return shipment

    async def dispatch(self, shipment: LogisticsShipment, minute: int,
                       goal_id: int | None = None,
                       initiator_agent_id: int | None = None) -> dict:
        """Move cargo from available community stock into in-transit custody."""
        if shipment.status in ("in_transit", "delivered"):
            return {
                "shipment_id": shipment.id,
                "status": shipment.status,
                "already_dispatched": True,
                "dispatched_minute": shipment.started_minute,
                "dispatch_transaction_ids": list(
                    (shipment.extra_data or {}).get("dispatch_transaction_ids") or []
                ),
            }
        if shipment.status == "cancelled":
            raise LogisticsError(f"Shipment #{shipment.id} was cancelled")
        resource = shipment.resource_type
        quantity = float(shipment.quantity or 0.0)
        unit = shipment.unit or "unit"
        source_accounts = await self.community_accounts(
            shipment.controller_agent_id, resource
        )
        available = sum(float(acc.balance or 0.0) for acc in source_accounts)
        if available + EPS < quantity:
            raise LogisticsError(
                f"Not enough {resource} in community stock for transport dispatch: "
                f"need {quantity} {unit}, have {available}"
            )
        in_acc = await self.ledger.get_or_create_account(
            "in_transit", shipment.id, resource, unit
        )
        remaining = quantity
        dispatch_txs: list[int] = []
        source_breakdown: list[dict] = []
        for acc in source_accounts:
            if remaining <= EPS:
                break
            take = min(remaining, float(acc.balance or 0.0))
            if take <= EPS:
                continue
            tx = await self.ledger.transfer(
                acc.id, in_acc.id, take, kind="logistics_dispatch",
                description=(
                    f"Dispatch shipment #{shipment.id}: {take} {unit} {resource} "
                    f"from region {shipment.from_region_id} into in-transit custody"
                ),
                initiator_agent_id=initiator_agent_id,
                sim_minute=int(minute),
                meta={
                    "shipment_id": shipment.id,
                    "goal_id": goal_id if goal_id is not None else shipment.goal_id,
                    "operation_id": shipment.operation_id,
                    "resource": resource,
                    "from_region_id": shipment.from_region_id,
                    "to_region_id": shipment.to_region_id,
                    "porter_human_id": shipment.porter_human_id,
                    "trip_number": shipment.trip_number,
                    "trips_total": shipment.trips_total,
                    "vehicle_resource": shipment.vehicle_resource,
                    "phase": "dispatch",
                },
            )
            dispatch_txs.append(tx.id)
            source_breakdown.append({
                "account_id": acc.id,
                "owner_type": acc.owner_type,
                "owner_id": acc.owner_id,
                "amount": _round(take, 9),
                "transaction_id": tx.id,
            })
            remaining -= take
        if remaining > 1e-7 or not dispatch_txs:
            raise LogisticsError(
                f"Logistics dispatch could not move full shipment #{shipment.id}"
            )
        shipment.status = "in_transit"
        shipment.started_minute = int(minute)
        extra = dict(shipment.extra_data or {})
        extra.update({
            "dispatch_transaction_ids": dispatch_txs,
            "dispatched_minute": int(minute),
            "source_breakdown": source_breakdown,
            "in_transit_account_id": in_acc.id,
        })
        shipment.extra_data = extra
        flag_modified(shipment, "extra_data")
        self.session.add(EventLog(
            event_type="logistics_shipment_dispatched",
            agent_id=shipment.controller_agent_id,
            payload={
                "shipment_id": shipment.id,
                "goal_id": goal_id if goal_id is not None else shipment.goal_id,
                "operation_id": shipment.operation_id,
                "resource": resource,
                "quantity": _round(quantity, 9),
                "unit": unit,
                "mass_kg": _round(shipment.mass_kg, 6),
                "from_region_id": shipment.from_region_id,
                "to_region_id": shipment.to_region_id,
                "porter_human_id": shipment.porter_human_id,
                "vehicle_resource": shipment.vehicle_resource,
                "trip_number": shipment.trip_number,
                "trips_total": shipment.trips_total,
                "dispatch_transaction_ids": dispatch_txs,
                "minute": int(minute),
            },
        ))
        await self.session.flush()
        return {
            "shipment_id": shipment.id,
            "status": "in_transit",
            "already_dispatched": False,
            "dispatched_minute": int(minute),
            "in_transit_account_id": in_acc.id,
            "dispatch_transaction_ids": dispatch_txs,
            "source_breakdown": source_breakdown,
        }

    async def deliver(self, shipment: LogisticsShipment, minute: int,
                      goal_id: int | None = None,
                      initiator_agent_id: int | None = None) -> dict:
        """Move cargo from in-transit custody into the destination warehouse."""
        if shipment.status == "delivered":
            extra = shipment.extra_data or {}
            return {
                "shipment_id": shipment.id,
                "status": "delivered",
                "already_delivered": True,
                "warehouse_id": shipment.warehouse_id,
                "delivery_transaction_id": extra.get("delivery_transaction_id"),
                "delivered_minute": shipment.delivered_minute,
            }
        if shipment.status != "in_transit":
            raise LogisticsError(
                f"Shipment #{shipment.id} is '{shipment.status}', not in transit"
            )
        resource = shipment.resource_type
        quantity = float(shipment.quantity or 0.0)
        in_acc = await self.ledger.find_account(
            "in_transit", shipment.id, resource
        )
        if in_acc is None or float(in_acc.balance or 0.0) + EPS < quantity:
            have = float(in_acc.balance or 0.0) if in_acc else 0.0
            raise LogisticsError(
                f"In-transit custody for shipment #{shipment.id} has {have} "
                f"{shipment.unit} {resource}, need {quantity}"
            )
        warehouse = None
        if shipment.warehouse_id is not None:
            warehouse = await self.session.get(Warehouse, shipment.warehouse_id)
        if warehouse is None:
            warehouse = await self.get_or_create_warehouse(
                shipment.controller_agent_id, int(shipment.to_region_id)
            )
            shipment.warehouse_id = warehouse.id
        dest_acc = await self.ledger.get_or_create_account(
            "warehouse", warehouse.id, resource, in_acc.unit or shipment.unit or "unit"
        )
        tx = await self.ledger.transfer(
            in_acc.id, dest_acc.id, quantity, kind="logistics_delivery",
            description=(
                f"Deliver shipment #{shipment.id}: {quantity} "
                f"{shipment.unit} {resource} to {warehouse.name}"
            ),
            initiator_agent_id=initiator_agent_id,
            sim_minute=int(minute),
            meta={
                "shipment_id": shipment.id,
                "goal_id": goal_id if goal_id is not None else shipment.goal_id,
                "operation_id": shipment.operation_id,
                "resource": resource,
                "warehouse_id": warehouse.id,
                "from_region_id": shipment.from_region_id,
                "to_region_id": shipment.to_region_id,
                "porter_human_id": shipment.porter_human_id,
                "trip_number": shipment.trip_number,
                "trips_total": shipment.trips_total,
                "vehicle_resource": shipment.vehicle_resource,
                "phase": "delivery",
            },
        )
        shipment.status = "delivered"
        shipment.delivered_minute = int(minute)
        extra = dict(shipment.extra_data or {})
        extra.update({
            "delivery_transaction_id": tx.id,
            "delivered_minute": int(minute),
            "warehouse_account_id": dest_acc.id,
            "warehouse_id": warehouse.id,
        })
        shipment.extra_data = extra
        flag_modified(shipment, "extra_data")
        self.session.add(EventLog(
            event_type="logistics_shipment_delivered",
            agent_id=shipment.controller_agent_id,
            payload={
                "shipment_id": shipment.id,
                "goal_id": goal_id if goal_id is not None else shipment.goal_id,
                "operation_id": shipment.operation_id,
                "resource": resource,
                "quantity": _round(quantity, 9),
                "unit": shipment.unit,
                "warehouse_id": warehouse.id,
                "warehouse_account_id": dest_acc.id,
                "from_region_id": shipment.from_region_id,
                "to_region_id": shipment.to_region_id,
                "porter_human_id": shipment.porter_human_id,
                "trip_number": shipment.trip_number,
                "trips_total": shipment.trips_total,
                "delivery_transaction_id": tx.id,
                "minute": int(minute),
            },
        ))
        await self.session.flush()
        return {
            "shipment_id": shipment.id,
            "status": "delivered",
            "already_delivered": False,
            "warehouse_id": warehouse.id,
            "warehouse_name": warehouse.name,
            "warehouse_account_id": dest_acc.id,
            "delivery_transaction_id": tx.id,
            "delivered_minute": int(minute),
        }

    async def cancel_shipment(self, shipment: LogisticsShipment, minute: int,
                              reason: str = "") -> dict:
        if shipment.status in ("delivered", "cancelled"):
            return {
                "shipment_id": shipment.id, "status": shipment.status,
                "already_final": True,
            }
        refund_tx = None
        refunded = 0.0
        if shipment.status == "in_transit":
            in_acc = await self.ledger.find_account(
                "in_transit", shipment.id, shipment.resource_type
            )
            balance = float(in_acc.balance or 0.0) if in_acc else 0.0
            if in_acc is not None and balance > EPS:
                dest = await self._refund_account(
                    shipment.controller_agent_id, shipment.resource_type,
                    in_acc.unit or shipment.unit or "unit",
                )
                tx = await self.ledger.transfer(
                    in_acc.id, dest.id, balance, kind="logistics_refund",
                    description=(
                        f"Refund in-transit shipment #{shipment.id}: {balance} "
                        f"{shipment.unit} {shipment.resource_type} ({reason})"
                    ),
                    initiator_agent_id=shipment.controller_agent_id,
                    sim_minute=int(minute),
                    meta={
                        "shipment_id": shipment.id,
                        "goal_id": shipment.goal_id,
                        "resource": shipment.resource_type,
                        "reason": reason[:300],
                    },
                )
                refund_tx = tx.id
                refunded = balance
        shipment.status = "cancelled"
        extra = dict(shipment.extra_data or {})
        extra.update({
            "cancelled_minute": int(minute),
            "cancel_reason": reason[:300],
            "refund_transaction_id": refund_tx,
            "refunded_quantity": _round(refunded, 9),
        })
        shipment.extra_data = extra
        flag_modified(shipment, "extra_data")
        await self.session.flush()
        return {
            "shipment_id": shipment.id, "status": "cancelled",
            "refund_transaction_id": refund_tx,
            "refunded_quantity": _round(refunded, 9),
        }

    async def cancel_goal_shipments(self, goal_id: int, minute: int,
                                    reason: str = "") -> list[dict]:
        rows = list((await self.session.execute(
            select(LogisticsShipment).where(
                LogisticsShipment.goal_id == int(goal_id),
                LogisticsShipment.status.in_(("planned", "in_transit")),
            ).order_by(LogisticsShipment.id)
        )).scalars().all())
        results = []
        for shipment in rows:
            results.append(await self.cancel_shipment(shipment, minute, reason))
        return results

    async def start_due_shipments(self, now_minute: int,
                                  controller_agent_id: int | None = None) -> list[dict]:
        query = select(LogisticsShipment).where(
            LogisticsShipment.status == "planned",
            LogisticsShipment.depart_minute <= int(now_minute),
        ).order_by(LogisticsShipment.depart_minute, LogisticsShipment.id)
        if controller_agent_id is not None:
            query = query.where(
                LogisticsShipment.controller_agent_id == int(controller_agent_id)
            )
        shipments = list((await self.session.execute(query)).scalars().all())
        started: list[dict] = []
        for shipment in shipments:
            if shipment.operation_id is not None:
                op = await self.session.get(ProductionOperation, shipment.operation_id)
                if op is None or op.status != "scheduled":
                    continue
            if shipment.goal_id is not None:
                goal = await self.session.get(ProductionGoal, shipment.goal_id)
                if goal is None or goal.status not in ("scheduled", "in_progress"):
                    continue
            try:
                result = await self.dispatch(
                    shipment, int(shipment.depart_minute),
                    goal_id=shipment.goal_id,
                    initiator_agent_id=shipment.controller_agent_id,
                )
            except (LogisticsError, LedgerError) as exc:
                extra = dict(shipment.extra_data or {})
                extra["last_dispatch_error"] = str(exc)[:300]
                shipment.extra_data = extra
                flag_modified(shipment, "extra_data")
                continue
            if not result.get("already_dispatched"):
                started.append({
                    "shipment_id": shipment.id,
                    "operation_id": shipment.operation_id,
                    "goal_id": shipment.goal_id,
                    "resource": shipment.resource_type,
                    "quantity": _round(shipment.quantity, 9),
                    "unit": shipment.unit,
                    "mass_kg": _round(shipment.mass_kg, 6),
                    "depart_minute": shipment.depart_minute,
                    "trip_number": shipment.trip_number,
                    "trips_total": shipment.trips_total,
                    "dispatch_transaction_ids": result.get("dispatch_transaction_ids"),
                })
        return started

    # ---------- inspection / API ----------
    async def shipment_dict(self, shipment: LogisticsShipment) -> dict:
        in_acc = await self.ledger.find_account(
            "in_transit", shipment.id, shipment.resource_type
        )
        extra = shipment.extra_data or {}
        return {
            "id": shipment.id,
            "goal_id": shipment.goal_id,
            "node_id": shipment.node_id,
            "operation_id": shipment.operation_id,
            "controller_agent_id": shipment.controller_agent_id,
            "resource": shipment.resource_type,
            "unit": shipment.unit,
            "quantity": _round(shipment.quantity, 9),
            "mass_kg": _round(shipment.mass_kg, 6),
            "from_region_id": shipment.from_region_id,
            "to_region_id": shipment.to_region_id,
            "deposit_id": shipment.deposit_id,
            "warehouse_id": shipment.warehouse_id,
            "porter_human_id": shipment.porter_human_id,
            "vehicle_resource": shipment.vehicle_resource,
            "capacity_kg": _round(shipment.capacity_kg, 6),
            "trip_number": shipment.trip_number,
            "trips_total": shipment.trips_total,
            "depart_minute": shipment.depart_minute,
            "arrive_minute": shipment.arrive_minute,
            "status": shipment.status,
            "started_minute": shipment.started_minute,
            "delivered_minute": shipment.delivered_minute,
            "in_transit_balance": _round(
                float(in_acc.balance or 0.0) if in_acc else 0.0, 9
            ),
            "dispatch_transaction_ids": list(extra.get("dispatch_transaction_ids") or []),
            "delivery_transaction_id": extra.get("delivery_transaction_id"),
            "last_dispatch_error": extra.get("last_dispatch_error"),
            "extra_data": extra,
        }

    async def list_shipments(self, controller_agent_id: int | None = None,
                             status: str | None = None,
                             limit: int = 100) -> list[dict]:
        query = select(LogisticsShipment).order_by(LogisticsShipment.id.desc())
        if controller_agent_id is not None:
            query = query.where(
                LogisticsShipment.controller_agent_id == int(controller_agent_id)
            )
        if status:
            query = query.where(LogisticsShipment.status == str(status))
        query = query.limit(max(1, min(int(limit), 500)))
        rows = list((await self.session.execute(query)).scalars().all())
        return [await self.shipment_dict(row) for row in rows]

    async def list_warehouses(self, controller_agent_id: int | None = None) -> list[dict]:
        query = select(Warehouse).order_by(Warehouse.id)
        if controller_agent_id is not None:
            query = query.where(
                Warehouse.controller_agent_id == int(controller_agent_id)
            )
        rows = list((await self.session.execute(query)).scalars().all())
        result = []
        for wh in rows:
            accounts = list((await self.session.execute(
                select(Account).where(
                    Account.owner_type == "warehouse",
                    Account.owner_id == wh.id,
                    Account.balance > EPS,
                ).order_by(Account.resource_type)
            )).scalars().all())
            stock = {
                acc.resource_type: {
                    "balance": _round(acc.balance, 9),
                    "unit": acc.unit,
                    "account_id": acc.id,
                }
                for acc in accounts
            }
            result.append({
                "id": wh.id,
                "controller_agent_id": wh.controller_agent_id,
                "region_id": wh.region_id,
                "name": wh.name,
                "stock": stock,
            })
        return result

    async def in_transit_totals(self, controller_agent_id: int | None = None) -> dict:
        query = select(Account).where(
            Account.owner_type == "in_transit",
            Account.balance > EPS,
        )
        rows = list((await self.session.execute(query)).scalars().all())
        totals: dict[str, float] = defaultdict(float)
        for acc in rows:
            if controller_agent_id is not None:
                shipment = await self.session.get(LogisticsShipment, acc.owner_id)
                if shipment is None or shipment.controller_agent_id != int(controller_agent_id):
                    continue
            totals[acc.resource_type] += float(acc.balance or 0.0)
        return {res: _round(amount, 9) for res, amount in sorted(totals.items())}

    async def metrics(self, controller_agent_id: int | None = None,
                      status: str | None = None, limit: int = 100) -> dict:
        return {
            "cargo_capacity_kg": {
                "porter": float(param("logistics.porter_carry_capacity_kg")),
                "hand_cart": float(param("logistics.hand_cart_capacity_kg")),
            },
            "warehouses": await self.list_warehouses(controller_agent_id),
            "shipments": await self.list_shipments(
                controller_agent_id, status=status, limit=limit
            ),
            "in_transit": await self.in_transit_totals(controller_agent_id),
        }
