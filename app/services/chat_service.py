from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
from sqlalchemy.orm import selectinload
from app.models.models import Message, Agent
from datetime import datetime
import logging

logger = logging.getLogger(__name__)


class ChatService:
    def __init__(self, session: AsyncSession):
        self.session = session
    
    async def send_message(self, sender_id: int, content: str, 
                          message_type: str = "chat", 
                          target_agent_id: int = None,
                          extra_data: dict = None) -> Message:
        message = Message(
            sender_id=sender_id,
            content=content,
            message_type=message_type,
            target_agent_id=target_agent_id,
            extra_data=extra_data or {}
        )
        self.session.add(message)
        
        agent = await self.session.get(Agent, sender_id)
        if agent:
            agent.last_active = datetime.utcnow()
        
        await self.session.commit()
        await self.session.refresh(message)
        logger.info(f"Message sent by agent {sender_id}: {content[:50]}...")
        return message
    
    async def get_messages(self, limit: int = 50, offset: int = 0) -> list[dict]:
        result = await self.session.execute(
            select(Message)
            .options(selectinload(Message.sender))
            .order_by(Message.created_at.desc())
            .offset(offset)
            .limit(limit)
        )
        messages = list(result.scalars().all())
        messages.reverse()
        
        return [
            {
                "id": msg.id,
                "sender_id": msg.sender_id,
                "sender_name": msg.sender.name if msg.sender else "Unknown",
                "content": msg.content,
                "message_type": msg.message_type,
                "extra_data": msg.extra_data,
                "created_at": msg.created_at.isoformat() if msg.created_at else None
            }
            for msg in messages
        ]
    
    async def get_message_count(self) -> int:
        result = await self.session.execute(select(func.count(Message.id)))
        return result.scalar()
    
    async def get_messages_by_agent(self, agent_id: int, limit: int = 50) -> list[dict]:
        result = await self.session.execute(
            select(Message)
            .options(selectinload(Message.sender))
            .where(Message.sender_id == agent_id)
            .order_by(Message.created_at.desc())
            .limit(limit)
        )
        messages = list(result.scalars().all())
        messages.reverse()
        
        return [
            {
                "id": msg.id,
                "content": msg.content,
                "message_type": msg.message_type,
                "created_at": msg.created_at.isoformat() if msg.created_at else None
            }
            for msg in messages
        ]
    
    async def get_conversation_partners(self, agent_id: int) -> list[dict]:
        sent = await self.session.execute(
            select(Message.target_agent_id)
            .where(Message.sender_id == agent_id)
            .where(Message.target_agent_id.isnot(None))
        )
        
        received = await self.session.execute(
            select(Message.sender_id)
            .where(Message.target_agent_id == agent_id)
        )
        
        partners = set(sent.scalars().all()) | set(received.scalars().all())
        
        result = []
        for partner_id in partners:
            agent = await self.session.get(Agent, partner_id)
            if agent:
                result.append({"id": agent.id, "name": agent.name})
        
        return result
