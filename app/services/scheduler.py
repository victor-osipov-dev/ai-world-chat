import asyncio
import logging
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.models.models import Agent, Message
from app.services.agent_service import AgentService, set_agent_idle, set_agent_outcome
from app.services.chat_service import ChatService
from app.core.config import settings
from datetime import datetime
import random

logger = logging.getLogger(__name__)


class Scheduler:
    def __init__(self):
        self._running = False
        self._task = None
        self._tick_lock = asyncio.Lock()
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
        self._stats["start_time"] = datetime.utcnow().isoformat()
        self._task = asyncio.create_task(self._run_loop(session_factory))
        logger.info("Scheduler started")
    
    async def stop(self):
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("Scheduler stopped")
    
    async def _run_loop(self, session_factory):
        while self._running:
            try:
                async with self._tick_lock:
                    async with session_factory() as session:
                        await self._tick(session)
                self._stats["total_ticks"] += 1
            except Exception as e:
                logger.error(f"Tick error: {e}")
            
            await asyncio.sleep(settings.tick_interval)
    
    async def _tick(self, session: AsyncSession):
        agent_service = AgentService(session)
        chat_service = ChatService(session)
        
        result = await session.execute(
            select(Agent).where(Agent.is_active == True)
        )
        agents = list(result.scalars().all())
        
        if not agents:
            return
        
        num_to_activate = min(settings.messages_per_tick, len(agents))
        selected_agents = random.sample(agents, num_to_activate)
        
        for agent in selected_agents:
            try:
                action = await agent_service.think_and_respond(agent)
                if action:
                    self._stats["total_messages"] += 1
                    logger.info(f"Agent {agent.name} performed action: {action.get('type', 'unknown')}")
            except Exception as e:
                logger.error(f"Agent {agent.name} error: {e}")
                set_agent_outcome(agent.id, "error")
            finally:
                set_agent_idle(agent.id)
    
    async def tick_once(self, session_factory):
        async with self._tick_lock:
            async with session_factory() as session:
                await self._tick(session)
                self._stats["total_ticks"] += 1
