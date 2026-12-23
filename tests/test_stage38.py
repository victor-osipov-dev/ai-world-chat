"""Stage 38 tests: resumable long-running simulation with a persistent run
directory (world DB, state file, append-only event journal and report)."""
import asyncio
import importlib.util
import json
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "run_resumable_simulation.py"
spec = importlib.util.spec_from_file_location("resumable_sim", SCRIPT)
resumable = importlib.util.module_from_spec(spec)
spec.loader.exec_module(resumable)


def run(coro):
    return asyncio.run(coro)


def test_resumable_run_persists_and_continues(tmp_path):
    run_dir = tmp_path / "long-run"

    async def scenario():
        state = await resumable.init_run(
            run_dir, humans_per_controller=2, agent_count=1, seed=7
        )
        assert state["world_minute"] >= 0
        assert state["chunk_count"] == 0
        assert state["config"]["total_humans"] == 2
        assert (run_dir / "world.db").exists()
        assert (run_dir / "state.json").exists()
        start = state["world_minute"]

        # Re-initializing an existing run must never silently reseed it.
        try:
            await resumable.init_run(run_dir, humans_per_controller=2)
            assert False, "re-init must fail"
        except RuntimeError as exc:
            assert "already exists" in str(exc)

        first = await resumable.advance_run(run_dir, days=1, chunk_days=1)
        assert first["world_minute"] == start + 1440
        assert first["chunk_count"] == 1
        assert first["history"][-1]["alive"] == 2
        assert first["history"][-1]["balanced"] is True

        # A stale/active lock blocks a second writer unless forced.
        lock = run_dir / "world.lock"
        lock.write_text("{}", encoding="utf-8")
        try:
            await resumable.advance_run(run_dir, days=1)
            assert False, "locked run must refuse"
        except RuntimeError as exc:
            assert "another process" in str(exc)
        lock.unlink()

        # Resume from the saved minute: the second chunk starts at day 1.
        second = await resumable.advance_run(run_dir, days=1, chunk_days=1)
        assert second["world_minute"] == start + 2880
        assert second["chunk_count"] == 2
        assert second["history"][-1]["world_minute_before"] == start + 1440
        assert second["history"][-1]["alive"] == 2
        return second

    state = run(scenario())
    saved = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
    assert saved["world_minute"] == state["world_minute"]
    assert saved["chunk_count"] == 2
    lines = (run_dir / "events.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["chunk"] == 1
    assert json.loads(lines[1])["chunk"] == 2
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "long-run" in report
    assert "current world minute" in report
    status = resumable.read_status(run_dir)
    assert status["event_lines"] == 2
    assert status["db_bytes"] > 0
    assert state["chunk_count"] == 2
