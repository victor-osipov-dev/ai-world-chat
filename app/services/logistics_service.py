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


#: Stored resources whose shelf life is modelled, mapped to their
#: half-life parameter. Resources not listed here do not spoil in storage
#: (metals, minerals, timber, fibre, water).
SPOILAGE_HALF_LIFE_KEYS: dict[str, str] = {
    "food": "logistics.spoilage_half_life_days_food",
    "grain": "logistics.spoilage_half_life_days_grain",
    "wild_game": "logistics.spoilage_half_life_days_wild_game",
    "fish": "logistics.spoilage_half_life_days_fish",
}


class LogisticsService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.ledger = LedgerService(session)

    # ---------- warehouses / accounts ----------
    async def get_or_create_warehouse(self, controller_agent_id: int,
                                      region_id: int, *,
                                      name: str | None = None,
                                      owner_type: str = "controller",
                                      owner_human_id: int | None = None,
                                      fee_resource: str = "food",
                                      storage_fee_per_kg_day: float | None = None,
                                      handling_fee_per_kg: float | None = None,
                                      insurance_fee_per_kg: float | None = None
                                      ) -> Warehouse:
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
        warehouse_name = (str(name or "").strip()
                          or f"{region.name if region else 'Region ' + str(region_id)} "
                          "community warehouse")
        warehouse = Warehouse(
            controller_agent_id=int(controller_agent_id),
            region_id=int(region_id),
            name=warehouse_name[:160],
            owner_type=owner_type if owner_type in ("controller", "human") else "controller",
            owner_human_id=(int(owner_human_id)
                            if owner_type == "human" and owner_human_id is not None
                            else None),
            fee_resource=str(fee_resource or "food")[:40],
            storage_fee_per_kg_day=storage_fee_per_kg_day,
            handling_fee_per_kg=handling_fee_per_kg,
            insurance_fee_per_kg=insurance_fee_per_kg,
            extra_data={"fee_history": [], "fee_totals": {}},
        )
        self.session.add(warehouse)
        await self.session.flush()
        return warehouse

    async def set_warehouse_terms(self, controller_agent_id: int, region_id: int,
                                  *, owner_type: str = "controller",
                                  owner_human_id: int | None = None,
                                  fee_resource: str = "food",
                                  storage_fee_per_kg_day: float | None = None,
                                  handling_fee_per_kg: float | None = None,
                                  insurance_fee_per_kg: float | None = None,
                                  name: str | None = None,
                                  minute: int | None = None) -> dict:
        """Configure ownership/stewardship and service fee terms of a regional
        warehouse. `controller_agent_id` is the operating controller; fees are
        paid from community stock to the owner (controller treasury or a named
        human owner)."""
        owner_type = str(owner_type or "controller").strip().lower()
        if owner_type not in ("controller", "human"):
            raise LogisticsError("owner_type must be 'controller' or 'human'")
        owner: Human | None = None
        if owner_type == "human":
            if owner_human_id is None:
                raise LogisticsError("owner_human_id is required for human ownership")
            owner = await self.session.get(Human, int(owner_human_id))
            if owner is None or not owner.alive:
                raise LogisticsError(
                    f"Warehouse owner human {owner_human_id} is not a living human"
                )
        for label, value in (
            ("storage_fee_per_kg_day", storage_fee_per_kg_day),
            ("handling_fee_per_kg", handling_fee_per_kg),
            ("insurance_fee_per_kg", insurance_fee_per_kg),
        ):
            if value is not None and float(value) < 0:
                raise LogisticsError(f"{label} cannot be negative")
        warehouse = await self.get_or_create_warehouse(
            controller_agent_id, region_id, name=name,
        )
        if name:
            warehouse.name = str(name).strip()[:160] or warehouse.name
        warehouse.owner_type = owner_type
        warehouse.owner_human_id = int(owner.id) if owner is not None else None
        warehouse.fee_resource = str(fee_resource or "food").strip()[:40] or "food"
        warehouse.storage_fee_per_kg_day = (
            round(float(storage_fee_per_kg_day), 8)
            if storage_fee_per_kg_day is not None else None
        )
        warehouse.handling_fee_per_kg = (
            round(float(handling_fee_per_kg), 8)
            if handling_fee_per_kg is not None else None
        )
        warehouse.insurance_fee_per_kg = (
            round(float(insurance_fee_per_kg), 8)
            if insurance_fee_per_kg is not None else None
        )
        extra = dict(warehouse.extra_data or {})
        extra["terms_updated_minute"] = minute
        extra["terms_updated_by_controller"] = int(controller_agent_id)
        warehouse.extra_data = extra
        flag_modified(warehouse, "extra_data")
        await self.session.flush()
        return await self.serialize_warehouse(warehouse)

    def spoilage_half_life_days(self, resource: str) -> float:
        """Registered shelf-life half-life for a stored resource (0 = stable)."""
        key = SPOILAGE_HALF_LIFE_KEYS.get(str(resource))
        return float(param(key)) if key else 0.0

    def spoilage_fraction(self, resource: str, days: float) -> float:
        """Fraction lost after `days` of storage from an exponential decay."""
        half_life = self.spoilage_half_life_days(resource)
        if half_life <= 0 or float(days) <= 0:
            return 0.0
        return 1.0 - 0.5 ** (float(days) / half_life)

    def warehouse_fee_terms(self, warehouse: Warehouse) -> dict:
        storage_rate = (
            float(warehouse.storage_fee_per_kg_day)
            if warehouse.storage_fee_per_kg_day is not None
            else float(param("logistics.warehouse_storage_fee_kg_per_kg_day"))
        )
        handling_rate = (
            float(warehouse.handling_fee_per_kg)
            if warehouse.handling_fee_per_kg is not None
            else float(param("logistics.warehouse_handling_fee_kg_per_kg"))
        )
        insurance_rate = (
            float(warehouse.insurance_fee_per_kg)
            if warehouse.insurance_fee_per_kg is not None
            else float(param("logistics.warehouse_insurance_fee_kg_per_kg"))
        )
        included_days = float(
            param("logistics.warehouse_storage_included_days")
        )
        return {
            "controller_agent_id": warehouse.controller_agent_id,
            "owner_type": warehouse.owner_type or "controller",
            "owner_human_id": warehouse.owner_human_id,
            "fee_resource": warehouse.fee_resource or "food",
            "storage_fee_per_kg_day": storage_rate,
            "handling_fee_per_kg": handling_rate,
            "insurance_fee_per_kg": insurance_rate,
            "storage_included_days": included_days,
            "rate_overrides": {
                "storage_fee_per_kg_day": warehouse.storage_fee_per_kg_day,
                "handling_fee_per_kg": warehouse.handling_fee_per_kg,
                "insurance_fee_per_kg": warehouse.insurance_fee_per_kg,
            },
        }

    async def _warehouse_owner_account(self, warehouse: Warehouse) -> Account:
        resource = warehouse.fee_resource or "food"
        if (warehouse.owner_type == "human"
                and warehouse.owner_human_id is not None):
            return await self.ledger.get_or_create_account(
                "human", int(warehouse.owner_human_id), resource, "kg"
            )
        return await self.ledger.get_or_create_account(
            "treasury", int(warehouse.controller_agent_id), resource, "kg"
        )

    async def _plan_fee_payment(self, warehouse: Warehouse, amount: float
                                ) -> dict | None:
        """Validate and plan a ledger fee transfer to the warehouse owner."""
        if amount <= EPS:
            return None
        resource = warehouse.fee_resource or "food"
        human_ids = list((await self.session.execute(
            select(Human.id).where(
                Human.controller_agent_id == int(warehouse.controller_agent_id),
                Human.alive == True,  # noqa: E712
            ).order_by(Human.id)
        )).scalars().all())
        exclude_owner = (
            int(warehouse.owner_human_id)
            if (warehouse.owner_type == "human"
                and warehouse.owner_human_id is not None) else None
        )
        candidates = [int(x) for x in human_ids if int(x) != exclude_owner]
        accounts: list[Account] = []
        if candidates:
            accounts = list((await self.session.execute(
                select(Account).where(
                    Account.owner_type == "human",
                    Account.owner_id.in_(candidates),
                    Account.resource_type == resource,
                    Account.balance > EPS,
                ).order_by(Account.id)
            )).scalars().all())
        available = sum(float(acc.balance or 0.0) for acc in accounts)
        if available + EPS < amount:
            raise LogisticsError(
                f"Insufficient {resource} in community stock to pay warehouse "
                f"fee of {_round(amount)} kg at warehouse #{warehouse.id} "
                f"(available {_round(available)})"
            )
        remaining = float(amount)
        plan: list[tuple[Account, float]] = []
        for account in accounts:
            if remaining <= EPS:
                break
            take = min(remaining, float(account.balance or 0.0))
            if take > EPS:
                plan.append((account, take))
                remaining -= take
        owner_account = await self._warehouse_owner_account(warehouse)
        return {
            "fee_resource": resource,
            "owner_account": owner_account,
            "plan": plan,
            "amount": _round(amount),
        }

    async def _execute_fee_payment(self, shipment: LogisticsShipment,
                                   warehouse: Warehouse, fee_type: str,
                                   basis_kg: float, rate: float,
                                   planned: dict, minute: int,
                                   extra_meta: dict | None = None) -> dict:
        amount = _round(float(planned.get("amount") or 0.0), 6)
        resource = planned["fee_resource"]
        owner_account: Account = planned["owner_account"]
        kind = ("logistics_handling_fee" if fee_type == "handling"
                else "logistics_insurance_fee" if fee_type == "insurance"
                else "logistics_storage_fee")
        tx_ids: list[int] = []
        payments: list[dict] = []
        for account, take in planned["plan"]:
            take = _round(min(take, amount), 6)
            if take <= EPS:
                continue
            tx = await self.ledger.transfer(
                account.id, owner_account.id, take, kind=kind,
                description=(
                    f"Warehouse {fee_type} fee for shipment #{shipment.id} at "
                    f"warehouse #{warehouse.id}: {take} kg {resource} "
                    f"(basis {_round(basis_kg, 3)} kg, rate {rate:g})"
                ),
                initiator_agent_id=shipment.controller_agent_id,
                sim_minute=int(minute),
                meta={
                    "phase": "warehouse_fee",
                    "fee_type": fee_type,
                    "fee_resource": resource,
                    "fee_amount": amount,
                    "basis_kg": _round(basis_kg, 6),
                    "rate": round(float(rate), 8),
                    "warehouse_id": warehouse.id,
                    "shipment_id": shipment.id,
                    "goal_id": shipment.goal_id,
                    "controller_agent_id": warehouse.controller_agent_id,
                    "owner_type": warehouse.owner_type or "controller",
                    "owner_human_id": warehouse.owner_human_id,
                    "owner_account_id": owner_account.id,
                    "leg_index": int(shipment.leg_index or 1),
                    "legs_total": int(shipment.legs_total or 1),
                    "trip_number": shipment.trip_number,
                    "payer_human_id": account.owner_id,
                    "payer_account_id": account.id,
                    **dict(extra_meta or {}),
                },
            )
            tx_ids.append(tx.id)
            payments.append({
                "payer_human_id": account.owner_id,
                "account_id": account.id,
                "amount": take,
                "transaction_id": tx.id,
            })
        if not tx_ids:
            raise LogisticsError(
                f"Warehouse fee plan for shipment #{shipment.id} moved nothing"
            )
        fee_record = {
            "fee_type": fee_type,
            "resource": resource,
            "amount": amount,
            "basis_kg": _round(basis_kg, 6),
            "rate": round(float(rate), 8),
            "owner_type": warehouse.owner_type or "controller",
            "owner_human_id": warehouse.owner_human_id,
            "owner_account_id": owner_account.id,
            "transaction_ids": tx_ids,
            "payments": payments,
            "minute": int(minute),
            **(dict(extra_meta or {})),
        }
        extra = dict(warehouse.extra_data or {})
        totals = dict(extra.get("fee_totals") or {})
        key = f"{fee_type}:{resource}"
        totals[key] = _round(float(totals.get(key) or 0.0) + amount, 6)
        extra["fee_totals"] = totals
        history = list(extra.get("fee_history") or [])
        history.append({
            "minute": int(minute), "shipment_id": shipment.id,
            "fee_type": fee_type, "resource": resource,
            "amount": amount, "transaction_ids": tx_ids,
        })
        extra["fee_history"] = history[-100:]
        warehouse.extra_data = extra
        flag_modified(warehouse, "extra_data")
        return fee_record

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
        leg_index = max(1, int(params.get("leg_index") or 1))
        legs_total = max(leg_index, int(params.get("legs_total") or 1))
        route_id = (str(params.get("route_id"))[:200]
                    if params.get("route_id") else None)
        route_regions = [
            int(x) for x in (params.get("route_regions") or [])
        ]
        staging = bool(legs_total > 1 or params.get("staging"))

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
                leg_index=leg_index, legs_total=legs_total,
                route_id=route_id,
                depart_minute=depart, arrive_minute=arrive,
                status="planned",
                extra_data={
                    "route_regions": route_regions,
                    "staging": staging,
                    "waypoint_region_id": (
                        int(to_region_id) if leg_index < legs_total else None
                    ),
                },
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
                shipment.leg_index = leg_index
                shipment.legs_total = legs_total
                shipment.route_id = route_id
                shipment.from_region_id = (
                    int(from_region_id) if from_region_id is not None else None
                )
                shipment.to_region_id = int(to_region_id)
                shipment.deposit_id = (
                    int(deposit_id) if deposit_id is not None else None
                )
                shipment.resource_type = resource
                shipment.unit = unit
                extra = dict(shipment.extra_data or {})
                extra.update({
                    "route_regions": route_regions,
                    "staging": staging,
                    "waypoint_region_id": (
                        int(to_region_id) if leg_index < legs_total else None
                    ),
                })
                shipment.extra_data = extra
                flag_modified(shipment, "extra_data")
        await self.session.flush()
        return shipment

    async def _source_accounts_for_shipment(
        self, shipment: LogisticsShipment, resource: str
    ) -> tuple[list[Account], int | None]:
        """Dispatch sources: community stock on leg 1, staging warehouse later.

        Multi-leg routes stage cargo in the warehouse at each intermediate
        region. A later leg must lift that exact staged stock, never arbitrary
        community material elsewhere, so the ledger enforces route custody.
        """
        extra = dict(shipment.extra_data or {})
        leg_index = int(shipment.leg_index or 1)
        if leg_index > 1:
            warehouse_id = extra.get("source_warehouse_id")
            warehouse = None
            if warehouse_id is not None:
                warehouse = await self.session.get(Warehouse, int(warehouse_id))
                if (warehouse is not None
                        and warehouse.controller_agent_id
                        != shipment.controller_agent_id):
                    warehouse = None
            if warehouse is None and shipment.from_region_id is not None:
                warehouse = (await self.session.execute(
                    select(Warehouse).where(
                        Warehouse.controller_agent_id
                        == shipment.controller_agent_id,
                        Warehouse.region_id == int(shipment.from_region_id),
                    )
                )).scalar_one_or_none()
            if warehouse is None:
                raise LogisticsError(
                    f"Staging warehouse at region {shipment.from_region_id} "
                    f"not found for shipment #{shipment.id} leg "
                    f"{shipment.leg_index}/{shipment.legs_total}"
                )
            account = await self.ledger.find_account(
                "warehouse", warehouse.id, resource
            )
            accounts = (
                [account] if account is not None
                and float(account.balance or 0.0) > EPS else []
            )
            return accounts, warehouse.id
        return await self.community_accounts(
            shipment.controller_agent_id, resource
        ), None

    async def dispatch(self, shipment: LogisticsShipment, minute: int,
                       goal_id: int | None = None,
                       initiator_agent_id: int | None = None) -> dict:
        """Move cargo from available stock into segment-level custody."""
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
        leg_index = int(shipment.leg_index or 1)
        legs_total = int(shipment.legs_total or 1)
        route_id = shipment.route_id
        source_accounts, source_warehouse_id = (
            await self._source_accounts_for_shipment(shipment, resource)
        )
        available = sum(float(acc.balance or 0.0) for acc in source_accounts)
        if available + EPS < quantity:
            scope = (f"staging warehouse #{source_warehouse_id}"
                     if source_warehouse_id is not None else "community stock")
            raise LogisticsError(
                f"Not enough {resource} in {scope} for transport dispatch: "
                f"need {quantity} {unit}, have {available}"
            )
        in_acc = await self.ledger.get_or_create_account(
            "in_transit", shipment.id, resource, unit
        )
        # A later leg lifting cargo from a staging warehouse pays any storage
        # fee accrued beyond the prepaid included days and loses perishable
        # cargo to spoilage during storage.
        overstay_prepared = None
        spoilage_record = None
        if leg_index > 1 and source_warehouse_id is not None:
            staging = await self.session.get(Warehouse, int(source_warehouse_id))
            previous = (await self.session.execute(
                select(LogisticsShipment).where(
                    LogisticsShipment.route_id == route_id,
                    LogisticsShipment.trip_number == shipment.trip_number,
                    LogisticsShipment.leg_index == leg_index - 1,
                    LogisticsShipment.status == "delivered",
                ).order_by(LogisticsShipment.id.desc()).limit(1)
            )).scalar_one_or_none()
            if (staging is not None and previous is not None
                    and previous.delivered_minute is not None):
                terms = self.warehouse_fee_terms(staging)
                basis_kg = float(shipment.mass_kg or 0.0)
                if basis_kg <= EPS:
                    basis_kg = quantity * float(
                        param("logistics.default_unit_mass_kg")
                    )
                elapsed_days = max(
                    0.0, (float(minute) - float(previous.delivered_minute)) / 1440.0
                )
                overstay_days = max(
                    0.0, elapsed_days - float(terms["storage_included_days"])
                )
                rate = float(terms["storage_fee_per_kg_day"])
                amount = _round(basis_kg * rate * overstay_days, 6)
                if amount > EPS:
                    plan = await self._plan_fee_payment(staging, amount)
                    overstay_prepared = {
                        "warehouse": staging,
                        "basis_kg": basis_kg,
                        "rate": rate,
                        "planned": plan,
                        "elapsed_days": round(elapsed_days, 4),
                        "overstay_days": round(overstay_days, 4),
                        "prepaid_days": float(terms["storage_included_days"]),
                    }
                fraction = self.spoilage_fraction(resource, elapsed_days)
                spoiled = _round(quantity * fraction, 9)
                if spoiled > EPS:
                    consumed: list[dict] = []
                    left = spoiled
                    for acc in source_accounts:
                        if left <= EPS:
                            break
                        take = min(left, float(acc.balance or 0.0))
                        if take <= EPS:
                            continue
                        tx = await self.ledger.consume(
                            acc.id, take,
                            description=(
                                f"Spoilage of shipment #{shipment.id} after "
                                f"{elapsed_days:.2f} stored days at warehouse "
                                f"#{staging.id}: {take} {unit} {resource}"
                            ),
                            sim_minute=int(minute),
                            initiator_agent_id=initiator_agent_id,
                        )
                        tx.meta = {
                            **dict(tx.meta or {}),
                            "shipment_id": shipment.id,
                            "warehouse_id": staging.id,
                            "controller_agent_id": shipment.controller_agent_id,
                            "resource": resource,
                            "purpose": "spoilage",
                            "spoiled_amount": _round(take, 6),
                            "stored_days": round(elapsed_days, 4),
                            "half_life_days": self.spoilage_half_life_days(resource),
                            "spoilage_fraction": round(fraction, 6),
                            "account_id": acc.id,
                            "owner_type": acc.owner_type,
                            "owner_id": acc.owner_id,
                        }
                        consumed.append({
                            "account_id": acc.id,
                            "amount": _round(take, 9),
                            "transaction_id": tx.id,
                        })
                        left -= take
                    if left > 1e-7:
                        raise LogisticsError(
                            f"Could not consume {left} spoiled {resource} from "
                            f"staging warehouse #{staging.id}"
                        )
                    quantity = _round(max(0.0, quantity - spoiled), 9)
                    spoilage_record = {
                        "resource": resource,
                        "unit": unit,
                        "amount": spoiled,
                        "fraction": round(fraction, 6),
                        "stored_days": round(elapsed_days, 4),
                        "half_life_days": self.spoilage_half_life_days(resource),
                        "warehouse_id": staging.id,
                        "consumed": consumed,
                    }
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
                    f"Dispatch shipment #{shipment.id} "
                    f"(leg {leg_index}/{legs_total}): {take} {unit} {resource} "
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
                    "leg_index": leg_index,
                    "legs_total": legs_total,
                    "route_id": route_id,
                    "source_warehouse_id": source_warehouse_id,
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
        overstay_fee = None
        if overstay_prepared is not None:
            overstay_fee = await self._execute_fee_payment(
                shipment, overstay_prepared["warehouse"],
                "storage_overstay",
                overstay_prepared["basis_kg"], overstay_prepared["rate"],
                overstay_prepared["planned"], int(minute),
                extra_meta={
                    "elapsed_days": overstay_prepared["elapsed_days"],
                    "overstay_days": overstay_prepared["overstay_days"],
                    "prepaid_days": overstay_prepared["prepaid_days"],
                    "from_region_id": shipment.from_region_id,
                },
            )
        shipment.status = "in_transit"
        shipment.started_minute = int(minute)
        if spoilage_record is not None:
            original_quantity = _round(quantity + float(spoilage_record["amount"]), 9)
            shipment.mass_kg = _round(
                float(shipment.mass_kg or 0.0) * quantity / original_quantity
                if original_quantity > EPS else 0.0,
                6,
            )
            shipment.quantity = quantity
            staging = await self.session.get(
                Warehouse, int(spoilage_record["warehouse_id"])
            )
            if staging is not None:
                wh_extra = dict(staging.extra_data or {})
                totals = dict(wh_extra.get("spoilage_totals") or {})
                totals[resource] = _round(
                    float(totals.get(resource) or 0.0)
                    + float(spoilage_record["amount"]), 6
                )
                wh_extra["spoilage_totals"] = totals
                history = list(wh_extra.get("spoilage_history") or [])
                history.append({
                    "minute": int(minute),
                    "shipment_id": shipment.id,
                    "resource": resource,
                    "amount": float(spoilage_record["amount"]),
                    "stored_days": spoilage_record["stored_days"],
                })
                wh_extra["spoilage_history"] = history[-100:]
                staging.extra_data = wh_extra
                flag_modified(staging, "extra_data")
        extra = dict(shipment.extra_data or {})
        extra.update({
            "dispatch_transaction_ids": dispatch_txs,
            "dispatched_minute": int(minute),
            "source_breakdown": source_breakdown,
            "in_transit_account_id": in_acc.id,
        })
        if overstay_fee is not None:
            extra["overstay_fee"] = overstay_fee
        if spoilage_record is not None:
            extra["spoilage"] = spoilage_record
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
                "leg_index": leg_index,
                "legs_total": legs_total,
                "route_id": route_id,
                "source_warehouse_id": source_warehouse_id,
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
            "source_warehouse_id": source_warehouse_id,
            "leg_index": leg_index,
            "legs_total": legs_total,
            "route_id": route_id,
            "overstay_fee": overstay_fee,
            "spoilage": spoilage_record,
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
        # Plan (and validate funding for) intake handling + prepaid storage
        # fees before moving any cargo so an unfunded fee cannot leave a
        # half-completed delivery.
        terms = self.warehouse_fee_terms(warehouse)
        basis_kg = float(shipment.mass_kg or 0.0)
        if basis_kg <= EPS:
            basis_kg = quantity * float(param("logistics.default_unit_mass_kg"))
        handling_amount = _round(
            basis_kg * float(terms["handling_fee_per_kg"]), 6
        )
        storage_amount = _round(
            basis_kg * float(terms["storage_fee_per_kg_day"])
            * float(terms["storage_included_days"]), 6
        )
        insurance_amount = _round(
            basis_kg * float(terms["insurance_fee_per_kg"]), 6
        )
        fee_plan: list[tuple[str, float, float, dict | None]] = []
        if handling_amount > EPS:
            fee_plan.append((
                "handling", basis_kg, float(terms["handling_fee_per_kg"]),
                await self._plan_fee_payment(warehouse, handling_amount),
            ))
        if storage_amount > EPS:
            fee_plan.append((
                "storage", basis_kg, float(terms["storage_fee_per_kg_day"]),
                await self._plan_fee_payment(warehouse, storage_amount),
            ))
        if insurance_amount > EPS:
            fee_plan.append((
                "insurance", basis_kg, float(terms["insurance_fee_per_kg"]),
                await self._plan_fee_payment(warehouse, insurance_amount),
            ))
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
                "leg_index": int(shipment.leg_index or 1),
                "legs_total": int(shipment.legs_total or 1),
                "route_id": shipment.route_id,
                "vehicle_resource": shipment.vehicle_resource,
                "phase": "delivery",
            },
        )
        shipment.status = "delivered"
        shipment.delivered_minute = int(minute)
        fee_records: list[dict] = []
        for fee_type, fee_basis, fee_rate, planned in fee_plan:
            if planned is None:
                continue
            extra_meta = {"fee_phase": "intake"}
            if fee_type == "storage":
                extra_meta["prepaid_days"] = float(
                    terms["storage_included_days"]
                )
            if fee_type == "insurance":
                extra_meta["coverage_days"] = float(
                    terms["storage_included_days"]
                )
                extra_meta["insurance_basis"] = (
                    "premium per kg stored; no actuarial loss model"
                )
            fee_records.append(await self._execute_fee_payment(
                shipment, warehouse, fee_type, fee_basis, fee_rate,
                planned, int(minute), extra_meta=extra_meta,
            ))
        extra = dict(shipment.extra_data or {})
        extra.update({
            "delivery_transaction_id": tx.id,
            "delivered_minute": int(minute),
            "warehouse_account_id": dest_acc.id,
            "warehouse_id": warehouse.id,
            "fees": list(extra.get("fees") or []) + fee_records,
            "fee_transaction_ids": [
                tid for record in fee_records
                for tid in record.get("transaction_ids", [])
            ],
            "total_fee_amount": _round(
                float(extra.get("total_fee_amount") or 0.0)
                + sum(float(rec["amount"]) for rec in fee_records), 6
            ),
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
                "leg_index": int(shipment.leg_index or 1),
                "legs_total": int(shipment.legs_total or 1),
                "route_id": shipment.route_id,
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
            "fees": fee_records,
            "fee_transaction_ids": [
                tid for record in fee_records
                for tid in record.get("transaction_ids", [])
            ],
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

    async def _refund_staged_shipment(self, shipment: LogisticsShipment,
                                      minute: int,
                                      reason: str = "") -> dict | None:
        """Return delivered intermediate-leg cargo from a staging warehouse."""
        leg_index = int(shipment.leg_index or 1)
        legs_total = int(shipment.legs_total or 1)
        if not (shipment.status == "delivered" and leg_index < legs_total):
            return None
        extra = dict(shipment.extra_data or {})
        if extra.get("staged_refund_transaction_id"):
            return None
        warehouse = None
        if shipment.warehouse_id is not None:
            warehouse = await self.session.get(Warehouse, shipment.warehouse_id)
        if warehouse is None:
            return None
        account = await self.ledger.find_account(
            "warehouse", warehouse.id, shipment.resource_type
        )
        if account is None:
            return None
        quantity = min(
            float(shipment.quantity or 0.0),
            float(account.balance or 0.0),
        )
        if quantity <= EPS:
            return None
        destination = await self._refund_account(
            shipment.controller_agent_id, shipment.resource_type,
            account.unit or shipment.unit or "unit",
        )
        tx = await self.ledger.transfer(
            account.id, destination.id, quantity, kind="logistics_refund",
            description=(
                f"Refund staged cargo from shipment #{shipment.id} "
                f"(leg {leg_index}/{legs_total}) at {warehouse.name}: "
                f"{quantity} {shipment.unit} {shipment.resource_type} ({reason})"
            ),
            initiator_agent_id=shipment.controller_agent_id,
            sim_minute=int(minute),
            meta={
                "shipment_id": shipment.id,
                "goal_id": shipment.goal_id,
                "operation_id": shipment.operation_id,
                "resource": shipment.resource_type,
                "from_region_id": shipment.from_region_id,
                "to_region_id": shipment.to_region_id,
                "warehouse_id": warehouse.id,
                "route_id": shipment.route_id,
                "leg_index": leg_index,
                "legs_total": legs_total,
                "trip_number": shipment.trip_number,
                "trips_total": shipment.trips_total,
                "phase": "staged_refund",
                "reason": reason[:300],
            },
        )
        extra.update({
            "staged_refund_transaction_id": tx.id,
            "staged_refunded_quantity": _round(quantity, 9),
            "staged_refunded_minute": int(minute),
            "staged_refund_warehouse_id": warehouse.id,
            "staged_refund_warehouse_account_id": account.id,
            "staged_refund_reason": reason[:300],
        })
        shipment.extra_data = extra
        flag_modified(shipment, "extra_data")
        self.session.add(EventLog(
            event_type="logistics_staged_cargo_refunded",
            agent_id=shipment.controller_agent_id,
            payload={
                "shipment_id": shipment.id,
                "goal_id": shipment.goal_id,
                "operation_id": shipment.operation_id,
                "resource": shipment.resource_type,
                "quantity": _round(quantity, 9),
                "unit": shipment.unit,
                "warehouse_id": warehouse.id,
                "route_id": shipment.route_id,
                "leg_index": leg_index,
                "legs_total": legs_total,
                "refund_transaction_id": tx.id,
                "reason": reason[:300],
                "minute": int(minute),
            },
        ))
        await self.session.flush()
        return {
            "shipment_id": shipment.id,
            "status": "staged_refunded",
            "refund_transaction_id": tx.id,
            "refunded_quantity": _round(quantity, 9),
            "warehouse_id": warehouse.id,
            "leg_index": leg_index,
            "legs_total": legs_total,
            "route_id": shipment.route_id,
        }

    async def cancel_goal_shipments(self, goal_id: int, minute: int,
                                    reason: str = "") -> list[dict]:
        rows = list((await self.session.execute(
            select(LogisticsShipment).where(
                LogisticsShipment.goal_id == int(goal_id),
            ).order_by(LogisticsShipment.trip_number,
                       LogisticsShipment.leg_index,
                       LogisticsShipment.id)
        )).scalars().all())
        groups: dict[tuple[str, int], list[LogisticsShipment]] = defaultdict(list)
        for shipment in rows:
            groups[(shipment.route_id or "", int(shipment.trip_number or 1))].append(
                shipment
            )
        results: list[dict] = []
        for _, group in groups.items():
            group = sorted(
                group,
                key=lambda s: (int(s.leg_index or 1), int(s.id)),
            )
            final_delivered = any(
                int(s.leg_index or 1) >= int(s.legs_total or 1)
                and s.status == "delivered"
                for s in group
            )
            if final_delivered:
                for shipment in reversed(group):
                    if shipment.status in ("planned", "in_transit"):
                        results.append(
                            await self.cancel_shipment(shipment, minute, reason)
                        )
                continue
            for shipment in reversed(group):
                if shipment.status in ("planned", "in_transit"):
                    results.append(
                        await self.cancel_shipment(shipment, minute, reason)
                    )
                elif (shipment.status == "delivered"
                      and int(shipment.leg_index or 1)
                      < int(shipment.legs_total or 1)):
                    refunded = await self._refund_staged_shipment(
                        shipment, minute, reason
                    )
                    if refunded is not None:
                        results.append(refunded)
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
                    "leg_index": int(shipment.leg_index or 1),
                    "legs_total": int(shipment.legs_total or 1),
                    "route_id": shipment.route_id,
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
            "leg_index": int(shipment.leg_index or 1),
            "legs_total": int(shipment.legs_total or 1),
            "route_id": shipment.route_id,
            "route_regions": list(extra.get("route_regions") or []),
            "staging": bool(extra.get("staging", False)),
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
            "staged_refund_transaction_id": extra.get("staged_refund_transaction_id"),
            "staged_refunded_quantity": extra.get("staged_refunded_quantity"),
            "last_dispatch_error": extra.get("last_dispatch_error"),
            "fees": extra.get("fees") or [],
            "fee_transaction_ids": extra.get("fee_transaction_ids") or [],
            "total_fee_amount": extra.get("total_fee_amount", 0.0),
            "overstay_fee": extra.get("overstay_fee"),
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

    async def serialize_warehouse(self, warehouse: Warehouse) -> dict:
        accounts = list((await self.session.execute(
            select(Account).where(
                Account.owner_type == "warehouse",
                Account.owner_id == warehouse.id,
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
        extra = warehouse.extra_data or {}
        terms = self.warehouse_fee_terms(warehouse)
        return {
            "id": warehouse.id,
            "controller_agent_id": warehouse.controller_agent_id,
            "region_id": warehouse.region_id,
            "name": warehouse.name,
            "owner_type": warehouse.owner_type or "controller",
            "owner_human_id": warehouse.owner_human_id,
            "fee_resource": warehouse.fee_resource or "food",
            "storage_fee_per_kg_day": terms["storage_fee_per_kg_day"],
            "handling_fee_per_kg": terms["handling_fee_per_kg"],
            "insurance_fee_per_kg": terms["insurance_fee_per_kg"],
            "storage_included_days": terms["storage_included_days"],
            "fees_collected": extra.get("fee_totals") or {},
            "stock": stock,
            "extra_data": extra,
        }

    async def list_warehouses(self, controller_agent_id: int | None = None) -> list[dict]:
        query = select(Warehouse).order_by(Warehouse.id)
        if controller_agent_id is not None:
            query = query.where(
                Warehouse.controller_agent_id == int(controller_agent_id)
            )
        rows = list((await self.session.execute(query)).scalars().all())
        return [await self.serialize_warehouse(wh) for wh in rows]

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

    async def economics_summary(self, controller_agent_id: int | None = None
                                ) -> dict:
        """Ledger-backed totals for wages, warehouse fees and pack-animal feed."""
        from app.models.models import LedgerTransaction
        kinds = (
            "logistics_wage", "logistics_handling_fee",
            "logistics_storage_fee", "logistics_insurance_fee",
        )
        rows = list((await self.session.execute(
            select(LedgerTransaction).where(
                LedgerTransaction.kind.in_(kinds)
            ).order_by(LedgerTransaction.id)
        )).scalars().all())
        by_kind: dict[str, dict] = {
            kind: {"transactions": 0, "total_amount": 0.0,
                   "by_resource": {}}
            for kind in kinds
        }
        pack_feed = {"transactions": 0, "total_grain_kg": 0.0}
        spoilage = {"transactions": 0, "by_resource": {}}
        wage_by_role: dict[str, float] = {}
        feed_rows = list((await self.session.execute(
            select(LedgerTransaction).where(
                LedgerTransaction.kind == "consumption"
            ).order_by(LedgerTransaction.id)
        )).scalars().all())
        for tx in rows:
            meta = tx.meta or {}
            if (controller_agent_id is not None
                    and int(meta.get("controller_agent_id") or -1)
                    != int(controller_agent_id)):
                continue
            resource = str(
                meta.get("fee_resource") or meta.get("wage_resource") or "food"
            )
            amount = float(
                meta.get("fee_amount") or meta.get("wage_amount") or 0.0
            )
            bucket = by_kind[tx.kind]
            bucket["transactions"] += 1
            bucket["total_amount"] = _round(bucket["total_amount"] + amount, 6)
            bucket["by_resource"][resource] = _round(
                float(bucket["by_resource"].get(resource) or 0.0) + amount, 6
            )
            if tx.kind == "logistics_wage":
                role = str(meta.get("wage_role") or "porter")
                wage_by_role[role] = _round(
                    float(wage_by_role.get(role) or 0.0) + amount, 6
                )
        for tx in feed_rows:
            meta = tx.meta or {}
            if meta.get("purpose") == "spoilage":
                if (controller_agent_id is not None
                        and int(meta.get("controller_agent_id") or -1)
                        != int(controller_agent_id)):
                    continue
                resource = str(meta.get("resource") or "food")
                spoilage["transactions"] += 1
                spoilage["by_resource"][resource] = _round(
                    float(spoilage["by_resource"].get(resource) or 0.0)
                    + float(meta.get("spoiled_amount") or 0.0), 6
                )
                continue
            if meta.get("purpose") != "pack_animal_feed":
                continue
            if (controller_agent_id is not None
                    and int(meta.get("controller_agent_id") or -1)
                    != int(controller_agent_id)):
                continue
            pack_feed["transactions"] += 1
            pack_feed["total_grain_kg"] = _round(
                pack_feed["total_grain_kg"]
                + float(meta.get("amount") or 0.0), 6
            )
        return {
            "controller_agent_id": controller_agent_id,
            "by_kind": by_kind,
            "wages_by_role": dict(sorted(wage_by_role.items())),
            "pack_animal_feed": pack_feed,
            "spoilage": spoilage,
            "note": (
                "Totals are sums of actual ledger transactions: wages paid to "
                "porters/teamsters, warehouse handling/storage/insurance fees "
                "paid to owners, grain consumed as pack-animal feed, and "
                "perishable cargo lost to spoilage (consumed, not transferred)."
            ),
        }

    async def metrics(self, controller_agent_id: int | None = None,
                      status: str | None = None, limit: int = 100) -> dict:
        return {
            "cargo_capacity_kg": {
                "porter": float(param("logistics.porter_carry_capacity_kg")),
                "hand_cart": float(param("logistics.hand_cart_capacity_kg")),
                "pack_animal": float(param("logistics.pack_animal_capacity_kg")),
            },
            "pack_animal_feed_kg_per_trip": float(
                param("logistics.pack_animal_feed_kg_per_trip")
            ),
            "warehouse_fee_defaults": {
                "fee_resource": "food",
                "storage_fee_per_kg_day": float(
                    param("logistics.warehouse_storage_fee_kg_per_kg_day")
                ),
                "handling_fee_per_kg": float(
                    param("logistics.warehouse_handling_fee_kg_per_kg")
                ),
                "storage_included_days": float(
                    param("logistics.warehouse_storage_included_days")
                ),
            },
            "economics": await self.economics_summary(controller_agent_id),
            "warehouses": await self.list_warehouses(controller_agent_id),
            "shipments": await self.list_shipments(
                controller_agent_id, status=status, limit=limit
            ),
            "in_transit": await self.in_transit_totals(controller_agent_id),
        }
