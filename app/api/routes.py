from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.database import get_session
from app.services.agent_service import AgentService, set_agent_idle, set_agent_outcome, agent_activity
from app.services.chat_service import ChatService
from app.services.program_service import ProgramService
from app.services.agreement_service import AgreementService
from app.services.llm_service import llm_service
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
            "last_active": a.last_active.isoformat() if a.last_active else None,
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
        "last_active": agent.last_active.isoformat() if agent.last_active else None,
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
    return {"id": msg.id, "created_at": msg.created_at.isoformat()}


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
