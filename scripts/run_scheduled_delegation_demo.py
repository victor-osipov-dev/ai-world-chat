"""Stage 20 demo: clock-scheduled delegated production contract.

Fresh isolated world with two controllers. Controller One (client, Aya) pays
2 kg fish into escrow and delegates one stone axe to Controller Two (supplier).
On the supplier's signature the goal is planned and scheduled automatically;
advancing the simulation clock by 3 days makes the supplier's humans work their
06:00-14:00 blocks, smelt/knap/assemble the axe, deliver it to the client and
release the escrow payment. A second rush contract (0.6-minute deadline)
misses its deadline and is breached with escrow refund.

Writes data/experiments/scheduled_delegation_demo.{json,md}.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models.models import Agent, Agreement, Base, Human, LedgerTransaction, ResourceDeposit
from app.services.contract_service import ContractService
from app.services.ledger_service import LedgerService
from app.services.production_service import ProductionService
from app.services.world_service import WorldService

OUT_JSON = Path("data/experiments/scheduled_delegation_demo.json")
OUT_MD = Path("data/experiments/scheduled_delegation_demo.md")
REQ = {"handle_length_m": 0.45, "edge": "sharp", "binding": "secure"}
VER = ["edge_sharp", "binding_secure"]


async def run_demo() -> dict:
    tmp = tempfile.mkdtemp(prefix="world_sched_demo_")
    engine = create_async_engine(f"sqlite+aiosqlite:///{os.path.join(tmp, 'demo.db')}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    s = Session()
    try:
        s.add(Agent(id=1, name="Controller One", topic="Anthropology", knowledge="k", memory=[]))
        s.add(Agent(id=2, name="Controller Two", topic="Engineering", knowledge="k", memory=[]))
        await s.commit()
        world = WorldService(s)
        await world.seed_world()
        humans = list((await s.execute(select(Human).order_by(Human.id))).scalars().all())
        client = humans[0]
        supplier_humans = [h for h in humans if h.controller_agent_id == 2]
        ledger = LedgerService(s)
        dep = (await s.execute(
            select(ResourceDeposit).where(ResourceDeposit.resource_type == "fish")
            .order_by(ResourceDeposit.id).limit(1)
        )).scalar_one()
        src = await ledger.find_account("deposit", dep.id, "fish")
        dst = await ledger.get_or_create_account("human", client.id, "fish", dep.unit)
        await ledger.transfer(
            src.id, dst.id, 5.0, kind="extraction",
            description="Demo: client fish budget", sim_minute=360,
            meta={"purpose": "demo_payment_budget"},
        )
        await s.commit()
        genesis_before = (await s.execute(
            select(func.count(LedgerTransaction.id)).where(LedgerTransaction.kind == "genesis")
        )).scalar_one()

        cs = ContractService(s)
        proposed = await cs.create_production_contract(
            1, client.name, 2, "stone_axe", 1, "piece", REQ, VER,
            title="Axe for fish", deadline_hours=168.0,
            payment_resource="fish", payment_amount=2.0,
        )
        signed = await cs.sign(proposed["agreement_id"], 2)
        goal = await ProductionService(s).get_goal(signed["goal_id"])
        schedule = {
            "goal_id": goal["id"],
            "status": goal["status"],
            "scheduled_start_minute": goal["result"].get("scheduled_start_minute"),
            "scheduled_end_minute": goal["result"].get("scheduled_end_minute"),
            "work_blocks": len(goal["work_blocks"]),
            "operations": len(goal["operations"]),
        }
        adv = await world.advance_clock(3 * 1440)
        agreement = await s.get(Agreement, proposed["agreement_id"])
        terms = dict(agreement.terms)
        client_after = await ledger.account_balances("human", client.id)
        escrow = await ledger.find_account(
            "production_escrow", proposed["agreement_id"], "fish"
        )
        audit = await ledger.audit()

        # Rush contract that breaches its 0.6-minute deadline and refunds escrow.
        rush = await cs.create_production_contract(
            1, client.name, 2, "stone_axe", 1, "piece", REQ, VER,
            title="Rush axe", deadline_hours=0.01,
            payment_resource="fish", payment_amount=2.0,
        )
        await cs.sign(rush["agreement_id"], 2)
        breach_adv = await world.advance_clock(1)
        breach_ag = await s.get(Agreement, rush["agreement_id"])
        genesis_after = (await s.execute(
            select(func.count(LedgerTransaction.id)).where(LedgerTransaction.kind == "genesis")
        )).scalar_one()
        return {
            "timestamp": datetime.utcnow().isoformat(),
            "world": "fresh temp SQLite world seeded from app/assets/geo/world_seed.json",
            "client": {"human": client.name, "agent_id": 1},
            "supplier_agent_id": 2,
            "supplier_humans": len(supplier_humans),
            "escrow_before": 2.0,
            "schedule": schedule,
            "advance_days": 3,
            "production_summary": {
                "completed_operations": len(adv["production"]["completed_operations"]),
                "goals_verified": adv["production"]["goals_verified"],
                "goals_failed": adv["production"]["goals_failed"],
                "pending_operations": adv["production"]["pending_operations"],
            },
            "signed_contract": {
                "agreement_id": proposed["agreement_id"],
                "goal_id": signed["goal_id"],
                "scheduled": signed["terms"].get("scheduled"),
                "schedule": signed["terms"].get("schedule"),
            },
            "settled_contract": {
                "status": terms.get("status"),
                "delivery": terms.get("delivery"),
                "payment": terms.get("payment"),
                "payment_recipient_human_id": terms.get("payment_recipient_human_id"),
                "payment_locked": terms.get("payment_locked"),
            },
            "client_stocks_after": {
                "stone_axe": client_after.get("stone_axe", {}).get("balance"),
                "fish": client_after.get("fish", {}).get("balance"),
            },
            "escrow_after": round(float(escrow.balance or 0.0), 6) if escrow else None,
            "ledger": {
                "balanced": audit["balanced"],
                "production_transactions": audit["production_transactions"],
                "delivery_payment_transactions": audit["transaction_count"],
                "unproven_production": audit["unproven_production"],
                "negative_accounts": audit["negative_accounts"],
                "genesis_before": genesis_before,
                "genesis_after": genesis_after,
            },
            "breach_demo": {
                "agreement_id": rush["agreement_id"],
                "status": breach_ag.terms.get("status"),
                "error": breach_ag.terms.get("error"),
                "refund": breach_ag.terms.get("refund"),
                "breached": breach_adv["production_contracts"]["breached"],
            },
        }
    finally:
        await s.close()
        await engine.dispose()


def write_reports(report: dict) -> None:
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    sched = report["schedule"]
    settled = report["settled_contract"]
    lines = [
        "# Stage 20 demo: scheduled delegated production contract",
        "",
        f"Run at {report['timestamp']} on a {report['world']}.",
        f"Client: {report['client']['human']} (agent {report['client']['agent_id']}); "
        f"supplier: agent {report['supplier_agent_id']} with {report['supplier_humans']} humans.",
        "",
        "## Schedule (on supplier signature)",
        "",
        f"- Goal **#{sched['goal_id']}**: **{sched['status']}**, "
        f"start minute **{sched['scheduled_start_minute']}**, "
        f"end minute **{sched['scheduled_end_minute']}**",
        f"- **{sched['work_blocks']} work blocks** across **{sched['operations']} operations** "
        "(06:00–14:00, ≤8 h per human per day)",
        "",
        "## After advancing 3 simulated days",
        "",
        f"- Production: {report['production_summary']}",
        f"- Contract status: **{settled['status']}**; delivered "
        f"**{settled['delivery']['quantity']:g} {settled['delivery']['resource']}** to human "
        f"#{settled['delivery']['to_human_id']}",
        f"- Payment released: **{settled['payment']['amount']:g}** to "
        f"{settled['payment']['recipient']} (escrow locked: {settled['payment_locked']})",
        f"- Client stocks: {report['client_stocks_after']}",
        f"- Escrow remaining: {report['escrow_after']}",
        "",
        "## Ledger",
        "",
        f"- Balanced: **{report['ledger']['balanced']}**, production transactions: "
        f"**{report['ledger']['production_transactions']}**, unproven: "
        f"**{len(report['ledger']['unproven_production'])}**, negative accounts: "
        f"**{len(report['ledger']['negative_accounts'])}**",
        f"- Genesis before/after: **{report['ledger']['genesis_before']} → "
        f"{report['ledger']['genesis_after']}** (no new genesis)",
        "",
        "## Deadline breach demo (0.6-minute rush contract)",
        "",
        f"- Contract #{report['breach_demo']['agreement_id']}: "
        f"**{report['breach_demo']['status']}** — {report['breach_demo']['error']}",
        f"- Escrow refunded: **{report['breach_demo']['refund']['amount']:g}**",
        "",
    ]
    OUT_MD.write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    report = asyncio.run(run_demo())
    write_reports(report)
    print(f"Saved {OUT_JSON} and {OUT_MD}")
    print(json.dumps({
        "schedule": report["schedule"],
        "settled": report["settled_contract"],
        "breach": report["breach_demo"]["status"],
        "ledger": report["ledger"],
    }, ensure_ascii=False, indent=2))
