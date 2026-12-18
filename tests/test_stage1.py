"""Stage 1 tests: real geography seed, conservation ledger, clock/events,
multi-human controllers and immutable program versioning.

Run with: python -m pytest tests/test_stage1.py -q
(synchronous tests wrap asyncio.run, so no pytest-asyncio plugin is needed).
"""
import asyncio
import os
import tempfile

from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession

from app.models.models import Base, Agent
from app.services.world_service import WorldService, format_sim_time
from app.services.ledger_service import LedgerService, LedgerError, WORLD_SOURCE
from app.services.program_service import ProgramService
from app.services.agreement_service import AgreementService


def run(coro):
    return asyncio.run(coro)


async def _make_session(tmp_path):
    db = os.path.join(tmp_path, "test.db")
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    session = Session()
    session.add(Agent(id=1, name="Controller One", topic="Anthropology", knowledge="k", memory=[]))
    await session.commit()
    return engine, session


def test_world_seed_origin_population_and_conservation(tmp_path):
    async def scenario():
        engine, s = await _make_session(tmp_path)
        try:
            ws = WorldService(s)
            created = await ws.seed_world()
            assert created["regions"] == 18
            assert created["deposits"] == 53
            assert created["humans"] == 12
            snap = await ws.snapshot()
            assert snap["origin"]["region_code"] == "omo_kibish"
            assert snap["counts"]["humans"] == 12
            assert snap["controllers"][0]["human_count"] == 12
            # 2..100 humans per controller constraint
            assert 2 <= snap["controllers"][0]["human_count"] <= 100
            assert snap["conservation"]["balanced"] is True
            for h in snap["humans"]:
                assert "food" in h["inventory"] and h["inventory"]["food"]["balance"] == 5.0
                assert h["strategic_plan"]["goal_survive"] == 1.0
                assert h["strategic_plan"]["goal_realism"] == 1.0
                # humans start near Omo Kibish (5.35N, 35.80E)
                assert abs(h["lat"] - 5.35) < 0.1
                assert abs(h["lon"] - 35.80) < 0.1
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_clock_events_and_regeneration(tmp_path):
    async def scenario():
        engine, s = await _make_session(tmp_path)
        try:
            ws = WorldService(s)
            await ws.seed_world()
            before = await ws.snapshot()
            res = await ws.advance_clock(1440)
            assert res["events_created"] == 12
            assert format_sim_time(res["state"].world_minute)["day"] == 2
            after = await ws.snapshot()
            fish0 = next(d for d in before["deposits"] if d["name"] == "Omo River fish stock")
            fish1 = next(d for d in after["deposits"] if d["name"] == "Omo River fish stock")
            gathered_fish = res["routine"]["gathered"].get("fish", 0.0)
            assert abs((fish1["remaining"] - (fish0["remaining"] + 30 - gathered_fish))) < 1e-3
            assert gathered_fish > 0
            assert after["conservation"]["balanced"] is True
            assert after["counts"]["pending_events"] == 12
            due = await ws.due_controller_ids(res["state"].world_minute)
            assert due == [1]
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_ledger_blocks_overdraft_and_unequal_exchange(tmp_path):
    async def scenario():
        engine, s = await _make_session(tmp_path)
        try:
            ws = WorldService(s)
            await ws.seed_world()
            snap = await ws.snapshot()
            h1, h2 = snap["humans"][0]["id"], snap["humans"][1]["id"]
            ledger = LedgerService(s)
            src = await ledger.find_account("human", h1, "food")
            dst = await ledger.find_account("human", h2, "food")
            await ledger.transfer(src.id, dst.id, 2.0, description="share food")
            await s.commit()
            assert src.balance == 3.0 and dst.balance == 7.0
            try:
                await ledger.transfer(src.id, dst.id, 99.0)
                assert False, "overdraft must fail"
            except LedgerError:
                pass
            water = await ledger.find_account("human", h1, "water")
            try:
                await ledger.transfer(src.id, water.id, 1.0)
                assert False, "cross-resource transfer must fail"
            except LedgerError:
                pass
            source = await ledger.find_account(WORLD_SOURCE, 0, "food")
            try:
                await ledger.transfer(source.id, src.id, 1.0)
                assert False, "direct world_source transfer must fail"
            except LedgerError:
                pass
            # consume returns units to world source; total stays balanced
            await ledger.consume(src.id, 1.0, description="eat")
            await s.commit()
            audit = await ledger.audit()
            assert audit["balanced"] is True
            assert src.balance == 2.0
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_program_versions_and_rollback(tmp_path):
    async def scenario():
        engine, s = await _make_session(tmp_path)
        try:
            ps = ProgramService(s)
            p = await ps.create_program(1, "LoanContract", "records a debt", "print('v1')")
            await ps.update_program(p.id, 1, "print('v2')", purpose="v2")
            versions = await ps.list_versions(p.id)
            assert [v["version"] for v in versions] == [1, 2]
            assert versions[0]["code"] == "print('v1')"
            assert versions[1]["code"] == "print('v2')"
            assert versions[0]["sha256"] != versions[1]["sha256"]
            rolled = await ps.rollback_program(p.id, 1, 1)
            assert rolled.version == 3 and rolled.code == "print('v1')"
            versions = await ps.list_versions(p.id)
            assert [v["version"] for v in versions] == [1, 2, 3]
            assert versions[2]["change_note"] == "rollback to v1"
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_agreement_join_works(tmp_path):
    async def scenario():
        engine, s = await _make_session(tmp_path)
        try:
            s.add(Agent(id=2, name="Second", topic="Law", knowledge="k", memory=[]))
            await s.commit()
            svc = AgreementService(s)
            a = await svc.create_agreement("Loan", "10 food for 1 week", {"amount": 10}, 1)
            p = await svc.join_agreement(a.id, 2, True)
            assert p is not None and p.accepted is True
            assert await svc.join_agreement(a.id, 2, True) is None
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())
