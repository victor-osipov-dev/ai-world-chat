"""In-world information systems: observations, rumors, libraries and research.

Everything here is endogenous to the simulation. Observations quote the real
state of the ledger-backed deposits, regional population and local stock.
Rumors are testimony copies of an earlier record with a provenance chain and
decaying confidence: no new precision is invented. Libraries are physical
community archives founded only by consuming ledgered timber and cordage from
available community accounts, and records must be carried to the library's
region to be archived. Research aggregates only existing accessible records
(observations, rumors, library holdings) and reports means/ranges derived from
those records; if there is no evidence it refuses to fabricate a result.

Parameters live in `app/core/parameters.py` under `information.*` as
low-confidence simulation-scale encodings.
"""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.parameters import get as param
from app.models.models import (
    Account, EventLog, Human, InformationRecord, Library, LibraryEntry,
    Region, ResourceDeposit, SimulationState, Warehouse,
)
from app.services.ledger_service import EPS, LedgerError, LedgerService

VALID_RECORD_KINDS = ("observation", "rumor", "research")


class InformationError(ValueError):
    pass


def _round(value: float, digits: int = 6) -> float:
    return round(float(value or 0.0), digits)


class InformationService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.ledger = LedgerService(session)

    # ---------- helpers ----------
    async def _minute(self, minute: int | None) -> int:
        if minute is not None:
            return int(minute)
        state = (await self.session.execute(
            select(SimulationState).limit(1)
        )).scalar_one_or_none()
        return int(state.world_minute) if state is not None else 0

    async def _living_human(self, human_id: int) -> Human:
        human = await self.session.get(Human, int(human_id))
        if human is None:
            raise InformationError(f"Human {human_id} not found")
        if not human.alive:
            raise InformationError(f"Human '{human.name}' is not alive")
        return human

    def serialize_record(self, record: InformationRecord) -> dict:
        return {
            "id": record.id,
            "kind": record.kind,
            "topic": record.topic,
            "resource_type": record.resource_type,
            "region_id": record.region_id,
            "controller_agent_id": record.controller_agent_id,
            "author_human_id": record.author_human_id,
            "title": record.title,
            "value": record.value or {},
            "confidence": _round(record.confidence),
            "provenance": record.provenance or {},
            "observed_minute": record.observed_minute,
            "created_minute": record.created_minute,
        }

    async def serialize_library(self, library: Library) -> dict:
        entries = list((await self.session.execute(
            select(LibraryEntry).where(
                LibraryEntry.library_id == library.id
            ).order_by(LibraryEntry.id)
        )).scalars().all())
        record_ids = [int(e.record_id) for e in entries]
        return {
            "id": library.id,
            "controller_agent_id": library.controller_agent_id,
            "region_id": library.region_id,
            "name": library.name,
            "curator_human_id": library.curator_human_id,
            "founded_minute": library.founded_minute,
            "materials": library.materials or {},
            "extra_data": library.extra_data or {},
            "record_count": len(record_ids),
            "record_ids": record_ids,
        }

    # ---------- observations ----------
    async def observe(self, human_id: int, topic: str = "local_survey",
                      resource_type: str | None = None,
                      minute: int | None = None,
                      note: str = "") -> dict:
        human = await self._living_human(human_id)
        minute_value = await self._minute(minute)
        region = (await self.session.get(Region, human.region_id)
                  if human.region_id else None)
        resource = (str(resource_type).strip()
                    if resource_type not in (None, "") else None)
        dep_query = select(ResourceDeposit).order_by(ResourceDeposit.id)
        if human.region_id is not None:
            dep_query = dep_query.where(
                ResourceDeposit.region_id == int(human.region_id)
            )
        else:
            dep_query = dep_query.where(ResourceDeposit.id < 0)
        if resource:
            dep_query = dep_query.where(
                ResourceDeposit.resource_type == resource
            )
        deposits = list((await self.session.execute(dep_query)).scalars().all())
        deposit_rows: list[dict] = []
        account_ids: list[int] = []
        for dep in deposits:
            acc = await self.ledger.find_account(
                "deposit", dep.id, dep.resource_type
            )
            balance = float(acc.balance or 0.0) if acc is not None else None
            if acc is not None:
                account_ids.append(acc.id)
            deposit_rows.append({
                "deposit_id": dep.id,
                "name": dep.name,
                "resource_type": dep.resource_type,
                "unit": dep.unit,
                "balance": _round(balance) if balance is not None else None,
                "initial_quantity": _round(dep.initial_quantity),
                "renewable": bool(dep.renewable),
                "regen_per_day": _round(dep.regen_per_day),
                "real_world_place": dep.real_world_place,
                "lat": _round(dep.lat, 6),
                "lon": _round(dep.lon, 6),
            })
        local_humans = list((await self.session.execute(
            select(Human).where(
                Human.alive == True,  # noqa: E712
                Human.region_id == human.region_id,
            )
        )).scalars().all()) if human.region_id is not None else []
        controlled_local = [
            h for h in local_humans
            if h.controller_agent_id == human.controller_agent_id
        ]
        value = {
            "region_id": human.region_id,
            "region_code": region.code if region else None,
            "region_name": region.name if region else None,
            "biome": region.biome if region else None,
            "resource_type_filter": resource,
            "deposits": deposit_rows,
            "alive_humans_in_region": len(local_humans),
            "controller_alive_humans_in_region": len(controlled_local),
            "observer_lat": _round(human.lat, 6),
            "observer_lon": _round(human.lon, 6),
            "source": "real_simulation_state",
            "observed_minute": minute_value,
            "note": note[:300],
        }
        title = (
            f"{human.name} survey of "
            f"{region.name if region else 'current location'}"
            + (f" ({resource})" if resource else "")
        )[:240]
        record = InformationRecord(
            kind="observation",
            topic=str(topic or "local_survey")[:120],
            resource_type=resource,
            region_id=human.region_id,
            controller_agent_id=human.controller_agent_id,
            author_human_id=human.id,
            title=title,
            value=value,
            confidence=1.0,
            provenance={
                "method": "state_query",
                "deposit_ids": [d.id for d in deposits],
                "ledger_account_ids": account_ids,
                "observer_human_id": human.id,
            },
            observed_minute=minute_value,
            created_minute=minute_value,
        )
        self.session.add(record)
        await self.session.flush()
        self.session.add(EventLog(
            event_type="information_observed",
            agent_id=human.controller_agent_id,
            payload={
                "record_id": record.id,
                "human_id": human.id,
                "region_id": human.region_id,
                "resource_type": resource,
                "deposits_observed": len(deposit_rows),
                "minute": minute_value,
            },
        ))
        await self.session.flush()
        return self.serialize_record(record)

    # ---------- rumors ----------
    async def relay_rumor(self, source_record_id: int, listener_human_id: int,
                          minute: int | None = None,
                          carrier_human_id: int | None = None,
                          note: str = "") -> dict:
        listener = await self._living_human(listener_human_id)
        source = await self.session.get(InformationRecord, int(source_record_id))
        if source is None:
            raise InformationError(f"Information record {source_record_id} not found")
        if source.kind not in VALID_RECORD_KINDS:
            raise InformationError(
                f"Record {source.id} kind '{source.kind}' cannot be relayed"
            )
        minute_value = await self._minute(minute)
        carrier = None
        if carrier_human_id is not None:
            carrier = await self._living_human(carrier_human_id)
        co_located = (
            source.region_id is not None
            and listener.region_id == source.region_id
        )
        if not co_located:
            if carrier is None:
                raise InformationError(
                    "Listener is not in the region where the report originated; "
                    "provide a carrier_human_id present in the listener's region"
                )
            if carrier.region_id != listener.region_id:
                raise InformationError(
                    "Carrier must be co-located with the listener to relay the report"
                )
        source_prov = dict(source.provenance or {})
        chain = list(source_prov.get("chain") or [])
        chain.append(int(source.id))
        hops = len(chain)
        decay = float(param("information.rumor_confidence_decay"))
        confidence = _round(float(source.confidence or 0.0) * decay, 6)
        minimum = float(param("information.min_rumor_confidence"))
        if confidence + 1e-9 < minimum:
            raise InformationError(
                f"Rumor confidence would decay to {confidence}, below "
                f"information.min_rumor_confidence={minimum}"
            )
        origin_id = source_prov.get("origin_record_id", source.id)
        if source.kind == "rumor":
            origin_id = source_prov.get("origin_record_id", source.id)
        elif source.kind == "observation":
            origin_id = source.id
        value = deepcopy(source.value or {})
        title = f"Rumor ({hops} hop(s)): {source.title or source.topic}"[:240]
        record = InformationRecord(
            kind="rumor",
            topic=source.topic,
            resource_type=source.resource_type,
            region_id=listener.region_id,
            controller_agent_id=listener.controller_agent_id,
            author_human_id=listener.id,
            title=title,
            value=value,
            confidence=confidence,
            provenance={
                "method": "testimony_relay",
                "origin_record_id": int(origin_id),
                "source_record_id": int(source.id),
                "source_kind": source.kind,
                "hearsay_hops": hops,
                "chain": chain,
                "listener_human_id": listener.id,
                "carrier_human_id": carrier.id if carrier else None,
                "original_author_human_id": source.author_human_id,
                "note": note[:300],
                "no_new_measurement": True,
            },
            observed_minute=source.observed_minute,
            created_minute=minute_value,
        )
        self.session.add(record)
        await self.session.flush()
        self.session.add(EventLog(
            event_type="information_rumor_relayed",
            agent_id=listener.controller_agent_id,
            payload={
                "record_id": record.id,
                "source_record_id": source.id,
                "origin_record_id": int(origin_id),
                "listener_human_id": listener.id,
                "carrier_human_id": carrier.id if carrier else None,
                "hops": hops,
                "confidence": confidence,
                "minute": minute_value,
            },
        ))
        await self.session.flush()
        return self.serialize_record(record)

    # ---------- ledger-backed libraries ----------
    async def _community_accounts(self, controller_agent_id: int,
                                  resource_type: str) -> list[Account]:
        human_ids = list((await self.session.execute(
            select(Human.id).where(
                Human.controller_agent_id == int(controller_agent_id)
            )
        )).scalars().all())
        warehouse_ids = list((await self.session.execute(
            select(Warehouse.id).where(
                Warehouse.controller_agent_id == int(controller_agent_id)
            )
        )).scalars().all())
        accounts: list[Account] = []
        if human_ids:
            accounts.extend(list((await self.session.execute(
                select(Account).where(
                    Account.owner_type == "human",
                    Account.owner_id.in_(human_ids),
                    Account.resource_type == resource_type,
                    Account.balance > EPS,
                ).order_by(Account.id)
            )).scalars().all()))
        if warehouse_ids:
            accounts.extend(list((await self.session.execute(
                select(Account).where(
                    Account.owner_type == "warehouse",
                    Account.owner_id.in_(warehouse_ids),
                    Account.resource_type == resource_type,
                    Account.balance > EPS,
                ).order_by(Account.id)
            )).scalars().all()))
        return accounts

    async def _consume_community(self, controller_agent_id: int,
                                 requirements: list[tuple[str, float, str]],
                                 minute: int, purpose: str,
                                 meta: dict | None = None) -> list[dict]:
        """Validate and then consume several resources via the ledger."""
        plans: list[tuple[str, float, str, list[tuple[Account, float]]]] = []
        for resource, amount, unit in requirements:
            if amount <= EPS:
                continue
            accounts = await self._community_accounts(
                controller_agent_id, resource
            )
            available = sum(float(a.balance or 0.0) for a in accounts)
            if available + EPS < amount:
                raise InformationError(
                    f"Not enough {resource} in community stock for {purpose}: "
                    f"need {amount} {unit}, have {_round(available)}"
                )
            remaining = float(amount)
            plan: list[tuple[Account, float]] = []
            for account in accounts:
                if remaining <= EPS:
                    break
                take = min(remaining, float(account.balance or 0.0))
                if take > EPS:
                    plan.append((account, take))
                    remaining -= take
            plans.append((resource, float(amount), unit, plan))
        consumed: list[dict] = []
        for resource, amount, unit, plan in plans:
            for account, take in plan:
                try:
                    tx = await self.ledger.consume(
                        account.id, take,
                        description=(
                            f"{purpose}: consume {_round(take)} {unit} "
                            f"{resource} from community stock"
                        ),
                        sim_minute=int(minute),
                        initiator_agent_id=int(controller_agent_id),
                    )
                except LedgerError as exc:
                    raise InformationError(str(exc)) from exc
                tx.meta = {
                    **dict(tx.meta or {}),
                    "purpose": purpose,
                    "controller_agent_id": int(controller_agent_id),
                    **dict(meta or {}),
                    "input_resource": resource,
                    "amount": _round(take),
                }
                consumed.append({
                    "resource": resource,
                    "amount": _round(take),
                    "unit": unit,
                    "account_id": account.id,
                    "owner_type": account.owner_type,
                    "owner_id": account.owner_id,
                    "transaction_id": tx.id,
                })
        await self.session.flush()
        return consumed

    async def create_library(self, controller_agent_id: int, region_id: int,
                             name: str, curator_human_id: int | None = None,
                             minute: int | None = None) -> dict:
        minute_value = await self._minute(minute)
        region = await self.session.get(Region, int(region_id))
        if region is None:
            raise InformationError(f"Region {region_id} not found")
        library_name = (str(name or "").strip()
                        or f"{region.name} community archive")[:160]
        existing = (await self.session.execute(
            select(Library).where(
                Library.controller_agent_id == int(controller_agent_id),
                Library.region_id == int(region.id),
                Library.name == library_name,
            )
        )).scalar_one_or_none()
        if existing is not None:
            raise InformationError(
                f"Library '{library_name}' already exists in {region.name}"
            )
        curator: Human | None = None
        if curator_human_id is not None:
            curator = await self._living_human(curator_human_id)
            if curator.controller_agent_id != int(controller_agent_id):
                raise InformationError(
                    "Curator must be controlled by the library's controller"
                )
            if curator.region_id != int(region.id):
                raise InformationError(
                    "Curator must be present in the library region"
                )
        else:
            curator = (await self.session.execute(
                select(Human).where(
                    Human.controller_agent_id == int(controller_agent_id),
                    Human.region_id == int(region.id),
                    Human.alive == True,  # noqa: E712
                ).order_by(Human.id).limit(1)
            )).scalar_one_or_none()
            if curator is None:
                raise InformationError(
                    "A living curator must be present in the region to found a library"
                )
        timber_m3 = float(param("information.library_timber_m3"))
        fiber_kg = float(param("information.library_plant_fiber_kg"))
        consumed = await self._consume_community(
            controller_agent_id,
            [("timber", timber_m3, "m3"),
             ("plant_fiber", fiber_kg, "kg")],
            minute_value,
            purpose="library_founding",
            meta={"library_name": library_name, "region_id": int(region.id)},
        )
        library = Library(
            controller_agent_id=int(controller_agent_id),
            region_id=int(region.id),
            name=library_name,
            curator_human_id=curator.id,
            founded_minute=minute_value,
            materials={
                "consumed": consumed,
                "timber_m3": _round(timber_m3),
                "plant_fiber_kg": _round(fiber_kg),
                "parameters": {
                    "information.library_timber_m3": timber_m3,
                    "information.library_plant_fiber_kg": fiber_kg,
                },
            },
            extra_data={
                "ledger_transaction_ids": [c["transaction_id"] for c in consumed],
                "curator_name": curator.name,
            },
        )
        self.session.add(library)
        await self.session.flush()
        self.session.add(EventLog(
            event_type="library_founded",
            agent_id=int(controller_agent_id),
            payload={
                "library_id": library.id,
                "library_name": library.name,
                "region_id": library.region_id,
                "curator_human_id": curator.id,
                "consumed": consumed,
                "minute": minute_value,
            },
        ))
        await self.session.flush()
        return await self.serialize_library(library)

    async def archive_record(self, library_id: int, record_id: int,
                             human_id: int, minute: int | None = None) -> dict:
        library = await self.session.get(Library, int(library_id))
        if library is None:
            raise InformationError(f"Library {library_id} not found")
        record = await self.session.get(InformationRecord, int(record_id))
        if record is None:
            raise InformationError(f"Information record {record_id} not found")
        human = await self._living_human(human_id)
        if human.controller_agent_id != library.controller_agent_id:
            raise InformationError(
                "Only a human of the library's controller can archive records"
            )
        if human.region_id != library.region_id:
            raise InformationError(
                "Archivist must be present in the library's region to archive a record"
            )
        minute_value = await self._minute(minute)
        existing = (await self.session.execute(
            select(LibraryEntry).where(
                LibraryEntry.library_id == library.id,
                LibraryEntry.record_id == record.id,
            )
        )).scalar_one_or_none()
        if existing is not None:
            return {
                "library_id": library.id,
                "record_id": record.id,
                "entry_id": existing.id,
                "already_archived": True,
                "added_minute": existing.added_minute,
            }
        entry = LibraryEntry(
            library_id=library.id,
            record_id=record.id,
            added_by_human_id=human.id,
            added_minute=minute_value,
        )
        self.session.add(entry)
        await self.session.flush()
        self.session.add(EventLog(
            event_type="library_record_archived",
            agent_id=library.controller_agent_id,
            payload={
                "library_id": library.id,
                "entry_id": entry.id,
                "record_id": record.id,
                "kind": record.kind,
                "added_by_human_id": human.id,
                "minute": minute_value,
            },
        ))
        await self.session.flush()
        return {
            "library_id": library.id,
            "record_id": record.id,
            "entry_id": entry.id,
            "already_archived": False,
            "added_minute": minute_value,
        }

    async def archive_local_records(self, library_id: int, human_id: int,
                                    include_rumors: bool = True,
                                    minute: int | None = None) -> dict:
        library = await self.session.get(Library, int(library_id))
        if library is None:
            raise InformationError(f"Library {library_id} not found")
        human = await self._living_human(human_id)
        if (human.controller_agent_id != library.controller_agent_id
                or human.region_id != library.region_id):
            raise InformationError(
                "Archivist must be a living human of this library's controller "
                "present in the library region"
            )
        kinds = ["observation", "research"]
        if include_rumors:
            kinds.append("rumor")
        records = list((await self.session.execute(
            select(InformationRecord).where(
                InformationRecord.controller_agent_id == library.controller_agent_id,
                InformationRecord.region_id == library.region_id,
                InformationRecord.kind.in_(kinds),
            ).order_by(InformationRecord.id)
        )).scalars().all())
        archived: list[dict] = []
        for record in records:
            archived.append(await self.archive_record(
                library.id, record.id, human.id, minute
            ))
        return {
            "library_id": library.id,
            "considered": len(records),
            "newly_archived": sum(1 for a in archived if not a["already_archived"]),
            "entries": archived,
        }

    async def library_records(self, library_id: int) -> list[dict]:
        library = await self.session.get(Library, int(library_id))
        if library is None:
            raise InformationError(f"Library {library_id} not found")
        entries = list((await self.session.execute(
            select(LibraryEntry).where(
                LibraryEntry.library_id == library.id
            ).order_by(LibraryEntry.id)
        )).scalars().all())
        records: list[dict] = []
        for entry in entries:
            record = await self.session.get(InformationRecord, entry.record_id)
            if record is not None:
                row = self.serialize_record(record)
                row["library_id"] = library.id
                row["archived_minute"] = entry.added_minute
                row["added_by_human_id"] = entry.added_by_human_id
                records.append(row)
        return records

    # ---------- research synthesis ----------
    async def _accessible_records(self, human: Human,
                                  region_id: int | None) -> list[InformationRecord]:
        records: dict[int, InformationRecord] = {}
        if human.controller_agent_id is not None:
            rows = list((await self.session.execute(
                select(InformationRecord).where(
                    InformationRecord.controller_agent_id
                    == human.controller_agent_id,
                    InformationRecord.kind.in_(VALID_RECORD_KINDS),
                    *([InformationRecord.region_id == int(region_id)]
                      if region_id is not None else []),
                ).order_by(InformationRecord.id)
            )).scalars().all())
            for row in rows:
                records[row.id] = row
        # Any library physically present in the same region makes its holdings
        # accessible to a researcher working there.
        if region_id is not None:
            library_ids = list((await self.session.execute(
                select(Library.id).where(
                    Library.region_id == int(region_id)
                )
            )).scalars().all())
            if library_ids:
                entry_rows = list((await self.session.execute(
                    select(LibraryEntry).where(
                        LibraryEntry.library_id.in_(library_ids)
                    ).order_by(LibraryEntry.id)
                )).scalars().all())
                for entry in entry_rows:
                    record = await self.session.get(
                        InformationRecord, entry.record_id
                    )
                    if record is not None and record.kind in VALID_RECORD_KINDS:
                        records[record.id] = record
        return [records[k] for k in sorted(records)]

    @staticmethod
    def _record_matches(record: InformationRecord, topic: str,
                        resource_type: str | None) -> bool:
        if resource_type:
            if record.resource_type == resource_type:
                return True
            return str(resource_type).lower() in (
                f"{record.topic} {record.title}".lower()
            )
        needle = str(topic or "").strip().lower()
        if not needle or needle in ("local_survey", "all", "general"):
            return True
        haystacks = [
            str(record.topic or "").lower(),
            str(record.title or "").lower(),
            str(record.resource_type or "").lower(),
        ]
        return any(needle == h or needle in h for h in haystacks)

    async def research(self, topic: str, researcher_human_id: int,
                       resource_type: str | None = None,
                       region_id: int | None = None,
                       minute: int | None = None) -> dict:
        researcher = await self._living_human(researcher_human_id)
        minute_value = await self._minute(minute)
        region = (int(region_id) if region_id is not None
                  else researcher.region_id)
        topic_text = str(topic or "").strip()[:120]
        if not topic_text:
            raise InformationError("Research topic cannot be empty")
        resource = (str(resource_type).strip()
                    if resource_type not in (None, "") else None)
        accessible = await self._accessible_records(researcher, region)
        selected = [
            record for record in accessible
            if self._record_matches(record, topic_text, resource)
        ]
        if not selected:
            raise InformationError(
                f"No in-world observations or reports about '{topic_text}' "
                "are accessible here; research cannot invent measurements"
            )
        kind_counts: dict[str, int] = defaultdict(int)
        source_ids: list[int] = []
        confidences: list[float] = []
        readings: dict[str, dict] = {}
        for record in selected:
            kind_counts[record.kind] += 1
            source_ids.append(record.id)
            confidence = float(record.confidence or 0.0)
            confidences.append(confidence)
            deposits = (record.value or {}).get("deposits")
            if not isinstance(deposits, list):
                continue
            for dep in deposits:
                if not isinstance(dep, dict):
                    continue
                if resource and dep.get("resource_type") != resource:
                    continue
                balance = dep.get("balance")
                if not isinstance(balance, (int, float)):
                    continue
                key = str(dep.get("deposit_id") or dep.get("name") or "unknown")
                bucket = readings.setdefault(key, {
                    "deposit_id": dep.get("deposit_id"),
                    "deposit_name": dep.get("name"),
                    "resource_type": dep.get("resource_type"),
                    "unit": dep.get("unit"),
                    "reported_by_region": record.region_id,
                    "reading_count": 0,
                    "balances": [],
                })
                bucket["reading_count"] += 1
                bucket["balances"].append({
                    "record_id": record.id,
                    "kind": record.kind,
                    "confidence": _round(confidence),
                    "balance": _round(balance),
                })
        deposit_reports: dict[str, dict] = {}
        for key in sorted(readings):
            bucket = readings[key]
            values = [float(r["balance"]) for r in bucket["balances"]]
            weights = [max(1e-9, float(r["confidence"])) for r in bucket["balances"]]
            weighted = sum(v * w for v, w in zip(values, weights)) / sum(weights)
            deposit_reports[key] = {
                "deposit_id": bucket["deposit_id"],
                "deposit_name": bucket["deposit_name"],
                "resource_type": bucket["resource_type"],
                "unit": bucket["unit"],
                "reading_count": bucket["reading_count"],
                "mean_balance": _round(sum(values) / len(values)),
                "min_balance": _round(min(values)),
                "max_balance": _round(max(values)),
                "confidence_weighted_mean": _round(weighted),
                "readings": bucket["balances"],
            }
        mean_confidence = (sum(confidences) / len(confidences)
                           if confidences else 0.0)
        value = {
            "topic": topic_text,
            "resource_type": resource,
            "sample_count": len(selected),
            "source_record_ids": source_ids,
            "kind_counts": dict(sorted(kind_counts.items())),
            "mean_confidence": _round(mean_confidence),
            "deposit_reports": deposit_reports,
            "derived_only_from_existing_records": True,
            "no_new_measurements": True,
            "formula": (
                "arithmetic mean and confidence-weighted mean of balances "
                "reported by existing records; ranges are min/max of those "
                "reports; no new measurement is created"
            ),
        }
        research_minutes = float(param("information.research_hours")) * 60.0
        provenance = {
            "method": "aggregation_of_in_world_records",
            "source_record_ids": source_ids,
            "researcher_human_id": researcher.id,
            "region_id": region,
            "research_minutes": _round(research_minutes, 3),
            "no_new_measurement": True,
        }
        record = InformationRecord(
            kind="research",
            topic=topic_text,
            resource_type=resource,
            region_id=region,
            controller_agent_id=researcher.controller_agent_id,
            author_human_id=researcher.id,
            title=f"Research synthesis: {topic_text}"[:240],
            value=value,
            confidence=_round(mean_confidence),
            provenance=provenance,
            observed_minute=minute_value,
            created_minute=minute_value,
        )
        self.session.add(record)
        await self.session.flush()
        # Research is real work and counts toward the researcher's profession.
        try:
            from app.services.culture_service import CultureService
            await CultureService(self.session).record_practice(
                researcher.id, "researching", research_minutes,
                minute_value, process_id="information_research",
                region_id=region,
            )
        except Exception:
            pass
        self.session.add(EventLog(
            event_type="information_research_completed",
            agent_id=researcher.controller_agent_id,
            payload={
                "record_id": record.id,
                "topic": topic_text,
                "resource_type": resource,
                "researcher_human_id": researcher.id,
                "source_record_ids": source_ids,
                "sample_count": len(selected),
                "confidence": _round(mean_confidence),
                "minute": minute_value,
            },
        ))
        await self.session.flush()
        return self.serialize_record(record)

    # ---------- automatic community observations ----------
    async def auto_observe(self, minute: int | None = None,
                           controller_agent_id: int | None = None) -> list[dict]:
        minute_value = await self._minute(minute)
        interval = float(param("information.observation_interval_minutes"))
        query = select(Human).where(
            Human.alive == True,  # noqa: E712
            Human.region_id.isnot(None),
            Human.controller_agent_id.isnot(None),
        ).order_by(Human.id)
        if controller_agent_id is not None:
            query = query.where(
                Human.controller_agent_id == int(controller_agent_id)
            )
        humans = list((await self.session.execute(query)).scalars().all())
        groups: dict[tuple[int, int], list[Human]] = defaultdict(list)
        for human in humans:
            groups[(int(human.controller_agent_id), int(human.region_id))].append(human)
        created: list[dict] = []
        for (controller_id, region_id), members in sorted(groups.items()):
            latest = (await self.session.execute(
                select(InformationRecord).where(
                    InformationRecord.kind == "observation",
                    InformationRecord.controller_agent_id == controller_id,
                    InformationRecord.region_id == region_id,
                    InformationRecord.topic == "local_survey",
                    InformationRecord.resource_type.is_(None),
                ).order_by(InformationRecord.created_minute.desc(),
                           InformationRecord.id.desc()).limit(1)
            )).scalar_one_or_none()
            if (latest is not None
                    and float(minute_value - latest.created_minute) < interval):
                continue
            observer = sorted(members, key=lambda h: h.id)[0]
            created.append(await self.observe(
                observer.id, topic="local_survey", resource_type=None,
                minute=minute_value,
                note="automatic periodic community survey of real regional state",
            ))
        return created

    # ---------- queries / metrics ----------
    async def get_record(self, record_id: int) -> dict | None:
        record = await self.session.get(InformationRecord, int(record_id))
        return self.serialize_record(record) if record is not None else None

    async def list_records(self, controller_agent_id: int | None = None,
                           kind: str | None = None,
                           region_id: int | None = None,
                           topic: str | None = None,
                           library_id: int | None = None,
                           limit: int = 100) -> list[dict]:
        query = select(InformationRecord).order_by(
            InformationRecord.created_minute.desc(),
            InformationRecord.id.desc(),
        ).limit(max(1, min(500, int(limit))))
        if controller_agent_id is not None:
            query = query.where(
                InformationRecord.controller_agent_id
                == int(controller_agent_id)
            )
        if kind:
            query = query.where(InformationRecord.kind == str(kind))
        if region_id is not None:
            query = query.where(InformationRecord.region_id == int(region_id))
        if topic:
            needle = f"%{str(topic).lower()}%"
            query = query.where(
                InformationRecord.topic.ilike(needle)
                | InformationRecord.resource_type.ilike(needle)
            )
        if library_id is not None:
            record_ids = list((await self.session.execute(
                select(LibraryEntry.record_id).where(
                    LibraryEntry.library_id == int(library_id)
                )
            )).scalars().all())
            if not record_ids:
                return []
            query = query.where(InformationRecord.id.in_(record_ids))
        rows = list((await self.session.execute(query)).scalars().all())
        return [self.serialize_record(row) for row in rows]

    async def list_libraries(self, controller_agent_id: int | None = None,
                             region_id: int | None = None) -> list[dict]:
        query = select(Library).order_by(Library.region_id, Library.id)
        if controller_agent_id is not None:
            query = query.where(
                Library.controller_agent_id == int(controller_agent_id)
            )
        if region_id is not None:
            query = query.where(Library.region_id == int(region_id))
        rows = list((await self.session.execute(query)).scalars().all())
        return [await self.serialize_library(row) for row in rows]

    async def metrics(self, controller_agent_id: int | None = None) -> dict:
        records_query = select(InformationRecord).order_by(
            InformationRecord.id
        )
        if controller_agent_id is not None:
            records_query = records_query.where(
                InformationRecord.controller_agent_id
                == int(controller_agent_id)
            )
        records = list((await self.session.execute(records_query)).scalars().all())
        by_kind: dict[str, int] = defaultdict(int)
        by_topic: dict[str, int] = defaultdict(int)
        confidence_sums: dict[str, float] = defaultdict(float)
        for record in records:
            by_kind[record.kind] += 1
            by_topic[record.topic] += 1
            confidence_sums[record.kind] += float(record.confidence or 0.0)
        libraries = await self.list_libraries(controller_agent_id)
        return {
            "controller_agent_id": controller_agent_id,
            "record_counts": dict(sorted(by_kind.items())),
            "topic_counts": dict(sorted(by_topic.items())),
            "mean_confidence_by_kind": {
                kind: _round(confidence_sums[kind] / by_kind[kind])
                for kind in sorted(by_kind)
            },
            "libraries": libraries,
            "library_count": len(libraries),
            "recent_records": [
                self.serialize_record(r) for r in records[-10:][::-1]
            ],
        }
