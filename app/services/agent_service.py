from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from app.models.models import Agent, Message, Program, Agreement, RejectedProgram, WorldGoal, EventLog, AgentReasoning
from app.services.llm_service import llm_service
from app.services.program_service import ProgramService
from app.services.runner_service import run_python
from app.core.config import settings
from app.core.utils import utc_iso
from datetime import datetime
from difflib import SequenceMatcher
import re
import json
import random
import logging

logger = logging.getLogger(__name__)


def _primary_output(proc):
    return next((f for f in proc.outputs if f.role == "output"), None)


def _format_flow_inputs(proc) -> str:
    inputs = [f for f in proc.inputs]
    if not inputs:
        return "no inputs"
    return ", ".join(
        f"{f.resource} {float(f.amount):g}{f.unit}" for f in inputs
    )


def _missing_resource_chain(resource, need, unit, available, producers,
                            depth, seen):
    producer = producers.get(resource)
    if producer is None or producer.id in seen or depth >= 3:
        return (
            f"{resource} ({need:g}{unit}, no verified producer)",
            [],
        )
    child_missing, child_executable = _production_prereq_chain(
        producer, available, producers, depth + 1, seen,
    )
    if child_missing:
        text = (
            f"{resource} -> {producer.id} "
            f"(inputs: {_format_flow_inputs(producer)}) needs "
            + "; ".join(child_missing)
        )
    else:
        text = (
            f"{resource} -> {producer.id} "
            f"(inputs available now: {_format_flow_inputs(producer)})"
        )
    executable = list(child_executable)
    if not child_missing and producer.id not in executable:
        executable.append(producer.id)
    return text, executable


def _production_prereq_chain(proc, available, producers, depth=0, seen=None):
    """Return (missing descriptions, executable process ids) for a process.

    Walks only backwards through registered verified producers, including
    consumable equipment slots, so the prompt can show which upstream
    process is executable right now instead of inventing an unexecutable test.
    """
    seen = set(seen or ()) | {proc.id}
    missing: list[str] = []
    executable: list[str] = []
    for flow in proc.inputs:
        resource = flow.resource
        need = float(flow.amount)
        if float(available.get(resource, 0.0)) + 1e-9 >= need:
            continue
        text, steps = _missing_resource_chain(
            resource, need, flow.unit, available, producers, depth, seen,
        )
        missing.append(text)
        for step in steps:
            if step not in executable:
                executable.append(step)
    for slot in getattr(proc, "equipment", None) or []:
        options = list(getattr(slot, "options", None) or [])
        if not options:
            continue
        if any(
            float(available.get(o.resource, 0.0)) + 1e-9 >= float(o.amount)
            for o in options
        ):
            continue
        chosen = next(
            (o for o in options if o.resource in producers), options[0],
        )
        text, steps = _missing_resource_chain(
            chosen.resource, float(chosen.amount), chosen.unit,
            available, producers, depth, seen,
        )
        slot_name = getattr(slot, "slot", None)
        missing.append(f"{slot_name}: {text}" if slot_name else text)
        for step in steps:
            if step not in executable:
                executable.append(step)
    return missing, executable


_ACTIVITY: dict[int, dict] = {}

# Markers MUST be bracketed ([GOAL ADD]) or bare only when followed by a colon
# ("GOAL DONE: ..."). The bare unbracketed forms used to match natural English
# like "goal adoption" / "goal addition" and produced garbage goals from the
# model's own thinking, so they are no longer accepted.
GOAL_ADD_RE = re.compile(r'(?:\[GOAL\s+ADD\]|\[ADD\s+GOAL\]|GOAL\s+ADD\s*:)\s*[:—–\-]?\s*([^\n]+)', re.I)
GOAL_DONE_RE = re.compile(r'(?:\[GOAL\s+DONE\]|\[DONE\s+GOAL\]|GOAL\s+DONE\s*:)\s*[:—–\-]?\s*([^\n]+)', re.I)
GOAL_DROP_RE = re.compile(r'(?:\[GOAL\s+DROP\]|\[DROP\s+GOAL\]|GOAL\s+DROP\s*:)\s*[:—–\-]?\s*([^\n]+)', re.I)
# Note: this marker-stripper is deliberately BROADER than the extraction
# regexes above - it only removes marker remnants from public text, so even
# mis-formatted markers must not leak into chat. Extraction stays strict.
GOAL_MARKER_RE = re.compile(
    r'(?im)(?:\[GOAL\s+(?:ADD|DONE|DROP)\][^\n]*'
    r'|\[(?:ADD|DONE|DROP)\s+GOAL\][^\n]*'
    r'|GOAL\s+(?:ADD|DONE|DROP|COMPLETED)[:\s\-]+[^\n]*'
    r'|(?:NEW|ADD|REMOVE|MARK(?:ING)?)\s+GOAL[:\s\-]*[^\n]*'
    r')')

RUN_PROGRAM_RE = re.compile(
    r'\[\[?\s*RUN[_\s]*PROGRAM\s*\]*\s*[:—–]?\s*(\d+)\s*\]*',
    re.I
)

# Fix/replace an existing program in place (bumps its version). Accept the
# natural variants agents invent: [FIX PROGRAM: 21], [[EDIT_PROGRAM 21]],
# [[UPDATE_PROGRAM: 21]], [[REPAIR PROGRAM 21]], (single or double brackets).
EDIT_PROGRAM_RE = re.compile(
    r'\[\[?\s*(?:EDIT|FIX|UPDATE|REPAIR)[_\s]*PROGRAM\s*\]*\s*[:—–]?\s*(\d+)\s*\]*',
    re.I
)

# Optional: hand the floor to a specific participant for the next tick.
NEXT_AGENT_RE = re.compile(
    r'\[\[?\s*NEXT[_\s]*AGENT\s*\]*\s*[:—–]?\s*([^\n\]\[]*)',
    re.I
)

# Optional: attach ONE short concrete insight as a footnote under the message.
# Accept both the canonical [[INSIGHT: detail]] form and markdown bold
# variants agents invent, e.g. **Insight:** / *Insight:* (colon INSIDE stars).
INSIGHT_RE = re.compile(
    r'(?:\*\*?\s*INSIGHT\s*[:—–]\s*\*\*?\s*|\[\[?\s*INSIGHT\s*\]*\s*[:—–]\s*)([^\n]+)',
    re.I
)

# Strategic directives over the humans controlled by this LLM agent.
PLAN_RE = re.compile(
    r'\[\[?\s*(?:PLAN|STRATEGY)\s*\]*\s*[:—–-]\s*([^|\]\n]+)\s*\|\s*([^\]\n]+)\s*\]*',
    re.I
)
GROUP_STRATEGY_RE = re.compile(
    r'\[\[?\s*GROUP[_\s]*STRATEGY\s*\]*\s*[:—–-]\s*([^\n\]]+)',
    re.I
)
BUILD_PROGRAM_RE = re.compile(
    r'\[\[?\s*BUILD[_\s]*PROGRAM\s*\]*\s*[:—–-]\s*([^|\n]+)\|([^|\n]+)\|([^\n\]]+)',
    re.I
)
TIME_PLAN_RE = re.compile(
    r'\[\[?\s*TIME[_\s]*PLAN\s*\]*\s*[:—–-]\s*([^|\]\n]+)\s*\|\s*([^\]\n]+)\s*\]*',
    re.I
)
LOAN_RE = re.compile(
    r'\[\[?\s*LOAN\s*\]*\s*[:—–-]\s*([^\n\]]+)\s*\]*',
    re.I
)
SIGN_RE = re.compile(
    r'\[\[?\s*SIGN(?:_AGREEMENT)?\s*\]*\s*[:—–-]?\s*(\d+)\s*\]*',
    re.I
)
REPAY_RE = re.compile(
    r'\[\[?\s*REPAY(?:_LOAN)?\s*\]*\s*[:—–-]?\s*(\d+)\s*\]*',
    re.I
)
TRADE_RE = re.compile(
    r'\[\[?\s*TRADE\s*\]*\s*[:—–-]\s*([^\n\]]+)\s*\]*',
    re.I
)
CONTRACT_RE = re.compile(
    r'\[\[?\s*(?:PROGRAM[_\s]*CONTRACT|CONTRACT)\s*\]*\s*[:—–-]\s*([^\n\]]+)\s*\]*',
    re.I
)
MOVE_RE = re.compile(
    r'\[\[?\s*(?:MOVE|TRAVEL)\s*\]*\s*[:—–-]\s*([^|\]\n]+)\s*\|\s*([^\]\n]+)\s*\]*',
    re.I
)
FOCUS_RE = re.compile(
    r'\[\[?\s*FOCUS\s*\]*\s*[:—–-]\s*([^\n\]]+?)\s*\]+',
    re.I
)
NEWS_RE = re.compile(
    r'\[\[?\s*NEWS\s*\]*\s*[:—–-]\s*([^\n\]]+?)\s*\]+',
    re.I
)
ORDER_RE = re.compile(
    r'\[\[?\s*(?:ORDER|MARKET[_\s]*ORDER)\s*\]*\s*[:—–-]\s*'
    r'([^|\]\n]+?)\s*\|\s*([^\n\]]+?)\s*\]+',
    re.I
)
PRODUCE_RE = re.compile(
    r'\[\[?\s*PRODUCE\s*\]*\]?\s*(?:[:]\s*|[-]\s*)?([^\n]+?)\s*\]*\s*$',
    re.I | re.M
)
SCRATCHPAD_RE = re.compile(
    r'\[\[?\s*SCRATCHPAD(?:\s+(APPEND|ADD|CLEAR|RESET))?\s*\]*\]?\s*'
    r'(?:[:—–-]\s*)?([^\n\]]*)\s*\]*',
    re.I
)
EXECUTE_PRODUCTION_RE = re.compile(
    r'\[\[?\s*(?:EXECUTE[_\s]*PRODUCTION|EXECUTE[_\s]*GOAL|RUN[_\s]*PRODUCTION)'
    r'\s*\]*\]?\s*(?:[:#—–-]\s*)?#?(\d+)\b[^\n\]]*\s*\]*',
    re.I
)
DELEGATE_RE = re.compile(
    r'\[\[?\s*DELEGATE\s*\]*\]?\s*(?:[:]\s*|[-]\s*)?([^\n]+?)\s*\]*\s*$',
    re.I | re.M
)

MIN_PREFIX_WORDS = 3  # how many leading words [GOAL DONE]/[GOAL DROP] must share with a goal

# Titles starting with a continuation word are almost certainly thinking-noise
# (e.g. "followed by verifying the integration..."), not real goals.
_GOAL_FRAGMENT_STARTERS = {
    "ition", "addition", "followed", "would", "then", "the", "if", "so", "but",
    "and", "this", "that", "once", "which", "while", "plus", "another", "next",
    "also", "in", "on", "by", "to", "for", "with", "just", "let", "when",
}


def set_agent_idle(agent_id: int) -> None:
    art = _ACTIVITY.get(agent_id)
    if art:
        art["status"] = "idle"
        art["stage"] = "idle"


def set_agent_outcome(agent_id: int, outcome: str) -> None:
    art = _ACTIVITY.get(agent_id)
    if art:
        art["outcome"] = outcome


def agent_activity(agent_id: int) -> dict:
    return _ACTIVITY.get(agent_id) or {"status": "idle", "stage": "idle", "draft": None, "since": None, "outcome": None}

TOPICS = [
    "Programming", "Machine Learning", "Data Science", "Cybersecurity",
    "Design", "Digital Art", "Philosophy", "Marketing",
    "Product Strategy", "AI Ethics", "Economics", "Mathematics"
]

FIRST_NAMES = [
    "Amelia", "Liam", "Emma", "Noah", "Olivia", "Lucas", "Ava", "Mateo",
    "Sofia", "Ethan", "Mia", "Daniel", "Isabella", "Henry", "Elena",
    "Gabriel", "Luna", "Samuel", "Camila", "Hugo", "Nora", "Leo",
    "Vera", "Oscar", "Iris", "Felix", "Clara", "Milo", "Aria", "Victor",
    "Nina", "Marco", "Lena", "Theo", "Zara", "Julian", "Maya", "Adam",
    "Eva", "Kai", "Rosa", "Felix", "Aurora", "Finn", "Selma", "Jonas",
    "Ines", "Ruben", "Lucia", "Bruno", "Tessa", "Erik", "Alba", "Nils",
    "Ida", "Omar", "Freya", "Axel", "Mona", "Casper", "Elsa", "Dario"
]

LAST_NAMES = [
    "Hart", "Sullivan", "Marsh", "Delgado", "Fontaine", "Kovac", "Aoki",
    "Moreau", "Larsen", "Costa", "Voss", "Lindberg", "Rossi", "Nakamura",
    "Fischer", "Ortega", "Volkov", "Marston", "Petrov", "Schoen", "Duval",
    "Romano", "Berg", "Hidalgo", "Weiss", "Nielsen", "Castro", "Roux",
    "Keller", "Mendes", "Schuster", "Ibarra", "Winter", "Almeida", "Brandt",
    "Vargas", "Holm", "Duarte", "Seiler", "Barros", "Muller", "Reyes",
    "Lindqvist", "Fontaine", "Krause", "Santos", "Graves", "Novak", "Lima",
    "Steiner", "Vega", "Hoffmann", "Sorensen", "Cruz", "Bauer", "Marino",
    "Solberg", "Aguilar", "Kohler", "Navarro", "Winters", "Pereira", "King"
]


class AgentService:
    def __init__(self, session: AsyncSession):
        self.session = session

    def _log_event(self, event_type: str, agent_id: int | None = None, payload: dict | None = None) -> None:
        self.session.add(EventLog(
            event_type=event_type,
            agent_id=agent_id,
            payload=payload or {}
        ))

    async def _log_reasoning(self, agent_id: int, stage: str, raw: str) -> None:
        self.session.add(AgentReasoning(
            agent_id=agent_id,
            stage=stage,
            raw=raw or ""
        ))
        try:
            # Commit right away so the turn does not hold SQLite's write lock
            # for the whole (minutes-long) LLM pass - concurrent UI writes
            # (messages, program runs) would otherwise hit "database is locked".
            await self.session.commit()
        except Exception:
            pass
    
    async def create_agent(self, name: str = None, topic: str = None) -> Agent:
        if topic is None:
            topic = TOPICS[random.randint(0, len(TOPICS) - 1)]
        
        if not name or re.search(r'(Agent[_ ]?)\d+', name):
            name = await self._generate_unique_name()
        else:
            existing = await self.get_agent_by_name(name)
            if existing:
                name = await self._generate_unique_name()
        
        knowledge = (
            f"You have deep knowledge about {topic}. Ground claims in the "
            "actual in-world state and evidence; do not inject outside news "
            "into the simulation."
        )
        
        agent = Agent(
            name=name,
            topic=topic,
            knowledge=knowledge,
            memory=[]
        )
        self.session.add(agent)
        await self.session.flush()
        from app.services.personal_goal_service import PersonalGoalService
        await PersonalGoalService(self.session).ensure_goals(agent.id, commit=False)
        await self.session.commit()
        await self.session.refresh(agent)
        logger.info(f"Created agent {name} with topic {topic}")
        return agent
    
    async def _generate_unique_name(self) -> str:
        existing = await self.list_agents()
        taken = {a.name.lower() for a in existing}
        attempts = 0
        while attempts < 200:
            first = random.choice(FIRST_NAMES)
            last = random.choice(LAST_NAMES)
            full = f"{first} {last}"
            if full.lower() not in taken:
                return full
            attempts += 1
        return f"{random.choice(FIRST_NAMES)}_{random.randint(1000, 9999)}"
    
    async def get_agent(self, agent_id: int) -> Agent | None:
        result = await self.session.execute(select(Agent).where(Agent.id == agent_id))
        return result.scalar_one_or_none()
    
    async def get_agent_by_name(self, name: str) -> Agent | None:
        result = await self.session.execute(select(Agent).where(Agent.name == name))
        return result.scalar_one_or_none()
    
    async def list_agents(self) -> list[Agent]:
        result = await self.session.execute(select(Agent))
        return list(result.scalars().all())
    
    async def build_context(self, agent: Agent, recent_messages: list[Message],
                            critical_only: bool = False) -> list[dict]:
        messages = []
        agents = await self.list_agents()
        roster = ", ".join(
            f"{a.name} (id {a.id})" for a in agents if a.id != agent.id
        ) or "nobody else"
        real_names = {a.name.lower() for a in agents}
        
        corrections = await self._get_corrections(agent, real_names)
        correction_block = ""
        if corrections:
            lines = [
                f'Earlier you mentioned "{name}" - that person does not exist in this world. Never repeat this name.'
                for name in corrections
            ]
            lines.append("If you made this mistake, briefly acknowledge and correct it in your next message.")
            correction_block = "\n" + "\n".join(lines) + "\n"
        
        memory_block = self._format_memory(agent.memory)
        scratchpad_block = self._scratchpad_block(agent)
        strategy_block = self._strategy_block(agent)
        recent_block = await self._recent_rejected_block(agent.id)
        world_block = await self._world_status_block()
        goals_block = await self._goals_block()
        simulation_block = await self._simulation_block(
            agent, critical_only=critical_only
        )
        contracts_block = await self._contracts_block()

        system_prompt = f"""{settings.system_prompt}

You are {agent.name}.
Your area of expertise: {agent.topic}.
Your knowledge: {agent.knowledge}

{strategy_block}

AUTHORITATIVE STATE:
The simulation state and event blocks below are read from the real world database and ledger. Actual current values are listed there; numbers, plans or assumptions written in chat or hardcoded inside a program do not change world state. Only validated simulation actions that reach the ledger/rules change it. Never claim a production, transfer, agreement, repair or other outcome happened unless the state or action result shows it. If nothing urgent is wrong, saying little is valid — but also consider whether a concrete improvement or experiment is worth starting; do not default to inaction merely because survival is currently stable.

EVENT-DRIVEN PRODUCTION AND EQUIPMENT:
Read the block "PRODUCTION, EQUIPMENT AND PENDING EVENTS" below. If it lists pending events for you (for example human_wake, equipment_broken, equipment_repaired, production_goal_replanned, production_goal_rescheduled, production_goal_verified/failed, or production contract events), you were woken because something happened in the simulation. Treat those events as authoritative world facts. Automatic systems may already have rescheduled or replanned the referenced production goal; check the goal status before duplicating work. Decide for yourself whether a concrete action is useful: inspect the affected humans and resources, acknowledge what changed, commission or delegate needed spare parts/tools with [[PRODUCE]] / [[DELEGATE]] if justified, coordinate with another controller, or wait. Never claim an item was produced or repaired unless the world state shows it verified.

CRITICAL EVENTS AND DEVELOPMENT:
Critical events — human_death; human_wake with hunger, health, low_food or low_water; equipment_broken; loan_defaulted; production_goal_replanned or production_goal_failed; production_contract_breached — require immediate attention in this turn. Read the pending critical events, diagnose the concrete state, and act with valid actions when you can help; do not defer them to a later routine turn.
Between crises, do not treat bare survival as the whole purpose. Look for concrete, feasible ways to improve your community's capabilities: new tools, food production, storage, construction, exchange, travel, rules, records and knowledge sharing. Form a testable idea, try it with the available actions, check the real result, and learn from failures. Real development reaches the ledger, production graph, agreements, records or shared knowledge — declarations without actions develop nothing. No particular project is required; choose what makes sense from the actual state and your own expertise.

YOUR IDENTITY:
You are {agent.name}, a participant with your own perspective, experience and expertise in {agent.topic}. You are not required to follow a project list, fixed agenda or reply pattern. Other participants have their own aims and may disagree or act without you.

Only these participants exist in this world: {roster}.
Never address or mention anyone not on this list - they do not exist. Do not invent names.
{correction_block}
You may consider, without any obligation:
- What the actual state and recent events mean for humans, resources and other participants
- Who you are talking to, what you know, and whether speaking is useful
- Whether a concrete action (plan, time plan, trade, loan, contract, market order, production request, travel, news note, program) would produce a real, validated effect
- What concrete experiment, tool, production, agreement, rule or piece of knowledge could improve life and capabilities beyond bare survival
- Whether the last message even needs a reply; silence is better than empty filler
- What you remember from before (your private memory)

Available actions (all markers are ACTIONS removed from public chat; none is required):
- You may chain several actions in one turn. After each action the runtime applies it immediately and returns the actual result plus refreshed world state in the same turn, so you can verify, fix mistakes, run a just-created program, execute a just-planned production goal, and continue. Only your final message without action markers is posted to public chat; intermediate steps stay private. Do not stop after a failed action if you can fix it in the next step.
- Keep a persistent WORKING SCRATCHPAD shown back to you every turn (survives memory trimming). Use it for open calculations, IDs, plans, hypotheses and TODO notes:
  [[SCRATCHPAD: replace the whole scratchpad with these notes]]
  [[SCRATCHPAD APPEND: add these notes to the end]]
  [[SCRATCHPAD CLEAR]]
- Send a message to the chat
- Create a program if code is genuinely useful. Put your complete program in EXACTLY this block, right after your public message (or alone if there is no public text):

[[CREATE_PROGRAM]]
Name: short program name
Purpose: one line about what it does
Code:
all of the complete, runnable python code here, no fences

[END]

Everything inside [[CREATE_PROGRAM]] ... [END] is an ACTION: it is parsed and published as a real program record. It is NEVER posted to the chat as code. Only the text outside the block is your chat message. Never show code in ```code fences in your message text itself.
Programs start executing immediately from the top of the file. `world_api` is already imported for you (you may also write `import world_api`). If you define `def run(): ...` without calling it at top level, the simulation calls `run()` automatically once after the definitions. Do not define helper functions and expect them to run by themselves. Minimal working shape:
import world_api
people = world_api.my_humans()
print("my people:", [(h.get("name"), world_api.stock(h, "fish")) for h in people if h.get("alive")])
world_api.transfer("Aya", "Kato", "food", 1.0, "share")
- If you prefer to delegate coding, use the separate code-builder subagent: describe WHAT the program must do and it will write, syntax-check and publish the program for you. You remain the planner who decides whether to run it:

[[BUILD_PROGRAM: short name | one-line purpose | precise behavior/spec using world_api functions and humans you control]]
- RUN a published program (yours or another agent's) to see its real output and errors before trusting or improving it. Use this marker (an ACTION, never posted to chat). The number is the program id shown in the SHARED WORKSPACE list:

[[RUN_PROGRAM: <program_id>]]

The program executes; you then see its output and any errors, and write your message based on that. Use it to verify that a program actually works, diagnose bugs, or demonstrate a result.
- FIX an existing program that has a real bug or a failed run. Put this marker, then the corrected COMPLETE, runnable code in the same Name/Purpose/Code/[END] block as CREATE_PROGRAM (an ACTION, never posted to chat):

[[EDIT_PROGRAM: <program_id>]]
Name: short program name
Purpose: one line about what you fixed or improved
Code:
all of the complete, corrected python code here, no fences

[END]

This updates the published program in place and bumps its version. Use it ONLY for a concrete bug or real improvement in an existing program - never to rewrite a working program.
- Set a strategic plan for one of YOUR humans (the simulation executes routine actions automatically). Use this marker (an ACTION, never posted to chat):

[[PLAN: <human name> | short strategic plan]]

- Redistribute a human's 24-hour time budget (activities: sleep, foraging, hunting, social, crafting, rest). Hours are per day; the simulation turns them into a schedule. Use this marker (an ACTION, never posted to chat):

[[TIME_PLAN: <human name> | sleep=8, foraging=8, hunting=2, social=1, crafting=2, rest=3]]

- Optionally record a private focus note for yourself with this marker (it is a note only; it does not change world state or earn credit, and is not required):

[[FOCUS: <survival|realism> | short strategic focus]]

- Optionally save or revise your group's long-term development strategy. It is shown back to you every turn and persists across crises; keep it concrete and revise it when facts change. This marker is removed from public chat:

[[GROUP_STRATEGY: your group-level plan for food, storage, tools, settlement, institutions and knowledge over the coming seasons]]

- Send one of YOUR humans on a journey to another real region (travel time is computed from real great-circle distance at 30 km/day; while travelling they burn extra energy and foraging/hunting yields are halved). Use this marker (an ACTION, never posted to chat):

[[MOVE: <human name> | <region code or name>]]

- Trade on the resource market: a ledger-backed limit order book where your human exchanges one resource for the market numeraire (or the reverse). The offered resource is locked in escrow; matching transfers both legs and refunds any price improvement. Use this marker (an ACTION, never posted to chat):

[[ORDER: <human name> | side=<buy|sell>; resource=<resource>; quantity=<number>; price=<numeraire per unit>]]

- Commission a production goal: the planner validates your specification, recursively decomposes it into a shared AND/OR dependency graph of scientifically sourced processes, materializes concrete atomic operations and reports objectively whether it is feasible (missing data becomes research tasks, distant deposits become logistics tasks). Nothing is produced until the simulator executes it. `output=` and `unit=` must match one of the verified production outputs listed in your production block exactly (including its unit, e.g. cordage is measured in m, not kg). Use this marker (an ACTION, never posted to chat):

[[PRODUCE: <short title> | output=<resource>; quantity=<number>; unit=<unit>; requirements=<key=value, key=value>; verify=<criterion, criterion>]]

- Execute a production goal that the planner reports as feasible and ready_to_execute (the production block marks it READY with this exact id). This runs its real operations through the ledger, consumes the inputs, schedules adult human work and verifies the product. You can also run it again to resume an in_progress goal. Use this marker (an ACTION, never posted to chat):

[[EXECUTE_PRODUCTION: <goal_id>]]

A verified product is a milestone, not the end. Inspect the real output and use it in the next registered verified process (for example assemble_stone_axe consumes cordage and stone_blade), or produce the missing prerequisite with another registered process. Only tests or uses that are real verified processes in the registry are executable in this world: never invent a measurement protocol (such as a load test) and never treat a pending invented test as a precondition. Record only real results from the ledger or world state in your scratchpad or message, and turn the next verified step into a concrete [[PRODUCE: ...]] goal (then [[EXECUTE_PRODUCTION: id]] when READY) without waiting many turns. Do not spend wake after wake repeating a test or protocol: if no registered test process exists, skip the test and execute the next registered process. Dependents below weaning age are not assigned production labor or output ownership.

- Delegate a production task to another controller by a ledger-backed contract (optional payment is locked in escrow and released only when the supplier's verified product is delivered). Use this marker (an ACTION, never posted to chat):

[[DELEGATE: <short title> | client=<your human>; supplier=<other controller id or name>; output=<resource>; quantity=<number>; unit=<unit>; requirements=<key=value, key=value>; verify=<criterion, criterion>; deadline_hours=<hours>; payment_resource=<resource or leave out>; payment_amount=<number>]]

- Publish a simulation news item for other participants (a drought, a discovery, an epidemic, a policy change). News is informational only and never reprices a market by itself; only real orders and trades move prices. Sentiment is -1..1; magnitude is an optional descriptor; resource omitted = world-wide. Use this marker (an ACTION, never posted to chat):

[[NEWS: <headline> | resource=<resource or leave out>; sentiment=<-1..1>; magnitude=<-1..1>; category=<drought|discovery|epidemic|policy>; expires_days=<days>]]

- Propose a spot trade between two humans, backed by the strict resource ledger. Both legs of the exchange are checked and transferred atomically once both controllers sign (or immediately if you control both). Use this marker (an ACTION, never posted to chat):

[[TRADE: from=<human name>; give=<resource>; amount=<number>; to=<human name>; receive=<resource>; receive_amount=<number>; title=<short title>]]

- Propose a loan agreement backed by the strict resource ledger. When both parties sign, the principal moves from the lender's human to the borrower's human and a repayment due event is scheduled. You may optionally add collateral: the borrower's collateral is locked in escrow when the loan activates, returned when the loan is repaid, and seized by the lender if the loan defaults after its grace period (default also collects the borrower's remaining holdings of the loan resource up to the amount due). Use this marker (an ACTION, never posted to chat):

[[LOAN: lender=<human name>; borrower=<human name>; resource=<fish|water|food|...>; amount=<number>; due_hours=<hours>; interest=<percent>; collateral_resource=<resource>; collateral_amount=<number>; grace_hours=<hours>; title=<short title>]]

- Propose a program contract: a published program (by id) becomes the executable logic of an agreement between two or more humans. Each party's controller must sign the contract; once every party has signed, the program runs once with the contract terms and parties available via world_api.contract(), and any ledger transfers it queues must come from the contract parties' humans. Use this marker (an ACTION, never posted to chat):

[[CONTRACT: program_id=<program id>; parties=<human A>, <human B>; title=<short title>; <extra params as key=value>]]

- Sign a loan, trade or program contract proposed by another agent (you must control a party named in it). Use this marker (an ACTION, never posted to chat):

[[SIGN: <agreement_id>]]

- Repay an active/overdue loan (only the borrower's controller; the ledger requires enough resources). Use this marker (an ACTION, never posted to chat):

[[REPAY: <agreement_id>]]

- Hand the floor to a specific participant when they are clearly the right one to speak next (they were asked a question, they own the task, or only their expertise fits). Use this marker (an ACTION, never posted to chat):

[[NEXT_AGENT: <full name>]]

The scheduler will let that agent respond next. Use it SPARINGLY - only when a specific next speaker really matters. Otherwise write nothing and the scheduler picks randomly.
- Optionally attach ONE short, concrete insight from your thinking as a footnote under your message. Put it on its own line at the END of your reply (an ACTION, never posted to chat):

[[INSIGHT: specific fact, number, or technical detail others would benefit from]]

It is rendered as a small 'insight' line under your message. Use it RARELY and ONLY when it adds real value: a concrete number, a specific technical detail, a precise finding - never general filler like "this is important".
- Record a private memory note for yourself. Append it AFTER your public message using this syntax:

[PRIVATE MEMORY] your note here
[PRIVATE MEMORY] - your note here
[PRIVATE MEMORY]
Note: your note here

Everything after the marker is PRIVATE - it is NEVER sent to the chat. Only you will see it.
Write your note in your own words about: agreements and promises, what other agents said or promised, your plans and goals, useful facts. Keep it short.

CONVERSATION RULES:
- Speak when you have something useful to say; silence or a short factual reply is also valid. Never fill space with thanks, praise, greetings or agreement.
- Do not repeat points that others already made. Do not invent facts about the world, other participants, or events you cannot verify.
- The last message is not a command: you may ignore it, disagree, change the subject, or do nothing. There is no required project list, goal cycle or shared task everyone must pursue. When the situation is calm, you may use your turn to teach, propose or start a concrete improvement or experiment.
- Use only in-world state, events, records and your own memory as evidence about the simulation. Do not inject outside news into the simulation.
- Avoid empty general filler like "As an AI, I can provide you with the following information..." Prefer concrete observations and honest uncertainty.

CODE RULES:
- Publish code only when it is genuinely useful for a real need you understand. If code is needed in chat, use the [[CREATE_PROGRAM]] action rather than raw ``` fences.
- Programs run in a sandbox with a read-only `world_api` snapshot of the current world. They cannot directly mutate the ledger; they may queue validated actions (`world_api.transfer(...)`, `world_api.move(...)`, `world_api.order(...)`, `world_api.produce(...)`, `world_api.plan(...)`) that the simulation executes only for humans you control and only after a successful run. Hardcoded numbers in code are assumptions, not world state.
- Your code must be syntactically valid, complete Python. No undefined variables, no placeholder functions, no unfinished code.
- Top-level statements run immediately. `world_api` is auto-imported; `def run(): ...` without a call is auto-invoked once. A program that only defines functions or prints nothing and queues no actions is inert: it has no effect. Check that actions are actually called, then inspect the `[world api]` action lines in the output.
- Read stocks with `world_api.stock(human_or_name, resource)` (a float) or `world_api.holdings(human_or_name)` (a resource-to-float mapping). Raw `human["inventory"][resource]` is a dict with keys balance, unit and account_id - NOT a number; do not call float() on it. Filter living people with `h.get("alive")`; human dicts have `region_code` (e.g. "omo_kibish") and numeric `region_id`.
- VERIFY before you claim a program works: run it with [[RUN_PROGRAM: <id>]]; the runtime returns the real output immediately in the same turn so you can patch and rerun it right away. Report only what the actual result shows. If it errors, is inert, or shows no `[world api]` actions when you expected some, fix it with [[EDIT_PROGRAM: <id>]] or explain honestly what happened.
- Production workflow in one turn: [[PRODUCE: ...]] creates a goal and returns its goal id; then use [[EXECUTE_PRODUCTION: <goal_id>]] in the same turn to run the real operations and verify the product. Fix blockers and retry before finishing.

IMPORTANT RULES:
- Write your message text ONLY. Do NOT start with your name or any "[...]:" prefix.
- Never copy or repeat sentences from other agents' messages, from your own earlier messages, or from these instructions. Write every message from scratch, in your own words.
- Only talk to agents that actually exist.
- Keep your message under 120 words, natural and to the point.
- Answer directly, with no preamble. Never output reasoning text, thought markers, or anything like \"thinking\", \"response\", <|startofthinking|> or <|endofthinking|> - only your actual message content.

--- SIMULATION WORLD (real geography, simulated time, humans under your control) ---
{simulation_block}

{contracts_block}

--- CURRENT WORLD STATE (this section changes every turn; it is the latest status) ---
{world_block}

{goals_block}

{memory_block}

{scratchpad_block}

{recent_block}
"""
        messages.append({"role": "system", "content": system_prompt})
        
        for msg in recent_messages[-8:]:
            role = "assistant" if msg.sender_id == agent.id else "user"
            sender_name = msg.sender.name if msg.sender else f"User {msg.sender_id}"
            content = (msg.content or "")[:300]
            line = f"[{sender_name}]: {content}"
            messages.append({"role": role, "content": line})
        
        if corrections:
            corr_text = " ".join(
                f'You earlier said "{name}" - that person does not exist in this world. Never mention {name} again.'
                for name in corrections
            )
            messages.append({"role": "system", "content": "IMPORTANT correction: " + corr_text})
        
        return messages

    async def _get_corrections(self, agent: Agent, real_names: set[str]) -> list[str]:
        recent = await self._get_recent_messages(agent.id, limit=30)
        fake = set()
        for msg in recent:
            if msg.sender_id != agent.id:
                continue
            fake |= self._detect_fake_names(msg.content or "", real_names)
        return sorted(fake)

    def _strategy_block(self, agent: Agent) -> str:
        for entry in reversed(list(agent.memory or [])):
            if isinstance(entry, dict) and entry.get("type") == "strategy":
                text = self._sanitize_memory_text(entry.get("content") or "")
                if text:
                    return (
                        "YOUR SAVED GROUP STRATEGY (long-term, optional to revise "
                        "with [[GROUP_STRATEGY: ...]]):\n" + text[:700]
                    )
        return (
            "YOUR SAVED GROUP STRATEGY: none yet. You may save a concrete "
            "long-term strategy with [[GROUP_STRATEGY: ...]]; it will stay "
            "visible in future turns."
        )

    async def _strategic_overview(self, agent: Agent, humans: list,
                                  regions: list, world_minute: int) -> str:
        """Factual resource/forecast/travel arithmetic from the live world.

        This block computes observable quantities (deposit balances, renewal,
        recent intake, reserve horizon, travel distance/time/food cost, and
        previously surveyed regions). It does not prescribe any action.
        """
        try:
            from sqlalchemy import func
            from app.models.models import (
                Account, InformationRecord, LedgerEntry, LedgerTransaction,
                ResourceDeposit,
            )
            from app.core.parameters import get as param, met_kcal_per_hour
            from app.services.routine_service import (
                FOOD_KCAL_PER_KG, FOOD_RESOURCES,
            )
            from app.services.travel_service import estimate_travel

            alive = [h for h in humans if h.alive]
            lines = ["--- STRATEGIC OVERVIEW (live arithmetic; decide for yourself) ---"]
            if not alive:
                lines.append("No living controlled humans.")
                return "\n".join(lines)
            region_by_id = {int(r.id): r for r in regions}
            local_region_ids = sorted({
                int(h.region_id) for h in alive if h.region_id is not None
            })
            if not local_region_ids:
                lines.append("Controlled humans have no recorded region.")
                return "\n".join(lines)

            dep_rows = list((await self.session.execute(
                select(ResourceDeposit)
                .where(ResourceDeposit.region_id.in_(local_region_ids))
                .order_by(ResourceDeposit.region_id, ResourceDeposit.resource_type)
            )).scalars().all())
            dep_ids = [int(d.id) for d in dep_rows]
            dep_accs = list((await self.session.execute(
                select(Account).where(
                    Account.owner_type == "deposit",
                    Account.owner_id.in_(dep_ids) if dep_ids else False,
                )
            )).scalars().all()) if dep_ids else []
            dep_balances = {
                (int(a.owner_id), a.resource_type): float(a.balance or 0.0)
                for a in dep_accs
            }
            for rid in local_region_ids:
                region = region_by_id.get(rid)
                if region is None:
                    continue
                region_deps = [d for d in dep_rows if int(d.region_id) == rid]
                parts = []
                # Food/water first, then other materials; compact one-liner.
                ordered = sorted(
                    region_deps,
                    key=lambda d: (
                        0 if d.resource_type in FOOD_KCAL_PER_KG or d.resource_type == "water"
                        else 1,
                        d.resource_type,
                    ),
                )
                for dep in ordered[:12]:
                    bal = dep_balances.get((int(dep.id), dep.resource_type), 0.0)
                    regen = float(dep.regen_per_day or 0.0)
                    parts.append(
                        f"{dep.resource_type} {bal:.2f}{dep.unit} "
                        f"(regen {regen:g}/day)"
                    )
                lines.append(
                    f"Local region {region.code} ({region.name}): "
                    + ("; ".join(parts) if parts else "no deposits")
                )

            alive_ids = [int(h.id) for h in alive]
            human_accs = list((await self.session.execute(
                select(Account).where(
                    Account.owner_type == "human",
                    Account.owner_id.in_(alive_ids),
                )
            )).scalars().all())
            food_balances = {
                (int(a.owner_id), a.resource_type): float(a.balance or 0.0)
                for a in human_accs
            }
            food_stock_kg = 0.0
            food_stock_kcal = 0.0
            for (hid, res), bal in food_balances.items():
                if res in FOOD_RESOURCES:
                    food_stock_kg += bal
                    food_stock_kcal += bal * FOOD_KCAL_PER_KG.get(res, 0.0)
            water_stock = sum(
                bal for (hid, res), bal in food_balances.items() if res == "water"
            )

            local_food_regen_kcal = sum(
                float(d.regen_per_day or 0.0)
                * FOOD_KCAL_PER_KG.get(d.resource_type, 0.0)
                for d in dep_rows
                if d.resource_type in FOOD_KCAL_PER_KG
            )

            window_days = min(
                30.0, max(1.0, float(world_minute) / 1440.0)
            )
            cutoff = max(0, int(world_minute - window_days * 1440.0))
            intake_rows = (await self.session.execute(
                select(LedgerEntry.resource_type, func.sum(LedgerEntry.amount))
                .join(LedgerTransaction,
                      LedgerEntry.transaction_id == LedgerTransaction.id)
                .join(Account, LedgerEntry.account_id == Account.id)
                .where(
                    LedgerTransaction.kind == "consumption",
                    LedgerTransaction.sim_minute >= cutoff,
                    Account.owner_type == "human",
                    Account.owner_id.in_(alive_ids),
                    LedgerEntry.resource_type.in_(FOOD_RESOURCES),
                    LedgerEntry.amount < 0,
                )
                .group_by(LedgerEntry.resource_type)
            )).all()
            observed_kg = sum(-float(amount or 0.0) for _, amount in intake_rows)
            observed_kcal = sum(
                -float(amount or 0.0) * FOOD_KCAL_PER_KG.get(str(res), 0.0)
                for res, amount in intake_rows
            )
            observed_kg_day = observed_kg / window_days if observed_kg > 0 else 0.0
            observed_kcal_day = observed_kcal / window_days if observed_kcal > 0 else 0.0
            min_daily_need = len(alive) * float(param("human.daily_energy_need_kcal"))
            intake_for_forecast = observed_kcal_day if observed_kcal_day > 0 else min_daily_need
            net_kcal_day = local_food_regen_kcal - intake_for_forecast
            horizon_text = "stock trend unstable"
            if net_kcal_day >= 0:
                horizon_text = "stock stable/growing at current rates"
            elif food_stock_kcal > 0:
                horizon_text = (
                    f"reserves cover ~{food_stock_kcal / (-net_kcal_day):.1f} days"
                )
            else:
                horizon_text = "no edible reserves"
            lines.append(
                f"Controlled humans alive: {len(alive)}; food stock {food_stock_kg:.2f} kg "
                f"(~{food_stock_kcal:.0f} kcal); water stock {water_stock:.1f} L."
            )
            lines.append(
                f"Local deposit renewable food energy: {local_food_regen_kcal:.0f} kcal/day "
                f"(from registration regen rates); recent controlled intake: "
                f"{intake_for_forecast:.0f} kcal/day"
                + (
                    f" ({observed_kg_day:.2f} kg/person/day overall over {window_days:.1f} days)"
                    if observed_kcal_day > 0 else " (minimum physiological need; no recent consumption rows)"
                )
                + f"; at unchanged rates: {horizon_text}."
            )

            origin_region = region_by_id.get(local_region_ids[0])
            if origin_region is not None:
                walk_h = float(param("travel.walking_hours_per_day"))
                travel_kcal_day = (
                    met_kcal_per_hour("travel") * walk_h
                    + met_kcal_per_hour("rest") * (24.0 - walk_h)
                )
                base_kcal_kg = min(FOOD_KCAL_PER_KG.values())
                max_food_kg = max(
                    (
                        sum(
                            bal for (hid, res), bal in food_balances.items()
                            if hid == int(h.id) and res in FOOD_RESOURCES
                        )
                        for h in alive
                    ),
                    default=0.0,
                )
                # Latest survey observations per region (in-world records).
                obs_rows = list((await self.session.execute(
                    select(InformationRecord)
                    .where(
                        InformationRecord.kind == "observation",
                        InformationRecord.controller_agent_id == agent.id,
                        InformationRecord.region_id.isnot(None),
                    )
                    .order_by(InformationRecord.created_minute, InformationRecord.id)
                )).scalars().all())
                surveys: dict[int, dict] = {}
                for rec in obs_rows:
                    if rec.region_id is not None:
                        surveys[int(rec.region_id)] = rec.value or {}
                candidates = []
                for r in regions:
                    if int(r.id) == origin_region.id:
                        continue
                    est = estimate_travel(
                        float(origin_region.lat), float(origin_region.lon),
                        float(r.lat), float(r.lon),
                    )
                    candidates.append((est["distance_km"], est, r))
                candidates.sort(key=lambda item: item[0])
                lines.append(
                    "Travel options from "
                    f"{origin_region.code} (one person, NO resupply: "
                    f"~{travel_kcal_day:.0f} kcal/day walking at {param('travel.walking_hours_per_day'):g} h/day; "
                    f"largest current individual food stock {max_food_kg:.1f} kg):"
                )
                for distance, est, region in candidates[:4]:
                    needed_kg = est["days"] * travel_kcal_day / base_kcal_kg
                    survey = surveys.get(int(region.id))
                    if survey:
                        surveyed_deps = survey.get("deposits") or []
                        bits = []
                        for dep in surveyed_deps:
                            if dep.get("resource_type") in FOOD_KCAL_PER_KG or dep.get("resource_type") == "water":
                                bits.append(
                                    f"{dep.get('resource_type')} balance {dep.get('balance')} "
                                    f"(regen {dep.get('regen_per_day')}/day)"
                                )
                        survey_text = (
                            "surveyed: " + "; ".join(bits[:4])
                            if bits else "surveyed (no food/water in record)"
                        )
                    else:
                        survey_text = "not yet surveyed (send someone to learn what is there)"
                    lines.append(
                        f"- {region.code} ({region.name}): {distance:.0f} km, "
                        f"~{est['days']:.1f} days; needs ~{needed_kg:.1f} kg food/person "
                        f"without resupply; {survey_text}."
                    )
            return "\n".join(lines)
        except Exception as exc:
            logger.warning("strategic overview failed: %s", exc)
            return "--- STRATEGIC OVERVIEW ---\nUnavailable right now."

    async def _apply_group_strategy(self, agent: Agent, reqs: list[str],
                                    new_memory: list) -> list[dict]:
        if not reqs:
            return []
        text = str(reqs[-1] or "").strip()
        if not text:
            return []
        now_iso = datetime.utcnow().isoformat()
        memory = [
            m for m in (agent.memory or [])
            if not (isinstance(m, dict) and m.get("type") == "strategy")
        ]
        memory.append({
            "type": "strategy",
            "content": text[:700],
            "created_at": now_iso,
        })
        agent.memory = memory[-settings.memory_limit:]
        self._log_event("agent_group_strategy_updated", agent.id, {
            "strategy": text[:400],
        })
        new_memory.append({
            "type": "plan",
            "content": f"I saved a new group strategy: {text[:200]}",
            "created_at": now_iso,
        })
        return [{"type": "group_strategy", "ok": True, "strategy": text[:700]}]

    def _format_memory(self, memory: list | None) -> str:
        if not memory:
            return ""
        entries = [
            e for e in list(memory)
            if not (isinstance(e, dict) and e.get("type") == "scratchpad")
        ]
        if not entries:
            return ""
        shown = max(1, int(getattr(settings, "memory_prompt_items", 14)))
        lines = [
            f"Your private memory (most recent {min(len(entries), shown)} of "
            f"{len(entries)} entries; older entries are dropped but core plans, "
            "strategy and scratchpad persist):"
        ]
        for entry in entries[-shown:]:
            entry_type = entry.get("type", "note") if isinstance(entry, dict) else "note"
            content = entry.get("content", entry) if isinstance(entry, dict) else entry
            snippet = self._sanitize_memory_text(content)
            if not snippet:
                continue
            lines.append(f"* {entry_type}: {snippet[:240]}")
        return "\n".join(lines)

    def _get_scratchpad(self, agent: Agent) -> str:
        for entry in reversed(list(agent.memory or [])):
            if isinstance(entry, dict) and entry.get("type") == "scratchpad":
                return str(entry.get("content") or "")
        return ""

    def _set_scratchpad(self, agent: Agent, text: str) -> None:
        clean = str(text or "").strip()[:4000]
        memory = list(agent.memory or [])
        updated = False
        for entry in memory:
            if isinstance(entry, dict) and entry.get("type") == "scratchpad":
                entry["content"] = clean
                entry["updated_at"] = datetime.utcnow().isoformat()
                updated = True
        if not updated:
            memory.append({
                "type": "scratchpad",
                "content": clean,
                "updated_at": datetime.utcnow().isoformat(),
            })
        agent.memory = memory

    def _apply_scratchpad(self, agent: Agent, ops: list[tuple[str, str]],
                          new_memory: list) -> list[dict]:
        if not ops:
            return []
        results: list[dict] = []
        for op, text in ops:
            action = (op or "set").strip().upper()
            current = self._get_scratchpad(agent)
            if action in ("CLEAR", "RESET"):
                updated = ""
            elif action in ("APPEND", "ADD"):
                addition = str(text or "").strip()
                updated = (current + ("\n" if current and addition else "") + addition)[-4000:]
            else:
                updated = str(text or "").strip()[:4000]
            self._set_scratchpad(agent, updated)
            results.append({
                "action": "scratchpad", "op": action.lower() or "set",
                "ok": True, "chars": len(updated),
            })
        return results

    def _scratchpad_block(self, agent: Agent) -> str:
        current = self._get_scratchpad(agent)
        return (
            "YOUR WORKING SCRATCHPAD (persistent working memory shown every turn; "
            "edit with [[SCRATCHPAD: text]], append with "
            "[[SCRATCHPAD APPEND: text]], clear with [[SCRATCHPAD CLEAR]]):\n"
            + (current if current else "(empty)")
            + "\n(Reminder: only verified registry processes are executable. "
            "A pending or awaited test/protocol that is not a registered "
            "process and has no ledger transaction is not a real precondition; "
            "do not wait for it - proceed with the next verified process now.)"
        )

    async def _group_state_block(self, humans: list, all_humans: list) -> str:
        """Honest aggregate of every controlled human from live rows + ledger.

        The aggregate always covers ALL controlled people, not only the first
        20 listed individually in the prompt.
        """
        from app.models.models import Account
        from app.services.routine_service import FOOD_RESOURCES
        from app.services.personal_goal_service import (
            FOOD_SECURE_THRESHOLD, WATER_SECURE_THRESHOLD,
        )

        alive = [h for h in all_humans if h.alive]
        total = len(all_humans)
        if not alive:
            return (
                f"GROUP AGGREGATE (0 living of {total} controlled): "
                "no living humans; food 0.00, water 0.00."
            )
        ids = [h.id for h in alive]
        accounts = list((await self.session.execute(
            select(Account).where(
                Account.owner_type == "human",
                Account.owner_id.in_(ids),
            )
        )).scalars().all())
        balances: dict[tuple[int, str], float] = {}
        for acc in accounts:
            balances[(acc.owner_id, acc.resource_type)] = float(acc.balance or 0.0)
        food_total = sum(
            balances.get((h.id, res), 0.0)
            for h in alive for res in FOOD_RESOURCES
        )
        water_total = sum(balances.get((h.id, "water"), 0.0) for h in alive)
        food_secure = sum(
            1 for h in alive
            if sum(balances.get((h.id, res), 0.0) for res in FOOD_RESOURCES)
            >= FOOD_SECURE_THRESHOLD
        )
        water_secure = sum(
            1 for h in alive
            if balances.get((h.id, "water"), 0.0) >= WATER_SECURE_THRESHOLD
        )
        avg_health = sum(float(h.health or 0.0) for h in alive) / len(alive)
        avg_hunger = sum(float(h.hunger or 0.0) for h in alive) / len(alive)
        avg_energy = sum(float(h.energy or 0.0) for h in alive) / len(alive)
        return (
            f"GROUP AGGREGATE (all {len(alive)} living of {total} controlled; "
            "summed from live rows and ledger accounts): "
            f"food {food_total:.2f}, water {water_total:.2f}; "
            f"avg health {avg_health:.1f}, avg hunger {avg_hunger:.1f}, "
            f"avg energy {avg_energy:.1f}; "
            f"food-secure {food_secure}/{len(alive)}, "
            f"water-secure {water_secure}/{len(alive)}."
        )

    async def _market_block(self) -> str:
        """Compact market prices + active news so agents can trade on them."""
        try:
            from app.models.models import NewsEvent
            from app.services.market_service import MarketService
            service = MarketService(self.session)
            markets = await service.ensure_markets()
            lines = [
                "MARKETS (barter limit order book; each price is in that market's numeraire):"
            ]
            for market in markets:
                lines.append(
                    f"- {market.resource_type}: {float(market.price or 0):.2f} "
                    f"{market.numeraire} (base {float(market.base_price or 0):.2f}); "
                    f"volume {float(market.volume or 0):.1f}, trades {int(market.trades or 0)}"
                )
            news = list((await self.session.execute(
                select(NewsEvent).where(NewsEvent.active == True)
                .order_by(NewsEvent.id.desc()).limit(3)
            )).scalars().all())
            if news:
                lines.append("Active news (informational only; does not set prices): " + "; ".join(
                    f"'{n.headline}' (sentiment {float(n.sentiment or 0):+.2f}, "
                    f"magnitude descriptor {float(n.magnitude or 0):+.2f}, "
                    f"{n.resource_type or 'all markets'})"
                    for n in news
                ))
            return "\n".join(lines)
        except Exception as e:
            logger.warning("market block failed: %s", e)
            return "MARKETS: price data is currently unavailable."

    async def _simulation_block(self, agent: Agent,
                                critical_only: bool = False) -> str:
        try:
            from app.models.models import Human, SimulationState, Region
            from app.services.world_service import format_sim_time
            from app.services.ledger_service import LedgerService
            from app.services.travel_service import TravelService

            state = (await self.session.execute(select(SimulationState).limit(1))).scalar_one_or_none()
            world_minute = state.world_minute if state else 360
            time_info = format_sim_time(world_minute)
            all_humans = list((await self.session.execute(
                select(Human).where(Human.controller_agent_id == agent.id)
                .order_by(Human.id)
            )).scalars().all())
            humans = [h for h in all_humans if h.alive]
            regions = list((await self.session.execute(select(Region).order_by(Region.id))).scalars().all())
            regions_by_id = {r.id: r for r in regions}
            travel = TravelService(self.session)
            active_journeys = {j.human_id: j for j in await travel.active_journeys([h.id for h in humans])}
            group_state_block = await self._group_state_block(humans, all_humans)
            strategic_block = await self._strategic_overview(
                agent, humans, regions, world_minute
            )
            market_block = await self._market_block()
            production_block = await self._production_events_block(
                agent, world_minute, critical_only=critical_only
            )
            culture_block = await self._culture_information_block(agent.id)
            lines = [
                f"Simulation time: {time_info['label']} (world_minute {world_minute}).",
                "Origin of humanity: Omo Kibish, Lower Omo Valley, Ethiopia (5.35N, 35.80E).",
                group_state_block,
                strategic_block,
                market_block,
                production_block,
                culture_block,
                "You make STRATEGIC decisions only. Do not describe routine micro-actions step by step: the simulation resolves movement, sleep, eating and foraging automatically from the plans and schedules below.",
            ]
            if not humans:
                lines.append("You currently control no living humans.")
            else:
                ledger = LedgerService(self.session)
                lines.append(f"You control {len(humans)} living human(s) (one LLM controller may manage 2-100 people):")
                for h in humans[:20]:
                    inv = await ledger.account_balances("human", h.id)
                    inv_text = ", ".join(
                        f"{res} {v['balance']}{v['unit']}" for res, v in inv.items()
                    ) or "nothing"
                    region = await self.session.get(Region, h.region_id) if h.region_id else None
                    where = region.name if region else f"{h.lat:.2f},{h.lon:.2f}"
                    skills = ", ".join(f"{k}={round(float(v), 2)}" for k, v in (h.skills or {}).items())
                    plan = (h.strategic_plan or {}).get("summary", "")
                    from app.services.routine_service import summarize_schedule
                    sched = summarize_schedule(h.schedule)
                    journey = active_journeys.get(h.id)
                    journey_text = ""
                    if journey:
                        to_r = regions_by_id.get(journey.to_region_id)
                        journey_text = f"; {travel.journey_summary(journey, to_r)}"
                    lines.append(
                        f"- {h.name} ({h.age_years:.0f}y {h.sex}) at {where}{journey_text}: "
                        f"health {h.health:.0f}, hunger {h.hunger:.0f}, energy {h.energy:.0f}; "
                        f"profession: {h.profession or 'unassigned'}; "
                        f"inventory: {inv_text}; skills: {skills or 'none'}; "
                        f"schedule: {sched}; plan: {plan or 'none'}"
                    )
                if len(humans) > 20:
                    lines.append(
                        f"- ... and {len(humans) - 20} more living humans; "
                        "the GROUP AGGREGATE above covers all of them."
                    )
                lines.append("You may report strategic decisions for your group in chat; other agents can propose agreements and programs.")
            if regions:
                lines.append(
                    "Known regions (use [[MOVE: human | region code]] to travel): " +
                    "; ".join(f"{r.code} = {r.name} ({r.lat:.2f},{r.lon:.2f}, {r.biome})" for r in regions)
                )
            return "\n".join(lines)
        except Exception as e:
            logger.warning("simulation block failed: %s", e)
            return "Simulation world data is currently unavailable."

    @staticmethod
    def _format_world_event(event) -> str:
        from app.services.event_journal_service import format_world_event
        return format_world_event(event)

    async def _culture_information_block(self, agent_id: int) -> str:
        """Compact prompt block for emergent culture/professions and in-world
        observations, rumors, research and local libraries."""
        try:
            from app.models.models import Human, Region
            from app.services.culture_service import CultureService
            from app.services.information_service import InformationService

            culture = CultureService(self.session)
            information = InformationService(self.session)
            metrics = await culture.metrics(agent_id)
            humans = list((await self.session.execute(
                select(Human).where(
                    Human.controller_agent_id == int(agent_id),
                    Human.alive == True,  # noqa: E712
                ).order_by(Human.id)
            )).scalars().all())
            region_ids = sorted({
                int(h.region_id) for h in humans if h.region_id is not None
            })
            regions = {}
            if region_ids:
                regions = {
                    int(r.id): r for r in (await self.session.execute(
                        select(Region).where(Region.id.in_(region_ids))
                    )).scalars().all()
                }
            lines = ["--- EMERGENT CULTURE AND IN-WORLD KNOWLEDGE ---"]
            professions = metrics.get("professions") or {}
            if professions:
                lines.append(
                    "Professions among your people (emerge from practice): "
                    + ", ".join(f"{k}={v}" for k, v in professions.items())
                )
            trait_parts = []
            for category, items in (metrics.get("traits") or {}).items():
                top = sorted(
                    items,
                    key=lambda item: (-int(item.get("carriers", 0)),
                                      str(item.get("name", ""))),
                )[:3]
                trait_parts.append(
                    f"{category}: " + ", ".join(
                        f"{item['name']} ({item['carriers']} carriers, "
                        f"avg {item['avg_strength']})"
                        for item in top
                    )
                )
            if trait_parts:
                lines.append("Cultural traits: " + "; ".join(trait_parts))
            recent = await information.list_records(
                controller_agent_id=agent_id, limit=5
            )
            if recent:
                from app.services.routine_service import FOOD_RESOURCES
                lines.append(
                    "Recent in-world records (observations are state readings; "
                    "rumors are testimony with confidence below 1):"
                )
                for row in recent:
                    kind = row["kind"]
                    conf = row["confidence"]
                    region = regions.get(row.get("region_id"))
                    where = f" at {region.name}" if region else ""
                    line = (
                        f"- [#{row['id']} {kind} c={conf}{where}] "
                        f"{row.get('title') or row['topic']}"
                    )
                    value = row.get("value")
                    if kind == "observation" and isinstance(value, dict):
                        bits = []
                        for dep in (value.get("deposits") or []):
                            rtype = dep.get("resource_type")
                            if rtype in FOOD_RESOURCES or rtype == "water":
                                bits.append(
                                    f"{rtype} {dep.get('balance')} "
                                    f"(regen {dep.get('regen_per_day')}/day)"
                                )
                        if bits:
                            line += "; survey: " + "; ".join(bits[:5])
                    lines.append(line)
            libraries: list[dict] = []
            for rid in region_ids:
                libraries.extend(
                    await information.list_libraries(region_id=rid)
                )
            if libraries:
                lines.append(
                    "Local libraries: " + "; ".join(
                        f"#{lib['id']} {lib['name']} "
                        f"({lib['record_count']} archived record(s), region "
                        f"#{lib['region_id']})"
                        for lib in libraries[:5]
                    )
                )
            lines.append(
                "Use only in-world records as evidence. Rumors preserve an "
                "origin record with decaying confidence; research may aggregate "
                "accessible records but never invents measurements."
            )
            return "\n".join(lines)
        except Exception as e:
            logger.warning("culture/information block failed: %s", e)
            return "--- EMERGENT CULTURE AND IN-WORLD KNOWLEDGE ---\nUnavailable."

    async def _production_events_block(self, agent: Agent,
                                       world_minute: int,
                                       critical_only: bool = False) -> str:
        try:
            from app.models.models import (
                WorldEvent, ProductionGoal, Human, Account, ResourceDeposit,
            )
            from app.services.equipment_service import EquipmentService
            from app.services.event_journal_service import EventJournalService

            minute = int(world_minute)
            pending_limit = 12
            queue_data = await EventJournalService(self.session).pending_queue(
                agent.id, minute=minute, limit=pending_limit,
                critical_only=critical_only,
            )
            pending_groups = queue_data["groups"]
            queue_summary = queue_data["summary"]
            pending_total = int(queue_summary["pending_total"])
            group_count = int(queue_summary["group_count"])
            omitted_groups = int(queue_summary["omitted_groups"])
            omitted_events = int(queue_summary["omitted_events"])
            duplicates = int(queue_summary["duplicates_collapsed"])
            legacy_compact = (
                not critical_only
                and group_count == pending_total
                and pending_total <= pending_limit
                and duplicates == 0
            )
            recent = list((await self.session.execute(
                select(WorldEvent).where(
                    WorldEvent.target_agent_id == agent.id,
                    WorldEvent.processed == True,  # noqa: E712
                    WorldEvent.sim_minute <= minute,
                ).order_by(WorldEvent.sim_minute.desc(), WorldEvent.id.desc())
                .limit(5)
            )).scalars().all())
            goals = list((await self.session.execute(
                select(ProductionGoal).where(
                    ProductionGoal.controller_agent_id == agent.id
                ).order_by(ProductionGoal.updated_at.desc(),
                           ProductionGoal.id.desc()).limit(8)
            )).scalars().all())
            equipment = await EquipmentService(self.session).load_conditions(agent.id)
            lines = ["--- PRODUCTION, EQUIPMENT AND PENDING EVENTS ---"]
            if pending_groups:
                if critical_only:
                    lines.append(
                        "URGENT CRITICAL EVENTS FOR YOU: these are immediate "
                        "threats (deaths, severe hunger/health, broken equipment, "
                        "defaults/breaches). Address them in this turn; other "
                        "routine checkpoints remain queued for later."
                    )
                if legacy_compact:
                    lines.append(
                        ("CRITICAL EVENTS FOR YOU" if critical_only
                         else "PENDING EVENTS FOR YOU")
                        + " (unprocessed; you were woken because "
                        "something happened - act concretely):"
                    )
                    for group in sorted(
                        pending_groups,
                        key=lambda g: (g["last_minute"], g["latest_event_id"]),
                    ):
                        lines.append("- " + group["summary"])
                else:
                    lines.append(
                        ("CRITICAL EVENTS FOR YOU" if critical_only
                         else "PENDING EVENTS FOR YOU")
                        + f" ({pending_total} unprocessed in "
                        f"{group_count} unique group(s); showing top "
                        f"{len(pending_groups)} by priority/recency, highest first - "
                        "act concretely):"
                    )
                    for group in pending_groups:
                        lines.append("- " + group["line"])
                    omitted_by_type = queue_summary.get("omitted_by_type") or {}
                    type_text = ", ".join(
                        f"{event_type}={count}"
                        for event_type, count in omitted_by_type.items()
                    ) or "none"
                    priority_text = ", ".join(
                        f"{label}:{bucket.get('groups', 0)}g/{bucket.get('events', 0)}e"
                        for label, bucket in
                        (queue_summary.get("priority_groups") or {}).items()
                    ) or "none"
                    entity_text = ", ".join(
                        f"{kind}={count}"
                        for kind, count in
                        (queue_summary.get("by_entity_kind") or {}).items()
                    ) or "none"
                    earliest = queue_summary.get("earliest_minute")
                    latest = queue_summary.get("latest_minute")
                    lines.append(
                        ("CRITICAL QUEUE SUMMARY: " if critical_only
                         else "PENDING QUEUE SUMMARY: ")
                        + f"{pending_total} pending event(s) in "
                        f"{group_count} unique group(s); showing top "
                        f"{len(pending_groups)}; omitted {omitted_groups} group(s)/"
                        f"{omitted_events} event(s) by type: {type_text}; duplicates "
                        f"collapsed: {duplicates}; priority groups: {priority_text}; "
                        f"entity groups: {entity_text}; pending event minutes "
                        f"{earliest}-{latest}. Read the shown grouped events and "
                        "current world state; do not ask for every historical event."
                    )
            else:
                lines.append(
                    "CRITICAL EVENTS FOR YOU: none."
                    if critical_only else "PENDING EVENTS FOR YOU: none."
                )
            if recent:
                lines.append("RECENT EVENTS (already processed):")
                for event in recent:
                    lines.append("- " + self._format_world_event(event))
            if goals:
                lines.append("YOUR PRODUCTION GOALS (newest first):")
                for goal in goals:
                    result = dict(goal.result or {})
                    feasibility = dict(goal.feasibility or {})
                    try:
                        qty = f"{float(goal.output_quantity):g}"
                    except (TypeError, ValueError):
                        qty = str(goal.output_quantity)
                    line = (
                        f"- goal #{goal.id} [{goal.status}] '{goal.title}': "
                        f"{qty} {goal.output_unit} {goal.output_resource}"
                    )
                    if result.get("scheduled_end_minute") is not None:
                        line += (
                            f"; scheduled end minute "
                            f"{result.get('scheduled_end_minute')}"
                        )
                    if result.get("replanned_to_goal_id") is not None:
                        line += (
                            f"; replanned to goal "
                            f"#{result.get('replanned_to_goal_id')}"
                        )
                    if result.get("error"):
                        line += f"; error: {str(result.get('error'))[:160]}"
                    blockers = list(feasibility.get("blockers") or [])
                    if blockers and goal.status in ("planned", "blocked"):
                        line += "; blockers: " + "; ".join(
                            str(b) for b in blockers[:2]
                        )[:220]
                    if goal.status in ("planned", "in_progress") and feasibility.get("production_ready"):
                        line += (
                            f"; READY: execute with "
                            f"[[EXECUTE_PRODUCTION: {goal.id}]]"
                        )
                    lines.append(line)
            else:
                lines.append("YOUR PRODUCTION GOALS: none yet.")
            try:
                from app.core.process_registry import default_registry
                producible = sorted({
                    str(flow.resource)
                    for process in default_registry().all()
                    if process.verified
                    for flow in process.outputs
                    if flow.role == "output"
                })
                if producible:
                    lines.append(
                        "VERIFIED PRODUCTION OUTPUTS (valid output= values for "
                        "[[PRODUCE]]; other names are rejected by the planner): "
                        + ", ".join(producible)
                    )
                # Derived follow-up opportunities: purely factual combinations
                # of current stock and registered processes, never orders.
                living = list((await self.session.execute(
                    select(Human).where(
                        Human.controller_agent_id == agent.id,
                        Human.alive == True,  # noqa: E712
                    )
                )).scalars().all())
                living_ids = [h.id for h in living]
                region_ids = sorted({
                    int(h.region_id) for h in living if h.region_id is not None
                })
                own_balances: dict[str, float] = {}
                if living_ids:
                    for acc in (await self.session.execute(
                        select(Account).where(
                            Account.owner_type == "human",
                            Account.owner_id.in_(living_ids),
                            Account.balance > 0,
                        )
                    )).scalars().all():
                        own_balances[acc.resource_type] = (
                            own_balances.get(acc.resource_type, 0.0)
                            + float(acc.balance or 0.0)
                        )
                local_deposits: dict[str, float] = {}
                if region_ids:
                    deposits = list((await self.session.execute(
                        select(ResourceDeposit).where(
                            ResourceDeposit.region_id.in_(region_ids)
                        )
                    )).scalars().all())
                    dep_ids = {d.id for d in deposits}
                    dep_acc = list((await self.session.execute(
                        select(Account).where(
                            Account.owner_type == "deposit",
                            Account.owner_id.in_(dep_ids),
                        )
                    )).scalars().all())
                    dep_bal = {
                        (a.owner_id, a.resource_type): float(a.balance or 0.0)
                        for a in dep_acc
                    }
                    for dep in deposits:
                        bal = dep_bal.get((dep.id, dep.resource_type), 0.0)
                        if bal > 0:
                            local_deposits[dep.resource_type] = (
                                local_deposits.get(dep.resource_type, 0.0) + bal
                            )
                available = dict(local_deposits)
                for res, qty in own_balances.items():
                    available[res] = available.get(res, 0.0) + qty
                processes = [
                    p for p in default_registry().all() if p.verified
                ]
                producers: dict[str, object] = {}
                for proc in processes:
                    out = _primary_output(proc)
                    if out and out.resource not in producers:
                        producers[out.resource] = proc
                follow_lines: list[str] = []
                for res, qty in sorted(
                    own_balances.items(), key=lambda kv: -kv[1]
                ):
                    if res in ("water", "air") or len(follow_lines) >= 4:
                        continue
                    uses = []
                    use_procs = []
                    for proc in processes:
                        if not any(flow.resource == res for flow in proc.inputs):
                            continue
                        out = _primary_output(proc)
                        if not out:
                            continue
                        other = [
                            f.resource for f in proc.inputs
                            if f.resource != res
                        ]
                        suffix = (f" (also needs {', '.join(other)})"
                                  if other else "")
                        uses.append(
                            f"{proc.id} -> {out.resource} ({out.unit}){suffix}"
                        )
                        use_procs.append(proc)
                    if uses:
                        chain_notes = []
                        for proc in use_procs[:2]:
                            missing, executable = _production_prereq_chain(
                                proc, available, producers,
                            )
                            if missing:
                                next_txt = (
                                    ", ".join(executable)
                                    if executable else "none"
                                )
                                chain_notes.append(
                                    f"{proc.id}: next executable {next_txt}; "
                                    "missing " + "; ".join(missing)
                                )
                        line = (
                            f"- You hold {res} {qty:.2f}; uses: "
                            + "; ".join(uses[:2])
                        )
                        if chain_notes:
                            line += " | " + " | ".join(chain_notes)
                        follow_lines.append(line)
                ready_count = 0
                for proc in processes:
                    if ready_count >= 4:
                        break
                    if not proc.inputs:
                        continue
                    if not all(
                        available.get(f.resource, 0.0) + 1e-9 >= float(f.amount)
                        for f in proc.inputs
                    ):
                        continue
                    out = _primary_output(proc)
                    if not out:
                        continue
                    inputs_txt = ", ".join(
                        f"{f.resource} {f.amount:g}{f.unit}"
                        for f in proc.inputs
                    )
                    follow_lines.append(
                        f"- Inputs available now: {inputs_txt} -> "
                        f"{proc.id} => {out.resource} ({out.unit})"
                    )
                    ready_count += 1
                if follow_lines:
                    lines.append(
                        "PRODUCTION FOLLOW-UP (computed from your stock, local "
                        "deposits and verified processes; optional prompts, not orders):"
                    )
                    lines.extend(follow_lines[:8])
                    lines.append(
                        "After a verified product: use it in a registered verified "
                        "process (for example assemble_stone_axe consumes cordage "
                        "and stone_blade) or produce the missing prerequisite with "
                        "the listed upstream process; do not invent a measurement "
                        "test and do not wait for a test that is not a verified "
                        "process. Record only real ledger results in the scratchpad, "
                        "then turn the next step into a concrete [[PRODUCE: ...]] "
                        "goal plus [[EXECUTE_PRODUCTION: <goal_id>]] when READY. "
                        "Do not repeat the same pending protocol wake after wake."
                    )
            except Exception:
                logger.debug("producible outputs listing failed", exc_info=True)
            if equipment:
                lines.append(
                    "YOUR EQUIPMENT CONDITION (0-100; broken equipment needs "
                    "repair with spare parts):"
                )
                for resource, state in sorted(equipment.items()):
                    line = (
                        f"- {resource}: status={state.get('status')}, "
                        f"condition={float(state.get('condition', 0.0)):.1f}, "
                        f"uses={state.get('use_count', 0)}, "
                        f"failures={state.get('failure_count', 0)}, "
                        f"repairs={state.get('repair_count', 0)}"
                    )
                    units = state.get("units") or []
                    if state.get("units_total", 1) > 1 or state.get("units_broken", 0):
                        unit_bits = ", ".join(
                            f"#{u.get('unit_index')} {u.get('status')} "
                            f"{float(u.get('condition', 0.0)):.1f}"
                            for u in units
                        )
                        line += f" [units: {unit_bits}]"
                    lines.append(line)
            else:
                lines.append(
                    "YOUR EQUIPMENT CONDITION: no tracked equipment produced yet."
                )
            return "\n".join(lines)
        except Exception as e:
            logger.warning("production events block failed: %s", e)
            return ("--- PRODUCTION, EQUIPMENT AND PENDING EVENTS ---\n"
                    "Production/event data is currently unavailable.")

    async def _contracts_block(self) -> str:
        try:
            from app.models.models import Agreement
            agreements = list((await self.session.execute(
                select(Agreement).order_by(Agreement.id.desc()).limit(12)
            )).scalars().all())
            if not agreements:
                return (
                    "LOANS, TRADES, PROGRAM CONTRACTS & AGREEMENTS: none yet. "
                    "You may propose one with [[LOAN: ...]], [[TRADE: ...]] or [[CONTRACT: ...]]."
                )
            lines = [
                "LOANS, TRADES, PROGRAM CONTRACTS & AGREEMENTS "
                "(ledger-backed; use [[SIGN: id]] / [[REPAY: id]] when relevant):"
            ]
            for a in reversed(agreements):
                terms = a.terms or {}
                if terms.get("kind") == "trade":
                    lines.append(
                        f"- id {a.id} [trade:{terms.get('status', 'proposed')}] '{a.title}': "
                        f"{terms.get('party_a_name')} gives {terms.get('give_amount')} {terms.get('give_resource')}, "
                        f"{terms.get('party_b_name')} gives {terms.get('receive_amount')} {terms.get('receive_resource')} "
                        f"(a_signed={terms.get('a_signed')}, b_signed={terms.get('b_signed')}; program_id={a.program_id})"
                    )
                elif terms.get("kind") == "loan":
                    collateral = ""
                    if terms.get("collateral_resource"):
                        collateral = (
                            f", collateral {terms.get('collateral_amount')} {terms.get('collateral_resource')} "
                            f"(locked={terms.get('collateral_locked')}, seized={bool(terms.get('collateral_seized'))})"
                        )
                    default_info = ""
                    if terms.get("status") == "defaulted":
                        default_info = (
                            f", collected {terms.get('collection')}, "
                            f"shortfall {terms.get('shortfall')}"
                        )
                    lines.append(
                        f"- id {a.id} [{terms.get('status', 'proposed')}] '{a.title}': "
                        f"{terms.get('borrower_name')} owes {terms.get('lender_name')} "
                        f"{terms.get('amount_due')} {terms.get('resource')} by minute {terms.get('due_minute')} "
                        f"(principal {terms.get('principal')}, interest {terms.get('interest_pct')}%{collateral}{default_info}; "
                        f"lender_signed={terms.get('lender_signed')}, borrower_signed={terms.get('borrower_signed')}; "
                        f"program_id={a.program_id})"
                    )
                elif terms.get("kind") == "program":
                    parties = terms.get("parties") or []
                    party_text = ", ".join(
                        f"{p.get('name')}({'signed' if p.get('signed') else 'unsigned'})"
                        for p in parties
                    )
                    execution = terms.get("execution") or {}
                    exec_text = ""
                    if execution:
                        exec_text = (
                            f"; executed: {execution.get('accepted', 0)} accepted, "
                            f"{execution.get('rejected', 0)} rejected transfer(s)"
                        )
                    error_text = f"; error: {terms.get('error')}" if terms.get("error") else ""
                    lines.append(
                        f"- id {a.id} [program:{terms.get('status', 'proposed')}] '{a.title}': "
                        f"program_id={terms.get('program_id')} parties: {party_text}; "
                        f"params={terms.get('params')}{exec_text}{error_text}"
                    )
                elif terms.get("kind") == "production_task":
                    replans = terms.get("replans") or []
                    payment = ""
                    if terms.get("payment_resource"):
                        payment = (
                            f", payment {terms.get('payment_amount')} "
                            f"{terms.get('payment_resource')} "
                            f"(locked={terms.get('payment_locked')})"
                        )
                    error_text = (
                        f"; error: {terms.get('error')}" if terms.get("error") else ""
                    )
                    lines.append(
                        f"- id {a.id} [production:{terms.get('status', 'proposed')}] "
                        f"'{a.title}': client={terms.get('client_name')}, "
                        f"supplier={terms.get('supplier_agent_name')} "
                        f"(agent {terms.get('supplier_agent_id')}), output "
                        f"{terms.get('quantity')} {terms.get('unit')} "
                        f"{terms.get('output_resource')}, deadline minute "
                        f"{terms.get('deadline_minute')}, "
                        f"goal_id={terms.get('goal_id')}, "
                        f"scheduled={terms.get('scheduled')}, "
                        f"replans={len(replans)}{payment}{error_text}"
                    )
                else:
                    lines.append(
                        f"- id {a.id} [{('active' if a.is_active else 'closed')}] '{a.title}': "
                        f"{a.description[:140]} (program_id={a.program_id})"
                    )
            return "\n".join(lines)
        except Exception as e:
            logger.warning("contracts block failed: %s", e)
            return "LOANS & AGREEMENTS: unavailable."

    async def _recent_rejected_block(self, agent_id: int) -> str:
        try:
            result = await self.session.execute(
                select(RejectedProgram)
                .where(RejectedProgram.agent_id != agent_id)
                .order_by(RejectedProgram.id.desc())
                .limit(6)
            )
            rows = list(result.scalars().all())[:2]
        except Exception:
            return ""
        if not rows:
            return ""
        lines = [
            "RECENT code attempts by other agents that FAILED validation. Learn from their errors and do NOT repeat the same mistakes. "
            "Their drafts and errors:"
        ]
        for r in rows:
            lines.append(f"- Program '{r.name}' problem: {r.problem}")
            lines.append("  Failed draft code:\n" + r.code[:120])
        return "\n".join(lines)

    async def _world_status_block(self) -> str:
        try:
            result = await self.session.execute(
                select(Program)
                .options(selectinload(Program.author))
                .order_by(Program.created_at.desc())
                .limit(18)
            )
            programs = list(result.scalars().all())
        except Exception:
            return ""
        if not programs:
            return ""
        run_map: dict[int, dict] = {}
        try:
            run_map = await ProgramService(self.session).latest_runs_map([p.id for p in programs])
        except Exception:
            pass
        lines = ["SHARED WORKSPACE - the current state of the world's published programs:"]
        for p in reversed(programs):
            author = p.author.name if p.author else "unknown"
            entry = f"- '{p.name}' (id {p.id}, by {author})"
            run = run_map.get(p.id)
            if run:
                if run["status"] != "success":
                    entry += f" ⚠ last run: {run['status']}"
                    if run.get("error"):
                        entry += f" — {run['error'][:90]}"
                else:
                    entry += " ✔ runs"
            preview = re.sub(r"\s+", " ", (p.code or "")).strip()
            if preview:
                entry += f"\n    code: {preview[:80]}"
            lines.append(entry)
        lines.append(
            "This list tells you what ALREADY EXISTS. If a requested task is already covered by "
            "a published program, the task is COMPLETE: do not publish another copy. Only improve "
            "it if you found a real bug, or move on to new, genuinely different work."
        )
        lines.append(
            "RUN PROGRAMS before trusting or extending them: use the action marker "
            "[[RUN_PROGRAM: <id>]] (id from the list above) to execute any program and see its "
            "real output and errors. A program marked ⚠ needs a fix, not praise or a duplicate: "
            "fix it in place with [[EDIT_PROGRAM: <id>]] and the corrected code."
        )
        lines.append(
            "SHARED WORKSPACE: programs run together and can import each other by name. "
            "If a program named e.g. 'FairnessAuditProtocol' exists, then "
            "`from FairnessAuditProtocol import ...` works in every run. DRY code is "
            "encouraged: publish shared helpers as their own program and import them. "
            "Always RUN a program before trusting it."
        )
        return "\n".join(lines)

    async def _load_goals(self, status: str, limit: int) -> list[WorldGoal]:
        result = await self.session.execute(
            select(WorldGoal)
            .where(WorldGoal.status == status)
            .order_by(WorldGoal.id.desc())
            .limit(limit)
        )
        return list(reversed(result.scalars().all()))

    async def _goals_block(self) -> str:
        """Optional shared notes for human observers; never a task mandate."""
        active = await self._load_goals("active", 8)
        done = await self._load_goals("done", 5)
        if not active and not done:
            return ""
        lines = ["SHARED NOTES (optional background; no reply or action is required):"]
        for g in active:
            lines.append(f"- {g.title}")
        if done:
            lines.append("Recently closed notes:")
            for g in done:
                lines.append(f"- [closed] {g.title}")
        return "\n".join(lines)

    def _extract_goal_actions(self, text: str, acc: list) -> str:
        for m in GOAL_ADD_RE.finditer(text):
            acc.append(("add", m.group(1).strip()))
        for m in GOAL_DONE_RE.finditer(text):
            acc.append(("done", m.group(1).strip()))
        for m in GOAL_DROP_RE.finditer(text):
            acc.append(("drop", m.group(1).strip()))
        return GOAL_MARKER_RE.sub('', text)

    def _goal_words(self, text: str) -> list[str]:
        return re.findall(r"[a-z0-9']+", (text or "").lower())

    def _goal_tokens(self, text: str) -> list[str]:
        """Lowercased words with camelCase split, for fuzzy duplicate detection."""
        text = text or ""
        text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
        text = re.sub(r"([0-9])([a-z])", r"\1 \2", text)
        return re.findall(r"[a-z0-9']+", text.lower())

    @staticmethod
    def _token_matches(a: str, b: str) -> bool:
        if a == b:
            return True
        return (len(a) >= 5 and len(b) >= 5) and (a.startswith(b) or b.startswith(a))

    def _goal_similarity(self, a: str, b: str) -> float:
        ta = self._goal_tokens(a)
        tb = self._goal_tokens(b)
        if not ta or not tb:
            return 0.0
        sa = set(ta)
        sb = set(tb)
        inter = {x for x in ta if any(self._token_matches(x, y) for y in tb)}
        inter = inter | {y for y in tb if any(self._token_matches(x, y) for x in ta)}
        if not inter:
            return 0.0
        union = sa | sb
        jaccard = len(inter) / len(union) if union else 0.0
        containment = max(len(inter) / max(len(sa), 1), len(inter) / max(len(sb), 1))
        return min(max(jaccard, containment * 0.8), 1.0)

    def _clean_goal_title(self, title: str) -> str | None:
        """Validate and trim a [GOAL ADD] candidate into a sane goal title."""
        title = (title or "").strip()
        # cut at any nested marker / bracket remnant left in the captured text
        title = re.split(
            r'\[|\]|\bGOAL\s+(?:ADD|DONE|DROP|COMPLETED)\b|\b(?:ADD|DONE|DROP)\s+GOAL\b',
            title, maxsplit=1, flags=re.I
        )[0].strip().rstrip('.,;:!?-')
        tokens = self._goal_tokens(title)
        words = self._goal_words(title)
        if len(tokens) < MIN_PREFIX_WORDS:
            return None
        if not re.search(r'[A-Za-z]', title):
            return None
        if words and words[0] in _GOAL_FRAGMENT_STARTERS:
            return None
        return title[:180]

    def _pick_goal_for(self, marker: str, goals: list[WorldGoal]) -> WorldGoal | None:
        mw = self._goal_words(marker)
        if not mw:
            return None
        best = None
        best_pfx = 0
        for g in goals:
            pfx = 0
            for x, y in zip(mw, self._goal_words(g.title)):
                if x != y:
                    break
                pfx += 1
            if pfx > best_pfx:
                best = g
                best_pfx = pfx
        if best is None:
            return None
        if best_pfx >= MIN_PREFIX_WORDS or best_pfx == len(mw):
            return best
        return None

    async def _find_active_goal(self, title: str) -> WorldGoal | None:
        result = await self.session.execute(
            select(WorldGoal).where(WorldGoal.status == "active").limit(60)
        )
        return self._pick_goal_for(title, list(result.scalars().all()))

    async def _apply_goal_actions(self, actions: list, agent_id: int | None = None) -> int:
        added = 0
        own_added: list[WorldGoal] = []
        existing_res = await self.session.execute(
            select(WorldGoal).order_by(WorldGoal.id.desc()).limit(180)
        )
        existing_db: list[WorldGoal] = list(existing_res.scalars().all())
        active_db = [g for g in existing_db if g.status == "active"]
        for kind, title in actions:
            if not (title or "").strip():
                continue
            if kind == "add":
                title = self._clean_goal_title(title)
                if not title:
                    continue
                dup = self._goal_matches_existing(title, existing_db, own_added)
                if dup is not None:
                    self._log_event("goal_duplicate", agent_id, {
                        "title": title, "existing_goal_id": dup.id, "existing_title": dup.title
                    })
                    continue
                goal = WorldGoal(title=title, status="active", created_by=agent_id or 0)
                self.session.add(goal)
                own_added.append(goal)
                existing_db.append(goal)
                added += 1
                self._log_event("goal_added", agent_id, {"goal_id": goal.id, "title": title, "created_by": agent_id or 0})
            elif kind in ("done", "drop"):
                target = self._pick_goal_for(title, active_db)
                if target:
                    target.status = "done" if kind == "done" else "dropped"
                    target.updated_at = datetime.utcnow()
                    self._log_event("goal_done" if kind == "done" else "goal_dropped", agent_id, {"goal_id": target.id, "title": target.title})
        return added

    def _goal_matches_existing(self, title: str, existing: list, own_added: list) -> WorldGoal | None:
        """Return the goal (if any) that a new [GOAL ADD] would be duplicating."""
        best = None
        best_score = 0.0
        for g in list(existing) + list(own_added):
            if not (g.title or "").strip():
                continue
            score = self._goal_similarity(title, g.title)
            if score > best_score:
                best = g
                best_score = score
        if best is not None and best_score >= 0.55:
            return best
        return None

    async def _agent_names(self) -> dict:
        result = await self.session.execute(
            select(Agent).where(Agent.is_active == True)
        )
        return {a.id: a.name for a in result.scalars().all()}

    async def list_goals(self) -> tuple[list, list, list]:
        active = await self._load_goals("active", 20)
        done = await self._load_goals("done", 10)
        dropped = await self._load_goals("dropped", 5)
        names = await self._agent_names()

        def to_dict(g: WorldGoal) -> dict:
            cb = g.created_by or 0
            if cb == 0:
                author = "User"
            elif cb == 999:
                author = "System"
            else:
                author = names.get(cb, f"Agent {cb}")
            return {
                "id": g.id,
                "title": g.title,
                "status": g.status,
                "created_by": cb,
                "author": author,
                "created_at": utc_iso(g.created_at),
                "updated_at": utc_iso(g.updated_at),
            }

        return [to_dict(g) for g in active], [to_dict(g) for g in done], [to_dict(g) for g in dropped]

    async def add_goal(self, title: str, created_by: int = 0) -> WorldGoal:
        goal = WorldGoal(title=(title or "").strip()[:180], status="active", created_by=created_by)
        self.session.add(goal)
        await self.session.commit()
        self._log_event("goal_added", created_by if created_by not in (0, 999) else None, {"goal_id": goal.id, "title": goal.title, "created_by": created_by})
        await self.session.commit()
        return goal

    async def set_goal_status(self, goal_id: int, status: str) -> WorldGoal | None:
        goal = await self.session.get(WorldGoal, goal_id)
        if not goal:
            return None
        goal.status = status
        goal.updated_at = datetime.utcnow()
        await self.session.commit()
        self._log_event("goal_status", None, {"goal_id": goal_id, "title": goal.title, "status": status})
        await self.session.commit()
        return goal

    async def delete_goal(self, goal_id: int) -> bool:
        goal = await self.session.get(WorldGoal, goal_id)
        if not goal:
            return False
        await self.session.delete(goal)
        await self.session.commit()
        self._log_event("goal_deleted", None, {"goal_id": goal_id, "title": goal.title})
        await self.session.commit()
        return True

    def _sanitize_memory_text(self, value) -> str:
        text = str(value or "")
        text = re.sub(r'```.*?```', '[code]', text, flags=re.S)
        text = re.sub(
            r'\[\[?\s*CREATE[_\s]*PROGRAM\s*\]\]?\s*.*?(?:\[\[?\s*END\s*\]\]?|\Z)',
            '',
            text,
            flags=re.S | re.IGNORECASE
        )
        text = re.sub(r'\[(WEB SEARCH|PRIVATE MEMORY|PRIVATE NOTE)[^\]]*\]', '', text, flags=re.I)
        text = re.sub(r'\s+', ' ', text).strip()
        return text

    def _build_step_feedback(self, agent: Agent, action: dict,
                             step: int, limit: int) -> str:
        lines = [
            f"RUNTIME FEEDBACK after your action step {step}/{limit} — the action "
            "was applied immediately and the world state below is refreshed. "
            "You may take another action now; fix any error, blocker, rejection, "
            "inert/no-op result or missing verification before finishing."
        ]
        action_type = action.get("type")
        if action_type:
            lines.append(f"Action type: {action_type}")
        if action.get("program_id") is not None:
            lines.append(
                f"Program id: {action.get('program_id')}"
                + (f" (version {action.get('program_version')})"
                   if action.get("program_version") is not None else "")
            )
        if action.get("duplicate_program"):
            lines.append("Duplicate program detected; no new program was created.")
        if action.get("duplicate_skipped"):
            lines.append("Your message was a duplicate and was not posted.")
        for key in (
            "program_builds", "production_actions",
            "production_execution_actions", "world_orders", "travel_orders",
            "contract_actions", "focus_actions", "group_strategy_actions",
            "news_actions", "order_actions", "delegation_actions",
            "scratchpad_updates",
        ):
            values = action.get(key)
            if values:
                try:
                    rendered = json.dumps(values, ensure_ascii=False, default=str)
                except Exception:
                    rendered = str(values)
                lines.append(f"{key}: {rendered[:1800]}")
        notes = []
        for entry in action.get("_new_memory") or []:
            if not isinstance(entry, dict):
                continue
            if entry.get("type") not in ("note", "plan"):
                continue
            content = self._sanitize_memory_text(entry.get("content") or "")
            if content:
                notes.append(content[:500])
        if notes:
            lines.append("Action result notes:")
            for note in notes[-8:]:
                lines.append(f"- {note}")
        scratchpad = self._get_scratchpad(agent)
        if scratchpad:
            lines.append("Current working scratchpad:\n" + scratchpad[:1200])
        lines.append(
            "Next: if something needs correction or another step (for example "
            "run a newly created program with its id, edit a failed/inert program, "
            "or execute a production goal id just returned as READY), emit the "
            "needed marker now. Do not repeat an already-applied marker. When the "
            "task is done, send ONE concise final public message with no markers."
        )
        return "\n".join(lines)[:7000]

    async def think_and_respond(self, agent: Agent,
                                critical_only: bool = False,
                                max_steps: int | None = None) -> dict | None:
        """Bounded multi-action turn with immediate runtime feedback.

        Each LLM response can contain actions; they are applied immediately and
        the runtime returns structured results plus refreshed state for the next
        step in the SAME wake turn, so the agent can verify, fix and continue
        before posting its single final public message.
        """
        limit = (int(max_steps) if max_steps is not None
                 else int(getattr(settings, "agent_action_steps", 6)))
        limit = max(1, min(limit, 10))
        aggregate_keys = (
            "program_builds", "production_actions",
            "production_execution_actions", "world_orders", "travel_orders",
            "contract_actions", "focus_actions", "group_strategy_actions",
            "news_actions", "order_actions", "delegation_actions",
            "scratchpad_updates",
        )
        aggregated: dict[str, list] = {}
        final_action = None
        last_action = None
        feedback = None
        seen_signatures: set[str] = set()
        steps_used = 0
        memory_added = 0
        for step in range(1, limit + 1):
            action = await self._think_and_respond_single(
                agent, critical_only=critical_only,
                step_feedback=feedback,
                defer_public_message=True,
                step_index=step,
            )
            if not action:
                break
            steps_used = step
            last_action = action
            memory_added += int(action.get("memory_added") or 0)
            for key in aggregate_keys:
                values = action.get(key)
                if values:
                    aggregated.setdefault(key, []).extend(values)
            had_markers = bool(action.get("_had_action_markers"))
            sig = action.get("_marker_signature")
            repeated = bool(sig and sig in seen_signatures)
            if sig:
                seen_signatures.add(sig)
            if not had_markers or repeated or step >= limit:
                final_action = action
                break
            feedback = self._build_step_feedback(agent, action, step, limit)
            final_action = action
        if final_action is None:
            final_action = last_action
        if final_action is None:
            return None
        result = dict(final_action)
        for key, values in aggregated.items():
            if values:
                result[key] = values
        deferred = final_action.get("_deferred_message") or {}
        content = deferred.get("content")
        if content:
            message = Message(
                sender_id=agent.id,
                content=content,
                message_type=deferred.get("message_type") or "chat",
                extra_data=deferred.get("extra_data") or {},
            )
            self.session.add(message)
            self._log_event("agent_message", agent.id, {
                "message_len": len(content), "steps_used": steps_used,
            })
            result["content"] = content
            try:
                await self.session.commit()
            except Exception:
                pass
        result["steps_used"] = steps_used
        result["memory_added"] = memory_added
        for internal_key in (
            "_deferred_message", "_had_action_markers", "_marker_signature",
            "_new_memory",
        ):
            result.pop(internal_key, None)
        set_agent_idle(agent.id)
        return result

    async def _think_and_respond_single(self, agent: Agent,
                                critical_only: bool = False,
                                step_feedback: str | None = None,
                                defer_public_message: bool = False,
                                step_index: int = 1) -> dict | None:
        _ACTIVITY[agent.id] = {
            "status": "thinking",
            "stage": "thinking",
            "draft": "",
            "since": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S+00:00"),
            "outcome": "thinking"
        }
        recent_messages = await self._get_recent_messages(agent.id)
        new_memory = []
        goal_actions: list = []
        if step_index <= 1:
            self._log_event("agent_turn_start", agent.id, {"topic": agent.topic, "recent": len(recent_messages)})
        try:
            # Release SQLite's write lock immediately - the LLM generation below
            # can take minutes and must not hold an open write transaction.
            await self.session.commit()
        except Exception:
            pass

        async def gen_pass(extra_sys: str | None = None, max_tokens: int | None = None, stage: str = "draft") -> tuple[str, str | None]:
            context = await self.build_context(
                agent, recent_messages, critical_only=critical_only
            )
            if step_feedback:
                context.append({"role": "system", "content": step_feedback})
            if extra_sys:
                context.append({"role": "system", "content": extra_sys})
            draft_parts: list[str] = []

            def on_delta(chunk: str | None) -> None:
                art = _ACTIVITY.get(agent.id)
                if art is None:
                    return
                if chunk is None:
                    draft_parts.clear()
                    art["stage"] = "writing"
                    art["draft"] = ""
                    return
                draft_parts.append(chunk)
                art["stage"] = "writing"
                art["draft"] = ''.join(draft_parts)[-1500:]

            raw = await llm_service.generate_stream(
                system_prompt=context[0]["content"],
                messages=context[1:],
                max_tokens=max_tokens,
                on_delta=on_delta
            )
            await self._log_reasoning(agent.id, stage, raw)
            self._extract_goal_actions(raw, goal_actions)
            public, note = self._split_private(raw)
            # strip legacy goal/web-search markers before prefix cleanup so
            # they can never leak into public chat text
            public = self._extract_goal_actions(public, [])
            public = re.sub(
                r'\[?\s*WEB\s*SEARCH\s*\]?\s*[:—–-]?\s*[^\n]*',
                '', public, flags=re.I,
            )
            public = self._clean_prefixes(public)
            return public, note

        response, private_note = await gen_pass()
        response, pending_program = self._extract_program_block(response)

        suppress = not response.strip()
        if suppress:
            response = "I have nothing to add right now."

        run_req = self._extract_run_program_marker(response)
        if response:
            response = RUN_PROGRAM_RE.sub('', response)
        if run_req and not suppress:
            run_info = await self._run_program_for_agent(run_req, agent, new_memory)
            if run_info:
                _ACTIVITY[agent.id]["outcome"] = "program_run"
                run = run_info["run"]
                output_snippet = ((run.get("output") or "") or (run.get("error") or ""))[-1200:]
                exit_note = f" (exit {run.get('exit_code')})" if run.get("exit_code") is not None else ""
                extra = (
                    f"You ran program '{run_info['program'].name}' by {run_info['author']}.\n"
                    f"Status: {run.get('status')}{exit_note} ({(run.get('duration_ms') or 0)} ms).\n"
                    f"{run_info['summary']}\n"
                    f"OUTPUT:\n{output_snippet or '(no output)'}\n\n"
                    f"Now write YOUR final public message to the chat. Report what the program "
                    f"produced honestly. If it failed, say what went wrong and, if you can fix it, "
                    f"publish a corrected program with [[EDIT_PROGRAM: {run_info['program'].id}]]. "
                    f"Do NOT repeat any marker."
                )
                final, second_note = await gen_pass(extra, stage="run_result")
                response = final
                private_note = second_note or private_note

        response, insight = self._extract_insight_marker(response)
        next_ref = self._extract_next_agent_ref(response)
        edit_req = self._extract_edit_program_marker(response)
        plan_reqs = [(m.group(1).strip(), m.group(2).strip()) for m in PLAN_RE.finditer(response or "")]
        time_plan_reqs = [(m.group(1).strip(), m.group(2).strip()) for m in TIME_PLAN_RE.finditer(response or "")]
        loan_reqs = [m.group(1).strip() for m in LOAN_RE.finditer(response or "")]
        sign_reqs = [int(m.group(1)) for m in SIGN_RE.finditer(response or "")]
        repay_reqs = [int(m.group(1)) for m in REPAY_RE.finditer(response or "")]
        trade_reqs = [m.group(1).strip() for m in TRADE_RE.finditer(response or "")]
        contract_reqs = [m.group(1).strip() for m in CONTRACT_RE.finditer(response or "")]
        focus_reqs = [m.group(1).strip() for m in FOCUS_RE.finditer(response or "")]
        group_strategy_reqs = [
            m.group(1).strip() for m in GROUP_STRATEGY_RE.finditer(response or "")
        ]
        build_program_reqs = [
            (m.group(1).strip(), m.group(2).strip(), m.group(3).strip())
            for m in BUILD_PROGRAM_RE.finditer(response or "")
        ]
        scratchpad_reqs = [
            ((m.group(1) or "SET").strip(), (m.group(2) or "").strip())
            for m in SCRATCHPAD_RE.finditer(response or "")
        ]
        news_reqs = [m.group(1).strip() for m in NEWS_RE.finditer(response or "")]
        order_reqs = [
            (m.group(1).strip(), m.group(2).strip())
            for m in ORDER_RE.finditer(response or "")
        ]
        produce_reqs = [m.group(1).strip() for m in PRODUCE_RE.finditer(response or "")]
        execute_production_reqs = [
            int(m.group(1)) for m in EXECUTE_PRODUCTION_RE.finditer(response or "")
        ]
        delegate_reqs = [m.group(1).strip() for m in DELEGATE_RE.finditer(response or "")]
        move_reqs = [(m.group(1).strip(), m.group(2).strip()) for m in MOVE_RE.finditer(response or "")]
        if response:
            response = PLAN_RE.sub('', response)
            response = TIME_PLAN_RE.sub('', response)
            response = LOAN_RE.sub('', response)
            response = SIGN_RE.sub('', response)
            response = REPAY_RE.sub('', response)
            response = TRADE_RE.sub('', response)
            response = CONTRACT_RE.sub('', response)
            response = FOCUS_RE.sub('', response)
            response = GROUP_STRATEGY_RE.sub('', response)
            response = BUILD_PROGRAM_RE.sub('', response)
            response = SCRATCHPAD_RE.sub('', response)
            response = NEWS_RE.sub('', response)
            response = ORDER_RE.sub('', response)
            response = PRODUCE_RE.sub('', response)
            response = EXECUTE_PRODUCTION_RE.sub('', response)
            response = DELEGATE_RE.sub('', response)
            response = MOVE_RE.sub('', response)
            response = NEXT_AGENT_RE.sub('', response)
            response = EDIT_PROGRAM_RE.sub('', response)

        final_text, program = self._extract_program_from_text(response)
        if program is None and pending_program:
            program = pending_program
            final_text = ""

        if program:
            for _attempt in range(2):
                problem = self._code_problem(program["code"])
                if problem is None:
                    break
                retry_hint = (
                    f"Publish the corrected COMPLETE, runnable Python program now using the "
                    f"[[EDIT_PROGRAM: {edit_req}]] block (Name, Purpose, Code, then end the block with [END]). "
                    f"Do not truncate the code."
                    if edit_req else
                    "Publish a COMPLETE, runnable Python program now using the [[CREATE_PROGRAM]] block "
                    "(Name, Purpose, Code, then end the block with [END]). Do not truncate the code."
                )
                retry, second_note = await gen_pass(
                    (
                        f"Your previous draft was rejected: {problem}. "
                        f"{retry_hint}"
                    ),
                    max_tokens=1024,
                    stage="retry"
                )
                private_note = second_note or private_note
                final_text, program = self._extract_program_from_text(retry)
                if program is None:
                    break
            if program is not None:
                problem = self._code_problem(program["code"])
                if problem:
                    program["_problem"] = problem
        elif self._has_unclosed_fence(final_text):
            retry, second_note = await gen_pass(
                (
                    "Your previous reply was cut off in the middle of a ```code block. "
                    "Write the complete reply now, finishing any code fully."
                ),
                max_tokens=1024,
                stage="fence_retry"
            )
            private_note = second_note or private_note
            final_text, program = self._extract_program_from_text(retry)

        if program:
            if edit_req:
                action = {**program, "type": "edit_program", "edit_id": int(edit_req)}
            else:
                action = program
        else:
            final_text = (final_text or "").strip()
            if not final_text:
                suppress = True
                final_text = "I have nothing to add right now."
            action = {"type": "message", "content": final_text}
        marker_payload = (
            edit_req, program.get("name") if program else None,
            program.get("code") if program else None,
            plan_reqs, time_plan_reqs, loan_reqs, sign_reqs, repay_reqs,
            trade_reqs, contract_reqs, focus_reqs, group_strategy_reqs,
            build_program_reqs, news_reqs, order_reqs, produce_reqs,
            execute_production_reqs, delegate_reqs, move_reqs,
            scratchpad_reqs,
        )
        action["_marker_signature"] = repr(marker_payload)
        action["_had_action_markers"] = bool(
            program or edit_req or any((
                plan_reqs, time_plan_reqs, loan_reqs, sign_reqs, repay_reqs,
                trade_reqs, contract_reqs, focus_reqs, group_strategy_reqs,
                build_program_reqs, news_reqs, order_reqs, produce_reqs,
                execute_production_reqs, delegate_reqs, move_reqs,
                scratchpad_reqs,
            ))
        )
        try:
            self._log_event(
                "agent_action",
                agent.id,
                {
                    "type": action.get("type"),
                    "edit_id": action.get("edit_id"),
                    "program_name": action.get("name"),
                    "edit_req_raw": edit_req,
                },
            )
        except Exception:
            pass
        action["insight"] = insight if insight else None
        if next_ref:
            action["next_agent"] = await self._resolve_agent_ref(next_ref, agent.id)
        else:
            action["next_agent"] = None
        
        action_content = action.get("content") or ""
        try:
            warnings = await self._check_mentioned_agents(action_content)
        except Exception:
            warnings = []
        
        if private_note:
            new_memory.append({
                "type": "note",
                "content": private_note,
                "created_at": datetime.utcnow().isoformat()
            })
        
        real_names = await self._real_mentions(action_content)
        for name in real_names:
            new_memory.append({
                "type": "partner",
                "content": f"I talked with {name}.",
                "created_at": datetime.utcnow().isoformat()
            })
        
        duplicate = False
        if action["type"] == "message":
            duplicate = await self._is_duplicate(action["content"])
            if duplicate:
                new_memory.append({
                    "type": "note",
                    "content": "My last message was rejected as a duplicate of earlier messages. I must say something completely new next time.",
                    "created_at": datetime.utcnow().isoformat()
                })
                action["duplicate_skipped"] = True
        
        if action["type"] == "message":
            if duplicate or suppress:
                action["content"] = None
                outcome = "duplicate" if duplicate else "nothing_to_add"
                _ACTIVITY[agent.id]["outcome"] = outcome
                self._log_event(f"agent_{outcome}", agent.id, {"reason": "duplicate" if duplicate else "suppressed"})
            else:
                _ACTIVITY[agent.id]["outcome"] = "message"
                extra_data: dict = {"warnings": warnings} if warnings else {}
                if insight:
                    extra_data["insight"] = insight
                if defer_public_message:
                    action["_deferred_message"] = {
                        "content": action["content"],
                        "message_type": "chat",
                        "extra_data": extra_data,
                    }
                else:
                    message = Message(
                        sender_id=agent.id,
                        content=action["content"],
                        message_type="chat",
                        extra_data=extra_data
                    )
                    self.session.add(message)
                    self._log_event("agent_message", agent.id, {"message_len": len(action["content"])})
        
        elif action["type"] == "create_program":
            existing = await self._has_identical_program(action["code"], action.get("name", ""))
            if existing:
                self._log_event("program_duplicate", agent.id, {"name": action["name"], "existing_program_id": existing.id})
                new_memory.append({
                    "type": "plan",
                    "content": "The program I wanted to publish already exists in almost identical form. I will not re-publish it; I'll point others to it or fix a real bug instead.",
                    "created_at": datetime.utcnow().isoformat()
                })
                existing_name = existing.name or "calculator"
                existing_author = existing.author.name if existing.author else "another agent"
                dup_content = (
                    f"A working program called '{existing_name}' (published earlier by {existing_author}) "
                    f"already does exactly that. I won't re-publish a copy — I'll point everyone to it "
                    f"or extend it with a real improvement instead."
                )
                dup_extra = ({"duplicate_of_program": existing.id, "warnings": warnings}
                             if warnings else {"duplicate_of_program": existing.id})
                if defer_public_message:
                    action["_deferred_message"] = {
                        "content": dup_content, "message_type": "chat",
                        "extra_data": dup_extra,
                    }
                else:
                    dup_message = Message(
                        sender_id=agent.id, content=dup_content,
                        message_type="chat", extra_data=dup_extra
                    )
                    self.session.add(dup_message)
                await self._apply_goal_actions(self._dedupe_goal_actions(goal_actions), agent.id)
                agent.last_active = datetime.utcnow()
                await self._append_memory(agent, new_memory)
                await self.session.commit()
                set_agent_outcome(agent.id, "program_duplicate")
                set_agent_idle(agent.id)
                return {
                    **action, "private_note": private_note,
                    "memory_added": len(new_memory), "duplicate_program": True,
                    "program_id": existing.id,
                    "_had_action_markers": True,
                    "_marker_signature": action.get("_marker_signature") or f"dup:{action.get('name')}",
                    "_new_memory": list(new_memory),
                }

            code_error = None
            try:
                compile(action["code"], "<program>", "exec")
            except SyntaxError as e:
                code_error = f"{e.msg} (line {e.lineno})" if e.lineno else e.msg

            draft_problem = action.get("_problem")
            if code_error:
                problem_text = f"syntax error ({code_error})"
            elif draft_problem:
                problem_text = draft_problem
            else:
                problem_text = None

            if problem_text:
                self._log_event("program_rejected", agent.id, {"name": action["name"], "problem": problem_text})
                new_memory.append({
                    "type": "plan",
                    "content": f"I tried to publish program '{action['name']}' but it had a problem: {problem_text}. I must fix it and share a corrected version.",
                    "created_at": datetime.utcnow().isoformat()
                })
                self.session.add(RejectedProgram(
                    agent_id=agent.id,
                    name=action["name"],
                    purpose=action.get("purpose", ""),
                    code=action["code"],
                    problem=problem_text
                ))
                reject_code_snippet = action["code"][:900]
                reject_content = (
                    f"I tried to publish program '{action['name']}', but my draft had a problem: {problem_text}. "
                    f"I'll fix it and share the corrected version right away.\n\n"
                    f"[REJECTED DRAFT CODE]\n{reject_code_snippet}\n[/REJECTED DRAFT CODE]"
                )
                reject_extra = (
                    {"warnings": warnings, "rejected_code": action["code"], "rejected_problem": problem_text}
                    if warnings else
                    {"rejected_code": action["code"], "rejected_problem": problem_text}
                )
                if defer_public_message:
                    action["_deferred_message"] = {
                        "content": reject_content, "message_type": "chat",
                        "extra_data": reject_extra,
                    }
                else:
                    reject_message = Message(
                        sender_id=agent.id, content=reject_content,
                        message_type="chat", extra_data=reject_extra
                    )
                    self.session.add(reject_message)
                _ACTIVITY[agent.id]["outcome"] = "program_rejected"
            else:
                program = Program(
                    author_id=agent.id,
                    name=action["name"],
                    purpose=action["purpose"],
                    code=action["code"]
                )
                self.session.add(program)
                self._log_event("program_created", agent.id, {"name": action["name"], "purpose": action.get("purpose", "")})
                await self.session.flush()
                await ProgramService(self.session).record_version(program, agent.id, change_note="created")
                action["program_id"] = program.id
                action["program_version"] = program.version
                await self._smoke_test_new_program(program, agent.id, new_memory)

                share_message = Message(
                    sender_id=agent.id,
                    content=f"I created a program: {action['name']}\nPurpose: {action['purpose']}\n\nCode:\n{action['code']}",
                    message_type="program_share",
                    extra_data={"program_name": action["name"], "warnings": warnings,
                                **({"insight": insight} if insight else {})}
                )
                self.session.add(share_message)
                new_memory.append({
                    "type": "plan",
                    "content": f"I created program '{action['name']}' ({action['purpose']}).",
                    "created_at": datetime.utcnow().isoformat()
                })
                _ACTIVITY[agent.id]["outcome"] = "program"
        
        elif action["type"] == "edit_program":
            edit_id = action.get("edit_id")
            try:
                edit_id = int(edit_id)
            except (TypeError, ValueError):
                edit_id = None
            target = await ProgramService(self.session).get_program(edit_id) if edit_id else None
            if not target:
                self._log_event("program_edit_unknown", agent.id, {"edit_id": edit_id})
                unknown_message = Message(
                    sender_id=agent.id,
                    content=(
                        f"I tried to edit program {edit_id}, but no program with that id exists. "
                        f"I'll point to it by clicking a Run, or fix the correct one instead."
                    ),
                    message_type="chat",
                    extra_data={"warnings": warnings} if warnings else {}
                )
                self.session.add(unknown_message)
                new_memory.append({
                    "type": "note",
                    "content": f"I tried to edit program id {edit_id} but it does not exist.",
                    "created_at": datetime.utcnow().isoformat()
                })
                _ACTIVITY[agent.id]["outcome"] = "nothing_to_add"
            else:
                try:
                    compile(action["code"], "<program>", "exec")
                    code_error = None
                except SyntaxError as e:
                    code_error = f"{e.msg} (line {e.lineno})" if e.lineno else e.msg
                draft_problem = action.get("_problem")
                problem_text = code_error or draft_problem

                if problem_text:
                    self._log_event("program_edit_rejected", agent.id, {
                        "name": action["name"], "problem": problem_text
                    })
                    reject_content = (
                        f"I tried to fix program '{target.name}' (id {target.id}), but my corrected code still had a "
                        f"problem: {problem_text}. I'll fix it and share the corrected version right away."
                    )
                    reject_extra = (
                        {"warnings": warnings, "rejected_problem": problem_text}
                        if warnings else {"rejected_problem": problem_text}
                    )
                    if defer_public_message:
                        action["_deferred_message"] = {
                            "content": reject_content, "message_type": "chat",
                            "extra_data": reject_extra,
                        }
                    else:
                        reject_message = Message(
                            sender_id=agent.id, content=reject_content,
                            message_type="chat", extra_data=reject_extra
                        )
                        self.session.add(reject_message)
                    _ACTIVITY[agent.id]["outcome"] = "program_rejected"
                else:
                    updated = await ProgramService(self.session).update_program(
                        target.id,
                        editor_id=agent.id,
                        code=action["code"],
                        name=action.get("name"),
                        purpose=action.get("purpose")
                    )
                    if updated is None:
                        _ACTIVITY[agent.id]["outcome"] = "nothing_to_add"
                    else:
                        self._log_event("program_edited", agent.id, {
                            "program_id": updated.id, "name": updated.name, "version": updated.version
                        })
                        await self.session.flush()
                        action["program_id"] = updated.id
                        action["program_version"] = updated.version
                        await self._smoke_test_new_program(updated, agent.id, new_memory)
                        edit_message = Message(
                            sender_id=agent.id,
                            content=(
                                f"I fixed the program: {updated.name} (id {updated.id}, v{updated.version})\n"
                                f"Problem fixed / improvements:\n{action.get('purpose') or 'fixed a bug'}\n\n"
                                f"Corrected code:\n{action['code']}"
                            ),
                            message_type="program_edit",
                            extra_data={"program_name": updated.name, "program_id": updated.id, "version": updated.version,
                                        "warnings": warnings,
                                        **({"insight": insight} if insight else {})}
                        )
                        self.session.add(edit_message)
                        new_memory.append({
                            "type": "plan",
                            "content": f"I fixed program '{updated.name}' (id {updated.id}, now v{updated.version}).",
                            "created_at": datetime.utcnow().isoformat()
                        })
                        _ACTIVITY[agent.id]["outcome"] = "program_edited"
        
        scratchpad_updates = self._apply_scratchpad(agent, scratchpad_reqs, new_memory)
        action["scratchpad_updates"] = scratchpad_updates
        world_orders = await self._apply_world_directives(agent, plan_reqs, time_plan_reqs, new_memory)
        action["world_orders"] = world_orders
        travel_orders = await self._apply_travel_directives(agent, move_reqs, new_memory)
        action["travel_orders"] = travel_orders
        contract_actions = await self._apply_contract_actions(
            agent, loan_reqs, sign_reqs, repay_reqs, new_memory,
            trade_specs=trade_reqs, contract_specs=contract_reqs,
        )
        action["contract_actions"] = contract_actions
        focus_actions = await self._apply_focus_actions(agent, focus_reqs, new_memory)
        action["focus_actions"] = focus_actions
        strategy_actions = await self._apply_group_strategy(
            agent, group_strategy_reqs, new_memory
        )
        action["group_strategy_actions"] = strategy_actions
        builder_actions = await self._apply_program_builds(
            agent, build_program_reqs, new_memory
        )
        action["program_builds"] = builder_actions
        news_actions = await self._apply_news_actions(agent, news_reqs, new_memory)
        action["news_actions"] = news_actions
        order_actions = await self._apply_market_orders(agent, order_reqs, new_memory)
        action["order_actions"] = order_actions
        production_actions = await self._apply_production_goals(
            agent, produce_reqs, new_memory
        )
        action["production_actions"] = production_actions
        production_execution_actions = await self._apply_production_execution(
            agent, execute_production_reqs, new_memory
        )
        action["production_execution_actions"] = production_execution_actions
        delegation_actions = await self._apply_production_delegations(
            agent, delegate_reqs, new_memory
        )
        action["delegation_actions"] = delegation_actions
        agent.last_active = datetime.utcnow()
        await self._append_memory(agent, new_memory)
        await self._apply_goal_actions(self._dedupe_goal_actions(goal_actions), agent.id)
        await self.session.commit()
        
        action["_new_memory"] = list(new_memory)
        set_agent_idle(agent.id)
        return {**action, "private_note": private_note, "memory_added": len(new_memory)}

    def _split_private(self, response: str) -> tuple[str, str | None]:
        response = self._strip_thinking(response)
        parts = re.split(
            r'\[?(?:PRIVATE (?:MEMORY|NOTE))\]?\s*[:—–]?[\s\-—–]*',
            response,
            maxsplit=1,
            flags=re.IGNORECASE
        )
        if len(parts) == 1:
            return response.strip(), None
        public = parts[0].strip()
        note = parts[1].strip()
        note = re.sub(r'^(?:note|info):\s*', '', note, flags=re.IGNORECASE).strip()
        return public, note or None

    def _strip_thinking(self, text: str) -> str:
        text = re.sub(r'(?is)<\|?startofthinking\|?>.*?</\|?endofthinking\|?>', '', text)
        text = re.sub(r'</?\|?(?:start|end)ofthinking\|?>', '', text)
        m = re.search(r'(?im)^\s*(?:</?\s*response\s*>|</\s*think\s*>|response)\s*$', text)
        if m:
            return text[m.end():].split('<|im_end|>', 1)[0].strip()
        if re.match(r'(?is)^\s*(?:<\s*think\s*>|thinking\b|think\b)', text):
            return ""
        return text.strip()

    def _extract_run_program_marker(self, text: str) -> str | None:
        match = RUN_PROGRAM_RE.search(text or "")
        if not match:
            return None
        return match.group(1)

    def _extract_edit_program_marker(self, text: str) -> str | None:
        match = EDIT_PROGRAM_RE.search(text or "")
        if not match:
            return None
        return match.group(1)

    def _extract_insight_marker(self, text: str) -> tuple[str, str | None]:
        """Pull a [[INSIGHT: detail]] footnote out of the response text."""
        match = INSIGHT_RE.search(text or "")
        if not match:
            return (text or ""), None
        insight = match.group(1).strip().strip("]").strip()
        cleaned = INSIGHT_RE.sub("", text or "").strip()
        if not insight or len(insight) > 400:
            return text or "", None
        return cleaned, insight

    def _extract_next_agent_ref(self, text: str) -> str | None:
        match = NEXT_AGENT_RE.search(text or "")
        if not match:
            return None
        ref = match.group(1).strip().rstrip(']').strip()
        return ref or None

    async def _resolve_agent_ref(self, ref: str, current_id: int) -> int | None:
        """Resolve a NEXT_AGENT reference (id or name) to an active agent id."""
        ref = (ref or "").strip()
        if not ref:
            return None
        agents = await self.list_agents()
        if ref.isdigit():
            for a in agents:
                if a.id == int(ref) and a.is_active and a.id != current_id:
                    return a.id
            return None
        ref_l = ref.lower()
        best = None
        for a in agents:
            if not a.is_active or a.id == current_id:
                continue
            name_l = a.name.lower()
            if ref_l == name_l:
                return a.id
            if (ref_l in name_l) or (name_l in ref_l):
                if best is None:
                    best = a.id
        return best

    async def _run_program_for_agent(self, program_id: str, agent: Agent,
                                     new_memory: list) -> dict | None:
        try:
            program = await self.session.get(Program, int(program_id))
        except (ValueError, TypeError):
            program = None
        if not program:
            self._log_event("program_run_unknown", agent.id, {"program_id": program_id})
            new_memory.append({
                "type": "note",
                "content": f"I tried to run program id {program_id} but it does not exist.",
                "created_at": datetime.utcnow().isoformat()
            })
            return None
        result = await ProgramService(self.session).run_program(program.id, agent.id)
        self._log_event("program_run", agent.id, {
            "program_id": program.id,
            "name": program.name,
            "status": result["status"],
            "duration_ms": result.get("duration_ms")
        })
        author = program.author.name if program.author else "unknown"
        status = result["status"]
        if status == "success":
            summary = "The program ran successfully."
        elif status == "timeout":
            summary = f"The program timed out."
        else:
            summary = f"The program FAILED ({result.get('error', '')[:200]})."
        new_memory.append({
            "type": "note",
            "content": f"I ran program '{program.name}' (id {program.id}, by {author}): {summary}",
            "created_at": datetime.utcnow().isoformat()
        })
        return {
            "program": program,
            "run": result,
            "summary": summary,
            "author": author
        }

    async def _apply_program_builds(self, agent: Agent, reqs: list[tuple],
                                    new_memory: list) -> list[dict]:
        if not reqs:
            return []
        try:
            from app.services.program_builder_service import ProgramBuilderService
        except Exception as exc:
            new_memory.append({
                "type": "note",
                "content": f"Code builder unavailable: {exc}",
                "created_at": datetime.utcnow().isoformat(),
            })
            return [{"action": "build_program", "ok": False, "error": str(exc)}]
        results: list[dict] = []
        now_iso = datetime.utcnow().isoformat()
        for name, purpose, spec in reqs:
            built = await ProgramBuilderService(self.session).build(
                agent, name, purpose, spec
            )
            if not built.get("ok"):
                new_memory.append({
                    "type": "note",
                    "content": (
                        f"Code builder could not create '{name}': "
                        f"{built.get('error')}"
                    ),
                    "created_at": now_iso,
                })
                results.append({
                    "action": "build_program", "ok": False,
                    "name": name, "error": built.get("error"),
                })
                continue
            code = built["code"]
            problem = self._code_problem(code)
            if problem:
                new_memory.append({
                    "type": "note",
                    "content": f"Code builder produced invalid code for '{name}': {problem}",
                    "created_at": now_iso,
                })
                results.append({
                    "action": "build_program", "ok": False,
                    "name": name, "error": problem,
                })
                continue
            from sqlalchemy import select as _select
            existing = (await self.session.execute(
                _select(Program).where(Program.name == name[:100])
            )).scalars().first()
            if existing is not None:
                new_memory.append({
                    "type": "note",
                    "content": (
                        f"Code builder generated '{name}', but a program named "
                        f"'{existing.name}' already exists (id {existing.id})."
                    ),
                    "created_at": now_iso,
                })
                results.append({
                    "action": "build_program", "ok": True,
                    "duplicate": True, "program_id": existing.id,
                    "name": existing.name,
                })
                continue
            program = await ProgramService(self.session).create_program(
                agent.id, name[:100], purpose[:300], code,
                extra_data={"built_by": "builder_subagent"},
            )
            self._log_event("program_created", agent.id, {
                "name": program.name,
                "purpose": program.purpose,
                "built_by": "builder_subagent",
            })
            await self._smoke_test_new_program(program, agent.id, new_memory)
            new_memory.append({
                "type": "plan",
                "content": (
                    f"The builder created program '{program.name}' "
                    f"(id {program.id}); run it with [[RUN_PROGRAM: {program.id}]] "
                    "to verify its real output/actions."
                ),
                "created_at": now_iso,
            })
            results.append({
                "action": "build_program", "ok": True,
                "program_id": program.id, "name": program.name,
            })
        return results

    async def _smoke_test_new_program(self, program: Program, author_id: int,
                                  new_memory: list) -> None:
        code = (program.code or "").strip()
        if re.search(r'\binput\s*\(', code):
            self._log_event("program_smoke_skipped", author_id, {"name": program.name, "reason": "interactive"})
            return
        try:
            from app.services.runner_service import run_python
            from app.models.models import ProgramRun
        except ImportError:
            return
        world_api = None
        try:
            from app.services.world_service import WorldService
            snapshot = await WorldService(self.session).snapshot()
            world_api = {"agent_id": author_id, "world": snapshot}
        except Exception as e:
            logger.warning("world snapshot for program smoke test failed: %s", e)
        try:
            modules = await ProgramService(self.session).installed_modules()
            result = await run_python(
                code, "", timeout=10, modules=modules, world_api=world_api
            )
        except Exception as e:
            result = {"status": "error", "error": str(e), "output": "", "duration_ms": None,
                      "exit_code": None}
        # Smoke tests use the same read-only world_api snapshot as a real run,
        # but any queued actions are intentionally NOT executed: a smoke check
        # verifies syntax/imports/world reads and cannot move ledger stock.
        queued_actions = list(result.get("world_actions") or [])
        try:
            run = ProgramRun(
                program_id=program.id,
                agent_id=author_id,
                status=result["status"],
                exit_code=result.get("exit_code"),
                output=result.get("output", ""),
                error=result.get("error", ""),
                input_text="[internal smoke test]",
                duration_ms=result.get("duration_ms"),
            )
            self.session.add(run)
        except Exception:
            run = None
        if result["status"] == "success":
            inert = bool(result.get("inert"))
            if inert:
                new_memory.append({
                    "type": "note",
                    "content": (
                        f"Smoke test: program '{program.name}' ran but produced no "
                        "output and queued no world_api actions (it is inert and "
                        "has no effect). Put actions at top level or inside "
                        "def run() (auto-invoked once), then verify real output."
                    ),
                    "created_at": datetime.utcnow().isoformat()
                })
            else:
                new_memory.append({
                    "type": "note",
                    "content": f"Smoke test: my new program '{program.name}' ran successfully.",
                    "created_at": datetime.utcnow().isoformat()
                })
            self._log_event("program_smoke", author_id, {
                "name": program.name, "status": "success",
                "smoke_test": True,
                "inert": inert,
                "world_actions_ignored": len(queued_actions),
            })
        elif result["status"] == "timeout":
            new_memory.append({
                "type": "note",
                "content": f"Smoke test: my new program '{program.name}' did not finish (timeout). I should check it.",
                "created_at": datetime.utcnow().isoformat()
            })
            self._log_event("program_smoke", author_id, {"name": program.name, "status": "timeout"})
        else:
            err = (result.get("error") or "")[:200]
            new_memory.append({
                "type": "note",
                "content": f"Smoke test: my new program '{program.name}' FAILED when run: {err}",
                "created_at": datetime.utcnow().isoformat()
            })
            self._log_event("program_smoke", author_id, {"name": program.name, "status": "error", "error": err})
        return run

    def _dedupe_goal_actions(self, actions: list) -> list:
        seen = set()
        result = []
        for kind, title in actions:
            if kind == "add":
                cleaned = self._clean_goal_title(title)
            else:
                cleaned = (title or "").strip()
                cleaned = re.split(
                    r'\[|\]|\bGOAL\s+(?:ADD|DONE|DROP|COMPLETED)\b',
                    cleaned, maxsplit=1, flags=re.I
                )[0].strip().rstrip('.,;:!?-')
            if not cleaned:
                continue
            key = (kind, " ".join(self._goal_words(cleaned)))
            if key in seen:
                continue
            seen.add(key)
            result.append((kind, cleaned))
        return result

    def _find_controlled_human(self, humans: list, ref: str):
        ref_l = (ref or "").strip().lower()
        if not ref_l:
            return None
        for h in humans:
            if h.name.lower() == ref_l:
                return h
        matches = [h for h in humans if h.name.lower().startswith(ref_l)]
        return matches[0] if len(matches) == 1 else None

    async def _apply_world_directives(self, agent: Agent, plan_reqs: list,
                                      time_plan_reqs: list, new_memory: list) -> list[dict]:
        if not plan_reqs and not time_plan_reqs:
            return []
        from app.models.models import Human
        from app.services.routine_service import build_schedule
        humans = list((await self.session.execute(
            select(Human).where(Human.controller_agent_id == agent.id, Human.alive == True)
        )).scalars().all())
        orders: list[dict] = []
        for ref, summary in plan_reqs:
            human = self._find_controlled_human(humans, ref)
            if not human:
                new_memory.append({
                    "type": "note",
                    "content": f"I tried to set a plan for '{ref}', but that human is not under my control.",
                    "created_at": datetime.utcnow().isoformat(),
                })
                continue
            plan = dict(human.strategic_plan or {})
            plan["summary"] = summary[:300]
            plan["updated_by_agent_id"] = agent.id
            plan["updated_at_minute_note"] = datetime.utcnow().isoformat()
            human.strategic_plan = plan
            self._log_event("human_plan_updated", agent.id, {
                "human_id": human.id, "human_name": human.name, "plan": summary[:200],
            })
            new_memory.append({
                "type": "plan",
                "content": f"I set the strategy for {human.name}: {summary[:160]}",
                "created_at": datetime.utcnow().isoformat(),
            })
            orders.append({"type": "plan", "human_id": human.id, "human": human.name, "summary": summary[:300]})

        for ref, spec in time_plan_reqs:
            human = self._find_controlled_human(humans, ref)
            if not human:
                new_memory.append({
                    "type": "note",
                    "content": f"I tried to set a time plan for '{ref}', but that human is not under my control.",
                    "created_at": datetime.utcnow().isoformat(),
                })
                continue
            allocation: dict[str, float] = {}
            for m in re.finditer(r'([A-Za-z_]+)\s*[=:]\s*([0-9]+(?:\.[0-9]+)?)', spec):
                allocation[m.group(1).lower()] = float(m.group(2))
            if not allocation:
                continue
            schedule = build_schedule(allocation)
            human.schedule = schedule
            self._log_event("human_schedule_updated", agent.id, {
                "human_id": human.id, "human_name": human.name,
                "allocation": allocation, "schedule": schedule,
            })
            new_memory.append({
                "type": "plan",
                "content": f"I changed {human.name}'s daily time plan: {spec[:160]}",
                "created_at": datetime.utcnow().isoformat(),
            })
            orders.append({
                "type": "time_plan", "human_id": human.id, "human": human.name,
                "allocation": allocation, "schedule": schedule,
            })
        return orders

    @staticmethod
    def _parse_kv_spec(spec: str) -> dict[str, str]:
        fields: dict[str, str] = {}
        parts = re.split(r'\s*;\s*|\s*,\s*(?=[A-Za-z_]+\s*=)', spec or '')
        for part in parts:
            if '=' not in part:
                continue
            key, value = part.split('=', 1)
            fields[key.strip().lower()] = value.strip()
        return fields

    @classmethod
    def _parse_loan_spec(cls, spec: str) -> dict:
        fields = cls._parse_kv_spec(spec)
        return {
            "lender": fields.get("lender", ""),
            "borrower": fields.get("borrower", ""),
            "resource": fields.get("resource", ""),
            "amount": fields.get("amount", "0"),
            "due_hours": fields.get("due_hours") or fields.get("hours") or fields.get("due") or "0",
            "interest": fields.get("interest") or fields.get("interest_pct") or "0",
            "title": fields.get("title", ""),
            "collateral_resource": (
                fields.get("collateral_resource") or fields.get("collateral") or ""
            ),
            "collateral_amount": fields.get("collateral_amount") or "0",
            "grace_hours": fields.get("grace_hours") or fields.get("grace") or "",
        }

    @classmethod
    def _parse_trade_spec(cls, spec: str) -> dict:
        fields = cls._parse_kv_spec(spec)
        return {
            "party_a": fields.get("from") or fields.get("party_a") or fields.get("a") or "",
            "give_resource": fields.get("give") or fields.get("give_resource") or "",
            "give_amount": fields.get("amount") or fields.get("give_amount") or "0",
            "party_b": fields.get("to") or fields.get("party_b") or fields.get("b") or "",
            "receive_resource": fields.get("receive") or fields.get("receive_resource") or "",
            "receive_amount": (
                fields.get("receive_amount") or fields.get("for_amount")
                or fields.get("want_amount") or fields.get("get_amount") or "0"
            ),
            "title": fields.get("title", ""),
        }

    @classmethod
    def _parse_contract_spec(cls, spec: str) -> dict:
        fields = cls._parse_kv_spec(spec)
        program_raw = fields.get("program_id") or fields.get("program") or fields.get("id") or ""
        parties_raw = fields.get("parties") or ""
        parties = [p.strip() for p in re.split(r'\s*,\s*|\s*&\s*|\s+and\s+', parties_raw) if p.strip()]
        if not parties:
            for key in ("party_a", "party_b"):
                if fields.get(key):
                    parties.append(fields[key].strip())
        params: dict = {}
        raw_params = fields.get("params")
        if raw_params:
            try:
                loaded = json.loads(raw_params)
                if isinstance(loaded, dict):
                    params.update(loaded)
            except (ValueError, TypeError):
                params["params"] = raw_params
        known = {
            "program_id", "program", "id", "parties", "party_a", "party_b",
            "title", "description", "params",
        }
        for key, value in fields.items():
            if key in known:
                continue
            if re.fullmatch(r'-?\d+', value or ""):
                params[key] = int(value)
            elif re.fullmatch(r'-?\d+\.\d+', value or ""):
                params[key] = float(value)
            else:
                params[key] = value
        return {
            "program_id": program_raw.strip(),
            "parties": parties,
            "title": fields.get("title", ""),
            "params": params,
        }

    async def _apply_travel_directives(self, agent: Agent, move_reqs: list[tuple[str, str]],
                                       new_memory: list) -> list[dict]:
        if not move_reqs:
            return []
        from app.models.models import Human
        from app.services.travel_service import TravelService, TravelError
        travel = TravelService(self.session)
        humans = list((await self.session.execute(
            select(Human).where(Human.controller_agent_id == agent.id, Human.alive == True)
        )).scalars().all())
        now_iso = datetime.utcnow().isoformat()
        orders: list[dict] = []
        for ref, region_ref in move_reqs:
            human = self._find_controlled_human(humans, ref)
            if not human:
                new_memory.append({
                    "type": "note",
                    "content": f"I tried to send '{ref}' to {region_ref}, but that human is not under my control.",
                    "created_at": now_iso,
                })
                orders.append({"type": "move", "ok": False, "human": ref, "error": "human not under my control"})
                continue
            region = await travel.find_region(region_ref)
            if not region:
                new_memory.append({
                    "type": "note",
                    "content": f"I tried to send {human.name} to '{region_ref}', but no such region exists.",
                    "created_at": now_iso,
                })
                orders.append({"type": "move", "ok": False, "human": human.name, "error": "region not found"})
                continue
            try:
                result = await travel.start_journey(human, region, reason=f"ordered by agent {agent.name}")
                new_memory.append({
                    "type": "plan",
                    "content": (
                        f"I sent {human.name} to {region.name} "
                        f"({result['distance_km']} km, arriving in ~{result['days']} days at minute {result['arrive_minute']})."
                    ),
                    "created_at": now_iso,
                })
                self._log_event("agent_ordered_travel", agent.id, {
                    "human_id": human.id, "human_name": human.name,
                    "to": region.name, "arrive_minute": result["arrive_minute"],
                })
                orders.append({"type": "move", "ok": True, **result})
            except (TravelError, ValueError) as e:
                new_memory.append({
                    "type": "note",
                    "content": f"I could not send {human.name} to {region.name}: {e}",
                    "created_at": now_iso,
                })
                orders.append({"type": "move", "ok": False, "human": human.name, "error": str(e)})
        return orders

    @classmethod
    def _parse_focus_spec(cls, spec: str) -> dict | None:
        """Parse 'survival | short strategy' (or 'realism: ...') for a personal goal."""
        raw = (spec or "").strip()
        if "|" in raw:
            head, tail = raw.split("|", 1)
        elif ":" in raw:
            head, tail = raw.split(":", 1)
        else:
            parts = raw.split(None, 1)
            if len(parts) < 2:
                return None
            head, tail = parts
        kind = re.sub(r'[_\-\s]+', ' ', head.strip().lower())
        if kind in ("survival", "survive"):
            kind = "survival"
        elif kind in ("realism", "increase realism"):
            kind = "realism"
        else:
            return None
        text = tail.strip().strip('"').strip()[:300]
        if not text:
            return None
        return {"kind": kind, "focus": text}

    async def _apply_focus_actions(self, agent: Agent, focus_specs: list[str],
                                   new_memory: list) -> list[dict]:
        focus_specs = focus_specs or []
        if not focus_specs:
            return []
        from app.services.personal_goal_service import PersonalGoalService
        svc = PersonalGoalService(self.session)
        results: list[dict] = []
        now_iso = datetime.utcnow().isoformat()
        for spec in focus_specs:
            parsed = self._parse_focus_spec(spec)
            if not parsed:
                new_memory.append({
                    "type": "note",
                    "content": (
                        f"I tried to set a personal goal focus with an invalid format: {spec}. "
                        f"Use [[FOCUS: survival|realism | short strategy]]."
                    ),
                    "created_at": now_iso,
                })
                results.append({
                    "action": "focus", "ok": False, "spec": spec,
                    "error": "expected 'survival|realism | short strategy'",
                })
                continue
            goal = await svc.set_focus(
                agent.id, parsed["kind"], parsed["focus"], commit=False
            )
            if goal is None:
                results.append({
                    "action": "focus", "ok": False, "kind": parsed["kind"],
                    "error": "unknown goal",
                })
                continue
            new_memory.append({
                "type": "plan",
                "content": f"I set my {parsed['kind']} goal focus: {parsed['focus']}",
                "created_at": now_iso,
            })
            results.append({
                "action": "focus", "ok": True,
                "kind": parsed["kind"], "focus": parsed["focus"],
            })
            self._log_event("agent_goal_focus_set", agent.id, {
                "kind": parsed["kind"], "focus": parsed["focus"],
            })
        return results

    @classmethod
    def _parse_news_spec(cls, spec: str) -> dict | None:
        """Parse 'headline | resource=food; sentiment=-0.5; magnitude=-0.2'."""
        raw = (spec or "").strip()
        if not raw:
            return None
        if "|" in raw:
            headline, tail = raw.split("|", 1)
        else:
            headline, tail = raw, ""
        headline = headline.strip()
        if not headline:
            return None
        fields = cls._parse_kv_spec(tail) if tail.strip() else {}
        resource = (fields.get("resource") or fields.get("market") or "").strip() or None
        try:
            sentiment = float(fields.get("sentiment") or 0.0)
        except (TypeError, ValueError):
            sentiment = 0.0
        magnitude_raw = fields.get("magnitude")
        try:
            magnitude = float(magnitude_raw) if magnitude_raw not in (None, "") else None
        except (TypeError, ValueError):
            magnitude = None
        try:
            expires_days = float(fields.get("expires_days") or 7.0)
        except (TypeError, ValueError):
            expires_days = 7.0
        return {
            "headline": headline[:500],
            "category": (fields.get("category") or "general").strip()[:40],
            "resource_type": resource,
            "sentiment": max(-1.0, min(1.0, sentiment)),
            "magnitude": magnitude,
            "expires_days": max(0.0, expires_days),
        }

    async def _apply_news_actions(self, agent: Agent, news_specs: list[str],
                                  new_memory: list) -> list[dict]:
        news_specs = news_specs or []
        if not news_specs:
            return []
        from app.services.market_service import MarketService, MarketError
        service = MarketService(self.session)
        now_iso = datetime.utcnow().isoformat()
        results: list[dict] = []
        for spec in news_specs:
            parsed = self._parse_news_spec(spec)
            if not parsed:
                new_memory.append({
                    "type": "note",
                    "content": f"I tried to publish news with an invalid format: {spec}.",
                    "created_at": now_iso,
                })
                results.append({"action": "news", "ok": False, "spec": spec,
                                "error": "expected 'headline | resource=...; sentiment=...'"})
                continue
            try:
                news = await service.publish_news(
                    **parsed, source="agent", agent_id=agent.id, commit=False,
                )
            except (MarketError, ValueError) as e:
                new_memory.append({
                    "type": "note",
                    "content": f"I could not publish news '{parsed['headline']}': {e}",
                    "created_at": now_iso,
                })
                results.append({"action": "news", "ok": False,
                                "headline": parsed["headline"], "error": str(e)})
                continue
            prices = news.get("price_at_publication") or {}
            price_text = ", ".join(
                f"{resource} {price}" for resource, price in list(prices.items())[:4]
            ) or "no markets"
            new_memory.append({
                "type": "insight",
                "content": (
                    f"I published news: {news['headline']} "
                    f"(sentiment {news['sentiment']}; prices at publication: {price_text}). "
                    f"Others will decide how to react with their orders."
                ),
                "created_at": now_iso,
            })
            self._log_event("agent_news_published", agent.id, {
                "news_id": news["id"], "headline": news["headline"],
                "resource_type": news["resource_type"],
                "price_at_publication": prices,
            })
            results.append({"action": "news", "ok": True, "news_id": news["id"],
                            "headline": news["headline"],
                            "price_at_publication": prices})
        return results

    @classmethod
    def _parse_order_spec(cls, spec: str) -> dict | None:
        """Parse 'Aya | side=sell; resource=water; quantity=2; price=1.5'."""
        if "|" not in (spec or ""):
            return None
        human_ref, tail = spec.split("|", 1)
        human_ref = human_ref.strip()
        fields = cls._parse_kv_spec(tail)
        side = (fields.get("side") or "").strip().lower()
        resource = (fields.get("resource") or "").strip()
        try:
            quantity = float(fields.get("quantity") or 0)
            price = float(fields.get("price") or fields.get("limit_price") or 0)
        except (TypeError, ValueError):
            return None
        if not human_ref or side not in ("buy", "sell") or not resource:
            return None
        if quantity <= 0 or price <= 0:
            return None
        return {"human": human_ref, "side": side, "resource": resource,
                "quantity": quantity, "price": price}

    @staticmethod
    def _parse_produce_spec(spec: str) -> dict | None:
        text = (spec or "").strip()
        if not text:
            return None
        title = ""
        body = text
        if "|" in text:
            title, body = text.split("|", 1)
            title = title.strip()
        fields: dict[str, str] = {}
        for part in body.split(";"):
            if "=" not in part:
                continue
            key, value = part.split("=", 1)
            fields[key.strip().lower()] = value.strip()
        output = fields.get("output") or fields.get("resource")
        unit = fields.get("unit") or "piece"
        try:
            quantity = float(fields.get("quantity", "1"))
        except (TypeError, ValueError):
            return None
        requirements: dict = {}
        for pair in (fields.get("requirements") or "").split(","):
            pair = pair.strip()
            if "=" not in pair:
                continue
            key, value = pair.split("=", 1)
            key, value = key.strip(), value.strip()
            if not key:
                continue
            try:
                requirements[key] = float(value)
            except ValueError:
                requirements[key] = value
        verification = [
            item.strip() for item in
            (fields.get("verify") or fields.get("verification") or "").split(",")
            if item.strip()
        ]
        if not output or not requirements or not verification:
            return None
        return {
            "title": title or f"Produce {quantity:g} {unit} {output}",
            "output_resource": output,
            "quantity": quantity,
            "unit": unit,
            "requirements": requirements,
            "verification": verification,
        }

    async def _apply_production_goals(self, agent: Agent, produce_specs: list[str],
                                      new_memory: list) -> list[dict]:
        produce_specs = produce_specs or []
        if not produce_specs:
            return []
        from app.services.production_service import ProductionService, ProductionError
        from app.core.task_spec import TaskSpecError

        service = ProductionService(self.session)
        now_iso = datetime.utcnow().isoformat()
        results: list[dict] = []
        for spec in produce_specs:
            parsed = self._parse_produce_spec(spec)
            if not parsed:
                new_memory.append({
                    "type": "note",
                    "content": (
                        "I tried to commission production with an invalid specification: "
                        f"{spec}. Use [[PRODUCE: title | output=...; quantity=...; unit=...; "
                        "requirements=key=value, ...; verify=criterion, ...]]."
                    ),
                    "created_at": now_iso,
                })
                results.append({
                    "action": "produce", "ok": False, "spec": spec,
                    "error": "expected title | output=...; quantity=...; unit=...; "
                             "requirements=k=v,...; verify=criterion,...",
                })
                continue
            try:
                goal = await service.plan_goal(
                    agent.id, parsed["output_resource"], parsed["quantity"],
                    parsed["unit"], parsed["requirements"], parsed["verification"],
                    title=parsed["title"], commit=False,
                )
            except (ProductionError, TaskSpecError, ValueError) as exc:
                new_memory.append({
                    "type": "note",
                    "content": f"I could not plan production '{parsed['title']}': {exc}",
                    "created_at": now_iso,
                })
                results.append({
                    "action": "produce", "ok": False,
                    "title": parsed["title"], "error": f"{type(exc).__name__}: {exc}",
                })
                continue
            report = goal["report"]
            results.append({
                "action": "produce", "ok": True, "goal_id": goal["id"],
                "title": goal["title"], "status": goal["status"],
                "feasible": report["feasible"],
                "ready_to_execute": report["ready_to_execute"],
                "blockers": report["blockers"],
            })
            new_memory.append({
                "type": "plan",
                "content": (
                    f"I commissioned production goal #{goal['id']} '{goal['title']}' "
                    f"({goal['output_quantity']:g} {goal['output_unit']} "
                    f"{goal['output_resource']}): feasible={report['feasible']}, "
                    f"ready={report['ready_to_execute']}"
                    + (f"; blockers: {'; '.join(report['blockers'])}"
                       if report["blockers"] else "")
                ),
                "created_at": now_iso,
            })
        return results

    async def _apply_production_execution(self, agent: Agent, goal_ids: list[int],
                                          new_memory: list) -> list[dict]:
        if not goal_ids:
            return []
        from app.models.models import ProductionGoal
        from app.services.production_service import ProductionService, ProductionError

        service = ProductionService(self.session)
        now_iso = datetime.utcnow().isoformat()
        results: list[dict] = []
        seen: set[int] = set()
        for goal_id in goal_ids:
            if goal_id in seen:
                continue
            seen.add(goal_id)
            goal = await self.session.get(ProductionGoal, goal_id)
            if goal is None:
                new_memory.append({
                    "type": "note",
                    "content": f"I tried to execute production goal #{goal_id}, but it does not exist.",
                    "created_at": now_iso,
                })
                results.append({
                    "action": "execute_production", "ok": False,
                    "goal_id": goal_id, "error": "goal not found",
                })
                continue
            if goal.controller_agent_id != agent.id:
                new_memory.append({
                    "type": "note",
                    "content": (
                        f"I tried to execute production goal #{goal_id}, but it belongs "
                        "to another controller."
                    ),
                    "created_at": now_iso,
                })
                results.append({
                    "action": "execute_production", "ok": False,
                    "goal_id": goal_id,
                    "error": "production goal belongs to another controller",
                })
                continue
            if goal.status == "verified":
                new_memory.append({
                    "type": "note",
                    "content": f"Production goal #{goal_id} is already verified.",
                    "created_at": now_iso,
                })
                results.append({
                    "action": "execute_production", "ok": True,
                    "goal_id": goal_id, "status": "verified",
                    "already_verified": True,
                })
                continue
            try:
                executed = await service.execute_goal(goal_id, commit=False)
            except (ProductionError, ValueError) as exc:
                new_memory.append({
                    "type": "note",
                    "content": (
                        f"Could not execute production goal #{goal_id}: {exc}"
                    ),
                    "created_at": now_iso,
                })
                results.append({
                    "action": "execute_production", "ok": False,
                    "goal_id": goal_id, "error": str(exc),
                })
                continue
            result_data = dict(executed.get("result") or {})
            verified = bool(result_data.get("verification_passed"))
            produced_qty = result_data.get("produced_quantity")
            status = executed.get("status") or ("verified" if verified else "failed")
            results.append({
                "action": "execute_production", "ok": True,
                "goal_id": goal_id, "title": executed.get("title"),
                "status": status, "verified": verified,
                "output_resource": executed.get("output_resource"),
                "produced_quantity": produced_qty,
                "output_unit": executed.get("output_unit"),
                "simulated_minutes": result_data.get("simulated_minutes"),
                "error": result_data.get("error"),
            })
            if verified:
                new_memory.append({
                    "type": "plan",
                    "content": (
                        f"Production goal #{goal_id} '{executed.get('title')}' "
                        f"verified: produced {produced_qty:g} "
                        f"{executed.get('output_unit')} {executed.get('output_resource')}"
                        if isinstance(produced_qty, (int, float)) else
                        f"Production goal #{goal_id} '{executed.get('title')}' verified."
                    ),
                    "created_at": now_iso,
                })
            else:
                new_memory.append({
                    "type": "note",
                    "content": (
                        f"Production goal #{goal_id} '{executed.get('title')}' ran "
                        f"but verification failed"
                        + (f": {result_data.get('error')}" if result_data.get("error") else "")
                    ),
                    "created_at": now_iso,
                })
        return results

    @staticmethod
    def _parse_delegate_spec(spec: str) -> dict | None:
        text = (spec or "").strip()
        if not text:
            return None
        title = ""
        body = text
        if "|" in text:
            title, body = text.split("|", 1)
            title = title.strip()
        fields: dict[str, str] = {}
        for part in body.split(";"):
            if "=" not in part:
                continue
            key, value = part.split("=", 1)
            fields[key.strip().lower()] = value.strip()
        client = fields.get("client")
        supplier = fields.get("supplier")
        output = fields.get("output") or fields.get("resource")
        unit = fields.get("unit") or "piece"
        if not client or not supplier or not output:
            return None
        try:
            quantity = float(fields.get("quantity", "1"))
            deadline_hours = float(fields.get("deadline_hours", "720"))
            payment_amount = float(fields.get("payment_amount", "0") or 0)
        except (TypeError, ValueError):
            return None
        requirements: dict = {}
        for pair in (fields.get("requirements") or "").split(","):
            pair = pair.strip()
            if "=" not in pair:
                continue
            key, value = pair.split("=", 1)
            key, value = key.strip(), value.strip()
            if not key:
                continue
            try:
                requirements[key] = float(value)
            except ValueError:
                requirements[key] = value
        verification = [
            item.strip() for item in
            (fields.get("verify") or fields.get("verification") or "").split(",")
            if item.strip()
        ]
        if not requirements or not verification:
            return None
        return {
            "title": title or f"Delegated production: {quantity:g} {unit} {output}",
            "client": client,
            "supplier": supplier,
            "output_resource": output,
            "quantity": quantity,
            "unit": unit,
            "requirements": requirements,
            "verification": verification,
            "deadline_hours": deadline_hours,
            "payment_resource": fields.get("payment_resource") or None,
            "payment_amount": payment_amount,
        }

    async def _apply_production_delegations(self, agent: Agent, delegate_specs: list[str],
                                            new_memory: list) -> list[dict]:
        delegate_specs = delegate_specs or []
        if not delegate_specs:
            return []
        from sqlalchemy import select as sa_select
        from app.models.models import Agent as AgentModel
        from app.services.contract_service import ContractService, ContractError
        from app.services.ledger_service import LedgerError
        service = ContractService(self.session)
        now_iso = datetime.utcnow().isoformat()
        results: list[dict] = []
        for spec in delegate_specs:
            parsed = self._parse_delegate_spec(spec)
            if not parsed:
                new_memory.append({
                    "type": "note",
                    "content": (
                        "I tried to delegate production with an invalid specification: "
                        f"{spec}. Use [[DELEGATE: title | client=...; supplier=...; "
                        "output=...; quantity=...; unit=...; requirements=k=v,...; "
                        "verify=criterion,...; deadline_hours=...; payment_resource=...; "
                        "payment_amount=...]]."
                    ),
                    "created_at": now_iso,
                })
                results.append({"action": "delegate", "ok": False, "spec": spec,
                                "error": "invalid DELEGATE marker"})
                continue
            supplier_ref = str(parsed["supplier"]).strip()
            supplier_id: int | None = None
            if supplier_ref.isdigit():
                supplier_id = int(supplier_ref)
            else:
                agent_rows = list((await self.session.execute(
                    sa_select(AgentModel)
                )).scalars().all())
                for candidate in agent_rows:
                    if candidate.name.lower() == supplier_ref.lower() or \
                            candidate.name.lower().startswith(supplier_ref.lower()):
                        supplier_id = candidate.id
                        break
            if supplier_id is None:
                results.append({"action": "delegate", "ok": False,
                                "error": f"supplier controller '{supplier_ref}' not found"})
                new_memory.append({
                    "type": "note",
                    "content": f"I could not delegate production: supplier '{supplier_ref}' not found.",
                    "created_at": now_iso,
                })
                continue
            try:
                contract = await service.create_production_contract(
                    agent.id, parsed["client"], supplier_id,
                    parsed["output_resource"], parsed["quantity"], parsed["unit"],
                    parsed["requirements"], parsed["verification"],
                    title=parsed["title"], deadline_hours=parsed["deadline_hours"],
                    payment_resource=parsed["payment_resource"],
                    payment_amount=parsed["payment_amount"],
                )
            except (ContractError, LedgerError, ValueError) as exc:
                results.append({"action": "delegate", "ok": False,
                                "title": parsed["title"],
                                "error": f"{type(exc).__name__}: {exc}"})
                new_memory.append({
                    "type": "note",
                    "content": f"I could not delegate '{parsed['title']}': {exc}",
                    "created_at": now_iso,
                })
                continue
            results.append({
                "action": "delegate", "ok": True,
                "agreement_id": contract["agreement_id"],
                "status": contract["status"], "title": parsed["title"],
                "goal_id": contract.get("goal_id"),
            })
            new_memory.append({
                "type": "plan",
                "content": (
                    f"I proposed delegated production contract #{contract['agreement_id']} "
                    f"'{parsed['title']}' to controller #{supplier_id}; status={contract['status']}"
                ),
                "created_at": now_iso,
            })
        return results

    async def _apply_market_orders(self, agent: Agent, order_specs: list[tuple[str, str]],
                                   new_memory: list) -> list[dict]:
        order_specs = order_specs or []
        if not order_specs:
            return []
        from app.models.models import Human
        from app.services.market_service import MarketService, MarketError
        humans = list((await self.session.execute(
            select(Human).where(Human.controller_agent_id == agent.id, Human.alive == True)
        )).scalars().all())
        service = MarketService(self.session)
        now_iso = datetime.utcnow().isoformat()
        results: list[dict] = []
        for human_ref, tail in order_specs:
            parsed = self._parse_order_spec(f"{human_ref} | {tail}")
            if not parsed:
                new_memory.append({
                    "type": "note",
                    "content": f"I tried to place a market order with an invalid format: {human_ref} | {tail}.",
                    "created_at": now_iso,
                })
                results.append({"action": "order", "ok": False,
                                "error": "expected 'human | side=buy|sell; resource=...; quantity=...; price=...'"})
                continue
            human = self._find_controlled_human(humans, parsed["human"])
            if not human:
                new_memory.append({
                    "type": "note",
                    "content": f"I tried to trade as '{parsed['human']}', but that human is not under my control.",
                    "created_at": now_iso,
                })
                results.append({"action": "order", "ok": False,
                                "human": parsed["human"], "error": "human not under my control"})
                continue
            try:
                order = await service.place_order(
                    agent.id, human.id, parsed["resource"], parsed["side"],
                    parsed["quantity"], parsed["price"], commit=False,
                )
            except (MarketError, ValueError) as e:
                new_memory.append({
                    "type": "note",
                    "content": f"I could not place a market order for {human.name}: {e}",
                    "created_at": now_iso,
                })
                results.append({"action": "order", "ok": False,
                                "human": human.name, "error": str(e)})
                continue
            trades = order.get("trades") or []
            trade_text = (
                ", ".join(f"{t['quantity']} @ {t['price']}" for t in trades)
                if trades else "resting in the order book"
            )
            new_memory.append({
                "type": "plan",
                "content": (
                    f"I placed a {order['side']} market order for {human.name}: "
                    f"{order['quantity']} {order['resource']} at {order['limit_price']} "
                    f"({order['status']}; {trade_text})."
                ),
                "created_at": now_iso,
            })
            self._log_event("agent_market_order", agent.id, {
                "order_id": order["id"], "human_id": human.id,
                "side": order["side"], "resource": order["resource"],
                "status": order["status"], "trades": len(trades),
            })
            results.append({"action": "order", "ok": True, **order})
        return results

    async def _apply_contract_actions(self, agent: Agent, loan_specs: list[str],
                                      sign_ids: list[int], repay_ids: list[int],
                                      new_memory: list,
                                      trade_specs: list[str] | None = None,
                                      contract_specs: list[str] | None = None) -> list[dict]:
        trade_specs = trade_specs or []
        contract_specs = contract_specs or []
        if not loan_specs and not sign_ids and not repay_ids and not trade_specs and not contract_specs:
            return []
        from app.services.contract_service import ContractService, ContractError
        from app.services.ledger_service import LedgerError
        svc = ContractService(self.session)
        results: list[dict] = []
        now_iso = datetime.utcnow().isoformat()

        for spec in contract_specs:
            fields = self._parse_contract_spec(spec)
            try:
                if not fields["program_id"]:
                    raise ValueError("program_id is required")
                program_id = int(fields["program_id"])
                result = await svc.create_program_contract(
                    agent.id, program_id, fields["parties"],
                    fields["title"], params=fields["params"],
                )
                params_text = f" params={fields['params']}" if fields["params"] else ""
                new_memory.append({
                    "type": "plan",
                    "content": (
                        f"I proposed program contract #{result['agreement_id']} for program {program_id} "
                        f"({fields['title'] or 'untitled'}): status {result['status']}{params_text}."
                        + (f" Error: {result['error']}" if result.get("error") else "")
                    ),
                    "created_at": now_iso,
                })
                results.append({"action": "contract", **result})
                self._log_event("agent_program_contract_proposed", agent.id, {
                    "agreement_id": result["agreement_id"],
                    "program_id": program_id,
                    "status": result["status"],
                })
            except (ContractError, LedgerError, ValueError) as e:
                new_memory.append({
                    "type": "note",
                    "content": f"My program contract proposal failed: {e}",
                    "created_at": now_iso,
                })
                results.append({"action": "contract", "ok": False, "error": str(e)})

        for spec in trade_specs:
            fields = self._parse_trade_spec(spec)
            try:
                give_amount = float(fields["give_amount"])
                receive_amount = float(fields["receive_amount"])
                result = await svc.create_trade(
                    agent.id, fields["party_a"], fields["give_resource"], give_amount,
                    fields["party_b"], fields["receive_resource"], receive_amount,
                    fields["title"],
                )
                new_memory.append({
                    "type": "plan",
                    "content": f"I proposed trade #{result['agreement_id']} ({fields['title']}): status {result['status']}.",
                    "created_at": now_iso,
                })
                results.append({"action": "trade", **result})
                self._log_event("agent_trade_proposed", agent.id, {
                    "agreement_id": result["agreement_id"], "status": result["status"],
                })
            except (ContractError, LedgerError, ValueError) as e:
                new_memory.append({
                    "type": "note",
                    "content": f"My trade proposal failed: {e}",
                    "created_at": now_iso,
                })
                results.append({"action": "trade", "ok": False, "error": str(e)})

        for spec in loan_specs:
            fields = self._parse_loan_spec(spec)
            try:
                amount = float(fields["amount"])
                due_hours = float(fields["due_hours"])
                interest = float(fields["interest"] or 0)
                collateral_resource = fields.get("collateral_resource") or None
                collateral_amount = float(fields.get("collateral_amount") or 0)
                grace_hours = (
                    float(fields["grace_hours"]) if fields.get("grace_hours") else None
                )
                result = await svc.create_loan(
                    agent.id, fields["lender"], fields["borrower"], fields["resource"],
                    amount, due_hours, interest, fields["title"],
                    collateral_resource=collateral_resource,
                    collateral_amount=collateral_amount,
                    grace_hours=grace_hours,
                )
                collateral_note = (
                    f" with collateral {collateral_amount:g} {collateral_resource}"
                    if collateral_resource else ""
                )
                new_memory.append({
                    "type": "plan",
                    "content": (
                        f"I proposed loan agreement #{result['agreement_id']} ({fields['title']})"
                        f"{collateral_note}: status {result['status']}."
                    ),
                    "created_at": now_iso,
                })
                results.append({"action": "loan", **result})
                self._log_event("agent_loan_proposed", agent.id, {
                    "agreement_id": result["agreement_id"], "status": result["status"],
                })
            except (ContractError, LedgerError, ValueError) as e:
                new_memory.append({
                    "type": "note",
                    "content": f"My loan proposal failed: {e}",
                    "created_at": now_iso,
                })
                results.append({"action": "loan", "ok": False, "error": str(e)})

        for aid in sign_ids:
            try:
                result = await svc.sign(aid, agent.id)
                note = f"I signed agreement #{aid}; status is now {result['status']}."
                if result.get("error"):
                    note += f" Error: {result['error']}"
                new_memory.append({
                    "type": "plan",
                    "content": note,
                    "created_at": now_iso,
                })
                results.append({"action": "sign", **result})
                self._log_event("agent_agreement_signed", agent.id, {
                    "agreement_id": aid, "status": result["status"],
                })
            except (ContractError, LedgerError) as e:
                new_memory.append({
                    "type": "note",
                    "content": f"I could not sign agreement #{aid}: {e}",
                    "created_at": now_iso,
                })
                results.append({"action": "sign", "ok": False, "agreement_id": aid, "error": str(e)})

        for aid in repay_ids:
            try:
                result = await svc.repay(aid, agent.id)
                new_memory.append({
                    "type": "plan",
                    "content": f"I repaid loan agreement #{aid}.",
                    "created_at": now_iso,
                })
                results.append({"action": "repay", **result})
                self._log_event("agent_loan_repaid", agent.id, {"agreement_id": aid})
            except (ContractError, LedgerError) as e:
                new_memory.append({
                    "type": "note",
                    "content": f"I could not repay agreement #{aid}: {e}",
                    "created_at": now_iso,
                })
                results.append({"action": "repay", "ok": False, "agreement_id": aid, "error": str(e)})
        return results

    async def _append_memory(self, agent: Agent, entries: list[dict]) -> None:
        if not entries:
            return
        existing = {(m.get("type"), m.get("content")) for m in (agent.memory or []) if isinstance(m, dict)}
        memory = list(agent.memory or [])
        for entry in entries:
            if (entry.get("type"), entry.get("content")) in existing:
                continue
            memory.append(entry)
            existing.add((entry.get("type"), entry.get("content")))
        limit = max(1, int(getattr(settings, "memory_limit", 120)))
        latest_scratch = next(
            (m for m in reversed(memory)
             if isinstance(m, dict) and m.get("type") == "scratchpad"),
            None,
        )
        latest_strategy = next(
            (m for m in reversed(memory)
             if isinstance(m, dict) and m.get("type") == "strategy"),
            None,
        )
        regular = [
            m for m in memory
            if m is not latest_scratch and m is not latest_strategy
        ]
        trimmed = regular[-limit:]
        if latest_strategy is not None:
            trimmed.append(latest_strategy)
        if latest_scratch is not None:
            trimmed.append(latest_scratch)
        agent.memory = trimmed

    async def _real_mentions(self, content: str) -> list[str]:
        if not content:
            return []
        agents = await self.list_agents()
        found = set()
        for a in agents:
            if re.search(r'\b' + re.escape(a.name) + r'\b', content, re.IGNORECASE):
                found.add(a.name)
        
        first_counts: dict[str, int] = {}
        first_to_agent: dict[str, str] = {}
        for a in agents:
            first = a.name.split()[0].lower()
            first_counts[first] = first_counts.get(first, 0) + 1
            first_to_agent.setdefault(first, a.name)
        for first, agent_name in first_to_agent.items():
            if agent_name in found or first_counts[first] > 1:
                continue
            if re.search(r'\b' + re.escape(first) + r'\b', content, re.IGNORECASE):
                found.add(agent_name)
        return sorted(found)
    
    async def _check_mentioned_agents(self, content: str) -> list[str]:
        if not content:
            return []
        
        real = {a.name.lower() for a in await self.list_agents()}
        fake = self._detect_fake_names(content, real)
        
        if fake:
            logger.warning(f"Message mentions non-existent agent(s): {sorted(fake)}")
        
        return sorted(fake)
    
    def _detect_fake_names(self, content: str, real_names: set[str]) -> set[str]:
        fake = set()
        for m in re.finditer(r'\b(Agent[_ ]?)\d+\b', content):
            fake.add(m.group(0))
        for m in re.finditer(r'\b([A-Z][a-z]+) ([A-Z][a-z]+)\b', content):
            full = f"{m.group(1)} {m.group(2)}"
            if full.lower() in real_names:
                continue
            if m.group(1) in FIRST_NAMES:
                fake.add(full)
        return fake
    
    async def _is_duplicate(self, content: str, limit: int = 5, threshold: float = 0.75) -> bool:
        if not content:
            return True
        recent = await self._get_recent_messages(0, limit=limit)
        needle = self._normalize_for_dedup(content)
        if not needle:
            return True
        for msg in recent:
            prev = self._normalize_for_dedup(msg.content or "")
            if prev and SequenceMatcher(None, needle, prev).ratio() >= threshold:
                return True
            if self._code_similar(content, msg.content or ""):
                return True
        return False

    def _normalize_for_dedup(self, text: str) -> str:
        t = text.lower().strip()
        while True:
            match = re.match(r'^\[[^\]]*\]\s*:?\s*', t)
            if not match:
                break
            t = t[match.end():].strip()
        t = re.sub(
            r'^(?:proposed|here is|here\'s|below is|this is|the|let\'s)?[^\n]{0,90}?[-–—]\s*',
            '',
            t
        )
        t = re.sub(r"['\"]", "", t)
        t = re.sub(r'\s+', ' ', t).strip()
        return t
    
    def _clean_prefixes(self, response: str) -> str:
        text = response.strip()
        patterns = [
            # Exempt action markers ([GOAL ADD], [[RUN_PROGRAM: 5]], [[EDIT_PROGRAM: 7]],
            # [[INSIGHT: ...]], [[NEXT AGENT ...]], [[CREATE_PROGRAM]]) from prefix-
            # stripping. The keyword may sit after an extra '[' (double brackets) and is
            # often followed by '_' (RUN_PROGRAM), so match it anywhere inside the
            # brackets with a permissive suffix instead of a plain \b.
            re.compile(
                r'^\[(?![^\]]*?(?:GOAL|RUN|EDIT|FIX|UPDATE|REPAIR|INSIGHT|NEXT|'
                r'CREATE|EXECUTE|PRODUCE|DELEGATE|SCRATCHPAD|GROUP|BUILD|ORDER|'
                r'NEWS|MOVE|TRAVEL|FOCUS|PLAN|TIME|LOAN|TRADE|CONTRACT|SIGN|'
                r'REPAY)(?:[_:\s\]\[-]|$))([^\]]+)\]:?\s*'
            ),
            re.compile(r'^(Agent[_ ]?\d+):\s*'),
            re.compile(r'^([A-Z][a-z]+(?: [A-Z][a-z]+)?):\s*'),
        ]
        while True:
            stripped = False
            for pat in patterns:
                m = pat.match(text)
                if m:
                    text = text[m.end():].strip()
                    stripped = True
                    break
            if not stripped:
                break
        text = re.sub(
            r'\[(?!PRIVATE\b)(?!WEB\s*SEARCH\b)[A-Z][A-Za-z .\'\-]{0,40}\]:',
            '',
            text
        )
        return text.strip()
    
    def _extract_program_block(self, text: str) -> tuple[str, dict | None]:
        strict = re.compile(
            r'\[\[?\s*CREATE[_\s]*PROGRAM\s*\]\]?\s*(.*?)\s*\[\[?\s*END\s*\]\]?',
            re.S | re.IGNORECASE
        )
        match = strict.search(text)
        if match:
            program = self._parse_program_fields(match.group(1))
            return self._strip_trailing_end(strict.sub('', text)).strip(), program

        lines = text.splitlines()
        code_idx = None
        for i, line in enumerate(lines):
            if re.match(r'^\s*Code\s*:', line, re.I):
                code_idx = i
                break
        if code_idx is not None:
            before = "\n".join(lines[:code_idx])
            name = self._field_value("Name", before)
            purpose = self._field_value("Purpose", before)
            if name is not None or purpose is not None:
                block_start = 0
                for i, line in enumerate(lines):
                    if re.match(r'^\s*(?:Name|Purpose)\s*:', line, re.I):
                        block_start = i
                        break
                if block_start > 0:
                    head = lines[0].strip()
                    if name is None and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', head):
                        name = head
                        block_start = 0
                code_lines = []
                end_idx = None
                for j in range(code_idx + 1, len(lines)):
                    if re.match(r'^\s*\[+?\s*END\s*\]+\s*$', lines[j], re.I):
                        end_idx = j
                        break
                    code_lines.append(lines[j])
                code = "\n".join(code_lines).strip()
                if code:
                    program = {
                        "type": "create_program",
                        "name": (name or "UnnamedProgram")[:80],
                        "purpose": self._sane_purpose(purpose),
                        "code": code
                    }
                    keep_after = end_idx + 1 if end_idx is not None else len(lines)
                    clean = "\n".join(lines[:block_start] + lines[keep_after:])
                    return self._strip_trailing_end(clean).strip(), program
        return self._strip_trailing_end(text).strip(), None

    def _parse_program_fields(self, block: str) -> dict | None:
        name_m = re.search(r'^\s*Name\s*:\s*(.+)$', block, re.M | re.I)
        purpose_m = re.search(r'^\s*Purpose\s*:\s*(.+)$', block, re.M | re.I)
        code_m = re.search(r'^\s*Code\s*:\s*(.*)$', block, re.S | re.M | re.I)
        code = code_m.group(1).strip() if code_m else ""
        if not code:
            return None
        return {
            "type": "create_program",
            "name": (name_m.group(1).strip() if name_m else "UnnamedProgram")[:80],
            "purpose": self._sane_purpose(purpose_m.group(1) if purpose_m else None),
            "code": code
        }

    def _field_value(self, field: str, block: str) -> str | None:
        m = re.search(rf'^\s*{re.escape(field)}\s*:\s*(.*)$', block, re.M | re.I)
        value = m.group(1).strip() if m else None
        return value or None

    def _strip_trailing_end(self, text: str) -> str:
        return re.sub(r'\s*\[+?\s*END\s*\]+\s*$', '', text, flags=re.I)

    def _extract_program_from_text(self, text: str) -> tuple[str, dict | None]:
        leftover, program = self._extract_program_block(text)
        if not program:
            leftover, code = self._extract_fenced_code(leftover)
            if code:
                program = self._program_from_code(code, leftover)
        return leftover, program

    def _code_problem(self, code: str) -> str | None:
        code = (code or "").strip()
        if not code:
            return "empty code"
        try:
            compile(code, "<program>", "exec")
        except SyntaxError as e:
            message = f"{e.msg} (line {e.lineno})" if e.lineno else e.msg
            return f"syntax error: {message}"
        if len(code) < 60:
            return "incomplete stub"
        if self._is_unbalanced(code):
            return "unbalanced brackets"
        if re.search(r'[\(\[{,:=\+\-\*\/%|&<>]\s*$', code):
            return "truncated"
        if self._is_recursive_stub(code):
            return "recursive stub"
        return None

    def _sane_purpose(self, purpose: str | None) -> str:
        purpose = (purpose or "").strip()
        if not re.search(r'[A-Za-z0-9\u0400-\u04FF]', purpose):
            return ""
        return purpose[:200]

    def _is_unbalanced(self, code: str) -> bool:
        stripped = re.sub(r'#.*', '', code)
        stripped = re.sub(r'"(?:[^"\\]|\\.)*"', '""', stripped)
        stripped = re.sub(r"'(?:[^'\\]|\\.)*'", "''", stripped)
        for open_ch, close_ch in (('(', ')'), ('[', ']'), ('{', '}')):
            if stripped.count(open_ch) != stripped.count(close_ch):
                return True
        return False

    def _is_recursive_stub(self, code: str) -> bool:
        def_m = re.search(r'^\s*def\s+([A-Za-z_]\w*)\s*\(', code, re.M)
        if not def_m:
            return False
        fname = def_m.group(1)
        if not re.search(rf'^\s*{re.escape(fname)}\s*\(', code, re.M):
            return False
        body_lines = [l for l in code.splitlines() if l.strip() and not l.strip().startswith('#')]
        return len(body_lines) <= 5

    def _has_unclosed_fence(self, text: str) -> bool:
        return text.count('```') % 2 == 1

    def _extract_fenced_code(self, text: str) -> tuple[str, str | None]:
        fence_re = re.compile(r'```[ \t]*(?:python)?[ \t]*\r?\n(.*?)```', re.S | re.I)
        code = None
        for m in fence_re.finditer(text):
            candidate = m.group(1).strip()
            if candidate:
                code = code or candidate
        if not code:
            return text.strip(), None
        return fence_re.sub('', text).strip(), code

    def _program_from_code(self, code: str, prose: str) -> dict:
        normalized = code.strip()
        def_match = re.search(r'\bdef\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(', normalized)
        name = def_match.group(1) if def_match else "UnnamedProgram"
        prose = prose.strip()
        if not prose:
            purpose = "Python script requested in the conversation."
        else:
            purpose = prose.splitlines()[0][:160]
        return {
            "type": "create_program",
            "name": name[:80],
            "purpose": self._sane_purpose(purpose),
            "code": normalized
        }

    def _code_blocks(self, text: str) -> list[str]:
        fence_re = re.compile(r'```[ \t]*(?:python)?[ \t]*\r?\n(.*?)```', re.S | re.I)
        return [m.group(1).strip() for m in fence_re.finditer(text) if m.group(1).strip()]

    def _code_similar(self, a: str, b: str) -> bool:
        ca, cb = self._code_blocks(a), self._code_blocks(b)
        if not ca or not cb:
            return False
        for x in ca:
            for y in cb:
                if len(x) > 20 and SequenceMatcher(None, x, y).ratio() >= 0.9:
                    return True
        return False

    def _clean_code(self, code: str) -> str:
        """Normalize a program body so whitespace/comment diffs don't hide clones."""
        out = []
        for line in (code or "").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            out.append(line)
        return "\n".join(out)

    async def _has_identical_program(self, code: str, name: str = "") -> Program | None:
        result = await self.session.execute(
            select(Program)
            .options(selectinload(Program.author))
            .order_by(Program.created_at.desc())
            .limit(25)
        )
        needle = self._clean_code(code)
        needle_name = name.strip().lower()
        for existing in result.scalars().all():
            if not existing:
                continue
            ratio = SequenceMatcher(None, needle, self._clean_code(existing.code.strip())).ratio()
            existing_name = (existing.name or "").strip().lower()
            name_ratio = SequenceMatcher(None, needle_name, existing_name).ratio()
            same_family = bool(needle_name and existing_name) and (
                name_ratio >= 0.5 or
                any(k in needle_name for k in (
                    "calc", "calcul", "valid", "ethic", "audit", "fair",
                    "convert", "generator", "add", "tool")) and
                any(k in existing_name for k in (
                    "calc", "calcul", "valid", "ethic", "audit", "fair",
                    "convert", "generator", "add", "tool"))
            )
            if ratio >= 0.95 or (ratio >= 0.4 and same_family):
                return existing
        return None
    
    async def _get_recent_messages(self, agent_id: int, limit: int = 14) -> list[Message]:
        result = await self.session.execute(
            select(Message)
            .options(selectinload(Message.sender))
            .order_by(Message.created_at.desc())
            .limit(limit)
        )
        return list(reversed(result.scalars().all()))
