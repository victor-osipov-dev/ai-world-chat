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
    "hunger", "health", "food", "water", "energy",
)

# Queue priority policy (higher = more urgent). Explicitly a simulation
# triage policy, not a physical constant; payload["priority"] can override it.
CRITICAL_HUMAN_WAKE_REASONS = frozenset({
    "hunger", "health", "low_food", "low_water",
})
CRITICAL_EVENT_TYPES = frozenset({
    "human_death",
    "equipment_broken",
    "production_goal_failed",
    "loan_defaulted",
    "production_contract_breached",
    "production_goal_replanned",
    "loan_overdue",
})

EVENT_PRIORITY_MAP: dict[str, int] = {
    "human_death": 100,
    "equipment_broken": 100,
    "production_goal_failed": 100,
    "loan_defaulted": 100,
    "production_contract_breached": 100,
    "production_goal_replanned": 90,
    "production_goal_rescheduled": 90,
    "loan_overdue": 90,
    "equipment_repaired": 80,
    "production_goal_verified": 80,
    "human_wake": 80,
    "loan_due": 75,
    "production_contract_completed": 65,
    "logistics_staged_cargo_refunded": 65,
    "logistics_shipment_delivered": 60,
    "production_logistics_delivered": 60,
    "logistics_shipment_dispatched": 30,
    "production_goal_scheduled": 30,
    "production_goal_planned": 30,
    "controller_events_acknowledged": 10,
}


def event_priority(event: WorldEvent) -> int:
    payload = event.payload or {}
    override = payload.get("priority")
    if isinstance(override, (int, float)) and not isinstance(override, bool):
        return int(max(0, min(100, round(override))))
    event_type = str(event.event_type)
    if event_type == "human_wake":
        if str(payload.get("reason") or "") in CRITICAL_HUMAN_WAKE_REASONS:
            return 100
        return int(EVENT_PRIORITY_MAP.get("human_wake", 80))
    return int(EVENT_PRIORITY_MAP.get(event_type, 50))


def is_critical_event(event: WorldEvent) -> bool:
    """Critical events must wake controllers promptly, not on a calendar."""
    if str(event.event_type or "") in CRITICAL_EVENT_TYPES:
        return True
    return event_priority(event) >= 90


def priority_label(score: int) -> str:
    if score >= 90:
        return "critical"
    if score >= 70:
        return "high"
    if score >= 40:
        return "normal"
    return "low"


def event_entity(event: WorldEvent) -> tuple[str, str] | None:
    """Entity a queue event is about: equipment unit, goal, agreement, etc."""
    payload = event.payload or {}
    event_type = str(event.event_type or "")
    # Production goal events are about the goal even when their payload also
    # mentions the equipment/resource involved in the failure.
    if event_type.startswith("production_goal_"):
        for key in ("new_goal_id", "goal_id"):
            if payload.get(key) is not None:
                return ("goal", str(payload[key]))
    agreement_id = payload.get("agreement_id")
    if agreement_id is not None and (
        event_type.startswith("production_contract_")
        or event_type.startswith("loan_")
        or event_type.startswith("agreement_")
        or event_type.startswith("contract_")
    ):
        return ("agreement", str(agreement_id))
    resource_type = payload.get("resource_type")
    if resource_type:
        unit = payload.get("unit_index")
        return ("equipment", f"{resource_type}#{unit}" if unit is not None
                else str(resource_type))
    for key in ("new_goal_id", "goal_id"):
        if payload.get(key) is not None:
            return ("goal", str(payload[key]))
    if agreement_id is not None:
        return ("agreement", str(agreement_id))
    if payload.get("shipment_id") is not None:
        return ("shipment", str(payload["shipment_id"]))
    if payload.get("human_id") is not None:
        return ("human", str(payload["human_id"]))
    if payload.get("human_name"):
        return ("human", str(payload["human_name"]))
    if payload.get("resource"):
        return ("resource", str(payload["resource"]))
    return None


def event_dedup_key(event: WorldEvent) -> str | None:
    payload = event.payload or {}
    explicit = payload.get("dedup_key")
    if explicit:
        return str(explicit)
    entity = event_entity(event)
    if entity is None:
        return None
    kind, eid = entity
    return f"{event.event_type}:{kind}:{eid}"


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


def _human_wake_ranges(rows: list[WorldEvent]) -> str:
    """Compact min-max ranges across collapsed human_wake occurrences."""
    parts: list[str] = []
    for key in ("food", "water", "health", "hunger", "energy"):
        values: list[float] = []
        for row in rows:
            value = (row.payload or {}).get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                values.append(float(value))
        if len(values) >= 2 and max(values) - min(values) > 1e-9:
            parts.append(f"{key} {min(values):g}-{max(values):g}")
    return ", ".join(parts)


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

    async def _priority_counts(self, *conditions) -> dict[str, int]:
        rows = list((await self.session.execute(
            select(WorldEvent.event_type, WorldEvent.payload)
            .where(*conditions)
        )).all())
        counts: dict[str, int] = {}
        for event_type, payload in rows:
            fake = WorldEvent(event_type=event_type, payload=payload or {})
            label = priority_label(event_priority(fake))
            counts[label] = counts.get(label, 0) + 1
        order = ("critical", "high", "normal", "low")
        return {label: counts[label] for label in order if label in counts}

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
        pending_by_priority = await self._priority_counts(*pending_conditions)
        return {
            "controller_agent_id": controller_id,
            "pending_count": pending_count,
            "processed_count": processed_count,
            "total_count": pending_count + processed_count,
            "pending_by_type": pending_by_type,
            "pending_by_priority": pending_by_priority,
            "earliest_pending_minute": int(bounds[0]) if bounds[0] is not None else None,
            "latest_pending_minute": int(bounds[1]) if bounds[1] is not None else None,
        }

    async def global_summary(self, critical_only: bool = False) -> dict:
        pending_conditions = (WorldEvent.processed == False,)  # noqa: E712
        processed_conditions = (WorldEvent.processed == True,)  # noqa: E712
        if critical_only:
            pending_rows = list((await self.session.execute(
                select(WorldEvent).where(*pending_conditions)
            )).scalars().all())
            pending_rows = [e for e in pending_rows if is_critical_event(e)]
            pending_count = len(pending_rows)
            processed_count = int((await self.session.execute(
                select(func.count(WorldEvent.id)).where(*processed_conditions)
            )).scalar_one() or 0)
            pending_by_type: dict[str, int] = {}
            priority_counts: dict[str, int] = {}
            by_controller_count: dict[int | None, int] = {}
            minutes: list[int] = []
            for event in pending_rows:
                etype = str(event.event_type)
                pending_by_type[etype] = pending_by_type.get(etype, 0) + 1
                label = priority_label(event_priority(event))
                priority_counts[label] = priority_counts.get(label, 0) + 1
                by_controller_count[event.target_agent_id] = (
                    by_controller_count.get(event.target_agent_id, 0) + 1
                )
                minutes.append(int(event.sim_minute or 0))
            order = ("critical", "high", "normal", "low")
            pending_by_priority = {
                label: priority_counts[label] for label in order
                if label in priority_counts
            }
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
                for aid, count in sorted(
                    by_controller_count.items(),
                    key=lambda item: (-item[1], item[0] if item[0] is not None else 0),
                )[:20]
            ]
            return {
                "pending_count": pending_count,
                "processed_count": processed_count,
                "total_count": pending_count + processed_count,
                "pending_by_type": pending_by_type,
                "pending_by_priority": pending_by_priority,
                "earliest_pending_minute": min(minutes) if minutes else None,
                "latest_pending_minute": max(minutes) if minutes else None,
                "controllers_with_pending": len(by_controller_count),
                "pending_by_controller": by_controller,
                "critical_only": True,
            }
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
        pending_by_priority = await self._priority_counts(*pending_conditions)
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
            "pending_by_priority": pending_by_priority,
            "earliest_pending_minute": int(bounds[0]) if bounds[0] is not None else None,
            "latest_pending_minute": int(bounds[1]) if bounds[1] is not None else None,
            "controllers_with_pending": len(controller_rows),
            "pending_by_controller": by_controller,
        }

    @classmethod
    def _event_dict(cls, event: WorldEvent,
                    controller_name: str | None = None) -> dict:
        score = event_priority(event)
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
            "priority": score,
            "priority_label": priority_label(score),
            "dedup_key": event_dedup_key(event),
            "payload": event.payload or {},
            "summary": format_world_event(event),
        }

    @classmethod
    def group_events(cls, events: list[WorldEvent]) -> list[dict]:
        """Collapse pending events by (controller, type, dedup entity).

        Duplicate occurrences remain in the ledger/event table; the queue view
        keeps the newest representative, its occurrence count and minute span.
        """
        grouped: dict[tuple, list[WorldEvent]] = {}
        for event in events:
            key = event_dedup_key(event)
            scope = event.target_agent_id
            if key is not None:
                group_key = ("dedup", scope, event.event_type, key)
            else:
                group_key = ("event", scope, event.event_type, int(event.id))
            grouped.setdefault(group_key, []).append(event)
        groups: list[dict] = []
        for rows in grouped.values():
            rows = sorted(
                rows,
                key=lambda e: (int(e.sim_minute or 0), int(e.id or 0)),
            )
            latest = rows[-1]
            first_minute = int(rows[0].sim_minute or 0)
            last_minute = int(latest.sim_minute or 0)
            score = event_priority(latest)
            key = event_dedup_key(latest)
            entity = event_entity(latest)
            count = len(rows)
            line = format_world_event(latest)
            if count > 1:
                line += (
                    f" [x{count} occurrences; minutes {first_minute}-"
                    f"{last_minute}]"
                )
                if latest.event_type == "human_wake":
                    ranges = _human_wake_ranges(rows)
                    if ranges:
                        line += f" [observed ranges: {ranges}]"
            groups.append({
                "key": key or f"event:{latest.id}",
                "event_type": latest.event_type,
                "entity_kind": entity[0] if entity else None,
                "entity_id": entity[1] if entity else None,
                "priority": score,
                "priority_label": priority_label(score),
                "controller_agent_id": latest.target_agent_id,
                "occurrence_count": count,
                "event_ids": [int(e.id) for e in rows],
                "first_minute": first_minute,
                "last_minute": last_minute,
                "latest_event_id": int(latest.id),
                "payload": latest.payload or {},
                "summary": format_world_event(latest),
                "line": f"[P{score} {priority_label(score)}] {line}"[:520],
            })
        groups.sort(
            key=lambda g: (-int(g["priority"]), -int(g["last_minute"]),
                           -int(g["latest_event_id"]))
        )
        return groups

    async def pending_queue(self, controller_agent_id: int | None = None,
                            minute: int | None = None,
                            limit: int = 12,
                            critical_only: bool = False) -> dict:
        conditions = [WorldEvent.processed == False]  # noqa: E712
        if controller_agent_id is not None:
            await self._require_agent(controller_agent_id)
            conditions.append(
                WorldEvent.target_agent_id == int(controller_agent_id)
            )
        if minute is not None:
            conditions.append(WorldEvent.sim_minute <= int(minute))
        rows = list((await self.session.execute(
            select(WorldEvent).where(*conditions).order_by(WorldEvent.id)
        )).scalars().all())
        if critical_only:
            rows = [event for event in rows if is_critical_event(event)]
        limit = max(1, min(int(limit), 100))
        groups = self.group_events(rows)
        top = groups[:limit]
        omitted = groups[limit:]
        omitted_by_type: dict[str, int] = {}
        for group in omitted:
            etype = str(group["event_type"])
            omitted_by_type[etype] = (
                omitted_by_type.get(etype, 0) + int(group["occurrence_count"])
            )
        priorities: dict[str, dict[str, int]] = {}
        for group in groups:
            label = str(group["priority_label"])
            bucket = priorities.setdefault(label, {"groups": 0, "events": 0})
            bucket["groups"] += 1
            bucket["events"] += int(group["occurrence_count"])
        entity_counts: dict[str, int] = {}
        for group in groups:
            kind = str(group.get("entity_kind") or "other")
            entity_counts[kind] = entity_counts.get(kind, 0) + 1
        earliest = min((int(e.sim_minute or 0) for e in rows), default=None)
        latest = max((int(e.sim_minute or 0) for e in rows), default=None)
        return {
            "controller_agent_id": controller_agent_id,
            "minute": int(minute) if minute is not None else None,
            "limit": limit,
            "groups": top,
            "summary": {
                "pending_total": len(rows),
                "group_count": len(groups),
                "duplicates_collapsed": len(rows) - len(groups),
                "shown_groups": len(top),
                "omitted_groups": len(omitted),
                "omitted_events": sum(
                    int(g["occurrence_count"]) for g in omitted
                ),
                "omitted_by_type": dict(sorted(
                    omitted_by_type.items(),
                    key=lambda kv: (-kv[1], kv[0]),
                )),
                "priority_groups": priorities,
                "by_entity_kind": dict(sorted(entity_counts.items())),
                "earliest_minute": earliest,
                "latest_minute": latest,
            },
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
