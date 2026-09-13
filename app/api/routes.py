from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.database import get_session
from app.services.agent_service import AgentService, set_agent_idle, set_agent_outcome, agent_activity
from app.services.chat_service import ChatService
from app.services.program_service import ProgramService
from app.services.agreement_service import AgreementService
from app.services.llm_service import llm_service
from app.core.utils import utc_iso
from pydantic import BaseModel

router = APIRouter(prefix="/api", tags=["api"])


class CreateAgentRequest(BaseModel):
    name: str | None = None
    topic: str | None = None


class SendMessageRequest(BaseModel):
    sender_id: int
    content: str
    target_agent_id: int | None = None


class CreateProgramRequest(BaseModel):
    author_id: int
    name: str
    purpose: str
    code: str


class CreateAgreementRequest(BaseModel):
    title: str
    description: str
    terms: dict
    creator_id: int
    program_id: int | None = None


class JoinAgreementRequest(BaseModel):
    agent_id: int
    accepted: bool = True


class SelectModelRequest(BaseModel):
    model: str


class CreateGoalRequest(BaseModel):
    title: str


class RunProgramRequest(BaseModel):
    agent_id: int | None = None
    stdin: str = ""
    timeout: int | None = 20


@router.get("/logs")
async def list_logs(
    limit: int = 100,
    offset: int = 0,
    session: AsyncSession = Depends(get_session),
    response: Response = None,
):
    from sqlalchemy import func, select
    from app.models.models import EventLog
    limit = max(1, min(limit, 500))
    offset = max(0, offset)
    total = (await session.execute(select(func.count(EventLog.id)))).scalar_one()
    response.headers["X-Total-Count"] = str(total)
    result = await session.execute(
        select(EventLog).order_by(EventLog.id.desc()).offset(offset).limit(limit)
    )
    rows = list(result.scalars().all())[::-1]
    names = await AgentService(session)._agent_names()
    return [{
        "id": e.id,
        "ts": utc_iso(e.created_at),
        "event_type": e.event_type,
        "agent_id": e.agent_id,
        "agent": names.get(e.agent_id) if e.agent_id else ("System" if not e.agent_id else f"Agent {e.agent_id}"),
        "payload": e.payload or {}
    } for e in rows]


@router.get("/logs/reasoning")
async def list_reasoning(
    limit: int = 30,
    offset: int = 0,
    agent_id: int | None = None,
    session: AsyncSession = Depends(get_session),
    response: Response = None,
):
    from sqlalchemy import func, select
    from sqlalchemy.orm import selectinload
    from app.models.models import AgentReasoning
    limit = max(1, min(limit, 300))
    offset = max(0, offset)
    total_q = select(func.count(AgentReasoning.id))
    if agent_id:
        total_q = total_q.where(AgentReasoning.agent_id == agent_id)
    total = (await session.execute(total_q)).scalar_one()
    response.headers["X-Total-Count"] = str(total)
    q = select(AgentReasoning).order_by(AgentReasoning.id.desc()).offset(offset).limit(limit)
    if agent_id:
        q = q.where(AgentReasoning.agent_id == agent_id)
    result = await session.execute(q.options(selectinload(AgentReasoning.agent)))
    rows = list(result.scalars().all())[::-1]
    return [{
        "id": r.id,
        "ts": utc_iso(r.created_at),
        "agent_id": r.agent_id,
        "agent": r.agent.name if r.agent else str(r.agent_id),
        "stage": r.stage,
        "raw": r.raw
    } for r in rows]


@router.get("/goals")
async def list_goals(session: AsyncSession = Depends(get_session)):
    service = AgentService(session)
    active, done, dropped = await service.list_goals()
    return {"active": active, "completed": done, "dropped": dropped}


@router.post("/goals")
async def add_goal(req: CreateGoalRequest, session: AsyncSession = Depends(get_session)):
    if not (req.title or "").strip():
        raise HTTPException(400, "Goal title cannot be empty")
    service = AgentService(session)
    goal = await service.add_goal(req.title, 0)
    return {"id": goal.id, "ok": True}


@router.post("/goals/{goal_id}/{action}")
async def goal_action(goal_id: int, action: str, session: AsyncSession = Depends(get_session)):
    if action not in ("complete", "drop", "reopen"):
        raise HTTPException(400, "Unknown action")
    status = {"complete": "done", "drop": "dropped", "reopen": "active"}[action]
    service = AgentService(session)
    goal = await service.set_goal_status(goal_id, status)
    if not goal:
        raise HTTPException(404, "Goal not found")
    return {"id": goal.id, "status": goal.status, "ok": True}


@router.delete("/goals/{goal_id}")
async def delete_goal(goal_id: int, session: AsyncSession = Depends(get_session)):
    service = AgentService(session)
    if not await service.delete_goal(goal_id):
        raise HTTPException(404, "Goal not found")
    return {"id": goal_id, "ok": True}


@router.get("/models")
async def list_models():
    return {
        "models": llm_service.available_models(),
        "current": llm_service.current_model_name()
    }


@router.post("/models/select")
async def select_model(req: SelectModelRequest):
    try:
        await llm_service.reload_model(req.model)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "current": llm_service.current_model_name()}


@router.get("/agents")
async def list_agents(session: AsyncSession = Depends(get_session)):
    service = AgentService(session)
    agents = await service.list_agents()
    return [
        {
            "id": a.id,
            "name": a.name,
            "topic": a.topic,
            "is_active": a.is_active,
            "last_active": utc_iso(a.last_active),
            "status": (agent_activity(a.id) or {}).get("status", "idle"),
            "stage": (agent_activity(a.id) or {}).get("stage", "idle"),
            "draft": (agent_activity(a.id) or {}).get("draft") or "",
            "outcome": (agent_activity(a.id) or {}).get("outcome")
        }
        for a in agents
    ]


@router.get("/agents/{agent_id}/status")
async def get_agent_status(agent_id: int):
    return agent_activity(agent_id)


@router.post("/agents")
async def create_agent(req: CreateAgentRequest, session: AsyncSession = Depends(get_session)):
    service = AgentService(session)
    if req.name:
        existing = await service.get_agent_by_name(req.name)
        if existing:
            raise HTTPException(400, "Agent name already exists")
    agent = await service.create_agent(req.name, req.topic)
    return {"id": agent.id, "name": agent.name, "topic": agent.topic}


@router.get("/agents/{agent_id}")
async def get_agent(agent_id: int, session: AsyncSession = Depends(get_session)):
    service = AgentService(session)
    agent = await service.get_agent(agent_id)
    if not agent:
        raise HTTPException(404, "Agent not found")
    
    program_service = ProgramService(session)
    agreement_service = AgreementService(session)
    chat_service = ChatService(session)
    
    programs = await program_service.get_programs_by_agent(agent.id)
    agreements = await agreement_service.get_agreements_by_agent(agent.id)
    messages = await chat_service.get_messages_by_agent(agent.id)
    partners = await chat_service.get_conversation_partners(agent.id)
    
    return {
        "id": agent.id,
        "name": agent.name,
        "topic": agent.topic,
        "knowledge": agent.knowledge,
        "memory": agent.memory or [],
        "is_active": agent.is_active,
        "last_active": utc_iso(agent.last_active),
        "status": (agent_activity(agent.id) or {}).get("status", "idle"),
        "stage": (agent_activity(agent.id) or {}).get("stage", "idle"),
        "draft": (agent_activity(agent.id) or {}).get("draft") or "",
        "outcome": (agent_activity(agent.id) or {}).get("outcome"),
        "programs": programs,
        "agreements": agreements,
        "message_count": len(messages),
        "conversation_partners": partners,
        "recent_messages": messages[-10:]
    }


@router.post("/agents/{agent_id}/wake")
async def wake_agent(agent_id: int, session: AsyncSession = Depends(get_session)):
    from app.main import scheduler
    service = AgentService(session)
    agent = await service.get_agent(agent_id)
    if not agent:
        raise HTTPException(404, "Agent not found")
    
    try:
        action = await service.think_and_respond(agent)
    except Exception as e:
        set_agent_outcome(agent_id, "error")
        raise
    finally:
        set_agent_idle(agent_id)
    return {"agent": agent.name, "action": action}


@router.get("/messages")
async def list_messages(limit: int = 50, offset: int = 0, 
                       session: AsyncSession = Depends(get_session)):
    service = ChatService(session)
    return await service.get_messages(limit, offset)


@router.post("/messages")
async def send_message(req: SendMessageRequest, 
                      session: AsyncSession = Depends(get_session)):
    service = ChatService(session)
    msg = await service.send_message(req.sender_id, req.content, 
                                     target_agent_id=req.target_agent_id)
    return {"id": msg.id, "created_at": utc_iso(msg.created_at)}


@router.post("/programs/{program_id}/run")
async def run_program(program_id: int, req: RunProgramRequest,
                      session: AsyncSession = Depends(get_session)):
    service = ProgramService(session)
    result = await service.run_program(program_id, req.agent_id, req.stdin or "", req.timeout or 20)
    if result is None:
        raise HTTPException(404, "Program not found")
    return result


@router.get("/programs/{program_id}/runs")
async def list_program_runs(program_id: int, limit: int = 20,
                            session: AsyncSession = Depends(get_session)):
    service = ProgramService(session)
    return await service.list_runs(program_id, limit)


@router.get("/programs")
async def list_programs(limit: int = 50, session: AsyncSession = Depends(get_session)):
    service = ProgramService(session)
    return await service.list_programs(limit)


@router.post("/programs")
async def create_program(req: CreateProgramRequest, 
                        session: AsyncSession = Depends(get_session)):
    service = ProgramService(session)
    program = await service.create_program(req.author_id, req.name, 
                                          req.purpose, req.code)
    return {"id": program.id, "name": program.name}


@router.get("/agreements")
async def list_agreements(limit: int = 50, session: AsyncSession = Depends(get_session)):
    service = AgreementService(session)
    return await service.list_agreements(limit)


@router.post("/agreements")
async def create_agreement(req: CreateAgreementRequest, 
                          session: AsyncSession = Depends(get_session)):
    service = AgreementService(session)
    agreement = await service.create_agreement(
        req.title, req.description, req.terms, req.creator_id, req.program_id
    )
    return {"id": agreement.id, "title": agreement.title}


@router.post("/agreements/{agreement_id}/join")
async def join_agreement(agreement_id: int, req: JoinAgreementRequest,
                        session: AsyncSession = Depends(get_session)):
    service = AgreementService(session)
    participant = await service.join_agreement(agreement_id, req.agent_id, req.accepted)
    if not participant:
        raise HTTPException(400, "Cannot join agreement")
    return {"joined": True}
