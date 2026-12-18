"""Stage 14 tests: executing LLM cooperation directives (orders, news, trades)."""
import asyncio
import os

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession

from app.models.models import (
    Agent, Agreement, Base, Human, LedgerTransaction, MarketOrder, NewsEvent,
)
from app.services.cooperation_service import CooperationService
from app.services.ledger_service import LedgerService
from app.services.market_service import MarketService
from app.services.world_service import WorldService


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="cooperation.db"):
    db = os.path.join(tmp_path, name)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    s = Session()
    s.add(Agent(id=1, name="Controller One", topic="Anthropology", knowledge="k", memory=[]))
    s.add(Agent(id=2, name="Controller Two", topic="Economics", knowledge="k", memory=[]))
    await s.commit()
    await WorldService(s).seed_world()
    humans = list((await s.execute(select(Human).order_by(Human.id))).scalars().all())
    for idx, human in enumerate(humans):
        human.controller_agent_id = 1 if idx < 6 else 2
    await s.commit()
    return engine, s, humans


def test_cooperation_directives_create_order_news_and_cross_controller_trade(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path)
        try:
            aya, mala = humans[0], humans[6]
            genesis_before = int((await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "genesis")
            )).scalar_one())
            water_base = (await MarketService(s).get_market("water")).base_price

            agent1 = await s.get(Agent, 1)
            text = (
                "I propose cooperation and a market signal.\n"
                "[[ORDER: Aya | side=sell; resource=water; quantity=1; price=1.0]]\n"
                "[[NEWS: River flooding risk upstream | resource=water; sentiment=0.4; "
                "magnitude=0.2; category=environment]]\n"
                "[[TRADE: from=Aya; give=water; amount=1; to=Mala; receive=food; "
                "receive_amount=1; title=Water for food]]"
            )
            result = await CooperationService(s).execute_directives(agent1, text)
            assert result["errors"] == []
            assert len(result["directives"]["orders"]) == 1
            assert len(result["directives"]["news"]) == 1
            assert len(result["directives"]["trades"]) == 1

            order = result["actions"]["order_actions"][0]
            assert order["ok"] is True and order["status"] == "open"
            assert order["resource"] == "water" and order["side"] == "sell"
            news = result["actions"]["news_actions"][0]
            assert news["ok"] is True and news["news_id"]
            contract = result["actions"]["contract_actions"][0]
            assert contract["ok"] is True and contract["status"] == "proposed", contract
            agreement_id = contract["agreement_id"]

            # A real order (agents decide) moves the emergent quote.
            water = await MarketService(s).get_market("water")
            assert water.price == 1.0
            assert water.price > water_base

            assert int((await s.execute(
                select(func.count(MarketOrder.id))
            )).scalar_one()) == 1
            assert int((await s.execute(
                select(func.count(NewsEvent.id))
            )).scalar_one()) == 1
            agreement = await s.get(Agreement, agreement_id)
            assert (agreement.terms or {}).get("status") == "proposed"

            # The counterparty (Controller Two) accepts: the trade executes.
            ledger = LedgerService(s)
            aya_water = float((await ledger.find_account("human", aya.id, "water")).balance)
            mala_food = float((await ledger.find_account("human", mala.id, "food")).balance)
            agent2 = await s.get(Agent, 2)
            signed = await CooperationService(s).execute_directives(
                agent2, f"Terms are fair. [[SIGN: {agreement_id}]]"
            )
            assert signed["errors"] == []
            assert signed["actions"]["contract_actions"][0]["ok"] is True
            assert signed["actions"]["contract_actions"][0]["status"] == "completed"

            await s.refresh(agreement)
            assert (agreement.terms or {}).get("status") == "completed"
            assert float((await ledger.find_account("human", aya.id, "water")).balance) == aya_water - 1.0
            assert float((await ledger.find_account("human", mala.id, "food")).balance) == mala_food - 1.0
            # Both legs really moved through the ledger.
            trade_txs = int((await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "trade")
            )).scalar_one())
            assert trade_txs == 2
            audit = await ledger.audit()
            assert audit["balanced"] is True and audit["negative_accounts"] == []
            genesis_after = int((await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "genesis")
            )).scalar_one())
            assert genesis_after == genesis_before
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_invalid_cooperation_directives_are_reported_not_raised(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "invalid.db")
        try:
            agent1 = await s.get(Agent, 1)
            text = (
                "[[ORDER: Nobody | side=sell; resource=water; quantity=1; price=1]]\n"
                "[[NEWS: | resource=water]]\n"
                "[[SIGN: 9999]]\n"
                "[[LOAN: lender=Nobody; borrower=Mala; resource=water; amount=1; due_hours=1]]"
            )
            result = await CooperationService(s).execute_directives(agent1, text)
            assert result["errors"] == []
            orders = result["actions"]["order_actions"]
            assert orders and orders[0]["ok"] is False
            news = result["actions"]["news_actions"]
            assert news and news[0]["ok"] is False
            contracts = result["actions"]["contract_actions"]
            assert contracts and all(c["ok"] is False for c in contracts)
            # Nothing was invented in the database.
            assert int((await s.execute(select(func.count(MarketOrder.id)))).scalar_one()) == 0
            assert int((await s.execute(select(func.count(NewsEvent.id)))).scalar_one()) == 0
            assert (await LedgerService(s).audit())["balanced"] is True
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())
