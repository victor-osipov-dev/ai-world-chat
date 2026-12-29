"""Stage 41 tests: read-only live progress dashboard for resumable runs."""
import asyncio
import importlib.util
import json
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import text

from app.progress_dashboard import create_progress_app
from app.services.progress_dashboard_service import ProgressDashboardService

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "run_resumable_simulation.py"
spec = importlib.util.spec_from_file_location("resumable_sim_dashboard", SCRIPT)
resumable = importlib.util.module_from_spec(spec)
spec.loader.exec_module(resumable)


def run(coro):
    return asyncio.run(coro)


def _write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _make_run(tmp_path: Path) -> Path:
    run_dir = tmp_path / "stage41-run"

    async def scenario():
        state = await resumable.init_run(
            run_dir, humans_per_controller=2, agent_count=2, seed=11
        )
        _write_json(run_dir / "decade_plan.json", {
            "run_id": "stage41-run",
            "start_minute": state["world_minute"],
            "target_minute": state["world_minute"] + 3650 * 1440,
            "days": 3650,
            "chunk_days": 5,
            "wake_every_days": 90,
            "last_wake_minute": state["world_minute"],
            "created_at": "2026-12-29T05:00:00+00:00",
            "updated_at": "2026-12-29T05:00:00+00:00",
        })
        await resumable.advance_run(run_dir, days=1, chunk_days=1)
        return state

    state = run(scenario())
    log = (
        "[2026-12-29T05:00:00+00:00] START run=stage41-run days=3650 "
        f"start_minute={state['world_minute']} target_minute={state['world_minute'] + 3650 * 1440} "
        "chunk_days=5 wake_every_days=90\n"
        "[2026-12-29T05:00:01+00:00] ADVANCE 5d from minute "
        f"{state['world_minute'] + 1440} (remaining 3649d)\n"
    )
    (run_dir / "decade_run.log").write_text(log, encoding="utf-8")
    with (run_dir / "wake_results.jsonl").open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "turn": 1, "status": "ok", "at": "2026-12-29T05:00:02+00:00",
            "model": "test-model", "provider": "opencode",
            "agent_id": 1, "agent_name": "Amina Koroma",
            "latency_seconds": 4.2, "events_acknowledged": 10,
            "groups_shown": 2, "pending_before": 12, "pending_after": 2,
            "action": {"type": "message", "content": "Watching the stores."},
        }, ensure_ascii=False) + "\n")
        fh.write(json.dumps({
            "turn": 2, "status": "failed", "at": "2026-12-29T05:00:09+00:00",
            "model": "test-model", "provider": "opencode",
            "agent_id": 2, "agent_name": "Bekele Tadesse",
            "latency_seconds": 6.5, "events_acknowledged": 0,
            "groups_shown": 2, "pending_before": 2, "pending_after": 2,
            "action": None, "error": "RuntimeError: provider timeout",
        }, ensure_ascii=False) + "\n")
    # Add one real chat message to verify the live DB feed.
    con = sqlite3.connect(str(run_dir / "world.db"), timeout=10)
    con.execute(
        "INSERT INTO messages (sender_id, content, message_type, created_at) "
        "VALUES (?, ?, ?, ?)",
        (1, "The river is steady today.", "chat", "2026-12-29 05:01:00.000000"),
    )
    con.commit()
    con.close()
    return run_dir


def test_progress_service_reads_plan_logs_db_and_wakes(tmp_path):
    run_dir = _make_run(tmp_path)
    service = ProgressDashboardService(run_dir, db_ttl_seconds=0)
    snap = run(service.snapshot())

    assert snap["run"]["run_id"] == "stage41-run"
    assert snap["progress"]["total_days"] == 3650
    assert snap["progress"]["total_years"] == 10
    assert snap["progress"]["fraction"] > 0
    assert snap["progress"]["remaining_days"] > 3600
    assert snap["progress"]["percent"] == round(snap["progress"]["fraction"] * 100, 2)
    assert snap["progress"]["eta_seconds"] is None  # no completed chunks yet
    assert snap["phase"]["status"] == "advancing"
    assert snap["phase"]["label"] == "Идёт расчёт мира"
    assert snap["phase"]["info"]["chunk_days"] == 5
    assert snap["phase"]["elapsed_s"] >= 0

    # DB panels are read live in read-only mode.
    db = snap["db"]
    assert db["available"] is True
    assert db["error"] is None
    assert db["population"]["alive"] == 4
    assert db["population"]["total"] == 4
    assert len(db["agents"]) == 2
    assert {a["name"] for a in db["agents"]} == {"Amina Koroma", "Bekele Tadesse"}
    for agent in db["agents"]:
        kinds = {g["kind"] for g in agent["goals"]}
        assert kinds == {"survival", "realism"}
    assert db["messages"][0]["sender_name"] == "Amina Koroma"
    assert "river is steady" in db["messages"][0]["content"]
    assert db["messages"][0]["created_at"].endswith("Z")
    assert db["markets"]
    assert db["ledger_recent"]
    assert db["world_events"]["processed"] + db["world_events"]["pending"] >= 1

    assert snap["metrics"]["balanced"] is True
    assert snap["metrics"]["alive"] == 4
    assert snap["history"]
    assert snap["history"][-1]["run_year"] > 0
    assert snap["wake_results"]["total"] == 2
    assert snap["wake_results"]["failed"] == 1
    assert snap["wake_results"]["recent"][0]["turn"] == 2
    assert snap["wake_results"]["recent"][0]["status"] == "failed"
    assert snap["wake_results"]["recent"][1]["content"] == "Watching the stores."
    assert snap["log"][-1]["message"].startswith("ADVANCE 5d")

    # Completed log entries provide speed and ETA estimates, and a wake phase
    # switches the phase badge without hiding the last state.
    with (run_dir / "decade_run.log").open("a", encoding="utf-8") as fh:
        fh.write(
            "[2026-12-29T05:01:00+00:00] ADVANCED to minute "
            f"{snap['progress']['start_minute'] + 4 * 1440} (day 4, 1d elapsed) in 18.0s\n"
            "[2026-12-29T05:01:01+00:00] WAKES process pending queue with real LLM controllers\n"
        )
    snap2 = run(ProgressDashboardService(run_dir, db_ttl_seconds=0).snapshot())
    assert snap2["phase"]["status"] == "wakes"
    assert snap2["phase"]["label"] == "Пробуждение ИИ-агентов"
    assert snap2["progress"]["avg_advance_s_per_day"] == 3.6
    assert snap2["progress"]["eta_seconds"] is not None
    assert snap2["progress"]["eta_seconds"] > 0

    with (run_dir / "decade_run.log").open("a", encoding="utf-8") as fh:
        fh.write(
            "[2026-12-29T05:01:10+00:00] WAKES done provider=opencode "
            "model=test-model turns=2 acked=8 pending 12->4 failed_turns=0 in 9.0s\n"
            "[2026-12-29T05:01:11+00:00] DONE all simulated days completed\n"
        )
    snap3 = run(ProgressDashboardService(run_dir, db_ttl_seconds=0).snapshot())
    assert snap3["phase"]["status"] == "done"
    assert snap3["phase"]["label"] == "Прогон завершён"
    assert snap3["progress"]["avg_wake_s"] == 9.0


def test_progress_dashboard_http_and_missing_run_graceful(tmp_path):
    run_dir = _make_run(tmp_path)
    app = create_progress_app(run_dir, db_ttl_seconds=0)
    client = TestClient(app)

    index = client.get("/")
    assert index.status_code == 200
    assert "AI World" in index.text
    assert "/api/progress" in index.text
    assert "chart-population" in index.text
    assert "toggle-live" in index.text
    assert index.headers.get("cache-control") == "no-store"

    response = client.get("/api/progress")
    assert response.status_code == 200
    assert response.headers.get("cache-control") == "no-store"
    payload = response.json()
    assert payload["run"]["run_id"] == "stage41-run"
    assert payload["db"]["available"] is True
    assert payload["progress"]["total_years"] == 10

    health = client.get("/healthz")
    assert health.status_code == 200
    assert health.json()["ok"] is True
    assert health.json()["template_exists"] is True

    # A missing run directory still renders the page and returns a valid
    # snapshot with "DB unavailable" instead of crashing the server.
    missing_app = create_progress_app(tmp_path / "does-not-exist", db_ttl_seconds=0)
    missing_client = TestClient(missing_app)
    assert missing_client.get("/").status_code == 200
    missing = missing_client.get("/api/progress")
    assert missing.status_code == 200
    missing_payload = missing.json()
    assert missing_payload["db"]["available"] is False
    assert missing_payload["progress"]["fraction"] is None
    assert missing_payload["phase"]["status"] == "unknown"


def test_resumable_engine_uses_wal_for_concurrent_readers(tmp_path):
    run_dir = tmp_path / "wal-run"

    async def scenario():
        await resumable.init_run(run_dir, humans_per_controller=2, agent_count=1, seed=5)
        engine = resumable._engine(run_dir)
        try:
            async with engine.connect() as conn:
                mode = (await conn.execute(text("PRAGMA journal_mode"))).scalar()
                old_tick = (await conn.execute(
                    text("SELECT tick_count FROM simulation_state LIMIT 1")
                )).scalar()
            assert str(mode).lower() == "wal"

            # Hold an uncommitted write transaction, then read through a
            # read-only connection: WAL readers must see the old snapshot
            # immediately instead of getting "database is locked".
            async with engine.connect() as writer:
                tx = await writer.begin()
                await writer.execute(text(
                    "UPDATE simulation_state SET tick_count = COALESCE(tick_count, 0) + 1"
                ))
                con = sqlite3.connect(
                    f"file:{(run_dir / 'world.db').as_posix()}?mode=ro",
                    uri=True, timeout=0.5,
                )
                try:
                    seen = con.execute(
                        "SELECT tick_count FROM simulation_state LIMIT 1"
                    ).fetchone()[0]
                finally:
                    con.close()
                await tx.rollback()
            assert seen == old_tick
        finally:
            await engine.dispose()

    run(scenario())
