"""Double-entry resource ledger.

Rules:
- Every resource movement creates a LedgerTransaction with entries summing to 0.
- Initial stocks and natural renewal may credit the `world_source` sink
  (`genesis`, `regeneration`).
- A material transformation (`production_output`) may credit a new product
  from the sink only when a verified process is executed: the caller supplies
  the process id and the ids of consumption transactions for the inputs that
  were actually removed from inventory in the same simulation step. The audit
  flags production entries without provenance.
- Every other account (humans, deposits, programs, treasury) can never go
  negative. This makes "resources out of thin air" impossible.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime

from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.models import Account, LedgerTransaction, LedgerEntry

EPS = 1e-6
WORLD_SOURCE = "world_source"
WORLD_SOURCE_ID = 0


class LedgerError(Exception):
    pass


class LedgerService:
    def __init__(self, session: AsyncSession):
        self.session = session
        # Per-service cache of world_source sink accounts (hot path in routine loop).
        self._source_accounts: dict[tuple[str, str], Account] = {}

    async def get_account(self, account_id: int) -> Account | None:
        return await self.session.get(Account, account_id)

    async def find_account(self, owner_type: str, owner_id: int,
                           resource_type: str) -> Account | None:
        result = await self.session.execute(
            select(Account).where(
                Account.owner_type == owner_type,
                Account.owner_id == owner_id,
                Account.resource_type == resource_type,
            )
        )
        return result.scalar_one_or_none()

    async def get_or_create_account(self, owner_type: str, owner_id: int,
                                    resource_type: str, unit: str = "unit") -> Account:
        account = await self.find_account(owner_type, owner_id, resource_type)
        if account:
            return account
        # If account already exists with a different unit, keep its unit.
        account = Account(
            owner_type=owner_type,
            owner_id=owner_id,
            resource_type=resource_type,
            unit=unit,
            balance=0.0,
        )
        self.session.add(account)
        await self.session.flush()
        return account

    async def _source_account(self, resource_type: str, unit: str = "unit") -> Account:
        key = (resource_type, unit)
        cached = self._source_accounts.get(key)
        if cached is not None:
            return cached
        account = await self.get_or_create_account(WORLD_SOURCE, WORLD_SOURCE_ID, resource_type, unit)
        self._source_accounts[key] = account
        return account

    async def _record_transaction(self, kind: str, moves: list[tuple[Account, float]],
                                  description: str = "", program_id: int | None = None,
                                  initiator_agent_id: int | None = None,
                                  sim_minute: int = 0, meta: dict | None = None) -> LedgerTransaction:
        if len(moves) < 2:
            raise LedgerError("A transaction needs at least two accounts")
        total = sum(amount for _, amount in moves)
        if abs(total) > EPS:
            raise LedgerError(f"Transaction is not balanced (sum={total})")
        resources = {acc.resource_type for acc, _ in moves}
        if len(resources) != 1:
            raise LedgerError("A ledger transaction must move a single resource type")
        for acc, amount in moves:
            if amount == 0:
                raise LedgerError("Zero amount move is not allowed")
            if amount < 0 and acc.owner_type != WORLD_SOURCE:
                if acc.balance + amount < -EPS:
                    raise LedgerError(
                        f"Insufficient balance on {acc.owner_type}:{acc.owner_id} "
                        f"{acc.resource_type}: {acc.balance} < {abs(amount)}"
                    )
            acc.balance = round((acc.balance or 0.0) + amount, 6)

        tx = LedgerTransaction(
            kind=kind,
            description=description[:500],
            program_id=program_id,
            initiator_agent_id=initiator_agent_id,
            sim_minute=sim_minute,
            meta=meta or {},
        )
        self.session.add(tx)
        await self.session.flush()
        for acc, amount in moves:
            self.session.add(LedgerEntry(
                transaction_id=tx.id,
                account_id=acc.id,
                resource_type=acc.resource_type,
                amount=round(amount, 6),
            ))
        await self.session.flush()
        return tx

    async def genesis(self, owner_type: str, owner_id: int, resource_type: str,
                      amount: float, unit: str = "unit", description: str = "",
                      sim_minute: int = 0) -> LedgerTransaction:
        """Initial creation of a stock from the world source (seed/regen only)."""
        if amount <= 0:
            raise LedgerError("Genesis amount must be positive")
        target = await self.get_or_create_account(owner_type, owner_id, resource_type, unit)
        source = await self._source_account(resource_type, unit)
        return await self._record_transaction(
            "genesis", [(target, amount), (source, -amount)],
            description=description or f"Genesis {amount} {unit} {resource_type}",
            sim_minute=sim_minute,
        )

    async def regenerate(self, deposit_account_id: int, amount: float,
                         description: str = "", sim_minute: int = 0) -> LedgerTransaction:
        if amount <= 0:
            raise LedgerError("Regeneration amount must be positive")
        target = await self.get_account(deposit_account_id)
        if not target:
            raise LedgerError("Deposit account not found")
        source = await self._source_account(target.resource_type, target.unit)
        return await self._record_transaction(
            "regeneration", [(target, amount), (source, -amount)],
            description=description or f"Natural regeneration of {target.resource_type}",
            sim_minute=sim_minute,
        )

    async def consumption(self, owner_id: int, resource_type: str, amount: float,
                          unit: str = "unit", description: str = "",
                          sim_minute: int = 0, initiator_agent_id: int | None = None,
                          meta: dict | None = None) -> LedgerTransaction:
        """Consume from a deposit/owner account (same as `consume` but returns tx)."""
        account = await self.find_account("deposit", owner_id, resource_type)
        if account is None:
            raise LedgerError(f"No deposit account for {resource_type}")
        tx = await self.consume(
            account.id, amount, description=description, sim_minute=sim_minute,
            initiator_agent_id=initiator_agent_id,
        )
        if meta:
            tx.meta = {**(tx.meta or {}), **meta}
        return tx

    async def production_output(self, owner_type: str, owner_id: int,
                                resource_type: str, amount: float, unit: str = "unit",
                                process_id: str = "", inputs: list[dict] | None = None,
                                input_transaction_ids: list[int] | None = None,
                                description: str = "", sim_minute: int = 0,
                                initiator_agent_id: int | None = None,
                                meta: dict | None = None) -> LedgerTransaction:
        """Credit a transformed product from the world source sink.

        This is the only non-genesis/regeneration path allowed to credit the
        sink side. It exists for verified material transformations and must
        carry the process id and the ids of input consumption transactions;
        the audit reports any production transaction without that provenance.
        """
        if amount <= 0:
            raise LedgerError("Production amount must be positive")
        if not str(process_id or "").strip():
            raise LedgerError("Production output requires a verified process id")
        if not input_transaction_ids:
            raise LedgerError("Production output requires consumed input transaction ids")
        target = await self.get_or_create_account(owner_type, owner_id, resource_type, unit)
        sink = await self._source_account(resource_type, unit)
        payload = {
            "process_id": process_id,
            "inputs": inputs or [],
            "input_transaction_ids": list(input_transaction_ids),
            **(meta or {}),
        }
        return await self._record_transaction(
            "production", [(target, amount), (sink, -amount)],
            description=description or f"Production output: {amount} {unit} {resource_type}",
            sim_minute=sim_minute, initiator_agent_id=initiator_agent_id,
            meta=payload,
        )

    async def transfer(self, from_account_id: int, to_account_id: int, amount: float,
                       kind: str = "transfer", description: str = "",
                       program_id: int | None = None, initiator_agent_id: int | None = None,
                       sim_minute: int = 0, meta: dict | None = None) -> LedgerTransaction:
        if amount <= 0:
            raise LedgerError("Transfer amount must be positive")
        src = await self.get_account(from_account_id)
        dst = await self.get_account(to_account_id)
        if not src or not dst:
            raise LedgerError("Account not found")
        if src.id == dst.id:
            raise LedgerError("Cannot transfer to the same account")
        if src.resource_type != dst.resource_type:
            raise LedgerError("Resource types do not match")
        if src.owner_type == WORLD_SOURCE:
            raise LedgerError("Direct transfers from world_source are forbidden; use genesis/regeneration")
        if (src.balance or 0.0) + EPS < amount:
            raise LedgerError(f"Insufficient balance: {src.balance} < {amount}")
        return await self._record_transaction(
            kind, [(src, -amount), (dst, amount)],
            description=description, program_id=program_id,
            initiator_agent_id=initiator_agent_id, sim_minute=sim_minute, meta=meta,
        )

    async def redistribute(self, account_id: int, target_account_ids: list[int],
                           kind: str = "transfer", description: str = "",
                           sim_minute: int = 0, initiator_agent_id: int | None = None,
                           meta: dict | None = None) -> LedgerTransaction | None:
        """Move the full positive balance to one or more accounts in one tx.

        Used for inheritance/estate settlement. The source is debited exactly
        its balance and every credit share is computed so entries sum to zero.
        """
        src = await self.get_account(account_id)
        if not src:
            raise LedgerError("Account not found")
        if src.owner_type == WORLD_SOURCE:
            raise LedgerError("Cannot redistribute from world_source")
        total = round(float(src.balance or 0.0), 6)
        if total <= EPS:
            return None
        targets: list[Account] = []
        seen = {src.id}
        for target_id in target_account_ids:
            if int(target_id) in seen:
                continue
            dst = await self.get_account(int(target_id))
            if not dst:
                continue
            if dst.resource_type != src.resource_type:
                raise LedgerError("Resource types do not match")
            if dst.owner_type == WORLD_SOURCE:
                continue
            seen.add(dst.id)
            targets.append(dst)
        if not targets:
            return None
        share = round(total / len(targets), 6)
        moves: list[tuple[Account, float]] = [(src, -total)]
        allocated = 0.0
        for index, dst in enumerate(targets):
            amount = round(total - allocated, 6) if index == len(targets) - 1 else share
            allocated = round(allocated + amount, 6)
            if amount > 0:
                moves.append((dst, amount))
        if len(moves) < 2:
            return None
        return await self._record_transaction(
            kind, moves, description=description,
            initiator_agent_id=initiator_agent_id, sim_minute=sim_minute, meta=meta,
        )

    async def consume(self, account_id: int, amount: float, description: str = "",
                      sim_minute: int = 0, initiator_agent_id: int | None = None) -> LedgerTransaction:
        """Consume resource from an account (returns it to the world source sink)."""
        if amount <= 0:
            raise LedgerError("Consume amount must be positive")
        src = await self.get_account(account_id)
        if not src:
            raise LedgerError("Account not found")
        if src.owner_type == WORLD_SOURCE:
            raise LedgerError("Cannot consume from world_source")
        if (src.balance or 0.0) + EPS < amount:
            raise LedgerError(f"Insufficient balance: {src.balance} < {amount}")
        sink = await self._source_account(src.resource_type, src.unit)
        return await self._record_transaction(
            "consumption", [(src, -amount), (sink, amount)],
            description=description, sim_minute=sim_minute,
            initiator_agent_id=initiator_agent_id,
        )

    async def account_balances(self, owner_type: str, owner_id: int) -> dict[str, dict]:
        result = await self.session.execute(
            select(Account).where(Account.owner_type == owner_type, Account.owner_id == owner_id)
        )
        return {
            a.resource_type: {"balance": round(a.balance or 0.0, 6), "unit": a.unit, "account_id": a.id}
            for a in result.scalars().all()
        }

    async def audit(self) -> dict:
        accounts = list((await self.session.execute(select(Account))).scalars().all())
        per_resource: dict[str, float] = defaultdict(float)
        non_source: dict[str, float] = defaultdict(float)
        negative: list[dict] = []
        for a in accounts:
            bal = a.balance or 0.0
            per_resource[a.resource_type] += bal
            if a.owner_type != WORLD_SOURCE:
                non_source[a.resource_type] += bal
                if bal < -EPS:
                    negative.append({
                        "account_id": a.id, "owner_type": a.owner_type,
                        "owner_id": a.owner_id, "resource_type": a.resource_type,
                        "balance": bal,
                    })

        rows = (await self.session.execute(
            select(LedgerEntry.transaction_id, func.sum(LedgerEntry.amount))
            .group_by(LedgerEntry.transaction_id)
        )).all()
        imbalanced = [
            {"transaction_id": tid, "sum": round(total or 0.0, 6)}
            for tid, total in rows if abs(total or 0.0) > 1e-4
        ]
        production_txs = (await self.session.execute(
            select(LedgerTransaction).where(LedgerTransaction.kind == "production")
        )).scalars().all()
        unproven_production = []
        for tx in production_txs:
            meta = tx.meta or {}
            if not str(meta.get("process_id") or "").strip() or \
                    not meta.get("input_transaction_ids"):
                unproven_production.append({
                    "transaction_id": tx.id,
                    "description": tx.description,
                    "process_id": meta.get("process_id"),
                })
        return {
            "balanced": (not negative and not imbalanced and not unproven_production
                         and all(abs(v) < 1e-4 for v in per_resource.values())),
            "per_resource_net": {k: round(v, 6) for k, v in sorted(per_resource.items())},
            "per_resource_in_circulation": {k: round(v, 6) for k, v in sorted(non_source.items())},
            "negative_accounts": negative,
            "imbalanced_transactions": imbalanced,
            "production_transactions": len(production_txs),
            "unproven_production": unproven_production,
            "account_count": len(accounts),
            "transaction_count": len(rows),
            "audited_at": datetime.utcnow().isoformat(),
        }
