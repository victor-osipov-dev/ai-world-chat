import difflib
import hashlib
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, desc
from sqlalchemy.orm import selectinload
from app.models.models import (
    Program, Agent, ProgramRun, ProgramVersion, ProgramVersionSignature,
)
from app.services.runner_service import run_python, sanitize_module_name
from app.core.utils import utc_iso
import logging

logger = logging.getLogger(__name__)


class ProgramService:
    def __init__(self, session: AsyncSession):
        self.session = session
    
    async def create_program(self, author_id: int, name: str, purpose: str, 
                            code: str, extra_data: dict = None) -> Program:
        program = Program(
            author_id=author_id,
            name=name,
            purpose=purpose,
            code=code,
            extra_data=extra_data or {}
        )
        self.session.add(program)
        await self.session.flush()
        await self.record_version(program, author_id, change_note="created")
        await self.session.commit()
        await self.session.refresh(program)
        logger.info(f"Program '{name}' created by agent {author_id}")
        return program
    
    async def get_program(self, program_id: int) -> Program | None:
        result = await self.session.execute(select(Program).where(Program.id == program_id))
        return result.scalar_one_or_none()

    async def update_program(self, program_id: int, editor_id: int, code: str,
                             name: str | None = None, purpose: str | None = None) -> Program | None:
        """Apply a fix/enhancement to an existing program in place (bumps version)."""
        program = await self.get_program(program_id)
        if not program:
            return None
        program.code = code.strip()
        if name:
            program.name = name[:100]
        if purpose:
            program.purpose = purpose
        program.version = (program.version or 1) + 1
        await self.record_version(program, editor_id, change_note="updated")
        try:
            await self.session.commit()
        except Exception:
            raise
        await self.session.refresh(program)
        logger.info(f"Program '{program.name}' (id {program.id}) updated by agent {editor_id} to v{program.version}")
        return program

    async def record_version(self, program: Program, author_id: int | None,
                             change_note: str = "") -> ProgramVersion:
        """Persist an immutable snapshot of the current program state."""
        version = ProgramVersion(
            program_id=program.id,
            version=program.version or 1,
            author_id=author_id,
            name=program.name,
            purpose=program.purpose or "",
            code=program.code or "",
            sha256=hashlib.sha256((program.code or "").encode("utf-8")).hexdigest(),
            change_note=(change_note or "")[:300],
        )
        self.session.add(version)
        await self.session.flush()
        return version

    async def list_versions(self, program_id: int) -> list[dict]:
        result = await self.session.execute(
            select(ProgramVersion)
            .where(ProgramVersion.program_id == program_id)
            .order_by(ProgramVersion.version.asc())
        )
        versions = list(result.scalars().all())
        signatures = await self.list_signatures(program_id)
        by_version: dict[int, list[dict]] = {}
        for sig in signatures:
            by_version.setdefault(int(sig["version"]), []).append(sig)
        return [
            {
                "id": v.id,
                "program_id": v.program_id,
                "version": v.version,
                "author_id": v.author_id,
                "name": v.name,
                "purpose": v.purpose,
                "code": v.code,
                "sha256": v.sha256,
                "change_note": v.change_note,
                "created_at": utc_iso(v.created_at),
                "signatures": by_version.get(int(v.version), []),
                "signed_by": [
                    s["agent_name"] for s in by_version.get(int(v.version), [])
                ],
            }
            for v in versions
        ]

    # ---------- version signatures ----------

    @staticmethod
    def signature_digest(program_id: int, version: int, version_sha256: str,
                         agent_id: int) -> str:
        """Deterministic approval digest binding an agent to an exact snapshot."""
        payload = f"{int(program_id)}:{int(version)}:{version_sha256}:{int(agent_id)}"
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    async def _get_version(self, program_id: int, version: int) -> ProgramVersion | None:
        result = await self.session.execute(
            select(ProgramVersion).where(
                ProgramVersion.program_id == program_id,
                ProgramVersion.version == version,
            )
        )
        return result.scalar_one_or_none()

    async def _agent_names(self, agent_ids: set[int]) -> dict[int, str]:
        if not agent_ids:
            return {}
        rows = (await self.session.execute(
            select(Agent).where(Agent.id.in_(sorted(agent_ids)))
        )).scalars().all()
        return {a.id: a.name for a in rows}

    def _signature_dict(self, sig: ProgramVersionSignature,
                        agent_name: str | None = None) -> dict:
        return {
            "id": sig.id,
            "program_id": sig.program_id,
            "version": sig.version,
            "agent_id": sig.agent_id,
            "agent_name": agent_name or f"agent {sig.agent_id}",
            "version_sha256": sig.version_sha256,
            "signature": sig.signature,
            "note": sig.note or "",
            "created_at": utc_iso(sig.created_at),
        }

    async def sign_version(self, program_id: int, version: int, agent_id: int,
                           note: str = "") -> dict | None:
        """Approve one immutable version. Re-signing returns the existing row.

        Returns None when the program, the version or the agent does not exist.
        """
        program = await self.get_program(program_id)
        if not program:
            return None
        snapshot = await self._get_version(program_id, version)
        if not snapshot:
            return None
        agent = await self.session.get(Agent, agent_id)
        if not agent:
            return None
        existing = (await self.session.execute(
            select(ProgramVersionSignature).where(
                ProgramVersionSignature.program_id == program_id,
                ProgramVersionSignature.version == version,
                ProgramVersionSignature.agent_id == agent_id,
            )
        )).scalar_one_or_none()
        if existing:
            result = self._signature_dict(existing, agent.name)
            result["already_signed"] = True
            return result
        sig = ProgramVersionSignature(
            program_id=program_id,
            version=version,
            agent_id=agent_id,
            version_sha256=snapshot.sha256,
            signature=self.signature_digest(program_id, version, snapshot.sha256, agent_id),
            note=(note or "")[:300],
        )
        self.session.add(sig)
        await self.session.commit()
        await self.session.refresh(sig)
        result = self._signature_dict(sig, agent.name)
        result["already_signed"] = False
        logger.info("Agent %s signed program %s v%s", agent_id, program_id, version)
        return result

    async def list_signatures(self, program_id: int,
                              version: int | None = None) -> list[dict]:
        query = select(ProgramVersionSignature).where(
            ProgramVersionSignature.program_id == program_id
        )
        if version is not None:
            query = query.where(ProgramVersionSignature.version == version)
        query = query.order_by(
            ProgramVersionSignature.version.asc(),
            ProgramVersionSignature.created_at.asc(),
            ProgramVersionSignature.id.asc(),
        )
        rows = list((await self.session.execute(query)).scalars().all())
        names = await self._agent_names({r.agent_id for r in rows})
        return [self._signature_dict(r, names.get(r.agent_id)) for r in rows]

    async def verify_signatures(self, program_id: int,
                                version: int | None = None) -> dict | None:
        """Recompute every signature against the stored snapshot.

        A signature is valid only if it still matches both the exact snapshot
        sha256 and the deterministic digest for its signer.
        """
        program = await self.get_program(program_id)
        if not program:
            return None
        snapshots = {
            int(v.version): v for v in (await self.session.execute(
                select(ProgramVersion).where(ProgramVersion.program_id == program_id)
            )).scalars().all()
        }
        if version is not None and version not in snapshots:
            return None
        signatures = await self.list_signatures(program_id, version)
        checked: list[dict] = []
        for sig in signatures:
            snapshot = snapshots.get(int(sig["version"]))
            expected = (
                self.signature_digest(program_id, sig["version"], snapshot.sha256, sig["agent_id"])
                if snapshot else None
            )
            sha_matches = bool(snapshot and snapshot.sha256 == sig["version_sha256"])
            digest_matches = bool(expected and expected == sig["signature"])
            checked.append({
                **sig,
                "current_sha256": snapshot.sha256 if snapshot else None,
                "sha256_matches": sha_matches,
                "digest_matches": digest_matches,
                "valid": sha_matches and digest_matches,
            })
        target_versions = [version] if version is not None else sorted(snapshots)
        return {
            "program_id": program_id,
            "version": version,
            "total": len(checked),
            "valid": sum(1 for c in checked if c["valid"]),
            "invalid": sum(1 for c in checked if not c["valid"]),
            "all_valid": all(c["valid"] for c in checked),
            "unsigned_versions": [
                v for v in target_versions
                if not any(int(c["version"]) == int(v) for c in checked)
            ],
            "signatures": checked,
        }

    async def diff_versions(self, program_id: int, from_version: int | None = None,
                            to_version: int | None = None) -> dict | None:
        """Unified diff between two snapshots of a program.

        With no versions given, compares the previous snapshot with the latest
        one. Passing only `to_version` compares its predecessor with it;
        `to_version=1` yields the initial-version diff against an empty file.
        Returns None if the program or a requested version does not exist.
        """
        program = await self.get_program(program_id)
        if not program:
            return None
        result = await self.session.execute(
            select(ProgramVersion)
            .where(ProgramVersion.program_id == program_id)
            .order_by(ProgramVersion.version.asc())
        )
        versions = list(result.scalars().all())
        if not versions:
            return None
        by_version = {int(v.version): v for v in versions}
        if to_version is None:
            to_v = versions[-1]
        else:
            to_v = by_version.get(int(to_version))
            if to_v is None:
                return None
        if from_version is None:
            idx = versions.index(to_v)
            from_v = versions[idx - 1] if idx > 0 else None
        else:
            from_v = by_version.get(int(from_version))
            if from_v is None:
                return None

        from_code = (from_v.code or "") if from_v else ""
        to_code = to_v.code or ""
        diff_lines = list(difflib.unified_diff(
            from_code.splitlines(), to_code.splitlines(),
            fromfile=(f"v{from_v.version}" if from_v else "/dev/null"),
            tofile=f"v{to_v.version}", lineterm="",
        ))
        added = sum(
            1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++")
        )
        removed = sum(
            1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---")
        )
        code_changed = from_code != to_code
        name_changed = bool(from_v and (from_v.name or "") != (to_v.name or ""))
        purpose_changed = bool(
            from_v and (from_v.purpose or "") != (to_v.purpose or "")
        )
        changed = code_changed or name_changed or purpose_changed or from_v is None

        def meta(v: ProgramVersion | None) -> dict | None:
            if v is None:
                return None
            return {
                "id": v.id,
                "version": v.version,
                "author_id": v.author_id,
                "name": v.name,
                "purpose": v.purpose,
                "sha256": v.sha256,
                "change_note": v.change_note,
                "created_at": utc_iso(v.created_at),
            }

        parts: list[str] = []
        if from_v is None:
            parts.append(f"Initial version v{to_v.version}")
        else:
            parts.append(f"v{from_v.version} -> v{to_v.version}")
        if code_changed:
            parts.append(f"+{added}/-{removed} lines")
        else:
            parts.append("code unchanged")
        if name_changed:
            parts.append("name changed")
        if purpose_changed:
            parts.append("purpose changed")

        return {
            "program_id": program.id,
            "program_name": program.name,
            "from_version": from_v.version if from_v else None,
            "to_version": to_v.version,
            "from_sha256": from_v.sha256 if from_v else None,
            "to_sha256": to_v.sha256,
            "code_changed": code_changed,
            "name_changed": name_changed,
            "purpose_changed": purpose_changed,
            "changed": changed,
            "stats": {"added": added, "removed": removed},
            "summary": "; ".join(parts),
            "diff": "\n".join(diff_lines),
            "from": meta(from_v),
            "to": meta(to_v),
        }

    async def rollback_program(self, program_id: int, version_number: int,
                               editor_id: int) -> Program | None:
        """Restore an old version as a NEW version (history is never rewritten)."""
        program = await self.get_program(program_id)
        if not program:
            return None
        result = await self.session.execute(
            select(ProgramVersion).where(
                ProgramVersion.program_id == program_id,
                ProgramVersion.version == version_number,
            )
        )
        old = result.scalar_one_or_none()
        if not old:
            return None
        updated = await self.update_program(
            program_id, editor_id, old.code, name=old.name, purpose=old.purpose
        )
        if updated:
            latest = await self.session.execute(
                select(ProgramVersion).where(
                    ProgramVersion.program_id == program_id,
                    ProgramVersion.version == updated.version,
                )
            )
            v = latest.scalar_one_or_none()
            if v:
                v.change_note = f"rollback to v{version_number}"[:300]
                await self.session.commit()
        return updated
    
    async def list_programs(self, limit: int = 50) -> list[dict]:
        result = await self.session.execute(
            select(Program, Agent.name)
            .join(Agent, Agent.id == Program.author_id)
            .order_by(Program.created_at.desc())
            .limit(limit)
        )
        rows = result.all()
        
        return [
            {
                "id": p.id,
                "author_id": p.author_id,
                "author_name": author_name,
                "name": p.name,
                "purpose": p.purpose,
                "code": p.code,
                "version": p.version,
                "created_at": utc_iso(p.created_at)
            }
            for p, author_name in rows
        ]
    
    async def get_programs_by_agent(self, agent_id: int) -> list[dict]:
        result = await self.session.execute(
            select(Program).where(Program.author_id == agent_id).order_by(Program.created_at.desc())
        )
        programs = list(result.scalars().all())
        
        return [
            {
                "id": p.id,
                "name": p.name,
                "purpose": p.purpose,
                "code": p.code,
                "version": p.version,
                "created_at": utc_iso(p.created_at)
            }
            for p in programs
        ]
    
    async def share_program(self, program_id: int, shared_by: int) -> dict | None:
        program = await self.get_program(program_id)
        if not program:
            return None
        
        return {
            "id": program.id,
            "name": program.name,
            "purpose": program.purpose,
            "code": program.code,
            "author_id": program.author_id,
            "shared_by": shared_by
        }

    def _run_dict(self, run: ProgramRun) -> dict:
        agent = run.__dict__.get("agent")
        return {
            "id": run.id,
            "program_id": run.program_id,
            "agent_id": run.agent_id,
            "agent": agent.name if agent else None,
            "status": run.status,
            "exit_code": run.exit_code,
            "output": run.output or "",
            "error": run.error or "",
            "duration_ms": run.duration_ms,
            "created_at": utc_iso(run.created_at)
        }

    async def installed_modules(self, exclude_program_id: int | None = None) -> dict[str, str]:
        """Return {module_name: source} for all published programs, newest first.

        Latest program/version wins on name conflicts. Used by the runner so
        programs can import each other by name in the shared workspace.
        """
        result = await self.session.execute(
            select(Program)
            .order_by(desc(Program.id))
        )
        modules: dict[str, str] = {}
        for p in result.scalars().all():
            if p.id == exclude_program_id:
                continue
            safe = sanitize_module_name(p.name)
            if safe and safe not in modules:
                modules[safe] = p.code or ""
        return modules

    async def _apply_world_actions(self, program: Program, agent_id: int | None,
                                   actions: list[dict],
                                   allowed_sender_ids: set[int] | None = None,
                                   extra_meta: dict | None = None) -> list[dict]:
        """Validate and execute action intents queued by a program run.

        Programs can queue transfers, journeys, market orders, human plan
        notes and production goals. Everything is validated by the same
        simulation services used by direct agent actions; ledger effects still
        go through double-entry accounts. In contract mode (`allowed_sender_ids`)
        a program may only act through the contract parties.
        """
        if not actions:
            return []
        from app.models.models import Human, SimulationState, EventLog
        from app.services.ledger_service import LedgerService, LedgerError, EPS
        from app.services.travel_service import TravelService
        from app.services.market_service import MarketService
        from app.services.production_service import ProductionService
        if not agent_id:
            return [
                {"ok": False, "type": a.get("type"), "error": "Program run has no agent identity; actions ignored"}
                for a in actions
            ]
        ledger = LedgerService(self.session)
        humans = list((await self.session.execute(select(Human))).scalars().all())
        humans_by_id = {h.id: h for h in humans}

        def find_human(ref) -> Human | None:
            if isinstance(ref, int):
                return humans_by_id.get(ref)
            text = str(ref or "").strip().lower()
            if not text:
                return None
            if text.isdigit() and int(text) in humans_by_id:
                return humans_by_id[int(text)]
            exact = [h for h in humans if h.name.lower() == text]
            if len(exact) == 1:
                return exact[0]
            pref = [h for h in humans if h.name.lower().startswith(text)]
            return pref[0] if len(pref) == 1 else None

        def controlled_error(human: Human | None, role: str = "human") -> str | None:
            if human is None or not human.alive:
                return f"{role.capitalize()} human not found or not alive"
            if allowed_sender_ids is not None:
                if human.id not in allowed_sender_ids:
                    return f"{role.capitalize()} {human.name} is not a party to this contract"
            elif human.controller_agent_id != agent_id:
                return f"Agent {agent_id} does not control {role} {human.name}"
            return None

        state = (await self.session.execute(select(SimulationState).limit(1))).scalar_one_or_none()
        sim = state.world_minute if state else 360
        results: list[dict] = []
        for idx, action in enumerate(actions[:50]):
            if not isinstance(action, dict):
                results.append({"ok": False, "error": "Malformed action"})
                continue
            typ = str(action.get("type") or "").strip().lower()

            if typ == "move":
                human = find_human(action.get("human") or action.get("human_name"))
                err = controlled_error(human)
                if err:
                    results.append({"action": typ, "ok": False, "error": err})
                    continue
                region_ref = str(action.get("region") or action.get("to_region") or action.get("to") or "").strip()
                travel = TravelService(self.session)
                region = await travel.find_region(region_ref)
                if region is None:
                    results.append({"action": typ, "ok": False, "error": f"Region '{region_ref}' not found"})
                    continue
                try:
                    journal = await travel.start_journey(
                        human, region, reason=str(action.get("reason") or f"program {program.name}")[:200]
                    )
                    results.append({
                        "action": typ, "ok": True, "human": human.name,
                        "to_region": region.code, "distance_km": journal.get("distance_km"),
                        "arrive_minute": journal.get("arrive_minute"),
                    })
                except Exception as e:
                    results.append({"action": typ, "ok": False, "error": str(e)})
                continue

            if typ == "order":
                human = find_human(action.get("human") or action.get("human_name"))
                err = controlled_error(human)
                if err:
                    results.append({"action": typ, "ok": False, "error": err})
                    continue
                resource = str(action.get("resource") or "").strip().lower()
                side = str(action.get("side") or "").strip().lower()
                try:
                    qty = float(action.get("quantity"))
                    price = float(action.get("price") if action.get("price") is not None else action.get("limit_price"))
                except (TypeError, ValueError):
                    qty = price = 0.0
                if not resource or side not in ("buy", "sell") or qty <= 0 or price <= 0:
                    results.append({"action": typ, "ok": False, "error": "Order needs resource, side buy/sell, positive quantity and price"})
                    continue
                try:
                    order = await MarketService(self.session).place_order(
                        agent_id, human.id, resource, side, qty, price,
                        sim_minute=sim, commit=False,
                    )
                    results.append({
                        "action": typ, "ok": True, "human": human.name,
                        "order_id": order.get("id") if isinstance(order, dict) else None,
                        "resource": resource, "side": side,
                        "quantity": qty, "price": price,
                    })
                except Exception as e:
                    results.append({"action": typ, "ok": False, "error": str(e)})
                continue

            if typ == "produce":
                from app.core.task_spec import TaskSpecError
                output_resource = str(action.get("output_resource") or "").strip().lower()
                try:
                    quantity = float(action.get("quantity"))
                except (TypeError, ValueError):
                    quantity = 0.0
                unit = str(action.get("unit") or "piece").strip()
                requirements = action.get("requirements")
                if not isinstance(requirements, dict):
                    requirements = {}
                verification = action.get("verification") or ["quantity matches request"]
                title = str(action.get("title") or f"Program {program.name} production")[:200]
                if not output_resource or quantity <= 0:
                    results.append({"action": typ, "ok": False, "error": "Produce needs output_resource and positive quantity"})
                    continue
                try:
                    goal = await ProductionService(self.session).plan_goal(
                        agent_id, output_resource, quantity, unit,
                        requirements, verification, title=title, commit=False,
                    )
                    report = goal.get("report") or {}
                    results.append({
                        "action": typ, "ok": True, "goal_id": goal.get("id"),
                        "title": goal.get("title"), "status": goal.get("status"),
                        "feasible": report.get("feasible"),
                        "ready_to_execute": report.get("ready_to_execute"),
                        "blockers": report.get("blockers") or [],
                    })
                except Exception as e:
                    results.append({"action": typ, "ok": False, "error": f"{type(e).__name__}: {e}"})
                continue

            if typ == "plan":
                human = find_human(action.get("human") or action.get("human_name"))
                err = controlled_error(human)
                if err:
                    results.append({"action": typ, "ok": False, "error": err})
                    continue
                summary = str(action.get("summary") or "").strip()[:300]
                if not summary:
                    results.append({"action": typ, "ok": False, "error": "Plan summary is required"})
                    continue
                plan = dict(human.strategic_plan or {})
                plan["summary"] = summary
                plan["updated_by_agent_id"] = agent_id
                human.strategic_plan = plan
                results.append({"action": typ, "ok": True, "human": human.name, "summary": summary})
                continue

            if typ != "transfer":
                results.append({"action": typ, "ok": False, "error": f"Unknown action type '{typ}'"})
                continue
            sender = find_human(action.get("from_human"))
            recipient = find_human(action.get("to_human"))
            resource = str(action.get("resource") or "").strip().lower()
            try:
                amount = float(action.get("amount"))
            except (TypeError, ValueError):
                amount = 0.0
            if not (amount > 0 and amount < 1e12) or amount != amount:
                results.append({"action": typ, "ok": False, "error": "Amount must be a positive finite number"})
                continue
            if not resource:
                results.append({"action": typ, "ok": False, "error": "Resource is required"})
                continue
            if not sender or not sender.alive:
                results.append({"action": typ, "ok": False, "error": "Sender human not found or not alive"})
                continue
            if allowed_sender_ids is not None:
                if sender.id not in allowed_sender_ids:
                    results.append({
                        "action": typ, "ok": False,
                        "error": f"Sender {sender.name} is not a party to this contract",
                    })
                    continue
            elif sender.controller_agent_id != agent_id:
                results.append({"action": typ, "ok": False, "error": f"Agent {agent_id} does not control sender {sender.name}"})
                continue
            if not recipient or not recipient.alive:
                results.append({"action": typ, "ok": False, "error": "Recipient human not found or not alive"})
                continue
            if sender.id == recipient.id:
                results.append({"action": typ, "ok": False, "error": "Sender and recipient must differ"})
                continue
            sender_acc = await ledger.find_account("human", sender.id, resource)
            if not sender_acc or (sender_acc.balance or 0.0) + EPS < amount:
                results.append({
                    "action": typ, "ok": False,
                    "error": f"{sender.name} has insufficient {resource} "
                             f"({sender_acc.balance if sender_acc else 0.0} < {amount})",
                })
                continue
            try:
                recipient_acc = await ledger.get_or_create_account(
                    "human", recipient.id, resource, sender_acc.unit,
                )
                reason = str(action.get("reason") or "")[:200]
                await ledger.transfer(
                    sender_acc.id, recipient_acc.id, amount, kind="program_transfer",
                    description=(
                        f"Program '{program.name}' (id {program.id}): "
                        f"{sender.name} -> {recipient.name} {amount:g} {resource}"
                        + (f" -- {reason}" if reason else "")
                    ),
                    program_id=program.id, initiator_agent_id=agent_id, sim_minute=sim,
                    meta={"program_action_index": idx, "reason": reason, **(extra_meta or {})},
                )
                results.append({
                    "action": typ, "ok": True,
                    "from": sender.name, "to": recipient.name,
                    "resource": resource, "amount": amount,
                })
            except LedgerError as e:
                results.append({"action": typ, "ok": False, "error": str(e)})
        if results:
            self.session.add(EventLog(
                event_type="program_world_actions",
                agent_id=agent_id,
                payload={
                    "program_id": program.id, "program_name": program.name,
                    "executed": sum(1 for r in results if r.get("ok")),
                    "rejected": sum(1 for r in results if not r.get("ok")),
                    "results": results[:10],
                },
            ))
        return results

    async def run_program(self, program_id: int, agent_id: int | None = None,
                          stdin: str = "", timeout: int = 20,
                          allowed_sender_ids: set[int] | None = None,
                          world_context: dict | None = None,
                          commit: bool = True) -> dict | None:
        program = await self.get_program(program_id)
        if not program:
            return None
        modules = await self.installed_modules()
        world_api = None
        try:
            from app.services.world_service import WorldService
            snapshot = await WorldService(self.session).snapshot()
            world_api = {"agent_id": agent_id, "world": snapshot}
            if world_context:
                world_api.update(world_context)
        except Exception as e:
            logger.warning("world snapshot for program failed: %s", e)
        result = await run_python(program.code, stdin or "", timeout=timeout,
                                  modules=modules, world_api=world_api)
        if result.get("inert"):
            note = (
                "[program] No output and no world_api actions were produced; "
                "this run had no observable effect. Put actions at top level "
                "or inside def run() (auto-invoked once)."
            )
            result["output"] = ((result.get("output") or "") + "\n" + note).strip()
        world_actions = result.get("world_actions") or []
        executed: list[dict] = []
        if result["status"] == "success":
            contract = (world_context or {}).get("contract") or {}
            extra_meta = {"agreement_id": contract["agreement_id"]} if contract.get("agreement_id") else None
            executed = await self._apply_world_actions(
                program, agent_id, world_actions,
                allowed_sender_ids=allowed_sender_ids, extra_meta=extra_meta,
            )
        if world_actions:
            lines = [f"[world api] {len(executed)} action intent(s):"]
            for r in executed:
                if r.get("ok"):
                    action_type = r.get("action") or "transfer"
                    if action_type == "transfer":
                        lines.append(
                            f"  OK transfer {float(r.get('amount') or 0):g} {r.get('resource')}: "
                            f"{r.get('from')} -> {r.get('to')}"
                        )
                    elif action_type == "move":
                        lines.append(
                            f"  OK move {r.get('human')} -> {r.get('to_region')} "
                            f"({r.get('distance_km')} km, arrive minute {r.get('arrive_minute')})"
                        )
                    elif action_type == "order":
                        lines.append(
                            f"  OK order {r.get('side')} {r.get('quantity')} {r.get('resource')} "
                            f"@ {r.get('price')} for {r.get('human')} (order #{r.get('order_id')})"
                        )
                    elif action_type == "produce":
                        lines.append(
                            f"  OK produce goal #{r.get('goal_id')} [{r.get('status')}] "
                            f"feasible={r.get('feasible')} ready={r.get('ready_to_execute')}"
                        )
                    else:
                        lines.append(f"  OK {action_type} {r.get('human', '')}".rstrip())
                else:
                    lines.append(f"  REJECTED {r.get('action', '')}: {r.get('error')}")
            if not executed:
                lines.append("  (actions run only when the program exits successfully)")
            result["output"] = ((result.get("output") or "") + "\n" + "\n".join(lines)).strip()
        run = ProgramRun(
            program_id=program.id,
            agent_id=agent_id,
            status=result["status"],
            exit_code=result.get("exit_code"),
            output=result.get("output") or "",
            error=result.get("error") or "",
            input_text=stdin or "",
            duration_ms=result.get("duration_ms"),
        )
        self.session.add(run)
        if commit:
            for attempt in range(4):
                try:
                    await self.session.commit()
                    break
                except Exception as e:
                    if "locked" in str(e) and attempt < 3:
                        import asyncio
                        await asyncio.sleep(1.0)
                        self.session.expire_all()
                        continue
                    raise
        else:
            await self.session.flush()
        loaded_run = (await self.session.execute(
            select(ProgramRun)
            .options(selectinload(ProgramRun.agent))
            .where(ProgramRun.id == run.id)
        )).scalar_one()
        return {**self._run_dict(loaded_run), "world_actions": executed}

    async def list_runs(self, program_id: int, limit: int = 20) -> list[dict]:
        result = await self.session.execute(
            select(ProgramRun)
            .options(selectinload(ProgramRun.agent))
            .where(ProgramRun.program_id == program_id)
            .order_by(desc(ProgramRun.id))
            .limit(limit)
        )
        runs = list(result.scalars().all())
        runs.reverse()
        return [self._run_dict(r) for r in runs]

    async def latest_runs_map(self, program_ids: list[int], limit: int = 15) -> dict[int, dict]:
        """Return {program_id: latest run dict} for the given program ids."""
        if not program_ids:
            return {}
        result = await self.session.execute(
            select(ProgramRun)
            .options(selectinload(ProgramRun.agent))
            .where(ProgramRun.program_id.in_(program_ids))
            .order_by(desc(ProgramRun.id))
            .limit(limit * 3)
        )
        runs = result.scalars().all()
        latest: dict[int, dict] = {}
        for run in sorted(runs, key=lambda r: r.id, reverse=True):
            if run.program_id not in latest:
                latest[run.program_id] = self._run_dict(run)
        return latest
