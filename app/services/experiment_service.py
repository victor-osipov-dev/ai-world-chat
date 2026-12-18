"""Population metrics and controlled 2..100-humans-per-controller experiments.

No resource is minted by an experiment: fresh worlds are seeded from the
curated atlas and all routine economy runs through the double-entry ledger.
"""
from __future__ import annotations

import logging
import os
import random
import shutil
import tempfile
import time
from collections import defaultdict

from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.models import (
    Agent, Human, HumanJourney, Account, Agreement, Program, ProgramVersion,
    ProgramRun, WorldEvent, SimulationState, Base,
)
from app.services.android_service import AndroidService
from app.services.ledger_service import LedgerService
from app.services.market_service import MarketService
from app.services.routine_service import FOOD_RESOURCES

logger = logging.getLogger(__name__)

TEST_TOPICS = (
    "Anthropology", "Economics", "Geography", "Biology", "History",
    "Sociology", "Mathematics", "Programming", "Psychology", "Technology",
)


def gini(values: list[float]) -> float:
    """Gini coefficient (0 = equal, 1 = one holder owns everything)."""
    vals = sorted(max(0.0, float(v)) for v in values)
    n = len(vals)
    if n == 0:
        return 0.0
    total = sum(vals)
    if total <= 1e-9:
        return 0.0
    weighted = sum((2 * (i + 1) - n - 1) * v for i, v in enumerate(vals))
    return round(weighted / (n * total), 4)


def _avg(values: list[float]) -> float:
    return round(sum(values) / len(values), 2) if values else 0.0


class ExperimentService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.ledger = LedgerService(session)

    async def metrics(self) -> dict:
        state = (await self.session.execute(select(SimulationState).limit(1))).scalar_one_or_none()
        world_minute = state.world_minute if state else 360
        from app.services.world_service import format_sim_time

        agents = list((await self.session.execute(select(Agent).order_by(Agent.id))).scalars().all())
        humans = list((await self.session.execute(select(Human).order_by(Human.id))).scalars().all())
        living = [h for h in humans if h.alive]
        dead = [h for h in humans if not h.alive]

        accounts = list((await self.session.execute(select(Account))).scalars().all())
        holdings: dict[int, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        for acc in accounts:
            bal = float(acc.balance or 0.0)
            if acc.owner_type == "human" and bal > 0:
                holdings[acc.owner_id][acc.resource_type] += bal

        living_ids = {h.id for h in living}
        food_by_human = [
            sum(holdings.get(h.id, {}).get(r, 0.0) for r in FOOD_RESOURCES) for h in living
        ]
        water_by_human = [holdings.get(h.id, {}).get("water", 0.0) for h in living]
        total_by_human = [
            sum(v for v in holdings.get(h.id, {}).values()) if h.id in living_ids else 0.0
            for h in living
        ]

        journeys = list((await self.session.execute(select(HumanJourney))).scalars().all())
        journey_status: dict[str, int] = defaultdict(int)
        for j in journeys:
            journey_status[j.status or "unknown"] += 1
        total_distance = sum(float(j.distance_km or 0.0) for j in journeys)

        agreements = list((await self.session.execute(select(Agreement))).scalars().all())
        contracts = {
            "total": len(agreements),
            "loans": {
                "total": 0, "proposed": 0, "active": 0, "overdue": 0,
                "repaid": 0, "defaulted": 0, "with_collateral": 0,
            },
            "trades": {"total": 0, "proposed": 0, "completed": 0},
            "programs": {
                "total": 0, "proposed": 0, "completed": 0, "failed": 0,
                "actions_accepted": 0, "actions_rejected": 0,
            },
            "other": 0,
        }
        for a in agreements:
            terms = a.terms or {}
            kind = terms.get("kind")
            status = str(terms.get("status") or "unknown")
            if kind == "loan":
                bucket = contracts["loans"]
                bucket["total"] += 1
                if status in bucket:
                    bucket[status] += 1
                if terms.get("collateral_resource"):
                    bucket["with_collateral"] += 1
            elif kind == "trade":
                bucket = contracts["trades"]
                bucket["total"] += 1
                if status in bucket:
                    bucket[status] += 1
            elif kind == "program":
                bucket = contracts["programs"]
                bucket["total"] += 1
                if status in bucket:
                    bucket[status] += 1
                execution = terms.get("execution") or {}
                bucket["actions_accepted"] += int(execution.get("accepted") or 0)
                bucket["actions_rejected"] += int(execution.get("rejected") or 0)
            else:
                contracts["other"] += 1

        program_count = (await self.session.execute(select(func.count(Program.id)))).scalar_one()
        version_count = (await self.session.execute(select(func.count(ProgramVersion.id)))).scalar_one()
        run_rows = (await self.session.execute(
            select(ProgramRun.status, func.count(ProgramRun.id)).group_by(ProgramRun.status)
        )).all()
        runs_by_status = {str(status): int(count) for status, count in run_rows}
        runs_total = sum(runs_by_status.values())
        runs_success = runs_by_status.get("success", 0)

        event_rows = (await self.session.execute(
            select(WorldEvent.event_type, func.count(WorldEvent.id))
            .where(WorldEvent.processed == False)
            .group_by(WorldEvent.event_type)
        )).all()
        pending_by_type = {str(t): int(c) for t, c in event_rows}
        pending_total = sum(pending_by_type.values())

        history_rows = (await self.session.execute(
            select(WorldEvent.event_type, func.count(WorldEvent.id))
            .group_by(WorldEvent.event_type)
        )).all()
        event_history = {str(t): int(c) for t, c in history_rows}
        living_ages = [float(h.age_years or 0.0) for h in living]
        demography = {
            "births": event_history.get("human_birth", 0),
            "deaths": event_history.get("human_death", 0),
            "children": sum(1 for a in living_ages if a < 15),
            "adults": sum(1 for a in living_ages if 15 <= a < 60),
            "elders": sum(1 for a in living_ages if a >= 60),
            "avg_age": _avg(living_ages),
            "pregnant": sum(
                1 for h in living
                if isinstance(h.strategic_plan, dict) and h.strategic_plan.get("pregnancy")
            ),
            "event_history": event_history,
        }
        by_id = {h.id: h for h in humans}
        couples = {
            tuple(sorted((h.id, h.spouse_id)))
            for h in humans
            if h.spouse_id and h.spouse_id in by_id and h.id < h.spouse_id
        }
        children_by_mother: dict[int, int] = defaultdict(int)
        for h in humans:
            if h.mother_id:
                children_by_mother[h.mother_id] += 1
        orphans = 0
        for h in living:
            parents = [by_id[p] for p in (h.mother_id, h.father_id) if p in by_id]
            if parents and all(not p.alive for p in parents):
                orphans += 1
        family = {
            "couples": len(couples),
            "partnered_adults": sum(1 for h in living if h.spouse_id),
            "births_with_known_parents": sum(
                1 for h in humans if h.mother_id or h.father_id
            ),
            "distinct_mothers": len(children_by_mother),
            "avg_children_per_mother": (
                round(sum(children_by_mother.values()) / len(children_by_mother), 2)
                if children_by_mother else 0.0
            ),
            "largest_sibship": max(children_by_mother.values()) if children_by_mother else 0,
            "orphans": orphans,
        }

        from app.models.models import LedgerTransaction
        tx_rows = (await self.session.execute(
            select(LedgerTransaction.kind, func.count(LedgerTransaction.id))
            .group_by(LedgerTransaction.kind)
        )).all()
        tx_by_kind = {str(kind or "unknown"): int(count) for kind, count in tx_rows}

        audit = await self.ledger.audit()

        from app.services.personal_goal_service import PersonalGoalService
        personal_goal_rows = await PersonalGoalService(self.session).evaluate_all(commit=False)
        personal_by_agent: dict[int, dict[str, float]] = defaultdict(dict)
        for row in personal_goal_rows:
            personal_by_agent[row["agent_id"]][row["kind"]] = row["progress"]
        survival_scores = [r["progress"] for r in personal_goal_rows if r["kind"] == "survival"]
        realism_scores = [r["progress"] for r in personal_goal_rows if r["kind"] == "realism"]
        android_metrics = await AndroidService(self.session).metrics()

        humans_by_controller: dict[int, list[Human]] = defaultdict(list)
        for h in humans:
            if h.controller_agent_id is not None:
                humans_by_controller[h.controller_agent_id].append(h)
        journeys_by_human = {j.human_id: j for j in journeys if j.status == "traveling"}
        controller_rows = []
        for agent in agents:
            group = humans_by_controller.get(agent.id, [])
            group_living = [h for h in group if h.alive]
            group_ids = {h.id for h in group_living}
            controller_rows.append({
                "agent_id": agent.id,
                "agent_name": agent.name,
                "living": len(group_living),
                "dead": len(group) - len(group_living),
                "avg_health": _avg([float(h.health or 0.0) for h in group_living]),
                "avg_hunger": _avg([float(h.hunger or 0.0) for h in group_living]),
                "avg_energy": _avg([float(h.energy or 0.0) for h in group_living]),
                "food_total": round(sum(
                    sum(holdings.get(h.id, {}).get(r, 0.0) for r in FOOD_RESOURCES)
                    for h in group_living
                ), 3),
                "water_total": round(sum(
                    holdings.get(h.id, {}).get("water", 0.0) for h in group_living
                ), 3),
                "traveling": sum(1 for hid, j in journeys_by_human.items() if hid in group_ids),
                "survival_score": personal_by_agent.get(agent.id, {}).get("survival", 0.0),
                "realism_score": personal_by_agent.get(agent.id, {}).get("realism", 0.0),
                "androids": android_metrics["by_controller"].get(str(agent.id), {}).get("androids", 0),
                "android_produced": android_metrics["by_controller"].get(str(agent.id), {}).get("produced", 0.0),
            })

        total_humans = len(humans)
        survival_rate = round(len(living) / total_humans, 4) if total_humans else 0.0
        return {
            "time": format_sim_time(world_minute),
            "tick_count": state.tick_count if state else 0,
            "population": {
                "total": total_humans,
                "alive": len(living),
                "dead": len(dead),
                "survival_rate": survival_rate,
                "avg_health": _avg([float(h.health or 0.0) for h in living]),
                "avg_hunger": _avg([float(h.hunger or 0.0) for h in living]),
                "avg_energy": _avg([float(h.energy or 0.0) for h in living]),
            },
            "demography": demography,
            "family": family,
            "market": await MarketService(self.session).market_metrics(),
            "androids": android_metrics,
            "controllers": controller_rows,
            "personal_goals": {
                "total": len(personal_goal_rows),
                "avg_survival": (
                    round(sum(survival_scores) / len(survival_scores), 4) if survival_scores else 0.0
                ),
                "avg_realism": (
                    round(sum(realism_scores) / len(realism_scores), 4) if realism_scores else 0.0
                ),
                "by_controller": {
                    str(agent.id): {
                        "survival": personal_by_agent.get(agent.id, {}).get("survival", 0.0),
                        "realism": personal_by_agent.get(agent.id, {}).get("realism", 0.0),
                    }
                    for agent in agents
                },
            },
            "resources": {
                "human_food_total": round(sum(food_by_human), 3),
                "human_water_total": round(sum(water_by_human), 3),
                "in_circulation_by_resource": audit.get("per_resource_in_circulation", {}),
            },
            "inequality": {
                "gini_food": gini(food_by_human),
                "gini_water": gini(water_by_human),
                "gini_total_resources": gini(total_by_human),
            },
            "economy": {
                "transactions_total": int(audit.get("transaction_count", 0)),
                "transactions_by_kind": tx_by_kind,
                "accounts": int(audit.get("account_count", 0)),
            },
            "contracts": contracts,
            "mobility": {
                "journeys_total": len(journeys),
                "traveling": journey_status.get("traveling", 0),
                "arrived": journey_status.get("arrived", 0),
                "cancelled": journey_status.get("cancelled", 0),
                "total_distance_km": round(total_distance, 1),
            },
            "institutions": {
                "programs": int(program_count),
                "program_versions": int(version_count),
                "program_runs": runs_total,
                "program_runs_by_status": runs_by_status,
                "program_success_rate": round(runs_success / runs_total, 4) if runs_total else None,
                "pending_events": pending_total,
                "pending_events_by_type": pending_by_type,
            },
            "conservation": {
                "balanced": bool(audit.get("balanced")),
                "negative_accounts": len(audit.get("negative_accounts", [])),
                "imbalanced_transactions": len(audit.get("imbalanced_transactions", [])),
            },
        }


async def run_population_experiment(pool_size: int, days: int = 7, agent_count: int = 1,
                                    random_seed: int = 42, scenario: str | None = None,
                                    settings_override: dict | None = None) -> dict:
    """Run an isolated fresh-world experiment with N humans per controller.

    `scenario` applies a `ScenarioService` preset (demography knobs etc.) to the
    fresh world before it is advanced; `settings_override` applies explicit
    values on top. Returns metrics and timing; the temporary database is
    removed afterwards.
    """
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    from app.services.scenario_service import ScenarioService
    from app.services.world_service import WorldService

    if not (settings.humans_per_controller_min <= pool_size <= settings.humans_per_controller_max):
        raise ValueError(
            f"pool_size must be between {settings.humans_per_controller_min} "
            f"and {settings.humans_per_controller_max}"
        )
    if days <= 0 or days > 365:
        raise ValueError("days must be between 1 and 365")
    if agent_count <= 0 or agent_count > 20:
        raise ValueError("agent_count must be between 1 and 20")

    random.seed(random_seed)
    tmpdir = tempfile.mkdtemp(prefix="world_exp_")
    db_path = os.path.join(tmpdir, "world.db")
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    started = time.monotonic()
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with Session() as session:
            for idx in range(agent_count):
                session.add(Agent(
                    name=f"Experiment Controller {idx + 1}",
                    topic=TEST_TOPICS[idx % len(TEST_TOPICS)],
                    knowledge="Experimental controller for population scaling.",
                    memory=[],
                ))
            await session.commit()
            ws = WorldService(session)
            seed_info = await ws.seed_world(seed_pool_size=pool_size)
            scenario_svc = ScenarioService(session)
            applied_settings: dict = {}
            if scenario:
                applied_settings.update(await scenario_svc.apply_preset(scenario))
            if settings_override:
                applied_settings.update(await scenario_svc.set_settings(settings_override))
            settings_snapshot = await scenario_svc.get_settings()
            scripted_news = ScenarioService.scripted_news(scenario) if scenario else []
            if scripted_news:
                market_svc = MarketService(session)
                await market_svc.ensure_markets()
                state = (await session.execute(
                    select(SimulationState).limit(1)
                )).scalar_one()
                for item in scripted_news:
                    await market_svc.publish_news(
                        **item, source="scenario", sim_minute=state.world_minute,
                        commit=False,
                    )
            androids_created = await AndroidService(session).ensure_scenario_androids()
            advance = await ws.advance_clock(days * 24 * 60)
            metrics = await ExperimentService(session).metrics()
        duration = time.monotonic() - started
        return {
            "config": {
                "pool_size_per_controller": pool_size,
                "agent_count": agent_count,
                "total_humans": pool_size * agent_count,
                "days": days,
                "random_seed": random_seed,
                "scenario": scenario,
                "scenario_settings": applied_settings,
                "scripted_news": len(scripted_news),
                "androids_created": len(androids_created),
                "settings": settings_snapshot,
            },
            "advance": {
                "events_created": advance.get("events_created"),
                "births": len((advance.get("demography") or {}).get("births") or []),
                "deaths": len((advance.get("demography") or {}).get("deaths") or []),
                "conceptions": len((advance.get("demography") or {}).get("conceptions") or []),
                "android_produced": (advance.get("androids") or {}).get("produced") or {},
                "android_worked_hours": (advance.get("androids") or {}).get("worked_hours") or 0.0,
            },
            "seed": seed_info,
            "errors": [],
            "duration_seconds": round(duration, 2),
            "metrics": metrics,
        }
    finally:
        await engine.dispose()
        shutil.rmtree(tmpdir, ignore_errors=True)


def _scenario_snapshot(run: dict) -> dict:
    metrics = run.get("metrics") or {}
    population = metrics.get("population") or {}
    demography = metrics.get("demography") or {}
    market = metrics.get("market") or {}
    prices = {m.get("resource"): m.get("price") for m in market.get("markets") or []}
    androids = metrics.get("androids") or {}
    android_labor = androids.get("labor_market") or {}
    return {
        "alive": population.get("alive"),
        "dead": population.get("dead"),
        "survival_rate": population.get("survival_rate"),
        "avg_health": population.get("avg_health"),
        "avg_hunger": population.get("avg_hunger"),
        "births": demography.get("births"),
        "deaths": demography.get("deaths"),
        "avg_age": demography.get("avg_age"),
        "children": demography.get("children"),
        "adults": demography.get("adults"),
        "elders": demography.get("elders"),
        "ledger_balanced": (metrics.get("conservation") or {}).get("balanced"),
        "transactions": (metrics.get("economy") or {}).get("transactions_total"),
        "food_total": (metrics.get("resources") or {}).get("human_food_total"),
        "water_total": (metrics.get("resources") or {}).get("human_water_total"),
        "market_volume": (market.get("totals") or {}).get("volume"),
        "market_trades": (market.get("totals") or {}).get("trades"),
        "active_news": (market.get("totals") or {}).get("active_news"),
        "price_food": prices.get("food"),
        "price_water": prices.get("water"),
        "price_fish": prices.get("fish"),
        "androids": androids.get("total"),
        "effective_workers": android_labor.get("effective_workers"),
        "android_share": android_labor.get("android_share"),
        "android_produced": androids.get("total_produced"),
    }


async def run_scenario_experiment(scenario: str, days: int = 7, agent_count: int = 1,
                                  random_seed: int = 42, pool_size: int = 12,
                                  settings_override: dict | None = None) -> dict:
    """Compare a scenario against the baseline on identical fresh worlds.

    Both runs use the same pool size and random seed, so differences come from
    the scenario settings (for example minimum fertility or 10x mortality).
    """
    baseline = await run_population_experiment(
        pool_size, days=days, agent_count=agent_count, random_seed=random_seed,
    )
    variant = await run_population_experiment(
        pool_size, days=days, agent_count=agent_count, random_seed=random_seed,
        scenario=scenario, settings_override=settings_override,
    )
    base_snapshot = _scenario_snapshot(baseline)
    variant_snapshot = _scenario_snapshot(variant)
    delta = {
        key: round(float(variant_snapshot[key]) - float(base_snapshot[key]), 4)
        if isinstance(base_snapshot.get(key), (int, float))
        and isinstance(variant_snapshot.get(key), (int, float))
        and not isinstance(base_snapshot.get(key), bool)
        else None
        for key in base_snapshot
    }
    return {
        "scenario": scenario,
        "config": {
            "days": days,
            "agent_count": agent_count,
            "pool_size": pool_size,
            "random_seed": random_seed,
        },
        "baseline": base_snapshot,
        "variant": variant_snapshot,
        "delta": delta,
        "runs": {"baseline": baseline, "variant": variant},
    }
