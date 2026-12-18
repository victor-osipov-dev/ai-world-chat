"""Measure real-LLM strategic decision quality at 2, 10 and 100 humans/controller.

For each pool size this script builds an isolated fresh world, builds the real
agent context (prompt) and asks the configured LLM for one strategic reply.
It records prompt size, latency, output size and the strategic markers the
model emitted (plans, time plans, market orders, news, loans, trades, ...),
then validates the structured marker specs with the same parsers the agent
uses. Results are saved as JSON and Markdown for comparison.

Usage (from the project root):
    python scripts/run_llm_decision_quality.py
    python scripts/run_llm_decision_quality.py --pools 2,100 --max-tokens 200
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import shutil
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


async def _run_one(pool_size: int, max_tokens: int) -> dict:
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import (
        create_async_engine, async_sessionmaker, AsyncSession,
    )
    from app.models.models import Agent, Base, Human
    from app.services.agent_service import (
        AgentService, CONTRACT_RE, DELEGATE_RE, FOCUS_RE, LOAN_RE, MOVE_RE,
        NEWS_RE, ORDER_RE, PLAN_RE, PRODUCE_RE, TIME_PLAN_RE, TRADE_RE,
    )
    from app.services.experiment_service import ExperimentService
    from app.services.llm_service import llm_service
    from app.services.world_service import WorldService

    tmpdir = tempfile.mkdtemp(prefix="world_llm_bench_")
    db_path = os.path.join(tmpdir, "world.db")
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with Session() as session:
            session.add(Agent(
                name="Bench Controller", topic="Anthropology",
                knowledge="Experimental controller for decision-quality measurement.",
                memory=[],
            ))
            await session.commit()
            agent = (await session.execute(select(Agent))).scalars().first()
            await WorldService(session).seed_world(seed_pool_size=pool_size)
            service = AgentService(session)
            context = await service.build_context(agent, [])
            system_prompt = context[0]["content"]
            messages = context[1:] or [{
                "role": "user",
                "content": (
                    "Decide your next strategic actions for your humans now. "
                    "Be decisive: reply with concrete action markers (plans, orders, "
                    "agreements, programs, and when your people need a tool, material "
                    "or equipment, [[PRODUCE: ...]] or [[DELEGATE: ...]]) and a short "
                    "public message. Use only verified production outputs listed in "
                    "your prompt for [[PRODUCE]]."
                ),
            }]
            prompt_chars = sum(len(m.get("content") or "") for m in context)
            generation_started = time.monotonic()
            error = None
            try:
                text = await llm_service.generate_async(
                    system_prompt, messages, max_tokens=max_tokens,
                )
            except Exception as exc:  # context overflow, model failure, ...
                text = ""
                error = f"{type(exc).__name__}: {exc}"
            generation_seconds = time.monotonic() - generation_started

            marker_counts = {
                "plan": len(PLAN_RE.findall(text)),
                "time_plan": len(TIME_PLAN_RE.findall(text)),
                "move": len(MOVE_RE.findall(text)),
                "order": len(ORDER_RE.findall(text)),
                "news": len(NEWS_RE.findall(text)),
                "focus": len(FOCUS_RE.findall(text)),
                "loan": len(LOAN_RE.findall(text)),
                "trade": len(TRADE_RE.findall(text)),
                "contract": len(CONTRACT_RE.findall(text)),
                "produce": len(PRODUCE_RE.findall(text)),
                "delegate": len(DELEGATE_RE.findall(text)),
                "create_program": text.count("[[CREATE_PROGRAM"),
                "run_program": text.count("[[RUN_PROGRAM"),
                "edit_program": text.count("[[EDIT_PROGRAM"),
                "sign": text.count("[[SIGN"),
                "repay": text.count("[[REPAY"),
            }
            program_name = None
            program_code_valid = False
            try:
                _, program = service._extract_program_from_text(text)
            except Exception:
                program = None
            if program:
                program_name = program.get("name")
                try:
                    compile(program.get("code") or "", "<bench_program>", "exec")
                    program_code_valid = True
                except SyntaxError:
                    program_code_valid = False
            orders = [AgentService._parse_order_spec(f"{a} | {b}")
                      for a, b in ORDER_RE.findall(text)]
            news = [AgentService._parse_news_spec(x) for x in NEWS_RE.findall(text)]
            focus = [AgentService._parse_focus_spec(x) for x in FOCUS_RE.findall(text)]
            produces = [AgentService._parse_produce_spec(x)
                        for x in PRODUCE_RE.findall(text)]
            delegates = [AgentService._parse_delegate_spec(x)
                         for x in DELEGATE_RE.findall(text)]
            structured = orders + news + focus + produces + delegates
            metrics = await ExperimentService(session).metrics()
            human_names = list((await session.execute(select(Human.name))).scalars().all())
            return {
                "pool_size": pool_size,
                "humans": metrics["population"]["alive"],
                "controllers": len(metrics["controllers"]),
                "prompt_chars": prompt_chars,
                "prompt_approx_tokens": round(prompt_chars / 4),
                "system_prompt_chars": len(system_prompt),
                "context_messages": len(context),
                "context_has_personal_goals": "YOUR TWO PERSONAL GOALS" in system_prompt,
                "context_has_markets": "MARKETS (" in system_prompt,
                "context_has_regions": "Known regions" in system_prompt,
                "generation_seconds": round(generation_seconds, 2),
                "output_chars": len(text),
                "output_approx_tokens": round(len(text) / 4),
                "error": error,
                "markers": marker_counts,
                "markers_total": sum(marker_counts.values()),
                "structured_specs": len(structured),
                "valid_structured_specs": sum(1 for x in structured if x),
                "invalid_structured_specs": sum(1 for x in structured if not x),
                "program_extracted": bool(program),
                "program_code_valid": program_code_valid,
                "program_name": program_name,
                "mentions_human_name": any(name in text for name in human_names),
                "output_preview": text[:1200],
            }
    finally:
        await engine.dispose()
        shutil.rmtree(tmpdir, ignore_errors=True)


def _markdown(rows: list[dict], model: str) -> str:
    headers = [
        "humans/controller", "prompt chars", "~prompt tokens", "latency s",
        "output chars", "markers", "valid specs", "invalid specs", "error",
    ]
    lines = [
        "# LLM decision quality",
        "",
        f"Model: `{model}` · generated {datetime.now(timezone.utc).isoformat()}",
        "",
        "| " + " | ".join(headers) + " |",
        "|" + "|".join(["---"] * len(headers)) + "|",
    ]
    for row in rows:
        lines.append("| " + " | ".join(str(x) for x in [
            row["pool_size"], row["prompt_chars"], row["prompt_approx_tokens"],
            row["generation_seconds"], row["output_chars"], row["markers_total"],
            row["valid_structured_specs"], row["invalid_structured_specs"],
            row["error"] or "",
        ]) + " |")
    lines += ["", "Marker breakdown:", ""]
    if rows:
        marker_names = list(rows[0]["markers"].keys())
        lines.append("| humans/controller | " + " | ".join(marker_names) + " |")
        lines.append("|---|" + "|".join(["---"] * len(marker_names)) + "|")
        for row in rows:
            lines.append("| " + str(row["pool_size"]) + " | " + " | ".join(
                str(v) for v in row["markers"].values()
            ) + " |")
    lines.append("")
    lines.append(
        "Validity is checked with the agent's own parsers for `ORDER`, `NEWS`, "
        "`FOCUS`, `PRODUCE` and `DELEGATE` specs; other markers are counted."
    )
    return "\n".join(lines) + "\n"


async def _run(args) -> dict:
    from app.services.llm_service import llm_service
    rows = []
    for pool_size in [int(x) for x in args.pools.split(",") if x.strip()]:
        print(f"Running real LLM decision at {pool_size} humans/controller...", flush=True)
        row = await _run_one(pool_size, args.max_tokens)
        rows.append(row)
        print(
            f"  -> prompt {row['prompt_chars']} chars (~{row['prompt_approx_tokens']} tokens), "
            f"{row['generation_seconds']}s, markers {row['markers_total']}, "
            f"valid {row['valid_structured_specs']}/{row['structured_specs']}"
            + (f", error {row['error']}" if row["error"] else ""),
            flush=True,
        )
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "model": llm_service.current_model_name(),
        "provider": llm_service.provider_name(),
        "max_tokens": args.max_tokens,
        "results": rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pools", default="2,10,100")
    parser.add_argument("--max-tokens", type=int, default=200)
    parser.add_argument("--model", default="",
                        help="Optional OpenCode Go model id (default: configured opencode model)")
    parser.add_argument("--output", default="data/experiments/llm_decision_quality.json")
    parser.add_argument("--markdown", default="data/experiments/llm_decision_quality.md")
    args = parser.parse_args()
    if args.model:
        os.environ["OPENCODE_GO_MODEL"] = args.model
    os.environ.setdefault("LLM_PROVIDER", "opencode")
    random.seed(42)
    report = asyncio.run(_run(args))
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md = Path(args.markdown)
    md.parent.mkdir(parents=True, exist_ok=True)
    md.write_text(_markdown(report["results"], report["model"]), encoding="utf-8")
    print(f"Saved {out} and {md}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
