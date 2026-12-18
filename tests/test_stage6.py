"""Stage 6 tests: collateral/escrow loans, default enforcement, program contracts."""
import asyncio
import os

from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession

from app.models.models import (
    Base, Agent, Human, Agreement, Account, LedgerTransaction, ProgramRun,
    WorldEvent, EventLog,
)
from app.services.world_service import WorldService
from app.services.contract_service import ContractService, ContractError
from app.services.ledger_service import LedgerService
from app.services.program_service import ProgramService
from app.services.experiment_service import ExperimentService
from app.services.agent_service import AgentService, CONTRACT_RE, LOAN_RE


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="test.db", extra_agent=False):
    db = os.path.join(tmp_path, name)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    s = Session()
    s.add(Agent(id=1, name="Controller One", topic="Anthropology", knowledge="k", memory=[]))
    s.add(Agent(id=2, name="Controller Two", topic="Economics", knowledge="k", memory=[]))
    if extra_agent:
        s.add(Agent(id=3, name="Controller Three", topic="History", knowledge="k", memory=[]))
    await s.commit()
    ws = WorldService(s)
    await ws.seed_world()
    humans = list((await s.execute(select(Human).order_by(Human.id))).scalars().all())
    for idx, h in enumerate(humans):
        h.controller_agent_id = 1 if idx < 6 else 2
    await s.commit()
    return engine, s, ws, humans


async def _balance(s, owner_type, owner_id, resource):
    ledger = LedgerService(s)
    acc = await ledger.find_account(owner_type, owner_id, resource)
    return float(acc.balance or 0.0) if acc else 0.0


def test_collateral_loan_lock_release_and_conservation(tmp_path):
    async def scenario():
        engine, s, ws, humans = await _setup(tmp_path, "collateral.db")
        try:
            lender, borrower = humans[0], humans[6]  # Aya (ctrl 1), Mala (ctrl 2)
            svc = ContractService(s)
            ledger = LedgerService(s)
            before_audit = await ledger.audit()

            # Insufficient collateral is rejected at proposal time.
            try:
                await svc.create_loan(
                    1, lender.name, borrower.name, "food", 2.0, 24,
                    collateral_resource="water", collateral_amount=50,
                )
                assert False, "insufficient collateral must fail"
            except ContractError as e:
                assert "collateral" in str(e).lower()

            res = await svc.create_loan(
                1, lender.name, borrower.name, "food", 2.0, due_hours=24,
                interest_pct=10, title="Collateral loan",
                collateral_resource="water", collateral_amount=3.0,
                grace_hours=12,
            )
            aid = res["agreement_id"]
            terms = res["terms"]
            assert res["status"] == "proposed"
            assert terms["collateral_resource"] == "water"
            assert terms["collateral_amount"] == 3.0
            assert terms["collateral_locked"] is False
            assert terms["grace_minutes"] == 720
            # Collateral is not moved before the loan activates.
            assert await _balance(s, "human", borrower.id, "water") == 10.0
            assert await _balance(s, "human", borrower.id, "food") == 5.0

            signed = await svc.sign(aid, 2)
            assert signed["status"] == "active"
            assert signed["terms"]["collateral_locked"] is True
            assert await _balance(s, "human", lender.id, "food") == 3.0
            assert await _balance(s, "human", borrower.id, "food") == 7.0
            assert await _balance(s, "human", borrower.id, "water") == 7.0
            assert await _balance(s, "escrow", aid, "water") == 3.0
            assert (await ledger.audit())["balanced"] is True

            repaid = await svc.repay(aid, 2)
            assert repaid["status"] == "repaid"
            assert repaid["terms"]["collateral_locked"] is False
            assert repaid["terms"]["collateral_returned"] == 3.0
            assert abs(await _balance(s, "human", lender.id, "food") - 5.2) < 1e-6
            assert abs(await _balance(s, "human", borrower.id, "food") - 4.8) < 1e-6
            assert await _balance(s, "human", borrower.id, "water") == 10.0
            assert await _balance(s, "escrow", aid, "water") == 0.0

            after_audit = await ledger.audit()
            assert after_audit["balanced"] is True
            assert after_audit["negative_accounts"] == []
            # Resource totals in circulation are unchanged by lock/release/repay.
            assert after_audit["per_resource_in_circulation"] == before_audit["per_resource_in_circulation"]
            kinds = {
                tx.kind for tx in (await s.execute(select(LedgerTransaction))).scalars().all()
            }
            assert {"loan", "escrow_lock", "repayment", "escrow_release"} <= kinds
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_default_seizes_collateral_collects_holdings_and_wakes_controllers(tmp_path):
    async def scenario():
        engine, s, ws, humans = await _setup(tmp_path, "default.db")
        try:
            lender, borrower = humans[0], humans[6]  # Aya (ctrl 1), Mala (ctrl 2)
            svc = ContractService(s)
            ledger = LedgerService(s)

            res = await svc.create_loan(
                1, lender.name, borrower.name, "food", 2.0, due_hours=1,
                interest_pct=10, title="Default loan",
                collateral_resource="water", collateral_amount=4.0,
                grace_hours=1,
            )
            aid = res["agreement_id"]
            signed = await svc.sign(aid, 2)
            assert signed["status"] == "active"
            assert await _balance(s, "escrow", aid, "water") == 4.0
            assert await _balance(s, "human", borrower.id, "food") == 7.0

            due = int(res["terms"]["due_minute"])
            # Just past due date: loan becomes overdue, grace hour not elapsed.
            r1 = await svc.process_due_loans(due + 1)
            await s.commit()
            assert r1 == 1 and svc.last_defaulted_count == 0
            terms = dict((await s.get(Agreement, aid)).terms)
            assert terms["status"] == "overdue"
            assert terms["overdue_minute"] == due + 1

            # Borrower spends almost all food before default.
            food_acc = await ledger.find_account("human", borrower.id, "food")
            await ledger.consume(food_acc.id, 6.7, description="test spend", sim_minute=due + 1)
            await s.commit()
            assert abs(await _balance(s, "human", borrower.id, "food") - 0.3) < 1e-6

            # Still inside the 60-minute grace window (due + 1 + 59).
            r2 = await svc.process_due_loans(due + 60)
            await s.commit()
            assert r2 == 0 and svc.last_defaulted_count == 0
            assert (await s.get(Agreement, aid)).terms["status"] == "overdue"

            # Once the grace period is over, default enforcement fires.
            r3 = await svc.process_due_loans(due + 61)
            await s.commit()
            assert r3 == 0 and svc.last_defaulted_count == 1
            agreement = await s.get(Agreement, aid)
            terms = dict(agreement.terms)
            assert terms["status"] == "defaulted"
            assert agreement.is_active is False
            assert terms["collateral_seized"] == {"resource": "water", "amount": 4.0}
            assert terms["collection"] == {"resource": "food", "amount": 0.3}
            assert abs(terms["shortfall"] - 1.9) < 1e-6

            assert await _balance(s, "escrow", aid, "water") == 0.0
            assert await _balance(s, "human", borrower.id, "water") == 6.0
            assert await _balance(s, "human", lender.id, "water") == 14.0
            assert abs(await _balance(s, "human", borrower.id, "food")) < 1e-6
            assert abs(await _balance(s, "human", lender.id, "food") - 3.3) < 1e-6
            audit = await ledger.audit()
            assert audit["balanced"] is True
            assert audit["negative_accounts"] == []

            events = list((await s.execute(
                select(WorldEvent).where(WorldEvent.event_type == "loan_defaulted")
            )).scalars().all())
            assert {e.target_agent_id for e in events} == {1, 2}
            assert all(e.wake_controller for e in events)
            logs = list((await s.execute(
                select(EventLog).where(EventLog.event_type == "loan_defaulted")
            )).scalars().all())
            assert len(logs) >= 1
            kinds = {
                tx.kind for tx in (await s.execute(select(LedgerTransaction))).scalars().all()
            }
            assert {"escrow_lock", "collateral_seize", "collection"} <= kinds

            # World clock integration: grace 0 defaults in the same advance pass.
            champagne = await svc.create_loan(
                1, lender.name, borrower.name, "food", 1.0, due_hours=1,
                title="Immediate default", collateral_resource="water",
                collateral_amount=1.0, grace_hours=0,
            )
            aid2 = champagne["agreement_id"]
            assert (await svc.sign(aid2, 2))["status"] == "active"
            advanced = await ws.advance_clock(2 * 60)
            assert advanced["overdue_loans"] == 1
            assert advanced["defaulted_loans"] == 1
            terms2 = (await s.get(Agreement, aid2)).terms
            assert terms2["status"] == "defaulted"
            assert (await ledger.audit())["balanced"] is True

            # Metrics expose collateral and defaulted loan counts.
            metrics = await ExperimentService(s).metrics()
            loans = metrics["contracts"]["loans"]
            assert loans["total"] == 2
            assert loans["defaulted"] == 2
            assert loans["with_collateral"] == 2
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


PROGRAM_CONTRACT_CODE = '''
import world_api
c = world_api.contract()
params = c.get("params") or {}
parties = c["parties"]
payer = parties[0]
payee = parties[1]
amount = float(params.get("amount", 1.0))
resource = params.get("resource", "food")
world_api.transfer(payer["name"], payee["name"], resource, amount, reason="contract payment")
print("contract executed", c["agreement_id"], amount, resource)
'''


def test_program_contract_executes_on_full_signature_with_party_restrictions(tmp_path):
    async def scenario():
        engine, s, ws, humans = await _setup(tmp_path, "program_contract.db", extra_agent=True)
        try:
            aya, kato, mala = humans[0], humans[1], humans[6]
            ledger = LedgerService(s)
            ps = ProgramService(s)
            svc = ContractService(s)

            program = await ps.create_program(1, "ContractPay", "pay party", PROGRAM_CONTRACT_CODE)
            res = await svc.create_program_contract(
                1, program.id, [aya.name, mala.name], title="Aya pays Mala",
                params={"amount": 1.5, "resource": "food"},
            )
            aid = res["agreement_id"]
            assert res["status"] == "proposed"
            parties = res["terms"]["parties"]
            assert [p["name"] for p in parties] == [aya.name, mala.name]
            assert [p["signed"] for p in parties] == [True, False]
            assert await _balance(s, "human", aya.id, "food") == 5.0
            assert await _balance(s, "human", mala.id, "food") == 5.0

            # Controller 3 controls none of the parties.
            try:
                await svc.sign(aid, 3)
                assert False, "non-party controller must not sign"
            except ContractError:
                pass

            signed = await svc.sign(aid, 2)
            assert signed["ok"] is True and signed["status"] == "completed"
            terms = signed["terms"]
            assert all(p["signed"] for p in terms["parties"])
            execution = terms["execution"]
            assert execution["accepted"] == 1 and execution["rejected"] == 0
            assert execution["transfers"][0]["from"] == aya.name
            assert execution["transfers"][0]["to"] == mala.name
            assert execution["transfers"][0]["amount"] == 1.5
            assert abs(await _balance(s, "human", aya.id, "food") - 3.5) < 1e-6
            assert abs(await _balance(s, "human", mala.id, "food") - 6.5) < 1e-6
            agreement = await s.get(Agreement, aid)
            assert agreement.is_active is False
            assert isinstance(agreement.terms, dict)
            run_row = await s.get(ProgramRun, execution["run_id"])
            assert run_row and run_row.status == "success"
            assert "contract executed" in (run_row.output or "")
            audit = await ledger.audit()
            assert audit["balanced"] is True
            tx = list((await s.execute(select(LedgerTransaction).where(
                LedgerTransaction.kind == "program_transfer"
            ))).scalars().all())
            assert len(tx) == 1
            assert (tx[0].meta or {}).get("agreement_id") == aid

            # A contract program may not move funds from a non-party human even
            # if the initiator controls that human.
            rogue = await ps.create_program(
                1, "RogueTransfer", "try non-party",
                "import world_api\nworld_api.transfer('Kato', 'Mala', 'food', 1.0)\n",
            )
            res_rogue = await svc.create_program_contract(
                1, rogue.id, [aya.name, mala.name], title="Rogue",
            )
            aid_rogue = res_rogue["agreement_id"]
            signed_rogue = await svc.sign(aid_rogue, 2)
            assert signed_rogue["ok"] is True and signed_rogue["status"] == "completed"
            exec_rogue = signed_rogue["terms"]["execution"]
            assert exec_rogue["accepted"] == 0 and exec_rogue["rejected"] == 1
            assert "not a party" in (exec_rogue["rejected_actions"][0]["error"] or "").lower()
            assert await _balance(s, "human", kato.id, "food") == 5.0
            assert abs(await _balance(s, "human", mala.id, "food") - 6.5) < 1e-6
            assert (await ledger.audit())["balanced"] is True

            # Failing contract program: no transfers, failed status, retry after fix.
            broken = await ps.create_program(1, "BrokenContract", "fails", "raise ValueError('boom')\n")
            res_broken = await svc.create_program_contract(
                1, broken.id, [aya.name, mala.name], title="Broken",
            )
            aid_broken = res_broken["agreement_id"]
            failed = await svc.sign(aid_broken, 2)
            assert failed["ok"] is False and failed["status"] == "failed"
            assert failed.get("error")
            assert await _balance(s, "human", aya.id, "food") == 3.5
            assert await _balance(s, "human", mala.id, "food") == 6.5
            failed_agreement = await s.get(Agreement, aid_broken)
            assert failed_agreement.is_active is True

            fixed = await ps.update_program(
                broken.id, 1,
                code=(
                    "import world_api\n"
                    "c = world_api.contract()\n"
                    "world_api.transfer(c['parties'][0]['name'], c['parties'][1]['name'], 'food', 0.5)\n"
                ),
                purpose="fixed contract",
            )
            assert fixed.version == 2
            retried = await svc.execute_program_contract(aid_broken, 2)
            assert retried["ok"] is True and retried["status"] == "completed"
            assert retried["terms"]["execution"]["accepted"] == 1
            assert abs(await _balance(s, "human", aya.id, "food") - 3.0) < 1e-6
            assert abs(await _balance(s, "human", mala.id, "food") - 7.0) < 1e-6
            assert (await ledger.audit())["balanced"] is True

            metrics = await ExperimentService(s).metrics()
            programs = metrics["contracts"]["programs"]
            assert programs["total"] == 3
            assert programs["completed"] == 3
            assert programs["failed"] == 0
            assert programs["actions_accepted"] == 2
            assert programs["actions_rejected"] == 1
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_agent_markers_for_collateral_loans_and_program_contracts(tmp_path):
    async def scenario():
        engine, s, ws, humans = await _setup(tmp_path, "markers.db")
        try:
            aya, mala = humans[0], humans[6]
            loan_fields = AgentService._parse_loan_spec(
                "lender=Aya; borrower=Mala; resource=food; amount=2; due_hours=24; "
                "interest=10; collateral_resource=water; collateral_amount=3; "
                "grace_hours=6; title=Test loan"
            )
            assert loan_fields["collateral_resource"] == "water"
            assert loan_fields["collateral_amount"] == "3"
            assert loan_fields["grace_hours"] == "6"

            contract_fields = AgentService._parse_contract_spec(
                "program_id=7; parties=Aya, Mala; title=Share; share=0.5; resource=food"
            )
            assert contract_fields["program_id"] == "7"
            assert contract_fields["parties"] == ["Aya", "Mala"]
            assert contract_fields["params"] == {"share": 0.5, "resource": "food"}
            assert contract_fields["title"] == "Share"

            # Marker extraction and stripping.
            text = (
                "Deal agreed. "
                "[[CONTRACT: program_id=1; parties=Aya, Mala; title=Split; amount=1]]"
            )
            assert len(CONTRACT_RE.findall(text)) == 1
            assert LOAN_RE.findall(
                "[[LOAN: lender=Aya; borrower=Mala; resource=food; amount=1; due_hours=12]]"
            )

            ps = ProgramService(s)
            prog = await ps.create_program(
                1, "MarkerContract", "contract from marker", PROGRAM_CONTRACT_CODE,
            )
            agent = await s.get(Agent, 1)
            svc = AgentService(s)
            memory: list = []
            spec = (
                f"program_id={prog.id}; parties={aya.name}, {mala.name}; "
                f"title=Marker split; amount=1.25; resource=food"
            )
            results = await svc._apply_contract_actions(
                agent, [], [], [], memory, contract_specs=[spec],
            )
            assert len(results) == 1 and results[0]["ok"] is True
            assert results[0]["status"] == "proposed"
            aid = results[0]["agreement_id"]
            assert any("program contract" in m.get("content", "").lower() for m in memory)

            loan_memory: list = []
            loan_results = await svc._apply_contract_actions(
                agent,
                [
                    f"lender={aya.name}; borrower={mala.name}; resource=food; amount=1; "
                    f"due_hours=12; interest=0; collateral_resource=water; "
                    f"collateral_amount=2; title=Marker loan"
                ],
                [], [], loan_memory,
            )
            assert len(loan_results) == 1 and loan_results[0]["ok"] is True
            assert loan_results[0]["terms"]["collateral_resource"] == "water"
            assert loan_results[0]["terms"]["collateral_amount"] == 2.0
            loan_id = loan_results[0]["agreement_id"]

            contract_svc = ContractService(s)
            signed_contract = await contract_svc.sign(aid, 2)
            assert signed_contract["status"] == "completed"
            assert abs(await _balance(s, "human", aya.id, "food") - 3.75) < 1e-6
            assert abs(await _balance(s, "human", mala.id, "food") - 6.25) < 1e-6
            signed_loan = await contract_svc.sign(loan_id, 2)
            assert signed_loan["status"] == "active"
            assert await _balance(s, "escrow", loan_id, "water") == 2.0
            assert (await LedgerService(s).audit())["balanced"] is True
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())
