from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.models.models import Program, Agent
import logging

logger = logging.getLogger(__name__)


class ProgramService:
    def __init__(self, session: AsyncSession):
        self.session = session
    
    async def create_program(self, author_id: int, name: str, purpose: str, 
                            code: str, extra_data: dict = None) -> Program:
        program = Program(
            author_id=author_id,
            name=name,
            purpose=purpose,
            code=code,
            extra_data=extra_data or {}
        )
        self.session.add(program)
        await self.session.commit()
        await self.session.refresh(program)
        logger.info(f"Program '{name}' created by agent {author_id}")
        return program
    
    async def get_program(self, program_id: int) -> Program | None:
        result = await self.session.execute(select(Program).where(Program.id == program_id))
        return result.scalar_one_or_none()
    
    async def list_programs(self, limit: int = 50) -> list[dict]:
        result = await self.session.execute(
            select(Program, Agent.name)
            .join(Agent, Agent.id == Program.author_id)
            .order_by(Program.created_at.desc())
            .limit(limit)
        )
        rows = result.all()
        
        return [
            {
                "id": p.id,
                "author_id": p.author_id,
                "author_name": author_name,
                "name": p.name,
                "purpose": p.purpose,
                "code": p.code,
                "version": p.version,
                "created_at": p.created_at.isoformat() if p.created_at else None
            }
            for p, author_name in rows
        ]
    
    async def get_programs_by_agent(self, agent_id: int) -> list[dict]:
        result = await self.session.execute(
            select(Program).where(Program.author_id == agent_id).order_by(Program.created_at.desc())
        )
        programs = list(result.scalars().all())
        
        return [
            {
                "id": p.id,
                "name": p.name,
                "purpose": p.purpose,
                "code": p.code,
                "version": p.version,
                "created_at": p.created_at.isoformat() if p.created_at else None
            }
            for p in programs
        ]
    
    async def share_program(self, program_id: int, shared_by: int) -> dict | None:
        program = await self.get_program(program_id)
        if not program:
            return None
        
        return {
            "id": program.id,
            "name": program.name,
            "purpose": program.purpose,
            "code": program.code,
            "author_id": program.author_id,
            "shared_by": shared_by
        }
