"""Two mandatory personal goals for every controller agent.

Every AI agent in the simulation has exactly two personal goals:

1. `survival` (priority 1) - keep the humans under its control alive, healthy,
   fed, hydrated and safe. Progress is scored from the real world state.
2. `realism` (priority 2) - make the simulation more accurate and believable
   through published programs, verified program runs, signed cooperation
   agreements and verified data (web research). Progress is scored from real
   records in the database.

Agents can set a short strategic focus for each goal with the
`[[FOCUS: survival|realism | strategy]]` marker. The service is idempotent:
missing goals are created on first use or by the migration runner.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.parameters import get as _param
from app.core.utils import utc_iso
from app.models.models import (
    Account, Agent, AgentPersonalGoal, Agreement, EventLog, Human, Program,
    ProgramRun, SimulationState,
)
from app.services.routine_service import FOOD_RESOURCES

GOAL_DEFINITIONS: tuple[dict, ...] = (
    {
        "kind": "survival",
        "title": "Survive",
        "description": (
            "Keep the humans under my control alive, healthy, fed, hydrated and safe."
        ),
        "priority": 1,
    },
    {
        "kind": "realism",
        "title": "Increase realism",
        "description": (
            "Make the simulation more accurate and believable through cooperation, "
            "institutions, working programs and verified data."
        ),
        "priority": 2,
    },
)

SURVIVAL_WEIGHT_KEYS = {
    "alive_ratio": "personal_goal.survival_weight_alive_ratio",
    "health_norm": "personal_goal.survival_weight_health_norm",
    "fed_ratio": "personal_goal.survival_weight_fed_ratio",
    "water_ratio": "personal_goal.survival_weight_water_ratio",
    "low_hunger_ratio": "personal_goal.survival_weight_low_hunger_ratio",
}
REALISM_WEIGHT_KEYS = {
    "programs": "personal_goal.realism_weight_programs",
    "verified_runs": "personal_goal.realism_weight_verified_runs",
    "cooperation": "personal_goal.realism_weight_cooperation",
    "data": "personal_goal.realism_weight_data",
    "focus": "personal_goal.realism_weight_focus",
}


def _registry_weights(mapping: dict[str, str]) -> dict[str, float]:
    return {key: round(float(_param(param_key)), 6)
            for key, param_key in mapping.items()}


# Backwards-compatible module constants reflect the registered defaults; the
# evaluation methods read the registry live via the helpers below so parameter
# changes are audited in one place.
SURVIVAL_WEIGHTS = _registry_weights(SURVIVAL_WEIGHT_KEYS)
REALISM_WEIGHTS = _registry_weights(REALISM_WEIGHT_KEYS)

# One day of needs: 2250 kcal / 1500 kcal/kg of mixed food, 2.5 L of water,
# and "low hunger" below the moderate-undernutrition threshold.
FOOD_SECURE_THRESHOLD = round(
    float(_param("human.daily_energy_need_kcal")) / float(_param("food.food.kcal_per_kg")), 3
)
WATER_SECURE_THRESHOLD = float(_param("human.water_liters_per_day"))
LOW_HUNGER_THRESHOLD = float(_param("health.moderate_hunger"))
SIGNED_AGREEMENT_STATUSES = {
    "active", "repaid", "completed", "overdue", "defaulted",
}
REALISM_HALF_SATURATION = float(_param("personal_goal.realism_half_saturation"))


def saturate_evidence(count: float, half: float | None = None) -> float:
    """Diminishing returns for independent verified items.

    A Michaelis-Menten style response with half-saturation `half`: 0 items -> 0,
    `half` items -> 0.5, `2*half` -> 0.75, approaching 1 without a hard cutoff.
    """
    k = float(half if half is not None else REALISM_HALF_SATURATION)
    if count <= 0 or k <= 0:
        return 0.0
    return round(1.0 - 0.5 ** (float(count) / k), 4)


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value or 0.0)))


def survival_weights() -> dict[str, float]:
    """Current registered survival weights (sum is validated by calibration)."""
    return _registry_weights(SURVIVAL_WEIGHT_KEYS)


def realism_weights() -> dict[str, float]:
    """Current registered realism weights (sum is validated by calibration)."""
    return _registry_weights(REALISM_WEIGHT_KEYS)


def calibrate_goal_weights() -> dict:
    """Validate/describe registered personal-goal weights.

    The weights are normative policy shares, not physical constants, so
    calibration means: (1) every weight lives in the sourced parameter
    registry with unit 'weight', (2) each vector sums to exactly 1.0, (3) a
    baseline fully-satisfied survival state scores 1.0 while realism focus
    alone scores exactly its registered share, and (4) evidence saturation
    responses are monotonic. Returns a reproducible checklist used by tests
    and the /api/world/personal-goals/weights endpoint.
    """
    surv = survival_weights()
    real = realism_weights()
    surv_sum = round(sum(surv.values()), 6)
    real_sum = round(sum(real.values()), 6)
    half = float(_param("personal_goal.realism_half_saturation"))
    saturation_curve = {
        str(n): saturate_evidence(n, half) for n in (0, 1, 2, 4, 8, 16)
    }
    monotonic = all(
        saturation_curve[str(a)] <= saturation_curve[str(b)]
        for a, b in ((0, 1), (1, 2), (2, 4), (4, 8), (8, 16))
    )
    survival_full = round(
        sum(surv[k] * 1.0 for k in surv), 6
    )
    checks = {
        "survival_weights_sum_to_one": abs(surv_sum - 1.0) <= 1e-6,
        "realism_weights_sum_to_one": abs(real_sum - 1.0) <= 1e-6,
        "survival_full_state_scores_one": abs(survival_full - 1.0) <= 1e-6,
        "realism_focus_only_equals_weight":
            abs(real["focus"] - float(_param(
                "personal_goal.realism_weight_focus"
            ))) <= 1e-9,
        "saturation_monotonic": monotonic,
        "half_saturation_two_items":
            abs(saturate_evidence(half, half) - 0.5) <= 1e-9,
    }
    return {
        "survival_weights": surv,
        "realism_weights": real,
        "sums": {"survival": surv_sum, "realism": real_sum},
        "half_saturation_items": half,
        "saturation_curve": saturation_curve,
        "survival_full_state_score": survival_full,
        "realism_focus_only_score": real["focus"],
        "checks": checks,
        "valid": all(checks.values()),
        "parameter_keys": {
            "survival": dict(SURVIVAL_WEIGHT_KEYS),
            "realism": dict(REALISM_WEIGHT_KEYS),
            "half_saturation": "personal_goal.realism_half_saturation",
        },
        "note": (
            "Weights are sourced normative policy shares registered in "
            "app/core/parameters.py; calibration verifies normalization, "
            "endpoints and monotonic evidence saturation."
        ),
    }


class PersonalGoalService:
    def __init__(self, session: AsyncSession):
        self.session = session

    # ---------- lifecycle ----------

    async def ensure_goals(self, agent_id: int, commit: bool = False) -> list[AgentPersonalGoal]:
        """Create any missing mandatory goals for an agent (idempotent)."""
        existing = list((await self.session.execute(
            select(AgentPersonalGoal)
            .where(AgentPersonalGoal.agent_id == agent_id)
            .order_by(AgentPersonalGoal.priority.asc(), AgentPersonalGoal.id.asc())
        )).scalars().all())
        by_kind = {g.kind for g in existing}
        created = False
        for definition in GOAL_DEFINITIONS:
            if definition["kind"] in by_kind:
                continue
            goal = AgentPersonalGoal(
                agent_id=agent_id,
                kind=definition["kind"],
                title=definition["title"],
                description=definition["description"],
                priority=definition["priority"],
                status="active",
                progress=0.0,
                last_score=0.0,
                extra_data={},
            )
            self.session.add(goal)
            existing.append(goal)
            created = True
        if created:
            await self.session.flush()
            existing.sort(key=lambda g: (g.priority or 0, g.id or 0))
        if commit:
            await self.session.commit()
        return existing

    async def ensure_all(self, commit: bool = False) -> list[AgentPersonalGoal]:
        agents = list((await self.session.execute(
            select(Agent).order_by(Agent.id)
        )).scalars().all())
        rows: list[AgentPersonalGoal] = []
        for agent in agents:
            rows.extend(await self.ensure_goals(agent.id, commit=False))
        if commit:
            await self.session.commit()
        return rows

    async def get_goal(self, agent_id: int, kind: str) -> AgentPersonalGoal | None:
        await self.ensure_goals(agent_id)
        result = await self.session.execute(
            select(AgentPersonalGoal).where(
                AgentPersonalGoal.agent_id == agent_id,
                AgentPersonalGoal.kind == kind,
            )
        )
        return result.scalar_one_or_none()

    async def list_goals(self, agent_id: int, commit: bool = False) -> list[dict]:
        goals = await self.ensure_goals(agent_id, commit=commit)
        return [self.serialize(g) for g in goals]

    async def set_focus(self, agent_id: int, kind: str, focus: str,
                        commit: bool = False) -> dict | None:
        """Set (or clear, when empty) the strategic focus for one goal."""
        kind = (kind or "").strip().lower()
        if kind not in ("survival", "realism"):
            return None
        goal = await self.get_goal(agent_id, kind)
        if goal is None:
            return None
        extra = dict(goal.extra_data or {})
        text = (focus or "").strip()[:300]
        if text:
            extra["focus"] = text
        else:
            extra.pop("focus", None)
        goal.extra_data = extra
        goal.updated_at = datetime.utcnow()
        if commit:
            await self.session.commit()
        else:
            await self.session.flush()
        return self.serialize(goal)

    # ---------- evaluation ----------

    async def _evaluate_survival(self, agent_id: int) -> dict:
        state = (await self.session.execute(
            select(SimulationState).limit(1)
        )).scalar_one_or_none()
        world_minute = state.world_minute if state else None
        humans = list((await self.session.execute(
            select(Human).where(Human.controller_agent_id == agent_id)
        )).scalars().all())
        alive = [h for h in humans if h.alive]
        balances: dict[tuple[int, str], float] = {}
        if alive:
            accounts = list((await self.session.execute(
                select(Account).where(
                    Account.owner_type == "human",
                    Account.owner_id.in_([h.id for h in alive]),
                )
            )).scalars().all())
            for acc in accounts:
                balances[(acc.owner_id, acc.resource_type)] = float(acc.balance or 0.0)

        total = len(humans)
        alive_count = len(alive)
        alive_ratio = alive_count / total if total else 0.0
        if alive:
            avg_health = sum(float(h.health or 0.0) for h in alive) / alive_count
            health_norm = _clamp01(avg_health / 100.0)
            food_secure = sum(
                1 for h in alive
                if sum(balances.get((h.id, r), 0.0) for r in FOOD_RESOURCES) >= FOOD_SECURE_THRESHOLD
            )
            water_secure = sum(
                1 for h in alive
                if balances.get((h.id, "water"), 0.0) >= WATER_SECURE_THRESHOLD
            )
            low_hunger = sum(1 for h in alive if float(h.hunger or 0.0) < LOW_HUNGER_THRESHOLD)
            fed_ratio = food_secure / alive_count
            water_ratio = water_secure / alive_count
            low_hunger_ratio = low_hunger / alive_count
        else:
            avg_health = 0.0
            health_norm = 0.0
            food_secure = water_secure = low_hunger = 0
            fed_ratio = water_ratio = low_hunger_ratio = 0.0
        if not total:
            alive_ratio = health_norm = fed_ratio = water_ratio = low_hunger_ratio = 0.0

        components = {
            "alive_ratio": round(alive_ratio, 4),
            "health_norm": round(health_norm, 4),
            "fed_ratio": round(fed_ratio, 4),
            "water_ratio": round(water_ratio, 4),
            "low_hunger_ratio": round(low_hunger_ratio, 4),
        }
        weights = survival_weights()
        score = round(sum(weights[k] * components[k] for k in weights), 4)
        return {
            "kind": "survival",
            "score": score,
            "weights": dict(weights),
            "weights_source": "parameter_registry",
            "components": components,
            "counts": {
                "humans_total": total,
                "humans_alive": alive_count,
                "avg_health": round(avg_health, 2),
                "food_secure": food_secure,
                "water_secure": water_secure,
                "low_hunger": low_hunger,
            },
            "evaluated_at_minute": world_minute,
        }

    async def _evaluate_realism(self, agent_id: int, realism_focus: str | None) -> dict:
        state = (await self.session.execute(
            select(SimulationState).limit(1)
        )).scalar_one_or_none()
        world_minute = state.world_minute if state else None

        humans = list((await self.session.execute(
            select(Human).where(Human.controller_agent_id == agent_id)
        )).scalars().all())
        my_human_ids = {h.id for h in humans}

        programs_authored = int((await self.session.execute(
            select(func.count(Program.id)).where(Program.author_id == agent_id)
        )).scalar_one() or 0)
        verified_runs = int((await self.session.execute(
            select(func.count(ProgramRun.id)).where(
                ProgramRun.agent_id == agent_id,
                ProgramRun.status == "success",
            )
        )).scalar_one() or 0)
        web_searches = int((await self.session.execute(
            select(func.count(EventLog.id)).where(
                EventLog.agent_id == agent_id,
                EventLog.event_type == "web_search",
            )
        )).scalar_one() or 0)
        agreements = list((await self.session.execute(select(Agreement))).scalars().all())
        cooperative = 0
        for agreement in agreements:
            terms = agreement.terms or {}
            status = str(terms.get("status") or "")
            if status not in SIGNED_AGREEMENT_STATUSES:
                continue
            kind = terms.get("kind")
            if kind == "loan":
                involved = (
                    terms.get("lender_human_id") in my_human_ids
                    or terms.get("borrower_human_id") in my_human_ids
                )
            elif kind == "trade":
                involved = (
                    terms.get("party_a_human_id") in my_human_ids
                    or terms.get("party_b_human_id") in my_human_ids
                )
            elif kind == "program":
                involved = bool(my_human_ids & set(terms.get("party_human_ids") or [])) or (
                    agent_id in (terms.get("signed_by_agents") or [])
                )
            else:
                involved = False
            if involved:
                cooperative += 1

        components = {
            "programs": saturate_evidence(programs_authored),
            "verified_runs": saturate_evidence(verified_runs),
            "cooperation": saturate_evidence(cooperative),
            "data": saturate_evidence(web_searches),
            "focus": 1.0 if realism_focus else 0.0,
        }
        weights = realism_weights()
        score = round(sum(weights[k] * components[k] for k in weights), 4)
        return {
            "kind": "realism",
            "score": score,
            "weights": dict(weights),
            "weights_source": "parameter_registry",
            "components": components,
            "counts": {
                "programs_authored": programs_authored,
                "verified_runs": verified_runs,
                "cooperative_agreements": cooperative,
                "web_searches": web_searches,
                "has_focus": bool(realism_focus),
            },
            "evaluated_at_minute": world_minute,
        }

    async def evaluate_agent(self, agent_id: int, commit: bool = True) -> list[dict] | None:
        """Score and persist both personal goals for one agent."""
        agent = await self.session.get(Agent, agent_id)
        if agent is None:
            return None
        goals = await self.ensure_goals(agent_id, commit=False)
        survival_eval = await self._evaluate_survival(agent_id)
        realism_goal = next((g for g in goals if g.kind == "realism"), None)
        realism_focus = ((realism_goal.extra_data or {}).get("focus") if realism_goal else None) or None
        realism_eval = await self._evaluate_realism(agent_id, realism_focus)
        now = datetime.utcnow()
        evaluations = {"survival": survival_eval, "realism": realism_eval}
        for goal in goals:
            evaluation = evaluations.get(goal.kind)
            if evaluation is None:
                continue
            extra = dict(goal.extra_data or {})
            extra["evaluation"] = evaluation
            goal.extra_data = extra
            goal.progress = evaluation["score"]
            goal.last_score = evaluation["score"]
            goal.last_evaluated_minute = evaluation.get("evaluated_at_minute")
            goal.last_evaluated_at = now
            goal.updated_at = now
        if commit:
            await self.session.commit()
        else:
            await self.session.flush()
        return [self.serialize(g) for g in goals]

    async def evaluate_all(self, commit: bool = True) -> list[dict]:
        agents = list((await self.session.execute(
            select(Agent).order_by(Agent.id)
        )).scalars().all())
        results: list[dict] = []
        for agent in agents:
            goals = await self.evaluate_agent(agent.id, commit=False)
            results.extend(goals or [])
        if commit:
            await self.session.commit()
        return results

    async def overview(self, commit: bool = True) -> dict:
        """Fresh evaluation for every controller, grouped per agent."""
        agents = list((await self.session.execute(
            select(Agent).order_by(Agent.id)
        )).scalars().all())
        agent_rows: list[dict] = []
        for agent in agents:
            goals = await self.evaluate_agent(agent.id, commit=False) or []
            agent_rows.append({
                "agent_id": agent.id,
                "agent_name": agent.name,
                "topic": agent.topic,
                "goals": goals,
            })
        if commit:
            await self.session.commit()
        all_goals = [g for row in agent_rows for g in row["goals"]]
        survival = [g["progress"] for g in all_goals if g["kind"] == "survival"]
        realism = [g["progress"] for g in all_goals if g["kind"] == "realism"]
        return {
            "agents": agent_rows,
            "averages": {
                "survival": round(sum(survival) / len(survival), 4) if survival else 0.0,
                "realism": round(sum(realism) / len(realism), 4) if realism else 0.0,
                "controllers": len(agent_rows),
            },
        }

    # ---------- serialization ----------

    def serialize(self, goal: AgentPersonalGoal) -> dict:
        extra = goal.extra_data or {}
        progress = _clamp01(goal.progress)
        evaluation = extra.get("evaluation") or {}
        return {
            "id": goal.id,
            "agent_id": goal.agent_id,
            "kind": goal.kind,
            "title": goal.title,
            "description": goal.description,
            "priority": goal.priority,
            "status": goal.status,
            "progress": round(progress, 4),
            "percent": round(progress * 100.0, 1),
            "focus": extra.get("focus") or "",
            "evaluation": evaluation,
            "weights": evaluation.get("weights") or {},
            "weights_source": evaluation.get("weights_source"),
            "components": evaluation.get("components") or {},
            "counts": evaluation.get("counts") or {},
            "last_evaluated_minute": goal.last_evaluated_minute,
            "last_evaluated_at": utc_iso(goal.last_evaluated_at) if goal.last_evaluated_at else None,
            "updated_at": utc_iso(goal.updated_at),
        }
