"""Android workers: a conserved, energy-bounded non-human labor force.

Androids do not eat, drink, age or reproduce, and they do not count toward the
2..100 human pool. Building one consumes real materials through the ledger
(deposits -> factory account -> consumption), and its work extracts resources
from local deposits and transfers them to the controller's humans. Energy is a
finite internal state: working drains it, idle time recharges it.
"""
from __future__ import annotations

import logging
from collections import defaultdict

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.models import (
    Agent, Android, EventLog, Human, Region, ResourceDeposit, SimulationState,
    WorldEvent,
)
from app.core.parameters import MINUTES_PER_HOUR, get as param
from app.services.ledger_service import LedgerService, EPS
from app.services.scenario_service import ScenarioService

logger = logging.getLogger(__name__)

ANDROID_BUILD_COST: dict[str, float] = {
    resource: float(param(f"android.build_cost.{resource}"))
    for resource in ("iron", "copper", "cobalt", "timber", "water")
}
LABOR_RESOURCES = ("water", "fish", "wild_game", "grain", "food", "timber")
MAX_TARGETS_PER_STEP = 3


class AndroidError(ValueError):
    pass


def _round(value: float) -> float:
    return round(float(value or 0.0), 6)


class AndroidService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.ledger = LedgerService(session)

    async def _now(self) -> int:
        state = (await self.session.execute(select(SimulationState).limit(1))).scalar_one_or_none()
        return int(state.world_minute) if state else 0

    async def _resolve_region(self, region_code: str | None) -> Region | None:
        regions = list((await self.session.execute(select(Region).order_by(Region.id))).scalars().all())
        if not regions:
            return None
        if region_code:
            for region in regions:
                if region.code.lower() == region_code.lower() or region.name.lower() == region_code.lower():
                    return region
            raise AndroidError(f"Region '{region_code}' not found")
        state = (await self.session.execute(select(SimulationState).limit(1))).scalar_one_or_none()
        return regions[0]

    async def _unique_name(self, agent_id: int) -> str:
        used = {
            n for n in (await self.session.execute(select(Android.name))).scalars().all()
        }
        index = 1
        while True:
            name = f"Android-{agent_id}-{index:02d}"
            if name not in used:
                return name
            index += 1

    async def create_android(self, agent_id: int, region_code: str | None = None,
                             name: str | None = None, commit: bool = True) -> dict:
        """Build one android, paying its material cost through the ledger."""
        agent = await self.session.get(Agent, agent_id)
        if agent is None:
            raise AndroidError(f"Agent {agent_id} not found")
        settings = await ScenarioService(self.session).get_settings()
        max_count = int(settings["androids.max_per_controller"])
        count = int((await self.session.execute(
            select(func.count(Android.id)).where(Android.controller_agent_id == agent_id)
        )).scalar_one())
        if count >= max_count:
            raise AndroidError(
                f"{agent.name} already has the maximum of {max_count} androids"
            )
        region = await self._resolve_region(region_code)
        minute = await self._now()
        if name:
            name = name.strip()
            if not name:
                raise AndroidError("Android name cannot be empty")
            exists = (await self.session.execute(
                select(Android).where(Android.name == name)
            )).scalar_one_or_none()
            if exists:
                raise AndroidError(f"An android named '{name}' already exists")
        else:
            name = await self._unique_name(agent_id)

        # Consume real materials: deposit -> factory (extraction) -> sink
        # (consumption). The audit stays balanced and nothing is minted.
        for resource, amount in ANDROID_BUILD_COST.items():
            deposit = (await self.session.execute(
                select(ResourceDeposit).where(ResourceDeposit.resource_type == resource)
                .order_by(ResourceDeposit.id).limit(1)
            )).scalar_one_or_none()
            if deposit is None:
                raise AndroidError(f"No source deposit for android material '{resource}'")
            source = await self.ledger.find_account("deposit", deposit.id, resource)
            if source is None or float(source.balance or 0.0) + EPS < amount:
                have = float(source.balance) if source else 0.0
                raise AndroidError(f"Not enough {resource} to build an android: {have} < {amount}")
            factory = await self.ledger.get_or_create_account(
                "android_factory", agent_id, resource, deposit.unit,
            )
            await self.ledger.transfer(
                source.id, factory.id, amount, kind="extraction",
                description=f"Android construction: {resource} for {name}",
                initiator_agent_id=agent_id, sim_minute=minute,
                meta={"android_name": name, "purpose": "android_build"},
            )
            await self.ledger.consume(
                factory.id, amount,
                description=f"Android construction: consume {resource} for {name}",
                sim_minute=minute, initiator_agent_id=agent_id,
            )

        android = Android(
            name=name,
            controller_agent_id=agent_id,
            region_id=region.id if region else None,
            lat=region.lat if region else 0.0,
            lon=region.lon if region else 0.0,
            operational=True,
            energy=100.0,
            status="working",
            labor_equivalent=float(settings["androids.labor_equivalent"]),
            created_minute=minute,
            extra_data={"build_cost": dict(ANDROID_BUILD_COST)},
        )
        self.session.add(android)
        await self.session.flush()
        self.session.add(EventLog(
            event_type="android_built",
            agent_id=agent_id,
            payload={
                "android_id": android.id, "name": android.name,
                "region_id": android.region_id, "build_cost": ANDROID_BUILD_COST,
                "sim_minute": minute,
            },
        ))
        if commit:
            await self.session.commit()
        else:
            await self.session.flush()
        return self.serialize(android)

    async def ensure_scenario_androids(self, commit: bool = False) -> list[dict]:
        """Spawn up to `androids.count_per_controller` per active controller."""
        settings = await ScenarioService(self.session).get_settings()
        target = int(settings["androids.count_per_controller"])
        if target <= 0:
            return []
        agents = list((await self.session.execute(
            select(Agent).where(Agent.is_active == True).order_by(Agent.id)
        )).scalars().all())
        created: list[dict] = []
        for agent in agents:
            existing = int((await self.session.execute(
                select(func.count(Android.id)).where(Android.controller_agent_id == agent.id)
            )).scalar_one())
            for _ in range(max(0, target - existing)):
                try:
                    created.append(await self.create_android(agent.id, commit=False))
                except AndroidError as exc:
                    logger.warning("Could not add android for %s: %s", agent.name, exc)
                    break
        if created and commit:
            await self.session.commit()
        return created

    # ---------- labor ----------

    async def _recipients(self, agent_id: int) -> list[Human]:
        return list((await self.session.execute(
            select(Human).where(
                Human.controller_agent_id == agent_id, Human.alive == True,
            ).order_by(Human.id)
        )).scalars().all())

    async def _work(self, android: Android, work_hours: float, minute: int,
                    rate: float, produced: dict) -> float:
        deposits = list((await self.session.execute(
            select(ResourceDeposit).where(
                ResourceDeposit.region_id == android.region_id,
                ResourceDeposit.resource_type.in_(LABOR_RESOURCES),
            ).order_by(ResourceDeposit.id)
        )).scalars().all())
        available = []
        for deposit in deposits:
            account = await self.ledger.find_account("deposit", deposit.id, deposit.resource_type)
            if account and float(account.balance or 0.0) > EPS:
                available.append((deposit, account))
        targets = available[:MAX_TARGETS_PER_STEP]
        if not targets:
            return 0.0
        recipients = await self._recipients(android.controller_agent_id)
        share = rate * work_hours / len(targets)
        worked = 0.0
        for index, (deposit, source) in enumerate(targets):
            amount = _round(min(share, float(source.balance or 0.0)))
            if amount <= EPS:
                continue
            if recipients:
                destination = recipients[(android.id + index) % len(recipients)]
                dst = await self.ledger.get_or_create_account(
                    "human", destination.id, deposit.resource_type, deposit.unit,
                )
            else:
                dst = await self.ledger.get_or_create_account(
                    "android", android.id, deposit.resource_type, deposit.unit,
                )
            await self.ledger.transfer(
                source.id, dst.id, amount, kind="extraction",
                description=(
                    f"Android labor: {android.name} extracts {deposit.resource_type} "
                    f"from {deposit.name}"
                ),
                initiator_agent_id=android.controller_agent_id,
                sim_minute=minute,
                meta={"android_id": android.id, "labor": "android"},
            )
            produced[deposit.resource_type] = _round(
                produced.get(deposit.resource_type, 0.0) + amount
            )
            android.total_produced = _round((android.total_produced or 0.0) + amount)
            worked += amount
        return worked

    async def advance(self, start_minute: int, end_minute: int) -> dict:
        """Run android labor for the elapsed interval (no commit)."""
        hours = max(0.0, (int(end_minute) - int(start_minute)) / MINUTES_PER_HOUR)
        summary = {
            "enabled": False,
            "androids": 0,
            "worked_hours": 0.0,
            "produced": {},
            "depleted": 0,
            "recharged": 0,
        }
        if hours <= 0:
            return summary
        settings = await ScenarioService(self.session).get_settings()
        summary["enabled"] = bool(settings["androids.enabled"])
        if not summary["enabled"]:
            return summary
        androids = list((await self.session.execute(
            select(Android).where(Android.operational == True).order_by(Android.id)
        )).scalars().all())
        summary["androids"] = len(androids)
        if not androids:
            return summary
        rate = float(settings["androids.work_rate_per_hour"])
        drain = float(settings["androids.energy_per_work_hour"])
        recharge = float(settings["androids.recharge_per_hour"])
        produced: dict[str, float] = {}
        for android in androids:
            remaining = hours
            worked_hours = 0.0
            energy = float(android.energy or 0.0)
            if energy > 0 and drain > 0:
                work_hours = min(remaining, energy / drain)
                if work_hours > 0:
                    await self._work(android, work_hours, end_minute, rate, produced)
                    worked_hours = work_hours
                    energy = max(0.0, energy - work_hours * drain)
                    remaining -= work_hours
            if remaining > 0:
                energy = min(100.0, energy + remaining * recharge)
            previous = android.status
            android.energy = round(energy, 3)
            android.worked_hours = _round((android.worked_hours or 0.0) + worked_hours)
            summary["worked_hours"] = round(summary["worked_hours"] + worked_hours, 3)
            if android.energy <= 0.001:
                android.status = "depleted"
                if previous != "depleted":
                    summary["depleted"] += 1
                    self.session.add(WorldEvent(
                        event_type="android_depleted",
                        sim_minute=end_minute,
                        target_agent_id=android.controller_agent_id,
                        payload={"android_id": android.id, "name": android.name,
                                 "reason": "energy_reached_zero"},
                        wake_controller=True, processed=False,
                    ))
            elif worked_hours <= 0:
                android.status = "recharging"
                if previous == "depleted" and android.energy >= 100.0:
                    summary["recharged"] += 1
            else:
                android.status = "working"
        summary["produced"] = produced
        if produced or summary["depleted"]:
            self.session.add(EventLog(
                event_type="android_work",
                payload={
                    "from_minute": start_minute,
                    "to_minute": end_minute,
                    "produced": produced,
                    "depleted": summary["depleted"],
                    "androids": len(androids),
                },
            ))
        await self.session.flush()
        return summary

    # ---------- serialization / metrics ----------

    def serialize(self, android: Android) -> dict:
        return {
            "id": android.id,
            "name": android.name,
            "controller_agent_id": android.controller_agent_id,
            "region_id": android.region_id,
            "lat": android.lat,
            "lon": android.lon,
            "operational": bool(android.operational),
            "energy": round(float(android.energy or 0.0), 3),
            "status": android.status,
            "labor_equivalent": round(float(android.labor_equivalent or 0.0), 3),
            "worked_hours": round(float(android.worked_hours or 0.0), 3),
            "total_produced": round(float(android.total_produced or 0.0), 3),
            "created_minute": android.created_minute,
        }

    async def metrics(self) -> dict:
        androids = list((await self.session.execute(
            select(Android).order_by(Android.id)
        )).scalars().all())
        alive_humans = int((await self.session.execute(
            select(func.count(Human.id)).where(Human.alive == True)
        )).scalar_one())
        by_controller: dict[int, dict] = defaultdict(lambda: {
            "androids": 0, "labor_equivalent": 0.0, "produced": 0.0, "energy_sum": 0.0,
        })
        for android in androids:
            bucket = by_controller[android.controller_agent_id or 0]
            bucket["androids"] += 1
            bucket["labor_equivalent"] += float(android.labor_equivalent or 0.0)
            bucket["produced"] += float(android.total_produced or 0.0)
            bucket["energy_sum"] += float(android.energy or 0.0)
        for bucket in by_controller.values():
            bucket["labor_equivalent"] = round(bucket["labor_equivalent"], 3)
            bucket["produced"] = round(bucket["produced"], 3)
            bucket["avg_energy"] = (
                round(bucket["energy_sum"] / bucket["androids"], 2)
                if bucket["androids"] else 0.0
            )
            bucket.pop("energy_sum", None)
        android_labor = sum(float(a.labor_equivalent or 0.0) for a in androids if a.operational)
        total_labor = alive_humans + android_labor
        return {
            "total": len(androids),
            "operational": sum(1 for a in androids if a.operational),
            "working": sum(1 for a in androids if a.status == "working"),
            "recharging": sum(1 for a in androids if a.status == "recharging"),
            "depleted": sum(1 for a in androids if a.status == "depleted"),
            "avg_energy": (
                round(sum(float(a.energy or 0.0) for a in androids) / len(androids), 2)
                if androids else 0.0
            ),
            "total_produced": round(sum(float(a.total_produced or 0.0) for a in androids), 3),
            "worked_hours": round(sum(float(a.worked_hours or 0.0) for a in androids), 3),
            "labor_market": {
                "human_workers": alive_humans,
                "android_equivalent_workers": round(android_labor, 3),
                "effective_workers": round(total_labor, 3),
                "android_share": (
                    round(android_labor / total_labor, 4) if total_labor else 0.0
                ),
            },
            "by_controller": {
                str(agent_id): bucket for agent_id, bucket in sorted(by_controller.items())
            },
            "androids": [self.serialize(a) for a in androids],
        }
