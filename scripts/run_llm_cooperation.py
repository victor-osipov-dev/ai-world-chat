"""Real-LLM cooperation and market benchmark with executed actions.

Two controllers each own a group of humans in Omo Kibish. Controller One is
asked to negotiate with Controller Two, place a market order and publish news.
Its markers are executed in the isolated world, then Controller Two reviews the
proposed agreements and may sign them. The report records the model output, the
executed actions, the resulting agreements, market prices and the ledger audit.

Usage (from the project root):
    python scripts/run_llm_cooperation.py
    python scripts/run_llm_cooperation.py --pool 25 --max-tokens 6000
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


async def _run_turn(session, agent, task: str, max_tokens: int) -> dict:
    from app.services.agent_service import AgentService
    from app.services.cooperation_service import CooperationService
    from app.services.llm_service import llm_service

    service = AgentService(session)
    context = await service.build_context(agent, [])
    system_prompt = context[0]["content"]
    messages = list(context[1:]) + [{"role": "user", "content": task}]
    prompt_chars = sum(len(m.get("content") or "") for m in messages) + len(system_prompt)
    started = time.monotonic()
    error = None
    text = ""
    try:
        text = await llm_service.generate_async(system_prompt, messages, max_tokens=max_tokens)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    elapsed = round(time.monotonic() - started, 2)
    executed = await CooperationService(session).execute_directives(agent, text)
    directives = executed["directives"]
    return {
        "agent_id": agent.id,
        "agent_name": agent.name,
        "prompt_chars": prompt_chars,
        "prompt_approx_tokens": round(prompt_chars / 4),
        "latency_seconds": elapsed,
        "error": error,
        "output_chars": len(text),
        "output": text,
        "directive_counts": {k: len(v) for k, v in directives.items()},
        "actions": {
            key: _compact_actions(key, value)
            for key, value in executed["actions"].items()
        },
        "action_errors": executed["errors"],
        "memory_notes": [
            m.get("content") for m in executed.get("memory") or []
            if m.get("type") in ("note", "plan", "insight")
        ][:20],
    }


def _compact_actions(name: str, rows: list) -> list:
    compact = []
    for row in rows or []:
        if not isinstance(row, dict):
            compact.append(str(row))
            continue
        keep = {
            key: row[key] for key in (
                "action", "ok", "status", "id", "order_id", "news_id", "headline",
                "agreement_id", "kind", "resource", "side", "quantity", "price",
                "human", "error", "trades", "released", "focus",
            ) if key in row
        }
        if "trades" in keep and isinstance(keep["trades"], list):
            keep["trades"] = len(keep["trades"])
        compact.append(keep)
    return compact


def _agreement_lines(agreements: list[dict]) -> list[str]:
    lines = []
    for agreement in agreements:
        terms = agreement.get("terms") or {}
        lines.append(
            f"#{agreement['id']} '{agreement.get('title')}' "
            f"[{terms.get('kind')}:{terms.get('status')}] "
            f"{terms.get('party_a_name') or terms.get('lender_name') or ''} <-> "
            f"{terms.get('party_b_name') or terms.get('borrower_name') or ''}"
        )
    return lines


def _markdown(report: dict) -> str:
    lines = [
        "# LLM cooperation and market benchmark",
        "",
        f"Model `{report['model']}` via `{report['provider']}` · "
        f"{report['generated_at']} · {report['config']['pool_size']} humans/controller",
        "",
        "## Turns",
        "",
        "| turn | agent | latency s | prompt tokens | markers | actions | errors |",
        "|---|---|---|---|---|---|---|",
    ]
    for turn in report["turns"]:
        counts = ", ".join(
            f"{k}={v}" for k, v in turn["directive_counts"].items() if v
        ) or "none"
        lines.append(
            f"| {turn['turn']} | {turn['agent_name']} | {turn['latency_seconds']} | "
            f"{turn['prompt_approx_tokens']} | {counts} | "
            f"{len(turn['actions'].get('order_actions') or [])} orders, "
            f"{len(turn['actions'].get('news_actions') or [])} news, "
            f"{len(turn['actions'].get('contract_actions') or [])} contracts | "
            f"{len(turn['action_errors'])} |"
        )
    lines += [
        "",
        "## Resulting agreements",
        "",
        *(f"- {line}" for line in report["agreements"]),
        "",
        "## Markets",
        "",
        "| resource | price before | price after | Δ | numeraire | volume | trades |",
        "|---|---|---|---|---|---|---|",
        *(f"| {m['resource']} | {report['market_before'].get(m['resource'])} | "
          f"{m['price']} | {report['price_delta'].get(m['resource'])} | "
          f"{m['numeraire']} | {m['volume']} | {m['trades']} |"
          for m in report["market"]["markets"]),
        "",
        f"Active news: {report['market']['totals']['active_news']} · "
        f"ledger balanced: **{report['conservation']['balanced']}** · "
        f"alive humans: {report['population']['alive']}",
    ]
    return "\n".join(lines) + "\n"


async def _run(args) -> dict:
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import (
        create_async_engine, async_sessionmaker, AsyncSession,
    )
    from app.models.models import Agent, Base, Human
    from app.services.agreement_service import AgreementService
    from app.services.experiment_service import ExperimentService
    from app.services.ledger_service import LedgerService
    from app.services.llm_service import llm_service
    from app.services.market_service import MarketService
    from app.services.world_service import WorldService

    tmpdir = tempfile.mkdtemp(prefix="world_coop_")
    engine = create_async_engine(f"sqlite+aiosqlite:///{os.path.join(tmpdir, 'world.db')}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with Session() as session:
            session.add(Agent(id=1, name="Controller One", topic="Anthropology",
                              knowledge="Omo subsistence and cooperation.", memory=[]))
            session.add(Agent(id=2, name="Controller Two", topic="Economics",
                              knowledge="Exchange, contracts and markets.", memory=[]))
            await session.commit()
            await WorldService(session).seed_world(seed_pool_size=args.pool)
            humans = list((await session.execute(
                select(Human).order_by(Human.id)
            )).scalars().all())
            for idx, human in enumerate(humans):
                human.controller_agent_id = 1 if idx % 2 == 0 else 2
            await session.commit()
            market_before = {
                m.resource_type: round(float(m.price or 0.0), 4)
                for m in await MarketService(session).ensure_markets()
            }
            await session.commit()
            agent1 = await session.get(Agent, 1)
            agent2 = await session.get(Agent, 2)
            mine = [h.name for h in humans if h.controller_agent_id == 1]
            theirs = [h.name for h in humans if h.controller_agent_id == 2]

            task1 = (
                "COOPERATION & MARKET TASK - act now in this one turn.\n"
                f"Your humans: {', '.join(mine)}.\n"
                f"Controller Two's humans: {', '.join(theirs)}.\n"
                "Do all three things with the exact markers:\n"
                "1) Propose one agreement with one of Controller Two's humans "
                "(trade or loan), e.g.\n"
                "[[TRADE: from=<your human>; give=<resource>; amount=<n>; to=<their human>; "
                "receive=<resource>; receive_amount=<n>; title=<short>]] or\n"
                "[[LOAN: lender=<your human>; borrower=<their human>; resource=<resource>; "
                "amount=<n>; due_hours=<n>; interest=<pct>; title=<short>]]\n"
                "2) Place one market order for a resource your humans hold. Set the "
                "limit price from your reasoning about the news, NOT by copying the "
                "base price: if the news means scarcity, ask more than the current "
                "quote; if it means abundance, ask less.\n"
                "[[ORDER: <your human> | side=sell; resource=<resource>; quantity=<n>; "
                "price=<numeraire per unit>]]\n"
                "3) Publish one news item about a real risk or opportunity:\n"
                "[[NEWS: <headline> | resource=<resource>; sentiment=<-1..1>; "
                "magnitude=<-1..1>; category=<drought|discovery|epidemic|policy>]]\n"
                "Also set a plan [[PLAN: <your human> | <plan>]] and write a short public "
                "message. Keep amounts small and ledger-safe."
            )
            turn1 = await _run_turn(session, agent1, task1, args.max_tokens)
            turn1["turn"] = 1

            agreements = await AgreementService(session).list_agreements(limit=20)
            proposed = [
                a for a in agreements
                if (a.get("terms") or {}).get("status") == "proposed"
            ]
            proposal_text = "\n".join(_agreement_lines(proposed)) or "(none)"
            from app.models.models import Market, MarketOrder
            resting = list((await session.execute(
                select(MarketOrder).where(
                    MarketOrder.status.in_(("open", "partial")),
                ).order_by(MarketOrder.id)
            )).scalars().all())
            resting_lines = []
            for order in resting:
                market = await session.get(Market, order.market_id)
                if not market:
                    continue
                resting_lines.append(
                    f"#{order.id} {order.side} {order.quantity - order.filled} "
                    f"{market.resource_type} at {order.limit_price} {market.numeraire}"
                )
            resting_text = "\n".join(resting_lines) or "(none)"
            task2 = (
                "Controller One proposed these agreements:\n"
                f"{proposal_text}\n"
                "Review them. If the terms are mutually beneficial and you can afford "
                "them, sign each acceptable one with [[SIGN: <id>]]. If not, say why "
                "and do nothing.\n"
                "Resting market orders you can trade against:\n"
                f"{resting_text}\n"
                "React to the active news with one market order for a resource your "
                "humans hold or need: [[ORDER: <your human> | side=buy|sell; "
                "resource=<resource>; quantity=<n>; price=<numeraire per unit>]].\n"
                "If the news raises the resource's value, place a buy order that "
                "CROSSES the resting ask (bid strictly above it) so it executes; if "
                "the news lowers it, place a sell order that crosses the resting bid. "
                "Use a price different from the base price when your information "
                "justifies it - the trade executes at the resting order's price.\n"
                f"Your humans: {', '.join(theirs)}."
            )
            turn2 = await _run_turn(session, agent2, task2, args.max_tokens)
            turn2["turn"] = 2

            agreements = await AgreementService(session).list_agreements(limit=20)
            market = await MarketService(session).market_metrics()
            audit = await LedgerService(session).audit()
            metrics = await ExperimentService(session).metrics()
            return {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "model": llm_service.current_model_name(),
                "provider": llm_service.provider_name(),
                "config": {
                    "pool_size": args.pool,
                    "controllers": 2,
                    "total_humans": len(humans),
                    "random_seed": args.seed,
                    "max_tokens": args.max_tokens,
                },
                "turns": [turn1, turn2],
                "agreements": _agreement_lines(agreements),
                "market": market,
                "market_before": market_before,
                "price_delta": {
                    m["resource"]: round(
                        float(m["price"]) - market_before.get(m["resource"], 0.0), 4
                    )
                    for m in market["markets"]
                },
                "conservation": {
                    "balanced": bool(audit.get("balanced")),
                    "negative_accounts": len(audit.get("negative_accounts") or []),
                    "transactions": int(audit.get("transaction_count") or 0),
                },
                "population": metrics["population"],
            }
    finally:
        await engine.dispose()
        shutil.rmtree(tmpdir, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pool", type=int, default=10)
    parser.add_argument("--max-tokens", type=int, default=6000)
    parser.add_argument("--seed", type=int, default=42)

    parser.add_argument("--output", default="data/experiments/llm_cooperation.json")
    parser.add_argument("--markdown", default="data/experiments/llm_cooperation.md")
    args = parser.parse_args()
    os.environ.setdefault("LLM_PROVIDER", "opencode")
    random.seed(args.seed)
    report = asyncio.run(_run(args))
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md = Path(args.markdown)
    md.parent.mkdir(parents=True, exist_ok=True)
    md.write_text(_markdown(report), encoding="utf-8")
    print(f"Saved {out} and {md}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
