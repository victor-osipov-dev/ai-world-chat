"""Stage 45 tests: multi-step same-turn feedback loop, longer memory and a
persistent working scratchpad."""
import asyncio
import os
import re

from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncSession, async_sessionmaker, create_async_engine,
)

from app.models.models import (
    Agent, Base, LedgerTransaction, Message, ProductionGoal,
)
from app.services.agent_service import AgentService
from app.services.ledger_service import LedgerService
from app.services.llm_service import llm_service
from app.services.production_service import ProductionService
from app.services.world_service import WorldService


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="stage45.db"):
    db = os.path.join(tmp_path, name)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    s = Session()
    s.add(Agent(id=1, name="Controller One", topic="Anthropology",
                knowledge="k", memory=[]))
    s.add(Agent(id=2, name="Controller Two", topic="Engineering",
                knowledge="k", memory=[]))
    await s.commit()
    await WorldService(s).seed_world()
    return engine, s


def test_multi_step_feedback_fixes_and_runs_program_in_one_wake(tmp_path):
    async def scenario():
        engine, s = await _setup(tmp_path, "multistep.db")
        try:
            agent = await s.get(Agent, 1)
            svc = AgentService(s)
            calls = []

            async def fake_stream(system_prompt=None, messages=None,
                                  max_tokens=None, on_delta=None):
                ctx = (system_prompt or "") + "\n" + "\n".join(
                    str(m.get("content") or "") for m in (messages or [])
                )
                feedback = ctx.split("RUNTIME FEEDBACK")[-1]
                if "You ran program '" in ctx:
                    calls.append("final_report")
                    return "Fixed and ran FeedFix; the ledger transfer succeeded."
                if "FAILED when run" in feedback:
                    pid = int(re.search(r"Program id: (\d+)", feedback).group(1))
                    calls.append("edit")
                    return (
                        "The smoke test failed; correcting it now.\n"
                        f"[[EDIT_PROGRAM: {pid}]]\n"
                        "Name: FeedFix\n"
                        "Purpose: fix the undefined variable and transfer 1 food\n"
                        "Code:\n"
                        "import world_api\n"
                        "print('fixed feed')\n"
                        "mine = world_api.my_humans()\n"
                        "world_api.transfer(mine[0]['name'], mine[1]['name'], "
                        "'food', 1.0, 'fixed share')\n"
                        "[END]"
                    )
                if "ran successfully" in feedback and "Program id:" in feedback:
                    pid = int(re.search(r"Program id: (\d+)", feedback).group(1))
                    calls.append("run")
                    return f"[[RUN_PROGRAM: {pid}]]"
                calls.append("create")
                return (
                    "Creating a first version to test.\n"
                    "[[CREATE_PROGRAM]]\n"
                    "Name: FeedFix\n"
                    "Purpose: transfer 1 food from Aya to Kato\n"
                    "Code:\n"
                    "import world_api\n"
                    "print('broken smoke')\n"
                    "print(undefined_name)\n"
                    "[END]"
                )

            original_stream = llm_service.generate_stream
            llm_service.generate_stream = fake_stream
            try:
                action = await svc.think_and_respond(agent)
            finally:
                llm_service.generate_stream = original_stream

            assert calls[:4] == ["create", "edit", "run", "final_report"]
            assert action["steps_used"] >= 3
            assert action["type"] == "message"
            assert "ledger transfer succeeded" in (action.get("content") or "")

            # The program was fixed and really executed within the same wake.
            txs = list((await s.execute(
                select(LedgerTransaction).where(
                    LedgerTransaction.kind == "program_transfer"
                )
            )).scalars().all())
            assert len(txs) == 1
            assert "fixed share" in (txs[0].description or "")
            assert "->" in (txs[0].description or "")

            # Intermediate draft text is private; only the final chat message is posted.
            chat_msgs = list((await s.execute(
                select(Message).where(
                    Message.sender_id == 1,
                    Message.message_type == "chat",
                )
            )).scalars().all())
            assert len(chat_msgs) == 1
            assert "ledger transfer succeeded" in chat_msgs[0].content
            assert "Creating a first version" not in chat_msgs[0].content
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())


def test_production_plan_and_execute_chain_in_one_wake(tmp_path):
    async def scenario():
        engine, s = await _setup(tmp_path, "prodchain.db")
        try:
            agent = await s.get(Agent, 2)
            svc = AgentService(s)
            calls = []

            async def fake_stream(system_prompt=None, messages=None,
                                  max_tokens=None, on_delta=None):
                ctx = (system_prompt or "") + "\n" + "\n".join(
                    str(m.get("content") or "") for m in (messages or [])
                )
                if "production_execution_actions" in ctx:
                    calls.append("final")
                    return "The cordage trial is complete and verified."
                m = re.search(r'"goal_id":\s*(\d+)', ctx)
                if m and "production_actions" in ctx:
                    calls.append("execute")
                    return f"[[EXECUTE_PRODUCTION: {m.group(1)}]]"
                calls.append("plan")
                return (
                    "Testing cordage production.\n"
                    "[[PRODUCE: fiber cordage trial | output=cordage; quantity=10; "
                    "unit=m; requirements=plant_fiber=5; "
                    "verify=length_measured,strength_checked]]"
                )

            original_stream = llm_service.generate_stream
            llm_service.generate_stream = fake_stream
            try:
                action = await svc.think_and_respond(agent)
            finally:
                llm_service.generate_stream = original_stream

            assert calls == ["plan", "execute", "final"]
            assert action["steps_used"] == 3
            assert action["type"] == "message"
            assert "verified" in (action.get("content") or "")
            execs = action.get("production_execution_actions") or []
            assert execs and execs[0]["status"] == "verified"
            goal = (await s.execute(select(ProductionGoal))).scalars().one()
            assert goal.status == "verified"
            assert goal.result.get("verification_passed") is True
            assert goal.result.get("produced_quantity") == 10.0
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())


def test_scratchpad_marker_persists_across_turns_and_stays_private(tmp_path):
    async def scenario():
        engine, s = await _setup(tmp_path, "scratch.db")
        try:
            agent = await s.get(Agent, 1)
            svc = AgentService(s)
            responses = [
                "Planning the trial.\n"
                "[[SCRATCHPAD: Goal: test cordage. Next: gather 0.6 kg plant_fiber. ID=7]]",
                "I saved the plan in my scratchpad.",
            ]
            idx = {"i": 0}

            async def fake_stream(**kwargs):
                out = responses[min(idx["i"], len(responses) - 1)]
                idx["i"] += 1
                return out

            original_stream = llm_service.generate_stream
            llm_service.generate_stream = fake_stream
            try:
                action = await svc.think_and_respond(agent)
            finally:
                llm_service.generate_stream = original_stream
            assert idx["i"] == 2
            assert action["steps_used"] == 2
            assert "plant_fiber" in svc._get_scratchpad(agent)
            prompt = (await svc.build_context(agent, []))[0]["content"]
            assert "YOUR WORKING SCRATCHPAD" in prompt
            assert "Goal: test cordage" in prompt
            chat_msgs = list((await s.execute(
                select(Message).where(
                    Message.sender_id == 1,
                    Message.message_type == "chat",
                )
            )).scalars().all())
            assert len(chat_msgs) == 1
            assert "saved the plan" in chat_msgs[0].content
            assert "SCRATCHPAD" not in chat_msgs[0].content

            # Append and clear operations work directly too.
            svc._apply_scratchpad(agent, [("APPEND", "Check fiber first.")], [])
            assert "Check fiber first." in svc._get_scratchpad(agent)
            svc._apply_scratchpad(agent, [("CLEAR", "")], [])
            assert svc._get_scratchpad(agent) == ""
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())


def test_memory_keeps_more_entries_and_preserves_strategy_and_scratchpad(tmp_path):
    async def scenario():
        engine, s = await _setup(tmp_path, "memory.db")
        try:
            agent = await s.get(Agent, 1)
            svc = AgentService(s)
            svc._apply_scratchpad(agent, [("SET", "durable scratch note")], [])
            entries = [{
                "type": "strategy", "content": "Keep Omo base and buffer 10kg",
                "created_at": "2026-01-01T00:00:00",
            }]
            for i in range(140):
                entries.append({
                    "type": "note", "content": f"memory-entry-{i:03d}",
                    "created_at": f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}",
                })
            await svc._append_memory(agent, entries)
            memory = agent.memory or []
            notes = [m for m in memory if isinstance(m, dict) and m.get("type") == "note"]
            assert len(notes) > 30  # much longer than the old 30-item window
            assert notes[-1]["content"] == "memory-entry-139"
            assert notes[0]["content"] == "memory-entry-020"  # 120 ordinary entries kept
            assert svc._get_scratchpad(agent) == "durable scratch note"
            assert any(
                isinstance(m, dict) and m.get("type") == "strategy"
                for m in memory
            )
            formatted = svc._format_memory(memory)
            assert "memory-entry-139" in formatted
            assert "memory-entry-129" in formatted
            assert "memory-entry-100" not in formatted  # prompt shows recent window
            prompt = (await svc.build_context(agent, []))[0]["content"]
            assert "YOUR WORKING SCRATCHPAD" in prompt
            assert "durable scratch note" in prompt
            assert "Keep Omo base and buffer 10kg" in prompt
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())
