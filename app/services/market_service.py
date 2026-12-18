"""Ledger-backed resource market with news-driven prices.

The market is a barter limit-order book: each market trades one resource
against a numeraire resource (for example water priced in food). Orders lock
their offered resource in an escrow account, matching moves both legs through
the double-entry ledger, and cancellation releases the escrow. Nothing is
minted: every unit traded already existed on a human's account.

Prices come from two real signals: active news (a drought pushes food/water
prices up or down depending on its sentiment) and the imbalance between open
buy and sell orders. Every price change is recorded in `market_price_points`,
so the effect of a news item can be measured after the fact.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.models import (
    EventLog, Human, Market, MarketOrder, MarketPricePoint, MarketTrade,
    NewsEvent, SimulationState,
)
from app.core.parameters import MINUTES_PER_DAY, get as param
from app.services.ledger_service import LedgerService, EPS

ESCROW_OWNER = "market_escrow"
PRICE_FLOOR = 0.05

# Barter pairing of each market. Prices follow the labor theory of value:
# the exchange ratio equals relative labor time per unit (h/kg or h/L), so a
# unit of a resource that takes twice as long to obtain costs twice as much of
# the numeraire. The labor contents live in the parameter registry.
MARKET_NUMERAIRES: dict[str, str] = {
    "food": "water",
    "water": "food",
    "fish": "food",
    "wild_game": "food",
    "grain": "food",
    "wood": "food",
}


def labor_price(resource: str, numeraire: str) -> float:
    return round(
        float(param(f"market.labor_hours_per_kg.{resource}"))
        / float(param(f"market.labor_hours_per_kg.{numeraire}")),
        4,
    )


# resource -> (base price in numeraire, numeraire)
DEFAULT_MARKETS: dict[str, tuple[float, str]] = {
    resource: (labor_price(resource, numeraire), numeraire)
    for resource, numeraire in MARKET_NUMERAIRES.items()
}


class MarketError(ValueError):
    pass


def _round(value: float) -> float:
    return round(float(value or 0.0), 6)


class MarketService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.ledger = LedgerService(session)

    # ---------- setup ----------

    async def _now(self) -> int:
        state = (await self.session.execute(select(SimulationState).limit(1))).scalar_one_or_none()
        return int(state.world_minute) if state else 0

    async def ensure_markets(self, commit: bool = False) -> list[Market]:
        existing = {
            m.resource_type: m
            for m in (await self.session.execute(select(Market))).scalars().all()
        }
        created = False
        for resource, (base_price, numeraire) in DEFAULT_MARKETS.items():
            if resource in existing:
                continue
            market = Market(
                resource_type=resource,
                numeraire=numeraire,
                base_price=base_price,
                price=base_price,
                supply=0.0,
                demand=0.0,
                volume=0.0,
                trades=0,
                last_updated_minute=0,
            )
            self.session.add(market)
            existing[resource] = market
            created = True
        if created:
            await self.session.flush()
        if commit:
            await self.session.commit()
        return [existing[r] for r in DEFAULT_MARKETS if r in existing]

    async def get_market(self, resource: str) -> Market:
        await self.ensure_markets()
        market = (await self.session.execute(
            select(Market).where(Market.resource_type == resource)
        )).scalar_one_or_none()
        if market is None:
            raise MarketError(f"Unknown market resource: {resource}")
        return market

    # ---------- prices and news ----------

    async def _active_news(self, sim_minute: int) -> list[NewsEvent]:
        rows = list((await self.session.execute(
            select(NewsEvent).where(NewsEvent.active == True).order_by(NewsEvent.id)
        )).scalars().all())
        return [
            n for n in rows
            if n.expires_minute is None or int(n.expires_minute) > sim_minute
        ]

    async def _order_imbalance(self, market: Market) -> tuple[float, float, float]:
        orders = list((await self.session.execute(
            select(MarketOrder).where(
                MarketOrder.market_id == market.id,
                MarketOrder.status.in_(("open", "partial")),
            )
        )).scalars().all())
        buy_qty = sum(max(0.0, (o.quantity or 0.0) - (o.filled or 0.0))
                      for o in orders if o.side == "buy")
        sell_qty = sum(max(0.0, (o.quantity or 0.0) - (o.filled or 0.0))
                       for o in orders if o.side == "sell")
        imbalance = (buy_qty - sell_qty) / (buy_qty + sell_qty + 1.0)
        return round(buy_qty, 6), round(sell_qty, 6), round(imbalance, 6)

    async def _best_quotes(self, market: Market) -> tuple[float | None, float | None]:
        orders = list((await self.session.execute(
            select(MarketOrder).where(
                MarketOrder.market_id == market.id,
                MarketOrder.status.in_(("open", "partial")),
            )
        )).scalars().all())
        bids = [float(o.limit_price) for o in orders
                if o.side == "buy" and self._remaining(o) > 1e-6]
        asks = [float(o.limit_price) for o in orders
                if o.side == "sell" and self._remaining(o) > 1e-6]
        return (max(bids) if bids else None, min(asks) if asks else None)

    async def update_prices(self, sim_minute: int, cause: str = "tick") -> list[dict]:
        """Update the reference quote from the order book ONLY.

        News never changes a price by itself. Once a trade exists the price is
        the last executed trade price; before that it is the midpoint of the
        best bid/ask (or the only side). Prices therefore move only when
        participants place orders or trade.
        """
        markets = await self.ensure_markets()
        changes: list[dict] = []
        for market in markets:
            buy_qty, sell_qty, _ = await self._order_imbalance(market)
            best_bid, best_ask = await self._best_quotes(market)
            market.supply = sell_qty
            market.demand = buy_qty
            market.last_updated_minute = sim_minute
            previous = float(market.price or 0.0)
            if int(market.trades or 0) > 0:
                # The last executed trade is the price; no synthetic averaging.
                continue
            if best_bid is not None and best_ask is not None:
                quote = (best_bid + best_ask) / 2.0
            elif best_bid is not None:
                quote = best_bid
            elif best_ask is not None:
                quote = best_ask
            else:
                quote = float(market.base_price or 0.0)
            quote = round(max(PRICE_FLOOR, quote), 4)
            if abs(quote - previous) < 1e-4:
                continue
            market.price = quote
            self.session.add(MarketPricePoint(
                market_id=market.id, price=quote, sim_minute=sim_minute,
                cause=cause,
            ))
            changes.append({
                "resource": market.resource_type,
                "from": previous,
                "to": quote,
                "change_pct": round((quote - previous) / previous * 100.0, 2) if previous else None,
                "cause": cause,
            })
        await self.session.flush()
        return changes

    async def publish_news(self, headline: str, category: str = "general",
                           resource_type: str | None = None, sentiment: float = 0.0,
                           magnitude: float | None = None, expires_days: float = 7.0,
                           source: str = "agent", agent_id: int | None = None,
                           sim_minute: int | None = None,
                           commit: bool = True) -> dict:
        """Publish a news item for agents to act on.

        Prices are NOT changed here: only orders and trades move the market.
        The current prices are recorded so later analysis can compare what
        agents did after reading the news.
        """
        headline = (headline or "").strip()
        if not headline:
            raise MarketError("News headline cannot be empty")
        if resource_type:
            await self.get_market(resource_type)
        sentiment = max(-1.0, min(1.0, float(sentiment or 0.0)))
        if magnitude is None:
            magnitude = 0.25 * sentiment
        magnitude = max(-1.0, min(1.0, float(magnitude)))
        minute = int(sim_minute) if sim_minute is not None else await self._now()
        expires = (
            minute + int(float(expires_days or 0) * MINUTES_PER_DAY)
            if expires_days else None
        )
        news = NewsEvent(
            headline=headline[:500],
            category=(category or "general")[:40],
            resource_type=resource_type,
            sentiment=sentiment,
            magnitude=magnitude,
            source=(source or "agent")[:40],
            agent_id=agent_id,
            published_minute=minute,
            expires_minute=expires,
            active=True,
            payload={},
        )
        self.session.add(news)
        await self.session.flush()

        markets = {
            m.resource_type: m for m in await self.ensure_markets()
        }
        at_publication = {
            resource: float(m.price or 0.0)
            for resource, m in markets.items()
            if resource_type in (None, resource)
        }
        news.payload = {"price_at_publication": at_publication}
        self.session.add(EventLog(
            event_type="news_published",
            agent_id=agent_id,
            payload={
                "news_id": news.id,
                "headline": news.headline,
                "category": news.category,
                "resource_type": news.resource_type,
                "sentiment": news.sentiment,
                "magnitude": news.magnitude,
                "source": news.source,
                "price_at_publication": at_publication,
            },
        ))
        if commit:
            await self.session.commit()
        else:
            await self.session.flush()
        return self.serialize_news(news)

    async def advance(self, sim_minute: int) -> dict:
        """Expire old news and reprice markets at the new simulation minute."""
        await self.ensure_markets()
        expired = list((await self.session.execute(
            select(NewsEvent).where(
                NewsEvent.active == True,
                NewsEvent.expires_minute.isnot(None),
                NewsEvent.expires_minute <= sim_minute,
            )
        )).scalars().all())
        for news in expired:
            news.active = False
        changes = await self.update_prices(sim_minute, cause="tick")
        active = await self._active_news(sim_minute)
        return {
            "expired_news": len(expired),
            "active_news": len(active),
            "price_changes": changes,
        }

    # ---------- orders ----------

    async def _human_account(self, human_id: int, resource: str):
        account = await self.ledger.find_account("human", human_id, resource)
        return account

    async def _escrow_account(self, order_id: int, resource: str):
        return await self.ledger.get_or_create_account(
            ESCROW_OWNER, order_id, resource, unit="unit",
        )

    @staticmethod
    def _remaining(order: MarketOrder) -> float:
        return _round((order.quantity or 0.0) - (order.filled or 0.0))

    @staticmethod
    def _refresh_status(order: MarketOrder) -> None:
        remaining = (order.quantity or 0.0) - (order.filled or 0.0)
        if remaining <= 1e-6:
            order.status = "filled"
        elif (order.filled or 0.0) > 1e-6:
            order.status = "partial"
        else:
            order.status = "open"

    async def place_order(self, agent_id: int, human_id: int, resource: str,
                          side: str, quantity: float, limit_price: float,
                          sim_minute: int | None = None,
                          commit: bool = True) -> dict:
        """Create a limit order, lock its escrow and match it immediately."""
        side = (side or "").strip().lower()
        if side not in ("buy", "sell"):
            raise MarketError("side must be 'buy' or 'sell'")
        quantity = _round(quantity)
        limit_price = _round(limit_price)
        if quantity <= 0:
            raise MarketError("quantity must be positive")
        if limit_price <= 0:
            raise MarketError("limit_price must be positive")
        human = await self.session.get(Human, human_id)
        if human is None or not human.alive:
            raise MarketError(f"Human {human_id} not found or not alive")
        if human.controller_agent_id != agent_id:
            raise MarketError(
                f"Human {human.name} is not controlled by agent {agent_id}"
            )
        market = await self.get_market(resource)
        minute = int(sim_minute) if sim_minute is not None else await self._now()
        escrow_resource = market.numeraire if side == "buy" else market.resource_type
        escrow_amount = _round(
            quantity * limit_price if side == "buy" else quantity
        )
        source = await self._human_account(human_id, escrow_resource)
        if source is None or float(source.balance or 0.0) + EPS < escrow_amount:
            available = float(source.balance) if source else 0.0
            raise MarketError(
                f"Insufficient {escrow_resource}: need {escrow_amount}, have {available}"
            )

        order = MarketOrder(
            market_id=market.id,
            agent_id=agent_id,
            human_id=human_id,
            side=side,
            quantity=quantity,
            limit_price=limit_price,
            filled=0.0,
            status="open",
            escrow_resource=escrow_resource,
            escrow_amount=escrow_amount,
            created_minute=minute,
        )
        self.session.add(order)
        await self.session.flush()

        escrow = await self._escrow_account(order.id, escrow_resource)
        await self.ledger.transfer(
            source.id, escrow.id, escrow_amount, kind="escrow_lock",
            description=f"Market {side} order {order.id}: lock {escrow_amount} {escrow_resource}",
            initiator_agent_id=agent_id, sim_minute=minute,
            meta={"market_id": market.id, "order_id": order.id, "side": side},
        )
        trades = await self._match(order, market, minute)
        if order.status == "filled":
            await self._release_escrow(order, minute, reason="filled order dust")
        await self.update_prices(minute, cause="orders")
        if commit:
            await self.session.commit()
        else:
            await self.session.flush()
        await self.session.refresh(order)
        result = self.serialize_order(order, market)
        result["trades"] = trades
        return result

    async def _match(self, order: MarketOrder, market: Market,
                     sim_minute: int) -> list[dict]:
        opposite_side = "sell" if order.side == "buy" else "buy"
        query = select(MarketOrder).where(
            MarketOrder.market_id == market.id,
            MarketOrder.side == opposite_side,
            MarketOrder.status.in_(("open", "partial")),
            MarketOrder.id != order.id,
        )
        if opposite_side == "sell":
            query = query.order_by(
                MarketOrder.limit_price.asc(), MarketOrder.created_minute.asc(),
                MarketOrder.id.asc(),
            )
        else:
            query = query.order_by(
                MarketOrder.limit_price.desc(), MarketOrder.created_minute.asc(),
                MarketOrder.id.asc(),
            )
        resting_orders = list((await self.session.execute(query)).scalars().all())
        trades: list[dict] = []
        for resting in resting_orders:
            remaining = self._remaining(order)
            if remaining <= 1e-6:
                break
            if order.side == "buy" and order.limit_price < resting.limit_price:
                break
            if order.side == "sell" and order.limit_price > resting.limit_price:
                break
            price = _round(resting.limit_price)
            qty = _round(min(remaining, self._remaining(resting)))
            if qty <= 1e-6:
                continue
            buyer = order if order.side == "buy" else resting
            seller = resting if order.side == "buy" else order
            await self._settle(buyer, seller, market, price, qty, sim_minute)
            order.filled = _round((order.filled or 0.0) + qty)
            resting.filled = _round((resting.filled or 0.0) + qty)
            self._refresh_status(order)
            self._refresh_status(resting)
            trade = MarketTrade(
                market_id=market.id,
                buy_order_id=buyer.id,
                sell_order_id=seller.id,
                buyer_human_id=buyer.human_id,
                seller_human_id=seller.human_id,
                price=price,
                quantity=qty,
                sim_minute=sim_minute,
            )
            self.session.add(trade)
            market.price = price
            market.volume = _round((market.volume or 0.0) + qty)
            market.trades = int(market.trades or 0) + 1
            await self.session.flush()
            trades.append({
                "trade_id": trade.id,
                "price": price,
                "quantity": qty,
                "buyer_human_id": buyer.human_id,
                "seller_human_id": seller.human_id,
                "buy_order_id": buyer.id,
                "sell_order_id": seller.id,
            })
        # Release rounding dust from any order that became fully filled.
        for order_id in {t["buy_order_id"] for t in trades} | {t["sell_order_id"] for t in trades}:
            matched = await self.session.get(MarketOrder, order_id)
            if matched is not None and matched.status == "filled":
                await self._release_escrow(
                    matched, sim_minute, reason="filled order dust"
                )
        return trades

    async def _settle(self, buyer: MarketOrder, seller: MarketOrder, market: Market,
                      price: float, qty: float, sim_minute: int) -> None:
        seller_escrow = await self._human_or_escrow(
            "market_escrow", seller.id, market.resource_type
        )
        buyer_resource = await self.ledger.get_or_create_account(
            "human", buyer.human_id, market.resource_type, unit="unit",
        )
        buyer_escrow = await self._human_or_escrow(
            "market_escrow", buyer.id, market.numeraire
        )
        seller_numeraire = await self.ledger.get_or_create_account(
            "human", seller.human_id, market.numeraire, unit="unit",
        )
        if not all((seller_escrow, buyer_escrow)):
            raise MarketError("Market settlement escrow is missing")

        await self.ledger.transfer(
            seller_escrow.id, buyer_resource.id, qty, kind="market_trade",
            description=(
                f"Market trade {market.resource_type}: {qty} from seller order "
                f"{seller.id} to buyer order {buyer.id}"
            ),
            initiator_agent_id=buyer.agent_id, sim_minute=sim_minute,
            meta={"market_id": market.id, "buy_order_id": buyer.id,
                  "sell_order_id": seller.id, "price": price},
        )
        cost = _round(qty * price)
        await self.ledger.transfer(
            buyer_escrow.id, seller_numeraire.id, cost, kind="market_trade",
            description=(
                f"Market trade {market.resource_type}: {cost} {market.numeraire} "
                f"from buyer order {buyer.id} to seller order {seller.id}"
            ),
            initiator_agent_id=buyer.agent_id, sim_minute=sim_minute,
            meta={"market_id": market.id, "buy_order_id": buyer.id,
                  "sell_order_id": seller.id, "price": price},
        )
        # A buyer who bid above the execution price gets the difference back.
        excess = _round((float(buyer.limit_price) - price) * qty)
        if excess > EPS:
            buyer_numeraire = await self._human_account(buyer.human_id, market.numeraire)
            if buyer_numeraire:
                await self.ledger.transfer(
                    buyer_escrow.id, buyer_numeraire.id, excess, kind="escrow_release",
                    description=f"Market order {buyer.id}: price improvement refund",
                    initiator_agent_id=buyer.agent_id, sim_minute=sim_minute,
                    meta={"market_id": market.id, "order_id": buyer.id},
                )

    async def _human_or_escrow(self, owner_type: str, owner_id: int, resource: str):
        if owner_type == ESCROW_OWNER:
            return await self.ledger.find_account(ESCROW_OWNER, owner_id, resource)
        return await self.ledger.find_account(owner_type, owner_id, resource)

    async def _release_escrow(self, order: MarketOrder, sim_minute: int,
                              reason: str = "escrow release") -> float:
        escrow = await self.ledger.find_account(
            ESCROW_OWNER, order.id, order.escrow_resource
        )
        if not escrow or float(escrow.balance or 0.0) <= EPS:
            return 0.0
        destination = await self._human_account(order.human_id, order.escrow_resource)
        if destination is None:
            raise MarketError("Owner account for escrow release is missing")
        amount = _round(escrow.balance)
        await self.ledger.transfer(
            escrow.id, destination.id, amount, kind="escrow_release",
            description=f"Market order {order.id}: {reason}",
            initiator_agent_id=order.agent_id, sim_minute=sim_minute,
            meta={"order_id": order.id, "reason": reason},
        )
        return amount

    async def cancel_order(self, order_id: int, agent_id: int,
                           sim_minute: int | None = None,
                           commit: bool = True) -> dict:
        order = await self.session.get(MarketOrder, order_id)
        if order is None:
            raise MarketError(f"Order {order_id} not found")
        if order.agent_id != agent_id:
            raise MarketError("Only the agent that placed the order can cancel it")
        if order.status in ("filled", "cancelled"):
            raise MarketError(f"Order {order_id} is already {order.status}")
        minute = int(sim_minute) if sim_minute is not None else await self._now()
        released = await self._release_escrow(order, minute, reason="order cancelled")
        order.status = "cancelled"
        await self.update_prices(minute, cause="orders")
        if commit:
            await self.session.commit()
        else:
            await self.session.flush()
        market = await self.session.get(Market, order.market_id)
        result = self.serialize_order(order, market)
        result["released"] = released
        return result

    # ---------- serialization / metrics ----------

    def serialize_order(self, order: MarketOrder, market: Market | None = None) -> dict:
        return {
            "id": order.id,
            "market_id": order.market_id,
            "resource": market.resource_type if market else None,
            "numeraire": market.numeraire if market else None,
            "agent_id": order.agent_id,
            "human_id": order.human_id,
            "side": order.side,
            "quantity": _round(order.quantity),
            "limit_price": _round(order.limit_price),
            "filled": _round(order.filled),
            "remaining": self._remaining(order),
            "status": order.status,
            "escrow_resource": order.escrow_resource,
            "escrow_amount": _round(order.escrow_amount),
            "created_minute": order.created_minute,
        }

    def serialize_news(self, news: NewsEvent) -> dict:
        payload = news.payload or {}
        return {
            "id": news.id,
            "headline": news.headline,
            "category": news.category,
            "resource_type": news.resource_type,
            "sentiment": round(float(news.sentiment or 0.0), 4),
            "magnitude": round(float(news.magnitude or 0.0), 4),
            "source": news.source,
            "agent_id": news.agent_id,
            "published_minute": news.published_minute,
            "expires_minute": news.expires_minute,
            "active": bool(news.active),
            "price_at_publication": payload.get("price_at_publication") or {},
        }

    async def market_metrics(self, active_limit: int = 5,
                             trades_limit: int = 10) -> dict:
        await self.ensure_markets()
        markets = list((await self.session.execute(
            select(Market).order_by(Market.id)
        )).scalars().all())
        orders = list((await self.session.execute(
            select(MarketOrder).where(MarketOrder.status.in_(("open", "partial")))
        )).scalars().all())
        open_by_market: dict[int, dict[str, int]] = {}
        for order in orders:
            bucket = open_by_market.setdefault(order.market_id, {"buy": 0, "sell": 0})
            bucket[order.side] = bucket.get(order.side, 0) + 1
        market_rows = []
        for market in markets:
            price = float(market.price or 0.0)
            base = float(market.base_price or 0.0)
            market_rows.append({
                "resource": market.resource_type,
                "numeraire": market.numeraire,
                "base_price": base,
                "price": round(price, 4),
                "change_pct": round((price - base) / base * 100.0, 2) if base else None,
                "supply": _round(market.supply),
                "demand": _round(market.demand),
                "volume": _round(market.volume),
                "trades": int(market.trades or 0),
                "open_orders": open_by_market.get(market.id, {"buy": 0, "sell": 0}),
            })
        active_news = list((await self.session.execute(
            select(NewsEvent).where(NewsEvent.active == True)
            .order_by(NewsEvent.id.desc()).limit(active_limit)
        )).scalars().all())
        recent_trades = list((await self.session.execute(
            select(MarketTrade).order_by(MarketTrade.id.desc()).limit(trades_limit)
        )).scalars().all())
        return {
            "markets": market_rows,
            "totals": {
                "volume": _round(sum(m["volume"] for m in market_rows)),
                "trades": sum(m["trades"] for m in market_rows),
                "open_orders": len(orders),
                "active_news": len(active_news),
            },
            "news": [self.serialize_news(n) for n in active_news],
            "recent_trades": [
                {
                    "id": t.id,
                    "market_id": t.market_id,
                    "price": _round(t.price),
                    "quantity": _round(t.quantity),
                    "buyer_human_id": t.buyer_human_id,
                    "seller_human_id": t.seller_human_id,
                    "sim_minute": t.sim_minute,
                }
                for t in recent_trades
            ],
        }

    async def list_news(self, limit: int = 20, active_only: bool = False) -> list[dict]:
        query = select(NewsEvent).order_by(NewsEvent.id.desc()).limit(max(1, min(limit, 200)))
        if active_only:
            query = query.where(NewsEvent.active == True)
        rows = list((await self.session.execute(query)).scalars().all())
        return [self.serialize_news(n) for n in rows]

    async def price_history(self, resource: str, limit: int = 50) -> list[dict]:
        market = await self.get_market(resource)
        points = list((await self.session.execute(
            select(MarketPricePoint)
            .where(MarketPricePoint.market_id == market.id)
            .order_by(MarketPricePoint.id.desc()).limit(limit)
        )).scalars().all())
        return [
            {
                "price": round(float(p.price), 4),
                "sim_minute": p.sim_minute,
                "cause": p.cause,
                "news_id": p.news_id,
                "created_at": p.created_at.isoformat() if p.created_at else None,
            }
            for p in reversed(points)
        ]
