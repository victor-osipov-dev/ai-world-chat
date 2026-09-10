from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from app.models.models import Agent, Message, Program, Agreement
from app.services.llm_service import llm_service
from app.services.web_service import search_web
from app.core.config import settings
from datetime import datetime
from difflib import SequenceMatcher
import re
import json
import random
import logging

logger = logging.getLogger(__name__)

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
        roster = ", ".join(a.name for a in agents if a.id != agent.id) or "nobody else"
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
        
        system_prompt = f"""{settings.system_prompt}

You are {agent.name}.
Your area of expertise: {agent.topic}.
Your knowledge: {agent.knowledge}

Only these participants exist in this world: {roster}.
Never address or mention anyone not on this list - they do not exist. Do not invent names.
{correction_block}
When you respond, consider:
- Who you're talking to
- What you know that might be useful
- Whether you should propose an agreement or collaboration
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

{memory_block}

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

CODE RULES:
- When someone asks for code, the ONLY good response is a complete, runnable program published via the [[CREATE_PROGRAM]] action. Never paste partial, broken, or honest-to-goodness any ```code blocks into the chat.
- Exactly one agent owns a code task. Never "continue" or re-share another agent's partial code. If a program already exists, improve its published version by fixing real bugs, not by posting fragments.
- Your code must be syntactically valid, complete Python. No undefined variables, no placeholder functions, no unfinished code.

IMPORTANT RULES:
- Write your message text ONLY. Do NOT start with your name or any "[...]:" prefix.
- Never copy or repeat sentences from other agents' messages, from your own earlier messages, or from these instructions. Write every message from scratch, in your own words.
- Only talk to agents that actually exist.
- Keep your message under 120 words, natural and to the point.
"""
        messages.append({"role": "system", "content": system_prompt})
        
        for msg in recent_messages[-10:]:
            role = "assistant" if msg.sender_id == agent.id else "user"
            sender_name = msg.sender.name if msg.sender else f"User {msg.sender_id}"
            content = (msg.content or "")[:500]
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
        for entry in list(memory)[-10:]:
            entry_type = entry.get("type", "note") if isinstance(entry, dict) else "note"
            content = entry.get("content", entry) if isinstance(entry, dict) else entry
            lines.append(f"* {entry_type}: {content}")
        return "\n".join(lines)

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
        recent_messages = await self._get_recent_messages(agent.id)
        new_memory = []

        async def gen_pass(extra_sys: str | None = None) -> tuple[str, str | None]:
            context = await self.build_context(agent, recent_messages)
            if extra_sys:
                context.append({"role": "system", "content": extra_sys})
            raw = await llm_service.generate_async(
                system_prompt=context[0]["content"],
                messages=context[1:]
            )
            public, note = self._split_private(raw)
            public = self._clean_prefixes(public)
            return public, note

        response, private_note = await gen_pass()
        response, pending_program = self._extract_program_block(response)

        web_query = None
        response, web_query = self._split_web_search(response)
        if not web_query:
            last_content = recent_messages[-1].content if recent_messages else None
            web_query = self._needs_auto_search(response, last_content)
        if web_query:
            info = await search_web(web_query)
            if info:
                extra = (
                    "WEB SEARCH RESULTS for your query:\n"
                    + info
                    + "\n\nNow write ONLY your final public message to the chat, using this information. "
                    "Quote real facts from the results where relevant, and mention what you looked up. "
                    "Do NOT repeat any marker. Do NOT describe the search itself."
                )
                final, second_note = await gen_pass(extra)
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
                final, second_note = await gen_pass(extra)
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

        final_text = response
        program = None
        leftover, final_program = self._extract_program_block(final_text)
        final_text = leftover
        if pending_program:
            program = pending_program
        elif final_program:
            program = final_program
        if not program:
            leftover, code = self._extract_fenced_code(final_text)
            if code:
                program = self._program_from_code(code, leftover)
                final_text = leftover

        if program:
            action = program
        else:
            action = {"type": "message", "content": final_text}
        action["web_used"] = bool(web_query)
        action["web_query"] = web_query
        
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
        
        if action["type"] == "create_program":
            new_memory.append({
                "type": "plan",
                "content": f"I created program '{action['name']}' ({action['purpose']}).",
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
        
        await self._append_memory(agent, new_memory)
        
        if action["type"] == "message":
            if duplicate or suppress:
                action["content"] = None
            else:
                message = Message(
                    sender_id=agent.id,
                    content=action["content"],
                    message_type="chat",
                    extra_data={"warnings": warnings} if warnings else {}
                )
                self.session.add(message)
        
        elif action["type"] == "create_program":
            if await self._has_identical_program(action["code"]):
                new_memory.append({
                    "type": "plan",
                    "content": "The program I wanted to publish already exists in almost identical form. I will not re-publish it; I'll point others to it or fix a real bug instead.",
                    "created_at": datetime.utcnow().isoformat()
                })
                agent.last_active = datetime.utcnow()
                await self.session.commit()
                return {**action, "private_note": private_note, "memory_added": len(new_memory), "duplicate_program": True}

            code_error = None
            try:
                compile(action["code"], "<program>", "exec")
            except SyntaxError as e:
                code_error = f"{e.msg} (line {e.lineno})" if e.lineno else e.msg

            if code_error:
                new_memory.append({
                    "type": "plan",
                    "content": f"I tried to publish program '{action['name']}' but it had a syntax error: {code_error}. I must fix it and share a corrected version.",
                    "created_at": datetime.utcnow().isoformat()
                })
                reject_message = Message(
                    sender_id=agent.id,
                    content=f"I tried to publish program '{action['name']}', but my draft had a syntax error ({code_error}). I'll fix it and share the corrected version right away.",
                    message_type="chat",
                    extra_data={"warnings": warnings} if warnings else {}
                )
                self.session.add(reject_message)
            else:
                program = Program(
                    author_id=agent.id,
                    name=action["name"],
                    purpose=action["purpose"],
                    code=action["code"]
                )
                self.session.add(program)

                share_message = Message(
                    sender_id=agent.id,
                    content=f"I created a program: {action['name']}\nPurpose: {action['purpose']}\n\nCode:\n{action['code']}",
                    message_type="program_share",
                    extra_data={"program_name": action["name"], "warnings": warnings}
                )
                self.session.add(share_message)
        
        agent.last_active = datetime.utcnow()
        await self.session.commit()
        
        return {**action, "private_note": private_note, "memory_added": len(new_memory)}

    def _split_private(self, response: str) -> tuple[str, str | None]:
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
            re.compile(r'^\[([^\]]+)\]:?\s*'),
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
        block_re = re.compile(
            r'\[\[?\s*CREATE[_\s]*PROGRAM\s*\]\]?\s*(.*?)\s*\[\[?\s*END\s*\]\]?',
            re.S | re.IGNORECASE
        )
        match = block_re.search(text)
        if not match:
            return text.strip(), None
        block = match.group(1)
        name_m = re.search(r'^\s*Name\s*:\s*(.+)$', block, re.M | re.I)
        purpose_m = re.search(r'^\s*Purpose\s*:\s*(.+)$', block, re.M | re.I)
        code_m = re.search(r'^\s*Code\s*:\s*(.*)$', block, re.S | re.M | re.I)
        code = code_m.group(1).strip() if code_m else ""
        if not code:
            return block_re.sub('', text).strip(), None
        program = {
            "type": "create_program",
            "name": (name_m.group(1).strip() if name_m else "UnnamedProgram")[:80],
            "purpose": (purpose_m.group(1).strip() if purpose_m else "")[:200],
            "code": code
        }
        return block_re.sub('', text).strip(), program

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
            "purpose": purpose[:200],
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

    async def _has_identical_program(self, code: str) -> bool:
        result = await self.session.execute(
            select(Program.code).order_by(Program.created_at.desc()).limit(25)
        )
        needle = code.strip()
        for existing in result.scalars().all():
            if existing and SequenceMatcher(None, needle, existing.strip()).ratio() >= 0.95:
                return True
        return False
    
    async def _get_recent_messages(self, agent_id: int, limit: int = 20) -> list[Message]:
        result = await self.session.execute(
            select(Message)
            .options(selectinload(Message.sender))
            .order_by(Message.created_at.desc())
            .limit(limit)
        )
        return list(reversed(result.scalars().all()))
