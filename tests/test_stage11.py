"""Stage 11 tests: ledger-backed markets, order matching and news shocks."""
import asyncio
import os

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession

from app.models.models import (
    Agent, Base, EventLog, Human, LedgerTransaction, Market, MarketOrder,
    MarketPricePoint, MarketTrade, NewsEvent, ResourceDeposit,
)
from app.services.agent_service import AgentService, NEWS_RE, ORDER_RE
from app.services.experiment_service import ExperimentService, run_scenario_experiment
from app.services.ledger_service import LedgerService
from app.services.market_service import MarketError, MarketService
from app.services.scenario_service import ScenarioService
from app.services.world_service import WorldService


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="market.db", agents=2):
    db = os.path.join(tmp_path, name)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    s = Session()
    s.add(Agent(id=1, name="Controller One", topic="Economics", knowledge="k", memory=[]))
    if agents > 1:
        s.add(Agent(id=2, name="Controller Two", topic="Sociology", knowledge="k", memory=[]))
    await s.commit()
    await WorldService(s).seed_world()
    humans = list((await s.execute(select(Human).order_by(Human.id))).scalars().all())
    for idx, human in enumerate(humans):
        human.controller_agent_id = 1 if agents == 1 or idx < 6 else 2
    await s.commit()
    return engine, s, humans


async def _give(s, human, resource, amount):
    """Move resources from a real deposit to a human (never minted)."""
    deposit = (await s.execute(
        select(ResourceDeposit).where(ResourceDeposit.resource_type == resource).limit(1)
    )).scalar_one_or_none()
    assert deposit is not None, f"no deposit for {resource}"
    ledger = LedgerService(s)
    src = await ledger.find_account("deposit", deposit.id, resource)
    dst = await ledger.get_or_create_account("human", human.id, resource)
    await ledger.transfer(
        src.id, dst.id, amount, kind="extraction",
        description=f"Test provision for {human.name}", sim_minute=0,
    )
    await s.commit()
    return src, dst


def _goal_price(metrics, resource):
    return next(m["price"] for m in metrics["market"]["markets"] if m["resource"] == resource)


def test_news_informs_without_repricing_and_orders_move_price(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "news.db")
        try:
            svc = MarketService(s)
            markets = await svc.ensure_markets()
            assert [m.resource_type for m in markets] == [
                "food", "water", "fish", "wild_game", "grain", "wood",
            ]
            assert await svc.ensure_markets() == markets  # idempotent
            food = await svc.get_market("food")
            base = food.base_price
            assert food.price == base

            news = await svc.publish_news(
                "Drought hits the Horn of Africa", category="drought",
                resource_type="food", sentiment=-1.0, magnitude=-0.3,
                expires_days=1, sim_minute=360,
            )
            assert news["resource_type"] == "food"
            assert news["price_at_publication"]["food"] == base
            # Publishing news alone NEVER moves the price: agents must act.
            assert (await svc.get_market("food")).price == base
            assert (await svc.get_market("water")).price == (await svc.get_market("water")).base_price
            points = await svc.price_history("food")
            assert all(p["cause"] != "news" for p in points)
            logs = int((await s.execute(
                select(func.count(EventLog.id)).where(EventLog.event_type == "news_published")
            )).scalar_one())
            assert logs == 1

            # An agent reacts to the news with a real order: now the book moves.
            aya = humans[0]
            order = await svc.place_order(1, aya.id, "water", "buy", 1.0, 2.0, sim_minute=360)
            assert order["status"] == "open"
            water = await svc.get_market("water")
            assert water.price == 2.0  # best bid, no synthetic average
            assert water.price > water.base_price
            quote_points = await svc.price_history("water")
            assert quote_points and quote_points[-1]["cause"] == "orders"

            # News expires after one day and stops being active.
            advanced = await svc.advance(360 + 2 * 1440)
            assert advanced["expired_news"] >= 1
            assert await svc.list_news(active_only=True) == []

            # Market-wide news is informational for every market: no repricing.
            prices_before = {
                m.resource_type: m.price for m in await svc.ensure_markets()
            }
            await svc.publish_news(
                "Global epidemic", sentiment=-1.0, magnitude=-0.5,
                expires_days=3, sim_minute=360 + 2 * 1440,
            )
            prices_after = {
                m.resource_type: m.price for m in await svc.ensure_markets()
            }
            assert prices_after == prices_before

            with pytest.raises(MarketError):
                await svc.publish_news("Bad market", resource_type="unobtainium")
            with pytest.raises(MarketError):
                await svc.publish_news("   ")
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_order_matching_escrow_and_cancel_are_ledger_conserved(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "orders.db")
        try:
            aya, mala = humans[0], humans[6]
            await _give(s, aya, "water", 2.0)
            ledger = LedgerService(s)
            genesis_before = int((await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "genesis")
            )).scalar_one())
            aya_food = float((await ledger.find_account("human", aya.id, "food")).balance)
            aya_water = float((await ledger.find_account("human", aya.id, "water")).balance)
            mala_food = float((await ledger.find_account("human", mala.id, "food")).balance)
            mala_water = float((await ledger.find_account("human", mala.id, "water")).balance)

            svc = MarketService(s)
            sell = await svc.place_order(1, aya.id, "water", "sell", 2.0, 1.5, sim_minute=360)
            assert sell["status"] == "open" and sell["trades"] == []
            assert sell["remaining"] == 2.0
            escrow = await ledger.find_account("market_escrow", sell["id"], "water")
            assert escrow.balance == 2.0
            assert (await ledger.find_account("human", aya.id, "water")).balance == aya_water - 2.0

            buy = await svc.place_order(2, mala.id, "water", "buy", 1.0, 2.0, sim_minute=360)
            assert buy["status"] == "filled"
            assert len(buy["trades"]) == 1
            trade = buy["trades"][0]
            assert trade["price"] == 1.5 and trade["quantity"] == 1.0

            # Seller got 1.5 food; buyer paid 1.5 and got 0.5 back from escrow.
            assert float((await ledger.find_account("human", aya.id, "food")).balance) == aya_food + 1.5
            assert float((await ledger.find_account("human", mala.id, "water")).balance) == mala_water + 1.0
            assert float((await ledger.find_account("human", mala.id, "food")).balance) == mala_food - 1.5
            buy_escrow = await ledger.find_account("market_escrow", buy["id"], "food")
            assert round(float(buy_escrow.balance), 6) == 0.0

            sell_row = await s.get(MarketOrder, sell["id"])
            assert sell_row.status == "partial" and sell_row.filled == 1.0

            trades = list((await s.execute(select(MarketTrade))).scalars().all())
            assert len(trades) == 1 and trades[0].price == 1.5 and trades[0].quantity == 1.0
            market = await svc.get_market("water")
            assert market.trades == 1 and market.volume == 1.0
            # The price is the last executed trade, not a synthetic average.
            assert market.price == trades[0].price == 1.5

            cancelled = await svc.cancel_order(sell["id"], 1, sim_minute=360)
            assert cancelled["status"] == "cancelled"
            assert cancelled["released"] == 1.0
            assert (await ledger.find_account("human", aya.id, "water")).balance == aya_water - 1.0
            with pytest.raises(MarketError):
                await svc.cancel_order(sell["id"], 1)

            # Ownership, balance and input validation.
            with pytest.raises(MarketError):
                await svc.place_order(2, aya.id, "water", "sell", 1.0, 1.0)
            with pytest.raises(MarketError):
                await svc.place_order(2, mala.id, "water", "buy", 1.0, 1000.0)
            with pytest.raises(MarketError):
                await svc.place_order(2, mala.id, "water", "hold", 1.0, 1.0)
            with pytest.raises(MarketError):
                await svc.place_order(2, mala.id, "water", "buy", 0.0, 1.0)

            audit = await ledger.audit()
            assert audit["balanced"] is True
            assert audit["negative_accounts"] == []
            genesis_after = int((await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "genesis")
            )).scalar_one())
            assert genesis_after == genesis_before
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_news_and_order_markers_are_parsed_stripped_and_applied(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "markers.db", agents=1)
        try:
            aya = humans[0]
            await _give(s, aya, "water", 2.0)
            text = (
                "We should prepare for drought. "
                "[[NEWS: Drought ahead | resource=food; sentiment=-0.6; category=drought]] "
                "[[ORDER: Aya | side=sell; resource=water; quantity=1; price=1.2]]"
            )
            assert len(NEWS_RE.findall(text)) == 1
            assert len(ORDER_RE.findall(text)) == 1
            stripped = ORDER_RE.sub('', NEWS_RE.sub('', text)).strip()
            assert stripped == "We should prepare for drought."

            parsed_news = AgentService._parse_news_spec(
                "Drought ahead | resource=food; sentiment=-0.6; category=drought"
            )
            assert parsed_news["headline"] == "Drought ahead"
            assert parsed_news["resource_type"] == "food"
            assert parsed_news["sentiment"] == -0.6
            assert parsed_news["category"] == "drought"
            assert AgentService._parse_news_spec("   ") is None

            parsed_order = AgentService._parse_order_spec(
                "Aya | side=sell; resource=water; quantity=1; price=1.2"
            )
            assert parsed_order == {
                "human": "Aya", "side": "sell", "resource": "water",
                "quantity": 1.0, "price": 1.2,
            }
            assert AgentService._parse_order_spec("no separator") is None
            assert AgentService._parse_order_spec("Aya | side=sell; resource=water; quantity=0; price=1") is None

            agent = await s.get(Agent, 1)
            svc = AgentService(s)
            memory: list = []
            news_results = await svc._apply_news_actions(agent, [
                "Drought ahead | resource=food; sentiment=-0.6; category=drought",
                "| resource=food",
            ], memory)
            assert news_results[0]["ok"] is True
            assert news_results[0]["price_at_publication"]
            assert news_results[1]["ok"] is False
            order_results = await svc._apply_market_orders(agent, [
                ("Aya", "side=sell; resource=water; quantity=1; price=1.2"),
                ("Nobody", "side=sell; resource=water; quantity=1; price=1.2"),
                ("Aya", "side=hold; resource=water; quantity=1; price=1"),
            ], memory)
            assert order_results[0]["ok"] is True
            assert order_results[0]["status"] == "open"
            assert order_results[1]["ok"] is False
            assert order_results[2]["ok"] is False
            assert any("Drought ahead" in m.get("content", "") for m in memory)
            assert any("not under my control" in m.get("content", "") for m in memory)
            await s.commit()

            assert int((await s.execute(
                select(func.count(NewsEvent.id))
            )).scalar_one()) == 1
            assert int((await s.execute(
                select(func.count(MarketOrder.id))
            )).scalar_one()) == 1
            assert (await LedgerService(s).audit())["balanced"] is True
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_market_metrics_and_market_news_scenario(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "metrics.db")
        try:
            svc = MarketService(s)
            await svc.ensure_markets()
            food_base = (await svc.get_market("food")).base_price
            await svc.publish_news("Harvest failure", resource_type="food",
                                   sentiment=-1.0, magnitude=-0.25, sim_minute=360)
            metrics = await ExperimentService(s).metrics()
            market = metrics["market"]
            assert len(market["markets"]) == 6
            assert market["totals"]["active_news"] >= 1
            # News alone does not move the price; only orders/trades do.
            assert _goal_price(metrics, "food") == food_base
            assert market["news"][0]["headline"] == "Harvest failure"
            assert market["news"][0]["price_at_publication"]["food"] == food_base
        finally:
            await s.close()
            await engine.dispose()

        names = [row["name"] for row in ScenarioService.catalog()]
        assert "market_news" in names
        assert len(ScenarioService.scripted_news("market_news")) == 2

        report = await run_scenario_experiment(
            "market_news", days=1, agent_count=1, random_seed=42, pool_size=2,
        )
        baseline, variant = report["baseline"], report["variant"]
        assert report["runs"]["variant"]["config"]["scripted_news"] == 2
        assert variant["active_news"] >= 2
        # Without agent decisions news is informational only: prices are equal.
        # The influence of news is demonstrated in the order-driven test above.
        assert variant["price_food"] == baseline["price_food"]
        assert variant["price_fish"] == baseline["price_fish"]
        assert baseline["ledger_balanced"] is True
        assert variant["ledger_balanced"] is True
    run(scenario())
