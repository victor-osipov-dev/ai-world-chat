import asyncio
import logging
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.models.models import Agent, Message, EventLog
from app.services.agent_service import AgentService, set_agent_idle, set_agent_outcome
from app.services.chat_service import ChatService
from app.services.world_service import WorldService
from app.core.config import settings
from datetime import datetime
import random

logger = logging.getLogger(__name__)


class Scheduler:
    def __init__(self):
        self._running = False
        self._task = None
        self._tick_lock = asyncio.Lock()
        self._next_queue: list[int] = []
        self._stats = {
            "total_ticks": 0,
            "total_messages": 0,
            "start_time": None
        }
    
    @property
    def is_running(self) -> bool:
        return self._running
    
    @property
    def stats(self) -> dict:
        result = self._stats.copy()
        result["running"] = self._running
        return result
    
    async def start(self, session_factory):
        if self._running:
            return
        
        self._running = True
        self._session_factory = session_factory
        self._stats["start_time"] = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S+00:00")
        self._task = asyncio.create_task(self._run_loop(session_factory))
        async with session_factory() as session:
            session.add(EventLog(event_type="scheduler_started"))
            await session.commit()
        logger.info("Scheduler started")
    
    async def stop(self):
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        if getattr(self, "_session_factory", None):
            async with self._session_factory() as session:
                session.add(EventLog(event_type="scheduler_stopped"))
                await session.commit()
        logger.info("Scheduler stopped")
    
    async def _run_loop(self, session_factory):
        while self._running:
            try:
                async with self._tick_lock:
                    async with session_factory() as session:
                        await self._tick(session)
                        self._stats["total_ticks"] += 1
                        session.add(EventLog(event_type="tick", payload={
                            "messages_total": self._stats["total_messages"]
                        }))
                        await session.commit()
            except Exception as e:
                logger.error(f"Tick error: {e}")
                try:
                    async with session_factory() as session:
                        session.add(EventLog(event_type="tick_error", payload={"error": str(e)}))
                        await session.commit()
                except Exception:
                    pass
            
            await asyncio.sleep(settings.tick_interval)
    
    async def _tick(self, session: AsyncSession):
        agent_service = AgentService(session)
        chat_service = ChatService(session)
        world_service = WorldService(session)

        # Advance simulation clock and enqueue time-based human checkpoints/events.
        world_minute = 0
        due_ids: list[int] = []
        try:
            advanced = await world_service.advance_clock(settings.sim_minutes_per_tick)
            world_minute = advanced["state"].world_minute
            due_ids = await world_service.due_controller_ids(world_minute)
        except Exception as e:
            logger.warning(f"World clock advance failed: {e}")

        result = await session.execute(
            select(Agent).where(Agent.is_active == True)
        )
        agents = list(result.scalars().all())
        
        if not agents:
            return
        
        num_to_activate = min(settings.messages_per_tick, len(agents))
        selected_ids: list[int] = []
        seen: set[int] = set()
        consumed_queued: list[int] = []
        event_woken: list[int] = []

        # 1) Event-driven wakes first (humans due for a strategic checkpoint).
        for aid in due_ids:
            if len(selected_ids) >= num_to_activate:
                break
            if aid in seen:
                continue
            if any(a.id == aid for a in agents):
                selected_ids.append(aid)
                seen.add(aid)
                event_woken.append(aid)

        # 2) Hand the floor to agents that were recommended for the next turn.
        if self._next_queue:
            for aid in self._next_queue:
                if len(selected_ids) >= num_to_activate:
                    break
                if aid in seen:
                    continue
                candidate = next((a for a in agents if a.id == aid), None)
                if candidate is None:
                    continue
                selected_ids.append(aid)
                seen.add(aid)
                consumed_queued.append(aid)
            self._next_queue = [a for a in self._next_queue if a not in seen]
        
        remaining = [a for a in agents if a.id not in seen]
        chosen = random.sample(remaining, min(num_to_activate - len(selected_ids), len(remaining)))
        for a in chosen:
            selected_ids.append(a.id)
            seen.add(a.id)
        
        selected_agents = [a for a in agents if a.id in selected_ids]
        
        if self._next_queue:
            logger.info(f"Next-agent queue: {list(self._next_queue)}; tick selects {selected_ids}")
        
        for agent in selected_agents:
            try:
                if agent.id in event_woken:
                    session.add(EventLog(
                        event_type="event_agent_activated",
                        agent_id=agent.id,
                        payload={"world_minute": world_minute}
                    ))
                if agent.id in consumed_queued:
                    session.add(EventLog(
                        event_type="next_agent_activated",
                        agent_id=agent.id
                    ))
                action = await agent_service.think_and_respond(agent)
                if action:
                    self._stats["total_messages"] += 1
                    logger.info(f"Agent {agent.name} performed action: {action.get('type', 'unknown')}")
                    self._apply_next_agent_recommendation(session, agent, action)
                if agent.id in event_woken:
                    await world_service.mark_events_processed(agent.id, world_minute)
                    await session.commit()
            except Exception as e:
                logger.error(f"Agent {agent.name} error: {e}")
                set_agent_outcome(agent.id, "error")
            finally:
                set_agent_idle(agent.id)
    
    def _apply_next_agent_recommendation(self, session, recommender: Agent, action: dict):
        target = action.get("next_agent")
        if not target or not isinstance(target, int):
            return
        if target in self._next_queue:
            return
        if len(self._next_queue) >= 12:
            self._next_queue.pop(0)
        self._next_queue.append(target)
        session.add(EventLog(
            event_type="next_agent_suggested",
            agent_id=recommender.id,
            payload={"target_agent": str(target), "target_agent_id": target}
        ))
    
    async def tick_once(self, session_factory):
        async with self._tick_lock:
            async with session_factory() as session:
                await self._tick(session)
                self._stats["total_ticks"] += 1
                try:
                    await session.commit()
                except Exception:
                    pass
