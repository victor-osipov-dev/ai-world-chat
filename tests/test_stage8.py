"""Stage 8 tests: the two diagnostic personal goals (survive + increase realism)."""
import asyncio
import os

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession

from app.models.models import (
    Base, Agent, AgentPersonalGoal, EventLog, Human, ProductionGoal, SimulationState,
)
from app.services.agent_service import AgentService, FOCUS_RE
from app.services.contract_service import ContractService
from app.services.experiment_service import ExperimentService
from app.services.ledger_service import LedgerService
from app.services.personal_goal_service import PersonalGoalService, saturate_evidence
from app.services.program_service import ProgramService
from app.services.world_service import WorldService
from app.core.migrator import run_migrations


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="goals.db", third_agent=False):
    db = os.path.join(tmp_path, name)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    s = Session()
    s.add(Agent(id=1, name="Controller One", topic="Anthropology", knowledge="k", memory=[]))
    s.add(Agent(id=2, name="Controller Two", topic="Economics", knowledge="k", memory=[]))
    if third_agent:
        s.add(Agent(id=3, name="Controller Three", topic="History", knowledge="k", memory=[]))
    await s.commit()
    ws = WorldService(s)
    await ws.seed_world()
    humans = list((await s.execute(select(Human).order_by(Human.id))).scalars().all())
    for idx, h in enumerate(humans):
        h.controller_agent_id = 1 if idx < 6 else 2
    await s.commit()
    return engine, s, ws, humans


def _goal_by_kind(goals, kind):
    return next(g for g in goals if g["kind"] == kind)


def _weighted(goal):
    ev = goal["evaluation"]
    weights = ev["weights"]
    comp = ev["components"]
    return round(sum(weights[k] * comp[k] for k in weights), 4)


def test_diagnostic_goals_created_and_prompt_is_neutral(tmp_path):
    async def scenario():
        engine, s, ws, humans = await _setup(tmp_path, "prompt.db")
        try:
            # seed_world creates diagnostic goal rows for every existing agent.
            rows = list((await s.execute(
                select(AgentPersonalGoal).where(AgentPersonalGoal.agent_id == 1)
                .order_by(AgentPersonalGoal.priority)
            )).scalars().all())
            assert [g.kind for g in rows] == ["survival", "realism"]
            assert [g.priority for g in rows] == [1, 2]
            assert [g.title for g in rows] == ["Survive", "Increase realism"]
            assert all(g.status == "active" for g in rows)

            svc = PersonalGoalService(s)
            first = await svc.ensure_goals(1)
            second = await svc.ensure_goals(1)
            assert [g.id for g in first] == [g.id for g in second]
            count = len(list((await s.execute(
                select(AgentPersonalGoal).where(AgentPersonalGoal.agent_id == 1)
            )).scalars().all()))
            assert count == 2

            # Creating a new agent also gives it the diagnostic rows.
            created = await AgentService(s).create_agent("Fresh Controller", "Geography")
            created_goals = await svc.ensure_goals(created.id)
            assert {g.kind for g in created_goals} == {"survival", "realism"}

            evaluated = await svc.evaluate_agent(1, commit=True)
            assert [g["kind"] for g in evaluated] == ["survival", "realism"]
            survival = _goal_by_kind(evaluated, "survival")
            realism = _goal_by_kind(evaluated, "realism")
            assert survival["progress"] == 1.0
            assert survival["components"]["alive_ratio"] == 1.0
            assert survival["counts"]["humans_total"] == 6
            assert survival["last_evaluated_minute"] == 360
            assert realism["progress"] == 0.0
            assert realism["counts"] == {
                "programs_with_effects": 0,
                "settled_agreements": 0,
                "verified_production": 0,
            }

            # Progress is persisted.
            row = (await s.execute(
                select(AgentPersonalGoal).where(
                    AgentPersonalGoal.agent_id == 1, AgentPersonalGoal.kind == "survival"
                )
            )).scalar_one()
            assert row.progress == 1.0
            assert row.last_evaluated_at is not None
            assert (row.extra_data or {}).get("evaluation", {}).get("score") == 1.0

            agent = await s.get(Agent, 1)
            sim_block = await AgentService(s)._simulation_block(agent)
            assert "YOUR TWO PERSONAL GOALS" not in sim_block
            assert "SURVIVE ? progress" not in sim_block
            assert "GROUP AGGREGATE" in sim_block
            assert "all 6 living of 6 controlled" in sim_block
            for field in ("food ", "water ", "avg health ", "avg hunger ", "avg energy "):
                assert field in sim_block
            assert "food-secure 6/6" in sim_block
            assert "water-secure 6/6" in sim_block

            svc_agent = AgentService(s)
            assert await svc_agent._goals_block() == ""

            context = await svc_agent.build_context(agent, [])
            system_prompt = context[0]["content"]
            assert "YOUR TWO PRIMARY GOALS" not in system_prompt
            assert "1. SURVIVE" not in system_prompt
            assert "2. INCREASE REALISM" not in system_prompt
            assert "SHARED ACTIVE PROJECTS" not in system_prompt
            assert "GOAL CYCLE is REQUIRED" not in system_prompt
            assert "MUST propose a new one" not in system_prompt
            assert "does not change world state or earn credit" in system_prompt
            assert "No fixed agenda" in system_prompt
            assert "GROUP AGGREGATE" in system_prompt
            # No forced project/goal reply protocol or web search.
            assert "[GOAL ADD]" not in system_prompt
            assert "[WEB SEARCH]" not in system_prompt
            assert "reprices the markets" not in system_prompt
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_survival_goal_tracks_human_condition(tmp_path):
    async def scenario():
        engine, s, ws, humans = await _setup(tmp_path, "survival.db", third_agent=True)
        try:
            svc = PersonalGoalService(s)
            initial = await svc.evaluate_agent(1, commit=True)
            assert _goal_by_kind(initial, "survival")["progress"] == 1.0

            # Controller 1 owns humans 0..5. Three die; survivors are weakened.
            for h in humans[0:3]:
                h.alive = False
            weak, stable, healthy = humans[3], humans[4], humans[5]
            weak.health, weak.hunger = 20.0, 90.0
            stable.health, stable.hunger = 80.0, 30.0
            healthy.health, healthy.hunger = 100.0, 10.0
            ledger = LedgerService(s)
            state = (await s.execute(select(SimulationState).limit(1))).scalar_one()
            food_weak = await ledger.find_account("human", weak.id, "food")
            food_stable = await ledger.find_account("human", stable.id, "food")
            water_weak = await ledger.find_account("human", weak.id, "water")
            await ledger.consume(food_weak.id, 4.5, description="test", sim_minute=state.world_minute)
            await ledger.consume(food_stable.id, 4.5, description="test", sim_minute=state.world_minute)
            await ledger.consume(water_weak.id, 9.0, description="test", sim_minute=state.world_minute)
            await s.commit()

            evaluated = await svc.evaluate_agent(1, commit=True)
            survival = _goal_by_kind(evaluated, "survival")
            comp = survival["components"]
            counts = survival["counts"]
            assert counts["humans_total"] == 6
            assert counts["humans_alive"] == 3
            assert comp["alive_ratio"] == 0.5
            assert abs(comp["health_norm"] - (200.0 / 3.0 / 100.0)) < 1e-3
            assert comp["fed_ratio"] == round(1 / 3, 4)
            assert comp["water_ratio"] == round(2 / 3, 4)
            assert comp["low_hunger_ratio"] == round(2 / 3, 4)
            expected = (
                0.35 * 0.5
                + 0.20 * (200.0 / 3.0 / 100.0)
                + 0.20 * (1 / 3)
                + 0.15 * (2 / 3)
                + 0.10 * (2 / 3)
            )
            assert abs(survival["progress"] - expected) < 1e-3
            assert 0.5 < survival["progress"] < 0.6
            assert counts["avg_health"] == 66.67
            assert counts["food_secure"] == 1
            assert counts["water_secure"] == 2
            assert counts["low_hunger"] == 2
            assert survival["last_evaluated_minute"] == state.world_minute

            # Realism does not depend on the humans' physical condition.
            assert _goal_by_kind(evaluated, "realism")["progress"] == 0.0

            # An agent controlling no humans scores 0 on survival.
            empty = await svc.evaluate_agent(3, commit=True)
            empty_survival = _goal_by_kind(empty, "survival")
            assert empty_survival["progress"] == 0.0
            assert empty_survival["counts"]["humans_total"] == 0
            assert empty_survival["components"]["alive_ratio"] == 0.0
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_realism_rewards_only_grounded_ledger_consequences(tmp_path):
    async def scenario():
        engine, s, ws, humans = await _setup(tmp_path, "realism.db")
        try:
            aya, mala = humans[0], humans[6]  # Aya (ctrl 1), Mala (ctrl 2)
            kato = humans[1]  # also controller 1
            svc = PersonalGoalService(s)
            baseline = await svc.evaluate_agent(1, commit=True)
            assert _goal_by_kind(baseline, "realism")["progress"] == 0.0

            # A declared focus is only a private note: zero credit.
            focus_goal = await svc.set_focus(
                1, "realism", "Turn cooperation into verified contracts", commit=True
            )
            assert focus_goal["focus"] == "Turn cooperation into verified contracts"
            focused = _goal_by_kind(await svc.evaluate_agent(1, commit=True), "realism")
            assert focused["progress"] == 0.0
            assert focused["counts"] == {
                "programs_with_effects": 0,
                "settled_agreements": 0,
                "verified_production": 0,
            }
            assert "focus" not in focused["components"]

            # Publishing and running inert code, or web searches, earns nothing.
            ps = ProgramService(s)
            inert = await ps.create_program(
                1, "WaterAudit", "Audit water stocks", "print('water ok')\n"
            )
            inert_run = await ps.run_program(inert.id, agent_id=1)
            assert inert_run["status"] == "success"
            s.add(EventLog(agent_id=1, event_type="web_search",
                           payload={"query": "omo valley"}))
            await s.commit()
            still_zero = _goal_by_kind(await svc.evaluate_agent(1, commit=True), "realism")
            assert still_zero["progress"] == 0.0
            assert still_zero["counts"]["programs_with_effects"] == 0

            # A completed trade and an activated loan settle via ledger rows.
            contracts = ContractService(s)
            trade = await contracts.create_trade(
                1, aya.name, "food", 1.0, mala.name, "water", 1.0, title="Trade"
            )
            trade_signed = await contracts.sign(trade["agreement_id"], 2)
            assert trade_signed["status"] == "completed"

            # A proposed (unsigned) loan must NOT count yet.
            loan = await contracts.create_loan(
                1, aya.name, mala.name, "food", 1.0, 24, 0, "Pending loan"
            )
            loan_id = loan["agreement_id"]
            pending_eval = _goal_by_kind(await svc.evaluate_agent(1, commit=True), "realism")
            assert pending_eval["counts"]["settled_agreements"] == 1
            assert pending_eval["counts"]["programs_with_effects"] == 0

            loan_signed = await contracts.sign(loan_id, 2)
            assert loan_signed["status"] == "active"

            # A program only counts after a validated world_api transfer moves stock.
            effect = await ps.create_program(
                1, "ShareFood", "Move a little food within the group",
                "import world_api\n"
                "world_api.transfer('Aya', 'Kato', 'food', 1.0, 'program share')\n"
                "print('queued')\n",
            )
            effect_run = await ps.run_program(effect.id, agent_id=1)
            assert effect_run["status"] == "success"
            assert effect_run["world_actions"][0]["ok"] is True

            # Planned production is not verified production.
            s.add(ProductionGoal(
                controller_agent_id=1, title="Planned axe", output_resource="stone_axe",
                output_quantity=1.0, output_unit="piece", status="planned",
            ))
            s.add(ProductionGoal(
                controller_agent_id=1, title="Verified axe", output_resource="stone_axe",
                output_quantity=1.0, output_unit="piece", status="verified",
            ))
            await s.commit()

            evaluated = await svc.evaluate_agent(1, commit=True)
            realism = _goal_by_kind(evaluated, "realism")
            comp = realism["components"]
            counts = realism["counts"]
            assert counts == {
                "programs_with_effects": 1,
                "settled_agreements": 2,
                "verified_production": 1,
            }
            assert comp == {
                "program_effects": saturate_evidence(1),
                "settled_cooperation": saturate_evidence(2),
                "verified_production": saturate_evidence(1),
            }
            expected = (
                0.35 * saturate_evidence(1)
                + 0.40 * saturate_evidence(2)
                + 0.25 * saturate_evidence(1)
            )
            assert abs(realism["progress"] - expected) < 1e-3
            assert abs(realism["progress"] - _weighted(realism)) < 1e-4
            assert realism["progress"] > focused["progress"] == 0.0

            # The other controller earns cooperation credit for the trade/loan only.
            other = _goal_by_kind(await svc.evaluate_agent(2, commit=True), "realism")
            assert other["counts"]["settled_agreements"] == 2
            assert other["counts"]["programs_with_effects"] == 0
            assert other["counts"]["verified_production"] == 0
            assert other["components"]["settled_cooperation"] == saturate_evidence(2)
            assert abs(other["progress"] - 0.40 * saturate_evidence(2)) < 1e-3

            # Unknown agent returns None rather than inventing goals.
            assert await svc.evaluate_agent(9999) is None
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_focus_marker_parse_strip_and_actions(tmp_path):
    async def scenario():
        engine, s, ws, humans = await _setup(tmp_path, "focus.db")
        try:
            parse = AgentService._parse_focus_spec
            assert parse("survival | Store water before the dry season") == {
                "kind": "survival", "focus": "Store water before the dry season",
            }
            assert parse("realism: Publish a working trade contract") == {
                "kind": "realism", "focus": "Publish a working trade contract",
            }
            assert parse("survive | Grow more grain")["kind"] == "survival"
            assert parse("increase_realism | Audit the ledger every day")["kind"] == "realism"
            assert parse("defense | Dig trenches") is None
            assert parse("survival |") is None
            assert parse("just some text") is None

            text = "I will store water now. [[FOCUS: survival | Store water before the dry season]]"
            assert len(FOCUS_RE.findall(text)) == 1
            assert FOCUS_RE.sub('', text).strip() == "I will store water now."

            agent = await s.get(Agent, 1)
            svc = AgentService(s)
            memory: list = []
            results = await svc._apply_focus_actions(
                agent,
                [
                    "survival | Store water before the dry season",
                    "realism | Publish a verified water audit",
                    "bad | nope",
                ],
                memory,
            )
            await s.commit()
            assert results[0]["ok"] is True and results[0]["kind"] == "survival"
            assert results[1]["ok"] is True and results[1]["kind"] == "realism"
            assert results[2]["ok"] is False
            assert any("survival goal focus" in m.get("content", "").lower() for m in memory)
            assert any("invalid format" in m.get("content", "").lower() for m in memory)

            goals = await PersonalGoalService(s).list_goals(1)
            survival = _goal_by_kind(goals, "survival")
            realism = _goal_by_kind(goals, "realism")
            assert survival["focus"] == "Store water before the dry season"
            assert realism["focus"] == "Publish a verified water audit"

            events = list((await s.execute(
                select(EventLog).where(EventLog.event_type == "agent_goal_focus_set")
            )).scalars().all())
            assert len(events) == 2
            assert {e.payload["kind"] for e in events} == {"survival", "realism"}

            evaluated = await PersonalGoalService(s).evaluate_agent(1, commit=True)
            realism_eval = _goal_by_kind(evaluated, "realism")
            assert "has_focus" not in realism_eval["counts"]
            assert realism_eval["progress"] == 0.0
            # Focus notes are optional private state; the prompt has no goal block.
            block = await svc._simulation_block(agent)
            assert "Current focus" not in block
            assert "GROUP AGGREGATE" in block
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_migration_seeds_goals_for_existing_agents_and_is_idempotent(tmp_path):
    async def scenario():
        db = os.path.join(tmp_path, "legacy.db")
        engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
            async with Session() as s:
                s.add(Agent(id=10, name="Legacy Controller", topic="History", knowledge="k", memory=[]))
                await s.commit()

            first = await run_migrations(engine)
            assert 2 in first["applied"]

            async with Session() as s:
                rows = list((await s.execute(
                    select(AgentPersonalGoal).where(AgentPersonalGoal.agent_id == 10)
                    .order_by(AgentPersonalGoal.priority)
                )).scalars().all())
                assert [g.kind for g in rows] == ["survival", "realism"]
                assert [g.title for g in rows] == ["Survive", "Increase realism"]
                assert [g.priority for g in rows] == [1, 2]
                assert all(g.progress == 0.0 for g in rows)
                assert all(g.created_at is not None for g in rows)
                assert rows[0].extra_data == {} or rows[0].extra_data is None
                # Simulate existing progress/focus before a forced re-run.
                rows[0].progress = 0.77
                rows[0].extra_data = {"focus": "Keep water clean"}
                await s.commit()

            second = await run_migrations(engine)
            assert second["applied"] == []
            assert 2 in second["skipped"]

            # Force migration 2 to run again: rows are neither duplicated nor overwritten.
            async with engine.begin() as conn:
                await conn.execute(text("DELETE FROM schema_migrations WHERE version = 2"))
            third = await run_migrations(engine)
            assert third["applied"] == [2]
            assert 1 in third["skipped"]

            async with Session() as s:
                rows = list((await s.execute(
                    select(AgentPersonalGoal).where(AgentPersonalGoal.agent_id == 10)
                )).scalars().all())
                assert len(rows) == 2
                survival = next(g for g in rows if g.kind == "survival")
                assert survival.progress == 0.77
                assert (survival.extra_data or {}).get("focus") == "Keep water clean"
        finally:
            await engine.dispose()
    run(scenario())


def test_metrics_include_personal_goals(tmp_path):
    async def scenario():
        engine, s, ws, humans = await _setup(tmp_path, "metrics.db")
        try:
            metrics = await ExperimentService(s).metrics()
            pg = metrics["personal_goals"]
            assert pg["total"] == 4
            assert pg["avg_survival"] == 1.0
            assert pg["avg_realism"] == 0.0
            assert pg["by_controller"]["1"]["survival"] == 1.0
            assert pg["by_controller"]["1"]["realism"] == 0.0
            assert pg["by_controller"]["2"]["survival"] == 1.0
            for row in metrics["controllers"]:
                assert row["survival_score"] == 1.0
                assert row["realism_score"] == 0.0
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())
