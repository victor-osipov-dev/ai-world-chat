"""Ledger-backed agreements, loan/trade contracts and program contracts.

An agreement can reference a published program (`program_id`) as its contract
text/logic, while structured executable terms live in `Agreement.terms`.
Signatures are recorded per party; when a loan is fully signed, the principal
is transferred through the double-entry ledger (never minted), an optional
borrower collateral is locked in an escrow account, and a due event is
scheduled to wake the borrower's controller. Overdue loans get a grace period;
on default collateral is seized by the lender and any remaining borrower
holdings of the loan resource are collected up to the amount due.

Program contracts (`kind == "program"`) execute a published program on behalf
of their signatory parties when all parties have signed: the program receives
the contract terms via `world_api.contract()` and may queue ledger transfers
only from the contract parties' humans.
"""
from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.core.config import settings
from app.models.models import (
    Agreement, AgreementParticipant, Human, Agent, SimulationState,
    WorldEvent, EventLog,
)
from app.services.ledger_service import LedgerService, EPS

logger = logging.getLogger(__name__)


class ContractError(Exception):
    pass


class ContractService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.ledger = LedgerService(session)
        self.last_defaulted_count = 0

    async def _sim_minute(self) -> int:
        state = (await self.session.execute(select(SimulationState).limit(1))).scalar_one_or_none()
        return state.world_minute if state else 360

    async def _get_human(self, human_id: int) -> Human | None:
        return await self.session.get(Human, human_id)

    async def find_human_by_name(self, ref: str) -> Human | None:
        ref_l = (ref or "").strip().lower()
        if not ref_l:
            return None
        humans = list((await self.session.execute(
            select(Human).where(Human.alive == True)
        )).scalars().all())
        exact = [h for h in humans if h.name.lower() == ref_l]
        if len(exact) == 1:
            return exact[0]
        pref = [h for h in humans if h.name.lower().startswith(ref_l)]
        return pref[0] if len(pref) == 1 else None

    async def _controlled_human_ids(self, agent_id: int) -> set[int]:
        rows = (await self.session.execute(
            select(Human.id).where(Human.controller_agent_id == agent_id)
        )).scalars().all()
        return {int(x) for x in rows}

    async def create_loan(self, creator_agent_id: int, lender_ref: str, borrower_ref: str,
                          resource: str, amount: float, due_hours: float,
                          interest_pct: float = 0.0, title: str = "",
                          program_id: int | None = None,
                          collateral_resource: str | None = None,
                          collateral_amount: float = 0.0,
                          grace_hours: float | None = None) -> dict:
        if amount <= 0:
            raise ContractError("Loan amount must be positive")
        if due_hours <= 0:
            raise ContractError("due_hours must be positive")
        if interest_pct < 0:
            raise ContractError("interest cannot be negative")
        resource = (resource or "").strip().lower()
        if not resource:
            raise ContractError("Resource is required")

        lender = await self.find_human_by_name(lender_ref)
        borrower = await self.find_human_by_name(borrower_ref)
        if not lender or not borrower:
            raise ContractError("Lender or borrower not found")
        if lender.id == borrower.id:
            raise ContractError("Lender and borrower must be different humans")

        controlled = await self._controlled_human_ids(creator_agent_id)
        if lender.id not in controlled and borrower.id not in controlled:
            raise ContractError("You must control the lender or the borrower to propose this loan")

        collateral_resource = (collateral_resource or "").strip().lower() or None
        if collateral_resource:
            collateral_amount = float(collateral_amount)
            if collateral_amount <= 0:
                raise ContractError("Collateral amount must be positive when collateral is specified")
            c_acc = await self.ledger.find_account("human", borrower.id, collateral_resource)
            if not c_acc or (c_acc.balance or 0.0) + EPS < collateral_amount:
                raise ContractError(
                    f"Borrower {borrower.name} has insufficient collateral "
                    f"{collateral_resource} ({c_acc.balance if c_acc else 0.0} < {collateral_amount})"
                )
        else:
            collateral_amount = 0.0

        grace_value = settings.loan_grace_hours if grace_hours is None else float(grace_hours)
        if grace_value < 0:
            raise ContractError("grace_hours cannot be negative")
        grace_minutes = int(round(grace_value * 60))

        sim = await self._sim_minute()
        amount_due = round(float(amount) * (1.0 + float(interest_pct) / 100.0), 6)
        lender_signed = lender.id in controlled
        borrower_signed = borrower.id in controlled
        title = (title or f"Loan: {lender.name} → {borrower.name} ({amount:g} {resource})").strip()[:200]
        terms = {
            "kind": "loan",
            "title": title,
            "resource": resource,
            "principal": float(amount),
            "interest_pct": float(interest_pct),
            "amount_due": amount_due,
            "lender_human_id": lender.id,
            "lender_name": lender.name,
            "borrower_human_id": borrower.id,
            "borrower_name": borrower.name,
            "created_minute": sim,
            "due_minute": sim + int(round(float(due_hours) * 60)),
            "grace_minutes": grace_minutes,
            "status": "proposed",
            "lender_signed": lender_signed,
            "borrower_signed": borrower_signed,
            "signed_by_agents": [creator_agent_id],
            "collateral_resource": collateral_resource,
            "collateral_amount": float(collateral_amount),
            "collateral_locked": False,
        }
        collateral_text = (
            f" Collateral: {collateral_amount:g} {collateral_resource} locked in escrow."
            if collateral_resource else ""
        )
        agreement = Agreement(
            title=title,
            description=(
                f"{borrower.name} borrows {amount:g} {resource} from {lender.name}; "
                f"repay {amount_due:g} {resource} in {due_hours:g} hours "
                f"(interest {interest_pct:g}%).{collateral_text}"
            ),
            terms=terms,
            program_id=program_id,
            is_active=True,
        )
        self.session.add(agreement)
        await self.session.flush()
        self.session.add(AgreementParticipant(
            agreement_id=agreement.id, agent_id=creator_agent_id, accepted=True,
        ))
        self.session.add(EventLog(
            event_type="loan_proposed", agent_id=creator_agent_id,
            payload={"agreement_id": agreement.id, "title": title, "terms": terms},
        ))
        result = {"ok": True, "agreement_id": agreement.id, "status": "proposed", "terms": terms}

        # If one controller represents both parties, both sides sign immediately.
        if lender_signed and borrower_signed:
            activated = await self._activate_loan(agreement, terms, creator_agent_id)
            result["status"] = activated["status"]
            result["terms"] = agreement.terms
        await self.session.commit()
        return result

    async def create_trade(self, creator_agent_id: int, party_a_ref: str, give_resource: str,
                           give_amount: float, party_b_ref: str, receive_resource: str,
                           receive_amount: float, title: str = "",
                           program_id: int | None = None) -> dict:
        """Propose a spot exchange: A gives (give_resource, give_amount) and receives
        (receive_resource, receive_amount) from B. Executed atomically through the
        ledger once both controllers sign (or immediately if one controller owns both)."""
        if give_amount <= 0 or receive_amount <= 0:
            raise ContractError("Trade amounts must be positive")
        give_resource = (give_resource or "").strip().lower()
        receive_resource = (receive_resource or "").strip().lower()
        if not give_resource or not receive_resource:
            raise ContractError("Both trade resources are required")
        party_a = await self.find_human_by_name(party_a_ref)
        party_b = await self.find_human_by_name(party_b_ref)
        if not party_a or not party_b:
            raise ContractError("Trade party not found")
        if party_a.id == party_b.id:
            raise ContractError("Trade parties must be different humans")
        controlled = await self._controlled_human_ids(creator_agent_id)
        if party_a.id not in controlled and party_b.id not in controlled:
            raise ContractError("You must control one of the trade parties to propose it")
        a_acc = await self.ledger.find_account("human", party_a.id, give_resource)
        if not a_acc or (a_acc.balance or 0.0) + EPS < give_amount:
            raise ContractError(
                f"{party_a.name} has insufficient {give_resource} "
                f"({a_acc.balance if a_acc else 0.0} < {give_amount})"
            )
        b_acc = await self.ledger.find_account("human", party_b.id, receive_resource)
        if not b_acc or (b_acc.balance or 0.0) + EPS < receive_amount:
            raise ContractError(
                f"{party_b.name} has insufficient {receive_resource} "
                f"({b_acc.balance if b_acc else 0.0} < {receive_amount})"
            )

        sim = await self._sim_minute()
        a_signed = party_a.id in controlled
        b_signed = party_b.id in controlled
        title = (title or (
            f"Trade: {party_a.name} gives {give_amount:g} {give_resource} "
            f"for {receive_amount:g} {receive_resource} from {party_b.name}"
        )).strip()[:200]
        terms = {
            "kind": "trade",
            "title": title,
            "status": "proposed",
            "party_a_human_id": party_a.id,
            "party_a_name": party_a.name,
            "give_resource": give_resource,
            "give_amount": float(give_amount),
            "party_b_human_id": party_b.id,
            "party_b_name": party_b.name,
            "receive_resource": receive_resource,
            "receive_amount": float(receive_amount),
            "created_minute": sim,
            "a_signed": a_signed,
            "b_signed": b_signed,
            "signed_by_agents": [creator_agent_id],
        }
        agreement = Agreement(
            title=title,
            description=(
                f"{party_a.name} gives {give_amount:g} {give_resource} to {party_b.name}; "
                f"{party_b.name} gives {receive_amount:g} {receive_resource} to {party_a.name}."
            ),
            terms=terms,
            program_id=program_id,
            is_active=True,
        )
        self.session.add(agreement)
        await self.session.flush()
        self.session.add(AgreementParticipant(
            agreement_id=agreement.id, agent_id=creator_agent_id, accepted=True,
        ))
        self.session.add(EventLog(
            event_type="trade_proposed", agent_id=creator_agent_id,
            payload={"agreement_id": agreement.id, "title": title, "terms": terms},
        ))
        result = {"ok": True, "agreement_id": agreement.id, "status": "proposed", "terms": terms}
        if a_signed and b_signed:
            executed = await self._execute_trade(agreement, terms, creator_agent_id)
            result["status"] = executed["status"]
            result["terms"] = agreement.terms
        await self.session.commit()
        return result

    async def _execute_trade(self, agreement: Agreement, terms: dict,
                             initiator_agent_id: int) -> dict:
        terms = dict(terms)
        party_a = await self._get_human(int(terms["party_a_human_id"]))
        party_b = await self._get_human(int(terms["party_b_human_id"]))
        if not party_a or not party_b or not party_a.alive or not party_b.alive:
            raise ContractError("A party to this trade is not alive")
        give_resource = terms["give_resource"]
        receive_resource = terms["receive_resource"]
        give_amount = float(terms["give_amount"])
        receive_amount = float(terms["receive_amount"])
        sim = await self._sim_minute()

        a_give_acc = await self.ledger.find_account("human", party_a.id, give_resource)
        if not a_give_acc or (a_give_acc.balance or 0.0) + EPS < give_amount:
            raise ContractError(
                f"{party_a.name} has insufficient {give_resource} "
                f"({a_give_acc.balance if a_give_acc else 0.0} < {give_amount})"
            )
        b_give_acc = await self.ledger.find_account("human", party_b.id, receive_resource)
        if not b_give_acc or (b_give_acc.balance or 0.0) + EPS < receive_amount:
            raise ContractError(
                f"{party_b.name} has insufficient {receive_resource} "
                f"({b_give_acc.balance if b_give_acc else 0.0} < {receive_amount})"
            )
        if give_resource == receive_resource and party_a.id == party_b.id:
            raise ContractError("Invalid self-trade")

        a_receive_acc = await self.ledger.get_or_create_account(
            "human", party_a.id, receive_resource, b_give_acc.unit,
        )
        b_receive_acc = await self.ledger.get_or_create_account(
            "human", party_b.id, give_resource, a_give_acc.unit,
        )
        # Both legs were balance-checked above; each leg is a zero-sum ledger transfer.
        await self.ledger.transfer(
            a_give_acc.id, b_receive_acc.id, give_amount, kind="trade",
            description=f"Trade: {party_a.name} → {party_b.name} {give_amount:g} {give_resource} ({agreement.title})",
            program_id=agreement.program_id, initiator_agent_id=initiator_agent_id,
            sim_minute=sim, meta={"agreement_id": agreement.id},
        )
        await self.ledger.transfer(
            b_give_acc.id, a_receive_acc.id, receive_amount, kind="trade",
            description=f"Trade: {party_b.name} → {party_a.name} {receive_amount:g} {receive_resource} ({agreement.title})",
            program_id=agreement.program_id, initiator_agent_id=initiator_agent_id,
            sim_minute=sim, meta={"agreement_id": agreement.id},
        )
        terms["status"] = "completed"
        terms["completed_minute"] = sim
        agreement.terms = dict(terms)
        agreement.is_active = False
        self.session.add(EventLog(
            event_type="trade_executed", agent_id=initiator_agent_id,
            payload={"agreement_id": agreement.id, "title": agreement.title},
        ))
        return {"status": "completed", "terms": terms}

    async def create_program_contract(self, creator_agent_id: int, program_id: int,
                                      party_refs: list[str], title: str = "",
                                      description: str = "",
                                      params: dict | None = None) -> dict:
        """Propose a contract whose executable logic is a published program.

        When every party has signed, the program runs once on behalf of the
        parties: it receives the contract via `world_api.contract()` and may
        queue ledger transfers only from the contract parties' humans.
        """
        from app.models.models import Program
        program = await self.session.get(Program, int(program_id))
        if not program or not (program.code or "").strip():
            raise ContractError(f"Program {program_id} not found or has no code")
        refs = [str(r).strip() for r in (party_refs or []) if str(r).strip()]
        if len(refs) < 2:
            raise ContractError("A program contract needs at least two parties")
        party_humans: list[Human] = []
        seen_ids: set[int] = set()
        for ref in refs:
            human = await self.find_human_by_name(ref)
            if not human:
                raise ContractError(f"Party '{ref}' not found")
            if human.id in seen_ids:
                raise ContractError(f"Party '{human.name}' is listed more than once")
            seen_ids.add(human.id)
            party_humans.append(human)
        controlled = await self._controlled_human_ids(creator_agent_id)
        if not any(h.id in controlled for h in party_humans):
            raise ContractError("You must control at least one party to propose this contract")
        if not isinstance(params, dict):
            params = {"value": params}
        sim = await self._sim_minute()
        title = (title or f"Program contract: {program.name}").strip()[:200]
        parties = [
            {
                "human_id": h.id,
                "name": h.name,
                "agent_id": h.controller_agent_id,
                "signed": h.id in controlled,
            }
            for h in party_humans
        ]
        terms = {
            "kind": "program",
            "title": title,
            "status": "proposed",
            "program_id": program.id,
            "program_name": program.name,
            "program_version": program.version,
            "params": dict(params or {}),
            "parties": parties,
            "party_human_ids": [h.id for h in party_humans],
            "party_names": [h.name for h in party_humans],
            "created_minute": sim,
            "signed_by_agents": [creator_agent_id],
        }
        agreement = Agreement(
            title=title,
            description=(description or (
                f"Program contract executing '{program.name}' (id {program.id}) "
                f"for {', '.join(h.name for h in party_humans)}."
            )).strip()[:1000],
            terms=terms,
            program_id=program.id,
            is_active=True,
        )
        self.session.add(agreement)
        await self.session.flush()
        self.session.add(AgreementParticipant(
            agreement_id=agreement.id, agent_id=creator_agent_id, accepted=True,
        ))
        self.session.add(EventLog(
            event_type="program_contract_proposed", agent_id=creator_agent_id,
            payload={
                "agreement_id": agreement.id, "title": title,
                "program_id": program.id, "parties": terms["party_names"],
            },
        ))
        result: dict = {
            "ok": True, "agreement_id": agreement.id, "status": "proposed",
            "terms": dict(terms),
        }
        if all(p["signed"] for p in parties):
            executed = await self._execute_program_contract(agreement, terms, creator_agent_id)
            result["status"] = executed["status"]
            result["terms"] = agreement.terms
            if executed.get("error"):
                result["error"] = executed["error"]
            if executed["status"] == "failed":
                result["ok"] = False
        await self.session.commit()
        return result

    async def create_production_contract(
        self, creator_agent_id: int, client_human_ref: str,
        supplier_agent_id: int, output_resource: str, quantity: float,
        unit: str, requirements: dict, verification: list,
        title: str = "", deadline_hours: float = 720.0,
        payment_resource: str | None = None,
        payment_amount: float = 0.0,
    ) -> dict:
        """Propose delegating a production goal to another controller.

        The client reserves an optional payment in escrow. When the supplier
        signs, the supplier controller plans the production goal and, if it is
        feasible now, schedules it on the simulation clock. On verified goal
        completion the output is delivered to the client and escrow payment is
        released to the supplier; failure or deadline breach refunds the client.
        """
        from app.core.task_spec import TaskSpec, TaskSpecError
        try:
            spec = TaskSpec.from_goal_request(
                title or "", output_resource, quantity, unit, requirements,
                verification, title=title or None,
            )
        except TaskSpecError as exc:
            raise ContractError(str(exc))
        if float(quantity) <= 0:
            raise ContractError("Production quantity must be positive")
        if float(deadline_hours) <= 0:
            raise ContractError("deadline_hours must be positive")
        supplier = await self.session.get(Agent, int(supplier_agent_id))
        if supplier is None:
            raise ContractError(f"Supplier controller {supplier_agent_id} not found")
        client = await self.find_human_by_name(client_human_ref)
        if client is None or not client.alive:
            raise ContractError(f"Client human '{client_human_ref}' not found or not alive")
        controlled = await self._controlled_human_ids(creator_agent_id)
        if client.id not in controlled:
            raise ContractError("You must control the client human to propose this contract")

        payment_resource = (payment_resource or "").strip().lower() or None
        payment_amount = float(payment_amount or 0.0)
        payment_acc = None
        if payment_resource:
            if payment_amount <= 0:
                raise ContractError("payment_amount must be positive when payment_resource is set")
            payment_acc = await self.ledger.find_account("human", client.id, payment_resource)
            if payment_acc is None or (payment_acc.balance or 0.0) + EPS < payment_amount:
                raise ContractError(
                    f"Client {client.name} has insufficient {payment_resource} "
                    f"({(payment_acc.balance if payment_acc else 0.0)} < {payment_amount})"
                )
        else:
            payment_amount = 0.0

        sim = await self._sim_minute()
        client_signed = True  # creator controls client
        supplier_signed = int(supplier_agent_id) == int(creator_agent_id)
        title = (title or (
            f"Production contract: {float(quantity):g} {unit} {output_resource}"
        )).strip()[:200]
        terms = {
            "kind": "production_task",
            "title": title,
            "status": "proposed",
            "client_agent_id": int(creator_agent_id),
            "client_human_id": client.id,
            "client_name": client.name,
            "supplier_agent_id": int(supplier_agent_id),
            "supplier_agent_name": supplier.name,
            "output_resource": str(output_resource).strip().lower(),
            "quantity": float(quantity),
            "unit": str(unit),
            "requirements": dict(requirements or {}),
            "verification": list(verification or []),
            "created_minute": sim,
            "deadline_minute": sim + int(round(float(deadline_hours) * 60)),
            "deadline_hours": float(deadline_hours),
            "client_signed": client_signed,
            "supplier_signed": supplier_signed,
            "signed_by_agents": [int(creator_agent_id)],
            "payment_resource": payment_resource,
            "payment_amount": payment_amount,
            "payment_locked": False,
            "goal_id": None,
        }
        agreement = Agreement(
            title=title,
            description=(
                f"{client.name} (controller {creator_agent_id}) commissions "
                f"{supplier.name} to produce {float(quantity):g} {unit} {output_resource} "
                f"within {float(deadline_hours):g} h; verification: "
                f"{'; '.join(spec.verification and [c['criterion'] for c in spec.verification] or [])}."
            )[:1000],
            terms=terms,
            is_active=True,
        )
        self.session.add(agreement)
        await self.session.flush()

        if payment_resource and payment_amount > 0:
            escrow = await self.ledger.get_or_create_account(
                "production_escrow", agreement.id, payment_resource,
                payment_acc.unit if payment_acc else "unit",
            )
            tx = await self.ledger.transfer(
                payment_acc.id, escrow.id, payment_amount, kind="production_escrow",
                description=f"Production contract escrow: {title}",
                initiator_agent_id=creator_agent_id, sim_minute=sim,
                meta={"agreement_id": agreement.id},
            )
            terms["payment_locked"] = True
            terms["escrow_transaction_id"] = tx.id

        self.session.add(AgreementParticipant(
            agreement_id=agreement.id, agent_id=creator_agent_id, accepted=True,
        ))
        agreement.terms = dict(terms)
        flag_modified(agreement, "terms")
        self.session.add(EventLog(
            event_type="production_contract_proposed", agent_id=creator_agent_id,
            payload={
                "agreement_id": agreement.id, "title": title,
                "supplier_agent_id": int(supplier_agent_id),
                "output_resource": output_resource, "quantity": float(quantity),
                "deadline_minute": terms["deadline_minute"],
            },
        ))
        result: dict = {
            "ok": True, "agreement_id": agreement.id, "status": "proposed",
            "terms": dict(terms),
        }
        if client_signed and supplier_signed:
            activated = await self._activate_production_contract(
                agreement, terms, creator_agent_id
            )
            result["status"] = activated.get("status", "failed")
            result["terms"] = agreement.terms
            if activated.get("goal_id") is not None:
                result["goal_id"] = activated["goal_id"]
            if activated.get("error"):
                result["error"] = activated["error"]
        await self.session.commit()
        return result

    async def _refund_production_escrow(self, agreement: Agreement, terms: dict,
                                        sim: int, reason: str = "") -> dict | None:
        if not terms.get("payment_locked"):
            return None
        resource = terms.get("payment_resource")
        amount = float(terms.get("payment_amount") or 0.0)
        if not resource or amount <= 0:
            terms["payment_locked"] = False
            return None
        escrow = await self.ledger.find_account(
            "production_escrow", agreement.id, resource
        )
        if escrow is None or (escrow.balance or 0.0) <= EPS:
            terms["payment_locked"] = False
            return None
        client_id = int(terms["client_human_id"])
        client_acc = await self.ledger.get_or_create_account(
            "human", client_id, resource, escrow.unit
        )
        refund = min(amount, float(escrow.balance or 0.0))
        tx = await self.ledger.transfer(
            escrow.id, client_acc.id, refund, kind="production_escrow_refund",
            description=(f"Production contract refund #{agreement.id}"
                         + (f": {reason}" if reason else "")),
            initiator_agent_id=terms.get("client_agent_id"),
            sim_minute=sim, meta={"agreement_id": agreement.id, "reason": reason},
        )
        terms["payment_locked"] = False
        terms["payment_refunded_minute"] = sim
        terms["refund_transaction_id"] = tx.id
        terms["refunded_amount"] = refund
        return {"transaction_id": tx.id, "amount": refund}

    async def _release_production_payment(self, agreement: Agreement, terms: dict,
                                          sim: int) -> dict | None:
        if not terms.get("payment_locked"):
            return None
        resource = terms.get("payment_resource")
        amount = float(terms.get("payment_amount") or 0.0)
        if not resource or amount <= 0:
            terms["payment_locked"] = False
            return None
        escrow = await self.ledger.find_account(
            "production_escrow", agreement.id, resource
        )
        if escrow is None or (escrow.balance or 0.0) <= EPS:
            terms["payment_locked"] = False
            return None
        supplier_id = int(terms["supplier_agent_id"])
        recipients = list((await self.session.execute(
            select(Human).where(
                Human.controller_agent_id == supplier_id,
                Human.alive == True,  # noqa: E712
            ).order_by(Human.id)
        )).scalars().all())
        if not recipients:
            raise ContractError("Supplier controller has no living human to receive payment")
        recipient = recipients[0]
        target = await self.ledger.get_or_create_account(
            "human", recipient.id, resource, escrow.unit
        )
        pay = min(amount, float(escrow.balance or 0.0))
        tx = await self.ledger.transfer(
            escrow.id, target.id, pay, kind="production_payment",
            description=f"Production contract payment #{agreement.id} to {recipient.name}",
            initiator_agent_id=supplier_id, sim_minute=sim,
            meta={"agreement_id": agreement.id, "goal_id": terms.get("goal_id")},
        )
        terms["payment_locked"] = False
        terms["payment_released_minute"] = sim
        terms["payment_transaction_id"] = tx.id
        terms["payment_recipient_human_id"] = recipient.id
        terms["payment_amount_paid"] = pay
        return {"transaction_id": tx.id, "amount": pay, "recipient": recipient.name}

    async def _activate_production_contract(self, agreement: Agreement,
                                            terms: dict,
                                            initiator_agent_id: int) -> dict:
        from app.services.production_service import ProductionService
        sim = await self._sim_minute()
        terms = dict(terms)
        try:
            goal = await ProductionService(self.session).plan_goal(
                int(terms["supplier_agent_id"]), terms["output_resource"],
                float(terms["quantity"]), terms["unit"],
                terms.get("requirements") or {}, terms.get("verification") or [],
                title=f"Delegated: {agreement.title}", commit=False,
            )
            goal_id = goal["id"]
            schedule_info = None
            schedule_note = None
            if goal["report"]["feasible"]:
                try:
                    scheduled = await ProductionService(self.session).schedule_goal(
                        goal_id, commit=False
                    )
                    schedule_info = {
                        "start_minute": scheduled["result"].get("scheduled_start_minute"),
                        "end_minute": scheduled["result"].get("scheduled_end_minute"),
                        "work_blocks": len(scheduled.get("work_blocks") or []),
                    }
                except Exception as exc:
                    schedule_note = str(exc)
            else:
                schedule_note = "; ".join(goal["report"]["blockers"])
        except Exception as exc:
            terms["status"] = "failed"
            terms["error"] = str(exc)[:500]
            terms["failed_minute"] = sim
            await self._refund_production_escrow(
                agreement, terms, sim, reason=f"activation failed: {exc}"
            )
            agreement.terms = dict(terms)
            agreement.is_active = False
            self.session.add(EventLog(
                event_type="production_contract_failed", agent_id=initiator_agent_id,
                payload={"agreement_id": agreement.id, "error": terms["error"]},
            ))
            return {"status": "failed", "terms": terms, "error": terms["error"]}

        terms.update({
            "status": "active",
            "activated_minute": sim,
            "goal_id": goal_id,
            "scheduled": bool(schedule_info),
            "schedule": schedule_info,
            "schedule_note": schedule_note,
        })
        agreement.terms = dict(terms)
        flag_modified(agreement, "terms")
        agreement.is_active = True
        self.session.add(EventLog(
            event_type="production_contract_activated", agent_id=initiator_agent_id,
            payload={
                "agreement_id": agreement.id, "goal_id": goal_id,
                "supplier_agent_id": terms["supplier_agent_id"],
                "scheduled": bool(schedule_info), "schedule": schedule_info,
                "schedule_note": schedule_note,
            },
        ))
        return {"status": "active", "terms": terms, "goal_id": goal_id}

    async def _settle_production_contract(self, agreement: Agreement, terms: dict,
                                          verified: bool, goal=None) -> dict:
        from app.models.models import ProductionGoal
        from app.services.production_service import ProductionService
        sim = await self._sim_minute()
        terms = dict(terms)
        if verified:
            output_resource = terms["output_resource"]
            qty = float(terms["quantity"])
            unit = terms["unit"]
            supplier_id = int(terms["supplier_agent_id"])
            supplier_humans = list((await self.session.execute(
                select(Human).where(
                    Human.controller_agent_id == supplier_id,
                    Human.alive == True,  # noqa: E712
                ).order_by(Human.id)
            )).scalars().all())
            client_human = await self.session.get(Human, int(terms["client_human_id"]))
            if client_human is None or not client_human.alive:
                client_humans = list((await self.session.execute(
                    select(Human).where(
                        Human.controller_agent_id == terms["client_agent_id"],
                        Human.alive == True,  # noqa: E712
                    ).order_by(Human.id)
                )).scalars().all())
                client_human = client_humans[0] if client_humans else None
            if client_human is None:
                raise ContractError("No living client human to receive production delivery")
            remaining = qty
            delivered_txs: list[dict] = []
            target_unit = unit
            for holder in supplier_humans:
                if remaining <= EPS:
                    break
                account = await self.ledger.find_account(
                    "human", holder.id, output_resource
                )
                if account is None or (account.balance or 0.0) <= EPS:
                    continue
                take = min(remaining, float(account.balance or 0.0))
                target = await self.ledger.get_or_create_account(
                    "human", client_human.id, output_resource, account.unit
                )
                tx = await self.ledger.transfer(
                    account.id, target.id, take, kind="production_delivery",
                    description=(f"Production contract delivery #{agreement.id}: "
                                 f"{take:g} {account.unit} {output_resource} to {client_human.name}"),
                    initiator_agent_id=supplier_id, sim_minute=sim,
                    meta={"agreement_id": agreement.id, "goal_id": terms.get("goal_id")},
                )
                delivered_txs.append({
                    "transaction_id": tx.id, "from_human_id": holder.id,
                    "to_human_id": client_human.id, "amount": take,
                    "unit": account.unit,
                })
                remaining -= take
                target_unit = account.unit
            if remaining > 1e-6:
                terms["status"] = "delivery_failed"
                terms["error"] = (
                    f"Supplier has only {qty - remaining:g} {unit} {output_resource} "
                    f"of required {qty:g}"
                )
                terms["failed_minute"] = sim
                await self._refund_production_escrow(
                    agreement, terms, sim, reason="delivery shortfall"
                )
                agreement.terms = dict(terms)
                agreement.is_active = False
                self.session.add(EventLog(
                    event_type="production_contract_failed", agent_id=supplier_id,
                    payload={"agreement_id": agreement.id, "error": terms["error"]},
                ))
                return {"status": "delivery_failed", "terms": terms}
            payment = None
            try:
                payment = await self._release_production_payment(agreement, terms, sim)
            except ContractError as exc:
                terms["payment_error"] = str(exc)
            terms["status"] = "completed"
            terms["completed_minute"] = sim
            terms["delivery"] = {
                "resource": output_resource, "quantity": qty, "unit": target_unit,
                "to_human_id": client_human.id, "transfers": delivered_txs,
            }
            if payment:
                terms["payment"] = payment
            agreement.terms = dict(terms)
            flag_modified(agreement, "terms")
            agreement.is_active = False
            self.session.add(EventLog(
                event_type="production_contract_completed", agent_id=supplier_id,
                payload={
                    "agreement_id": agreement.id, "goal_id": terms.get("goal_id"),
                    "delivered": qty, "resource": output_resource,
                    "client_human_id": client_human.id,
                    "payment": payment,
                },
            ))
            for agent_id in {int(terms["client_agent_id"]), int(supplier_id)}:
                self.session.add(WorldEvent(
                    event_type="production_contract_completed", sim_minute=sim,
                    target_agent_id=agent_id,
                    payload={"agreement_id": agreement.id,
                             "goal_id": terms.get("goal_id"), "status": "completed"},
                    wake_controller=True, processed=False,
                ))
        else:
            goal_id = terms.get("goal_id")
            if goal_id:
                goal_obj = await self.session.get(ProductionGoal, int(goal_id))
                if goal_obj is not None and goal_obj.status not in ("verified",):
                    await ProductionService(self.session).cancel_goal(
                        int(goal_id), reason="delegated production failed", status="failed"
                    )
            terms["status"] = "breached"
            terms["failed_minute"] = sim
            terms["error"] = (goal.result or {}).get("error") if goal else "production failed"
            await self._refund_production_escrow(
                agreement, terms, sim, reason="production failed"
            )
            agreement.terms = dict(terms)
            flag_modified(agreement, "terms")
            agreement.is_active = False
            self.session.add(EventLog(
                event_type="production_contract_failed",
                agent_id=terms.get("client_agent_id"),
                payload={"agreement_id": agreement.id,
                         "goal_id": goal_id, "error": terms.get("error")},
            ))
            for agent_id in {int(terms["client_agent_id"]), int(terms["supplier_agent_id"])}:
                self.session.add(WorldEvent(
                    event_type="production_contract_failed", sim_minute=sim,
                    target_agent_id=agent_id,
                    payload={"agreement_id": agreement.id,
                             "goal_id": goal_id, "status": terms["status"]},
                    wake_controller=True, processed=False,
                ))
        await self.session.flush()
        return {"status": terms["status"], "terms": terms}

    async def replace_production_goal(self, old_goal_id: int, new_goal_id: int,
                                      reason: str = "") -> int:
        """Point active delegated-production contracts at a replanned goal."""
        agreements = list((await self.session.execute(select(Agreement))).scalars().all())
        updated = 0
        for agreement in agreements:
            terms = dict(agreement.terms or {})
            if terms.get("kind") != "production_task":
                continue
            if terms.get("status") != "active":
                continue
            if int(terms.get("goal_id") or 0) != int(old_goal_id):
                continue
            terms["goal_id"] = int(new_goal_id)
            history = list(terms.get("replans") or [])
            history.append({
                "from_goal_id": int(old_goal_id),
                "to_goal_id": int(new_goal_id),
                "reason": (reason or "")[:300],
            })
            terms["replans"] = history
            agreement.terms = terms
            flag_modified(agreement, "terms")
            self.session.add(EventLog(
                event_type="production_contract_replanned",
                agent_id=terms.get("supplier_agent_id"),
                payload={
                    "agreement_id": agreement.id,
                    "from_goal_id": int(old_goal_id),
                    "to_goal_id": int(new_goal_id),
                    "reason": (reason or "")[:300],
                },
            ))
            updated += 1
        await self.session.flush()
        return updated

    async def on_production_goal_result(self, goal, verified: bool) -> list[dict]:
        """Settle all active delegated-production contracts for this goal."""
        agreements = list((await self.session.execute(select(Agreement))).scalars().all())
        results = []
        for agreement in agreements:
            terms = dict(agreement.terms or {})
            if terms.get("kind") != "production_task":
                continue
            if terms.get("status") != "active":
                continue
            if int(terms.get("goal_id") or 0) != int(goal.id):
                continue
            results.append(await self._settle_production_contract(
                agreement, terms, verified, goal
            ))
        return results

    async def expire_production_contracts(self, now_minute: int) -> dict:
        """Breach active delegated contracts past deadline; refund escrow."""
        from app.models.models import ProductionGoal
        agreements = list((await self.session.execute(select(Agreement))).scalars().all())
        breached: list[int] = []
        for agreement in agreements:
            terms = dict(agreement.terms or {})
            if terms.get("kind") != "production_task":
                continue
            if terms.get("status") != "active":
                continue
            if int(terms.get("deadline_minute") or 0) > int(now_minute):
                continue
            goal_id = terms.get("goal_id")
            goal_obj = await self.session.get(ProductionGoal, int(goal_id)) if goal_id else None
            if goal_obj is not None and goal_obj.status == "verified":
                await self._settle_production_contract(agreement, terms, True, goal_obj)
                continue
            from app.services.production_service import ProductionService
            if goal_id and goal_obj is not None and goal_obj.status not in (
                "verified", "failed", "cancelled"
            ):
                await ProductionService(self.session).cancel_goal(
                    int(goal_id), reason="contract deadline exceeded", status="failed"
                )
            terms["status"] = "breached"
            terms["breached_minute"] = int(now_minute)
            terms["error"] = terms.get("error") or "contract deadline exceeded"
            refund = await self._refund_production_escrow(
                agreement, terms, int(now_minute), reason="deadline exceeded"
            )
            if refund:
                terms["refund"] = refund
            agreement.terms = dict(terms)
            flag_modified(agreement, "terms")
            agreement.is_active = False
            self.session.add(EventLog(
                event_type="production_contract_breached",
                agent_id=terms.get("client_agent_id"),
                payload={
                    "agreement_id": agreement.id, "goal_id": goal_id,
                    "deadline_minute": terms.get("deadline_minute"),
                    "breached_minute": int(now_minute), "refund": refund,
                },
            ))
            for agent_id in {int(terms["client_agent_id"]), int(terms["supplier_agent_id"])}:
                self.session.add(WorldEvent(
                    event_type="production_contract_breached",
                    sim_minute=int(now_minute), target_agent_id=agent_id,
                    payload={"agreement_id": agreement.id, "goal_id": goal_id},
                    wake_controller=True, processed=False,
                ))
            breached.append(agreement.id)
        await self.session.flush()
        return {"breached": breached, "count": len(breached)}

    async def _execute_program_contract(self, agreement: Agreement, terms: dict,
                                       initiator_agent_id: int) -> dict:
        """Run the contract program and apply its validated ledger actions. No commit."""
        from app.services.program_service import ProgramService
        terms = dict(terms)
        parties = [dict(p) for p in (terms.get("parties") or [])]
        if len(parties) < 2:
            raise ContractError("Program contract has fewer than two parties")
        human_ids: list[int] = []
        for party in parties:
            hid = int(party["human_id"])
            human = await self._get_human(hid)
            if not human or not human.alive:
                raise ContractError(f"Party '{party.get('name')}' is not alive")
            human_ids.append(hid)
        sim = await self._sim_minute()
        program_id = agreement.program_id or terms.get("program_id")
        if not program_id:
            raise ContractError("Program contract has no program_id")
        contract_ctx = {
            "agreement_id": agreement.id,
            "title": agreement.title,
            "program_id": int(program_id),
            "program_name": terms.get("program_name"),
            "params": terms.get("params") or {},
            "parties": [
                {
                    "human_id": p["human_id"], "name": p["name"],
                    "signed": bool(p.get("signed")),
                }
                for p in parties
            ],
            "party_human_ids": human_ids,
            "party_names": [p["name"] for p in parties],
            "terms": dict(terms),
        }
        run = await ProgramService(self.session).run_program(
            int(program_id), agent_id=initiator_agent_id,
            world_context={"contract": contract_ctx},
            allowed_sender_ids=set(human_ids),
            commit=False, timeout=20,
        )
        if run is None:
            raise ContractError(f"Contract program {program_id} not found")
        if run.get("status") != "success":
            terms["status"] = "failed"
            terms["failed_minute"] = sim
            terms["error"] = (run.get("error") or "contract program failed")[:500]
            agreement.terms = dict(terms)
            agreement.is_active = True
            self.session.add(EventLog(
                event_type="program_contract_failed", agent_id=initiator_agent_id,
                payload={
                    "agreement_id": agreement.id, "run_id": run.get("id"),
                    "error": terms["error"],
                },
            ))
            return {"status": "failed", "terms": terms, "error": terms["error"]}
        actions = run.get("world_actions") or []
        accepted = [a for a in actions if a.get("ok")]
        rejected = [a for a in actions if not a.get("ok")]
        terms["status"] = "completed"
        terms["executed_minute"] = sim
        terms["execution"] = {
            "run_id": run.get("id"),
            "actions": len(actions),
            "accepted": len(accepted),
            "rejected": len(rejected),
            "transfers": [
                {
                    "from": a.get("from"), "to": a.get("to"),
                    "resource": a.get("resource"), "amount": a.get("amount"),
                }
                for a in accepted
            ],
            "rejected_actions": [
                {"error": a.get("error")} for a in rejected[:5]
            ],
        }
        agreement.terms = dict(terms)
        agreement.is_active = False
        self.session.add(EventLog(
            event_type="program_contract_executed", agent_id=initiator_agent_id,
            payload={
                "agreement_id": agreement.id, "run_id": run.get("id"),
                "accepted": len(accepted), "rejected": len(rejected),
            },
        ))
        return {
            "status": "completed", "terms": terms,
            "execution": terms["execution"],
        }

    async def execute_program_contract(self, agreement_id: int, agent_id: int) -> dict:
        """Retry/execute a program contract whose parties are all signed."""
        agreement = await self.session.get(Agreement, agreement_id)
        if not agreement:
            raise ContractError(f"Agreement {agreement_id} not found")
        terms = dict(agreement.terms or {})
        if terms.get("kind") != "program":
            raise ContractError("Only structured program contracts can be executed this way")
        controlled = await self._controlled_human_ids(agent_id)
        party_ids = {int(p.get("human_id") or 0) for p in (terms.get("parties") or [])}
        if not (party_ids & controlled):
            raise ContractError("You control none of the parties of this contract")
        if terms.get("status") == "completed":
            return {"ok": True, "agreement_id": agreement.id, "status": "completed", "terms": terms}
        parties = terms.get("parties") or []
        if not all(p.get("signed") for p in parties):
            raise ContractError("Contract is not fully signed yet")
        executed = await self._execute_program_contract(agreement, terms, agent_id)
        await self.session.commit()
        result = {
            "ok": executed["status"] != "failed",
            "agreement_id": agreement.id,
            "status": executed["status"],
            "terms": agreement.terms,
        }
        if executed.get("error"):
            result["error"] = executed["error"]
        return result

    async def sign(self, agreement_id: int, signer_agent_id: int) -> dict:
        agreement = await self.session.get(Agreement, agreement_id)
        if not agreement:
            raise ContractError(f"Agreement {agreement_id} not found")
        terms = dict(agreement.terms or {})
        kind = terms.get("kind")
        if kind not in ("loan", "trade", "program", "production_task"):
            raise ContractError(
                "Only structured loan, trade, program or production agreements can be signed"
            )
        if terms.get("status") != "proposed":
            return {"ok": True, "agreement_id": agreement.id, "status": terms.get("status"), "terms": terms}

        controlled = await self._controlled_human_ids(signer_agent_id)
        existing = (await self.session.execute(
            select(AgreementParticipant).where(
                AgreementParticipant.agreement_id == agreement.id,
                AgreementParticipant.agent_id == signer_agent_id,
            )
        )).scalar_one_or_none()

        if kind == "program":
            parties = [dict(p) for p in (terms.get("parties") or [])]
            if not any(int(p.get("human_id") or 0) in controlled for p in parties):
                raise ContractError("You control none of the parties of this agreement")
            for p in parties:
                if int(p.get("human_id") or 0) in controlled:
                    p["signed"] = True
            terms["parties"] = parties
            signed_by = list(terms.get("signed_by_agents") or [])
            if signer_agent_id not in signed_by:
                signed_by.append(signer_agent_id)
            terms["signed_by_agents"] = signed_by
            if not existing:
                self.session.add(AgreementParticipant(
                    agreement_id=agreement.id, agent_id=signer_agent_id, accepted=True,
                ))
            agreement.terms = dict(terms)
            if all(p.get("signed") for p in parties):
                executed = await self._execute_program_contract(agreement, terms, signer_agent_id)
                await self.session.commit()
                out = {
                    "ok": executed["status"] != "failed",
                    "agreement_id": agreement.id,
                    "status": executed["status"],
                    "terms": agreement.terms,
                }
                if executed.get("error"):
                    out["error"] = executed["error"]
                return out
            self.session.add(EventLog(
                event_type="program_contract_signed", agent_id=signer_agent_id,
                payload={"agreement_id": agreement.id, "terms": terms},
            ))
            await self.session.commit()
            return {
                "ok": True, "agreement_id": agreement.id,
                "status": agreement.terms.get("status"), "terms": agreement.terms,
            }

        if kind == "production_task":
            client_agent = int(terms["client_agent_id"])
            supplier_agent = int(terms["supplier_agent_id"])
            if signer_agent_id not in (client_agent, supplier_agent):
                raise ContractError("Only the client or supplier controller can sign this contract")
            if signer_agent_id == client_agent:
                terms["client_signed"] = True
            if signer_agent_id == supplier_agent:
                terms["supplier_signed"] = True
            signed_by = list(terms.get("signed_by_agents") or [])
            if signer_agent_id not in signed_by:
                signed_by.append(signer_agent_id)
            terms["signed_by_agents"] = signed_by
            if not existing:
                self.session.add(AgreementParticipant(
                    agreement_id=agreement.id, agent_id=signer_agent_id, accepted=True,
                ))
            agreement.terms = dict(terms)
            if terms.get("client_signed") and terms.get("supplier_signed"):
                activated = await self._activate_production_contract(
                    agreement, terms, signer_agent_id
                )
                await self.session.commit()
                return {
                    "ok": activated.get("status") != "failed",
                    "agreement_id": agreement.id,
                    "status": agreement.terms.get("status"),
                    "terms": agreement.terms,
                    **({"goal_id": activated["goal_id"]}
                       if activated.get("goal_id") is not None else {}),
                    **({"error": activated["error"]}
                       if activated.get("error") else {}),
                }
            self.session.add(EventLog(
                event_type="production_contract_signed", agent_id=signer_agent_id,
                payload={"agreement_id": agreement.id, "terms": terms},
            ))
            await self.session.commit()
            return {
                "ok": True, "agreement_id": agreement.id,
                "status": agreement.terms.get("status"), "terms": agreement.terms,
            }

        if kind == "loan":
            party_a_key, party_b_key = "lender_human_id", "borrower_human_id"
            a_signed_key, b_signed_key = "lender_signed", "borrower_signed"
        else:
            party_a_key, party_b_key = "party_a_human_id", "party_b_human_id"
            a_signed_key, b_signed_key = "a_signed", "b_signed"
        party_a_id = terms.get(party_a_key)
        party_b_id = terms.get(party_b_key)
        if party_a_id not in controlled and party_b_id not in controlled:
            raise ContractError("You control neither party of this agreement")

        if party_a_id in controlled:
            terms[a_signed_key] = True
        if party_b_id in controlled:
            terms[b_signed_key] = True
        signed_by = list(terms.get("signed_by_agents") or [])
        if signer_agent_id not in signed_by:
            signed_by.append(signer_agent_id)
        terms["signed_by_agents"] = signed_by

        if not existing:
            self.session.add(AgreementParticipant(
                agreement_id=agreement.id, agent_id=signer_agent_id, accepted=True,
            ))
        agreement.terms = dict(terms)

        if terms.get(a_signed_key) and terms.get(b_signed_key):
            if kind == "loan":
                await self._activate_loan(agreement, terms, signer_agent_id)
            else:
                await self._execute_trade(agreement, terms, signer_agent_id)
        else:
            self.session.add(EventLog(
                event_type=("loan_signed" if kind == "loan" else "trade_signed"),
                agent_id=signer_agent_id,
                payload={"agreement_id": agreement.id, "terms": terms},
            ))
        await self.session.commit()
        return {"ok": True, "agreement_id": agreement.id, "status": agreement.terms.get("status"), "terms": agreement.terms}

    async def _activate_loan(self, agreement: Agreement, terms: dict,
                             initiator_agent_id: int) -> dict:
        # Work on a fresh copy so SQLAlchemy detects the JSON change on commit.
        terms = dict(terms)
        lender = await self._get_human(int(terms["lender_human_id"]))
        borrower = await self._get_human(int(terms["borrower_human_id"]))
        if not lender or not borrower or not lender.alive or not borrower.alive:
            raise ContractError("A party to this loan is not alive")
        resource = terms["resource"]
        principal = float(terms["principal"])
        sim = await self._sim_minute()

        lender_acc = await self.ledger.find_account("human", lender.id, resource)
        if not lender_acc or (lender_acc.balance or 0.0) + EPS < principal:
            raise ContractError(
                f"Lender {lender.name} has insufficient {resource} "
                f"({lender_acc.balance if lender_acc else 0.0} < {principal})"
            )
        collateral_resource = terms.get("collateral_resource")
        collateral_amount = float(terms.get("collateral_amount") or 0.0)
        collateral_acc = None
        if collateral_resource and collateral_amount > 0:
            collateral_acc = await self.ledger.find_account(
                "human", borrower.id, collateral_resource,
            )
            if not collateral_acc or (collateral_acc.balance or 0.0) + EPS < collateral_amount:
                raise ContractError(
                    f"Borrower {borrower.name} has insufficient collateral {collateral_resource} "
                    f"({collateral_acc.balance if collateral_acc else 0.0} < {collateral_amount})"
                )

        borrower_acc = await self.ledger.get_or_create_account(
            "human", borrower.id, resource, lender_acc.unit,
        )
        await self.ledger.transfer(
            lender_acc.id, borrower_acc.id, principal, kind="loan",
            description=f"Loan disbursement: {lender.name} → {borrower.name} ({agreement.title})",
            program_id=agreement.program_id, initiator_agent_id=initiator_agent_id,
            sim_minute=sim, meta={"agreement_id": agreement.id},
        )
        terms["status"] = "active"
        terms["disbursed_minute"] = sim
        if collateral_acc is not None:
            escrow_acc = await self.ledger.get_or_create_account(
                "escrow", agreement.id, collateral_resource, collateral_acc.unit,
            )
            await self.ledger.transfer(
                collateral_acc.id, escrow_acc.id, collateral_amount, kind="escrow_lock",
                description=(
                    f"Collateral locked in escrow: {borrower.name} {collateral_amount:g} "
                    f"{collateral_resource} ({agreement.title})"
                ),
                program_id=agreement.program_id, initiator_agent_id=initiator_agent_id,
                sim_minute=sim,
                meta={"agreement_id": agreement.id, "escrow": "collateral"},
            )
            terms["collateral_locked"] = True
            terms["collateral_locked_minute"] = sim
        agreement.terms = dict(terms)

        borrower_controller = borrower.controller_agent_id
        self.session.add(WorldEvent(
            event_type="loan_due",
            sim_minute=int(terms["due_minute"]),
            target_agent_id=borrower_controller,
            human_id=borrower.id,
            payload={
                "agreement_id": agreement.id,
                "title": agreement.title,
                "resource": resource,
                "amount_due": terms["amount_due"],
                "borrower": borrower.name,
                "lender": lender.name,
            },
            wake_controller=True,
            processed=False,
        ))
        self.session.add(EventLog(
            event_type="loan_activated", agent_id=initiator_agent_id,
            payload={"agreement_id": agreement.id, "principal": principal, "resource": resource},
        ))
        return {"status": "active", "terms": terms}

    async def repay(self, agreement_id: int, agent_id: int) -> dict:
        agreement = await self.session.get(Agreement, agreement_id)
        if not agreement:
            raise ContractError(f"Agreement {agreement_id} not found")
        terms = dict(agreement.terms or {})
        if terms.get("kind") != "loan":
            raise ContractError("Only structured loan agreements can be repaid")
        status = terms.get("status")
        if status == "repaid":
            return {"ok": True, "agreement_id": agreement.id, "status": "repaid", "terms": terms}
        if status not in ("active", "overdue"):
            raise ContractError(f"Loan is not active (status: {status})")

        controlled = await self._controlled_human_ids(agent_id)
        borrower_id = int(terms["borrower_human_id"])
        lender_id = int(terms["lender_human_id"])
        if borrower_id not in controlled:
            raise ContractError("Only the borrower's controller can repay this loan")
        resource = terms["resource"]
        amount_due = float(terms["amount_due"])
        sim = await self._sim_minute()

        borrower_acc = await self.ledger.find_account("human", borrower_id, resource)
        if not borrower_acc or (borrower_acc.balance or 0.0) + EPS < amount_due:
            raise ContractError(
                f"Borrower has insufficient {resource} to repay "
                f"({borrower_acc.balance if borrower_acc else 0.0} < {amount_due})"
            )
        lender_acc = await self.ledger.get_or_create_account(
            "human", lender_id, resource, borrower_acc.unit,
        )
        await self.ledger.transfer(
            borrower_acc.id, lender_acc.id, amount_due, kind="repayment",
            description=f"Loan repayment: {terms.get('borrower_name')} → {terms.get('lender_name')} ({agreement.title})",
            program_id=agreement.program_id, initiator_agent_id=agent_id,
            sim_minute=sim, meta={"agreement_id": agreement.id},
        )
        collateral_resource = terms.get("collateral_resource")
        if terms.get("collateral_locked") and collateral_resource:
            escrow_acc = await self.ledger.find_account("escrow", agreement.id, collateral_resource)
            if escrow_acc and (escrow_acc.balance or 0.0) > EPS:
                release_amount = round(escrow_acc.balance, 6)
                borrower_collateral_acc = await self.ledger.get_or_create_account(
                    "human", borrower_id, collateral_resource, escrow_acc.unit,
                )
                await self.ledger.transfer(
                    escrow_acc.id, borrower_collateral_acc.id, release_amount,
                    kind="escrow_release",
                    description=(
                        f"Collateral returned: {terms.get('borrower_name')} receives "
                        f"{release_amount:g} {collateral_resource} ({agreement.title})"
                    ),
                    program_id=agreement.program_id, initiator_agent_id=agent_id,
                    sim_minute=sim,
                    meta={"agreement_id": agreement.id, "escrow": "collateral"},
                )
                terms["collateral_returned"] = release_amount
            terms["collateral_locked"] = False
            terms["collateral_returned_minute"] = sim
        terms["status"] = "repaid"
        terms["repaid_minute"] = sim
        agreement.terms = dict(terms)
        agreement.is_active = False
        # Close due events for this agreement.
        events = list((await self.session.execute(
            select(WorldEvent).where(
                WorldEvent.event_type == "loan_due",
                WorldEvent.processed == False,
            )
        )).scalars().all())
        for ev in events:
            if (ev.payload or {}).get("agreement_id") == agreement.id:
                ev.processed = True
        self.session.add(EventLog(
            event_type="loan_repaid", agent_id=agent_id,
            payload={"agreement_id": agreement.id, "amount": amount_due, "resource": resource},
        ))
        await self.session.commit()
        return {"ok": True, "agreement_id": agreement.id, "status": "repaid", "terms": terms}

    async def process_due_loans(self, world_minute: int) -> int:
        """Mark due loans overdue and enforce default after the grace period.

        Returns the number of loans that newly became overdue (defaults are
        counted in `self.last_defaulted_count`).
        """
        agreements = list((await self.session.execute(select(Agreement))).scalars().all())
        count = 0
        defaulted = 0
        for agreement in agreements:
            terms = dict(agreement.terms or {})
            if terms.get("kind") != "loan":
                continue
            status = terms.get("status")
            if status == "active" and int(terms.get("due_minute", 0)) <= world_minute:
                terms["status"] = "overdue"
                terms["overdue_minute"] = world_minute
                agreement.terms = dict(terms)
                borrower = await self._get_human(int(terms["borrower_human_id"]))
                self.session.add(WorldEvent(
                    event_type="loan_overdue",
                    sim_minute=world_minute,
                    target_agent_id=borrower.controller_agent_id if borrower else None,
                    human_id=borrower.id if borrower else None,
                    payload={
                        "agreement_id": agreement.id,
                        "resource": terms.get("resource"),
                        "amount_due": terms.get("amount_due"),
                        "grace_minutes": terms.get("grace_minutes", 0),
                        "reason": "loan_due_date_passed",
                    },
                    wake_controller=True,
                    processed=False,
                ))
                self.session.add(EventLog(
                    event_type="loan_overdue",
                    payload={"agreement_id": agreement.id, "title": agreement.title},
                ))
                count += 1
                status = "overdue"
            if status == "overdue":
                overdue_minute = int(terms.get("overdue_minute", world_minute))
                grace_minutes = int(terms.get("grace_minutes", 0) or 0)
                if world_minute >= overdue_minute + grace_minutes:
                    try:
                        await self._default_loan(agreement, terms, world_minute)
                        defaulted += 1
                    except Exception as e:
                        logger.warning("Could not default agreement %s: %s", agreement.id, e)
        self.last_defaulted_count = defaulted
        return count

    async def _default_loan(self, agreement: Agreement, terms: dict, world_minute: int) -> dict:
        """Enforce a defaulted loan: seize escrow collateral and collect holdings."""
        terms = dict(terms)
        borrower = await self._get_human(int(terms["borrower_human_id"]))
        lender = await self._get_human(int(terms["lender_human_id"]))
        resource = terms.get("resource")
        amount_due = float(terms.get("amount_due") or 0.0)
        seized = None
        collateral_resource = terms.get("collateral_resource")
        if terms.get("collateral_locked") and collateral_resource and lender:
            escrow_acc = await self.ledger.find_account("escrow", agreement.id, collateral_resource)
            if escrow_acc and (escrow_acc.balance or 0.0) > EPS:
                amount = round(escrow_acc.balance, 6)
                lender_collateral_acc = await self.ledger.get_or_create_account(
                    "human", lender.id, collateral_resource, escrow_acc.unit,
                )
                await self.ledger.transfer(
                    escrow_acc.id, lender_collateral_acc.id, amount, kind="collateral_seize",
                    description=(
                        f"Collateral seized on default: {terms.get('lender_name')} receives "
                        f"{amount:g} {collateral_resource} ({agreement.title})"
                    ),
                    program_id=agreement.program_id,
                    initiator_agent_id=lender.controller_agent_id,
                    sim_minute=world_minute,
                    meta={"agreement_id": agreement.id, "escrow": "collateral"},
                )
                seized = {"resource": collateral_resource, "amount": amount}
            terms["collateral_locked"] = False
            terms["collateral_seized_minute"] = world_minute

        collected = 0.0
        if borrower and lender and resource and amount_due > EPS:
            borrower_acc = await self.ledger.find_account("human", borrower.id, resource)
            if borrower_acc and (borrower_acc.balance or 0.0) > EPS:
                take = round(min(amount_due, round(borrower_acc.balance, 6)), 6)
                if take > EPS:
                    lender_acc = await self.ledger.get_or_create_account(
                        "human", lender.id, resource, borrower_acc.unit,
                    )
                    await self.ledger.transfer(
                        borrower_acc.id, lender_acc.id, take, kind="collection",
                        description=(
                            f"Default collection: {borrower.name} → {lender.name} "
                            f"{take:g} {resource} ({agreement.title})"
                        ),
                        program_id=agreement.program_id,
                        initiator_agent_id=lender.controller_agent_id,
                        sim_minute=world_minute,
                        meta={"agreement_id": agreement.id},
                    )
                    collected = take
        shortfall = round(max(0.0, amount_due - collected), 6)
        terms["status"] = "defaulted"
        terms["defaulted_minute"] = world_minute
        terms["collateral_seized"] = seized
        terms["collection"] = {"resource": resource, "amount": collected}
        terms["shortfall"] = shortfall
        agreement.terms = dict(terms)
        agreement.is_active = False

        # Close open due/overdue wake events for this agreement.
        events = list((await self.session.execute(
            select(WorldEvent).where(
                WorldEvent.event_type.in_(("loan_due", "loan_overdue")),
                WorldEvent.processed == False,
            )
        )).scalars().all())
        for ev in events:
            if (ev.payload or {}).get("agreement_id") == agreement.id:
                ev.processed = True

        payload = {
            "agreement_id": agreement.id,
            "title": agreement.title,
            "resource": resource,
            "amount_due": amount_due,
            "collected": collected,
            "shortfall": shortfall,
            "collateral_seized": seized,
            "borrower": terms.get("borrower_name"),
            "lender": terms.get("lender_name"),
        }
        targets = {
            borrower.controller_agent_id if borrower else None,
            lender.controller_agent_id if lender else None,
        }
        for agent_id in targets:
            if agent_id:
                self.session.add(WorldEvent(
                    event_type="loan_defaulted",
                    sim_minute=world_minute,
                    target_agent_id=agent_id,
                    human_id=(
                        borrower.id if borrower and agent_id == borrower.controller_agent_id
                        else (lender.id if lender else None)
                    ),
                    payload=payload,
                    wake_controller=True,
                    processed=False,
                ))
        initiator = lender.controller_agent_id if lender else None
        self.session.add(EventLog(
            event_type="loan_defaulted", agent_id=initiator, payload=payload,
        ))
        return payload

    async def list_agreements(self, limit: int = 20) -> list[dict]:
        agreements = list((await self.session.execute(
            select(Agreement).order_by(Agreement.id.desc()).limit(limit)
        )).scalars().all())
        out = []
        for a in agreements:
            terms = dict(a.terms or {})
            out.append({
                "id": a.id,
                "title": a.title,
                "description": a.description,
                "terms": terms,
                "program_id": a.program_id,
                "is_active": a.is_active,
                "created_at": a.created_at.isoformat() if a.created_at else None,
            })
        out.reverse()
        return out
