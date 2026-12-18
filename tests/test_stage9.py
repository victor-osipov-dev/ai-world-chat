"""Stage 9 tests: program version signatures and complex schema migrations."""
import asyncio
import os

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession

from app.core.migrator import (
    drop_column_if_exists, has_column, rebuild_table, rename_column_if_exists,
    table_columns,
)
from app.models.models import Agent, Base, ProgramVersion, ProgramVersionSignature
from app.services.program_service import ProgramService


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="signatures.db"):
    db = os.path.join(tmp_path, name)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    s = Session()
    s.add(Agent(id=1, name="Controller One", topic="Anthropology", knowledge="k", memory=[]))
    s.add(Agent(id=2, name="Controller Two", topic="Economics", knowledge="k", memory=[]))
    await s.commit()
    return engine, s


def test_version_signatures_bind_agent_to_exact_snapshot(tmp_path):
    async def scenario():
        engine, s = await _setup(tmp_path)
        try:
            ps = ProgramService(s)
            program = await ps.create_program(1, "Audit", "Check stocks", "x = 1\n")
            pid = program.id
            await ps.update_program(pid, 1, "x = 2\n")

            sig = await ps.sign_version(pid, 1, 1, note="reviewed v1")
            assert sig["program_id"] == pid and sig["version"] == 1
            assert sig["agent_id"] == 1 and sig["agent_name"] == "Controller One"
            assert sig["already_signed"] is False
            assert sig["note"] == "reviewed v1"
            v1_sha = (await ps._get_version(pid, 1)).sha256
            assert sig["version_sha256"] == v1_sha
            assert sig["signature"] == ProgramService.signature_digest(pid, 1, v1_sha, 1)

            # Re-signing is idempotent: same row, flagged as already signed.
            again = await ps.sign_version(pid, 1, 1, note="changed mind")
            assert again["already_signed"] is True
            assert again["id"] == sig["id"]
            assert again["signature"] == sig["signature"]

            await ps.sign_version(pid, 1, 2)
            await ps.sign_version(pid, 2, 1)

            all_sigs = await ps.list_signatures(pid)
            assert [(x["version"], x["agent_id"]) for x in all_sigs] == [(1, 1), (1, 2), (2, 1)]
            assert [x["agent_name"] for x in all_sigs] == [
                "Controller One", "Controller Two", "Controller One",
            ]
            assert await ps.list_signatures(pid, version=2) == [all_sigs[2]]

            versions = await ps.list_versions(pid)
            assert [v["version"] for v in versions] == [1, 2]
            assert [len(v["signatures"]) for v in versions] == [2, 1]
            assert versions[0]["signed_by"] == ["Controller One", "Controller Two"]
            assert versions[1]["signed_by"] == ["Controller One"]

            verified = await ps.verify_signatures(pid)
            assert verified["total"] == 3 and verified["valid"] == 3
            assert verified["invalid"] == 0 and verified["all_valid"] is True
            assert verified["unsigned_versions"] == []
            only_v2 = await ps.verify_signatures(pid, version=2)
            assert only_v2["total"] == 1 and only_v2["all_valid"] is True

            # Signature drift is detected: the snapshot no longer matches.
            snapshot = await ps._get_version(pid, 1)
            snapshot.sha256 = "0" * 64
            await s.commit()
            tampered = await ps.verify_signatures(pid)
            assert tampered["all_valid"] is False
            assert tampered["invalid"] == 2
            v1_checks = [c for c in tampered["signatures"] if c["version"] == 1]
            assert all(c["sha256_matches"] is False for c in v1_checks)
            assert all(c["valid"] is False for c in v1_checks)
            assert tampered["signatures"][-1]["valid"] is True  # v2 untouched

            # A forged digest on v2 is detected too.
            v2_sig = (await s.execute(
                select(ProgramVersionSignature).where(
                    ProgramVersionSignature.program_id == pid,
                    ProgramVersionSignature.version == 2,
                )
            )).scalar_one()
            v2_sig.signature = "f" * 64
            await s.commit()
            forged = await ps.verify_signatures(pid, version=2)
            assert forged["signatures"][0]["digest_matches"] is False
            assert forged["signatures"][0]["valid"] is False

            # Unknown program / version / agent are rejected, never invented.
            assert await ps.sign_version(9999, 1, 1) is None
            assert await ps.sign_version(pid, 99, 1) is None
            assert await ps.sign_version(pid, 1, 9999) is None
            assert await ps.verify_signatures(9999) is None
            assert await ps.verify_signatures(pid, version=99) is None

            # Unsigned versions are reported explicitly.
            program2 = await ps.create_program(2, "Fresh", "New", "y = 1\n")
            unsigned = await ps.verify_signatures(program2.id)
            assert unsigned["total"] == 0 and unsigned["all_valid"] is True
            assert unsigned["unsigned_versions"] == [1]
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_signature_digest_is_deterministic_and_sensitive():
    base = ProgramService.signature_digest(1, 2, "a" * 64, 3)
    assert base == ProgramService.signature_digest(1, 2, "a" * 64, 3)
    assert base != ProgramService.signature_digest(2, 2, "a" * 64, 3)
    assert base != ProgramService.signature_digest(1, 3, "a" * 64, 3)
    assert base != ProgramService.signature_digest(1, 2, "b" * 64, 3)
    assert base != ProgramService.signature_digest(1, 2, "a" * 64, 4)
    assert len(base) == 64


def test_migration_helpers_rename_drop_and_rebuild(tmp_path):
    async def scenario():
        db = os.path.join(tmp_path, "migrate.db")
        engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
        try:
            async with engine.begin() as conn:
                await conn.execute(text(
                    "CREATE TABLE legacy_notes ("
                    "id INTEGER PRIMARY KEY, body TEXT, old_tag TEXT)"
                ))
                await conn.execute(text(
                    "INSERT INTO legacy_notes (id, body, old_tag) VALUES "
                    "(1, 'first', 'alpha'), (2, 'second', 'beta')"
                ))

                cols = await table_columns(conn, "legacy_notes")
                assert [c["name"] for c in cols] == ["id", "body", "old_tag"]
                assert cols[0]["pk"] is True

                assert await rename_column_if_exists(conn, "legacy_notes", "old_tag", "tag") is True
                assert await rename_column_if_exists(conn, "legacy_notes", "old_tag", "tag") is False
                assert await has_column(conn, "legacy_notes", "tag") is True
                # Never overwrite an existing target column.
                assert await rename_column_if_exists(conn, "legacy_notes", "body", "tag") is False

                assert await drop_column_if_exists(conn, "legacy_notes", "body") is True
                assert await drop_column_if_exists(conn, "legacy_notes", "body") is False

                # Rebuild into a new shape: new type, new column with default,
                # reordered columns; existing rows are preserved.
                await rebuild_table(
                    conn,
                    "legacy_notes",
                    "CREATE TABLE legacy_notes ("
                    "id INTEGER PRIMARY KEY, tag VARCHAR(20) NOT NULL DEFAULT 'none', "
                    "extra TEXT DEFAULT 'x')",
                    {"id": "id", "tag": "tag", "extra": None},
                )
                cols = await table_columns(conn, "legacy_notes")
                assert [c["name"] for c in cols] == ["id", "tag", "extra"]
                assert cols[1]["type"] == "VARCHAR(20)"
                rows = (await conn.execute(text(
                    "SELECT id, tag, extra FROM legacy_notes ORDER BY id"
                ))).all()
                assert [tuple(r) for r in rows] == [(1, "alpha", "x"), (2, "beta", "x")]

                # `where` limits the copied rows during a rebuild.
                await conn.execute(text(
                    "CREATE TABLE legacy_events (id INTEGER PRIMARY KEY, kind TEXT)"
                ))
                await conn.execute(text(
                    "INSERT INTO legacy_events (id, kind) VALUES (1, 'kept'), (2, 'dropped')"
                ))
                await rebuild_table(
                    conn,
                    "legacy_events",
                    "CREATE TABLE legacy_events (id INTEGER PRIMARY KEY, kind TEXT, seen INTEGER DEFAULT 0)",
                    {"id": "id", "kind": "kind"},
                    where="kind = 'kept'",
                )
                rows = (await conn.execute(text(
                    "SELECT id, kind, seen FROM legacy_events"
                ))).all()
                assert [tuple(r) for r in rows] == [(1, "kept", 0)]

                # Identifiers are validated before being interpolated into SQL.
                for bad in ("legacy; DROP TABLE legacy_notes", "1bad", ""):
                    try:
                        await rename_column_if_exists(conn, bad, "a", "b")
                    except ValueError:
                        pass
                    else:
                        raise AssertionError(f"unsafe identifier accepted: {bad!r}")
                try:
                    await rebuild_table(conn, "legacy_notes", "CREATE TABLE other (id INTEGER)", {})
                except ValueError:
                    pass
                else:
                    raise AssertionError("create_sql for another table accepted")
        finally:
            await engine.dispose()
    run(scenario())
