"""Stage 39 tests: AI controller processing of pending human_wake events in a
persistent resumable run, with bounded batches and explicit acknowledgement."""
import asyncio
import importlib.util
import json
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "run_resumable_simulation.py"
spec = importlib.util.spec_from_file_location("resumable_sim39", SCRIPT)
resumable = importlib.util.module_from_spec(spec)
spec.loader.exec_module(resumable)


def test_process_wakes_batches_and_acknowledges(tmp_path, monkeypatch):
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
    from app.models.models import Human, WorldEvent
    from app.services.agent_service import AgentService
    from app.services.llm_service import llm_service

    # The fake controller replaces the LLM; avoid requiring provider settings.
    monkeypatch.setattr(llm_service, "provider_name", lambda: "test")
    run_dir = tmp_path / "wake-run"

    async def scenario():
        state = await resumable.init_run(
            run_dir, humans_per_controller=3, agent_count=1, seed=11
        )
        start_minute = state["world_minute"]
        engine = resumable._engine(run_dir)
        Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with Session() as session:
            humans = list((await session.execute(
                select(Human).order_by(Human.id)
            )).scalars().all())
            assert len(humans) == 3
            for human in humans:
                session.add(WorldEvent(
                    event_type="human_wake",
                    sim_minute=start_minute,
                    target_agent_id=1,
                    human_id=human.id,
                    payload={
                        "human_name": human.name,
                        "reason": "scheduled_checkpoint",
                        "hunger": 0.0,
                        "health": 100.0,
                    },
                    wake_controller=True,
                    processed=False,
                ))
            await session.commit()
        await engine.dispose()

        calls = []

        async def fake_think(self, agent):
            calls.append(agent.id)
            return {
                "type": "message",
                "content": "All humans stable.",
                "focus_actions": [{"kind": "survival", "focus": "keep fed"}],
            }

        original = AgentService.think_and_respond
        AgentService.think_and_respond = fake_think
        try:
            # 3 groups with batch size 2 must take 2 turns and acknowledge
            # only the events shown in each turn.
            result = await resumable.process_wakes(
                run_dir, max_turns=5, batch_groups=2
            )
        finally:
            AgentService.think_and_respond = original

        assert result["turns"] == 2
        assert calls == [1, 1]
        assert result["events_acknowledged"] == 3
        assert result["pending_before"] == 3
        assert result["pending_after"] == 0
        assert [row["turn"] for row in result["results"]] == [1, 2]

        engine = resumable._engine(run_dir)
        Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with Session() as session:
            events = list((await session.execute(select(WorldEvent))).scalars().all())
            assert len(events) == 3
            assert all(ev.processed for ev in events)
        await engine.dispose()

        saved = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
        assert saved["world_minute"] == start_minute
        assert saved["wake_turns"] == 2
        assert saved["wakes_processed"] == 3
        lines = (run_dir / "wake_results.jsonl").read_text(
            encoding="utf-8"
        ).strip().splitlines()
        assert len(lines) == 2
        first = json.loads(lines[0])
        assert first["agent_name"] == "Resumable Controller 1"
        assert first["events_acknowledged"] == 2
        assert first["pending_after"] == 1
        assert first["action"]["type"] == "message"
        report = (run_dir / "report.md").read_text(encoding="utf-8")
        assert "AI wake processing" in report
        assert "2" in report

        # A later invocation must continue turn numbering and counters.
        engine = resumable._engine(run_dir)
        Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with Session() as session:
            human = (await session.execute(
                select(Human).order_by(Human.id)
            )).scalars().first()
            session.add(WorldEvent(
                event_type="human_wake",
                sim_minute=start_minute,
                target_agent_id=1,
                human_id=human.id,
                payload={"human_name": human.name, "reason": "scheduled_checkpoint"},
                wake_controller=True,
                processed=False,
            ))
            await session.commit()
        await engine.dispose()

        AgentService.think_and_respond = fake_think
        try:
            second = await resumable.process_wakes(
                run_dir, max_turns=1, batch_groups=2
            )
        finally:
            AgentService.think_and_respond = original

        assert second["turns"] == 1
        assert second["events_acknowledged"] == 1
        assert second["results"][0]["turn"] == 3
        saved = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
        assert saved["wake_turns"] == 3
        assert saved["wakes_processed"] == 4
        lines = (run_dir / "wake_results.jsonl").read_text(
            encoding="utf-8"
        ).strip().splitlines()
        assert len(lines) == 3
        assert json.loads(lines[2])["turn"] == 3

    asyncio.run(scenario())


def test_process_wakes_keeps_events_pending_on_failure(tmp_path, monkeypatch):
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
    from app.models.models import Human, WorldEvent
    from app.services.agent_service import AgentService
    from app.services.llm_service import llm_service

    monkeypatch.setattr(llm_service, "provider_name", lambda: "test")
    run_dir = tmp_path / "wake-failure-run"
    calls = []

    async def scenario():
        state = await resumable.init_run(
            run_dir, humans_per_controller=2, agent_count=1, seed=5
        )
        minute = state["world_minute"]
        engine = resumable._engine(run_dir)
        Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with Session() as session:
            human = (await session.execute(select(Human))).scalars().first()
            session.add(WorldEvent(
                event_type="human_wake",
                sim_minute=minute,
                target_agent_id=1,
                human_id=human.id,
                payload={"human_name": human.name, "reason": "scheduled_checkpoint"},
                wake_controller=True,
                processed=False,
            ))
            await session.commit()
        await engine.dispose()

        async def failing_think(self, agent):
            calls.append(agent.id)
            raise RuntimeError("provider unavailable")

        async def no_sleep(delay):
            return None

        original = AgentService.think_and_respond
        AgentService.think_and_respond = failing_think
        monkeypatch.setattr(resumable.asyncio, "sleep", no_sleep)
        try:
            result = await resumable.process_wakes(
                run_dir, max_turns=2, batch_groups=2
            )
        finally:
            AgentService.think_and_respond = original

        assert result["turns"] == 0
        assert result["events_acknowledged"] == 0
        assert result["pending_before"] == 1
        assert result["pending_after"] == 1
        assert calls == [1, 1, 1, 1]

        engine = resumable._engine(run_dir)
        Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with Session() as session:
            event = (await session.execute(select(WorldEvent))).scalars().one()
            assert event.processed is False
        await engine.dispose()

        saved = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
        assert not saved.get("wake_turns")
        lines = (run_dir / "wake_results.jsonl").read_text(
            encoding="utf-8"
        ).strip().splitlines()
        assert len(lines) == 1
        entry = json.loads(lines[0])
        assert entry["status"] == "failed"
        assert len(entry["attempt_errors"]) == 4
        assert "provider unavailable" in entry["error"]

    asyncio.run(scenario())
