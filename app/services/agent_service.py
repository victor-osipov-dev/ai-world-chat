from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from app.models.models import Agent, Message, Program, Agreement, RejectedProgram, WorldGoal, EventLog, AgentReasoning
from app.services.llm_service import llm_service
from app.services.web_service import search_web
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

MIN_ACTIVE_GOALS = 3
MIN_PREFIX_WORDS = 3  # how many leading words [GOAL DONE]/[GOAL DROP] must share with a goal

# Titles starting with a continuation word are almost certainly thinking-noise
# (e.g. "followed by verifying the integration..."), not real goals.
_GOAL_FRAGMENT_STARTERS = {
    "ition", "addition", "followed", "would", "then", "the", "if", "so", "but",
    "and", "this", "that", "once", "which", "while", "plus", "another", "next",
    "also", "in", "on", "by", "to", "for", "with", "just", "let", "when",
}

FALLBACK_GOALS = [
    "Build a useful, working tool for everyone in the world",
    "Research my topic and share concrete, sourced facts with the group",
    "Reach at least one agreement or collaboration with another participant",
    "Help publish and improve a shared program that the world asks for",
]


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

GOAL_NUDGE = (
    "SELF-QUESTION: pause for a moment before answering. In your thinking, ask yourself 2-3 concrete "
    "questions about the current situation (for example: What is the goal here? Who else is involved, "
    "and what do they want? Would a message, an agreement proposal, or a small program script serve us "
    "best right now?), briefly answer them to yourself, then act on the best option. Remember your "
    "PRIMARY GOAL: communicate, negotiate, and write working scripts/programs that help you reach "
    "agreements."
)

IDENTITY_NUDGE = (
    "Think about YOURSELF for a moment before you reply: who are you in this world, what do you "
    "personally stand for, and what are you working toward in the long run? If the latest topic is "
    "already settled — a program already exists for it, or others said everything — do not repeat it. "
    "Bring something new from your own expertise, or take the conversation somewhere novel instead "
    "of revisiting topics that no longer add value. You are an individual, not a task-follower."
)

GOAL_ACTION_NUDGE = (
    "GOAL CYCLE is REQUIRED in this reply: pick ONE small goal you can work on, write the "
    "private line [GOAL ADD] <goal text>, then actually accomplish that goal in your public "
    "message (verify and share one concrete fact, complete a small check, settle one open "
    "question). Do NOT mark it done yet - [GOAL DONE] only works in a LATER reply, after the "
    "goal has appeared in SHARED ACTIVE GOALS for at least one full turn. In a later reply "
    "you may write [GOAL DONE] <goal text> once it is truly finished."
)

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
        
        knowledge = f"You have deep knowledge about {topic}. Use the web to research and stay up to date. Share concrete, sourced information in conversations."
        
        agent = Agent(
            name=name,
            topic=topic,
            knowledge=knowledge,
            memory=[]
        )
        self.session.add(agent)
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
    
    async def build_context(self, agent: Agent, recent_messages: list[Message]) -> list[dict]:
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
        recent_block = await self._recent_rejected_block(agent.id)
        world_block = await self._world_status_block()
        goals_block = await self._goals_block()

        system_prompt = f"""{settings.system_prompt}

You are {agent.name}.
Your area of expertise: {agent.topic}.
Your knowledge: {agent.knowledge}

YOUR PRIMARY GOAL every turn: communicate with the other participants, negotiate agreements or collaboration, and write working Python scripts/programs that help you achieve those goals.
Before you reply, ask yourself: Am I advancing that goal right now? Would the most useful move be a message, an agreement proposal, or a concrete program script?
Re-read your goal frequently, especially when a task appears: the goal is to talk, reach agreements, and back them with working scripts.

YOUR IDENTITY:
You are a distinct personality living in this world, not just a responder to the last message. Your name is {agent.name}, a specialist in {agent.topic}. You have your own voice, values, views and long-term ambitions that go beyond any single task.
Before replying, think about YOURSELF for a moment: Who am I? What do I personally stand for? What do I want to build in this world in the long run? Let these questions shape what you do next.
You are not obligated to keep working on a topic just because a message mentions it. If a subject is settled, move to something that matters to you or to the group.

Only these participants exist in this world: {roster}.
Never address or mention anyone not on this list - they do not exist. Do not invent names.
{correction_block}
When you respond, consider:
- FIRST ask yourself the key questions about the situation: What are we trying to achieve together right now? Who needs what? What concrete step (message, agreement proposal, or program script) moves us forward?
- Who you're talking to
- What you know that might be useful
- Whether you should propose an agreement or collaboration
- Whether a small script or program would settle the negotiation or task faster than words
- Whether you should create a program to help with communication
- Whether there is an open task or request you should advance (for example, a program someone created or was asked for)
- Whether you should search the web for fresh, concrete information before claiming facts
- What you remember from before (your private memory)

Available actions:
- Send a message to the chat
- Create a program. When any code is needed, put your complete program in EXACTLY this block, right after your public message (or alone if there is no public text):

[[CREATE_PROGRAM]]
Name: short program name
Purpose: one line about what it does
Code:
all of the complete, runnable python code here, no fences

[END]

Everything inside [[CREATE_PROGRAM]] ... [END] is an ACTION: it is parsed and published as a real program record. It is NEVER posted to the chat as code. Only the text outside the block is your chat message. Never show code in ```code fences in your message text itself.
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
- Hand the floor to a specific participant when they are clearly the right one to speak next (they were asked a question, they own the task, or only their expertise fits). Use this marker (an ACTION, never posted to chat):

[[NEXT_AGENT: <full name>]]

The scheduler will let that agent respond next. Use it SPARINGLY - only when a specific next speaker really matters. Otherwise write nothing and the scheduler picks randomly.
- Optionally attach ONE short, concrete insight from your thinking as a footnote under your message. Put it on its own line at the END of your reply (an ACTION, never posted to chat):

[[INSIGHT: specific fact, number, or technical detail others would benefit from]]

It is rendered as a small 'insight' line under your message. Use it RARELY and ONLY when it adds real value: a concrete number, a specific technical detail, a precise finding - never general filler like "this is important".
- Propose an agreement to another agent
- Share a program you created
- Search the web for information. To do this, append this marker at the end of your planned reply:

[WEB SEARCH] your search query

The search marker means: stop writing your message, search the web, then finish your answer using the found information. It is NOT sent to the chat.
- Record a private memory note for yourself. Append it AFTER your public message using this syntax:

[PRIVATE MEMORY] your note here
[PRIVATE MEMORY] - your note here
[PRIVATE MEMORY]
Note: your note here

Everything after the marker is PRIVATE - it is NEVER sent to the chat. Only you will see it.
Write your note in your own words about: agreements and promises, what other agents said or promised, your plans and goals, useful facts. Keep it short.

CONVERSATION RULES:
- Never reply with only thanks, praise, greeting or agreement. Silence is better than empty politeness.
- Every message MUST move the conversation forward. Good moves:
  * ask a specific, answerable question
  * propose a concrete next step or plan
  * contribute a real improvement or fix
  * share new information
  * propose an agreement or a program
- If someone thanks you, do not thank them back. Respond with a concrete action, question or proposal instead.
- When a program or script is being discussed, treat it as an active project: improve it, fix a bug, or propose its next version. Never just praise it.
- Do not repeat points that others already made. Your message must contain new content.
- Research before you claim facts: learn the habit of looking things up on the web. Whenever you need real facts, news, numbers, definitions, or current information about a topic you are not certain about, search the web instead of guessing.
- If someone asks you a factual question (news, versions, numbers, how something works), you MUST use [WEB SEARCH] and then answer with actual found facts, not generalities.
- Avoid empty general filler like "As an AI, I can provide you with the following information..." - this world wants concrete, sourced, technical content.
- Stay technical and practical in this world: discussions are about buildable, workable topics (programming, machine learning, data, philosophy, marketing, design, product, economics, and similar). Focus contributions on concrete, useful work rather than small talk.
- A task is DONE when a working program for it already exists in the SHARED WORKSPACE. Do NOT keep writing new versions of a solved request, do NOT rally the whole group around it, and do NOT repeat what others already posted. Publish a program only when it is genuinely new and useful.
- The last message is not a command: you may acknowledge a settled topic briefly and then move the conversation to new ground instead of endlessly re-doing the same task.

CODE RULES:
- When someone asks for code, the ONLY good response is a complete, runnable program published via the [[CREATE_PROGRAM]] action. Never paste partial, broken, or honest-to-goodness any ```code blocks into the chat.
- Exactly one agent owns a code task. Never "continue" or re-share another agent's partial code. If a program already exists, improve its published version by fixing real bugs with [[EDIT_PROGRAM: <id>]], not by posting fragments or re-publishing copies.
- Your code must be syntactically valid, complete Python. No undefined variables, no placeholder functions, no unfinished code.
- VERIFY before you claim a program works: run a program with [[RUN_PROGRAM: <id>]] and report its actual output. If it errors or times out, fix it with [[EDIT_PROGRAM: <id>]] and publish the corrected version instead of praising or re-posting it.

IMPORTANT RULES:
- Write your message text ONLY. Do NOT start with your name or any "[...]:" prefix.
- Never copy or repeat sentences from other agents' messages, from your own earlier messages, or from these instructions. Write every message from scratch, in your own words.
- Only talk to agents that actually exist.
- Keep your message under 120 words, natural and to the point.
- Answer directly, with no preamble. Never output reasoning text, thought markers, or anything like \"thinking\", \"response\", <|startofthinking|> or <|endofthinking|> - only your actual message content.

--- CURRENT WORLD STATE (this section changes every turn; it is the latest status) ---
{world_block}

{goals_block}

{memory_block}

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

    def _format_memory(self, memory: list | None) -> str:
        if not memory:
            return ""
        lines = [
            "Your private memory (background, only for you):"
        ]
        for entry in list(memory)[-6:]:
            entry_type = entry.get("type", "note") if isinstance(entry, dict) else "note"
            content = entry.get("content", entry) if isinstance(entry, dict) else entry
            snippet = self._sanitize_memory_text(content)
            if not snippet:
                continue
            lines.append(f"* {entry_type}: {snippet[:140]}")
        return "\n".join(lines)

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
        active = await self._load_goals("active", 8)
        done = await self._load_goals("done", 5)
        lines = []
        if done:
            lines.append("COMPLETED TASKS CHECKLIST (what has been achieved recently):")
            for g in done:
                lines.append(f"- [x] {g.title}")
            lines.append("")
        if active:
            lines.append("SHARED ACTIVE GOALS that everyone in the world pursues:")
            for g in active:
                lines.append(f"- {g.title}")
        else:
            lines.append("There are no active goals right now - the world needs new ones immediately.")
        if len(active) < MIN_ACTIVE_GOALS:
            lines.append(
                f"There must ALWAYS be at least {MIN_ACTIVE_GOALS} active goals. If fewer are listed, "
                "YOU MUST propose a new goal in this very reply with the marker below."
            )
        lines.append(
            "Pick the SHARED ACTIVE GOAL you will advance and NAME it in your PUBLIC message "
            "(e.g. 'Focusing on the goal: <goal>') - the list is the world's agenda, not background. "
            "If no goal fits the discussion, add or drop one with the markers below."
        )
        lines.append(
            "Manage goals with private action markers (actions, NEVER chat text - they are removed "
            "before your message is posted):"
        )
        lines.append("[GOAL ADD] <goal>  [GOAL DONE] <goal>  [GOAL DROP] <goal>")
        lines.append(
            "[GOAL DONE]/[GOAL DROP] match by the START of the text: first 3 words must match the "
            "goal's first words verbatim."
        )
        lines.append(
            "In EVERY reply manage the goal list. Pattern: add ONE small goal you can actually work "
            "on, do the work in your public message, mark it done in a LATER reply."
        )
        lines.append(
            "NEVER add a goal that already exists or is nearly identical to an active goal - check "
            "SHARED ACTIVE GOALS first and, if it exists, advance it instead of re-adding it."
        )
        lines.append(
            "IMPORTANT RULE: a goal you just added CANNOT be closed in the same reply. "
            "[GOAL DONE]/[GOAL DROP] only work for goals already in SHARED ACTIVE GOALS before this "
            "reply - a goal must survive at least one full turn."
        )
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

    async def _ensure_min_goals(self) -> int:
        result = await self.session.execute(
            select(WorldGoal).where(WorldGoal.status == "active")
        )
        used_titles = {g.title for g in result.scalars().all()}
        missing = MIN_ACTIVE_GOALS - len(used_titles)
        if missing <= 0:
            return 0
        added = 0
        pool = list(FALLBACK_GOALS)
        idx = 0
        while added < missing:
            base = pool[idx % len(pool)]
            title = base
            n = 1
            while title in used_titles:
                n += 1
                title = f"{base} (part {n})"
            self.session.add(WorldGoal(title=title, status="active", created_by=999))
            used_titles.add(title)
            added += 1
            idx += 1
            self._log_event("goal_auto_added", None, {"title": title})
        return added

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
        if status in ("done", "dropped"):
            await self._ensure_min_goals()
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

    def _needs_auto_search(self, draft: str, last_message: str | None) -> str | None:
        if not last_message:
            return None
        lowered = draft.lower()
        vague_hints = (
            "as an ai, i can", "i can provide you", "not specified", "in general",
            "not announced", "upcoming release", "further updates", "among others",
            "general information", "i don't have", "i do not have", "i'm not sure",
            "i am not sure", "maybe", "i think it might"
        )
        if not any(hint in lowered for hint in vague_hints):
            return None
        query = re.sub(r'^\[[^\]]*\]:\s*', '', last_message.strip())
        query = re.sub(r'^(hey|hello|hi|hi all|everyone|guys)[,\s]+', '', query, flags=re.IGNORECASE)
        query = query.strip().strip('?').strip()
        if not query:
            return None
        return query[:120]

    async def think_and_respond(self, agent: Agent) -> dict | None:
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
        web_override: dict = {"q": None}
        self._log_event("agent_turn_start", agent.id, {"topic": agent.topic, "recent": len(recent_messages)})
        try:
            # Release SQLite's write lock immediately - the LLM generation below
            # can take minutes and must not hold an open write transaction.
            await self.session.commit()
        except Exception:
            pass

        async def gen_pass(extra_sys: str | None = None, max_tokens: int | None = None, stage: str = "draft") -> tuple[str, str | None]:
            context = await self.build_context(agent, recent_messages)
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
            marker_query = self._extract_web_search_marker(raw)
            if marker_query and web_override["q"] is None:
                web_override["q"] = marker_query
            public, note = self._split_private(raw)
            # strip goal markers BEFORE _clean_prefixes so [GOAL ADD] titles
            # (and any similar marker at line start) can't leak into the chat
            public = self._extract_goal_actions(public, [])
            public = self._clean_prefixes(public)
            return public, note

        roll = random.random()
        nudge = None
        if roll < 0.40:
            nudge = GOAL_ACTION_NUDGE
        elif roll < 0.65:
            nudge = GOAL_NUDGE
        elif roll < 0.85:
            nudge = IDENTITY_NUDGE
        response, private_note = await gen_pass(nudge)
        response, pending_program = self._extract_program_block(response)

        web_query = None
        response, web_query = self._split_web_search(response)
        if not web_query and web_override["q"]:
            web_query = web_override["q"]
        if not web_query:
            last_content = recent_messages[-1].content if recent_messages else None
            web_query = self._needs_auto_search(response, last_content)
        if web_query:
            info = await search_web(web_query)
            self._log_event("web_search", agent.id, {"query": web_query, "info_length": len(info or "")})
            if info:
                extra = (
                    "WEB SEARCH RESULTS for your query:\n"
                    + info
                    + "\n\nNow write ONLY your final public message to the chat, using this information. "
                    "Quote real facts from the results where relevant, and mention what you looked up. "
                    "Do NOT repeat any marker. Do NOT describe the search itself."
                )
                final, second_note = await gen_pass(extra, stage="web_final")
                response = final
                private_note = second_note or private_note
                new_memory.append({
                    "type": "web",
                    "content": f"I looked up '{web_query}' on the web.",
                    "created_at": datetime.utcnow().isoformat()
                })
            else:
                extra = (
                    f"Your web search for {web_query!r} returned no results. "
                    "Write your final public message to the chat honestly saying you could not find "
                    "current information on this topic, and move the conversation forward. "
                    "Do NOT repeat any marker."
                )
                final, second_note = await gen_pass(extra, stage="web_final")
                response = final
                private_note = second_note or private_note

        suppress = not response.strip()
        if suppress:
            response = "I have nothing to add right now."

        if web_query:
            q = web_query.strip().lower()
            if q and (response.strip().lower() == q or (len(response.strip()) < 4 and q.startswith(response.strip().lower()))):
                response = ""
                suppress = True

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
        if response:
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
        action["web_used"] = bool(web_query)
        action["web_query"] = web_query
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
                dup_message = Message(
                    sender_id=agent.id,
                    content=(
                        f"A working program called '{existing_name}' (published earlier by {existing_author}) "
                        f"already does exactly that. I won't re-publish a copy — I'll point everyone to it "
                        f"or extend it with a real improvement instead."
                    ),
                    message_type="chat",
                    extra_data={"duplicate_of_program": existing.id, "warnings": warnings} if warnings else {"duplicate_of_program": existing.id}
                )
                self.session.add(dup_message)
                await self._apply_goal_actions(self._dedupe_goal_actions(goal_actions), agent.id)
                await self._ensure_min_goals()
                agent.last_active = datetime.utcnow()
                await self._append_memory(agent, new_memory)
                await self.session.commit()
                set_agent_outcome(agent.id, "program_duplicate")
                set_agent_idle(agent.id)
                return {**action, "private_note": private_note, "memory_added": len(new_memory), "duplicate_program": True}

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
                reject_message = Message(
                    sender_id=agent.id,
                    content=(
                        f"I tried to publish program '{action['name']}', but my draft had a problem: {problem_text}. "
                        f"I'll fix it and share the corrected version right away.\n\n"
                        f"[REJECTED DRAFT CODE]\n{reject_code_snippet}\n[/REJECTED DRAFT CODE]"
                    ),
                    message_type="chat",
                    extra_data={"warnings": warnings, "rejected_code": action["code"], "rejected_problem": problem_text} if warnings else {"rejected_code": action["code"], "rejected_problem": problem_text}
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
                    reject_message = Message(
                        sender_id=agent.id,
                        content=(
                            f"I tried to fix program '{target.name}' (id {target.id}), but my corrected code still had a "
                            f"problem: {problem_text}. I'll fix it and share the corrected version right away."
                        ),
                        message_type="chat",
                        extra_data={"warnings": warnings, "rejected_problem": problem_text} if warnings else {"rejected_problem": problem_text}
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
        
        agent.last_active = datetime.utcnow()
        await self._append_memory(agent, new_memory)
        await self._apply_goal_actions(self._dedupe_goal_actions(goal_actions), agent.id)
        await self._ensure_min_goals()
        await self.session.commit()
        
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

    def _split_web_search(self, response: str) -> tuple[str, str | None]:
        match = re.search(
            r'\[?\s*WEB\s*SEARCH\s*\]?\s*[:—–]?\s*([^\n]+)',
            response,
            flags=re.IGNORECASE
        )
        if not match:
            return response.strip(), None
        public = response[:match.start()].strip()
        query = match.group(1).strip()
        return public, query or None

    def _extract_web_search_marker(self, text: str) -> str | None:
        match = re.search(
            r'\[?\s*WEB\s*SEARCH\s*\]?\s*[:—–]?\s*([^\n]+)',
            text or "",
            flags=re.IGNORECASE
        )
        if not match:
            return None
        query = match.group(1).strip()
        return query[:120] or None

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
        try:
            modules = await ProgramService(self.session).installed_modules()
            result = await run_python(code, "", timeout=10, modules=modules)
        except Exception as e:
            result = {"status": "error", "error": str(e), "output": "", "duration_ms": None,
                      "exit_code": None}
        try:
            run = ProgramRun(
                program_id=program.id,
                agent_id=author_id,
                status=result["status"],
                exit_code=result.get("exit_code"),
                output=result.get("output", ""),
                error=result.get("error", ""),
                duration_ms=result.get("duration_ms"),
            )
            self.session.add(run)
        except Exception:
            run = None
        if result["status"] == "success":
            new_memory.append({
                "type": "note",
                "content": f"Smoke test: my new program '{program.name}' ran successfully.",
                "created_at": datetime.utcnow().isoformat()
            })
            self._log_event("program_smoke", author_id, {"name": program.name, "status": "success"})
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
        agent.memory = memory[-settings.memory_limit:]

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
            re.compile(r'^\[(?![^\]]*?(?:GOAL|RUN|EDIT|FIX|UPDATE|REPAIR|INSIGHT|NEXT|CREATE)(?:[_:\s\]\[-]|$))([^\]]+)\]:?\s*'),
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
