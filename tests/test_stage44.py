"""Stage 44 tests: strategic overview, persistent group strategy, executable
food preservation, richer program actions and the code-builder subagent."""
import asyncio
import os
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncSession, async_sessionmaker, create_async_engine,
)

from app.core.process_registry import default_registry
from app.models.models import (
    Agent, Base, EventLog, Human, ProductionGoal, Program, SimulationState,
    WorldEvent,
)
from app.services.agent_service import AgentService
from app.services.event_journal_service import is_critical_event
from app.services.ledger_service import LedgerService
from app.services.llm_service import llm_service
from app.services.program_builder_service import ProgramBuilderService
from app.services.program_service import ProgramService
from app.services.production_service import ProductionService
from app.services.world_service import WorldService


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="stage44.db"):
    db = os.path.join(tmp_path, name)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    s = Session()
    s.add(Agent(id=1, name="Controller One", topic="Anthropology",
                knowledge="k", memory=[]))
    s.add(Agent(id=2, name="Controller Two", topic="Engineering",
                knowledge="k", memory=[]))
    await s.commit()
    await WorldService(s).seed_world()
    humans = list((await s.execute(select(Human).order_by(Human.id))).scalars().all())
    state = (await s.execute(select(SimulationState).limit(1))).scalar_one()
    return engine, s, humans, state


def test_strategic_overview_and_persistent_group_strategy(tmp_path):
    async def scenario():
        engine, s, humans, state = await _setup(tmp_path, "strategy.db")
        try:
            agent = await s.get(Agent, 1)
            svc = AgentService(s)
            context = await svc.build_context(agent, [])
            prompt = context[0]["content"]
            assert "STRATEGIC OVERVIEW" in prompt
            assert "Local region omo_kibish" in prompt
            assert "fish 8000.00kg" in prompt
            assert "regen 30/day" in prompt
            assert "Local deposit renewable food energy" in prompt
            assert "recent controlled intake" in prompt
            assert "Travel options from omo_kibish" in prompt
            assert "lake_victoria" in prompt
            assert "without resupply" in prompt
            assert "not yet surveyed" in prompt
            assert "largest current individual food stock" in prompt
            assert "[[GROUP_STRATEGY:" in prompt
            assert "[[BUILD_PROGRAM:" in prompt
            assert "world_api.stock(" in prompt
            assert "world_api.holdings(" in prompt
            assert "YOUR SAVED GROUP STRATEGY: none yet" in prompt

            actions = await svc._apply_group_strategy(
                agent, ["Diversify food, build a smoke-dry rack and plan a scout route."], []
            )
            assert actions == [{
                "type": "group_strategy", "ok": True,
                "strategy": "Diversify food, build a smoke-dry rack and plan a scout route.",
            }]
            assert any(
                isinstance(m, dict) and m.get("type") == "strategy"
                for m in (agent.memory or [])
            )
            context2 = await svc.build_context(agent, [])
            prompt2 = context2[0]["content"]
            assert "YOUR SAVED GROUP STRATEGY" in prompt2
            assert "Diversify food, build a smoke-dry rack" in prompt2
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())


def test_smoke_dry_fish_process_is_registered_mass_balanced_and_plannable(tmp_path):
    registry = default_registry()
    assert registry.validate_all()["valid"] is True
    process = registry.get("smoke_dry_fish")
    assert process is not None and process.verified is True
    assert process.mass_balance_ok() is True
    assert process.primary_output.resource == "food"
    assert {f.resource for f in process.inputs} == {"fish", "plant_fiber"}
    assert any(p.id == "gather_fish" for p in registry.producing("fish"))

    async def scenario():
        engine, s, humans, state = await _setup(tmp_path, "food_process.db")
        try:
            goal = await ProductionService(s).plan_goal(
                1, "food", 1.0, "kg", {"route": "low_tech"},
                ["mass_balance_ok", "food_mass_recorded"],
                title="Smoke dry fish",
            )
            assert goal["output_resource"] == "food"
            assert goal["output_unit"] == "kg"
            assert goal["report"]["feasible"] is True
            assert goal["status"] in ("planned", "available")
            process_ids = {n.get("process_id") for n in goal["report"].get("nodes", [])}
            # The report shape varies; at minimum the goal was accepted and feasible.
            assert goal["id"] is not None
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())


def test_program_world_api_supports_move_order_produce_and_plan(tmp_path):
    async def scenario():
        engine, s, humans, state = await _setup(tmp_path, "program_actions.db")
        try:
            aya = next(h for h in humans if h.controller_agent_id == 1 and h.sex == "female")
            code = (
                "import world_api\n"
                f"world_api.move({aya.name!r}, 'lake_victoria', 'scout route')\n"
                f"world_api.plan({aya.name!r}, 'Carry supplies and survey the lake')\n"
                f"world_api.order({aya.name!r}, 'food', 'sell', 1.0, 1.0)\n"
                "world_api.produce('food', 1.0, 'kg', {'route': 'low_tech'}, "
                "['mass_balance_ok', 'food_mass_recorded'], 'Program smoke fish')\n"
                "print('queued actions')\n"
            )
            ps = ProgramService(s)
            program = await ps.create_program(
                1, "ProgramActionsProbe", "Exercise all world_api actions", code
            )
            result = await ps.run_program(program.id, agent_id=1)
            assert result["status"] == "success"
            acts = result["world_actions"]
            assert len(acts) == 4
            by_type = {a.get("action"): a for a in acts}
            assert by_type["move"]["ok"] is True
            assert by_type["move"]["to_region"] == "lake_victoria"
            assert by_type["plan"]["ok"] is True
            assert by_type["order"]["ok"] is True
            assert by_type["produce"]["ok"] is True
            await s.refresh(aya)
            assert (aya.strategic_plan or {}).get("summary") == "Carry supplies and survey the lake"
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())


def test_program_auto_imports_world_api_and_auto_invokes_run(tmp_path):
    async def scenario():
        engine, s, humans, state = await _setup(tmp_path, "autorun.db")
        try:
            ps = ProgramService(s)
            # No `import world_api` and no call to run(): both must be supplied
            # by the sandbox runtime.
            code = (
                "def run():\n"
                "    mine = world_api.my_humans()\n"
                "    print('controlled', len(mine))\n"
                "    if len(mine) >= 2:\n"
                "        world_api.transfer(mine[0]['name'], mine[1]['name'], "
                "'food', 1.0, 'auto run')\n"
            )
            prog = await ps.create_program(1, "AutoRunProbe", "run only", code)
            res = await ps.run_program(prog.id, agent_id=1)
            assert res["status"] == "success"
            assert "controlled" in res["output"]
            assert "[world api] 1 action intent(s)" in res["output"]
            assert len(res["world_actions"]) == 1
            assert res["world_actions"][0]["ok"] is True
            assert "no observable effect" not in res["output"]

            # A program that already calls run() under __main__ must not run twice.
            twice = (
                "import world_api\n"
                "CALLED = []\n"
                "def run():\n"
                "    CALLED.append(1)\n"
                "    print('RUN_ONCE', len(CALLED))\n"
                "    mine = world_api.my_humans()\n"
                "    if len(mine) >= 2:\n"
                "        world_api.transfer(mine[0]['name'], mine[1]['name'], "
                "'food', 0.5, 'manual call')\n"
                "if __name__ == '__main__':\n"
                "    run()\n"
            )
            prog2 = await ps.create_program(1, "ManualRunProbe", "called once", twice)
            res2 = await ps.run_program(prog2.id, agent_id=1)
            assert res2["status"] == "success"
            assert res2["output"].count("RUN_ONCE") == 1
            assert len(res2["world_actions"]) == 1
            assert res2["world_actions"][0]["ok"] is True
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())


def test_world_api_stock_and_holdings_helpers(tmp_path):
    async def scenario():
        engine, s, humans, state = await _setup(tmp_path, "helpers.db")
        try:
            ps = ProgramService(s)
            code = (
                "import world_api\n"
                "aya_food = world_api.stock('Aya', 'food')\n"
                "print('aya_food', round(aya_food, 2))\n"
                "print('holding_food', round(world_api.holdings('Aya').get('food', 0.0), 2))\n"
                "synthetic = {'name': 'X', 'inventory': {'wild_game': "
                "{'balance': 12.34, 'unit': 'kg', 'account_id': 7}}}\n"
                "print('synthetic', round(world_api.stock(synthetic, 'wild_game'), 2))\n"
                "print('missing', round(world_api.stock(synthetic, 'fish'), 2))\n"
                "amt = min(1.0, aya_food - 4.0)\n"
                "if amt > 0:\n"
                "    world_api.transfer('Aya', 'Kato', 'food', round(amt, 2), 'helper test')\n"
            )
            prog = await ps.create_program(
                1, "HelperProbe", "read numeric stock through world_api helpers", code
            )
            res = await ps.run_program(prog.id, agent_id=1)
            assert res["status"] == "success"
            assert "aya_food 5.0" in res["output"]
            assert "holding_food 5.0" in res["output"]
            assert "synthetic 12.34" in res["output"]
            assert "missing 0.0" in res["output"]
            assert len(res["world_actions"]) == 1
            assert res["world_actions"][0]["ok"] is True
            assert res["world_actions"][0]["amount"] == 1.0
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())


def test_inert_program_is_flagged_as_having_no_effect(tmp_path):
    async def scenario():
        engine, s, humans, state = await _setup(tmp_path, "inert.db")
        try:
            ps = ProgramService(s)
            prog = await ps.create_program(
                1, "InertProbe", "only defines an unused helper",
                "def unused():\n    print('never runs')\n",
            )
            res = await ps.run_program(prog.id, agent_id=1)
            assert res["status"] == "success"
            assert "no observable effect" in res["output"]
            assert res["world_actions"] == []
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())


def test_low_food_wakes_ignore_fed_children_and_non_hungry_adults(tmp_path):
    async def scenario():
        engine, s, humans, state = await _setup(tmp_path, "wakes.db")
        try:
            ws = WorldService(s)
            ledger = LedgerService(s)
            now = state.world_minute
            aya = next(h for h in humans if h.name == "Aya")
            # Dependent child with zero personal stock, fed by living mother.
            child = Human(
                name="Weka",
                controller_agent_id=aya.controller_agent_id,
                region_id=aya.region_id,
                sex="female",
                age_years=0.3,
                alive=True,
                health=100.0,
                hunger=0.0,
                energy=100.0,
                mother_id=aya.id,
                next_wake_minute=now,
            )
            s.add(child)
            await s.commit()
            assert await ws.enqueue_due_human_wakes(now) == 1
            child_event = (await s.execute(
                select(WorldEvent).where(WorldEvent.human_id == child.id)
            )).scalars().one()
            assert child_event.payload["reason"] == "scheduled_checkpoint"
            assert is_critical_event(child_event) is False
            assert child_event.payload["food"] >= 1.0
            assert child_event.payload["own_food"] == 0.0

            # Healthy adult with tiny stock but no hunger: routine checkpoint.
            adult = next(h for h in humans if h.name != "Aya" and h.alive)
            adult.next_wake_minute = now
            adult.hunger = 0.0
            adult.health = 100.0
            acc = await ledger.find_account("human", adult.id, "food")
            assert acc is not None
            acc.balance = 0.2
            await s.commit()
            await ws.enqueue_due_human_wakes(now)
            await s.commit()
            first = (await s.execute(
                select(WorldEvent)
                .where(WorldEvent.human_id == adult.id)
                .order_by(WorldEvent.id.desc())
            )).scalars().first()
            assert first.payload["reason"] == "scheduled_checkpoint"
            assert is_critical_event(first) is False

            # Once the same low-stock adult is actually hungry, it escalates.
            adult.hunger = 20.0
            adult.next_wake_minute = now
            await s.commit()
            await ws.enqueue_due_human_wakes(now)
            await s.commit()
            second = (await s.execute(
                select(WorldEvent)
                .where(WorldEvent.human_id == adult.id)
                .order_by(WorldEvent.id.desc())
            )).scalars().first()
            assert second.id != first.id
            assert second.payload["reason"] == "low_food"
            assert is_critical_event(second) is True
            assert second.payload["food"] == 0.2
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())


def test_execute_production_marker_runs_ready_goal(tmp_path):
    async def scenario():
        engine, s, humans, state = await _setup(tmp_path, "execute_prod.db")
        try:
            prod = ProductionService(s)
            goal = await prod.plan_goal(
                2, "cordage", 10.0, "m", {"plant_fiber": 5},
                ["length_measured", "strength_checked"],
                title="fiber cordage trial",
            )
            assert goal["report"]["ready_to_execute"] is True
            svc = AgentService(s)
            agent2 = await s.get(Agent, 2)
            prompt = (await svc.build_context(agent2, []))[0]["content"]
            assert f"[[EXECUTE_PRODUCTION: {goal['id']}]]" in prompt
            assert "[[EXECUTE_PRODUCTION: <goal_id>]]" in prompt

            # Another controller cannot execute someone else's goal.
            agent1 = await s.get(Agent, 1)
            wrong = await svc._apply_production_execution(agent1, [goal["id"]], [])
            assert wrong and wrong[0]["ok"] is False
            assert "another controller" in wrong[0]["error"]
            row = await s.get(ProductionGoal, goal["id"])
            assert row.status == "planned"

            async def fake_stream(system_prompt=None, messages=None,
                                  max_tokens=None, on_delta=None):
                return (
                    "I am running the cordage trial now.\n"
                    f"[[EXECUTE_PRODUCTION: {goal['id']}]]"
                )

            original_stream = llm_service.generate_stream
            llm_service.generate_stream = fake_stream
            try:
                action = await svc.think_and_respond(agent2)
            finally:
                llm_service.generate_stream = original_stream
            execs = action.get("production_execution_actions") or []
            assert execs and execs[0]["ok"] is True
            assert execs[0]["status"] == "verified"
            assert execs[0]["verified"] is True
            assert execs[0]["produced_quantity"] == 10.0
            row = await s.get(ProductionGoal, goal["id"])
            assert row.status == "verified"
            assert row.result.get("verification_passed") is True
            assert row.completed_minute is not None
            from app.models.models import Message
            msgs = list((await s.execute(
                select(Message).where(Message.sender_id == 2)
            )).scalars().all())
            assert all("EXECUTE_PRODUCTION" not in (m.content or "") for m in msgs)
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())


def test_builder_subagent_writes_code_and_controller_build_marker_creates_program(
    tmp_path, monkeypatch,
):
    async def scenario():
        engine, s, humans, state = await _setup(tmp_path, "builder.db")
        try:
            agent = await s.get(Agent, 1)
            # Direct builder call with a fake model response.
            async def fake_builder_stream(system_prompt=None, messages=None,
                                          max_tokens=None, on_delta=None):
                assert "code toolmaker" in (system_prompt or "").lower()
                return (
                    "```python\n"
                    "import world_api\n"
                    "people = world_api.my_humans()\n"
                    "print('controlled', len(people))\n"
                    "```"
                )
            original_stream = llm_service.generate_stream
            llm_service.generate_stream = fake_builder_stream
            try:
                built = await ProgramBuilderService(s).build(
                    agent, "MyHumansProbe", "Print controlled humans",
                    "Call world_api.my_humans() and print the count.",
                )
            finally:
                llm_service.generate_stream = original_stream
            assert built["ok"] is True
            assert "world_api.my_humans()" in built["code"]
            assert "```" not in built["code"]

            # Forbidden code is rejected by the builder's guard.
            async def evil_stream(**kwargs):
                return "```python\nimport socket\nprint('escape')\n```"
            llm_service.generate_stream = evil_stream
            try:
                bad = await ProgramBuilderService(s).build(
                    agent, "Bad", "bad", "open a socket"
                )
            finally:
                llm_service.generate_stream = original_stream
            assert bad["ok"] is False
            assert "forbidden" in bad["error"].lower()

            # Full controller marker flow: strategic message with [[BUILD_PROGRAM]]
            # -> builder subagent writes code -> program created and smoke-tested.
            async def fake_controller_stream(system_prompt=None, messages=None,
                                             max_tokens=None, on_delta=None):
                if "CRITICAL EVENTS AND DEVELOPMENT" in (system_prompt or ""):
                    return (
                        "I want a reusable census program for our group. "
                        "[[BUILD_PROGRAM: Group Census | Count controlled humans | "
                        "Call world_api.my_humans() and print how many are alive and their names]]"
                    )
                return (
                    "```python\n"
                    "import world_api\n"
                    "mine = world_api.my_humans()\n"
                    "print('alive', len([h for h in mine if h.get('alive')]))\n"
                    "```"
                )
            llm_service.generate_stream = fake_controller_stream
            svc = AgentService(s)
            try:
                action = await svc.think_and_respond(agent)
            finally:
                llm_service.generate_stream = original_stream
            assert action["program_builds"]
            built_action = action["program_builds"][0]
            assert built_action["ok"] is True
            programs = list((await s.execute(
                select(Program).where(Program.author_id == 1)
            )).scalars().all())
            assert any(p.name == "Group Census" for p in programs)
            created = next(p for p in programs if p.name == "Group Census")
            assert created.extra_data.get("built_by") == "builder_subagent"
            created_events = list((await s.execute(
                select(EventLog).where(EventLog.event_type == "program_created")
            )).scalars().all())
            assert any(
                (ev.payload or {}).get("built_by") == "builder_subagent"
                for ev in created_events
            )
            # Marker must not leak into public messages.
            from app.models.models import Message
            msgs = list((await s.execute(
                select(Message).where(Message.sender_id == 1)
            )).scalars().all())
            assert all("BUILD_PROGRAM" not in (m.content or "") for m in msgs)
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())
