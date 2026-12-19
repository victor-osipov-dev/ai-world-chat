"""Stage 27 tests: controller event journal API, queue summarization in prompts
and PRODUCE/DELEGATE marker parsing for the LLM benchmark."""
import asyncio
import os

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.routes import AckEventsRequest, acknowledge_world_events, world_events
from app.models.models import (
    Agent, Base, EventLog, SimulationState, WorldEvent,
)
from app.services.agent_service import AgentService, DELEGATE_RE, PRODUCE_RE
from app.services.cooperation_service import CooperationService
from app.services.event_journal_service import (
    EventJournalError, EventJournalService,
)
from app.services.world_service import WorldService


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="stage27.db", two_agents=True):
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


def test_event_journal_summary_filtering_and_acknowledgement(tmp_path):
    async def scenario():
        engine, s, state = await _setup(tmp_path, "journal.db")
        try:
            minute = int(state.world_minute)
            ev1 = WorldEvent(
                event_type="equipment_broken", sim_minute=minute + 10,
                target_agent_id=1,
                payload={"resource_type": "bloomery_furnace", "condition": 19.0,
                         "message": "Furnace cracked"}, wake_controller=True,
                processed=False,
            )
            ev2 = WorldEvent(
                event_type="equipment_broken", sim_minute=minute + 20,
                target_agent_id=1,
                payload={"resource_type": "bloomery_furnace", "unit_index": 2,
                         "condition": 18.0}, wake_controller=True, processed=False,
            )
            ev3 = WorldEvent(
                event_type="production_goal_verified", sim_minute=minute + 30,
                target_agent_id=1,
                payload={"goal_id": 9, "output_resource": "stone_axe",
                         "verified": True}, wake_controller=True, processed=False,
            )
            ev4 = WorldEvent(
                event_type="equipment_repaired", sim_minute=minute + 5,
                target_agent_id=1,
                payload={"resource_type": "bloomery_furnace", "condition": 100.0},
                wake_controller=True, processed=True,
            )
            other = WorldEvent(
                event_type="equipment_broken", sim_minute=minute + 20,
                target_agent_id=2,
                payload={"resource_type": "forge_hearth",
                         "message": "OTHER_CONTROLLER_SECRET"}, wake_controller=True,
                processed=False,
            )
            s.add_all([ev1, ev2, ev3, ev4, other])
            await s.commit()

            svc = EventJournalService(s)
            summary = await svc.controller_summary(1)
            assert summary["pending_count"] == 3
            assert summary["processed_count"] == 1
            assert summary["total_count"] == 4
            assert summary["pending_by_type"] == {
                "equipment_broken": 2, "production_goal_verified": 1,
            }
            assert summary["earliest_pending_minute"] == minute + 10
            assert summary["latest_pending_minute"] == minute + 30

            # Controller journal: newest first, bounded and filterable.
            journal = await svc.journal(1, status="all", limit=2, offset=0)
            assert journal["total"] == 4
            assert journal["returned"] == 2
            assert journal["has_more"] is True
            assert [e["id"] for e in journal["events"]] == [ev3.id, ev2.id]
            assert journal["events"][0]["processed"] is False
            assert "production_goal_verified" in journal["events"][0]["summary"]
            assert journal["events"][0]["controller_name"] == "Controller One"
            page2 = await svc.journal(1, status="all", limit=2, offset=2)
            assert [e["id"] for e in page2["events"]] == [ev1.id, ev4.id]
            assert page2["has_more"] is False

            filtered = await svc.journal(1, status="pending",
                                         event_type="equipment_broken")
            assert filtered["total"] == 2
            assert [e["id"] for e in filtered["events"]] == [ev2.id, ev1.id]
            assert filtered["summary"]["pending_count"] == 3

            # World journal includes every controller with names and counts.
            world = await svc.journal(None, status="pending", limit=10)
            assert world["total"] == 4
            assert world["summary"]["controllers_with_pending"] == 2
            ids = {e["id"] for e in world["events"]}
            assert {ev1.id, ev2.id, ev3.id, other.id} <= ids
            assert all(e["controller_name"] in (
                "Controller One", "Controller Two", None
            ) for e in world["events"])

            # API route helper exposes the same journal.
            api_journal = await world_events(
                controller_agent_id=1, status="pending", event_type=None,
                limit=50, offset=0, session=s,
            )
            assert api_journal["summary"]["pending_count"] == 3
            assert api_journal["returned"] == 3

            # Selective acknowledgement cannot touch another controller's event
            # and reports ignored ids honestly.
            ack = await acknowledge_world_events(
                AckEventsRequest(controller_agent_id=1,
                                 event_ids=[ev1.id, other.id]),
                session=s,
            )
            assert ack["acknowledged"] == 1
            assert ack["event_ids"] == [ev1.id]
            assert ack["missing_event_ids"] == [other.id]
            assert ack["remaining_pending"] == 2
            await s.refresh(ev1)
            await s.refresh(other)
            assert ev1.processed is True
            assert other.processed is False

            # Time-bounded acknowledgement marks only older pending events.
            ack2 = await svc.acknowledge(1, up_to_minute=minute + 20)
            assert ack2["acknowledged"] == 1
            assert ack2["event_ids"] == [ev2.id]
            assert ack2["remaining_pending"] == 1
            await s.refresh(ev3)
            assert ev3.processed is False
            summary2 = await svc.controller_summary(1)
            assert summary2["pending_count"] == 1
            assert summary2["processed_count"] == 3
            assert summary2["pending_by_type"] == {"production_goal_verified": 1}

            logs = list((await s.execute(
                select(EventLog).where(
                    EventLog.event_type == "controller_events_acknowledged"
                )
            )).scalars().all())
            assert len(logs) == 2
            assert logs[0].agent_id == 1 and logs[0].payload["acknowledged"] == 1
            assert logs[0].payload["filtered_by_ids"] is True
            assert logs[1].payload["up_to_minute"] == minute + 20

            # Bad input is rejected, unknown controllers are not silently accepted.
            try:
                await svc.journal(1, status="bogus")
                assert False, "expected EventJournalError for bad status"
            except EventJournalError:
                pass
            try:
                await svc.journal(999)
                assert False, "expected EventJournalError for unknown controller"
            except EventJournalError:
                pass
            assert (await svc.global_summary())["controllers_with_pending"] == 2
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_prompt_summarizes_long_pending_queue_without_losing_events(tmp_path):
    async def scenario():
        engine, s, state = await _setup(tmp_path, "prompt_queue.db")
        try:
            minute = int(state.world_minute)
            for i in range(1, 26):
                if i <= 13:
                    etype = "equipment_broken" if i % 2 == 1 else "production_goal_replanned"
                else:
                    etype = "production_goal_rescheduled"
                payload = {
                    "goal_id": i,
                    "message": f"QUEUE-EVENT-{i}",
                    "resource_type": "bloomery_furnace" if i <= 13 else "forge_hearth",
                }
                s.add(WorldEvent(
                    event_type=etype, sim_minute=minute + i,
                    target_agent_id=1, payload=payload,
                    wake_controller=True, processed=False,
                ))
            s.add(WorldEvent(
                event_type="equipment_broken", sim_minute=minute + 25,
                target_agent_id=2,
                payload={"message": "SECRET-OTHER-QUEUE"}, wake_controller=True,
                processed=False,
            ))
            await s.commit()

            agent = await s.get(Agent, 1)
            block = await AgentService(s)._production_events_block(
                agent, minute + 25
            )
            assert (
                "PENDING EVENTS FOR YOU (25 unprocessed in 19 unique group(s); "
                "showing top 12 by priority/recency, highest first"
            ) in block
            assert (
                "PENDING QUEUE SUMMARY: 25 pending event(s) in 19 unique group(s); "
                "showing top 12; omitted 7 group(s)/7 event(s) by type: "
                "production_goal_replanned=6, production_goal_rescheduled=1; "
                "duplicates collapsed: 6; priority groups: critical:19g/25e; "
                "entity groups: equipment=1, goal=18; pending event minutes "
                f"{minute + 1}-{minute + 25}."
            ) in block
            # Seven equipment_broken events collapsed into one priority-100
            # group; top 12 groups = 1 collapsed equipment group + 11 newest
            # priority-90 rescheduled goals; 7 older groups are summarized.
            prompt_lines = [line for line in block.splitlines()
                            if line.startswith("- [P")]
            assert len(prompt_lines) == 12
            assert "[P100 critical]" in block and "[P90 critical]" in block
            assert "QUEUE-EVENT-13" in block
            assert "[x7 occurrences; minutes " in block
            assert "QUEUE-EVENT-25" in block and "QUEUE-EVENT-15" in block
            assert "QUEUE-EVENT-14" not in block
            assert "QUEUE-EVENT-12" not in block
            assert "SECRET-OTHER-QUEUE" not in block
            # Journal and prompt agree on the same 25 pending events.
            summary = await EventJournalService(s).controller_summary(1)
            assert summary["pending_count"] == 25
            assert summary["pending_by_type"] == {
                "equipment_broken": 7,
                "production_goal_replanned": 6,
                "production_goal_rescheduled": 12,
            }
            assert summary["earliest_pending_minute"] == minute + 1
            assert summary["latest_pending_minute"] == minute + 25

            # A short pending queue keeps the original compact prompt without
            # an overflow summary.
            for ev in (await s.execute(
                select(WorldEvent).where(WorldEvent.target_agent_id == 1)
            )).scalars().all():
                await s.delete(ev)
            await s.commit()
            s.add(WorldEvent(
                event_type="equipment_broken", sim_minute=minute + 1,
                target_agent_id=1, payload={"message": "SHORT-QUEUE"},
                wake_controller=True, processed=False,
            ))
            await s.commit()
            short = await AgentService(s)._production_events_block(
                agent, minute + 5
            )
            assert "PENDING EVENTS FOR YOU (unprocessed; you were woken because" in short
            assert "PENDING QUEUE SUMMARY" not in short
            assert "SHORT-QUEUE" in short
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_produce_and_delegate_benchmark_parsers(tmp_path):
    async def scenario():
        engine, s, state = await _setup(tmp_path, "parsers.db", two_agents=True)
        try:
            produce_spec = (
                "Emergency stone axe | output=stone_axe; quantity=1; "
                "unit=piece; requirements=handle_length_m=0.45, edge=sharp, "
                "binding=secure; verify=edge_sharp, binding_secure"
            )
            delegate_spec = (
                "Delegate iron smelt | client=Aya; supplier=Controller Two; "
                "output=bloom_iron; quantity=2; unit=kg; "
                "requirements=grade=bloom, carbon_pct=0.2; verify=iron_ok; "
                "deadline_hours=48; payment_resource=fish; payment_amount=3"
            )
            parsed_produce = AgentService._parse_produce_spec(produce_spec)
            assert parsed_produce is not None
            assert parsed_produce["output_resource"] == "stone_axe"
            assert parsed_produce["quantity"] == 1.0
            assert parsed_produce["requirements"] == {
                "handle_length_m": 0.45, "edge": "sharp", "binding": "secure",
            }
            assert parsed_produce["verification"] == ["edge_sharp", "binding_secure"]

            parsed_delegate = AgentService._parse_delegate_spec(delegate_spec)
            assert parsed_delegate is not None
            assert parsed_delegate["client"] == "Aya"
            assert parsed_delegate["supplier"] == "Controller Two"
            assert parsed_delegate["output_resource"] == "bloom_iron"
            assert parsed_delegate["requirements"]["grade"] == "bloom"
            assert parsed_delegate["deadline_hours"] == 48.0
            assert parsed_delegate["payment_resource"] == "fish"
            assert parsed_delegate["payment_amount"] == 3.0

            # Malformed markers are rejected by the same parsers the benchmark
            # validates against.
            assert AgentService._parse_produce_spec("only a title") is None
            assert AgentService._parse_produce_spec(
                "broken | output=stone_axe; quantity=1"
            ) is None
            assert AgentService._parse_delegate_spec(
                "broken | client=Aya; supplier=Controller Two; output=bloom_iron"
            ) is None

            text = (
                "We need tools and should share the work.\n"
                f"[[PRODUCE: {produce_spec}]]\n"
                f"[[DELEGATE: {delegate_spec}]]\n"
            )
            assert len(PRODUCE_RE.findall(text)) == 1
            assert len(DELEGATE_RE.findall(text)) == 1
            directives = CooperationService.parse_directives(text)
            assert directives["produces"] == [produce_spec]
            assert directives["delegates"] == [delegate_spec]

            # Models also emit the bracket-then-text variant without a colon
            # or closing brackets; it is a real PRODUCE/DELEGATE action.
            variant = (
                "[[PRODUCE]] " + produce_spec + "\n"
                "[[DELEGATE]] " + delegate_spec
            )
            assert PRODUCE_RE.findall(variant) == [produce_spec]
            assert DELEGATE_RE.findall(variant) == [delegate_spec]
            variant_directives = CooperationService.parse_directives(variant)
            assert variant_directives["produces"] == [produce_spec]
            assert variant_directives["delegates"] == [delegate_spec]
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())
