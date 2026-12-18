"""Stage 3 tests: ledger-backed loan contracts, signatures, due events, repayment."""
import asyncio
import os

from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy import select

from app.models.models import Base, Agent, Human, WorldEvent
from app.services.world_service import WorldService
from app.services.contract_service import ContractService, ContractError
from app.services.ledger_service import LedgerService
from app.services.agent_service import AgentService


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path):
    db = os.path.join(tmp_path, "test.db")
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    s = Session()
    s.add(Agent(id=1, name="Controller One", topic="Anthropology", knowledge="k", memory=[]))
    s.add(Agent(id=2, name="Controller Two", topic="Economics", knowledge="k", memory=[]))
    await s.commit()
    ws = WorldService(s)
    await ws.seed_world()
    # Give humans 0..5 to controller 1 and 6..11 to controller 2.
    humans = list((await s.execute(select(Human).order_by(Human.id))).scalars().all())
    for idx, h in enumerate(humans):
        h.controller_agent_id = 1 if idx < 6 else 2
    await s.commit()
    return engine, s, ws, humans


def test_cross_controller_loan_sign_disburse_due_and_repay(tmp_path):
    async def scenario():
        engine, s, ws, humans = await _setup(tmp_path)
        try:
            lender, borrower = humans[0], humans[6]  # Aya (ctrl 1), Mala (ctrl 2)
            svc = ContractService(s)
            res = await svc.create_loan(
                1, lender.name, borrower.name, "food", 2.0, due_hours=1, interest_pct=10,
                title="Seed loan",
            )
            aid = res["agreement_id"]
            assert res["status"] == "proposed"
            assert res["terms"]["lender_signed"] is True
            assert res["terms"]["borrower_signed"] is False

            # Controller 1 controls neither borrower only -> cannot sign for borrower.
            # Controller 2 controls borrower -> signs and activates.
            signed = await svc.sign(aid, 2)
            assert signed["status"] == "active"
            assert signed["terms"]["amount_due"] == 2.2

            ledger = LedgerService(s)
            lender_acc = await ledger.find_account("human", lender.id, "food")
            borrower_acc = await ledger.find_account("human", borrower.id, "food")
            assert abs(lender_acc.balance - 3.0) < 1e-6
            assert abs(borrower_acc.balance - 7.0) < 1e-6
            assert (await ledger.audit())["balanced"] is True

            # Due event is queued for borrower's controller.
            events = list((await s.execute(select(WorldEvent).where(WorldEvent.processed == False))).scalars().all())
            due = [e for e in events if e.event_type == "loan_due" and (e.payload or {}).get("agreement_id") == aid]
            assert len(due) == 1 and due[0].target_agent_id == 2

            # Advance past due date -> loan becomes overdue and wakes borrower controller.
            advanced = await ws.advance_clock(2 * 60)
            assert advanced["overdue_loans"] == 1
            agreements = await svc.list_agreements()
            loan = next(a for a in agreements if a["id"] == aid)
            assert loan["terms"]["status"] == "overdue"

            # Repay (routine simulation changed balances; assert the ledger deltas).
            borrower_acc = await ledger.find_account("human", borrower.id, "food")
            lender_acc = await ledger.find_account("human", lender.id, "food")
            before_lender, before_borrower = lender_acc.balance, borrower_acc.balance
            repaid = await svc.repay(aid, 2)
            assert repaid["status"] == "repaid"
            await s.refresh(lender_acc)
            await s.refresh(borrower_acc)
            assert abs(lender_acc.balance - (before_lender + 2.2)) < 1e-5
            assert abs(borrower_acc.balance - (before_borrower - 2.2)) < 1e-5
            assert (await ledger.audit())["balanced"] is True
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_loan_rejects_insufficient_lender_balance_and_wrong_signer(tmp_path):
    async def scenario():
        engine, s, ws, humans = await _setup(tmp_path)
        try:
            svc = ContractService(s)
            # Agent 2 cannot propose a loan between two humans it does not control.
            try:
                await svc.create_loan(2, humans[0].name, humans[1].name, "food", 1.0, 24)
                assert False
            except ContractError:
                pass
            # Both parties controlled by agent 1, but lender has only 5 food -> 100 fails.
            try:
                await svc.create_loan(1, humans[0].name, humans[1].name, "food", 100.0, 24)
                assert False
            except ContractError as e:
                assert "Insufficient" in str(e) or "insufficient" in str(e)
            # An agent controlling neither party cannot sign a proposed loan.
            s.add(Agent(id=3, name="Controller Three", topic="Law", knowledge="k", memory=[]))
            await s.commit()
            res = await svc.create_loan(1, humans[0].name, humans[6].name, "food", 1.0, 24)
            assert res["status"] == "proposed"
            try:
                await svc.sign(res["agreement_id"], 3)
                assert False
            except ContractError:
                pass
            audit = await LedgerService(s).audit()
            assert audit["balanced"] is True
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_agent_marker_directives_apply_without_llm(tmp_path):
    async def scenario():
        engine, s, ws, humans = await _setup(tmp_path)
        try:
            svc = AgentService(s)
            agent = await svc.get_agent(1)
            actions = await svc._apply_contract_actions(
                agent,
                ["lender=Aya; borrower=Kato; resource=food; amount=1; due_hours=12; interest=5; title=Test marker loan"],
                [], [], [],
            )
            await s.commit()
            assert actions and actions[0]["ok"] is True
            assert actions[0]["status"] == "active"  # both humans controlled by agent 1
            aid = actions[0]["agreement_id"]
            results = await svc._apply_contract_actions(agent, [], [], [aid], [])
            await s.commit()
            assert results[0]["action"] == "repay"
            # Kato starts with 5+1, eats some; at current minute no routine ran so 6-1.05=4.95
            assert results[0]["ok"] is True and results[0]["status"] == "repaid"
            assert (await LedgerService(s).audit())["balanced"] is True
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())
