"""Stage 23 tests: event-driven production awareness in agent prompts and the
live scheduler wake cycle (pending events -> prompt -> PRODUCE marker action).
"""
import asyncio
import os
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings
from app.models.models import (
    Agent, Agreement, Base, EventLog, Message, ProductionGoal, SimulationState,
    WorldEvent,
)
from app.services.agent_service import AgentService
from app.services.equipment_service import EquipmentService
from app.services.llm_service import llm_service
from app.services.production_service import ProductionService
from app.services.scheduler import Scheduler
from app.services.world_service import WorldService

AXE_REQ = {"handle_length_m": 0.45, "edge": "sharp", "binding": "secure"}
AXE_VER = ["edge_sharp", "binding_secure"]


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="stage23.db", two_agents=False):
    db = os.path.join(tmp_path, name)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    s = Session()
    s.add(Agent(id=1, name="Controller One", topic="Anthropology", knowledge="k", memory=[]))
    if two_agents:
        s.add(Agent(id=2, name="Controller Two", topic="Engineering", knowledge="k", memory=[]))
    await s.commit()
    await WorldService(s).seed_world()
    state = (await s.execute(select(SimulationState).limit(1))).scalar_one()
    return engine, s, state


def test_prompt_includes_pending_events_production_goals_and_equipment(tmp_path):
    async def scenario():
        engine, s, state = await _setup(tmp_path, "prompt.db", two_agents=True)
        try:
            minute = int(state.world_minute)
            svc = ProductionService(s)
            goal = await svc.plan_goal(
                1, "stone_axe", 1, "piece", AXE_REQ, AXE_VER,
                title="Ritual stone axe for the group",
            )
            state_eq = await EquipmentService(s).record_produced(
                1, "bloomery_furnace", minute - 10, goal_id=goal["id"],
            )
            furnace = await EquipmentService(s).get_state(1, "bloomery_furnace")
            furnace.condition = 19.0
            furnace.status = "broken"
            furnace.use_count = 1
            furnace.failure_count = 1
            await s.commit()
            assert state_eq is not None

            s.add(WorldEvent(
                event_type="equipment_broken", sim_minute=minute,
                target_agent_id=1,
                payload={
                    "resource_type": "bloomery_furnace", "condition": 19.0,
                    "goal_id": 77, "process_id": "smelt_bloomery",
                    "message": "Furnace cracked during smelt",
                },
                wake_controller=True, processed=False,
            ))
            s.add(WorldEvent(
                event_type="production_goal_replanned", sim_minute=minute,
                target_agent_id=1,
                payload={
                    "goal_id": 77, "new_goal_id": 78,
                    "reason": "Equipment 'bloomery_furnace' broke down",
                },
                wake_controller=True, processed=False,
            ))
            # Another controller's event must not leak into this prompt.
            s.add(WorldEvent(
                event_type="equipment_broken", sim_minute=minute,
                target_agent_id=2,
                payload={"resource_type": "forge_hearth",
                         "message": "SECRET_OTHER_CONTROLLER_EVENT"},
                wake_controller=True, processed=False,
            ))
            # A recently processed event should stay visible as history.
            s.add(WorldEvent(
                event_type="equipment_repaired", sim_minute=minute - 1,
                target_agent_id=1,
                payload={"resource_type": "bloomery_furnace", "condition": 100.0},
                wake_controller=True, processed=True,
            ))
            await s.commit()

            agent = await s.get(Agent, 1)
            context = await AgentService(s).build_context(agent, [])
            prompt = context[0]["content"]
            assert "PRODUCTION, EQUIPMENT AND PENDING EVENTS" in prompt
            assert "PENDING EVENTS FOR YOU" in prompt
            assert "EVENT-DRIVEN PRODUCTION AND EQUIPMENT" in prompt
            assert "[[PRODUCE:" in prompt and "[[DELEGATE:" in prompt
            assert "[minute " in prompt and "equipment_broken" in prompt
            assert "resource_type=bloomery_furnace" in prompt
            assert "condition=19.0" in prompt
            assert "production_goal_replanned" in prompt
            assert "new_goal_id=78" in prompt
            assert "Equipment 'bloomery_furnace' broke down" in prompt
            assert "Ritual stone axe for the group" in prompt
            assert "YOUR PRODUCTION GOALS" in prompt
            assert "bloomery_furnace: status=broken, condition=19.0, uses=1, failures=1, repairs=0" in prompt
            assert "RECENT EVENTS (already processed)" in prompt
            assert "equipment_repaired" in prompt
            assert "SECRET_OTHER_CONTROLLER_EVENT" not in prompt

            # After processing, the event moves from pending to recent history.
            world = WorldService(s)
            marked = await world.mark_events_processed(1, minute)
            assert marked == 2
            await s.commit()
            context2 = await AgentService(s).build_context(agent, [])
            prompt2 = context2[0]["content"]
            assert "PENDING EVENTS FOR YOU: none." in prompt2
            assert "RECENT EVENTS (already processed)" in prompt2
            assert "equipment_broken" in prompt2
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_scheduler_wakes_agent_with_event_and_executes_produce_action(tmp_path, monkeypatch):
    async def scenario():
        engine, s, state = await _setup(tmp_path, "scheduler.db")
        try:
            minute = int(state.world_minute)
            s.add(WorldEvent(
                event_type="equipment_broken", sim_minute=minute,
                target_agent_id=1,
                payload={
                    "resource_type": "bloomery_furnace", "condition": 19.0,
                    "message": "Furnace cracked during scheduled smelt",
                },
                wake_controller=True, processed=False,
            ))
            await s.commit()

            captured: dict = {}

            async def fake_generate(system_prompt=None, messages=None,
                                    max_tokens=None, on_delta=None):
                captured["system_prompt"] = system_prompt
                captured["messages"] = messages
                return (
                    "The furnace broke during smelting. I am commissioning a "
                    "replacement stone axe so the group keeps a working tool.\n"
                    "[[PRODUCE: Emergency stone axe | output=stone_axe; "
                    "quantity=1; unit=piece; requirements=handle_length_m=0.45, "
                    "edge=sharp, binding=secure; verify=edge_sharp, "
                    "binding_secure]]"
                )

            monkeypatch.setattr(llm_service, "generate_stream", fake_generate)
            monkeypatch.setattr(settings, "sim_minutes_per_tick", 1)
            monkeypatch.setattr(settings, "messages_per_tick", 1)

            await Scheduler()._tick(s)
            assert "system_prompt" in captured
            assert "equipment_broken" in captured["system_prompt"]
            assert "bloomery_furnace" in captured["system_prompt"]
            assert "condition=19.0" in captured["system_prompt"]

            goals = list((await s.execute(
                select(ProductionGoal).order_by(ProductionGoal.id)
            )).scalars().all())
            assert goals and goals[-1].title == "Emergency stone axe"
            assert goals[-1].controller_agent_id == 1
            assert goals[-1].output_resource == "stone_axe"

            events = list((await s.execute(
                select(WorldEvent).where(WorldEvent.target_agent_id == 1)
            )).scalars().all())
            assert events and all(e.processed is True for e in events)

            logs = list((await s.execute(
                select(EventLog).where(EventLog.event_type == "event_agent_activated")
            )).scalars().all())
            assert any(log.agent_id == 1 for log in logs)

            messages = list((await s.execute(
                select(Message).order_by(Message.id.desc()).limit(3)
            )).scalars().all())
            assert any(
                "furnace broke" in (m.content or "")
                and "[[PRODUCE" not in (m.content or "")
                for m in messages
            )
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_contracts_block_exposes_delegated_production_details(tmp_path):
    async def scenario():
        engine, s, state = await _setup(tmp_path, "prompt_contract.db", two_agents=True)
        try:
            terms = {
                "kind": "production_task",
                "status": "active",
                "client_agent_id": 1,
                "client_human_id": 1,
                "client_name": "Aya",
                "supplier_agent_id": 2,
                "supplier_agent_name": "Controller Two",
                "output_resource": "bloom_iron",
                "quantity": 1.0,
                "unit": "kg",
                "requirements": {"grade": "bloom"},
                "verification": ["iron_ok"],
                "deadline_minute": 10000,
                "goal_id": 42,
                "scheduled": True,
                "payment_resource": "fish",
                "payment_amount": 2.0,
                "payment_locked": True,
                "replans": [{"from_goal_id": 41, "to_goal_id": 42,
                             "reason": "furnace broke"}],
            }
            agreement = Agreement(
                title="Bloom iron supply", description="Delegated bloom",
                terms=terms, is_active=True,
                created_at=datetime.utcnow(),
            )
            s.add(agreement)
            await s.commit()
            agent = await s.get(Agent, 1)
            prompt = (await AgentService(s).build_context(agent, []))[0]["content"]
            assert "[production:active]" in prompt
            assert "Bloom iron supply" in prompt
            assert "supplier=Controller Two (agent 2)" in prompt
            assert "output 1.0 kg bloom_iron" in prompt
            assert "goal_id=42" in prompt
            assert "scheduled=True" in prompt
            assert "replans=1" in prompt
            assert "payment 2.0 fish (locked=True)" in prompt
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())
