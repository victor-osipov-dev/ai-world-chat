"""Separate code-builder role for controller-requested programs.

Controllers (the strategic layer) describe WHAT a program should do. This
service asks the configured LLM in a dedicated "toolmaker" role to write the
complete Python program against the documented sandbox API. It never receives
the project repository, database, shell, network or secrets: only the public
world_api contract and the controller's specification. Generated code is still
executed by the ordinary sandbox and all world actions are validated by the
simulation services afterwards.
"""
from __future__ import annotations

from datetime import datetime

from app.services.llm_service import llm_service

BUILDER_SYSTEM_PROMPT = """You are the code toolmaker (builder subagent) for a controller in a physically simulated society.
The controller describes a desired program; you write complete, runnable Python code for it.
You do not decide strategy and you do not control the simulation directly.

SANDBOX CONTRACT:
- The program runs once in an isolated temporary directory with stdout captured.
- Code executes immediately from top to bottom. `world_api` is auto-imported
  (still safe to write `import world_api`).
- If you wrap the logic in `def run(): ...` without calling it at top level,
  the runner calls `run()` automatically once. Do not define other helper
  functions without calling them. A program with no printed output and no
  queued world_api actions is inert and does nothing.
- Always print a concise summary of computed values and queued actions.
- Do NOT use network, sockets, urllib, requests, subprocess, ctypes, dynamic __import__, or delete files.
- Allowed world_api read functions:
  data() -> {"agent_id": ..., "world": {...}} snapshot (world keys: time, regions, deposits, humans, agreements, journeys)
  time() -> simulation time dict
  regions(); deposits(); humans(); my_humans(); agreements(); contract()
  holdings(human_or_name) -> {resource: float balance}   # PREFERRED for reading stocks
  stock(human_or_name, resource) -> float balance        # e.g. stock("Aya", "wild_game")
- Human dicts from humans()/my_humans() have: id, name, controller_agent_id, alive (bool), region_id (NUMERIC, not the region code), region_code (STRING, e.g. "omo_kibish"), region_name, health, hunger, energy, inventory.
- Raw human["inventory"] shape is {"fish": {"balance": 12.3, "unit": "kg", "account_id": 5}, ...}. It is NOT resource -> number; do not float() the inner value. Use stock()/holdings() instead of parsing inventory yourself.
- To target a region use h.get("region_code") == "omo_kibish" (or compare region_name), and always skip dead humans with h.get("alive").
- Allowed world_api action functions (queued and validated by the simulation after a successful exit):
  transfer(from_human, to_human, resource, amount, reason="")
  move(human, region, reason="")
  order(human, resource, side, quantity, price)   # side: "buy" or "sell"
  produce(output_resource, quantity, unit, requirements=None, verification=None, title="")
  plan(human, summary)
- Only act on humans you control (my_humans()); make sure the recipient is alive.
- Print a concise summary of what you computed and queued.
- Return ONLY the complete Python code, ideally in one ```python code block. No prose outside the code block.
"""


class ProgramBuilderService:
    def __init__(self, session=None):
        self.session = session

    @staticmethod
    def _extract_code(text: str) -> str:
        import re
        raw = (text or "").strip()
        match = re.search(r"```(?:python|py)?\s*(.*?)```", raw, re.S | re.I)
        if match:
            raw = match.group(1).strip()
        else:
            # Drop common preamble lines before imports/defs if the model
            # ignored the "code only" instruction.
            lines = raw.splitlines()
            for i, line in enumerate(lines):
                if line.strip().startswith(("import ", "from ", "def ", "print(", "#")):
                    raw = "\n".join(lines[i:]).strip()
                    break
        return raw.strip()

    @staticmethod
    def _code_problem(code: str) -> str | None:
        if not code.strip():
            return "builder returned empty code"
        try:
            compile(code, "<builder_program>", "exec")
        except SyntaxError as exc:
            return f"syntax error: {exc}"
        from app.services.runner_service import _FORBIDDEN, _DESTRUCTIVE
        for marker in _FORBIDDEN:
            if marker in code:
                return f"forbidden construct in program: {marker}"
        for marker in _DESTRUCTIVE:
            if marker in code:
                return f"destructive filesystem call in program: {marker}"
        if len(code) > 12000:
            return "program too long (max 12000 chars)"
        return None

    async def build(self, agent, name: str, purpose: str, spec: str,
                    existing_code: str | None = None) -> dict:
        """Generate code for a controller specification. Returns {ok, code/error}."""
        name = str(name or "").strip()[:100] or "Controller program"
        purpose = str(purpose or "").strip()[:300] or "Program requested by controller"
        spec = str(spec or "").strip()
        if not spec:
            return {"ok": False, "error": "program specification is empty"}
        user_parts = [
            f"Controller: {getattr(agent, 'name', '?')}",
            f"Program name: {name}",
            f"Purpose: {purpose}",
            "Specification from the controller:",
            spec[:4000],
        ]
        if existing_code:
            user_parts.extend([
                "Existing code to fix/improve:",
                str(existing_code)[:8000],
            ])
        user_parts.append(
            "Write the complete Python program now. Use world_api for state and actions; "
            "put actions at top level or inside def run() (the runner invokes run() once "
            "if you never call it); print a concise summary. Return only the code block."
        )
        try:
            raw = await llm_service.generate_stream(
                system_prompt=BUILDER_SYSTEM_PROMPT,
                messages=[{"role": "user", "content": "\n".join(user_parts)}],
                max_tokens=4000,
            )
        except Exception as exc:
            return {"ok": False, "error": f"builder LLM error: {type(exc).__name__}: {exc}"}
        code = self._extract_code(raw)
        problem = self._code_problem(code)
        if problem:
            return {"ok": False, "error": problem, "raw": (raw or "")[:1000]}
        return {"ok": True, "code": code, "name": name, "purpose": purpose}
