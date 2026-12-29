"""Stage 40 tests: remove prompt/startup protocol theater, report complete
objective observations, and score only grounded ledger/production effects."""
import asyncio
import os

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models.models import (
    Account, Agent, Base, EventLog, Human, LedgerTransaction, ProductionGoal,
    ProgramRun, SimulationState, WorldEvent, WorldGoal,
)
from app.services.agent_service import AgentService
from app.services.event_journal_service import (
    EventJournalService, format_world_event,
)
from app.services.ledger_service import LedgerService
from app.services.market_service import MarketService
from app.services.personal_goal_service import (
    FOOD_SECURE_THRESHOLD, WATER_SECURE_THRESHOLD, PersonalGoalService,
)
from app.services.program_service import ProgramService
from app.services.routine_service import FOOD_RESOURCES
from app.services.world_service import WorldService


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="stage40.db", pool_size=None):
    db = os.path.join(tmp_path, name)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    s = Session()
    s.add(Agent(id=1, name="Controller One", topic="Anthropology", knowledge="k", memory=[]))
    await s.commit()
    await WorldService(s).seed_world(seed_pool_size=pool_size)
    humans = list((await s.execute(
        select(Human).where(Human.controller_agent_id == 1).order_by(Human.id)
    )).scalars().all())
    state = (await s.execute(select(SimulationState).limit(1))).scalar_one()
    return engine, s, humans, state


def test_prompt_has_no_mandatory_goal_cycle_and_no_auto_goals(tmp_path):
    async def scenario():
        engine, s, humans, state = await _setup(tmp_path, "neutral.db")
        try:
            svc = AgentService(s)
            # No shared project rows -> no goals block and no auto-created tasks.
            assert await svc._goals_block() == ""
            assert len(list((await s.execute(
                select(WorldGoal)
            )).scalars().all())) == 0
            assert not hasattr(svc, "_ensure_min_goals")

            # Completing a user-created shared note does not force new goals.
            goal = await svc.add_goal("Document local well levels", created_by=0)
            await svc.set_goal_status(goal.id, "done")
            active = list((await s.execute(
                select(WorldGoal).where(WorldGoal.status == "active")
            )).scalars().all())
            assert active == []
            notes = await svc._goals_block()
            assert "optional background" in notes
            assert "Document local well levels" in notes
            assert "MUST" not in notes and "GOAL ADD" not in notes

            agent = await s.get(Agent, 1)
            context = await svc.build_context(agent, [])
            prompt = context[0]["content"]
            assert "No fixed agenda, project list or reply script is required" in prompt
            assert "YOUR TWO PRIMARY GOALS" not in prompt
            assert "INCREASE REALISM" not in prompt
            assert "GOAL CYCLE is REQUIRED" not in prompt
            assert "SHARED ACTIVE PROJECTS that everyone" not in prompt
            assert "[GOAL ADD]" not in prompt
            assert "[WEB SEARCH]" not in prompt
            assert "You MUST use [WEB SEARCH]" not in prompt
            assert "reprices the markets" not in prompt
            assert "news is informational only" in prompt.lower() or (
                "informational only; does not set prices" in prompt.lower()
            )
            # No hidden random nudge constants remain.
            import app.services.agent_service as mod
            for name in ("GOAL_NUDGE", "IDENTITY_NUDGE", "GOAL_ACTION_NUDGE",
                         "FALLBACK_GOALS", "MIN_ACTIVE_GOALS"):
                assert not hasattr(mod, name)

            # News is shown as informational and does not reprice by itself.
            before = await MarketService(s).get_market("food")
            price_before = float(before.price or 0.0)
            await MarketService(s).publish_news(
                "A dry wind crossed the valley", resource_type="food",
                sentiment=-0.8, magnitude=-0.9,
            )
            after = await MarketService(s).get_market("food")
            assert float(after.price or 0.0) == price_before
            market_block = await svc._market_block()
            assert "informational only; does not set prices" in market_block
            assert "A dry wind crossed the valley" in market_block
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_group_aggregate_covers_all_humans_beyond_first_twenty(tmp_path):
    async def scenario():
        engine, s, humans, state = await _setup(
            tmp_path, "aggregate.db", pool_size=25
        )
        try:
            assert len(humans) == 25
            ledger = LedgerService(s)
            last = humans[-1]
            last.health, last.hunger, last.energy = 20.0, 80.0, 40.0
            # Empty the last human's food and water accounts so it also affects
            # aggregate stock and secure counts.
            for resource in (*FOOD_RESOURCES, "water"):
                acc = await ledger.find_account("human", last.id, resource)
                if acc and float(acc.balance or 0.0) > 0:
                    await ledger.consume(
                        acc.id, float(acc.balance),
                        description="stage40 test drain",
                        sim_minute=state.world_minute,
                    )
            await s.commit()

            agent = await s.get(Agent, 1)
            block = await AgentService(s)._simulation_block(agent)
            assert "GROUP AGGREGATE (all 25 living of 25 controlled" in block
            assert "more living humans; the GROUP AGGREGATE above covers all of them" in block
            # Only the first 20 are listed individually, but aggregates include all 25.
            listed = [line for line in block.splitlines() if line.startswith("- ") and "inventory:" in line]
            assert len(listed) == 20
            assert last.name not in "\n".join(listed)

            balances: dict[tuple[int, str], float] = {}
            accounts = list((await s.execute(
                select(Account).where(
                    Account.owner_type == "human",
                    Account.owner_id.in_([h.id for h in humans]),
                )
            )).scalars().all())
            for acc in accounts:
                balances[(acc.owner_id, acc.resource_type)] = float(acc.balance or 0.0)
            food_total = sum(
                balances.get((h.id, r), 0.0) for h in humans for r in FOOD_RESOURCES
            )
            water_total = sum(balances.get((h.id, "water"), 0.0) for h in humans)
            food_secure = sum(
                1 for h in humans
                if sum(balances.get((h.id, r), 0.0) for r in FOOD_RESOURCES)
                >= FOOD_SECURE_THRESHOLD
            )
            water_secure = sum(
                1 for h in humans
                if balances.get((h.id, "water"), 0.0) >= WATER_SECURE_THRESHOLD
            )
            avg_health = (24 * 100.0 + 20.0) / 25.0
            avg_hunger = (24 * 20.0 + 80.0) / 25.0
            avg_energy = (24 * 100.0 + 40.0) / 25.0
            assert f"food {food_total:.2f}" in block
            assert f"water {water_total:.2f}" in block
            assert f"avg health {avg_health:.1f}" in block
            assert f"avg hunger {avg_hunger:.1f}" in block
            assert f"avg energy {avg_energy:.1f}" in block
            assert f"food-secure {food_secure}/25" in block
            assert f"water-secure {water_secure}/25" in block
            assert f"food-secure {food_secure}/25" != "food-secure 25/25" or food_secure == 25
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_human_wake_payload_exposes_energy_and_grouped_values(tmp_path):
    async def scenario():
        engine, s, humans, state = await _setup(tmp_path, "wakes.db")
        try:
            human = humans[0]
            human.next_wake_minute = state.world_minute
            human.health = 88.5
            human.hunger = 33.25
            human.energy = 71.75
            await s.commit()
            created = await WorldService(s).enqueue_due_human_wakes(
                state.world_minute
            )
            assert created == 1
            await s.commit()
            events = list((await s.execute(
                select(WorldEvent).where(WorldEvent.event_type == "human_wake")
            )).scalars().all())
            assert len(events) == 1
            payload = events[0].payload
            assert payload["human_name"] == human.name
            assert payload["human_id"] == human.id
            assert payload["health"] == 88.5
            assert payload["hunger"] == 33.25
            assert payload["energy"] == 71.75
            for key in ("food", "water", "reason"):
                assert key in payload

            summary = format_world_event(events[0])
            for key in ("food", "water", "health", "energy", "hunger"):
                assert f"{key}=" in summary

            # Repeated collapsible human_wake events show latest values and ranges.
            older = WorldEvent(
                event_type="human_wake", sim_minute=state.world_minute - 60,
                target_agent_id=1,
                payload={
                    "human_name": human.name, "human_id": human.id,
                    "reason": "scheduled_checkpoint", "hunger": 10.0,
                    "health": 95.0, "food": 4.0, "water": 2.0, "energy": 90.0,
                },
                wake_controller=True, processed=False,
            )
            s.add(older)
            await s.commit()
            rows = list((await s.execute(
                select(WorldEvent).where(WorldEvent.event_type == "human_wake")
                .order_by(WorldEvent.id)
            )).scalars().all())
            groups = EventJournalService.group_events(rows)
            assert len(groups) == 1
            assert groups[0]["occurrence_count"] == 2
            line = groups[0]["line"]
            assert f"energy={payload['energy']}" in line
            assert "observed ranges:" in line
            for key in ("food", "water", "health", "hunger", "energy"):
                assert key in line

            agent = await s.get(Agent, 1)
            block = await AgentService(s)._production_events_block(
                agent, state.world_minute
            )
            assert f"energy={payload['energy']}" in block
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_smoke_test_gets_world_api_snapshot_but_cannot_move_ledger(tmp_path):
    async def scenario():
        engine, s, humans, state = await _setup(tmp_path, "smoke.db")
        try:
            sender, receiver = humans[0], humans[1]
            code = (
                "import world_api\n"
                "people = world_api.my_humans()\n"
                "print('controlled', len(people))\n"
                f"world_api.transfer({sender.name!r}, {receiver.name!r}, 'food', 1.0, 'smoke')\n"
            )
            ps = ProgramService(s)
            program = await ps.create_program(
                1, "SnapshotProbe", "Reads snapshot and queues a transfer", code
            )
            svc = AgentService(s)
            memory: list = []
            await svc._smoke_test_new_program(program, 1, memory)
            await s.commit()
            assert any("ran successfully" in m.get("content", "") for m in memory)

            runs = list((await s.execute(
                select(ProgramRun).where(ProgramRun.program_id == program.id)
                .order_by(ProgramRun.id)
            )).scalars().all())
            assert len(runs) == 1
            assert runs[0].status == "success"
            assert f"controlled {len(humans)}" in (runs[0].output or "")
            assert runs[0].input_text == "[internal smoke test]"
            # Queued smoke action is ignored: no ledger row, zero realism credit.
            tx_count = int((await s.execute(
                select(func.count(LedgerTransaction.id)).where(
                    LedgerTransaction.kind == "program_transfer",
                    LedgerTransaction.program_id == program.id,
                )
            )).scalar_one() or 0)
            assert tx_count == 0
            goal = next(
                g for g in await PersonalGoalService(s).evaluate_agent(1, commit=True)
                if g["kind"] == "realism"
            )
            assert goal["progress"] == 0.0
            assert goal["counts"]["programs_with_effects"] == 0

            # A real run gets the same snapshot and DOES execute the transfer.
            real = await ps.run_program(program.id, agent_id=1)
            assert real["status"] == "success"
            assert f"controlled {len(humans)}" in (real.get("output") or "")
            assert real["world_actions"] and real["world_actions"][0]["ok"] is True
            tx_count = int((await s.execute(
                select(func.count(LedgerTransaction.id)).where(
                    LedgerTransaction.kind == "program_transfer",
                    LedgerTransaction.program_id == program.id,
                )
            )).scalar_one() or 0)
            assert tx_count == 1
            goal = next(
                g for g in await PersonalGoalService(s).evaluate_agent(1, commit=True)
                if g["kind"] == "realism"
            )
            assert goal["counts"]["programs_with_effects"] == 1
            assert goal["progress"] > 0.0
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_resumable_init_run_creates_distinct_controller_identities(tmp_path):
    import importlib.util
    from pathlib import Path

    script = Path(__file__).resolve().parents[1] / "scripts" / "run_resumable_simulation.py"
    spec = importlib.util.spec_from_file_location("resumable_sim40", script)
    resumable = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(resumable)

    run_dir = tmp_path / "identities"
    run(resumable.init_run(
        run_dir, humans_per_controller=2, agent_count=5, seed=7
    ))
    from sqlalchemy.ext.asyncio import AsyncSession as AS, async_sessionmaker as asm
    engine = create_async_engine(f"sqlite+aiosqlite:///{run_dir / 'world.db'}")
    Session = asm(engine, class_=AS, expire_on_commit=False)

    async def inspect():
        async with Session() as s:
            agents = list((await s.execute(
                select(Agent).order_by(Agent.id)
            )).scalars().all())
            assert len(agents) == 5
            names = [a.name for a in agents]
            topics = [a.topic for a in agents]
            knowledge = [a.knowledge for a in agents]
            assert len(set(names)) == 5
            assert len(set(topics)) == 5
            assert len(set(knowledge)) == 5
            assert all("Resumable Controller" not in n for n in names)
            assert names == [p[0] for p in resumable.CONTROLLER_PROFILES[:5]]
            assert all(a.memory == [] for a in agents)
        await engine.dispose()

    run(inspect())
