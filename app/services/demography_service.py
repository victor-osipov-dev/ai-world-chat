"""Demography without an LLM: ageing, mortality, conception, gestation, birth.

Every birth creates a real `Human` through `WorldService.spawn_human`, so the
new person is provisioned from local deposits through the double-entry ledger
(resources are never minted). Deaths are driven by an age-dependent mortality
curve, and conception requires a living, healthy adult pair in the same region.

All rates are scenario knobs (`ScenarioService`): an experiment can collapse
fertility to the minimum, multiply mortality, or shorten gestation to observe
several generations in a short run.
"""
from __future__ import annotations

import random
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.parameters import MINUTES_PER_DAY, MINUTES_PER_YEAR
from app.models.models import Account, Human, Region, WorldEvent, EventLog
from app.services.scenario_service import ScenarioService


def _clamp(value: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, value))


class DemographyService:
    def __init__(self, session: AsyncSession):
        self.session = session

    # ---------- public ----------

    async def simulate(self, start_minute: int, end_minute: int) -> dict:
        """Advance demography from `start_minute` to `end_minute`. No commit."""
        days = max(0.0, (int(end_minute) - int(start_minute)) / MINUTES_PER_DAY)
        summary: dict = {
            "enabled": False,
            "days": round(days, 4),
            "population_before": 0,
            "population_after": 0,
            "births": [],
            "deaths": [],
            "conceptions": [],
            "inheritances": [],
        }
        if days <= 0:
            return summary
        settings = await ScenarioService(self.session).get_settings()
        summary["enabled"] = bool(settings.get("demography.enabled"))
        if not summary["enabled"]:
            return summary

        humans = list((await self.session.execute(
            select(Human).order_by(Human.id)
        )).scalars().all())
        summary["population_before"] = sum(1 for h in humans if h.alive)
        if not summary["population_before"]:
            return summary

        # Resolve in day-sized chunks so a long advance still delivers
        # pregnancies at their due date and allows reconception afterwards.
        cursor = int(start_minute)
        end = int(end_minute)
        while cursor < end:
            chunk_end = min(end, cursor + MINUTES_PER_DAY)
            await self._step(cursor, chunk_end, settings, summary)
            cursor = chunk_end

        summary["population_after"] = len(list((await self.session.execute(
            select(Human).where(Human.alive == True)
        )).scalars().all()))
        return summary

    async def _step(self, start_minute: int, end_minute: int, settings: dict,
                    summary: dict) -> None:
        chunk_days = max(0.0, (end_minute - start_minute) / MINUTES_PER_DAY)
        humans = list((await self.session.execute(
            select(Human).order_by(Human.id)
        )).scalars().all())
        alive = [h for h in humans if h.alive]
        if not alive:
            return
        self._age(alive, end_minute)
        deaths = await self._mortality(alive, end_minute, chunk_days, settings)
        survivors = [h for h in alive if h.alive]
        births = await self._deliver_pregnancies(survivors, end_minute, settings)
        inheritances = await self._settle_estates(end_minute)
        conceptions = await self._conceptions(survivors, end_minute, chunk_days, settings)
        summary["deaths"].extend(deaths)
        summary["births"].extend(births)
        summary["conceptions"].extend(conceptions)
        summary["inheritances"].extend(inheritances)

    # ---------- internals ----------

    @staticmethod
    def _close_kin(a: Human, b: Human) -> bool:
        """Exclude incestuous pairs: same parent, parent/child, same person."""
        if a.id == b.id:
            return True
        a_parents = {p for p in (a.mother_id, a.father_id) if p}
        b_parents = {p for p in (b.mother_id, b.father_id) if p}
        if a_parents & b_parents:
            return True
        return b.id in a_parents or a.id in b_parents

    @staticmethod
    def _age(humans: list[Human], world_minute: int) -> None:
        for human in humans:
            birth = int(human.birth_minute or 0)
            human.age_years = round(max(0.0, (world_minute - birth) / MINUTES_PER_YEAR), 3)

    async def _mortality(self, humans: list[Human], minute: int, days: float,
                         settings: dict) -> list[dict]:
        multiplier = float(settings["demography.mortality_multiplier"])
        infant = float(settings["demography.infant_mortality"])
        adult = float(settings["demography.adult_mortality"])
        old_age = float(settings["demography.old_age_mortality"])
        lifespan = float(settings["demography.lifespan_years"])
        deaths: list[dict] = []
        for human in humans:
            if not human.alive:
                continue
            age = float(human.age_years or 0.0)
            if age < 5:
                daily = infant
            elif age < 60:
                daily = adult
            elif age < lifespan:
                daily = old_age * (1.0 + (age - 60.0) / 10.0)
            else:
                daily = old_age * (1.0 + (age - lifespan)) * 10.0
            health = float(human.health or 0.0)
            if health < 50:
                daily *= 1.0 + (50.0 - health) / 25.0
            probability = min(1.0, daily * multiplier * days)
            if random.random() >= probability:
                continue
            human.alive = False
            human.health = 0.0
            # A living partner is widowed and may form a new pair; the dead
            # person's spouse_id is kept for estate settlement/kinship history.
            if human.spouse_id:
                partner = await self.session.get(Human, int(human.spouse_id))
                if partner and partner.alive and partner.spouse_id == human.id:
                    partner.spouse_id = None
            deaths.append({
                "human_id": human.id,
                "name": human.name,
                "age_years": round(age, 2),
                "sim_minute": minute,
            })
            self.session.add(EventLog(
                event_type="human_death",
                agent_id=human.controller_agent_id,
                payload={
                    "human_id": human.id,
                    "human_name": human.name,
                    "age_years": round(age, 2),
                    "reason": "age_or_mortality",
                },
            ))
            self.session.add(WorldEvent(
                event_type="human_death",
                sim_minute=minute,
                target_agent_id=human.controller_agent_id,
                human_id=human.id,
                payload={
                    "human_name": human.name,
                    "age_years": round(age, 2),
                    "reason": "age_or_mortality",
                },
                wake_controller=True,
                processed=False,
            ))
        return deaths

    async def _deliver_pregnancies(self, humans: list[Human], minute: int,
                                   settings: dict) -> list[dict]:
        from app.services.world_service import WorldService

        max_births = int(settings["demography.max_births_per_step"])
        births: list[dict] = []
        existing_names = {
            h.name for h in (await self.session.execute(select(Human))).scalars().all()
        }
        for mother in humans:
            if len(births) >= max_births:
                break
            if not mother.alive:
                continue
            plan = dict(mother.strategic_plan or {})
            pregnancy = plan.get("pregnancy")
            if not isinstance(pregnancy, dict):
                continue
            due = pregnancy.get("due_minute")
            if due is None or int(due) > minute:
                continue
            father = None
            if pregnancy.get("father_id"):
                father = await self.session.get(Human, int(pregnancy["father_id"]))
            region_code = None
            if mother.region_id:
                region = await self.session.get(Region, mother.region_id)
                region_code = region.code if region else None
            world = WorldService(self.session)
            try:
                child = await world.spawn_human(
                    mother.controller_agent_id,
                    region_code=region_code,
                    # Newborns are fed from their parents' ledger accounts
                    # (RoutineService) rather than receiving a settler kit.
                    provision=False,
                    sex=random.choice(("female", "male")),
                    age_years=0.0,
                    existing_names=existing_names,
                    sim_minute=minute,
                )
            except ValueError as exc:
                # Hard pool limit or exhausted local stocks: try again later.
                pregnancy["last_error"] = str(exc)
                pregnancy["due_minute"] = minute + MINUTES_PER_DAY
                plan["pregnancy"] = pregnancy
                mother.strategic_plan = plan
                continue
            child.mother_id = mother.id
            child.father_id = (
                father.id if father
                else (int(pregnancy["father_id"]) if pregnancy.get("father_id") else None)
            )
            mother_health = float(mother.health or 100.0)
            father_health = float(father.health or 0.0) if father else mother_health
            child.health = round(_clamp((mother_health + father_health) / 2.0), 2)
            if father:
                mother_skills = mother.skills or {}
                father_skills = father.skills or {}
                child.skills = {
                    key: round(_clamp(
                        (float(mother_skills.get(key, 0.4)) + float(father_skills.get(key, 0.4))) / 2.0
                        + random.uniform(-0.05, 0.05), 0.05, 1.0
                    ), 2)
                    for key in set(mother_skills) | set(father_skills)
                }
            plan.pop("pregnancy", None)
            mother.strategic_plan = plan
            from app.services.culture_service import CultureService
            try:
                await CultureService(self.session).inherit_traits(
                    child.id,
                    [mother.id] + ([father.id] if father else (
                        [int(pregnancy["father_id"])]
                        if pregnancy.get("father_id") else []
                    )),
                    minute,
                )
            except Exception:
                pass
            births.append({
                "human_id": child.id,
                "name": child.name,
                "mother_id": mother.id,
                "mother_name": mother.name,
                "father_id": father.id if father else pregnancy.get("father_id"),
                "father_name": father.name if father else pregnancy.get("father_name"),
                "region_id": child.region_id,
                "sim_minute": minute,
            })
            self.session.add(EventLog(
                event_type="human_birth",
                agent_id=mother.controller_agent_id,
                payload=births[-1],
            ))
            self.session.add(WorldEvent(
                event_type="human_birth",
                sim_minute=minute,
                target_agent_id=mother.controller_agent_id,
                human_id=child.id,
                payload={
                    "human_name": child.name,
                    "mother_name": mother.name,
                    "father_name": father.name if father else pregnancy.get("father_name"),
                },
                wake_controller=True,
                processed=False,
            ))
        return births

    def _heirs_for(self, deceased: Human, living: list[Human]) -> list[Human]:
        """Intestate inheritance order: spouse, children, parents, community.

        Community heirs are living working-age members of the same settlement;
        the same controller's people inherit first, then any other residents.
        No resources are minted: the ledger only moves the deceased's balances.
        """
        from app.core.parameters import get as param

        living_ids = {h.id for h in living}
        if deceased.spouse_id and int(deceased.spouse_id) in living_ids:
            return [h for h in living if h.id == int(deceased.spouse_id)]
        children = [
            h for h in living
            if h.mother_id == deceased.id or h.father_id == deceased.id
        ]
        if children:
            return children
        parents: list[Human] = []
        for parent_id in (deceased.mother_id, deceased.father_id):
            if parent_id and int(parent_id) in living_ids:
                parent = next(h for h in living if h.id == int(parent_id))
                if parent not in parents:
                    parents.append(parent)
        if parents:
            return parents
        if deceased.region_id is None:
            return []
        weaning_age = float(param("human.weaning_age_years"))
        capable = [
            h for h in living
            if h.region_id == deceased.region_id
            and float(h.age_years or 0.0) >= weaning_age
        ]
        same_controller = [
            h for h in capable
            if h.controller_agent_id == deceased.controller_agent_id
        ]
        if same_controller:
            return same_controller
        return capable

    async def _settle_estates(self, minute: int) -> list[dict]:
        """Transfer unsettled estates of dead humans to living heirs.

        Runs for newly dead people and also catches up any existing dead
        accounts from earlier saves, so no stock stays locked forever.
        """
        from app.services.ledger_service import LedgerService

        all_humans = list((await self.session.execute(
            select(Human).order_by(Human.id)
        )).scalars().all())
        living = [h for h in all_humans if h.alive]
        dead = [h for h in all_humans if not h.alive]
        if not dead or not living:
            return []
        dead_ids = [h.id for h in dead]
        accounts = list((await self.session.execute(
            select(Account).where(
                Account.owner_type == "human",
                Account.owner_id.in_(dead_ids),
                Account.balance > 0,
            )
        )).scalars().all())
        if not accounts:
            return []
        by_owner: dict[int, list[Account]] = {}
        for account in accounts:
            by_owner.setdefault(account.owner_id, []).append(account)
        ledger = LedgerService(self.session)
        settled: list[dict] = []
        for deceased in dead:
            estates = by_owner.get(deceased.id)
            if not estates:
                continue
            heirs = self._heirs_for(deceased, living)
            if not heirs:
                continue
            moved: dict[str, float] = {}
            for account in estates:
                amount = round(float(account.balance or 0.0), 6)
                if amount <= 0:
                    continue
                target_ids = []
                for heir in heirs:
                    target = await ledger.get_or_create_account(
                        "human", heir.id, account.resource_type, account.unit,
                    )
                    target_ids.append(target.id)
                tx = await ledger.redistribute(
                    account.id, target_ids, kind="inheritance",
                    description=(
                        f"Estate of {deceased.name} inherited by "
                        + ", ".join(h.name for h in heirs)
                    ),
                    sim_minute=minute,
                    meta={
                        "deceased_id": deceased.id,
                        "heir_ids": [h.id for h in heirs],
                        "resource": account.resource_type,
                    },
                )
                if tx:
                    moved[account.resource_type] = round(
                        moved.get(account.resource_type, 0.0) + amount, 6,
                    )
            if not moved:
                continue
            payload = {
                "human_id": deceased.id,
                "human_name": deceased.name,
                "heir_ids": [h.id for h in heirs],
                "heir_names": [h.name for h in heirs],
                "resources": moved,
            }
            self.session.add(EventLog(
                event_type="estate_settled",
                agent_id=deceased.controller_agent_id,
                payload=payload,
            ))
            settled.append(payload)
        return settled

    async def _conceptions(self, humans: list[Human], minute: int, days: float,
                           settings: dict) -> list[dict]:
        base = float(settings["demography.base_conception_chance"])
        multiplier = float(settings["demography.fertility_multiplier"])
        if multiplier <= 0 or base <= 0:
            return []
        min_age = float(settings["demography.min_parent_age"])
        max_mother = float(settings["demography.max_mother_age"])
        max_father = float(settings["demography.max_father_age"])
        health_min = float(settings["demography.maternal_health_min"])
        gestation = int(float(settings["demography.gestation_days"]) * MINUTES_PER_DAY)

        def region_key(h: Human):
            if h.region_id:
                return ("region", h.region_id)
            return ("point", round(float(h.lat or 0.0), 2), round(float(h.lon or 0.0), 2))

        fathers: dict = {}
        mothers: list[Human] = []
        # A spouse who died no longer binds the survivor: widows and widowers
        # are available for a new pair bond (serial monogamy). This also
        # repairs existing runs where old spouse_id values point to the dead.
        alive_ids = {h.id for h in humans if h.alive}
        for human in humans:
            if human.alive and human.spouse_id and int(human.spouse_id) not in alive_ids:
                human.spouse_id = None
        for human in humans:
            if not human.alive or float(human.health or 0.0) < health_min:
                continue
            age = float(human.age_years or 0.0)
            sex = (human.sex or "").lower()
            if sex == "female" and min_age <= age <= max_mother:
                if not isinstance(human.strategic_plan, dict) or not human.strategic_plan.get("pregnancy"):
                    mothers.append(human)
            elif sex == "male" and min_age <= age <= max_father:
                fathers.setdefault(region_key(human), []).append(human)

        conceived: list[dict] = []
        for mother in mothers:
            candidates = [
                f for f in fathers.get(region_key(mother), [])
                if not self._close_kin(mother, f)
            ]
            # Serial monogamy as a documented simplification: a partnered
            # mother conceives with her spouse, an unpartnered one only with
            # an unpartnered father.
            if mother.spouse_id:
                partners = [f for f in candidates if f.id == mother.spouse_id]
            else:
                partners = [f for f in candidates if f.spouse_id is None]
            if not partners:
                continue
            father = random.choice(partners)
            # Form a pair-bond when both are unpartnered (serial monogamy is a
            # documented simplification of human mating systems).
            if mother.spouse_id is None and father.spouse_id is None:
                mother.spouse_id = father.id
                father.spouse_id = mother.id
            health_factor = (
                float(mother.health or 0.0) / 100.0
                * float(father.health or 0.0) / 100.0
            )
            probability = min(1.0, base * multiplier * days * health_factor)
            if random.random() >= probability:
                continue
            plan = dict(mother.strategic_plan or {})
            plan["pregnancy"] = {
                "conceived_minute": minute,
                "due_minute": minute + gestation,
                "father_id": father.id,
                "father_name": father.name,
            }
            mother.strategic_plan = plan
            conceived.append({
                "mother_id": mother.id,
                "mother_name": mother.name,
                "father_id": father.id,
                "father_name": father.name,
                "due_minute": minute + gestation,
                "sim_minute": minute,
            })
            self.session.add(EventLog(
                event_type="human_conception",
                agent_id=mother.controller_agent_id,
                payload=conceived[-1],
            ))
        return conceived
