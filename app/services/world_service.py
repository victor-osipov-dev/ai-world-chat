"""World simulation core: real geography, clock, population seeding, events.

Stage 1 foundation:
- Loads curated real-world regions/deposits from data/geo/world_seed.json.
- Creates deposits as ledger accounts and mints their initial stock via genesis.
- Places the initial humans at Omo Kibish (Lower Omo Valley, Ethiopia).
- Assigns 1..N humans to each active LLM agent (controller).
- Advances simulation time and enqueues event-driven wakeups for controllers.
"""
from __future__ import annotations

import json
import logging
import random
from datetime import datetime
from pathlib import Path

from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.parameters import (
    DAYS_PER_YEAR, MINUTES_PER_DAY, MINUTES_PER_HOUR, MINUTES_PER_YEAR,
    get as param,
)
from app.models.models import (
    SimulationState, Region, ResourceDeposit, Human, HumanJourney, Agent, Account,
    WorldEvent, LedgerTransaction, EventLog,
)
from app.services.ledger_service import LedgerService, EPS
from app.services.routine_service import RoutineService, FOOD_RESOURCES
from app.services.contract_service import ContractService
from app.services.demography_service import DemographyService
from app.services.market_service import MarketService
from app.services.travel_service import TravelService, estimate_travel

logger = logging.getLogger(__name__)

SEED_PATH = Path("app/assets/geo/world_seed.json")

# Names used for humans added to a settlement after the curated initial roster.
_HUMAN_NAME_POOL = (
    "Adwoa", "Akello", "Amara", "Asha", "Ayana", "Binta", "Chidi", "Dalu", "Desta",
    "Eshe", "Femi", "Gathoni", "Hadi", "Imani", "Jabari", "Jelani", "Kamau", "Kendi",
    "Kito", "Lulu", "Makena", "Mosi", "Mumbi", "Nali", "Nia", "Nuru", "Ochieng",
    "Omondi", "Rehema", "Sefu", "Selam", "Tafari", "Tamu", "Thabo", "Wanjiru", "Zola",
    "Zuberi", "Amani", "Baraka", "Dalila", "Ekwueme", "Faraji", "Gumede", "Hassan",
    "Idowu", "Jamila", "Kofi", "Lindiwe", "Malaika", "Nzinga", "Obi", "Penda",
    "Rudo", "Sanaa", "Tendai", "Uzoma", "Wema", "Yaa", "Zuri", "Chiamaka",
)


def format_sim_time(world_minute: int) -> dict:
    world_minute = max(0, int(world_minute or 0))
    year = world_minute // MINUTES_PER_YEAR + 1
    rem = world_minute % MINUTES_PER_YEAR
    day = rem // MINUTES_PER_DAY + 1
    hour = (rem % MINUTES_PER_DAY) // MINUTES_PER_HOUR
    minute = rem % MINUTES_PER_HOUR
    return {
        "world_minute": world_minute,
        "year": year,
        "day": day,
        "hour": hour,
        "minute": minute,
        "label": f"Year {year}, Day {day}, {hour:02d}:{minute:02d}",
    }


def load_seed() -> dict:
    if not SEED_PATH.exists():
        return {}
    return json.loads(SEED_PATH.read_text(encoding="utf-8"))


class WorldService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.ledger = LedgerService(session)
        self.seed = load_seed()

    # ---------- state / clock ----------

    async def get_state_row(self) -> SimulationState:
        result = await self.session.execute(select(SimulationState).limit(1))
        state = result.scalar_one_or_none()
        if state is None:
            start_minute = int((self.seed.get("calendar") or {}).get("start_minute", 360))
            state = SimulationState(world_minute=start_minute, tick_count=0)
            self.session.add(state)
            await self.session.flush()
        return state

    # ---------- seeding ----------

    async def seed_world(self, seed_pool_size: int | None = None) -> dict:
        """Idempotently seed regions, deposits, humans and starting inventories.

        When `seed_pool_size` (or settings.seed_pool_size) is 2..100 on a fresh
        population, every active controller starts with exactly that many humans.
        Otherwise the curated 12-person roster is distributed round-robin.
        """
        pool_size = int(seed_pool_size if seed_pool_size is not None else settings.seed_pool_size or 0)
        if pool_size and not (settings.humans_per_controller_min <= pool_size <= settings.humans_per_controller_max):
            raise ValueError(
                f"seed_pool_size must be between {settings.humans_per_controller_min} "
                f"and {settings.humans_per_controller_max} (got {pool_size})"
            )
        state = await self.get_state_row()
        origin = self.seed.get("origin") or {}
        created = {"regions": 0, "deposits": 0, "humans": 0, "controllers_created": 0}
        if not self.seed:
            await self.session.commit()
            return created
        from app.services.personal_goal_service import PersonalGoalService
        personal_goals = PersonalGoalService(self.session)

        regions_by_code: dict[str, Region] = {}
        existing_regions = {
            r.code: r for r in (await self.session.execute(select(Region))).scalars().all()
        }
        for data in self.seed.get("regions", []):
            region = existing_regions.get(data["code"])
            if region is None:
                region = Region(
                    code=data["code"],
                    name=data["name"],
                    continent=data.get("continent", ""),
                    country=data.get("country", ""),
                    lat=float(data["lat"]),
                    lon=float(data["lon"]),
                    biome=data.get("biome", ""),
                    description=data.get("description", ""),
                    water_access=float(data.get("water_access", 0.0)),
                    fertility=float(data.get("fertility", 0.0)),
                    source=data.get("source", ""),
                )
                self.session.add(region)
                await self.session.flush()
                created["regions"] += 1
            regions_by_code[data["code"]] = region

        existing_deposit_names = {
            d.name for d in (await self.session.execute(select(ResourceDeposit))).scalars().all()
        }
        for data in self.seed.get("deposits", []):
            if data["name"] in existing_deposit_names:
                continue
            region = regions_by_code.get(data["region_code"])
            if region is None:
                continue
            deposit = ResourceDeposit(
                region_id=region.id,
                name=data["name"],
                resource_type=data["resource_type"],
                unit=data.get("unit", "unit"),
                initial_quantity=float(data["initial_quantity"]),
                renewable=bool(data.get("renewable", False)),
                regen_per_day=float(data.get("regen_per_day", 0.0)),
                lat=float(data.get("lat", region.lat)),
                lon=float(data.get("lon", region.lon)),
                real_world_place=data.get("real_world_place", ""),
                source=data.get("source", ""),
            )
            self.session.add(deposit)
            await self.session.flush()
            # Deposit stock is an account; initial stock is minted once via genesis.
            await self.ledger.genesis(
                "deposit", deposit.id, deposit.resource_type,
                deposit.initial_quantity, deposit.unit,
                description=f"Initial stock: {deposit.name}",
                sim_minute=state.world_minute,
            )
            created["deposits"] += 1

        initial_humans = self.seed.get("initial_humans") or []
        human_count = (await self.session.execute(select(func.count(Human.id)))).scalar_one()
        if human_count == 0 and (initial_humans or pool_size):
            agents = await self._ensure_controllers()
            origin_region = regions_by_code.get(origin.get("region_code", "omo_kibish"))
            ox = float(origin.get("lat", origin_region.lat if origin_region else 5.35))
            oy = float(origin.get("lon", origin_region.lon if origin_region else 35.80))
            default_schedule = self.seed.get("default_schedule") or []
            start_inv = self.seed.get("starting_inventory") or {}
            total = len(agents) * pool_size if pool_size else len(initial_humans)
            existing_names = {
                h.name for h in (await self.session.execute(select(Human))).scalars().all()
            }
            for idx in range(total):
                controller = agents[idx % len(agents)]
                if idx < len(initial_humans):
                    data = initial_humans[idx]
                    human = Human(
                        name=data["name"],
                        controller_agent_id=controller.id,
                        region_id=origin_region.id if origin_region else None,
                        lat=round(ox + random.uniform(-0.05, 0.05), 5),
                        lon=round(oy + random.uniform(-0.05, 0.05), 5),
                        sex=data.get("sex", "unknown"),
                        age_years=float(data.get("age_years", 20.0)),
                        alive=True,
                        health=100.0,
                        hunger=20.0,
                        energy=100.0,
                        skills=data.get("skills") or {},
                        strategic_plan={
                            "goal_survive": 1.0,
                            "goal_realism": 1.0,
                            "summary": "Survive in the Lower Omo Valley and help build a realistic society.",
                        },
                        schedule=default_schedule,
                        # May be negative: the simulation starts in Year 1 but
                        # seeded adults were already born before it began, and
                        # an exact birth minute keeps their age correct.
                        birth_minute=state.world_minute - int(data.get("age_years", 20) * MINUTES_PER_YEAR),
                        next_wake_minute=state.world_minute + 60 + (idx % 4) * 60,
                    )
                    self.session.add(human)
                    await self.session.flush()
                    for res, inv in start_inv.items():
                        await self.ledger.genesis(
                            "human", human.id, res, float(inv["amount"]),
                            inv.get("unit", "unit"),
                            description=f"Starting inventory for {human.name}",
                            sim_minute=state.world_minute,
                        )
                    existing_names.add(human.name)
                    created["humans"] += 1
                else:
                    # Extra humans for larger pool experiments: provisioned from
                    # real local deposits through the ledger (never minted).
                    await self.spawn_human(
                        controller.id,
                        region_code=origin_region.code if origin_region else None,
                        schedule=default_schedule,
                        existing_names=existing_names,
                    )
                    created["humans"] += 1

        from app.services.culture_service import CultureService
        await CultureService(self.session).seed_all(state.world_minute)
        await personal_goals.ensure_all(commit=False)
        state.updated_at = datetime.utcnow()
        await self.session.commit()
        if any(created.values()):
            logger.info("World seeded: %s", created)
        return created

    async def _ensure_controllers(self) -> list[Agent]:
        agents = list((await self.session.execute(
            select(Agent).where(Agent.is_active == True).order_by(Agent.id)
        )).scalars().all())
        if agents:
            return agents
        # Fresh database: create a single default controller agent so the world starts.
        from app.services.agent_service import AgentService
        svc = AgentService(self.session)
        agent = await svc.create_agent(name="Omo Elder", topic="Anthropology")
        return [agent]

    # ---------- population pools / spawning ----------

    @staticmethod
    def _pick_human_name(existing_names: set[str]) -> str:
        candidates = [n for n in _HUMAN_NAME_POOL if n not in existing_names]
        if candidates:
            return random.choice(candidates)
        base_idx = len(existing_names)
        n = base_idx + 1
        while True:
            candidate = f"Omo Settler {n}"
            if candidate not in existing_names:
                return candidate
            n += 1

    async def spawn_human(self, controller_agent_id: int | None,
                          name: str | None = None,
                          region_code: str | None = None,
                          provision: bool = True,
                          schedule: list | None = None,
                          skills: dict | None = None,
                          sex: str | None = None,
                          age_years: float | None = None,
                          existing_names: set[str] | None = None,
                          sim_minute: int | None = None) -> Human:
        """Add a human to the world. No commit.

        If `provision` is True, basic food/water are extracted from real local
        deposits through the ledger (never minted from the world source).
        `sim_minute` overrides the clock used for the birth date, wakeups and
        provisioning (demography passes the minute of the birth event).
        """
        if existing_names is None:
            existing_names = {
                h.name for h in (await self.session.execute(select(Human))).scalars().all()
            }
        if controller_agent_id is not None:
            controller = await self.session.get(Agent, controller_agent_id)
            if not controller:
                raise ValueError(f"Controller agent {controller_agent_id} not found")
            current = (await self.session.execute(
                select(func.count(Human.id)).where(
                    Human.controller_agent_id == controller_agent_id,
                    Human.alive == True,
                )
            )).scalar_one()
            if current >= settings.humans_per_controller_max:
                raise ValueError(
                    f"Controller {controller.name} already has the maximum of "
                    f"{settings.humans_per_controller_max} living humans"
                )

        if name is not None:
            name = name.strip()
            if not name:
                raise ValueError("Human name cannot be empty")
            if name in existing_names:
                raise ValueError(f"A human named '{name}' already exists")
        else:
            name = self._pick_human_name(existing_names)

        regions = list((await self.session.execute(select(Region).order_by(Region.id))).scalars().all())
        region = None
        if region_code:
            region = next((r for r in regions if r.code == region_code), None)
            if region is None:
                region = next((r for r in regions if r.code.lower() == region_code.lower()), None)
            if region is None:
                raise ValueError(f"Region '{region_code}' not found")
        else:
            origin_code = (self.seed.get("origin") or {}).get("region_code", "omo_kibish")
            region = next((r for r in regions if r.code == origin_code), regions[0] if regions else None)

        state = await self.get_state_row()
        minute = int(sim_minute) if sim_minute is not None else state.world_minute
        if sex is None:
            sex = random.choice(("female", "male"))
        if age_years is None:
            age_years = round(random.uniform(
                float(param("world.adult_age_min")),
                float(param("world.adult_age_max")),
            ), 1)
        if skills is None:
            skills = {
                "foraging": round(random.uniform(0.35, 0.65), 2),
                "hunting": round(random.uniform(0.25, 0.55), 2),
                "toolmaking": round(random.uniform(0.3, 0.6), 2),
            }
        if schedule is None:
            schedule = self.seed.get("default_schedule") or []

        lat = round((region.lat if region else 5.35) + random.uniform(-0.05, 0.05), 5)
        lon = round((region.lon if region else 35.80) + random.uniform(-0.05, 0.05), 5)
        human = Human(
            name=name,
            controller_agent_id=controller_agent_id,
            region_id=region.id if region else None,
            lat=lat,
            lon=lon,
            sex=sex,
            age_years=float(age_years),
            alive=True,
            health=100.0,
            hunger=20.0,
            energy=100.0,
            skills=dict(skills),
            strategic_plan={
                "goal_survive": 1.0,
                "goal_realism": 1.0,
                "summary": "Survive with the group and help build a realistic society.",
            },
            schedule=list(schedule) if isinstance(schedule, list) else [],
            birth_minute=minute - int(float(age_years) * MINUTES_PER_YEAR),
            next_wake_minute=minute + random.randint(
                int(param("world.wake_min_minutes")),
                int(param("world.wake_max_minutes")),
            ),
        )
        self.session.add(human)
        await self.session.flush()
        existing_names.add(human.name)
        from app.services.culture_service import CultureService
        await CultureService(self.session).ensure_initial_traits(human, minute)

        provisioned: dict[str, float] = {}
        if provision and region is not None:
            local_deposits = list((await self.session.execute(
                select(ResourceDeposit).where(ResourceDeposit.region_id == region.id)
            )).scalars().all())
            if local_deposits:
                provisioned = await self._provision_new_human(
                    human, local_deposits, minute,
                )

        self.session.add(EventLog(
            event_type="human_spawned",
            agent_id=controller_agent_id,
            payload={
                "human_id": human.id,
                "human_name": human.name,
                "controller_agent_id": controller_agent_id,
                "region_id": region.id if region else None,
                "region_code": region.code if region else None,
                "provisioned": provisioned,
            },
        ))
        await self.session.flush()
        return human

    async def _provision_new_human(self, human: Human, local_deposits: list[ResourceDeposit],
                                   sim_minute: int) -> dict[str, float]:
        """Move basic starter supplies from local deposits to a new human via ledger."""
        provisioned: dict[str, float] = {}

        async def extract(resource_types: tuple[str, ...], amount: float) -> float:
            remaining = amount
            for res in resource_types:
                if remaining <= EPS:
                    break
                dep = next((d for d in local_deposits if d.resource_type == res), None)
                if dep is None:
                    continue
                src = await self.ledger.find_account("deposit", dep.id, res)
                if not src or (src.balance or 0.0) <= EPS:
                    continue
                take = min(remaining, src.balance)
                if take <= EPS:
                    continue
                dst = await self.ledger.get_or_create_account("human", human.id, res, dep.unit)
                await self.ledger.transfer(
                    src.id, dst.id, take, kind="extraction",
                    description=f"New settler provision: {human.name} receives {res} from {dep.name}",
                    initiator_agent_id=human.controller_agent_id,
                    sim_minute=sim_minute,
                    meta={"reason": "settler_provision", "human_id": human.id, "deposit_id": dep.id},
                )
                provisioned[res] = round(provisioned.get(res, 0.0) + take, 6)
                remaining -= take
            return amount - remaining

        await extract(("water",), float(param("world.settler_water_liters")))
        await extract(FOOD_RESOURCES, float(param("world.settler_food_kg")))
        return provisioned

    async def set_controller_pool_size(self, agent_id: int, target: int) -> dict:
        """Grow a controller's living human pool to `target` (2..100).

        Living humans are never removed; reducing below the current living
        count is rejected. Added humans are provisioned from local deposits
        through the ledger, so conservation invariants hold.
        """
        target = int(target)
        if not (settings.humans_per_controller_min <= target <= settings.humans_per_controller_max):
            raise ValueError(
                f"target must be between {settings.humans_per_controller_min} "
                f"and {settings.humans_per_controller_max}"
            )
        agent = await self.session.get(Agent, agent_id)
        if not agent:
            raise ValueError(f"Controller agent {agent_id} not found")
        living = list((await self.session.execute(
            select(Human).where(
                Human.controller_agent_id == agent_id,
                Human.alive == True,
            ).order_by(Human.id)
        )).scalars().all())
        current = len(living)
        if target < current:
            raise ValueError(
                f"Controller {agent.name} already has {current} living humans; "
                "living humans cannot be removed"
            )
        existing_names = {
            h.name for h in (await self.session.execute(select(Human))).scalars().all()
        }
        spawned: list[dict] = []
        for _ in range(target - current):
            human = await self.spawn_human(agent_id, existing_names=existing_names)
            spawned.append({"id": human.id, "name": human.name})
        await self.session.commit()
        return {
            "ok": True,
            "agent_id": agent_id,
            "agent_name": agent.name,
            "previous": current,
            "target": target,
            "spawned": spawned,
            "living_humans": target,
        }

    # ---------- clock advancing / events ----------

    async def advance_clock(self, minutes: int) -> dict:
        if minutes <= 0:
            raise ValueError("minutes must be positive")
        state = await self.get_state_row()
        delta = int(minutes)
        start_minute = state.world_minute
        end_minute = start_minute + delta
        state.world_minute = end_minute
        state.tick_count = (state.tick_count or 0) + 1
        state.updated_at = datetime.utcnow()

        # Renewable resource regeneration through the ledger (world_source -> deposit).
        days = delta / MINUTES_PER_DAY
        if days > 0:
            deposits = list((await self.session.execute(
                select(ResourceDeposit).where(ResourceDeposit.renewable == True)
            )).scalars().all())
            for deposit in deposits:
                amount = round((deposit.regen_per_day or 0.0) * days, 6)
                if amount < 0.001:
                    continue
                acc = await self.ledger.find_account("deposit", deposit.id, deposit.resource_type)
                if acc:
                    await self.ledger.regenerate(
                        acc.id, amount,
                        description=f"Natural regeneration: {deposit.name}",
                        sim_minute=end_minute,
                    )

        # Automatic routine resolution (no LLM): sleep, eating, foraging, hunting, health.
        routine = await RoutineService(self.session).simulate(start_minute, end_minute)
        information_observed: list[dict] = []
        if routine["steps"]:
            self.session.add(EventLog(
                event_type="routine_simulation",
                payload={
                    "from_minute": start_minute,
                    "to_minute": end_minute,
                    "steps": routine["steps"],
                    "gathered": routine["gathered"],
                    "consumed": routine["consumed"],
                    "deaths": routine["deaths"],
                    "arrivals": routine.get("arrivals", []),
                },
            ))
            from app.services.information_service import InformationService
            information_observed = await InformationService(
                self.session
            ).auto_observe(end_minute)

        contract_svc = ContractService(self.session)
        overdue_loans = await contract_svc.process_due_loans(end_minute)
        defaulted_loans = contract_svc.last_defaulted_count
        created_events = await self.enqueue_due_human_wakes(end_minute)

        # Ageing, mortality, conception, gestation and birth (no LLM). Births go
        # through spawn_human, so they are provisioned via the ledger.
        demography = await DemographyService(self.session).simulate(start_minute, end_minute)
        if demography["births"] or demography["deaths"]:
            self.session.add(EventLog(
                event_type="demography_simulation",
                payload={
                    "from_minute": start_minute,
                    "to_minute": end_minute,
                    "births": demography["births"],
                    "deaths": demography["deaths"],
                    "conceptions": demography["conceptions"],
                },
            ))

        # Market repricing: only the order book / executed trades move prices;
        # news is informational and never changes a price by itself.
        market = await MarketService(self.session).advance(end_minute)

        # Scheduled production: complete operations whose scheduled end has
        # been reached, applying their ledger effects and settling contracts.
        from app.services.production_service import ProductionService
        production = await ProductionService(self.session).process_due_operations(
            end_minute
        )
        # Delegated production contracts past their deadline breach and refund.
        from app.services.contract_service import ContractService as _CS
        contract_svc = _CS(self.session)
        production_contracts = await contract_svc.expire_production_contracts(
            end_minute
        )
        await self.session.commit()
        return {
            "state": state,
            "events_created": created_events,
            "routine": routine,
            "information_observed": information_observed,
            "overdue_loans": overdue_loans,
            "defaulted_loans": defaulted_loans,
            "demography": demography,
            "market": market,
            "production": production,
            "production_contracts": production_contracts,
        }

    async def enqueue_due_human_wakes(self, world_minute: int) -> int:
        humans = list((await self.session.execute(
            select(Human).where(
                Human.alive == True,
                Human.next_wake_minute <= world_minute,
                Human.controller_agent_id.isnot(None),
            )
        )).scalars().all())
        if not humans:
            return 0
        all_humans = {
            h.id: h for h in (await self.session.execute(select(Human))).scalars().all()
        }
        weaning_age = float(param("human.weaning_age_years"))
        eat_hunger = float(param("human.eat_hunger_threshold"))
        balances_cache: dict[int, dict] = {}

        async def balances_for(human_id: int) -> dict:
            if human_id not in balances_cache:
                balances_cache[human_id] = await self.ledger.account_balances(
                    "human", human_id
                )
            return balances_cache[human_id]

        def food_of(inv: dict) -> float:
            return sum(
                float((inv.get(res) or {}).get("balance", 0.0) or 0.0)
                for res in FOOD_RESOURCES
            )

        def water_of(inv: dict) -> float:
            return float((inv.get("water") or {}).get("balance", 0.0) or 0.0)

        count = 0
        for human in humans:
            inv = await balances_for(human.id)
            own_food = food_of(inv)
            own_water = water_of(inv)
            # Dependent children eat and drink from living co-located parents,
            # so their effective household stock includes those providers.
            support_ids = [human.id]
            if float(human.age_years or 0.0) < weaning_age:
                for parent_id in (human.mother_id, human.father_id):
                    parent = all_humans.get(parent_id)
                    if (
                        parent is not None and parent.alive
                        and parent.id not in support_ids
                        and (human.region_id is None or parent.region_id == human.region_id)
                    ):
                        support_ids.append(parent.id)
            food_total = own_food
            water_total = own_water
            for support_id in support_ids[1:]:
                support_inv = await balances_for(support_id)
                food_total += food_of(support_inv)
                water_total += water_of(support_inv)
            hunger = float(human.hunger or 0.0)
            health = float(human.health or 100.0)
            critical = False
            reason = "scheduled_checkpoint"
            if hunger >= 70:
                reason = "hunger"
                critical = True
            elif health <= 60:
                reason = "health"
                critical = True
            elif food_total < 1.0 and hunger >= eat_hunger:
                # Low stock alone is normal for foragers eating just-in-time
                # and for children fed directly by parents. Only escalate when
                # the person is actually getting hungry as well.
                reason = "low_food"
                critical = True
            elif water_total < 1.0:
                reason = "low_water"
                critical = True
            self.session.add(WorldEvent(
                event_type="human_wake",
                sim_minute=world_minute,
                target_agent_id=human.controller_agent_id,
                human_id=human.id,
                payload={
                    "human_name": human.name,
                    "human_id": human.id,
                    "reason": reason,
                    "hunger": round(hunger, 2),
                    "health": round(health, 2),
                    "food": round(food_total, 2),
                    "water": round(water_total, 2),
                    "own_food": round(own_food, 2),
                    "own_water": round(own_water, 2),
                    "energy": round(human.energy or 0.0, 2),
                },
                wake_controller=True,
                processed=False,
            ))
            # Critical events wake the controller sooner (2h) than routine checkpoints (8h).
            human.next_wake_minute = world_minute + (2 * MINUTES_PER_HOUR if critical else 8 * MINUTES_PER_HOUR)
            count += 1
        return count

    async def due_controller_ids(self, world_minute: int) -> list[int]:
        """Controllers that have unprocessed wake events at or before world_minute."""
        rows = (await self.session.execute(
            select(WorldEvent.target_agent_id).where(
                WorldEvent.processed == False,
                WorldEvent.wake_controller == True,
                WorldEvent.sim_minute <= world_minute,
                WorldEvent.target_agent_id.isnot(None),
            ).distinct()
        )).scalars().all()
        return [int(a) for a in rows if a is not None]

    async def mark_events_processed(self, agent_id: int, world_minute: int) -> int:
        events = list((await self.session.execute(
            select(WorldEvent).where(
                WorldEvent.processed == False,
                WorldEvent.target_agent_id == agent_id,
                WorldEvent.sim_minute <= world_minute,
            )
        )).scalars().all())
        for ev in events:
            ev.processed = True
        return len(events)

    # ---------- read APIs ----------

    async def snapshot(self) -> dict:
        state = await self.get_state_row()
        origin = self.seed.get("origin") or {}
        agents = list((await self.session.execute(select(Agent).order_by(Agent.id))).scalars().all())
        humans = list((await self.session.execute(select(Human).order_by(Human.id))).scalars().all())
        regions = list((await self.session.execute(select(Region).order_by(Region.id))).scalars().all())
        deposits = list((await self.session.execute(select(ResourceDeposit).order_by(ResourceDeposit.id))).scalars().all())

        deposit_accounts = {
            (a.owner_id, a.resource_type): a
            for a in (await self.session.execute(
                select(Account).where(Account.owner_type == "deposit")
            )).scalars().all()
        }
        deposit_rows = []
        for d in deposits:
            acc = deposit_accounts.get((d.id, d.resource_type))
            deposit_rows.append({
                "id": d.id,
                "name": d.name,
                "region_id": d.region_id,
                "resource_type": d.resource_type,
                "unit": d.unit,
                "initial_quantity": d.initial_quantity,
                "remaining": round(acc.balance, 6) if acc else 0.0,
                "account_id": acc.id if acc else None,
                "renewable": d.renewable,
                "regen_per_day": d.regen_per_day,
                "lat": d.lat,
                "lon": d.lon,
                "real_world_place": d.real_world_place,
                "source": d.source,
            })

        by_controller: dict[int, list[Human]] = {}
        for h in humans:
            if h.controller_agent_id is not None:
                by_controller.setdefault(h.controller_agent_id, []).append(h)
        controller_rows = []
        for a in agents:
            hs = by_controller.get(a.id, [])
            controller_rows.append({
                "agent_id": a.id,
                "agent_name": a.name,
                "topic": a.topic,
                "human_count": len(hs),
                "human_names": [h.name for h in hs],
            })

        audit = await self.ledger.audit()
        pending_events = (await self.session.execute(
            select(func.count(WorldEvent.id)).where(WorldEvent.processed == False)
        )).scalar_one()

        return {
            "time": format_sim_time(state.world_minute),
            "tick_count": state.tick_count,
            "origin": origin,
            "attribution": self.seed.get("attribution", {}),
            "counts": {
                "regions": len(regions),
                "deposits": len(deposits),
                "humans": len(humans),
                "controllers": len(agents),
                "pending_events": pending_events,
            },
            "controllers": controller_rows,
            "conservation": audit,
            "regions": [
                {
                    "id": r.id, "code": r.code, "name": r.name,
                    "continent": r.continent, "country": r.country,
                    "lat": r.lat, "lon": r.lon, "biome": r.biome,
                    "water_access": r.water_access, "fertility": r.fertility,
                    "description": r.description, "source": r.source,
                }
                for r in regions
            ],
            "deposits": deposit_rows,
            "humans": await self._human_dicts(humans),
            "journeys": [
                {
                    "id": j.id, "human_id": j.human_id,
                    "from_region_id": j.from_region_id,
                    "to_region_id": j.to_region_id,
                    "depart_minute": j.depart_minute,
                    "arrive_minute": j.arrive_minute,
                    "distance_km": j.distance_km,
                    "status": j.status, "reason": j.reason,
                }
                for j in (await self.session.execute(
                    select(HumanJourney).order_by(HumanJourney.id.desc()).limit(50)
                )).scalars().all()
            ],
            "agreements": await ContractService(self.session).list_agreements(30),
        }

    async def _human_dicts(self, humans: list[Human]) -> list[dict]:
        out = []
        travel = TravelService(self.session)
        regions = {
            r.id: r for r in (await self.session.execute(select(Region))).scalars().all()
        }
        active = {j.human_id: j for j in await travel.active_journeys([h.id for h in humans])}
        for h in humans:
            inv = await self.ledger.account_balances("human", h.id)
            journey = active.get(h.id)
            journey_row = None
            if journey:
                to_region = regions.get(journey.to_region_id)
                journey_row = {
                    "id": journey.id,
                    "to_region_id": journey.to_region_id,
                    "to_region_name": to_region.name if to_region else None,
                    "to_region_code": to_region.code if to_region else None,
                    "depart_minute": journey.depart_minute,
                    "arrive_minute": journey.arrive_minute,
                    "distance_km": journey.distance_km,
                    "status": journey.status,
                    "reason": journey.reason,
                }
            out.append({
                "id": h.id, "name": h.name,
                "controller_agent_id": h.controller_agent_id,
                "region_id": h.region_id,
                "region_name": regions[h.region_id].name if h.region_id in regions else None,
                "region_code": regions[h.region_id].code if h.region_id in regions else None,
                "lat": h.lat, "lon": h.lon,
                "sex": h.sex, "age_years": h.age_years,
                "mother_id": h.mother_id, "father_id": h.father_id,
                "spouse_id": h.spouse_id,
                "alive": h.alive, "health": h.health,
                "hunger": h.hunger, "energy": h.energy,
                "skills": h.skills or {},
                "profession": h.profession or "",
                "practice": h.practice or {},
                "strategic_plan": h.strategic_plan or {},
                "schedule": h.schedule or [],
                "next_wake_minute": h.next_wake_minute,
                "journey": journey_row,
                "inventory": inv,
            })
        return out

    async def list_humans(self, controller_agent_id: int | None = None) -> list[dict]:
        q = select(Human).order_by(Human.id)
        if controller_agent_id is not None:
            q = q.where(Human.controller_agent_id == controller_agent_id)
        humans = list((await self.session.execute(q)).scalars().all())
        return await self._human_dicts(humans)

    async def map_geojson(self, layer: str = "land") -> dict:
        files = {
            "land": "app/assets/geo/ne_50m_land.geojson",
            "land_110m": "app/assets/geo/ne_110m_land.geojson",
            "lakes": "app/assets/geo/ne_50m_lakes.geojson",
            "rivers": "app/assets/geo/ne_50m_rivers_lake_centerlines.geojson",
            "countries": "app/assets/geo/ne_110m_admin_0_countries.geojson",
        }
        path = Path(files.get(layer, ""))
        if not path.exists():
            raise FileNotFoundError(layer)
        return json.loads(path.read_text(encoding="utf-8"))

    async def ledger_audit(self) -> dict:
        return await self.ledger.audit()
