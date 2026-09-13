from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, desc
from sqlalchemy.orm import selectinload
from app.models.models import Program, Agent, ProgramRun
from app.services.runner_service import run_python, sanitize_module_name
from app.core.utils import utc_iso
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

    async def update_program(self, program_id: int, editor_id: int, code: str,
                             name: str | None = None, purpose: str | None = None) -> Program | None:
        """Apply a fix/enhancement to an existing program in place (bumps version)."""
        program = await self.get_program(program_id)
        if not program:
            return None
        program.code = code.strip()
        if name:
            program.name = name[:100]
        if purpose:
            program.purpose = purpose
        program.version = (program.version or 1) + 1
        try:
            await self.session.commit()
        except Exception:
            raise
        await self.session.refresh(program)
        logger.info(f"Program '{program.name}' (id {program.id}) updated by agent {editor_id} to v{program.version}")
        return program
    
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
                "created_at": utc_iso(p.created_at)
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
                "created_at": utc_iso(p.created_at)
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

    def _run_dict(self, run: ProgramRun) -> dict:
        return {
            "id": run.id,
            "program_id": run.program_id,
            "agent_id": run.agent_id,
            "agent": run.agent.name if run.agent else None,
            "status": run.status,
            "exit_code": run.exit_code,
            "output": run.output or "",
            "error": run.error or "",
            "duration_ms": run.duration_ms,
            "created_at": utc_iso(run.created_at)
        }

    async def installed_modules(self, exclude_program_id: int | None = None) -> dict[str, str]:
        """Return {module_name: source} for all published programs, newest first.

        Latest program/version wins on name conflicts. Used by the runner so
        programs can import each other by name in the shared workspace.
        """
        result = await self.session.execute(
            select(Program)
            .order_by(desc(Program.id))
        )
        modules: dict[str, str] = {}
        for p in result.scalars().all():
            if p.id == exclude_program_id:
                continue
            safe = sanitize_module_name(p.name)
            if safe and safe not in modules:
                modules[safe] = p.code or ""
        return modules

    async def run_program(self, program_id: int, agent_id: int | None = None,
                          stdin: str = "", timeout: int = 20) -> dict | None:
        program = await self.get_program(program_id)
        if not program:
            return None
        modules = await self.installed_modules()
        result = await run_python(program.code, stdin or "", timeout=timeout, modules=modules)
        run = ProgramRun(
            program_id=program.id,
            agent_id=agent_id,
            status=result["status"],
            exit_code=result.get("exit_code"),
            output=result.get("output") or "",
            error=result.get("error") or "",
            input_text=stdin or "",
            duration_ms=result.get("duration_ms"),
        )
        self.session.add(run)
        for attempt in range(4):
            try:
                await self.session.commit()
                break
            except Exception as e:
                if "locked" in str(e) and attempt < 3:
                    import asyncio
                    await asyncio.sleep(1.0)
                    self.session.expire_all()
                    continue
                raise
        await self.session.refresh(run)
        return self._run_dict(run)

    async def list_runs(self, program_id: int, limit: int = 20) -> list[dict]:
        result = await self.session.execute(
            select(ProgramRun)
            .options(selectinload(ProgramRun.agent))
            .where(ProgramRun.program_id == program_id)
            .order_by(desc(ProgramRun.id))
            .limit(limit)
        )
        runs = list(result.scalars().all())
        runs.reverse()
        return [self._run_dict(r) for r in runs]

    async def latest_runs_map(self, program_ids: list[int], limit: int = 15) -> dict[int, dict]:
        """Return {program_id: latest run dict} for the given program ids."""
        if not program_ids:
            return {}
        result = await self.session.execute(
            select(ProgramRun)
            .options(selectinload(ProgramRun.agent))
            .where(ProgramRun.program_id.in_(program_ids))
            .order_by(desc(ProgramRun.id))
            .limit(limit * 3)
        )
        runs = result.scalars().all()
        latest: dict[int, dict] = {}
        for run in sorted(runs, key=lambda r: r.id, reverse=True):
            if run.program_id not in latest:
                latest[run.program_id] = self._run_dict(run)
        return latest
