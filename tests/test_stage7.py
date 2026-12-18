"""Stage 7 tests: program version diffs and lightweight schema migrations."""
import asyncio
import os

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession

from app.models.models import Base, Agent
from app.services.program_service import ProgramService
from app.core.migrator import (
    MIGRATIONS,
    run_migrations,
    migration_status,
    has_column,
    add_column_if_missing,
)


def run(coro):
    return asyncio.run(coro)


async def _program_setup(tmp_path, name="programs.db"):
    db = os.path.join(tmp_path, name)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    s = Session()
    s.add(Agent(id=1, name="Editor", topic="Code", knowledge="k", memory=[]))
    await s.commit()
    return engine, s


def test_diff_versions_initial_update_noop_and_rollback(tmp_path):
    async def scenario():
        engine, s = await _program_setup(tmp_path)
        try:
            ps = ProgramService(s)
            v1_code = "x = 1\nprint(x)"
            program = await ps.create_program(1, "Counter", "count", v1_code)
            pid = program.id

            # Initial version: compared against an empty file.
            d_init = await ps.diff_versions(pid)
            assert d_init["from_version"] is None and d_init["to_version"] == 1
            assert d_init["from"] is None and d_init["to"]["version"] == 1
            assert d_init["code_changed"] is True and d_init["changed"] is True
            assert d_init["stats"] == {"added": 2, "removed": 0}
            assert "+x = 1" in d_init["diff"]
            assert d_init["diff"].splitlines()[0].startswith("--- /dev/null")
            assert "Initial version v1" in d_init["summary"]
            assert d_init["to_sha256"] == d_init["to"]["sha256"]

            # v2 changes code and purpose.
            v2_code = "x = 2\nprint(x * 2)\ny = x + 1\n"
            updated = await ps.update_program(pid, 1, v2_code, purpose="count doubled")
            assert updated.version == 2
            d12 = await ps.diff_versions(pid)
            assert d12["from_version"] == 1 and d12["to_version"] == 2
            assert d12["code_changed"] is True and d12["purpose_changed"] is True
            assert d12["name_changed"] is False and d12["changed"] is True
            assert d12["stats"]["added"] >= 2 and d12["stats"]["removed"] >= 1
            assert "-x = 1" in d12["diff"] and "+y = x + 1" in d12["diff"]
            assert "--- v1" in d12["diff"] and "+++ v2" in d12["diff"]
            assert "v1 -> v2" in d12["summary"]
            assert d12["from_sha256"] == d_init["to_sha256"]
            assert d12["to_sha256"] != d12["from_sha256"]

            # Explicit range matches the default predecessor diff.
            explicit = await ps.diff_versions(pid, 1, 2)
            assert explicit == d12

            # v3 changes only metadata: code diff is empty, change still flagged.
            v3 = await ps.update_program(
                pid, 1, v2_code, purpose="count doubled (documented)"
            )
            assert v3.version == 3
            d23 = await ps.diff_versions(pid)
            assert d23["from_version"] == 2 and d23["to_version"] == 3
            assert d23["code_changed"] is False
            assert d23["purpose_changed"] is True and d23["name_changed"] is False
            assert d23["changed"] is True
            assert d23["stats"] == {"added": 0, "removed": 0}
            assert d23["diff"] == ""
            assert "code unchanged" in d23["summary"]
            assert "purpose changed" in d23["summary"]

            # to_version without from_version compares that version to its predecessor.
            d_to2 = await ps.diff_versions(pid, to_version=2)
            assert d_to2["from_version"] == 1 and d_to2["to_version"] == 2
            assert d_to2["diff"] == d12["diff"]

            # Rollback restores v1 as a new v4 (history intact).
            rolled = await ps.rollback_program(pid, 1, 1)
            assert rolled.version == 4 and rolled.code == v1_code
            versions = await ps.list_versions(pid)
            assert [v["version"] for v in versions] == [1, 2, 3, 4]
            assert versions[-1]["change_note"] == "rollback to v1"
            assert versions[-1]["sha256"] == versions[0]["sha256"]
            d34 = await ps.diff_versions(pid)
            assert d34["from_version"] == 3 and d34["to_version"] == 4
            assert d34["code_changed"] is True
            assert "-x = 2" in d34["diff"] and "+x = 1" in d34["diff"]

            # Arbitrary non-adjacent reverse comparison (latest -> v2).
            d42 = await ps.diff_versions(pid, 4, 2)
            assert d42["from_version"] == 4 and d42["to_version"] == 2
            assert d42["code_changed"] is True
            assert "-x = 1" in d42["diff"] and "+x = 2" in d42["diff"]

            # Missing program or version returns None.
            assert await ps.diff_versions(pid, 1, 99) is None
            assert await ps.diff_versions(pid, 99) is None
            assert await ps.diff_versions(pid, 99, 1) is None
            assert await ps.diff_versions(999999) is None
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_migrations_apply_once_and_create_indexes(tmp_path):
    async def scenario():
        db = os.path.join(tmp_path, "migrate.db")
        engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)

            before = await migration_status(engine)
            assert before["current"] == 0
            assert before["latest"] == MIGRATIONS[-1].version
            assert before["applied"] == []
            assert before["pending"] == [
                {"version": m.version, "name": m.name} for m in MIGRATIONS
            ]

            first = await run_migrations(engine)
            assert first["applied"] == [m.version for m in MIGRATIONS]
            assert first["skipped"] == []
            assert first["current"] == MIGRATIONS[-1].version

            # Every managed index exists after migration.
            expected_indexes = {
                "ix_ledger_transactions_kind",
                "ix_world_events_pending_time",
                "ix_world_events_target_pending",
                "ix_human_journeys_status_human",
                "ix_program_versions_program_version",
            }
            async with engine.connect() as conn:
                rows = (await conn.execute(text(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                ))).scalars().all()
                indexes = set(rows)
                count = (await conn.execute(text(
                    "SELECT COUNT(*) FROM schema_migrations"
                ))).scalar_one()
                recorded = (await conn.execute(text(
                    "SELECT version, name FROM schema_migrations ORDER BY version"
                ))).all()
            assert expected_indexes <= indexes
            assert count == len(MIGRATIONS)
            assert [(int(r[0]), str(r[1])) for r in recorded] == [
                (m.version, m.name) for m in MIGRATIONS
            ]

            # Re-running is a no-op.
            second = await run_migrations(engine)
            assert second["applied"] == []
            assert second["skipped"] == [m.version for m in MIGRATIONS]

            after = await migration_status(engine)
            assert after["current"] == MIGRATIONS[-1].version
            assert after["pending"] == []
            assert len(after["applied"]) == len(MIGRATIONS)
            assert all(row["applied_at"] for row in after["applied"])
        finally:
            await engine.dispose()
    run(scenario())


def test_add_column_if_missing_is_idempotent(tmp_path):
    async def scenario():
        db = os.path.join(tmp_path, "columns.db")
        engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
        try:
            async with engine.begin() as conn:
                await conn.execute(text(
                    "CREATE TABLE sample (id INTEGER PRIMARY KEY, name TEXT)"
                ))
                assert await has_column(conn, "sample", "note") is False
                assert await add_column_if_missing(
                    conn, "sample", "note", "VARCHAR(40) DEFAULT ''"
                ) is True
                assert await add_column_if_missing(
                    conn, "sample", "note", "VARCHAR(40) DEFAULT ''"
                ) is False
                assert await has_column(conn, "sample", "note") is True
                await conn.execute(text("INSERT INTO sample (name) VALUES ('a')"))
                value = (await conn.execute(text(
                    "SELECT note FROM sample WHERE name = 'a'"
                ))).scalar_one()
                assert value == ""
        finally:
            await engine.dispose()
    run(scenario())
