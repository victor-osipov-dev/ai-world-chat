"""Stage 30 tests: event queue priorities, deduplication/grouping, grouped
prompt summaries, queue API and SSE push contract."""
import asyncio
import os

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.routes import world_event_queue, world_event_stream, world_events
from app.models.models import Agent, Base, WorldEvent
from app.services.agent_service import AgentService
from app.services.event_journal_service import (
    EventJournalService, event_dedup_key, event_entity, event_priority,
    priority_label,
)
from app.services.world_service import WorldService


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="stage30.db"):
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
    from app.models.models import SimulationState
    state = (await s.execute(select(SimulationState).limit(1))).scalar_one()
    return engine, s, state


def test_event_queue_priorities_deduplication_and_api(tmp_path):
    async def scenario():
        engine, s, state = await _setup(tmp_path, "queue_api.db")
        try:
            minute = int(state.world_minute)
            events = [
                WorldEvent(
                    event_type="equipment_broken", sim_minute=minute + 10,
                    target_agent_id=1,
                    payload={"resource_type": "bloomery_furnace",
                             "unit_index": 1, "goal_id": 1,
                             "condition": 19.0, "message": "crack A"},
                    wake_controller=True, processed=False,
                ),
                WorldEvent(
                    event_type="equipment_broken", sim_minute=minute + 20,
                    target_agent_id=1,
                    payload={"resource_type": "bloomery_furnace",
                             "unit_index": 1, "goal_id": 2,
                             "condition": 18.0, "message": "crack B"},
                    wake_controller=True, processed=False,
                ),
                WorldEvent(
                    event_type="equipment_broken", sim_minute=minute + 30,
                    target_agent_id=1,
                    payload={"resource_type": "bloomery_furnace",
                             "unit_index": 1, "goal_id": 3,
                             "condition": 17.0, "message": "crack C"},
                    wake_controller=True, processed=False,
                ),
                WorldEvent(
                    event_type="production_goal_verified", sim_minute=minute + 15,
                    target_agent_id=1,
                    payload={"goal_id": 5, "resource_type": "bloomery_furnace",
                             "output_resource": "stone_axe", "verified": True},
                    wake_controller=True, processed=False,
                ),
                WorldEvent(
                    event_type="production_goal_verified", sim_minute=minute + 25,
                    target_agent_id=1,
                    payload={"goal_id": 5, "resource_type": "bloomery_furnace",
                             "output_resource": "stone_axe", "verified": True},
                    wake_controller=True, processed=False,
                ),
                WorldEvent(
                    event_type="production_goal_rescheduled", sim_minute=minute + 40,
                    target_agent_id=1,
                    payload={"goal_id": 6, "reason": "actor unavailable"},
                    wake_controller=True, processed=False,
                ),
                WorldEvent(
                    event_type="logistics_shipment_dispatched",
                    sim_minute=minute + 5, target_agent_id=1,
                    payload={"shipment_id": 9, "resource": "coal",
                             "leg_index": 1, "legs_total": 2},
                    wake_controller=True, processed=False,
                ),
                WorldEvent(
                    event_type="equipment_repaired", sim_minute=minute + 1,
                    target_agent_id=1,
                    payload={"resource_type": "bloomery_furnace",
                             "unit_index": 1, "condition": 100.0},
                    wake_controller=True, processed=True,
                ),
                WorldEvent(
                    event_type="equipment_broken", sim_minute=minute + 45,
                    target_agent_id=2,
                    payload={"resource_type": "forge_hearth", "message": "OTHER"},
                    wake_controller=True, processed=False,
                ),
            ]
            s.add_all(events)
            await s.commit()
            # Entity/priority helpers are world-state independent.
            assert event_priority(events[0]) == 100
            assert priority_label(100) == "critical"
            assert event_entity(events[3]) == ("goal", "5")
            assert event_entity(events[0]) == ("equipment", "bloomery_furnace#1")
            assert event_dedup_key(events[1]) == (
                "equipment_broken:equipment:bloomery_furnace#1"
            )

            svc = EventJournalService(s)
            queue = await svc.pending_queue(1, limit=2)
            summary = queue["summary"]
            assert summary["pending_total"] == 7
            assert summary["group_count"] == 4
            assert summary["duplicates_collapsed"] == 3
            assert summary["shown_groups"] == 2
            assert summary["omitted_groups"] == 2
            assert summary["omitted_events"] == 3
            assert summary["omitted_by_type"] == {
                "production_goal_verified": 2,
                "logistics_shipment_dispatched": 1,
            }
            assert summary["priority_groups"] == {
                "critical": {"groups": 2, "events": 4},
                "high": {"groups": 1, "events": 2},
                "low": {"groups": 1, "events": 1},
            }
            assert summary["by_entity_kind"] == {
                "equipment": 1, "goal": 2, "shipment": 1,
            }
            assert summary["earliest_minute"] == minute + 5
            assert summary["latest_minute"] == minute + 40
            top = queue["groups"]
            assert len(top) == 2
            first, second = top
            assert first["event_type"] == "equipment_broken"
            assert first["priority"] == 100 and first["occurrence_count"] == 3
            assert first["event_ids"] == [events[0].id, events[1].id, events[2].id]
            assert first["first_minute"] == minute + 10
            assert first["last_minute"] == minute + 30
            assert first["latest_event_id"] == events[2].id
            assert "crack C" in first["line"] and "x3 occurrences" in first["line"]
            assert second["event_type"] == "production_goal_rescheduled"
            assert second["priority"] == 90 and second["occurrence_count"] == 1
            assert second["entity_kind"] == "goal" and second["entity_id"] == "6"

            # Priority override and explicit dedup_key grouping.
            synthetic = [
                WorldEvent(id=901, event_type="custom", sim_minute=1,
                           payload={"dedup_key": "custom-key", "priority": 99,
                                    "message": "first"}),
                WorldEvent(id=902, event_type="custom", sim_minute=2,
                           payload={"dedup_key": "custom-key", "priority": 99,
                                    "message": "second"}),
            ]
            grouped = EventJournalService.group_events(synthetic)
            assert len(grouped) == 1
            assert grouped[0]["occurrence_count"] == 2
            assert grouped[0]["priority"] == 99
            assert grouped[0]["line"].startswith("[P99 critical]")

            # Journal exposes priority/dedup metadata and priority counts.
            journal = await world_events(
                controller_agent_id=1, status="pending", event_type=None,
                limit=50, offset=0, session=s,
            )
            assert journal["summary"]["pending_by_priority"] == {
                "critical": 4, "high": 2, "low": 1,
            }
            broken = next(e for e in journal["events"]
                          if e["event_type"] == "equipment_broken")
            assert broken["priority"] == 100
            assert broken["priority_label"] == "critical"
            assert broken["dedup_key"] == (
                "equipment_broken:equipment:bloomery_furnace#1"
            )
            assert all("OTHER" not in str(e["payload"]) for e in journal["events"])

            api_queue = await world_event_queue(
                controller_agent_id=1, minute=None, limit=2, session=s
            )
            assert api_queue["summary"] == summary
            assert [g["event_type"] for g in api_queue["groups"]] == [
                "equipment_broken", "production_goal_rescheduled",
            ]

            from app.main import app
            paths = app.openapi()["paths"]
            assert "/api/world/events/queue" in paths
            assert "/api/world/events/stream" in paths
            stream = await world_event_stream(
                controller_agent_id=1, interval=1.0, limit=5, session=s
            )
            assert stream.media_type == "text/event-stream"
            assert stream.headers["cache-control"] == "no-cache"
            await stream.body_iterator.aclose()

            from fastapi import HTTPException
            try:
                await world_event_queue(
                    controller_agent_id=999, minute=None, limit=2, session=s
                )
                assert False, "unknown controller queue must return 404"
            except HTTPException as exc:
                assert exc.status_code == 404
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_prompt_uses_grouped_prioritized_queue_and_collapses_duplicates(tmp_path):
    async def scenario():
        engine, s, state = await _setup(tmp_path, "prompt_queue30.db")
        try:
            minute = int(state.world_minute)
            for i in range(1, 16):
                s.add(WorldEvent(
                    event_type="equipment_broken", sim_minute=minute + i,
                    target_agent_id=1,
                    payload={"resource_type": "bloomery_furnace", "unit_index": 2,
                             "goal_id": i,
                             "message": f"DUP-{i}"},
                    wake_controller=True, processed=False,
                ))
            for i in range(1, 6):
                s.add(WorldEvent(
                    event_type="production_goal_rescheduled",
                    sim_minute=minute + 20 + i, target_agent_id=1,
                    payload={"goal_id": 100 + i, "reason": f"RESCHED-{i}"},
                    wake_controller=True, processed=False,
                ))
            s.add(WorldEvent(
                event_type="logistics_shipment_dispatched",
                sim_minute=minute + 30, target_agent_id=1,
                payload={"shipment_id": 50, "resource": "coal"},
                wake_controller=True, processed=False,
            ))
            s.add(WorldEvent(
                event_type="equipment_broken", sim_minute=minute + 40,
                target_agent_id=2,
                payload={"resource_type": "bloomery_furnace",
                         "message": "SECRET-OTHER-CONTROLLER"},
                wake_controller=True, processed=False,
            ))
            await s.commit()
            agent = await s.get(Agent, 1)
            block = await AgentService(s)._production_events_block(
                agent, minute + 60
            )
            # 15 + 5 + 1 = 21 pending events -> 7 groups (14 duplicate collapses).
            assert (
                "PENDING EVENTS FOR YOU (21 unprocessed in 7 unique group(s); "
                "showing top 7 by priority/recency, highest first"
            ) in block
            assert (
                "PENDING QUEUE SUMMARY: 21 pending event(s) in 7 unique group(s); "
                "showing top 7; omitted 0 group(s)/0 event(s) by type: none; "
                "duplicates collapsed: 14; priority groups: critical:6g/20e, "
                "low:1g/1e; entity groups: equipment=1, goal=5, shipment=1; "
                f"pending event minutes {minute + 1}-{minute + 30}."
            ) in block
            lines = [line for line in block.splitlines()
                     if line.startswith("- [P")]
            assert len(lines) == 7
            assert lines[0].startswith("[P100 critical]") or \
                lines[0].startswith("- [P100 critical]")
            assert "[x15 occurrences; minutes " in lines[0]
            assert "DUP-15" in block and "DUP-1 " not in block
            assert "RESCHED-5" in block and "RESCHED-4" in block and "RESCHED-3" in block
            assert "RESCHED-2" in block and "RESCHED-1" in block
            assert "SECRET-OTHER-CONTROLLER" not in block
            assert "RECENT EVENTS" not in block  # none processed in this queue
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_ui_contains_sse_queue_push_contract():
    from pathlib import Path
    html = Path("app/templates/index.html").read_text(encoding="utf-8")
    assert "world-event-stream-status" in html
    assert "world-event-queue-summary" in html
    assert "/api/world/events/stream" in html
    assert "EventSource" in html
    assert "openEventStream" in html
    assert "renderEventQueueSummary" in html
    assert "world-event-journal" in html
