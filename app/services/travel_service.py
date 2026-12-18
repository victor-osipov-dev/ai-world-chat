"""Real-geography travel between regions.

Humans can be ordered to move to another real region. Travel takes time
computed from great-circle distance and a walking pace (30 km/day, at least
4 hours). While travelling a human burns extra energy and gathers at half
yield along the route; on arrival their region/lat/lon update and an event
wakes their controller.
"""
from __future__ import annotations

import math
import random
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.parameters import MINUTES_PER_DAY, MINUTES_PER_HOUR, get as param
from app.models.models import (
    Human, HumanJourney, Region, SimulationState, WorldEvent, EventLog,
)

# Derived from real walking speed × sustainable walking hours (Tobler's hiking
# function, ILO-style rest stops): 5 km/h × 6 h/day = 30 km/day.
WALKING_SPEED_KM_PER_DAY = (
    float(param("travel.walking_speed_km_per_hour"))
    * float(param("travel.walking_hours_per_day"))
)
MIN_TRAVEL_MINUTES = int(float(param("travel.min_journey_hours")) * MINUTES_PER_HOUR)


class TravelError(Exception):
    pass


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def estimate_travel(lat1: float, lon1: float, lat2: float, lon2: float,
                    speed_km_per_day: float = WALKING_SPEED_KM_PER_DAY) -> dict:
    distance = haversine_km(lat1, lon1, lat2, lon2)
    minutes = max(MIN_TRAVEL_MINUTES, int(round(distance / speed_km_per_day * MINUTES_PER_DAY)))
    return {
        "distance_km": round(distance, 1),
        "minutes": minutes,
        "days": round(minutes / MINUTES_PER_DAY, 2),
    }


def interpolate_position(journey: HumanJourney, from_region: Region | None,
                         to_region: Region, minute: int,
                         fallback_lat: float | None = None,
                         fallback_lon: float | None = None) -> tuple[float, float]:
    if journey.arrive_minute <= journey.depart_minute:
        return to_region.lat, to_region.lon
    frac = (minute - journey.depart_minute) / (journey.arrive_minute - journey.depart_minute)
    frac = max(0.0, min(1.0, frac))
    start_lat = from_region.lat if from_region else (fallback_lat if fallback_lat is not None else to_region.lat)
    start_lon = from_region.lon if from_region else (fallback_lon if fallback_lon is not None else to_region.lon)
    return (
        round(start_lat + (to_region.lat - start_lat) * frac, 5),
        round(start_lon + (to_region.lon - start_lon) * frac, 5),
    )


class TravelService:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def _sim_minute(self) -> int:
        state = (await self.session.execute(select(SimulationState).limit(1))).scalar_one_or_none()
        return state.world_minute if state else 360

    async def find_region(self, ref: str) -> Region | None:
        ref_l = (ref or "").strip().lower()
        if not ref_l:
            return None
        regions = list((await self.session.execute(select(Region).order_by(Region.id))).scalars().all())
        for r in regions:
            if r.code.lower() == ref_l or r.name.lower() == ref_l:
                return r
        pref = [r for r in regions if r.code.lower().startswith(ref_l) or r.name.lower().startswith(ref_l)]
        if len(pref) == 1:
            return pref[0]
        sub = [r for r in regions if ref_l in r.name.lower() or ref_l in r.code.lower()]
        if len(sub) == 1:
            return sub[0]
        return None

    async def active_journey(self, human_id: int) -> HumanJourney | None:
        return (await self.session.execute(
            select(HumanJourney).where(
                HumanJourney.human_id == human_id,
                HumanJourney.status == "traveling",
            ).order_by(HumanJourney.id.desc()).limit(1)
        )).scalar_one_or_none()

    async def active_journeys(self, human_ids: list[int] | None = None) -> list[HumanJourney]:
        q = select(HumanJourney).where(HumanJourney.status == "traveling")
        if human_ids is not None:
            if not human_ids:
                return []
            q = q.where(HumanJourney.human_id.in_(human_ids))
        return list((await self.session.execute(q)).scalars().all())

    async def start_journey(self, human: Human, to_region: Region,
                            reason: str = "", depart_minute: int | None = None) -> dict:
        """Start travelling; cancels any current journey for that human. No commit."""
        if not human.alive:
            raise TravelError(f"{human.name} is not alive")
        if human.region_id == to_region.id:
            raise TravelError(f"{human.name} is already in {to_region.name}")
        depart = depart_minute if depart_minute is not None else await self._sim_minute()
        from_region = await self.session.get(Region, human.region_id) if human.region_id else None
        if from_region:
            start_lat, start_lon = from_region.lat, from_region.lon
        else:
            start_lat, start_lon = human.lat or to_region.lat, human.lon or to_region.lon
        est = estimate_travel(start_lat, start_lon, to_region.lat, to_region.lon)
        arrive = depart + est["minutes"]

        for old in await self.active_journeys([human.id]):
            old.status = "cancelled"

        journey = HumanJourney(
            human_id=human.id,
            from_region_id=from_region.id if from_region else None,
            to_region_id=to_region.id,
            depart_minute=depart,
            arrive_minute=arrive,
            distance_km=est["distance_km"],
            status="traveling",
            reason=(reason or "")[:300],
        )
        self.session.add(journey)
        await self.session.flush()
        self.session.add(EventLog(
            event_type="journey_started",
            agent_id=human.controller_agent_id,
            payload={
                "journey_id": journey.id,
                "human_id": human.id,
                "human_name": human.name,
                "from": from_region.name if from_region else f"{start_lat:.2f},{start_lon:.2f}",
                "to": to_region.name,
                "to_region_code": to_region.code,
                "distance_km": est["distance_km"],
                "depart_minute": depart,
                "arrive_minute": arrive,
            },
        ))
        return {
            "ok": True,
            "journey_id": journey.id,
            "human_id": human.id,
            "human_name": human.name,
            "from": from_region.name if from_region else None,
            "to": to_region.name,
            "to_region_code": to_region.code,
            "distance_km": est["distance_km"],
            "depart_minute": depart,
            "arrive_minute": arrive,
            "days": est["days"],
            "reason": journey.reason,
        }

    async def complete_journey(self, journey: HumanJourney, human: Human,
                               to_region: Region, minute: int) -> dict:
        from_region = await self.session.get(Region, journey.from_region_id) if journey.from_region_id else None
        human.region_id = to_region.id
        human.lat = round(to_region.lat + random.uniform(-0.03, 0.03), 5)
        human.lon = round(to_region.lon + random.uniform(-0.03, 0.03), 5)
        journey.status = "arrived"
        self.session.add(WorldEvent(
            event_type="human_arrived",
            sim_minute=minute,
            target_agent_id=human.controller_agent_id,
            human_id=human.id,
            payload={
                "journey_id": journey.id,
                "human_name": human.name,
                "from": from_region.name if from_region else None,
                "to": to_region.name,
                "to_region_code": to_region.code,
            },
            wake_controller=True,
            processed=False,
        ))
        self.session.add(EventLog(
            event_type="journey_arrived",
            agent_id=human.controller_agent_id,
            payload={
                "journey_id": journey.id,
                "human_id": human.id,
                "human_name": human.name,
                "to": to_region.name,
                "to_region_code": to_region.code,
                "minute": minute,
            },
        ))
        return {
            "journey_id": journey.id,
            "human_id": human.id,
            "human_name": human.name,
            "to": to_region.name,
            "to_region_code": to_region.code,
            "minute": minute,
        }

    def journey_summary(self, journey: HumanJourney, to_region: Region | None) -> str:
        dest = to_region.name if to_region else f"region {journey.to_region_id}"
        return (
            f"travelling to {dest} ({journey.distance_km:.0f} km, "
            f"arrives minute {journey.arrive_minute})"
        )
