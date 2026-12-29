from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.database import get_session
from app.services.agent_service import AgentService, set_agent_idle, set_agent_outcome, agent_activity
from app.services.chat_service import ChatService
from app.services.program_service import ProgramService
from app.services.agreement_service import AgreementService
from app.services.world_service import WorldService, format_sim_time
from app.services.personal_goal_service import PersonalGoalService
from app.services.market_service import MarketService, MarketError
from app.services.production_service import ProductionService, ProductionError
from app.core.task_spec import TaskSpecError
from app.core.atomic_actions import catalog_summary, expand_action, get_action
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


class AdvanceWorldRequest(BaseModel):
    minutes: int = 60


class RollbackProgramRequest(BaseModel):
    editor_id: int | None = None


class CreateLoanRequest(BaseModel):
    creator_agent_id: int
    lender: str
    borrower: str
    resource: str = "food"
    amount: float
    due_hours: float = 24
    interest_pct: float = 0.0
    title: str = ""
    program_id: int | None = None
    collateral_resource: str | None = None
    collateral_amount: float = 0.0
    grace_hours: float | None = None


class CreateProgramContractRequest(BaseModel):
    creator_agent_id: int
    program_id: int
    parties: list[str]
    title: str = ""
    description: str = ""
    params: dict = {}


class AgreementActionRequest(BaseModel):
    agent_id: int


class CreateTradeRequest(BaseModel):
    creator_agent_id: int
    from_human: str
    give_resource: str
    amount: float
    to_human: str
    receive_resource: str
    receive_amount: float
    title: str = ""
    program_id: int | None = None


class TravelRequest(BaseModel):
    human_id: int
    region: str
    reason: str = ""


class CreateProductionContractRequest(BaseModel):
    creator_agent_id: int
    client_human: str
    supplier_agent_id: int
    output_resource: str
    quantity: float
    unit: str
    requirements: dict = {}
    verification: list = []
    title: str = ""
    deadline_hours: float = 720.0
    payment_resource: str | None = None
    payment_amount: float = 0.0


class ScheduleGoalRequest(BaseModel):
    start_minute: int | None = None


class PoolSizeRequest(BaseModel):
    agent_id: int
    size: int


class ProductionGoalRequest(BaseModel):
    controller_agent_id: int
    title: str | None = None
    output_resource: str
    quantity: float
    unit: str
    requirements: dict = {}
    verification: list = []


class GoalFocusRequest(BaseModel):
    kind: str
    focus: str = ""


class SignVersionRequest(BaseModel):
    agent_id: int
    note: str = ""


class ScenarioSettingsRequest(BaseModel):
    changes: dict


class ScenarioRunRequest(BaseModel):
    days: int = 7
    agent_count: int = 1
    pool_size: int = 12
    random_seed: int = 42


class MarketOrderRequest(BaseModel):
    agent_id: int
    human_id: int
    resource: str
    side: str
    quantity: float
    limit_price: float


class CancelOrderRequest(BaseModel):
    agent_id: int


class NewsRequest(BaseModel):
    headline: str
    category: str = "general"
    resource_type: str | None = None
    sentiment: float = 0.0
    magnitude: float | None = None
    expires_days: float = 7.0
    agent_id: int | None = None


class AckEventsRequest(BaseModel):
    controller_agent_id: int
    event_ids: list[int] | None = None
    up_to_minute: int | None = None


class InformationObserveRequest(BaseModel):
    human_id: int
    topic: str = "local_survey"
    resource_type: str | None = None
    minute: int | None = None
    note: str = ""


class InformationRumorRequest(BaseModel):
    source_record_id: int
    listener_human_id: int
    carrier_human_id: int | None = None
    minute: int | None = None
    note: str = ""


class CreateLibraryRequest(BaseModel):
    controller_agent_id: int
    region_id: int
    name: str = ""
    curator_human_id: int | None = None
    minute: int | None = None


class ArchiveRecordRequest(BaseModel):
    human_id: int
    record_id: int | None = None
    include_rumors: bool = True
    minute: int | None = None


class InformationResearchRequest(BaseModel):
    researcher_human_id: int
    topic: str
    resource_type: str | None = None
    region_id: int | None = None
    minute: int | None = None


class WarehouseTermsRequest(BaseModel):
    controller_agent_id: int
    region_id: int
    owner_type: str = "controller"
    owner_human_id: int | None = None
    fee_resource: str = "food"
    storage_fee_per_kg_day: float | None = None
    handling_fee_per_kg: float | None = None
    insurance_fee_per_kg: float | None = None
    name: str | None = None
    minute: int | None = None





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
        "current": llm_service.current_model_name(),
        "llm": llm_service.status(),
    }


@router.get("/llm/status")
async def llm_status():
    return llm_service.status()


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
    personal_goals = await PersonalGoalService(session).list_goals(agent.id)
    
    return {
        "id": agent.id,
        "name": agent.name,
        "topic": agent.topic,
        "knowledge": agent.knowledge,
        "memory": agent.memory or [],
        "personal_goals": personal_goals,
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


@router.get("/agents/{agent_id}/goals")
async def get_agent_personal_goals(agent_id: int, evaluate: bool = True,
                                   session: AsyncSession = Depends(get_session)):
    """The agent's two diagnostic goals (survival, realism) with live progress."""
    service = PersonalGoalService(session)
    agent = await AgentService(session).get_agent(agent_id)
    if not agent:
        raise HTTPException(404, "Agent not found")
    if evaluate:
        goals = await service.evaluate_agent(agent_id, commit=True)
    else:
        goals = await service.list_goals(agent_id, commit=True)
    return {"agent_id": agent_id, "agent_name": agent.name, "goals": goals}


@router.post("/agents/{agent_id}/goals/evaluate")
async def evaluate_agent_personal_goals(agent_id: int,
                                        session: AsyncSession = Depends(get_session)):
    """Re-score both personal goals from the current simulation state."""
    service = PersonalGoalService(session)
    agent = await AgentService(session).get_agent(agent_id)
    if not agent:
        raise HTTPException(404, "Agent not found")
    goals = await service.evaluate_agent(agent_id, commit=True)
    return {"agent_id": agent_id, "agent_name": agent.name, "goals": goals}


@router.post("/agents/{agent_id}/goals/focus")
async def set_agent_goal_focus(agent_id: int, req: GoalFocusRequest,
                               session: AsyncSession = Depends(get_session)):
    """Set or clear the strategic focus of the survival or realism goal."""
    service = PersonalGoalService(session)
    agent = await AgentService(session).get_agent(agent_id)
    if not agent:
        raise HTTPException(404, "Agent not found")
    goal = await service.set_focus(agent_id, req.kind, req.focus, commit=True)
    if goal is None:
        raise HTTPException(400, "kind must be 'survival' or 'realism'")
    return goal


@router.get("/world/personal-goals")
async def world_personal_goals(session: AsyncSession = Depends(get_session)):
    """Fresh evaluation of the survival + realism goals of every controller."""
    return await PersonalGoalService(session).overview(commit=True)


@router.get("/world/personal-goals/weights")
async def world_personal_goal_weights():
    """Registered personal-goal weights with normalization/calibration checks."""
    from app.services.personal_goal_service import calibrate_goal_weights
    return calibrate_goal_weights()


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


@router.get("/world/state")
async def get_world_state(session: AsyncSession = Depends(get_session)):
    service = WorldService(session)
    return await service.snapshot()


@router.post("/world/advance")
async def advance_world(req: AdvanceWorldRequest, session: AsyncSession = Depends(get_session)):
    if req.minutes <= 0 or req.minutes > 60 * 24 * 365 * 10:
        raise HTTPException(400, "minutes must be between 1 and 10 years")
    service = WorldService(session)
    state = await service.get_state_row()
    result = await service.advance_clock(req.minutes)
    return {
        "ok": True,
        "time": format_sim_time(result["state"].world_minute),
        "events_created": result["events_created"],
        "routine": result.get("routine"),
        "overdue_loans": result.get("overdue_loans", 0),
        "defaulted_loans": result.get("defaulted_loans", 0),
    }


@router.get("/world/agreements")
async def list_world_agreements(limit: int = 50,
                                session: AsyncSession = Depends(get_session)):
    from app.services.contract_service import ContractService
    return await ContractService(session).list_agreements(max(1, min(limit, 200)))


@router.post("/world/agreements/loan")
async def create_world_loan(req: CreateLoanRequest,
                            session: AsyncSession = Depends(get_session)):
    from app.services.contract_service import ContractService, ContractError
    from app.services.ledger_service import LedgerError
    try:
        return await ContractService(session).create_loan(
            req.creator_agent_id, req.lender, req.borrower, req.resource,
            req.amount, req.due_hours, req.interest_pct, req.title, req.program_id,
            collateral_resource=req.collateral_resource,
            collateral_amount=req.collateral_amount,
            grace_hours=req.grace_hours,
        )
    except (ContractError, LedgerError) as e:
        raise HTTPException(400, str(e))


@router.post("/world/agreements/contract")
async def create_world_program_contract(req: CreateProgramContractRequest,
                                        session: AsyncSession = Depends(get_session)):
    from app.services.contract_service import ContractService, ContractError
    from app.services.ledger_service import LedgerError
    try:
        return await ContractService(session).create_program_contract(
            req.creator_agent_id, req.program_id, req.parties,
            req.title, req.description, req.params,
        )
    except (ContractError, LedgerError) as e:
        raise HTTPException(400, str(e))


@router.post("/world/agreements/production")
async def create_world_production_contract(req: CreateProductionContractRequest,
                                           session: AsyncSession = Depends(get_session)):
    from app.services.contract_service import ContractService, ContractError
    from app.services.ledger_service import LedgerError
    try:
        return await ContractService(session).create_production_contract(
            req.creator_agent_id, req.client_human, req.supplier_agent_id,
            req.output_resource, req.quantity, req.unit, req.requirements,
            req.verification, req.title, req.deadline_hours,
            req.payment_resource, req.payment_amount,
        )
    except (ContractError, LedgerError) as e:
        raise HTTPException(400, str(e))


@router.post("/world/agreements/{agreement_id}/execute")
async def execute_world_program_contract(agreement_id: int,
                                         req: AgreementActionRequest,
                                         session: AsyncSession = Depends(get_session)):
    from app.services.contract_service import ContractService, ContractError
    from app.services.ledger_service import LedgerError
    try:
        return await ContractService(session).execute_program_contract(
            agreement_id, req.agent_id,
        )
    except (ContractError, LedgerError) as e:
        raise HTTPException(400, str(e))


@router.post("/world/agreements/{agreement_id}/sign")
async def sign_world_agreement(agreement_id: int, req: AgreementActionRequest,
                               session: AsyncSession = Depends(get_session)):
    from app.services.contract_service import ContractService, ContractError
    from app.services.ledger_service import LedgerError
    try:
        return await ContractService(session).sign(agreement_id, req.agent_id)
    except (ContractError, LedgerError) as e:
        raise HTTPException(400, str(e))


@router.post("/world/agreements/{agreement_id}/repay")
async def repay_world_agreement(agreement_id: int, req: AgreementActionRequest,
                                session: AsyncSession = Depends(get_session)):
    from app.services.contract_service import ContractService, ContractError
    from app.services.ledger_service import LedgerError
    try:
        return await ContractService(session).repay(agreement_id, req.agent_id)
    except (ContractError, LedgerError) as e:
        raise HTTPException(400, str(e))


@router.post("/world/agreements/trade")
async def create_world_trade(req: CreateTradeRequest,
                             session: AsyncSession = Depends(get_session)):
    from app.services.contract_service import ContractService, ContractError
    from app.services.ledger_service import LedgerError
    try:
        return await ContractService(session).create_trade(
            req.creator_agent_id, req.from_human, req.give_resource, req.amount,
            req.to_human, req.receive_resource, req.receive_amount,
            req.title, req.program_id,
        )
    except (ContractError, LedgerError) as e:
        raise HTTPException(400, str(e))


@router.post("/world/travel")
async def world_travel(req: TravelRequest,
                       session: AsyncSession = Depends(get_session)):
    from app.models.models import Human
    from app.services.travel_service import TravelService, TravelError
    human = await session.get(Human, req.human_id)
    if not human:
        raise HTTPException(404, "Human not found")
    travel = TravelService(session)
    region = await travel.find_region(req.region)
    if not region:
        raise HTTPException(404, "Region not found")
    try:
        result = await travel.start_journey(human, region, req.reason)
    except TravelError as e:
        raise HTTPException(400, str(e))
    await session.commit()
    return result


@router.get("/world/humans")
async def list_world_humans(controller_agent_id: int | None = None,
                            session: AsyncSession = Depends(get_session)):
    service = WorldService(session)
    return await service.list_humans(controller_agent_id)


@router.get("/world/metrics")
async def world_metrics(session: AsyncSession = Depends(get_session)):
    from app.services.experiment_service import ExperimentService
    return await ExperimentService(session).metrics()


@router.post("/world/pool")
async def set_world_pool(req: PoolSizeRequest,
                         session: AsyncSession = Depends(get_session)):
    service = WorldService(session)
    try:
        return await service.set_controller_pool_size(req.agent_id, req.size)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.get("/world/ledger/audit")
async def world_ledger_audit(session: AsyncSession = Depends(get_session)):
    service = WorldService(session)
    return await service.ledger_audit()


@router.get("/world/demography")
async def world_demography(session: AsyncSession = Depends(get_session)):
    """Age structure, births/deaths and pregnancies of the current world."""
    from app.services.experiment_service import ExperimentService
    metrics = await ExperimentService(session).metrics()
    return metrics["demography"]


@router.get("/world/scenarios")
async def list_world_scenarios():
    """Available what-if presets and every configurable scenario setting."""
    from app.services.scenario_service import SCENARIO_DEFAULTS, ScenarioService
    return {"scenarios": ScenarioService.catalog(), "defaults": SCENARIO_DEFAULTS}


@router.get("/world/settings")
async def get_world_settings(session: AsyncSession = Depends(get_session)):
    from app.services.scenario_service import ScenarioService
    return await ScenarioService(session).get_settings()


@router.post("/world/settings")
async def update_world_settings(req: ScenarioSettingsRequest,
                                session: AsyncSession = Depends(get_session)):
    """Persist scenario knobs for the live world (validated against the registry)."""
    from app.services.scenario_service import ScenarioService
    service = ScenarioService(session)
    try:
        applied = await service.set_settings(req.changes)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"applied": applied, "settings": await service.get_settings()}


@router.post("/world/settings/reset")
async def reset_world_settings(session: AsyncSession = Depends(get_session)):
    from app.services.scenario_service import ScenarioService
    service = ScenarioService(session)
    removed = await service.reset()
    return {"removed": removed, "settings": await service.get_settings()}


@router.post("/world/scenarios/{name}/run")
async def run_world_scenario(name: str, req: ScenarioRunRequest | None = None,
                             session: AsyncSession = Depends(get_session)):
    """Compare a preset against the baseline on two isolated fresh worlds.

    This runs full routine simulation twice and can take a while for long
    experiments; both runs are reported with their metrics and deltas.
    """
    from app.services.experiment_service import run_scenario_experiment
    from app.services.scenario_service import ScenarioService
    if name not in {s["name"] for s in ScenarioService.catalog()}:
        raise HTTPException(404, f"Unknown scenario '{name}'")
    req = req or ScenarioRunRequest()
    try:
        report = await run_scenario_experiment(
            name, days=req.days, agent_count=req.agent_count,
            random_seed=req.random_seed, pool_size=req.pool_size,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {
        "scenario": name,
        "config": report["config"],
        "baseline": report["baseline"],
        "variant": report["variant"],
        "delta": report["delta"],
    }


@router.get("/world/thermodynamics")
async def world_thermodynamics():
    """Gas-species inventory, BOF carbon balance, calcination heat and air separation."""
    from app.services.thermo_service import ThermoService
    return ThermoService().metrics()


@router.get("/world/culture")
async def world_culture(controller_agent_id: int | None = None,
                        category: str | None = None,
                        session: AsyncSession = Depends(get_session)):
    """Emergent professions, practice hours and cultural trait distribution."""
    from app.services.culture_service import CultureService
    service = CultureService(session)
    return {
        "metrics": await service.metrics(controller_agent_id),
        "traits": await service.list_traits(
            controller_agent_id=controller_agent_id, category=category
        ),
    }


@router.get("/world/culture/humans/{human_id}")
async def world_human_culture(human_id: int,
                              session: AsyncSession = Depends(get_session)):
    """One human's profession, practice minutes and full trait provenance."""
    from app.services.culture_service import CultureService
    data = await CultureService(session).human_culture(human_id)
    if data is None:
        raise HTTPException(404, f"Human {human_id} not found")
    return data


@router.get("/world/information")
async def world_information(controller_agent_id: int | None = None,
                            kind: str | None = None,
                            region_id: int | None = None,
                            topic: str | None = None,
                            library_id: int | None = None,
                            limit: int = 100,
                            session: AsyncSession = Depends(get_session)):
    """In-world observations, rumor testimony, research syntheses and metrics."""
    from app.services.information_service import InformationService
    service = InformationService(session)
    return {
        "records": await service.list_records(
            controller_agent_id=controller_agent_id, kind=kind,
            region_id=region_id, topic=topic, library_id=library_id,
            limit=limit,
        ),
        "metrics": await service.metrics(controller_agent_id),
    }


@router.post("/world/information/observe")
async def world_information_observe(
        req: InformationObserveRequest,
        session: AsyncSession = Depends(get_session)):
    """Record an observation of real regional deposits/population state."""
    from app.services.information_service import InformationError, InformationService
    try:
        record = await InformationService(session).observe(
            req.human_id, topic=req.topic, resource_type=req.resource_type,
            minute=req.minute, note=req.note,
        )
    except InformationError as exc:
        raise HTTPException(400, str(exc))
    await session.commit()
    return {"record": record}


@router.post("/world/information/rumor")
async def world_information_rumor(
        req: InformationRumorRequest,
        session: AsyncSession = Depends(get_session)):
    """Relay testimony of an existing record; confidence decays per hop."""
    from app.services.information_service import InformationError, InformationService
    try:
        record = await InformationService(session).relay_rumor(
            req.source_record_id, req.listener_human_id,
            minute=req.minute, carrier_human_id=req.carrier_human_id,
            note=req.note,
        )
    except InformationError as exc:
        raise HTTPException(400, str(exc))
    await session.commit()
    return {"record": record}


@router.post("/world/information/research")
async def world_information_research(
        req: InformationResearchRequest,
        session: AsyncSession = Depends(get_session)):
    """Aggregate accessible in-world records into a research synthesis."""
    from app.services.information_service import InformationError, InformationService
    try:
        record = await InformationService(session).research(
            req.topic, req.researcher_human_id,
            resource_type=req.resource_type, region_id=req.region_id,
            minute=req.minute,
        )
    except InformationError as exc:
        raise HTTPException(400, str(exc))
    await session.commit()
    return {"record": record}


@router.get("/world/libraries")
async def world_libraries(controller_agent_id: int | None = None,
                          region_id: int | None = None,
                          session: AsyncSession = Depends(get_session)):
    """Community libraries founded with ledgered materials."""
    from app.services.information_service import InformationService
    return {
        "libraries": await InformationService(session).list_libraries(
            controller_agent_id=controller_agent_id, region_id=region_id,
        )
    }


@router.post("/world/libraries")
async def world_create_library(
        req: CreateLibraryRequest,
        session: AsyncSession = Depends(get_session)):
    """Found a library, consuming timber and cordage from community stock."""
    from app.services.information_service import InformationError, InformationService
    try:
        library = await InformationService(session).create_library(
            req.controller_agent_id, req.region_id, req.name,
            curator_human_id=req.curator_human_id, minute=req.minute,
        )
    except InformationError as exc:
        raise HTTPException(400, str(exc))
    await session.commit()
    return {"library": library}


@router.get("/world/libraries/{library_id}/records")
async def world_library_records(library_id: int,
                                session: AsyncSession = Depends(get_session)):
    """Catalog of records archived in one library."""
    from app.services.information_service import InformationError, InformationService
    service = InformationService(session)
    try:
        records = await service.library_records(library_id)
        libraries = await service.list_libraries()
    except InformationError as exc:
        raise HTTPException(404, str(exc))
    library = next((lib for lib in libraries if lib["id"] == library_id), None)
    return {"library": library, "records": records}


@router.post("/world/libraries/{library_id}/archive")
async def world_archive_library(
        library_id: int, req: ArchiveRecordRequest,
        session: AsyncSession = Depends(get_session)):
    """Archive one record or all local community records into a library."""
    from app.services.information_service import InformationError, InformationService
    service = InformationService(session)
    try:
        if req.record_id is not None:
            result = await service.archive_record(
                library_id, req.record_id, req.human_id, minute=req.minute
            )
        else:
            result = await service.archive_local_records(
                library_id, req.human_id,
                include_rumors=req.include_rumors, minute=req.minute,
            )
    except InformationError as exc:
        raise HTTPException(400, str(exc))
    await session.commit()
    return {"result": result}


@router.get("/world/equipment")
async def world_equipment(controller_agent_id: int | None = None,
                          session: AsyncSession = Depends(get_session)):
    """Reusable equipment condition, wear, failures and repair counts."""
    from app.services.equipment_service import EquipmentService
    return {
        "equipment": await EquipmentService(session).list_states(
            controller_agent_id
        )
    }


@router.get("/world/equipment/reliability")
async def world_equipment_reliability(controller_agent_id: int | None = None,
                                      session: AsyncSession = Depends(get_session)):
    """Reference-vs-observed per-unit reliability calibration diagnostics."""
    from app.services.equipment_service import EquipmentService
    return await EquipmentService(session).reliability_report(controller_agent_id)


@router.get("/world/terrain")
async def world_terrain(session: AsyncSession = Depends(get_session)):
    """Terrain classes and registered rolling-resistance multipliers per region."""
    from sqlalchemy import select
    from app.models.models import Region
    from app.services.terrain_service import region_terrain_factor, terrain_class
    regions = list((await session.execute(
        select(Region).order_by(Region.id)
    )).scalars().all())
    out = []
    for region in regions:
        out.append({
            "region_id": region.id,
            "code": region.code,
            "name": region.name,
            "biome": region.biome,
            "terrain_class": terrain_class(region),
            "terrain_factor": region_terrain_factor(region),
        })
    return {"regions": out}


@router.get("/world/logistics")
async def world_logistics(controller_agent_id: int | None = None,
                          status: str | None = None, limit: int = 100,
                          session: AsyncSession = Depends(get_session)):
    """Warehouses, cargo shipments, in-transit custody and carrying capacities."""
    from app.services.logistics_service import LogisticsService
    return await LogisticsService(session).metrics(
        controller_agent_id=controller_agent_id, status=status, limit=limit
    )


@router.get("/world/warehouses")
async def world_warehouses(controller_agent_id: int | None = None,
                           session: AsyncSession = Depends(get_session)):
    """Controller community warehouses with ledger-backed stock by region."""
    from app.services.logistics_service import LogisticsService
    return {
        "warehouses": await LogisticsService(session).list_warehouses(
            controller_agent_id
        )
    }


@router.post("/world/warehouses/terms")
async def world_warehouse_terms(req: WarehouseTermsRequest,
                                session: AsyncSession = Depends(get_session)):
    """Configure warehouse ownership/stewardship and service fee terms."""
    from app.services.logistics_service import LogisticsError, LogisticsService
    service = LogisticsService(session)
    try:
        warehouse = await service.set_warehouse_terms(
            req.controller_agent_id, req.region_id,
            owner_type=req.owner_type, owner_human_id=req.owner_human_id,
            fee_resource=req.fee_resource,
            storage_fee_per_kg_day=req.storage_fee_per_kg_day,
            handling_fee_per_kg=req.handling_fee_per_kg,
            insurance_fee_per_kg=req.insurance_fee_per_kg,
            name=req.name, minute=req.minute,
        )
    except LogisticsError as exc:
        raise HTTPException(400, str(exc))
    await session.commit()
    return {"warehouse": warehouse}


@router.get("/world/logistics/economics")
async def world_logistics_economics(controller_agent_id: int | None = None,
                                    session: AsyncSession = Depends(get_session)):
    """Ledger totals for porter/teamster wages, warehouse fees and pack feed."""
    from app.services.logistics_service import LogisticsService
    return await LogisticsService(session).economics_summary(
        controller_agent_id
    )


@router.get("/world/shipments")
async def world_shipments(controller_agent_id: int | None = None,
                          status: str | None = None, limit: int = 100,
                          session: AsyncSession = Depends(get_session)):
    """Logistics trips with departure/arrival, porter, vehicle and custody state."""
    from app.services.logistics_service import LogisticsService
    return {
        "shipments": await LogisticsService(session).list_shipments(
            controller_agent_id, status=status, limit=limit
        )
    }


@router.get("/world/events")
async def world_events(controller_agent_id: int | None = None,
                       status: str = "all",
                       event_type: str | None = None,
                       limit: int = 50, offset: int = 0,
                       session: AsyncSession = Depends(get_session)):
    """Controller event journal with pending/processed counts and queue summary."""
    from app.services.event_journal_service import (
        EventJournalError, EventJournalService,
    )
    try:
        return await EventJournalService(session).journal(
            controller_agent_id, status=status, event_type=event_type,
            limit=limit, offset=offset,
        )
    except EventJournalError as e:
        raise HTTPException(404, str(e))


@router.get("/world/events/queue")
async def world_event_queue(controller_agent_id: int | None = None,
                            minute: int | None = None, limit: int = 12,
                            session: AsyncSession = Depends(get_session)):
    """Priority/deduplicated pending event queue grouped by entity."""
    from app.services.event_journal_service import (
        EventJournalError, EventJournalService,
    )
    try:
        return await EventJournalService(session).pending_queue(
            controller_agent_id, minute=minute, limit=limit
        )
    except EventJournalError as e:
        raise HTTPException(404, str(e))


@router.get("/world/events/stream")
async def world_event_stream(controller_agent_id: int | None = None,
                             interval: float = 2.0, limit: int = 12,
                             session: AsyncSession = Depends(get_session)):
    """Server-Sent Events push of the grouped pending controller queue."""
    import asyncio
    import json
    from fastapi.responses import StreamingResponse
    from app.core.database import async_session
    from app.services.event_journal_service import (
        EventJournalError, EventJournalService,
    )
    if controller_agent_id is not None:
        try:
            await EventJournalService(session).pending_queue(
                controller_agent_id, limit=1
            )
        except EventJournalError as e:
            raise HTTPException(404, str(e))
    delay = max(0.25, min(float(interval or 2.0), 30.0))

    async def event_stream():
        while True:
            try:
                async with async_session() as live_session:
                    payload = await EventJournalService(
                        live_session
                    ).pending_queue(controller_agent_id, limit=limit)
                yield "data: " + json.dumps(
                    payload, ensure_ascii=False, default=str
                ) + "\n\n"
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # keep the stream honest and alive
                yield "event: error\ndata: " + json.dumps(
                    {"error": str(exc)}, ensure_ascii=False
                ) + "\n\n"
            await asyncio.sleep(delay)

    return StreamingResponse(
        event_stream(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/world/events/ack")
async def acknowledge_world_events(req: AckEventsRequest,
                                   session: AsyncSession = Depends(get_session)):
    """Acknowledge pending controller events (all, selected ids, or up to minute)."""
    from app.services.event_journal_service import (
        EventJournalError, EventJournalService,
    )
    try:
        return await EventJournalService(session).acknowledge(
            req.controller_agent_id, event_ids=req.event_ids,
            up_to_minute=req.up_to_minute, commit=True,
        )
    except EventJournalError as e:
        raise HTTPException(404, str(e))


@router.get("/world/markets")
async def world_markets(session: AsyncSession = Depends(get_session)):
    """Market prices, volume, open orders, active news and recent trades."""
    return await MarketService(session).market_metrics()


@router.get("/world/markets/{resource}/history")
async def world_market_history(resource: str, limit: int = 50,
                               session: AsyncSession = Depends(get_session)):
    try:
        return {"resource": resource,
                "points": await MarketService(session).price_history(resource, limit)}
    except MarketError as e:
        raise HTTPException(404, str(e))


@router.post("/world/markets/orders")
async def place_market_order(req: MarketOrderRequest,
                             session: AsyncSession = Depends(get_session)):
    try:
        return await MarketService(session).place_order(
            req.agent_id, req.human_id, req.resource, req.side,
            req.quantity, req.limit_price,
        )
    except MarketError as e:
        raise HTTPException(400, str(e))


@router.post("/world/markets/orders/{order_id}/cancel")
async def cancel_market_order(order_id: int, req: CancelOrderRequest,
                              session: AsyncSession = Depends(get_session)):
    try:
        return await MarketService(session).cancel_order(order_id, req.agent_id)
    except MarketError as e:
        raise HTTPException(400, str(e))


@router.get("/world/news")
async def world_news(limit: int = 20, active_only: bool = False,
                     session: AsyncSession = Depends(get_session)):
    return await MarketService(session).list_news(limit, active_only)


@router.post("/world/news")
async def publish_world_news(req: NewsRequest,
                             session: AsyncSession = Depends(get_session)):
    """Publish a news item; affected markets are repriced immediately."""
    try:
        return await MarketService(session).publish_news(
            req.headline, category=req.category, resource_type=req.resource_type,
            sentiment=req.sentiment, magnitude=req.magnitude,
            expires_days=req.expires_days, source="api", agent_id=req.agent_id,
        )
    except MarketError as e:
        raise HTTPException(400, str(e))


@router.get("/world/map")
async def world_map(layer: str = "land", session: AsyncSession = Depends(get_session)):
    if layer not in ("land", "land_110m", "lakes", "rivers", "countries"):
        raise HTTPException(400, "Unknown map layer")
    service = WorldService(session)
    try:
        return await service.map_geojson(layer)
    except FileNotFoundError:
        raise HTTPException(404, f"Map layer '{layer}' is not installed")


@router.get("/programs/{program_id}/versions")
async def list_program_versions(program_id: int, session: AsyncSession = Depends(get_session)):
    service = ProgramService(session)
    if not await service.get_program(program_id):
        raise HTTPException(404, "Program not found")
    return await service.list_versions(program_id)


@router.get("/programs/{program_id}/versions/diff")
async def diff_program_versions(program_id: int,
                                from_version: int | None = None,
                                to_version: int | None = None,
                                session: AsyncSession = Depends(get_session)):
    """Unified diff between two program snapshots (default: previous -> latest)."""
    service = ProgramService(session)
    result = await service.diff_versions(program_id, from_version, to_version)
    if result is None:
        raise HTTPException(404, "Program or version not found")
    return result


@router.post("/programs/{program_id}/versions/{version}/sign")
async def sign_program_version(program_id: int, version: int, req: SignVersionRequest,
                               session: AsyncSession = Depends(get_session)):
    """Approve one exact version; re-signing is idempotent."""
    result = await ProgramService(session).sign_version(
        program_id, version, req.agent_id, req.note
    )
    if result is None:
        raise HTTPException(404, "Program, version or agent not found")
    return result


@router.get("/programs/{program_id}/versions/{version}/signatures")
async def list_program_version_signatures(program_id: int, version: int,
                                          session: AsyncSession = Depends(get_session)):
    service = ProgramService(session)
    if not await service.get_program(program_id):
        raise HTTPException(404, "Program not found")
    return await service.list_signatures(program_id, version)


@router.get("/programs/{program_id}/signatures/verify")
async def verify_program_signatures(program_id: int, version: int | None = None,
                                    session: AsyncSession = Depends(get_session)):
    """Recompute signatures against the stored snapshots (tamper detection)."""
    result = await ProgramService(session).verify_signatures(program_id, version)
    if result is None:
        raise HTTPException(404, "Program or version not found")
    return result


@router.get("/system/parameters")
async def system_parameters(group: str | None = None):
    """Every simulation constant with its unit and real-world source."""
    from app.core.parameters import PARAMETERS, all_parameters, by_group
    if group:
        return {
            "group": group,
            "parameters": [
                p.as_dict() for p in PARAMETERS.values() if p.group == group
            ],
        }
    return {
        "count": len(PARAMETERS),
        "groups": by_group(),
        "parameters": all_parameters(),
    }


@router.get("/system/migrations")
async def system_migrations():
    """Schema migration status (applied and pending)."""
    from app.core.database import engine
    from app.core.migrator import migration_status
    return await migration_status(engine)


@router.post("/programs/{program_id}/versions/{version}/rollback")
async def rollback_program(program_id: int, version: int,
                           req: RollbackProgramRequest | None = None,
                           session: AsyncSession = Depends(get_session)):
    service = ProgramService(session)
    editor_id = req.editor_id if req and req.editor_id is not None else 0
    updated = await service.rollback_program(program_id, version, editor_id)
    if not updated:
        raise HTTPException(404, "Program or version not found")
    return {"ok": True, "id": updated.id, "version": updated.version}


@router.get("/agreements")
async def list_agreements(limit: int = 50, session: AsyncSession = Depends(get_session)):
    service = AgreementService(session)
    return await service.list_agreements(limit)


@router.get("/world/production/processes")
async def world_production_processes(session: AsyncSession = Depends(get_session)):
    """Scientific process registry with validation and mass balances."""
    return ProductionService(session).list_processes()


@router.get("/world/production/processes/{process_id}")
async def world_production_process(process_id: str,
                                   session: AsyncSession = Depends(get_session)):
    try:
        return ProductionService(session).get_process(process_id)
    except ProductionError as exc:
        raise HTTPException(404, str(exc))


@router.get("/world/production/actions")
async def world_production_actions(kind: str | None = None,
                                   detail: str = "coarse"):
    """Atomic operation vocabulary; optional expansion at coarse/fine depth."""
    if kind:
        try:
            action = get_action(kind).as_dict()
            action["expanded"] = expand_action(kind, detail)
            return action
        except (KeyError, ValueError) as exc:
            raise HTTPException(400, str(exc))
    return catalog_summary()


@router.post("/world/production/goals")
async def plan_production_goal(req: ProductionGoalRequest,
                               session: AsyncSession = Depends(get_session)):
    """Validate a production order, build its AND/OR graph and completeness report."""
    try:
        return await ProductionService(session).plan_goal(
            controller_agent_id=req.controller_agent_id,
            output_resource=req.output_resource,
            quantity=req.quantity,
            unit=req.unit,
            requirements=req.requirements,
            verification=req.verification,
            title=req.title,
        )
    except (TaskSpecError, ProductionError) as exc:
        raise HTTPException(400, str(exc))


@router.get("/world/production/goals")
async def list_production_goals(controller_agent_id: int | None = None,
                                limit: int = 50,
                                session: AsyncSession = Depends(get_session)):
    return await ProductionService(session).list_goals(
        controller_agent_id=controller_agent_id, limit=limit
    )


@router.get("/world/production/goals/{goal_id}")
async def get_production_goal(goal_id: int,
                              session: AsyncSession = Depends(get_session)):
    try:
        return await ProductionService(session).get_goal(goal_id)
    except ProductionError as exc:
        raise HTTPException(404, str(exc))


@router.get("/world/production/goals/{goal_id}/report")
async def get_production_goal_report(goal_id: int,
                                     session: AsyncSession = Depends(get_session)):
    try:
        return await ProductionService(session).get_report(goal_id)
    except ProductionError as exc:
        raise HTTPException(404, str(exc))


@router.post("/world/production/goals/{goal_id}/execute")
async def execute_production_goal(goal_id: int,
                                  session: AsyncSession = Depends(get_session)):
    """Execute concrete atomic instructions; only the simulator credits products."""
    try:
        return await ProductionService(session).execute_goal(goal_id)
    except ProductionError as exc:
        raise HTTPException(400, str(exc))


@router.post("/world/production/goals/{goal_id}/schedule")
async def schedule_production_goal(goal_id: int,
                                   req: ScheduleGoalRequest | None = None,
                                   session: AsyncSession = Depends(get_session)):
    """Schedule all atomic operations on the simulation clock with human work blocks."""
    try:
        start = req.start_minute if req else None
        return await ProductionService(session).schedule_goal(goal_id, start_minute=start)
    except ProductionError as exc:
        raise HTTPException(400, str(exc))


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
