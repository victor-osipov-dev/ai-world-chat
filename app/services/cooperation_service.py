"""Parse and execute an agent's cooperation directives in one place.

The LLM reply contains action markers (orders, news, loans, trades, contracts,
signatures, plans, travel). This service extracts them and applies them through
the same `AgentService` handlers the live agent turn uses, committing once at
the end. It is also what the real-LLM cooperation benchmark calls, so a canned
reply can be tested without a model.
"""
from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.models import Agent
from app.services.agent_service import (
    AgentService, CONTRACT_RE, DELEGATE_RE, FOCUS_RE, LOAN_RE, MOVE_RE, NEWS_RE,
    ORDER_RE, PLAN_RE, PRODUCE_RE, REPAY_RE, SIGN_RE, TIME_PLAN_RE, TRADE_RE,
)


class CooperationService:
    def __init__(self, session: AsyncSession):
        self.session = session

    @staticmethod
    def parse_directives(text: str) -> dict:
        text = text or ""
        return {
            "plans": [(m.group(1).strip(), m.group(2).strip())
                      for m in PLAN_RE.finditer(text)],
            "time_plans": [(m.group(1).strip(), m.group(2).strip())
                           for m in TIME_PLAN_RE.finditer(text)],
            "moves": [(m.group(1).strip(), m.group(2).strip())
                      for m in MOVE_RE.finditer(text)],
            "orders": [(m.group(1).strip(), m.group(2).strip())
                       for m in ORDER_RE.finditer(text)],
            "news": [m.group(1).strip() for m in NEWS_RE.finditer(text)],
            "focus": [m.group(1).strip() for m in FOCUS_RE.finditer(text)],
            "loans": [m.group(1).strip() for m in LOAN_RE.finditer(text)],
            "signs": [int(m.group(1)) for m in SIGN_RE.finditer(text)],
            "repays": [int(m.group(1)) for m in REPAY_RE.finditer(text)],
            "trades": [m.group(1).strip() for m in TRADE_RE.finditer(text)],
            "contracts": [m.group(1).strip() for m in CONTRACT_RE.finditer(text)],
            "produces": [m.group(1).strip() for m in PRODUCE_RE.finditer(text)],
            "delegates": [m.group(1).strip() for m in DELEGATE_RE.finditer(text)],
        }

    async def execute_directives(self, agent: Agent, text: str,
                                 memory: list | None = None,
                                 commit: bool = True) -> dict:
        """Apply every marker in `text` as this agent's actions."""
        memory = memory if memory is not None else []
        directives = self.parse_directives(text)
        service = AgentService(self.session)
        result: dict = {
            "agent_id": agent.id,
            "agent_name": agent.name,
            "directives": directives,
            "actions": {},
            "errors": [],
        }

        async def apply(name, coro_factory):
            try:
                result["actions"][name] = await coro_factory()
            except Exception as exc:  # one bad directive must not abort the rest
                result["errors"].append({"action": name, "error": f"{type(exc).__name__}: {exc}"})

        await apply("world_orders", lambda: service._apply_world_directives(
            agent, directives["plans"], directives["time_plans"], memory
        ))
        await apply("travel_orders", lambda: service._apply_travel_directives(
            agent, directives["moves"], memory
        ))
        await apply("contract_actions", lambda: service._apply_contract_actions(
            agent, directives["loans"], directives["signs"], directives["repays"],
            memory, trade_specs=directives["trades"],
            contract_specs=directives["contracts"],
        ))
        await apply("focus_actions", lambda: service._apply_focus_actions(
            agent, directives["focus"], memory
        ))
        await apply("news_actions", lambda: service._apply_news_actions(
            agent, directives["news"], memory
        ))
        await apply("order_actions", lambda: service._apply_market_orders(
            agent, directives["orders"], memory
        ))
        await apply("production_actions", lambda: service._apply_production_goals(
            agent, directives["produces"], memory
        ))
        await apply("delegation_actions", lambda: service._apply_production_delegations(
            agent, directives["delegates"], memory
        ))
        if commit:
            await self.session.commit()
        else:
            await self.session.flush()
        result["memory"] = memory
        return result
