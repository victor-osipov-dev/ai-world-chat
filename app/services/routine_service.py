"""Automatic resolution of routine human actions.

Agents make strategic decisions (plans, time allocation, institutions).
This service executes the routine consequences hour by hour without any LLM:
sleep, rest, foraging, hunting, crafting, social time, eating, drinking,
travel, health changes and death. Every resource gain is a ledger transfer
from a real deposit account; nothing is minted out of thin air.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.models import (
    Human, HumanJourney, Region, ResourceDeposit, Account, WorldEvent,
    ProductionWorkBlock,
)
from app.core.parameters import (
    get as param, met_kcal_per_hour, work_kcal_per_hour,
)
from app.services.ledger_service import LedgerService, EPS
from app.services.travel_service import TravelService, interpolate_position

FOOD_RESOURCES = ("food", "fish", "wild_game", "grain")
WATER_RESOURCE = "water"
VALID_ACTIVITIES = ("sleep", "foraging", "hunting", "social", "crafting", "rest")

# Food energy content (kcal per kg) from the parameter registry (USDA).
FOOD_KCAL_PER_KG = {r: float(param(f"food.{r}.kcal_per_kg")) for r in FOOD_RESOURCES}


def hunger_per_hour(activity: str) -> float:
    """Hunger index points per hour: share of the daily kcal need burned."""
    return round(
        met_kcal_per_hour(activity) / float(param("human.daily_energy_need_kcal")) * 100.0,
        4,
    )


def energy_delta_per_hour(activity: str) -> float:
    """Work-capacity index points per hour (positive = recovery)."""
    capacity = float(param("human.energy_capacity_kcal"))
    if activity == "sleep":
        return round(100.0 / float(param("human.sleep_hours_per_day")), 3)
    if activity == "rest":
        return round(
            100.0 / float(param("human.sleep_hours_per_day")) / 4.0, 3
        )
    return round(-work_kcal_per_hour(activity) / capacity * 100.0, 3)


def _clamp(value: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, value))


def _value(value, default: float) -> float:
    """Explicit None-check: 0 is a valid state (dead, exhausted, starving)."""
    return default if value is None else float(value)


def activity_at(schedule: list | None, hour_float: float, default: str = "rest") -> str:
    """Return the activity for a given hour-of-day according to schedule blocks."""
    if not schedule:
        return default
    h = hour_float % 24
    for block in schedule:
        if not isinstance(block, dict):
            continue
        try:
            start = float(block.get("start_hour", 0)) % 24
            duration = float(block.get("hours", 0))
        except (TypeError, ValueError):
            continue
        if duration <= 0:
            continue
        if duration >= 24:
            return str(block.get("activity", default))
        end = start + duration
        if start < 24 and start <= h < min(end, 24):
            return str(block.get("activity", default))
        if end > 24 and 0 <= h < (end - 24):
            return str(block.get("activity", default))
    return default


def build_schedule(allocation: dict[str, float], day_start_hour: float = 6.0) -> list[dict]:
    """Build a contiguous 24h schedule starting at day_start_hour.

    Sleep (if requested) is placed last so it ends at the day start hour.
    Shortfall is filled with `rest`; over-allocation is proportionally scaled.
    """
    clean: dict[str, float] = {}
    for activity, hours in allocation.items():
        act = str(activity or "").strip().lower()
        if act not in VALID_ACTIVITIES:
            continue
        try:
            val = float(hours)
        except (TypeError, ValueError):
            continue
        if val > 0:
            clean[act] = clean.get(act, 0.0) + val
    if not clean:
        clean = {"rest": 16.0, "sleep": 8.0}

    total = sum(clean.values())
    if total > 24:
        factor = 24.0 / total
        clean = {k: v * factor for k, v in clean.items()}
        total = 24.0
    if total < 24:
        clean["rest"] = clean.get("rest", 0.0) + (24.0 - total)

    # Put sleep last so it wraps around to the day start hour.
    ordered = [(k, v) for k, v in clean.items() if k != "sleep"]
    if "sleep" in clean:
        ordered.append(("sleep", clean["sleep"]))

    blocks = []
    cursor = day_start_hour % 24
    for activity, hours in ordered:
        if hours <= 0:
            continue
        blocks.append({
            "activity": activity,
            "start_hour": round(cursor, 2),
            "hours": round(hours, 2),
        })
        cursor = (cursor + hours) % 24
    return blocks


def summarize_schedule(schedule: list | None) -> str:
    if not schedule:
        return "none"
    return ", ".join(
        f"{b.get('activity')}:{b.get('hours')}h@{b.get('start_hour')}"
        for b in schedule if isinstance(b, dict)
    )


class RoutineService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.ledger = LedgerService(session)

    async def simulate(self, start_minute: int, end_minute: int) -> dict:
        """Simulate humans over [start_minute, end_minute)."""
        total_minutes = max(0, end_minute - start_minute)
        if total_minutes == 0:
            return {"steps": 0, "gathered": {}, "consumed": {}, "deaths": [], "arrivals": []}

        # Hourly fidelity for short spans, 6-hour blocks for long spans.
        step_minutes = 60 if total_minutes <= 3 * 24 * 60 else 360

        humans = list((await self.session.execute(
            select(Human).where(Human.alive == True).order_by(Human.id)
        )).scalars().all())
        if not humans:
            return {"steps": 0, "gathered": {}, "consumed": {}, "deaths": [], "arrivals": []}

        deposits_by_region: dict[int, list[ResourceDeposit]] = defaultdict(list)
        for dep in (await self.session.execute(select(ResourceDeposit))).scalars().all():
            deposits_by_region[dep.region_id].append(dep)

        regions: dict[int, Region] = {
            r.id: r for r in (await self.session.execute(select(Region))).scalars().all()
        }
        travel = TravelService(self.session)
        active_journeys: dict[int, HumanJourney] = {}
        for journey in await travel.active_journeys([h.id for h in humans]):
            active_journeys[journey.human_id] = journey
        arrivals: list[dict] = []

        # Young children are fed and hydrated from their living parents' ledger
        # accounts until weaning. This never mints resources: every meal is a
        # real ledger consumption from the caregiver's stock.
        weaning_age = float(param("human.weaning_age_years"))
        humans_by_id = {h.id: h for h in humans}
        caregivers: dict[int, list[Human]] = {}
        for human in humans:
            if not human.alive or float(human.age_years or 0.0) >= weaning_age:
                continue
            providers: list[Human] = []
            for parent_id in (human.mother_id, human.father_id):
                parent = humans_by_id.get(parent_id)
                if (parent is not None and parent.alive
                        and (human.region_id is None
                             or parent.region_id == human.region_id)):
                    providers.append(parent)
            if providers:
                caregivers[human.id] = providers

        # Preload deposit accounts.
        deposit_accounts: dict[tuple[int, str], Account] = {}
        for acc in (await self.session.execute(
            select(Account).where(Account.owner_type == "deposit")
        )).scalars().all():
            deposit_accounts[(acc.owner_id, acc.resource_type)] = acc

        # Preload human accounts by (human_id, resource).
        human_accounts: dict[tuple[int, str], Account] = {}
        for acc in (await self.session.execute(
            select(Account).where(Account.owner_type == "human")
        )).scalars().all():
            human_accounts[(acc.owner_id, acc.resource_type)] = acc

        # Preload scheduled production work blocks so assigned humans perform
        # crafting work (and not routine foraging) during their reserved blocks.
        work_intervals: dict[int, list[tuple[int, int]]] = defaultdict(list)
        boundaries: set[int] = set()
        if total_minutes > 0:
            blocks = list((await self.session.execute(
                select(ProductionWorkBlock).where(
                    ProductionWorkBlock.human_id.in_([h.id for h in humans]),
                    ProductionWorkBlock.status.in_(("scheduled", "done")),
                    ProductionWorkBlock.end_minute > start_minute,
                    ProductionWorkBlock.start_minute < end_minute,
                )
            )).scalars().all())
            for block in blocks:
                bs = max(start_minute, int(block.start_minute))
                be = min(end_minute, int(block.end_minute))
                if be <= bs:
                    continue
                work_intervals[block.human_id].append((bs, be))
                boundaries.add(bs)
                boundaries.add(be)
        sorted_boundaries = sorted(boundaries)

        gathered: dict[str, float] = defaultdict(float)
        consumed: dict[str, float] = defaultdict(float)
        deaths: list[dict] = []
        steps = 0
        practice_minutes: dict[int, dict[str, float]] = defaultdict(
            lambda: defaultdict(float)
        )
        social_minutes: dict[int, float] = defaultdict(float)
        activity_minutes: dict[int, dict[str, float]] = defaultdict(
            lambda: defaultdict(float)
        )

        minute = start_minute
        b_idx = 0
        while minute < end_minute:
            step = min(step_minutes, end_minute - minute)
            while b_idx < len(sorted_boundaries) and sorted_boundaries[b_idx] <= minute:
                b_idx += 1
            if b_idx < len(sorted_boundaries):
                step = min(step, sorted_boundaries[b_idx] - minute)
            if step <= 0:
                minute += 1
                continue
            dt = step / 60.0
            hour = (minute % (24 * 60)) / 60.0
            for human in humans:
                if not human.alive:
                    continue
                forced_activity = None
                if any(bs <= minute < be for bs, be in work_intervals.get(human.id, [])):
                    forced_activity = "crafting"
                traveling = False
                route_region_id = human.region_id
                journey = active_journeys.get(human.id)
                if journey is not None:
                    to_region = regions.get(journey.to_region_id)
                    if to_region and minute >= journey.arrive_minute:
                        arrivals.append(await travel.complete_journey(journey, human, to_region, minute))
                        active_journeys.pop(human.id, None)
                    else:
                        traveling = True
                        from_region = regions.get(journey.from_region_id) if journey.from_region_id else None
                        if to_region:
                            human.lat, human.lon = interpolate_position(
                                journey, from_region, to_region, minute + step,
                                human.lat, human.lon,
                            )
                            span = max(1, journey.arrive_minute - journey.depart_minute)
                            frac = (minute + step - journey.depart_minute) / span
                            route_region_id = (to_region.id if frac >= 0.5 else
                                               (from_region.id if from_region else to_region.id))
                        elif from_region:
                            route_region_id = from_region.id
                await self._step_human(
                    human, hour, dt, minute,
                    deposits_by_region.get(route_region_id if traveling else (human.region_id or -1), []),
                    deposit_accounts, human_accounts, gathered, consumed, deaths,
                    traveling=traveling, activity_override=forced_activity,
                    practice_minutes=practice_minutes,
                    social_minutes=social_minutes,
                    activity_minutes=activity_minutes,
                    caregivers=caregivers,
                )
            minute += step
            steps += 1

        # Complete journeys that arrived exactly at or before the end of the span.
        for human_id, journey in list(active_journeys.items()):
            if journey.arrive_minute > end_minute:
                continue
            human = next((h for h in humans if h.id == human_id and h.alive), None)
            to_region = regions.get(journey.to_region_id)
            if human and to_region:
                arrivals.append(await travel.complete_journey(journey, human, to_region, journey.arrive_minute))
                active_journeys.pop(human_id, None)

        # Stage 32: convert accumulated routine practice into emergent
        # professions/traits and let co-present people exchange culture during
        # social time. This never touches resource balances.
        culture_summary: dict = {"practice_records": 0, "learned": {}}
        if practice_minutes:
            try:
                from app.services.culture_service import CultureService
                culture = CultureService(self.session)
                for human_id in sorted(practice_minutes):
                    for key in sorted(practice_minutes[human_id]):
                        minutes = float(practice_minutes[human_id][key])
                        if minutes <= 0:
                            continue
                        await culture.record_practice(
                            human_id, key, minutes, end_minute,
                        )
                        culture_summary["practice_records"] += 1
                social_groups: dict[int, list[int]] = defaultdict(list)
                for human in humans:
                    if not human.alive or human.region_id is None:
                        continue
                    if social_minutes.get(human.id, 0.0) > 0:
                        social_groups[int(human.region_id)].append(human.id)
                learned_by: dict = {}
                for region_id in sorted(social_groups):
                    learned = await culture.social_learning_group(
                        region_id, social_groups[region_id], social_minutes,
                        end_minute,
                    )
                    for human_id, rows in (learned.get("learned") or {}).items():
                        learned_by.setdefault(str(human_id), []).extend(rows)
                culture_summary["learned"] = learned_by
                await self.session.flush()
            except Exception:
                import logging
                logging.getLogger(__name__).warning(
                    "routine culture update failed", exc_info=True
                )

        return {
            "steps": steps,
            "gathered": {k: round(v, 4) for k, v in gathered.items()},
            "consumed": {k: round(v, 4) for k, v in consumed.items()},
            "deaths": deaths,
            "arrivals": arrivals,
            "culture": culture_summary,
            "activity_minutes": {
                str(hid): {
                    str(k): round(float(v), 3)
                    for k, v in sorted(keys.items())
                }
                for hid, keys in sorted(activity_minutes.items())
            },
        }

    async def _step_human(self, human: Human, hour: float, dt: float, minute: int,
                          local_deposits: list[ResourceDeposit],
                          deposit_accounts: dict, human_accounts: dict,
                          gathered: dict, consumed: dict, deaths: list,
                          traveling: bool = False,
                          activity_override: str | None = None,
                          practice_minutes: dict | None = None,
                          social_minutes: dict | None = None,
                          activity_minutes: dict | None = None,
                          caregivers: dict | None = None) -> None:
        is_dependent = (
            float(human.age_years or 0.0) < float(param("human.weaning_age_years"))
        )
        providers = list((caregivers or {}).get(human.id, [])) if is_dependent else []
        activity = "rest" if is_dependent else (
            activity_override or activity_at(human.schedule, hour)
        )
        skills = human.skills or {}
        minutes = dt * 60.0
        if activity_minutes is not None:
            if (not is_dependent and activity == "crafting"
                    and activity_override is not None):
                activity_minutes[human.id]["production_work"] += minutes
            else:
                activity_minutes[human.id][activity] += minutes
        # Routine practice is only counted for actual non-travel activity and
        # excludes dependent children and forced production blocks (production
        # records those itself).
        if practice_minutes is not None and not traveling and not is_dependent:
            is_forced_work = activity == "crafting" and activity_override is not None
            if not is_forced_work and activity in (
                "foraging", "hunting", "social", "crafting"
            ):
                practice_minutes[human.id][activity] += minutes
                if activity == "social" and social_minutes is not None:
                    social_minutes[human.id] += minutes

        human.energy = _clamp(
            _value(human.energy, 100.0) + energy_delta_per_hour(activity) * dt
        )
        human.hunger = _clamp(
            _value(human.hunger, 20.0) + hunger_per_hour(activity) * dt
        )
        if traveling:
            # A journey covers ~30 km/day = 6 walking hours; the rest of the
            # day is camp/rest. Charge only that walking duty cycle instead of
            # pretending the human walks 24 h at the travel MET value.
            walking_fraction = min(
                1.0, float(param("travel.walking_hours_per_day")) / 24.0
            )
            human.energy = _clamp(
                _value(human.energy, 0.0)
                - work_kcal_per_hour("travel") / float(param("human.energy_capacity_kcal"))
                * 100.0 * walking_fraction * dt
            )
            travel_hunger = (
                met_kcal_per_hour("travel") * walking_fraction
                + met_kcal_per_hour("rest") * (1.0 - walking_fraction)
            ) / float(param("human.daily_energy_need_kcal")) * 100.0
            human.hunger = _clamp(
                _value(human.hunger, 0.0) + travel_hunger * dt
            )

        # --- Drinking water (EFSA adequate intake, spread over the day) ---
        need_fraction = (
            float(param("human.dependent_need_fraction")) if is_dependent else 1.0
        )
        daily_energy_need = (
            float(param("human.daily_energy_need_kcal")) * need_fraction
        )
        water_needed = (
            float(param("human.water_liters_per_day"))
            * need_fraction / 24.0 * dt
        )
        water_sources: list[tuple[Human, Account]] = []
        seen_water_ids: set[int] = set()
        for candidate in ((*providers, human) if is_dependent else (human,)):
            if candidate.id in seen_water_ids:
                continue
            seen_water_ids.add(candidate.id)
            acc = human_accounts.get((candidate.id, WATER_RESOURCE))
            if acc and float(acc.balance or 0.0) > EPS:
                water_sources.append((candidate, acc))
        available_water = sum(float(acc.balance or 0.0) for _, acc in water_sources)
        if water_sources and available_water + EPS >= water_needed:
            remaining_water = water_needed
            for provider, acc in water_sources:
                if remaining_water <= EPS:
                    break
                take = min(float(acc.balance or 0.0), remaining_water)
                if take <= EPS:
                    continue
                description = (
                    f"{human.name} drinks water from {provider.name}"
                    if provider.id != human.id else f"{human.name} drinks water"
                )
                await self.ledger.consume(
                    acc.id, take, description=description,
                    sim_minute=minute, initiator_agent_id=human.controller_agent_id,
                )
                consumed[WATER_RESOURCE] += take
                remaining_water -= take
        else:
            # Dehydration: ~3 days of survival without water.
            human.health = _clamp(
                _value(human.health, 100.0)
                - float(param("health.dehydration_loss_per_hour")) * dt
            )

        # --- Eating: cover the kcal deficit from stored food ---
        if (human.hunger or 0.0) > float(param("human.eat_hunger_threshold")):
            needed_kcal = (human.hunger or 0.0) / 100.0 * daily_energy_need
            eaten_kcal = await self._eat_kcal(
                human, needed_kcal, minute, human_accounts, consumed,
                providers=providers,
            )
            if eaten_kcal > 0:
                human.hunger = _clamp(
                    (human.hunger or 0.0)
                    - eaten_kcal / daily_energy_need * 100.0
                )

        # --- Routine work: extract real resources from local deposits ---
        if activity in ("foraging", "hunting") and not is_dependent and local_deposits:
            await self._work(human, activity, dt, minute, local_deposits,
                             deposit_accounts, human_accounts, skills, gathered,
                             work_factor=0.5 if traveling else 1.0)

        # --- Health dynamics (index: 0 = death, 100 = baseline function) ---
        hunger = human.hunger or 0.0
        if hunger >= float(param("health.severe_hunger")):
            human.health = _clamp(
                _value(human.health, 100.0)
                - float(param("health.starvation_loss_per_hour")) * dt
            )
        elif hunger >= float(param("health.moderate_hunger")):
            human.health = _clamp(
                _value(human.health, 100.0)
                - float(param("health.undernutrition_loss_per_hour")) * dt
            )
        elif (hunger <= float(param("health.fed_hunger"))
              and _value(human.energy, 0.0) >= float(param("health.recovery_energy_min"))):
            human.health = _clamp(
                _value(human.health, 100.0)
                + float(param("health.recovery_per_hour")) * dt
            )

        human.hunger = _clamp(human.hunger or 0.0)
        human.energy = _clamp(human.energy or 0.0)
        human.health = _clamp(human.health or 0.0)

        if human.health <= 0.0 and human.alive:
            human.alive = False
            deaths.append({"human_id": human.id, "name": human.name, "sim_minute": minute})
            self.session.add(WorldEvent(
                event_type="human_death",
                sim_minute=minute,
                target_agent_id=human.controller_agent_id,
                human_id=human.id,
                payload={"human_name": human.name, "reason": "health_reached_zero"},
                wake_controller=True,
                processed=False,
            ))

    async def _eat_kcal(self, human: Human, needed_kcal: float, minute: int,
                        human_accounts: dict, consumed: dict,
                        providers: list[Human] | None = None) -> float:
        """Eat stored food until the kcal deficit is covered or stocks run out.

        Dependent children consume from living parents' accounts first; any
        remaining deficit falls back to the child's own stock.
        """
        remaining = max(0.0, float(needed_kcal))
        eaten_kcal = 0.0
        source_humans: list[tuple[int, str]] = []
        seen_ids: set[int] = set()
        for provider in (providers or []):
            if provider.id in seen_ids:
                continue
            seen_ids.add(provider.id)
            source_humans.append((provider.id, provider.name))
        if human.id not in seen_ids:
            source_humans.append((human.id, human.name))
        for res in FOOD_RESOURCES:
            if remaining <= EPS:
                break
            kcal_per_kg = FOOD_KCAL_PER_KG.get(res, 0.0)
            if kcal_per_kg <= 0:
                continue
            for source_id, source_name in source_humans:
                if remaining <= EPS:
                    break
                acc = human_accounts.get((source_id, res))
                if not acc or float(acc.balance or 0.0) <= 0:
                    continue
                take = min(float(acc.balance), remaining / kcal_per_kg)
                if take <= EPS:
                    continue
                description = (
                    f"{source_name} feeds {human.name} {res}"
                    if source_id != human.id else f"{human.name} eats {res}"
                )
                await self.ledger.consume(
                    acc.id, take, description=description,
                    sim_minute=minute, initiator_agent_id=human.controller_agent_id,
                )
                eaten_kcal += take * kcal_per_kg
                remaining -= take * kcal_per_kg
                consumed[res] += take
        return eaten_kcal

    async def _work(self, human: Human, activity: str, dt: float, minute: int,
                    local_deposits: list[ResourceDeposit], deposit_accounts: dict,
                    human_accounts: dict, skills: dict, gathered: dict,
                    work_factor: float = 1.0) -> None:
        if activity == "hunting":
            skill = float(skills.get("hunting", 0.3))
            preferred = ("water", "wild_game", "fish")
            base_rate = float(param("human.hunting_kg_per_hour"))
        else:
            skill = float(skills.get("foraging", 0.4))
            preferred = ("water", "grain", "fish", "wild_game")
            base_rate = float(param("human.foraging_kg_per_hour"))

        # Gather food/water from matching local deposits.
        for res in preferred:
            dep = next((d for d in local_deposits if d.resource_type == res), None)
            if not dep:
                continue
            acc = deposit_accounts.get((dep.id, dep.resource_type))
            if not acc or acc.balance <= EPS:
                continue
            if res == WATER_RESOURCE:
                # Only top up the carried reserve (days × daily need).
                reserve = (
                    float(param("human.water_reserve_days"))
                    * float(param("human.water_liters_per_day"))
                )
                own = human_accounts.get((human.id, WATER_RESOURCE))
                stock = float(own.balance) if own else 0.0
                if stock >= reserve:
                    continue
                desired = min(
                    reserve - stock,
                    float(param("human.water_gather_liters_per_hour")) * dt * work_factor,
                )
            else:
                desired = base_rate * (0.4 + skill) * dt * work_factor
            take = min(desired, acc.balance)
            if take <= EPS:
                continue
            target = await self.ledger.get_or_create_account(
                "human", human.id, res, dep.unit
            )
            await self.ledger.transfer(
                acc.id, target.id, take, kind="extraction",
                description=f"Routine {activity}: {human.name} gathers {res} from {dep.name}",
                initiator_agent_id=human.controller_agent_id,
                sim_minute=minute,
            )
            human_accounts[(human.id, res)] = target
            gathered[res] += take
            # A foraging/hunting hour mainly targets one resource; stop after first success
            # unless water was topped up.
            if res != WATER_RESOURCE:
                break
