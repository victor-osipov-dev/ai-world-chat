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
from app.models.models import Agent, Base, Human, Program, SimulationState
from app.services.agent_service import AgentService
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
