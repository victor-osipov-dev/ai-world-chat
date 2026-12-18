"""Controller event journal: inspect, summarize and acknowledge WorldEvent rows.

WorldEvent rows are the controller's event-driven wake queue. The agent prompt
only shows a bounded window of pending events, so long queues need an explicit
summary (total count, counts by event type and time span) and a read/ack API
that does not lose events. Acknowledging uses the same `processed` flag the
scheduler and `WorldService.mark_events_processed` use; no event is deleted.
"""
from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.models import Agent, EventLog, WorldEvent


class EventJournalError(ValueError):
    pass


_EVENT_SUMMARY_KEYS = (
    "goal_id", "new_goal_id", "operation_id", "process_id",
    "output_resource", "output_quantity", "unit", "verified",
    "reason", "error", "resource_type", "resource", "amount",
    "condition", "condition_before", "condition_after",
    "goal_status", "scheduled_end_minute", "agreement_id",
    "contract_status", "status", "payment_resource", "payment_amount",
    "message", "human_name", "human_id",
)


def format_world_event(event: WorldEvent) -> str:
    """Human-readable one-line summary shared by prompts and the journal API."""
    payload = dict(event.payload or {})
    parts = []
    for key in _EVENT_SUMMARY_KEYS:
        value = payload.get(key)
        if value in (None, "", [], {}):
            continue
        parts.append(f"{key}={value}")
    if not parts:
        for key, value in payload.items():
            if isinstance(value, (str, int, float, bool)) and value not in ("", None):
                parts.append(f"{key}={value}")
            if len(parts) >= 4:
                break
    text = f"[minute {event.sim_minute}] {event.event_type}"
    if parts:
        text += ": " + ", ".join(parts)
    return text[:500]


def _round(value, digits: int = 3):
    if value is None:
        return None
    return round(float(value), digits)


class EventJournalService:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def _require_agent(self, controller_agent_id: int) -> Agent:
        agent = await self.session.get(Agent, int(controller_agent_id))
        if agent is None:
            raise EventJournalError(
                f"Controller agent {controller_agent_id} not found"
            )
        return agent

    async def _type_counts(self, *conditions) -> dict[str, int]:
        rows = list((await self.session.execute(
            select(WorldEvent.event_type, func.count(WorldEvent.id))
            .where(*conditions)
            .group_by(WorldEvent.event_type)
            .order_by(func.count(WorldEvent.id).desc(), WorldEvent.event_type)
        )).all())
        return {str(event_type): int(count) for event_type, count in rows}

    async def controller_summary(self, controller_agent_id: int) -> dict:
        controller_id = int(controller_agent_id)
        pending_conditions = (
            WorldEvent.target_agent_id == controller_id,
            WorldEvent.processed == False,  # noqa: E712
        )
        processed_conditions = (
            WorldEvent.target_agent_id == controller_id,
            WorldEvent.processed == True,  # noqa: E712
        )
        pending_count = int((await self.session.execute(
            select(func.count(WorldEvent.id)).where(*pending_conditions)
        )).scalar_one() or 0)
        processed_count = int((await self.session.execute(
            select(func.count(WorldEvent.id)).where(*processed_conditions)
        )).scalar_one() or 0)
        bounds = (await self.session.execute(
            select(func.min(WorldEvent.sim_minute), func.max(WorldEvent.sim_minute))
            .where(*pending_conditions)
        )).one()
        pending_by_type = await self._type_counts(*pending_conditions)
        return {
            "controller_agent_id": controller_id,
            "pending_count": pending_count,
            "processed_count": processed_count,
            "total_count": pending_count + processed_count,
            "pending_by_type": pending_by_type,
            "earliest_pending_minute": int(bounds[0]) if bounds[0] is not None else None,
            "latest_pending_minute": int(bounds[1]) if bounds[1] is not None else None,
        }

    async def global_summary(self) -> dict:
        pending_conditions = (WorldEvent.processed == False,)  # noqa: E712
        processed_conditions = (WorldEvent.processed == True,)  # noqa: E712
        pending_count = int((await self.session.execute(
            select(func.count(WorldEvent.id)).where(*pending_conditions)
        )).scalar_one() or 0)
        processed_count = int((await self.session.execute(
            select(func.count(WorldEvent.id)).where(*processed_conditions)
        )).scalar_one() or 0)
        bounds = (await self.session.execute(
            select(func.min(WorldEvent.sim_minute), func.max(WorldEvent.sim_minute))
            .where(*pending_conditions)
        )).one()
        pending_by_type = await self._type_counts(*pending_conditions)
        controller_rows = list((await self.session.execute(
            select(WorldEvent.target_agent_id, func.count(WorldEvent.id))
            .where(*pending_conditions)
            .group_by(WorldEvent.target_agent_id)
            .order_by(func.count(WorldEvent.id).desc())
        )).all())
        names = {
            a.id: a.name for a in (await self.session.execute(
                select(Agent).order_by(Agent.id)
            )).scalars().all()
        }
        by_controller = [
            {
                "controller_agent_id": int(aid) if aid is not None else None,
                "controller_name": names.get(aid) if aid is not None else "System",
                "pending_count": int(count),
            }
            for aid, count in controller_rows[:20]
        ]
        return {
            "pending_count": pending_count,
            "processed_count": processed_count,
            "total_count": pending_count + processed_count,
            "pending_by_type": pending_by_type,
            "earliest_pending_minute": int(bounds[0]) if bounds[0] is not None else None,
            "latest_pending_minute": int(bounds[1]) if bounds[1] is not None else None,
            "controllers_with_pending": len(controller_rows),
            "pending_by_controller": by_controller,
        }

    @staticmethod
    def _event_dict(event: WorldEvent, controller_name: str | None = None) -> dict:
        return {
            "id": event.id,
            "event_type": event.event_type,
            "sim_minute": int(event.sim_minute or 0),
            "controller_agent_id": event.target_agent_id,
            "target_agent_id": event.target_agent_id,
            "controller_name": controller_name,
            "human_id": event.human_id,
            "processed": bool(event.processed),
            "wake_controller": bool(event.wake_controller),
            "payload": event.payload or {},
            "summary": format_world_event(event),
        }

    async def journal(self, controller_agent_id: int | None = None,
                      status: str = "all",
                      event_type: str | None = None,
                      limit: int = 50, offset: int = 0) -> dict:
        status = (status or "all").strip().lower()
        if status not in ("all", "pending", "processed"):
            raise EventJournalError("status must be one of: all, pending, processed")
        conditions = []
        controller_name = None
        if controller_agent_id is not None:
            agent = await self._require_agent(controller_agent_id)
            controller_name = agent.name
            conditions.append(WorldEvent.target_agent_id == int(controller_agent_id))
        if status == "pending":
            conditions.append(WorldEvent.processed == False)  # noqa: E712
        elif status == "processed":
            conditions.append(WorldEvent.processed == True)  # noqa: E712
        if event_type:
            conditions.append(WorldEvent.event_type == str(event_type))

        limit = max(1, min(int(limit), 200))
        offset = max(0, int(offset))
        total = int((await self.session.execute(
            select(func.count(WorldEvent.id)).where(*conditions)
        )).scalar_one() or 0)
        rows = list((await self.session.execute(
            select(WorldEvent)
            .where(*conditions)
            .order_by(WorldEvent.sim_minute.desc(), WorldEvent.id.desc())
            .offset(offset).limit(limit)
        )).scalars().all())
        names: dict[int, str] = {}
        if controller_agent_id is None:
            names = {
                a.id: a.name for a in (await self.session.execute(
                    select(Agent).order_by(Agent.id)
                )).scalars().all()
            }
        events = [
            self._event_dict(
                row,
                controller_name if controller_agent_id is not None
                else (names.get(row.target_agent_id) if row.target_agent_id is not None
                      else "System"),
            )
            for row in rows
        ]
        if controller_agent_id is not None:
            summary = await self.controller_summary(controller_agent_id)
        else:
            summary = await self.global_summary()
        return {
            "controller_agent_id": controller_agent_id,
            "controller_name": controller_name,
            "status_filter": status,
            "event_type_filter": event_type,
            "summary": summary,
            "events": events,
            "total": total,
            "limit": limit,
            "offset": offset,
            "returned": len(events),
            "has_more": offset + len(events) < total,
        }

    async def acknowledge(self, controller_agent_id: int,
                          event_ids: list[int] | None = None,
                          up_to_minute: int | None = None,
                          commit: bool = False) -> dict:
        await self._require_agent(controller_agent_id)
        conditions = [
            WorldEvent.target_agent_id == int(controller_agent_id),
            WorldEvent.processed == False,  # noqa: E712
        ]
        requested: list[int] | None = None
        if event_ids is not None:
            requested = sorted({int(x) for x in event_ids})
            conditions.append(WorldEvent.id.in_(requested))
        if up_to_minute is not None:
            conditions.append(WorldEvent.sim_minute <= int(up_to_minute))
        rows = list((await self.session.execute(
            select(WorldEvent).where(*conditions).order_by(WorldEvent.id)
        )).scalars().all())
        acked_ids = [int(row.id) for row in rows]
        for row in rows:
            row.processed = True
        if acked_ids:
            self.session.add(EventLog(
                event_type="controller_events_acknowledged",
                agent_id=int(controller_agent_id),
                payload={
                    "acknowledged": len(acked_ids),
                    "event_ids": acked_ids[:100],
                    "up_to_minute": int(up_to_minute) if up_to_minute is not None else None,
                    "filtered_by_ids": requested is not None,
                },
            ))
        remaining = int((await self.session.execute(
            select(func.count(WorldEvent.id)).where(
                WorldEvent.target_agent_id == int(controller_agent_id),
                WorldEvent.processed == False,  # noqa: E712
            )
        )).scalar_one() or 0)
        if commit:
            await self.session.commit()
        else:
            await self.session.flush()
        missing_requested = (
            sorted(set(requested) - set(acked_ids)) if requested is not None else []
        )
        return {
            "controller_agent_id": int(controller_agent_id),
            "acknowledged": len(acked_ids),
            "event_ids": acked_ids,
            "missing_event_ids": missing_requested,
            "remaining_pending": remaining,
            "up_to_minute": int(up_to_minute) if up_to_minute is not None else None,
        }
