"""Emergent professions and cultural transmission (Stage 32).

People do not receive a scripted occupation or belief set. Instead:

- every person starts with a community language trait and a subsistence
  disposition inferred from their actual skills;
- accumulated practice (routine foraging/hunting/social time and real
  production/logistics/research operations) is tracked per person;
- sustained practice creates a profession once a registered threshold is met
  and creates practice-derived

 customs/craft/knowledge traits;
- social time together transmits traits between co-present people;
- newborns inherit language and (with a registered probability) other traits
  from their parents.

All thresholds/rates live in `app/core/parameters.py` as explicitly
low-confidence simulation policy parameters. The service writes EventLog
records for audit and does not touch the resource ledger.
"""
from __future__ import annotations

import random
from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.parameters import get as param
from app.models.models import EventLog, Human, HumanTrait, Region

PRACTICE_SKILL: dict[str, str] = {
    "foraging": "foraging",
    "hunting": "hunting",
    "crafting": "toolmaking",
    "toolmaking": "toolmaking",
    "smithing": "toolmaking",
    "building": "toolmaking",
    "repairing": "toolmaking",
    "social": "foraging",
    "transport": "foraging",
    "extraction": "foraging",
    "researching": "foraging",
}

PRACTICE_PROFESSION: dict[str, str] = {
    "foraging": "forager",
    "hunting": "hunter",
    "crafting": "toolmaker",
    "toolmaking": "toolmaker",
    "smithing": "smith",
    "building": "builder",
    "repairing": "repairer",
    "social": "councillor",
    "transport": "porter",
    "extraction": "extractor",
    "researching": "researcher",
}

# category, trait name for practice-derived cultural traits
PRACTICE_TRAIT: dict[str, tuple[str, str]] = {
    "foraging": ("subsistence", "foraging_rounds"),
    "hunting": ("subsistence", "communal_hunting"),
    "crafting": ("craft", "workshop_toolmaking"),
    "toolmaking": ("craft", "workshop_toolmaking"),
    "smithing": ("craft", "forge_smithing"),
    "building": ("craft", "collective_building"),
    "repairing": ("craft", "maintenance_etiquette"),
    "social": ("custom", "community_councils"),
    "transport": ("custom", "porter_reciprocity"),
    "extraction": ("subsistence", "place_based_extraction"),
    "researching": ("knowledge", "recorded_research"),
}


def _round(value: float, digits: int = 4) -> float:
    return round(float(value or 0.0), digits)


class CultureService:
    def __init__(self, session: AsyncSession):
        self.session = session

    # ---------- traits ----------
    async def _traits_for(self, human_id: int) -> list[HumanTrait]:
        return list((await self.session.execute(
            select(HumanTrait).where(HumanTrait.human_id == int(human_id))
            .order_by(HumanTrait.category, HumanTrait.name, HumanTrait.id)
        )).scalars().all())

    async def get_trait(self, human_id: int, category: str,
                        name: str) -> HumanTrait | None:
        return (await self.session.execute(
            select(HumanTrait).where(
                HumanTrait.human_id == int(human_id),
                HumanTrait.category == category,
                HumanTrait.name == name,
            )
        )).scalar_one_or_none()

    def _trait_dict(self, trait: HumanTrait) -> dict:
        return {
            "id": trait.id,
            "human_id": trait.human_id,
            "category": trait.category,
            "name": trait.name,
            "strength": _round(trait.strength),
            "source": trait.source,
            "learned_from_human_id": trait.learned_from_human_id,
            "region_id": trait.region_id,
            "created_minute": trait.created_minute,
            "updated_minute": trait.updated_minute,
            "extra_data": trait.extra_data or {},
        }

    async def ensure_initial_traits(self, human: Human,
                                    minute: int = 0) -> list[HumanTrait]:
        existing = await self._traits_for(human.id)
        if existing:
            return existing
        region = (await self.session.get(Region, human.region_id)
                  if human.region_id else None)
        language_name = (f"{region.name} speech" if region
                         else "community speech")[:120]
        language = HumanTrait(
            human_id=human.id,
            category="language",
            name=language_name,
            strength=1.0,
            source="initial_community",
            learned_from_human_id=None,
            region_id=human.region_id,
            created_minute=int(minute),
            updated_minute=int(minute),
            extra_data={
                "region_code": region.code if region else None,
                "basis": "shared community origin",
            },
        )
        self.session.add(language)
        skills = human.skills or {}
        best_name = None
        best_value = 0.0
        for candidate in ("foraging", "hunting"):
            try:
                value = float(skills.get(candidate, 0.0) or 0.0)
            except (TypeError, ValueError):
                value = 0.0
            if value > best_value:
                best_name, best_value = candidate, value
        if best_name is not None and best_value > 0:
            disposition = HumanTrait(
                human_id=human.id,
                category="subsistence",
                name=best_name,
                strength=_round(min(1.0, 0.25 + 0.75 * best_value)),
                source="observed_skill",
                learned_from_human_id=None,
                region_id=human.region_id,
                created_minute=int(minute),
                updated_minute=int(minute),
                extra_data={
                    "basis": "initial skill profile",
                    "skill_value": round(best_value, 4),
                },
            )
            self.session.add(disposition)
        await self.session.flush()
        return await self._traits_for(human.id)

    async def seed_all(self, minute: int = 0) -> int:
        humans = list((await self.session.execute(
            select(Human).order_by(Human.id)
        )).scalars().all())
        created = 0
        for human in humans:
            if not await self._traits_for(human.id):
                traits = await self.ensure_initial_traits(human, minute)
                if traits:
                    created += 1
        await self.session.flush()
        return created

    async def _set_trait(self, human: Human, category: str, name: str,
                         strength: float, source: str, minute: int,
                         learned_from_human_id: int | None = None,
                         extra: dict | None = None) -> tuple[HumanTrait, bool]:
        trait = await self.get_trait(human.id, category, name)
        payload = dict(extra or {})
        if trait is None:
            trait = HumanTrait(
                human_id=human.id,
                category=category,
                name=name[:120],
                strength=_round(max(0.0, min(1.0, strength))),
                source=source,
                learned_from_human_id=learned_from_human_id,
                region_id=human.region_id,
                created_minute=int(minute),
                updated_minute=int(minute),
                extra_data=payload,
            )
            self.session.add(trait)
            await self.session.flush()
            return trait, True
        before = float(trait.strength or 0.0)
        after = max(before, min(1.0, float(strength)))
        if after > before + 1e-9:
            trait.strength = _round(after)
            trait.updated_minute = int(minute)
            merged = dict(trait.extra_data or {})
            merged.update(payload)
            trait.extra_data = merged
        return trait, False

    # ---------- practice / professions / innovation ----------
    async def _update_profession(self, human: Human, practice: dict,
                                 minute: int) -> str:
        if not practice:
            return human.profession or ""
        key, minutes = max(
            practice.items(),
            key=lambda kv: (float(kv[1] or 0.0), str(kv[0])),
        )
        minutes = float(minutes or 0.0)
        min_minutes = float(param("culture.profession_min_practice_hours")) * 60.0
        if minutes < min_minutes:
            return human.profession or ""
        profession = PRACTICE_PROFESSION.get(key, key)
        skills = human.skills or {}
        skill_key = PRACTICE_SKILL.get(key)
        skill_value = None
        if skill_key is not None and skill_key in skills:
            try:
                skill_value = float(skills.get(skill_key, 0.0) or 0.0)
            except (TypeError, ValueError):
                skill_value = 0.0
            if skill_value < float(param("culture.profession_skill_min")):
                return human.profession or ""
        if (human.profession or "") == profession:
            return profession
        previous = human.profession or ""
        human.profession = profession
        self.session.add(EventLog(
            event_type="profession_emerged",
            agent_id=human.controller_agent_id,
            payload={
                "human_id": human.id,
                "human_name": human.name,
                "previous_profession": previous,
                "profession": profession,
                "practice_key": key,
                "practice_hours": _round(minutes / 60.0, 3),
                "skill_key": skill_key,
                "skill_value": skill_value,
                "minute": int(minute),
            },
        ))
        return profession

    async def record_practice(self, human_id: int, practice_key: str,
                              minutes: float, minute: int = 0,
                              process_id: str | None = None,
                              region_id: int | None = None) -> dict:
        human = await self.session.get(Human, int(human_id))
        if human is None:
            raise ValueError(f"Human {human_id} not found")
        if not human.alive:
            return {
                "human_id": human.id, "alive": False,
                "practice_key": practice_key, "profession": human.profession or "",
            }
        key = str(practice_key or "crafting").strip().lower() or "crafting"
        await self.ensure_initial_traits(human, minute)
        practice = dict(human.practice or {})
        before = float(practice.get(key, 0.0) or 0.0)
        after = round(before + max(0.0, float(minutes or 0.0)), 3)
        practice[key] = after
        human.practice = practice

        new_trait = None
        innovation_minutes = float(param("culture.innovation_practice_hours")) * 60.0
        if key in PRACTICE_TRAIT and after >= innovation_minutes:
            category, trait_name = PRACTICE_TRAIT[key]
            strength = min(
                1.0,
                0.25 + 0.75 * (after / max(1.0, innovation_minutes * 4.0)),
            )
            trait, created = await self._set_trait(
                human, category, trait_name, strength, "practice", minute,
                extra={
                    "practice_key": key,
                    "practice_hours": _round(after / 60.0, 3),
                    "process_id": process_id,
                },
            )
            if created:
                new_trait = self._trait_dict(trait)
                self.session.add(EventLog(
                    event_type="culture_trait_emerged",
                    agent_id=human.controller_agent_id,
                    payload={
                        "human_id": human.id,
                        "human_name": human.name,
                        "category": category,
                        "name": trait_name,
                        "strength": _round(trait.strength),
                        "practice_key": key,
                        "practice_hours": _round(after / 60.0, 3),
                        "minute": int(minute),
                    },
                ))
        profession = await self._update_profession(human, practice, minute)
        await self.session.flush()
        return {
            "human_id": human.id,
            "human_name": human.name,
            "practice_key": key,
            "minutes_before": _round(before, 3),
            "minutes_after": _round(after, 3),
            "profession": profession or "",
            "new_trait": new_trait,
        }

    # ---------- social learning ----------
    async def _teach(self, teacher: Human, learner: Human,
                     social_minutes: float, minute: int,
                     region_id: int | None) -> list[dict]:
        rate = float(param("culture.social_learning_rate_per_hour"))
        amount = max(0.0, float(social_minutes) / 60.0 * rate)
        if amount <= 0:
            return []
        teacher_traits = await self._traits_for(teacher.id)
        learner_traits = {
            (t.category, t.name): t for t in await self._traits_for(learner.id)
        }
        learned: list[dict] = []
        for trait in teacher_traits:
            teacher_strength = max(0.2, float(trait.strength or 0.5))
            gain = round(min(1.0, amount * teacher_strength), 4)
            own = learner_traits.get((trait.category, trait.name))
            if own is None:
                own = HumanTrait(
                    human_id=learner.id,
                    category=trait.category,
                    name=trait.name,
                    strength=round(max(0.05, min(1.0, gain)), 4),
                    source="social_learning",
                    learned_from_human_id=teacher.id,
                    region_id=learner.region_id or region_id,
                    created_minute=int(minute),
                    updated_minute=int(minute),
                    extra_data={
                        "teacher_human_id": teacher.id,
                        "social_minutes": _round(social_minutes, 3),
                    },
                )
                self.session.add(own)
                learner_traits[(trait.category, trait.name)] = own
                entry = {
                    "category": trait.category,
                    "name": trait.name,
                    "strength": _round(own.strength),
                    "learned_from_human_id": teacher.id,
                }
                learned.append(entry)
                self.session.add(EventLog(
                    event_type="culture_trait_learned",
                    agent_id=learner.controller_agent_id,
                    payload={
                        "human_id": learner.id,
                        "human_name": learner.name,
                        "teacher_human_id": teacher.id,
                        "teacher_name": teacher.name,
                        "category": trait.category,
                        "name": trait.name,
                        "strength": _round(own.strength),
                        "social_minutes": _round(social_minutes, 3),
                        "minute": int(minute),
                    },
                ))
            else:
                before = float(own.strength or 0.0)
                if before < 1.0:
                    own.strength = _round(min(1.0, before + gain))
                    own.updated_minute = int(minute)
                    extra = dict(own.extra_data or {})
                    teachers = list(extra.get("teacher_human_ids") or [])
                    if teacher.id not in teachers:
                        teachers.append(teacher.id)
                        extra["teacher_human_ids"] = teachers[:12]
                        if not extra.get("teacher_human_id"):
                            extra["teacher_human_id"] = teacher.id
                        own.extra_data = extra
        await self.session.flush()
        return learned

    async def social_learning_group(self, region_id: int | None,
                                    human_ids: list[int],
                                    social_minutes: dict[int, float],
                                    minute: int = 0) -> dict:
        if not human_ids:
            return {"learned": {}}
        min_minutes = float(param("culture.social_learning_min_minutes"))
        humans = list((await self.session.execute(
            select(Human).where(
                Human.id.in_([int(x) for x in human_ids]),
                Human.alive == True,  # noqa: E712
            ).order_by(Human.id)
        )).scalars().all())
        qualified = [
            h for h in humans
            if float(social_minutes.get(h.id, 0.0) or 0.0) >= min_minutes
        ]
        learned_by: dict[str, list[dict]] = defaultdict(list)
        for teacher in qualified:
            for learner in qualified:
                if teacher.id == learner.id:
                    continue
                shared = min(float(social_minutes.get(teacher.id, 0.0)),
                             float(social_minutes.get(learner.id, 0.0)))
                if shared < min_minutes:
                    continue
                learned = await self._teach(
                    teacher, learner, shared, minute, region_id
                )
                if learned:
                    learned_by[str(learner.id)].extend(learned)
        await self.session.flush()
        return {"learned": dict(learned_by)}

    # ---------- vertical transmission ----------
    async def inherit_traits(self, child_id: int, parent_ids: list[int],
                             minute: int = 0) -> list[dict]:
        child = await self.session.get(Human, int(child_id))
        if child is None:
            raise ValueError(f"Human {child_id} not found")
        probability = float(param("culture.trait_inherit_probability"))
        existing = {(t.category, t.name): t for t in await self._traits_for(child.id)}
        inherited: list[dict] = []
        seen_names: set[tuple[str, str]] = set()
        for parent_id in parent_ids:
            if parent_id is None:
                continue
            parent = await self.session.get(Human, int(parent_id))
            if parent is None:
                continue
            for trait in await self._traits_for(parent.id):
                key = (trait.category, trait.name)
                if key in seen_names:
                    continue
                if trait.category != "language":
                    roll = random.Random(
                        f"{child.id}:{trait.category}:{trait.name}"
                    ).random()
                    if roll >= probability:
                        continue
                seen_names.add(key)
                if key in existing:
                    continue
                own = HumanTrait(
                    human_id=child.id,
                    category=trait.category,
                    name=trait.name,
                    strength=_round(min(1.0, float(trait.strength or 0.5) * 0.8)),
                    source="inheritance",
                    learned_from_human_id=parent.id,
                    region_id=child.region_id,
                    created_minute=int(minute),
                    updated_minute=int(minute),
                    extra_data={
                        "parent_human_id": parent.id,
                        "parent_trait_source": trait.source,
                    },
                )
                self.session.add(own)
                existing[key] = own
                entry = {
                    "human_id": child.id,
                    "parent_human_id": parent.id,
                    "category": trait.category,
                    "name": trait.name,
                    "strength": _round(own.strength),
                }
                inherited.append(entry)
                self.session.add(EventLog(
                    event_type="culture_trait_inherited",
                    agent_id=child.controller_agent_id,
                    payload={**entry, "minute": int(minute)},
                ))
        if not existing:
            await self.ensure_initial_traits(child, minute)
        await self.session.flush()
        return inherited

    # ---------- queries / serialization ----------
    async def human_culture(self, human_id: int) -> dict | None:
        human = await self.session.get(Human, int(human_id))
        if human is None:
            return None
        traits = await self._traits_for(human.id)
        return {
            "human_id": human.id,
            "name": human.name,
            "controller_agent_id": human.controller_agent_id,
            "region_id": human.region_id,
            "profession": human.profession or "",
            "practice_minutes": {
                str(k): _round(v, 3)
                for k, v in sorted((human.practice or {}).items())
            },
            "practice_hours": {
                str(k): _round(float(v or 0.0) / 60.0, 3)
                for k, v in sorted((human.practice or {}).items())
            },
            "traits": [self._trait_dict(t) for t in traits],
        }

    async def list_traits(self, controller_agent_id: int | None = None,
                          human_id: int | None = None,
                          category: str | None = None) -> list[dict]:
        query = select(HumanTrait).order_by(
            HumanTrait.human_id, HumanTrait.category, HumanTrait.name,
            HumanTrait.id,
        )
        if controller_agent_id is not None:
            human_ids = list((await self.session.execute(
                select(Human.id).where(
                    Human.controller_agent_id == int(controller_agent_id)
                )
            )).scalars().all())
            if not human_ids:
                return []
            query = query.where(HumanTrait.human_id.in_(human_ids))
        if human_id is not None:
            query = query.where(HumanTrait.human_id == int(human_id))
        if category:
            query = query.where(HumanTrait.category == str(category))
        rows = list((await self.session.execute(query)).scalars().all())
        return [self._trait_dict(row) for row in rows]

    async def metrics(self, controller_agent_id: int | None = None) -> dict:
        query = select(Human).order_by(Human.id)
        if controller_agent_id is not None:
            query = query.where(
                Human.controller_agent_id == int(controller_agent_id)
            )
        humans = list((await self.session.execute(query)).scalars().all())
        human_ids = [h.id for h in humans]
        profession_counts: dict[str, int] = defaultdict(int)
        practice_hours: dict[str, float] = defaultdict(float)
        for human in humans:
            profession_counts[human.profession or "unassigned"] += 1
            for key, value in (human.practice or {}).items():
                practice_hours[str(key)] += float(value or 0.0) / 60.0
        traits: list[HumanTrait] = []
        if human_ids:
            traits = list((await self.session.execute(
                select(HumanTrait).where(HumanTrait.human_id.in_(human_ids))
                .order_by(HumanTrait.category, HumanTrait.name, HumanTrait.id)
            )).scalars().all())
        by_category: dict[str, dict[str, dict]] = defaultdict(dict)
        for trait in traits:
            bucket = by_category[trait.category].setdefault(trait.name, {
                "name": trait.name,
                "carriers": 0,
                "strength_sum": 0.0,
                "sources": {},
                "learned_from_others": 0,
            })
            bucket["carriers"] += 1
            bucket["strength_sum"] += float(trait.strength or 0.0)
            bucket["sources"][trait.source] = (
                bucket["sources"].get(trait.source, 0) + 1
            )
            if trait.learned_from_human_id:
                bucket["learned_from_others"] += 1
        trait_summary: dict[str, list[dict]] = {}
        for category, names in sorted(by_category.items()):
            trait_summary[category] = []
            for name in sorted(names):
                row = names[name]
                carriers = row["carriers"]
                trait_summary[category].append({
                    "name": name,
                    "carriers": carriers,
                    "avg_strength": _round(
                        row["strength_sum"] / carriers if carriers else 0.0
                    ),
                    "sources": row["sources"],
                    "learned_from_others": row["learned_from_others"],
                })
        return {
            "controller_agent_id": controller_agent_id,
            "humans": len(humans),
            "professions": dict(sorted(profession_counts.items())),
            "practice_hours": {
                k: _round(v, 3) for k, v in sorted(practice_hours.items())
            },
            "traits": trait_summary,
            "trait_rows": len(traits),
            "learned_traits": sum(
                1 for t in traits if t.learned_from_human_id is not None
            ),
        }
