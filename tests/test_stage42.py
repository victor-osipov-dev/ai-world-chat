"""Stage 42 tests: obvious fixes — dependent-child care through the ledger,
persisted diagnostic goals, consistent wake queue counters, and living-only
dashboard resource balances."""
import asyncio
import importlib.util
import os
import sqlite3
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import (
    AsyncSession, async_sessionmaker, create_async_engine,
)

from app.models.models import (
    Account, Agent, Base, Human, LedgerTransaction, ResourceDeposit,
    SimulationState,
)
from app.services.ledger_service import LedgerService
from app.services.progress_dashboard_service import ProgressDashboardService
from app.services.routine_service import RoutineService
from app.services.world_service import WorldService

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "run_resumable_simulation.py"
spec = importlib.util.spec_from_file_location("resumable_sim42", SCRIPT)
resumable = importlib.util.module_from_spec(spec)
spec.loader.exec_module(resumable)


def run(coro):
    return asyncio.run(coro)


def test_newborn_is_fed_from_parent_ledger_accounts_not_deposits(tmp_path):
    async def scenario():
        db = os.path.join(tmp_path, "newborn.db")
        engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        s = Session()
        try:
            s.add(Agent(id=1, name="Controller One", topic="Anthropology",
                        knowledge="k", memory=[]))
            await s.commit()
            world = WorldService(s)
            await world.seed_world()
            humans = list((await s.execute(
                select(Human).order_by(Human.id)
            )).scalars().all())
            mother = next(h for h in humans if h.alive and h.sex == "female")
            father = next(h for h in humans if h.alive and h.sex == "male")
            state = (await s.execute(select(SimulationState).limit(1))).scalar_one()

            # Deplete wild game/fish deposits and give the mother enough food
            # and water for herself and a 10-day-old infant.
            ledger = LedgerService(s)
            deposits = list((await s.execute(
                select(ResourceDeposit)
            )).scalars().all())
            wild_dep = next(d for d in deposits if d.resource_type == "wild_game")
            fish_dep = next(d for d in deposits if d.resource_type == "fish")
            water_dep = next(d for d in deposits if d.resource_type == "water")
            mother_food = await ledger.get_or_create_account(
                "human", mother.id, "wild_game", "kg"
            )
            mother_water = await ledger.get_or_create_account(
                "human", mother.id, "water", "liter"
            )
            wild_acc = await ledger.find_account("deposit", wild_dep.id, "wild_game")
            fish_acc = await ledger.find_account("deposit", fish_dep.id, "fish")
            water_acc = await ledger.find_account("deposit", water_dep.id, "water")
            await ledger.transfer(
                wild_acc.id, mother_food.id, 100.0, kind="extraction",
                description="test setup wild_game", sim_minute=state.world_minute,
            )
            await ledger.transfer(
                water_acc.id, mother_water.id, 60.0, kind="extraction",
                description="test setup water", sim_minute=state.world_minute,
            )
            await ledger.consume(
                wild_acc.id, float(wild_acc.balance),
                description="test drain wild_game", sim_minute=state.world_minute,
            )
            await ledger.consume(
                fish_acc.id, float(fish_acc.balance),
                description="test drain fish", sim_minute=state.world_minute,
            )

            existing_names = {h.name for h in humans}
            child = await world.spawn_human(
                1, name="Baby", region_code="omo_kibish", provision=False,
                sex="female", age_years=0.0, existing_names=existing_names,
                sim_minute=state.world_minute,
            )
            child.mother_id = mother.id
            child.father_id = father.id
            await s.commit()
            await s.refresh(child)
            assert child.alive is True
            child_accounts = list((await s.execute(
                select(Account).where(
                    Account.owner_type == "human", Account.owner_id == child.id
                )
            )).scalars().all())
            assert child_accounts == []  # no settler kit minted for a newborn

            genesis_before = int((await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "genesis")
            )).scalar_one())
            mother_before = float(mother_food.balance)
            routine = RoutineService(s)
            start = int(state.world_minute)
            result = await routine.simulate(start, start + 10 * 1440)
            await s.commit()
            await s.refresh(child)
            await s.refresh(mother)
            assert result["steps"] > 0
            assert child.alive is True, "newborn must not starve while mother has food"
            assert child.health >= 90.0
            assert child.hunger < 5.0
            assert mother.alive is True
            assert float(mother_food.balance) < mother_before

            # Meals/drinks are real ledger consumption from the mother's stock,
            # not newly minted resources or deposit kits.
            descriptions = list((await s.execute(
                select(LedgerTransaction.description)
                .where(LedgerTransaction.kind == "consumption")
            )).scalars().all())
            assert any(
                d and mother.name in d and child.name in d and "feeds" in d
                for d in descriptions
            )
            assert any(
                d and mother.name in d and child.name in d and "drinks water from" in d
                for d in descriptions
            )
            genesis_after = int((await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "genesis")
            )).scalar_one())
            assert genesis_after == genesis_before
            audit = await LedgerService(s).audit()
            assert audit["balanced"] is True
            assert audit["negative_accounts"] == []
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())


def test_resumable_advance_commits_personal_goal_diagnostics(tmp_path):
    run_dir = tmp_path / "goals-persist"

    async def scenario():
        await resumable.init_run(
            run_dir, humans_per_controller=2, agent_count=1, seed=7
        )
        con = sqlite3.connect(str(run_dir / "world.db"))
        initial = con.execute(
            "SELECT kind, progress, last_evaluated_minute FROM agent_personal_goals "
            "ORDER BY kind"
        ).fetchall()
        con.close()
        assert {row[2] for row in initial} == {None}

        first = await resumable.advance_run(run_dir, days=1, chunk_days=1)
        con = sqlite3.connect(str(run_dir / "world.db"))
        first_goals = {
            row[0]: (row[1], row[2]) for row in con.execute(
                "SELECT kind, progress, last_evaluated_minute "
                "FROM agent_personal_goals"
            ).fetchall()
        }
        con.close()
        assert first_goals["survival"][1] == first["world_minute"]
        assert first_goals["survival"][0] > 0.0
        assert first_goals["realism"][1] == first["world_minute"]
        assert first_goals["realism"][0] == 0.0

        second = await resumable.advance_run(run_dir, days=1, chunk_days=1)
        con = sqlite3.connect(str(run_dir / "world.db"))
        second_goals = {
            row[0]: (row[1], row[2]) for row in con.execute(
                "SELECT kind, progress, last_evaluated_minute "
                "FROM agent_personal_goals"
            ).fetchall()
        }
        con.close()
        assert second["world_minute"] > first["world_minute"]
        assert second_goals["survival"][1] == second["world_minute"]
        assert second_goals["realism"][1] == second["world_minute"]

    run(scenario())


def test_process_wakes_logs_consistent_global_pending_counters(tmp_path, monkeypatch):
    from app.models.models import WorldEvent
    from app.services.agent_service import AgentService
    from app.services.llm_service import llm_service

    monkeypatch.setattr(llm_service, "provider_name", lambda: "test")
    run_dir = tmp_path / "wake-counters"

    async def scenario():
        state = await resumable.init_run(
            run_dir, humans_per_controller=2, agent_count=2, seed=9
        )
        minute = state["world_minute"]
        engine = resumable._engine(run_dir)
        Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with Session() as session:
            humans = list((await session.execute(
                select(Human).order_by(Human.id)
            )).scalars().all())
            assert len(humans) == 4
            # Two human_wake events per controller (one per controlled human).
            for human in humans:
                session.add(WorldEvent(
                    event_type="human_wake",
                    sim_minute=minute,
                    target_agent_id=human.controller_agent_id,
                    human_id=human.id,
                    payload={"human_name": human.name, "reason": "scheduled_checkpoint"},
                    wake_controller=True,
                    processed=False,
                ))
            await session.commit()
        await engine.dispose()

        async def fake_think(self, agent):
            return {"type": "message", "content": "Observed."}

        original = AgentService.think_and_respond
        AgentService.think_and_respond = fake_think
        try:
            result = await resumable.process_wakes(
                run_dir, max_turns=1, batch_groups=1
            )
        finally:
            AgentService.think_and_respond = original
        assert result["pending_before"] == 4
        assert result["pending_after"] == 3
        entry = result["results"][0]
        assert entry["agent_id"] == 1
        assert entry["events_acknowledged"] == 1
        # Global pending before turn 1 must be 4, not the controller's 2.
        assert entry["pending_before"] == 4
        assert entry["pending_after"] == 3

    run(scenario())


def test_dashboard_balances_only_include_living_humans(tmp_path):
    run_dir = tmp_path / "alive-balances"

    async def scenario():
        await resumable.init_run(
            run_dir, humans_per_controller=2, agent_count=1, seed=3
        )
        await resumable.advance_run(run_dir, days=1, chunk_days=1)
        engine = resumable._engine(run_dir)
        Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with Session() as session:
            humans = list((await session.execute(
                select(Human).order_by(Human.id)
            )).scalars().all())
            dead, living = humans[0], humans[1]
            ledger = LedgerService(session)
            await ledger.genesis(
                "human", dead.id, "wild_game", 100.0, unit="kg",
                description="test dead holdings",
            )
            await ledger.genesis(
                "human", living.id, "wild_game", 7.0, unit="kg",
                description="test living holdings",
            )
            dead.alive = False
            await session.commit()
        await engine.dispose()

    run(scenario())
    snap = run(ProgressDashboardService(run_dir, db_ttl_seconds=0).snapshot())
    balances = {b["resource_type"]: b["balance"] for b in snap["db"]["balances"]}
    assert balances["wild_game"] == 7.0
    assert balances["wild_game"] != 107.0
