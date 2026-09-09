from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from app.models.models import Agreement, AgreementParticipant, Agent
import logging

logger = logging.getLogger(__name__)


class AgreementService:
    def __init__(self, session: AsyncSession):
        self.session = session
    
    async def create_agreement(self, title: str, description: str, 
                              terms: dict, creator_id: int,
                              program_id: int = None) -> Agreement:
        agreement = Agreement(
            title=title,
            description=description,
            terms=terms,
            program_id=program_id
        )
        self.session.add(agreement)
        await self.session.flush()
        
        participant = AgreementParticipant(
            agreement_id=agreement.id,
            agent_id=creator_id,
            accepted=True
        )
        self.session.add(participant)
        await self.session.commit()
        await self.session.refresh(agreement)
        logger.info(f"Agreement '{title}' created by agent {creator_id}")
        return agreement
    
    async def join_agreement(self, agreement_id: int, agent_id: int, 
                            accepted: bool = True) -> AgreementParticipant | None:
        agreement = await self.get_agreement(agreement_id)
        if not agreement:
            return None
        
        existing = await self.session.execute(
            select(AgreementParticipant)
            .where(AgreementParticipant.agreement_id == agreement_id)
            .where(AgreementParticipant.agent_id == agent_id)
        )
        if existing.scalar_one_or_or_none():
            return None
        
        participant = AgreementParticipant(
            agreement_id=agreement_id,
            agent_id=agent_id,
            accepted=accepted
        )
        self.session.add(participant)
        await self.session.commit()
        logger.info(f"Agent {agent_id} {'accepted' if accepted else 'joined'} agreement {agreement_id}")
        return participant
    
    async def get_agreement(self, agreement_id: int) -> Agreement | None:
        result = await self.session.execute(
            select(Agreement)
            .options(selectinload(Agreement.participants))
            .where(Agreement.id == agreement_id)
        )
        return result.scalar_one_or_none()
    
    async def list_agreements(self, limit: int = 50) -> list[dict]:
        result = await self.session.execute(
            select(Agreement)
            .options(selectinload(Agreement.participants))
            .order_by(Agreement.created_at.desc())
            .limit(limit)
        )
        agreements = list(result.scalars().all())
        
        return [
            {
                "id": a.id,
                "title": a.title,
                "description": a.description,
                "terms": a.terms,
                "program_id": a.program_id,
                "is_active": a.is_active,
                "participant_count": len(a.participants),
                "created_at": a.created_at.isoformat() if a.created_at else None
            }
            for a in agreements
        ]
    
    async def get_agreements_by_agent(self, agent_id: int) -> list[dict]:
        result = await self.session.execute(
            select(AgreementParticipant)
            .options(selectinload(AgreementParticipant.agreement))
            .where(AgreementParticipant.agent_id == agent_id)
        )
        participants = list(result.scalars().all())
        
        return [
            {
                "id": p.agreement.id,
                "title": p.agreement.title,
                "description": p.agreement.description,
                "terms": p.agreement.terms,
                "accepted": p.accepted,
                "created_at": p.agreement.created_at.isoformat() if p.agreement.created_at else None
            }
            for p in participants
            if p.agreement
        ]
