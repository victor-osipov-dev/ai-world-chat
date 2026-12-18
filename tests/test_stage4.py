"""Stage 4 tests: travel between real regions, ledger-backed trade,
program world API sandbox and jcode external LLM provider."""
import asyncio
import os
import sys
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession

from app.models.models import (
    Base, Agent, Human, HumanJourney, WorldEvent, LedgerTransaction,
    ResourceDeposit,
)
from app.services.world_service import WorldService
from app.services.travel_service import TravelService, TravelError, haversine_km
from app.services.contract_service import ContractService, ContractError
from app.services.ledger_service import LedgerService
from app.services.agent_service import AgentService
from app.services.program_service import ProgramService
from app.services.llm_service import LLMService
from app.core.config import settings


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, split_controllers=True):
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
    humans = list((await s.execute(select(Human).order_by(Human.id))).scalars().all())
    if split_controllers:
        for idx, h in enumerate(humans):
            h.controller_agent_id = 1 if idx < 6 else 2
        await s.commit()
    return engine, s, ws, humans


def test_haversine_and_travel_estimate_are_realistic():
    d = haversine_km(5.35, 35.80, -1.0, 33.0)  # Omo Kibish -> Lake Victoria
    assert 650 < d < 900
    d_same = haversine_km(5.35, 35.80, 5.35, 35.80)
    assert d_same < 1e-6


def test_travel_progress_arrival_and_events(tmp_path):
    async def scenario():
        engine, s, ws, humans = await _setup(tmp_path, split_controllers=False)
        try:
            aya = humans[0]
            # Keep only one active human so 38 simulated days resolve quickly.
            for h in humans[1:]:
                h.alive = False
            await s.commit()
            # Provision the solo traveller for ~38 days from real deposits
            # (~4000 kcal/day + 2.5 L water/day) so this test checks travel
            # mechanics rather than starvation.
            ledger = LedgerService(s)
            for resource, amount in (("fish", 150.0), ("water", 120.0)):
                deposit = (await s.execute(
                    select(ResourceDeposit)
                    .where(ResourceDeposit.resource_type == resource).limit(1)
                )).scalar_one()
                source = await ledger.find_account("deposit", deposit.id, resource)
                target = await ledger.get_or_create_account("human", aya.id, resource)
                await ledger.transfer(source.id, target.id, amount, kind="extraction",
                                      description="Test journey provisions", sim_minute=0)
            await s.commit()
            travel = TravelService(s)
            lake = await travel.find_region("lake_victoria")
            assert lake is not None and lake.lat < 0
            start = await travel.start_journey(aya, lake, reason="test migration")
            await s.commit()
            assert 650 < start["distance_km"] < 900
            assert start["arrive_minute"] - start["depart_minute"] > 20 * 1440
            await s.refresh(aya)
            start_lat, start_lon = aya.lat, aya.lon

            # Three days in: still travelling towards Lake Victoria, position moved south.
            mid = await ws.advance_clock(3 * 1440)
            await s.refresh(aya)
            snap_mid = await ws.snapshot()
            aya_mid = next(h for h in snap_mid["humans"] if h["id"] == aya.id)
            assert aya_mid["journey"] is not None
            assert aya_mid["journey"]["status"] == "traveling"
            assert aya_mid["region_code"] == "omo_kibish"
            assert aya.lat < start_lat and aya.lon < start_lon
            assert aya.alive is True
            assert snap_mid["conservation"]["balanced"] is True

            # Advance past arrival (~26 days total): Aya arrives in Lake Victoria Basin.
            await ws.advance_clock(35 * 1440)
            await s.refresh(aya)
            assert aya.alive is True
            assert aya.region_id == lake.id
            assert abs(aya.lat - lake.lat) < 0.1
            assert abs(aya.lon - lake.lon) < 0.1
            journey = (await s.execute(
                select(HumanJourney).where(HumanJourney.human_id == aya.id)
                .order_by(HumanJourney.id.desc())
            )).scalars().first()
            assert journey.status == "arrived"
            events = list((await s.execute(
                select(WorldEvent).where(WorldEvent.event_type == "human_arrived")
            )).scalars().all())
            assert len(events) == 1
            assert events[0].human_id == aya.id and events[0].target_agent_id == 1
            assert (await LedgerService(s).audit())["balanced"] is True
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_agent_travel_and_trade_markers(tmp_path):
    async def scenario():
        engine, s, ws, humans = await _setup(tmp_path, split_controllers=True)
        try:
            svc = AgentService(s)
            agent1 = await svc.get_agent(1)
            mem: list[dict] = []
            orders = await svc._apply_travel_directives(
                agent1,
                [("Aya", "lake_victoria"), ("Mala", "lake_victoria"), ("Aya", "atlantis")],
                mem,
            )
            await s.commit()
            assert orders[0]["ok"] is True
            assert orders[1]["ok"] is False and "not under my control" in orders[1]["error"]
            assert orders[2]["ok"] is False
            journeys = list((await s.execute(select(HumanJourney))).scalars().all())
            assert len(journeys) == 1 and journeys[0].human_id == humans[0].id
            assert any(j["status"] == "traveling" for j in (await ws.snapshot())["journeys"])

            # Trade marker fully executed when one controller owns both parties.
            acts = await svc._apply_contract_actions(
                agent1, [], [], [], mem,
                trade_specs=["from=Aya; give=food; amount=1; to=Kato; receive=water; receive_amount=2; title=Marker trade"],
            )
            await s.commit()
            assert acts and acts[0]["ok"] is True and acts[0]["status"] == "completed"
            ledger = LedgerService(s)
            aya_food = await ledger.find_account("human", humans[0].id, "food")
            aya_water = await ledger.find_account("human", humans[0].id, "water")
            kato_food = await ledger.find_account("human", humans[1].id, "food")
            kato_water = await ledger.find_account("human", humans[1].id, "water")
            assert abs(aya_food.balance - 4.0) < 1e-6
            assert abs(aya_water.balance - 12.0) < 1e-6
            assert abs(kato_food.balance - 6.0) < 1e-6
            assert abs(kato_water.balance - 8.0) < 1e-6
            assert (await ledger.audit())["balanced"] is True
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_cross_controller_trade_sign_and_insufficient_balance(tmp_path):
    async def scenario():
        engine, s, ws, humans = await _setup(tmp_path, split_controllers=True)
        try:
            aya, mala = humans[0], humans[6]
            svc = ContractService(s)
            res = await svc.create_trade(
                1, aya.name, "food", 2.0, mala.name, "water", 4.0, "Food for water",
            )
            aid = res["agreement_id"]
            assert res["status"] == "proposed"
            assert res["terms"]["a_signed"] is True
            assert res["terms"]["b_signed"] is False
            ledger = LedgerService(s)
            aya_food = await ledger.find_account("human", aya.id, "food")
            mala_water = await ledger.find_account("human", mala.id, "water")
            assert abs(aya_food.balance - 5.0) < 1e-6
            assert abs(mala_water.balance - 10.0) < 1e-6

            signed = await svc.sign(aid, 2)
            assert signed["status"] == "completed"
            await s.refresh(aya_food)
            await s.refresh(mala_water)
            assert abs(aya_food.balance - 3.0) < 1e-6
            assert abs(mala_water.balance - 6.0) < 1e-6
            aya_water = await ledger.find_account("human", aya.id, "water")
            mala_food = await ledger.find_account("human", mala.id, "food")
            assert abs(aya_water.balance - 14.0) < 1e-6
            assert abs(mala_food.balance - 7.0) < 1e-6
            assert (await ledger.audit())["balanced"] is True

            # Insufficient balance is rejected before any agreement is created.
            try:
                await svc.create_trade(1, aya.name, "food", 100.0, mala.name, "water", 1.0)
                assert False, "insufficient trade must fail"
            except ContractError as e:
                assert "insufficient" in str(e).lower()
            agreements = await svc.list_agreements(50)
            assert len([a for a in agreements if (a.get("terms") or {}).get("kind") == "trade"]) == 1
            assert (await ledger.audit())["balanced"] is True
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_program_world_api_reads_and_executes_ledger_transfer(tmp_path):
    async def scenario():
        engine, s, ws, humans = await _setup(tmp_path, split_controllers=True)
        try:
            ps = ProgramService(s)
            code = (
                "import world_api\n"
                "print('time', world_api.time().get('label'))\n"
                "mine = world_api.my_humans()\n"
                "print('my humans', len(mine))\n"
                "world_api.transfer('Aya', 'Kato', 'food', 2, 'program share')\n"
            )
            prog = await ps.create_program(1, "FoodShare", "shares food inside group", code)
            res = await ps.run_program(prog.id, agent_id=1)
            assert res["status"] == "success"
            assert "my humans 6" in res["output"]
            assert "[world api] 1 action intent(s)" in res["output"]
            assert "OK transfer 2 food: Aya -> Kato" in res["output"]
            assert res["world_actions"][0]["ok"] is True

            ledger = LedgerService(s)
            aya_food = await ledger.find_account("human", humans[0].id, "food")
            kato_food = await ledger.find_account("human", humans[1].id, "food")
            assert abs(aya_food.balance - 3.0) < 1e-6
            assert abs(kato_food.balance - 7.0) < 1e-6
            txs = list((await s.execute(
                select(LedgerTransaction).where(LedgerTransaction.kind == "program_transfer")
            )).scalars().all())
            assert len(txs) == 1 and txs[0].program_id == prog.id
            assert (await ledger.audit())["balanced"] is True

            # Unauthorized sender (human of another controller) is rejected.
            bad = (
                "import world_api\n"
                "world_api.transfer('Mala', 'Aya', 'food', 5, 'steal')\n"
                "world_api.transfer('Aya', 'Kato', 'food', 999, 'too much')\n"
            )
            bad_prog = await ps.create_program(1, "BadTransfer", "test rejection", bad)
            res_bad = await ps.run_program(bad_prog.id, agent_id=1)
            assert res_bad["status"] == "success"
            assert all(not r["ok"] for r in res_bad["world_actions"])
            assert any("does not control sender" in r.get("error", "") for r in res_bad["world_actions"])
            assert any("insufficient" in r.get("error", "").lower() for r in res_bad["world_actions"])
            await s.refresh(aya_food)
            assert abs(aya_food.balance - 3.0) < 1e-6
            assert (await ledger.audit())["balanced"] is True

            # Without agent identity no action executes.
            res_anon = await ps.run_program(bad_prog.id, agent_id=None)
            assert all(not r["ok"] for r in res_anon["world_actions"])
            assert "no agent identity" in res_anon["world_actions"][0]["error"].lower()

            # Network / process escape imports are blocked by the runner guard.
            net_prog = await ps.create_program(1, "NetProbe", "test guard", "import socket\nprint('hi')")
            res_net = await ps.run_program(net_prog.id, agent_id=1)
            assert res_net["status"] == "guard"
            assert "Blocked" in res_net["error"]
            assert (await ledger.audit())["balanced"] is True
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_jcode_provider_invocation_and_fallback(tmp_path):
    async def scenario():
        script = tmp_path / "fake_jcode.py"
        script.write_text(
            "import sys\n"
            "prompt = sys.stdin.read()\n"
            "print('JCODE-RESPONSE:' + str(len(prompt)))\n",
            encoding="utf-8",
        )
        old = {
            "llm_provider": settings.llm_provider,
            "jcode_command": settings.jcode_command,
            "jcode_model": settings.jcode_model,
            "jcode_timeout": settings.jcode_timeout,
        }
        try:
            settings.llm_provider = "jcode"
            settings.jcode_command = f"{Path(sys.executable).as_posix()} {Path(script).as_posix()}"
            settings.jcode_model = "Iceman Contributor Free"
            settings.jcode_timeout = 20
            svc = LLMService()
            assert svc.provider_name() == "jcode"
            assert svc.jcode_available() is True
            assert svc.current_model_name() == "Iceman Contributor Free"
            text = await svc.generate_async("sys prompt", [{"role": "user", "content": "hello"}])
            assert text.startswith("JCODE-RESPONSE:")
            deltas = []
            streamed = await svc.generate_stream(
                "sys prompt", [{"role": "user", "content": "hi"}], on_delta=deltas.append
            )
            assert streamed.startswith("JCODE-RESPONSE:")
            assert deltas == [streamed]

            # Missing binary falls back to the local mock/model path without raising.
            settings.jcode_command = "definitely_missing_jcode_binary_xyz"
            assert svc.jcode_available() is False
            fallback = await svc.generate_async("sys", [{"role": "user", "content": "hello there"}])
            assert isinstance(fallback, str) and len(fallback) > 0
        finally:
            for k, v in old.items():
                setattr(settings, k, v)
    run(scenario())
