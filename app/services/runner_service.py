import asyncio
import logging
import os
import re
import shutil
import sys
import tempfile
import time

logger = logging.getLogger(__name__)

MAX_OUTPUT = 20000  # chars kept from stdout+stderr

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
}


def sanitize_module_name(name: str) -> str:
    """Turn a program name into a safe importable module name."""
    clean = re.sub(r"[^\w]", "_", (name or "").strip())
    clean = re.sub(r"_+", "_", clean).strip("_")
    if not clean:
        return ""
    if clean[0].isdigit():
        clean = "mod_" + clean
    return clean


async def run_python(code: str, stdin: str = "", timeout: int = 20,
                     modules: dict[str, str] | None = None) -> dict:
    """Execute Python code in an isolated temp directory.

    `modules` maps module names -> source code. Each is written into the temp
    directory as <name>.py (with the prelude prepended) so programs can import
    one another, e.g. `from FairnessAuditProtocol import log_fairness_check`.

    Returns:
        {
            "status": "success" | "error" | "timeout" | "guard",
            "exit_code": int | None,
            "output": str,          # combined stdout+stderr (truncated)
            "error": str,           # short error headline
            "timed_out": bool,
            "duration_ms": int,
        }
    """
    code = (code or "").strip()
    if not code:
        return {"status": "error", "exit_code": 1, "output": "", "error": "Empty program",
                "timed_out": False, "duration_ms": 0}
    if any(d in code for d in _DESTRUCTIVE):
        return {"status": "guard", "exit_code": None, "output": "",
                "error": "Blocked operation: the program uses filesystem-destructive calls.",
                "timed_out": False, "duration_ms": 0}

    tmp = tempfile.mkdtemp(prefix="world_run_")
    script = os.path.join(tmp, "main.py")
    try:
        if modules:
            written: set[str] = set()
            for mod_name, mod_code in (modules or {}).items():
                safe = sanitize_module_name(mod_name)
                if not safe or safe in written or safe in _STDLIB_SHIELD:
                    continue
                written.add(safe)
                with open(os.path.join(tmp, safe + ".py"), "w", encoding="utf-8") as f:
                    f.write(_PRELUDE)
                    f.write("\n")
                    f.write((mod_code or "").strip())
        with open(script, "w", encoding="utf-8") as f:
            f.write(_PRELUDE)
            f.write("\n")
            f.write(code)
        t0 = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            sys.executable, script,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=tmp,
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

        if timed_out:
            return {
                "status": "timeout", "exit_code": None,
                "output": (raw + f"\n[program timed out after {timeout}s]").strip(),
                "error": f"Timeout: program did not finish within {timeout}s",
                "timed_out": True, "duration_ms": duration_ms,
            }
        if proc.returncode == 0:
            return {"status": "success", "exit_code": 0, "output": raw,
                    "error": "", "timed_out": False, "duration_ms": duration_ms}
        return {
            "status": "error", "exit_code": proc.returncode,
            "output": raw,
            "error": (raw or f"Program exited with code {proc.returncode}")[-4000:],
            "timed_out": False, "duration_ms": duration_ms,
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)