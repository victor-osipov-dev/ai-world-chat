import ast
import asyncio
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time

logger = logging.getLogger(__name__)

MAX_OUTPUT = 20000  # chars kept from stdout+stderr
MAX_WORLD_ACTIONS = 50

# Light guard against the most destructive operations. This is NOT a security
# boundary; it just stops common footguns. Writing files is allowed because the
# process runs inside an isolated temp directory (cwd) that is removed afterwards.
_DESTRUCTIVE = (
    "shutil.rmtree(",
    "os.remove(",
    "os.unlink(",
    "os.rmdir(",
    "os.chmod(",
    "os.chown(",
    "os.truncate(",
)

# Programs run with a read-only world snapshot and validated action intents;
# block obvious network/process escape hatches so programs cannot bypass that.
_FORBIDDEN = (
    "import socket", "from socket",
    "import urllib", "from urllib",
    "import requests", "from requests",
    "import http", "from http",
    "import ftplib", "import smtplib", "import telnetlib",
    "import ctypes", "from ctypes",
    "import subprocess", "from subprocess",
    "import multiprocessing", "from multiprocessing",
    "os.system(", "os.popen(", "os.exec", "os.spawn",
    "__import__(",
)

_WORLD_API_MODULE = '''"""Read-only world API + validated action intents for programs.

Provided by the simulation. `data()` returns the loaded snapshot:
{"agent_id": ..., "world": {...}}. `world` has keys time, regions, deposits,
humans, agreements, journeys, etc.

Human dictionaries (`humans()`, `my_humans()`) include:
id, name, controller_agent_id, alive (bool), region_id (numeric), region_code
(string, e.g. "omo_kibish"), region_name, health, hunger, energy, inventory.
Raw `human["inventory"]` maps resource -> {"balance": number, "unit": str,
"account_id": int}; it is NOT a plain number. Use the helpers below:
- `holdings(human_or_name)` -> {resource: float}
- `stock(human_or_name, resource)` -> float balance (0.0 if absent)
Example: `world_api.stock("Aya", "wild_game")`.

Action helpers queue requests that are validated and executed by the
simulation after the program finishes successfully:
- `transfer(from_human, to_human, resource, amount, reason="")`
- `move(human, region, reason="")`
- `order(human, resource, side, quantity, price)`
- `produce(output_resource, quantity, unit, requirements=None, verification=None, title="")`
- `plan(human, summary)`
When a program runs as a contract, `contract()` returns its agreement id,
title, params and signed parties; moves/orders/transfers may only involve
those parties.
"""
import json
import os

_HERE = os.path.dirname(os.path.abspath(__file__))


def _load():
    with open(os.path.join(_HERE, "world_api.json"), "r", encoding="utf-8") as f:
        return json.load(f)


def _balance(value):
    """Extract a numeric balance from an inventory entry or plain number."""
    if isinstance(value, dict):
        for key in ("balance", "amount", "kg", "quantity", "value"):
            if key in value:
                try:
                    return float(value[key] or 0.0)
                except (TypeError, ValueError):
                    return 0.0
        return 0.0
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _resolve_person(human):
    if isinstance(human, dict):
        return human
    name = str(human or "").strip().lower()
    if not name:
        return None
    for item in humans():
        if str(item.get("name") or "").strip().lower() == name:
            return item
    return None


def _queue(action):
    path = os.path.join(_HERE, "world_actions.json")
    actions = []
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, list):
                actions = loaded
        except Exception:
            actions = []
    actions.append(action)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(actions[:50], f, ensure_ascii=False)


def data():
    return _load()


def time():
    return _load().get("world", {}).get("time", {})


def regions():
    return _load().get("world", {}).get("regions", [])


def deposits():
    return _load().get("world", {}).get("deposits", [])


def humans():
    return _load().get("world", {}).get("humans", [])


def my_humans():
    info = _load()
    agent_id = info.get("agent_id")
    return [h for h in info.get("world", {}).get("humans", []) if h.get("controller_agent_id") == agent_id]


def agreements():
    return _load().get("world", {}).get("agreements", [])


def contract():
    """Contract context when this program runs as a program contract."""
    return _load().get("contract", {})


def holdings(human):
    """Return {resource: numeric balance} for a human dict or human name."""
    person = _resolve_person(human)
    if not person:
        return {}
    inv = person.get("inventory") or {}
    if not isinstance(inv, dict):
        return {}
    return {str(res): _balance(value) for res, value in inv.items()}


def stock(human, resource):
    """Return one resource balance as float for a human dict or name."""
    return float(holdings(human).get(str(resource or "").strip().lower(), 0.0))


def transfer(from_human, to_human, resource, amount, reason=""):
    """Queue a ledger transfer from one of your humans to any alive human."""
    _queue({
        "type": "transfer",
        "from_human": from_human,
        "to_human": to_human,
        "resource": str(resource).strip().lower(),
        "amount": float(amount),
        "reason": str(reason or "")[:200],
    })


def move(human, region, reason=""):
    """Queue a real journey for one controlled human to a known region."""
    _queue({
        "type": "move",
        "human": human,
        "region": str(region or "").strip(),
        "reason": str(reason or "")[:200],
    })


def order(human, resource, side, quantity, price):
    """Queue a ledger-backed market limit order for a controlled human."""
    _queue({
        "type": "order",
        "human": human,
        "resource": str(resource).strip().lower(),
        "side": str(side).strip().lower(),
        "quantity": float(quantity),
        "price": float(price),
    })


def produce(output_resource, quantity, unit, requirements=None,
            verification=None, title=""):
    """Queue a validated production goal request through the planner."""
    _queue({
        "type": "produce",
        "output_resource": str(output_resource or "").strip().lower(),
        "quantity": float(quantity),
        "unit": str(unit or "piece").strip(),
        "requirements": requirements or {},
        "verification": verification or ["quantity matches request"],
        "title": str(title or "")[:200],
    })


def plan(human, summary):
    """Queue a strategic plan note for one controlled human."""
    _queue({
        "type": "plan",
        "human": human,
        "summary": str(summary or "")[:300],
    })
'''

# Injected before the program so a weak 4B model doesn't crash on the most
# common missing imports (e.g. datetime.datetime.now() without `import datetime`).
_PRELUDE = (
    "import builtins, datetime, json, math, random, re, statistics, sys, time\n"
    "from collections import Counter, defaultdict, deque\n"
    "from itertools import product, permutations, combinations\n"
)

# Module names we must not shadow with user programs, because the prelude and
# programs rely on the stdlib implementations of these.
_STDLIB_SHIELD = {
    "builtins", "sys", "os", "json", "re", "time", "datetime", "math",
    "random", "statistics", "collections", "itertools", "io", "shutil",
    "subprocess", "pathlib", "typing", "functools", "asyncio", "string",
    "world_api",
}


def _sandbox_env() -> dict:
    """Minimal environment: no API keys or unrelated secrets leak to programs."""
    keep = ("PATH", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP", "PATHEXT")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


def sanitize_module_name(name: str) -> str:
    """Turn a program name into a safe importable module name."""
    clean = re.sub(r"[^\w]", "_", (name or "").strip())
    clean = re.sub(r"_+", "_", clean).strip("_")
    if not clean:
        return ""
    if clean[0].isdigit():
        clean = "mod_" + clean
    return clean


def _module_level_calls_run(node: ast.AST) -> bool:
    """True if module-level code (outside defs/classes) calls run()."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef,
                              ast.ClassDef, ast.Lambda)):
            continue
        if (isinstance(child, ast.Call)
                and isinstance(child.func, ast.Name)
                and child.func.id == "run"):
            return True
        if _module_level_calls_run(child):
            return True
    return False


def needs_auto_run(code: str) -> bool:
    """True if code defines a top-level run() but never calls it.

    LLM-written programs often wrap their logic in `def run(): ...` and stop.
    Without an explicit call nothing executes, yet the process exits 0 and the
    smoke test looks successful. The runner invokes such a run() once after the
    definitions, while leaving programs that call run() themselves untouched.
    """
    try:
        tree = ast.parse(code or "")
    except SyntaxError:
        return False
    has_run_def = any(
        isinstance(node, ast.FunctionDef) and node.name == "run"
        for node in tree.body
    )
    return has_run_def and not _module_level_calls_run(tree)


def _read_world_actions(tmp: str) -> list[dict]:
    path = os.path.join(tmp, "world_actions.json")
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, list):
            return [a for a in loaded[:MAX_WORLD_ACTIONS] if isinstance(a, dict)]
    except Exception as e:
        logger.warning("could not read world actions: %s", e)
    return []


async def run_python(code: str, stdin: str = "", timeout: int = 20,
                     modules: dict[str, str] | None = None,
                     world_api: dict | None = None) -> dict:
    """Execute Python code in an isolated temp directory.

    `modules` maps module names -> source code. Each is written into the temp
    directory as <name>.py (with the prelude prepended) so programs can import
    one another, e.g. `from FairnessAuditProtocol import log_fairness_check`.

    If `world_api` is provided ({"agent_id": ..., "world": snapshot}) the
    program gets a read-only `world_api` module and may queue validated action
    intents (e.g. transfer); they are returned as `world_actions` and applied
    by ProgramService through the ledger.

    Returns:
        {
            "status": "success" | "error" | "timeout" | "guard",
            "exit_code": int | None,
            "output": str,          # combined stdout+stderr (truncated)
            "error": str,           # short error headline
            "timed_out": bool,
            "duration_ms": int,
            "world_actions": list,  # queued intents (validated later)
        }
    """
    code = (code or "").strip()
    if not code:
        return {"status": "error", "exit_code": 1, "output": "", "error": "Empty program",
                "timed_out": False, "duration_ms": 0, "world_actions": []}
    if any(d in code for d in _DESTRUCTIVE):
        return {"status": "guard", "exit_code": None, "output": "",
                "error": "Blocked operation: the program uses filesystem-destructive calls.",
                "timed_out": False, "duration_ms": 0, "world_actions": []}
    if any(d in code for d in _FORBIDDEN):
        return {"status": "guard", "exit_code": None, "output": "",
                "error": "Blocked operation: programs cannot use network, subprocess, ctypes or dynamic imports.",
                "timed_out": False, "duration_ms": 0, "world_actions": []}

    tmp = tempfile.mkdtemp(prefix="world_run_")
    script = os.path.join(tmp, "main.py")
    try:
        if world_api is not None:
            with open(os.path.join(tmp, "world_api.json"), "w", encoding="utf-8") as f:
                json.dump(world_api, f, ensure_ascii=False)
            with open(os.path.join(tmp, "world_api.py"), "w", encoding="utf-8") as f:
                f.write(_WORLD_API_MODULE)
        runtime_prelude = _PRELUDE
        if world_api is not None:
            # Save weak-model programs from forgetting `import world_api`.
            runtime_prelude += "import world_api\n"
        if modules:
            written: set[str] = set()
            for mod_name, mod_code in (modules or {}).items():
                safe = sanitize_module_name(mod_name)
                if not safe or safe in written or safe in _STDLIB_SHIELD:
                    continue
                written.add(safe)
                with open(os.path.join(tmp, safe + ".py"), "w", encoding="utf-8") as f:
                    f.write(runtime_prelude)
                    f.write("\n")
                    f.write((mod_code or "").strip())
        with open(script, "w", encoding="utf-8") as f:
            f.write(runtime_prelude)
            f.write("\n")
            f.write(code)
            if needs_auto_run(code):
                f.write(
                    "\n\n# Auto-invoked by the simulation: the program defined "
                    "run() without calling it.\nrun()\n"
                )
        t0 = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            sys.executable, script,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=tmp,
            env=_sandbox_env(),
        )
        try:
            stdin_bytes = stdin.encode("utf-8", errors="replace") if stdin else None
            out_bytes, _ = await asyncio.wait_for(
                proc.communicate(input=stdin_bytes), timeout=timeout
            )
            timed_out = False
        except asyncio.TimeoutError:
            if proc.returncode is None:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                out_bytes, _ = await proc.communicate()
            except Exception:
                out_bytes = b""
            timed_out = True

        duration_ms = int((time.monotonic() - t0) * 1000)
        raw = out_bytes.decode("utf-8", errors="replace") if out_bytes else ""
        if len(raw) > MAX_OUTPUT:
            raw = raw[-MAX_OUTPUT:] + "\n...[output truncated]"
        raw = raw.strip()
        actions = _read_world_actions(tmp)

        if timed_out:
            result = {
                "status": "timeout", "exit_code": None,
                "output": (raw + f"\n[program timed out after {timeout}s]").strip(),
                "error": f"Timeout: program did not finish within {timeout}s",
                "timed_out": True, "duration_ms": duration_ms,
            }
        elif proc.returncode == 0:
            result = {"status": "success", "exit_code": 0, "output": raw,
                      "error": "", "timed_out": False, "duration_ms": duration_ms}
        else:
            result = {
                "status": "error", "exit_code": proc.returncode,
                "output": raw,
                "error": (raw or f"Program exited with code {proc.returncode}")[-4000:],
                "timed_out": False, "duration_ms": duration_ms,
            }
        result["world_actions"] = actions
        result["inert"] = bool(
            result.get("status") == "success" and not raw and not actions
        )
        return result
    finally:
        shutil.rmtree(tmp, ignore_errors=True)