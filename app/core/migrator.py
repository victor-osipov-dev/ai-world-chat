"""Lightweight, dependency-free schema migrations for the SQLite database.

`Base.metadata.create_all()` creates new tables on startup, but it cannot alter
existing tables or add performance indexes to databases that already exist.
This runner applies ordered, idempotent migrations inside a transaction and
records them in `schema_migrations` so each migration runs exactly once.

To add a migration: append a `Migration(version, name, async_up(conn))` to
`MIGRATIONS` (versions must be strictly increasing). Use `add_column_if_missing`
for additive column changes, `rename_column_if_exists` / `drop_column_if_exists`
for in-place changes, and `rebuild_table` when SQLite cannot alter a table
directly (type changes, reordering, constraints).
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Awaitable, Callable

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

logger = logging.getLogger(__name__)

_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _check_identifier(name: str) -> str:
    if not _IDENTIFIER_RE.match(name or ""):
        raise ValueError(f"Unsafe SQL identifier: {name!r}")
    return name


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    up: Callable[[AsyncConnection], Awaitable[None]]


async def has_column(conn: AsyncConnection, table: str, column: str) -> bool:
    rows = (await conn.execute(text(f"PRAGMA table_info({table})"))).all()
    return any(str(row[1]) == column for row in rows)


async def add_column_if_missing(conn: AsyncConnection, table: str, column: str,
                                definition: str) -> bool:
    """SQLite-safe additive column migration. `definition` is e.g. 'VARCHAR(40) DEFAULT ""'."""
    if await has_column(conn, table, column):
        return False
    await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {definition}"))
    return True


async def table_columns(conn: AsyncConnection, table: str) -> list[dict]:
    """Describe a table's columns (name, type, notnull, default, pk)."""
    _check_identifier(table)
    rows = (await conn.execute(text(f"PRAGMA table_info({table})"))).all()
    return [
        {
            "name": str(row[1]),
            "type": str(row[2]),
            "notnull": bool(row[3]),
            "default": row[4],
            "pk": bool(row[5]),
        }
        for row in rows
    ]


async def rename_column_if_exists(conn: AsyncConnection, table: str, old: str,
                                  new: str) -> bool:
    """Rename a column in place (SQLite >= 3.25). No-op if already renamed."""
    _check_identifier(table)
    _check_identifier(old)
    _check_identifier(new)
    if not await has_column(conn, table, old):
        return False
    if await has_column(conn, table, new):
        return False
    await conn.execute(text(f"ALTER TABLE {table} RENAME COLUMN {old} TO {new}"))
    return True


async def drop_column_if_exists(conn: AsyncConnection, table: str, column: str) -> bool:
    """Drop a column in place (SQLite >= 3.35). No-op if it is already gone."""
    _check_identifier(table)
    _check_identifier(column)
    if not await has_column(conn, table, column):
        return False
    await conn.execute(text(f"ALTER TABLE {table} DROP COLUMN {column}"))
    return True


async def rebuild_table(conn: AsyncConnection, table: str, create_sql: str,
                        column_map: dict[str, str | None],
                        where: str = "") -> None:
    """Recreate `table` with a new schema, preserving rows.

    SQLite cannot change column types, reorder columns or drop constraints with
    `ALTER TABLE`, so the portable approach is: create a new table, copy the
    mapped data, drop the old one and rename the new one.

    - `create_sql` is the full `CREATE TABLE <table> (...)` statement for the
      NEW shape (use the original table name; it is rewritten internally).
    - `column_map` maps NEW column name -> OLD column name (`None` skips the
      column, letting its default apply).
    - `where` optionally limits which old rows are copied.

    Indexes and triggers of the old table are not recreated automatically:
    re-create them in the same migration. Foreign keys should be enforced
    outside the migration transaction if the table has dependants.
    """
    _check_identifier(table)
    temp = f"{table}__rebuild"
    if not re.match(rf"^\s*CREATE\s+TABLE\s+(IF\s+NOT\s+EXISTS\s+)?{re.escape(table)}\b",
                    create_sql, re.I):
        raise ValueError(f"create_sql must create table {table!r}")
    new_create = re.sub(
        rf"(CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?){re.escape(table)}\b",
        rf"\g<1>{temp}", create_sql, count=1, flags=re.I,
    )
    await conn.execute(text(f"DROP TABLE IF EXISTS {temp}"))
    await conn.execute(text(new_create))
    targets: list[str] = []
    sources: list[str] = []
    for new_col, old_col in column_map.items():
        _check_identifier(new_col)
        if old_col is None:
            continue
        _check_identifier(old_col)
        targets.append(new_col)
        sources.append(old_col)
    if targets:
        sql = (
            f"INSERT INTO {temp} ({', '.join(targets)}) "
            f"SELECT {', '.join(sources)} FROM {table}"
        )
        if where:
            sql += f" WHERE {where}"
        await conn.execute(text(sql))
    await conn.execute(text(f"DROP TABLE {table}"))
    await conn.execute(text(f"ALTER TABLE {temp} RENAME TO {table}"))


async def _performance_indexes(conn: AsyncConnection) -> None:
    """Composite indexes for hot simulation/reporting queries."""
    statements = (
        "CREATE INDEX IF NOT EXISTS ix_ledger_transactions_kind "
        "ON ledger_transactions (kind)",
        "CREATE INDEX IF NOT EXISTS ix_world_events_pending_time "
        "ON world_events (processed, sim_minute)",
        "CREATE INDEX IF NOT EXISTS ix_world_events_target_pending "
        "ON world_events (target_agent_id, processed)",
        "CREATE INDEX IF NOT EXISTS ix_human_journeys_status_human "
        "ON human_journeys (status, human_id)",
        "CREATE INDEX IF NOT EXISTS ix_program_versions_program_version "
        "ON program_versions (program_id, version)",
    )
    for stmt in statements:
        await conn.execute(text(stmt))


async def _seed_personal_goals(conn: AsyncConnection) -> None:
    """Give every existing controller its two diagnostic personal-goal rows.

    INSERT OR IGNORE keeps the migration idempotent and never overwrites a
    goal that already carries progress or a strategic focus.
    """
    rows = (
        ("survival", "Survive",
         "Keep the humans under my control alive, healthy, fed, hydrated and safe.",
         1),
        ("realism", "Increase realism",
         "Produce grounded, ledger-backed effects: programs that move real stock, "
         "settled agreements, and verified production.",
         2),
    )
    for kind, title, description, priority in rows:
        await conn.execute(
            text(
                "INSERT OR IGNORE INTO agent_personal_goals "
                "(agent_id, kind, title, description, priority, status, progress, "
                "last_score, created_at, updated_at, extra_data) "
                "SELECT id, :kind, :title, :description, :priority, 'active', 0.0, "
                "0.0, datetime('now'), datetime('now'), '{}' FROM agents"
            ),
            {
                "kind": kind,
                "title": title,
                "description": description,
                "priority": priority,
            },
        )


async def _family_kinship_columns(conn: AsyncConnection) -> None:
    """Add parent/spouse links to humans and index them."""
    for column in ("mother_id", "father_id", "spouse_id"):
        await add_column_if_missing(conn, "humans", column, "INTEGER")
    for column in ("mother_id", "father_id", "spouse_id"):
        await conn.execute(text(
            f"CREATE INDEX IF NOT EXISTS ix_humans_{column} ON humans ({column})"
        ))


async def _equipment_per_unit(conn: AsyncConnection) -> None:
    """Rebuild legacy per-type equipment state into per-unit rows.

    Existing rows become unit #1; new produced pieces get successive indices.
    """
    if not await has_column(conn, "equipment_states", "unit_index"):
        await rebuild_table(
            conn,
            "equipment_states",
            "CREATE TABLE equipment_states ("
            "id INTEGER NOT NULL PRIMARY KEY, "
            "controller_agent_id INTEGER NOT NULL, "
            "resource_type VARCHAR(80) NOT NULL, "
            "unit_index INTEGER NOT NULL DEFAULT 1, "
            "condition FLOAT, "
            "status VARCHAR(20), "
            "acquired_minute INTEGER, "
            "last_used_minute INTEGER, "
            "last_service_minute INTEGER, "
            "use_count INTEGER, "
            "failure_count INTEGER, "
            "repair_count INTEGER, "
            "extra_data JSON, "
            "created_at DATETIME, "
            "updated_at DATETIME, "
            "FOREIGN KEY(controller_agent_id) REFERENCES agents (id))",
            {
                "id": "id",
                "controller_agent_id": "controller_agent_id",
                "resource_type": "resource_type",
                "unit_index": None,
                "condition": "condition",
                "status": "status",
                "acquired_minute": "acquired_minute",
                "last_used_minute": "last_used_minute",
                "last_service_minute": "last_service_minute",
                "use_count": "use_count",
                "failure_count": "failure_count",
                "repair_count": "repair_count",
                "extra_data": "extra_data",
                "created_at": "created_at",
                "updated_at": "updated_at",
            },
        )
    await conn.execute(text(
        "CREATE UNIQUE INDEX IF NOT EXISTS "
        "uq_equipment_state_controller_resource_unit "
        "ON equipment_states (controller_agent_id, resource_type, unit_index)"
    ))
    for column in ("controller_agent_id", "resource_type", "status"):
        await conn.execute(text(
            f"CREATE INDEX IF NOT EXISTS ix_equipment_states_{column} "
            f"ON equipment_states ({column})"
        ))


async def _drop_androids(conn: AsyncConnection) -> None:
    """Remove the retired android worker table if an existing DB still has it.

    Android labor was removed from the simulation; ledger transaction history
    stays intact for audit, only the unused table is dropped.
    """
    exists = (await conn.execute(text(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='androids'"
    ))).scalar_one_or_none()
    if exists:
        await conn.execute(text("DROP TABLE androids"))


async def _logistics_multileg_columns(conn: AsyncConnection) -> None:
    """Add route/leg columns to shipments for staged multi-leg delivery."""
    for column, ddl in (
        ("leg_index", "INTEGER NOT NULL DEFAULT 1"),
        ("legs_total", "INTEGER NOT NULL DEFAULT 1"),
        ("route_id", "VARCHAR(200)"),
    ):
        await add_column_if_missing(conn, "logistics_shipments", column, ddl)
    await conn.execute(text(
        "CREATE INDEX IF NOT EXISTS ix_logistics_shipments_route_id "
        "ON logistics_shipments (route_id)"
    ))


async def _human_culture_profession_columns(conn: AsyncConnection) -> None:
    """Add emergent profession and practice-tracking columns to humans."""
    await add_column_if_missing(
        conn, "humans", "profession", "VARCHAR(60) NOT NULL DEFAULT ''"
    )
    await add_column_if_missing(conn, "humans", "practice", "JSON DEFAULT '{}'")


async def _logistics_economics_columns(conn: AsyncConnection) -> None:
    """Add ownership/fee terms to warehouses (Stage 35)."""
    await add_column_if_missing(
        conn, "warehouses", "owner_type",
        "VARCHAR(20) NOT NULL DEFAULT 'controller'",
    )
    await add_column_if_missing(
        conn, "warehouses", "owner_human_id", "INTEGER"
    )
    await add_column_if_missing(
        conn, "warehouses", "fee_resource",
        "VARCHAR(40) NOT NULL DEFAULT 'food'",
    )
    await add_column_if_missing(
        conn, "warehouses", "storage_fee_per_kg_day", "FLOAT"
    )
    await add_column_if_missing(
        conn, "warehouses", "handling_fee_per_kg", "FLOAT"
    )
    await add_column_if_missing(
        conn, "warehouses", "extra_data", "JSON DEFAULT '{}'"
    )
    await conn.execute(text(
        "CREATE INDEX IF NOT EXISTS ix_warehouses_owner_human_id "
        "ON warehouses (owner_human_id)"
    ))


async def _logistics_insurance_column(conn: AsyncConnection) -> None:
    """Add the optional cargo-insurance premium term to warehouses (Stage 37)."""
    await add_column_if_missing(
        conn, "warehouses", "insurance_fee_per_kg", "FLOAT"
    )


MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "performance_indexes", _performance_indexes),
    Migration(2, "seed_personal_goals", _seed_personal_goals),
    Migration(3, "family_kinship_columns", _family_kinship_columns),
    Migration(4, "equipment_per_unit", _equipment_per_unit),
    Migration(5, "drop_androids", _drop_androids),
    Migration(6, "logistics_multileg_columns", _logistics_multileg_columns),
    Migration(7, "human_culture_profession_columns",
              _human_culture_profession_columns),
    Migration(8, "logistics_economics_columns",
              _logistics_economics_columns),
    Migration(9, "logistics_insurance_column",
              _logistics_insurance_column),
)


async def _ensure_table(conn: AsyncConnection) -> None:
    await conn.execute(text(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        "version INTEGER PRIMARY KEY, "
        "name VARCHAR(120) NOT NULL, "
        "applied_at VARCHAR(40) NOT NULL)"
    ))


async def run_migrations(engine: AsyncEngine) -> dict:
    """Apply all pending migrations in one transaction; idempotent."""
    applied_now: list[int] = []
    skipped: list[int] = []
    async with engine.begin() as conn:
        await _ensure_table(conn)
        rows = (await conn.execute(
            text("SELECT version FROM schema_migrations")
        )).scalars().all()
        already = {int(v) for v in rows}
        for migration in sorted(MIGRATIONS, key=lambda m: m.version):
            if migration.version in already:
                skipped.append(migration.version)
                continue
            await migration.up(conn)
            await conn.execute(
                text(
                    "INSERT INTO schema_migrations (version, name, applied_at) "
                    "VALUES (:version, :name, :applied_at)"
                ),
                {
                    "version": migration.version,
                    "name": migration.name,
                    "applied_at": datetime.utcnow().isoformat(),
                },
            )
            applied_now.append(migration.version)
            logger.info(
                "Applied schema migration %s: %s", migration.version, migration.name,
            )
    return {
        "applied": applied_now,
        "skipped": skipped,
        "current": max((m.version for m in MIGRATIONS), default=0),
    }


async def migration_status(engine: AsyncEngine) -> dict:
    """Report applied and pending migrations without modifying the database."""
    latest = max((m.version for m in MIGRATIONS), default=0)
    applied: list[dict] = []
    async with engine.connect() as conn:
        exists = (await conn.execute(text(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ))).scalar_one_or_none()
        if exists:
            rows = (await conn.execute(text(
                "SELECT version, name, applied_at FROM schema_migrations ORDER BY version"
            ))).all()
            applied = [
                {"version": int(r[0]), "name": str(r[1]), "applied_at": str(r[2])}
                for r in rows
            ]
    applied_versions = {row["version"] for row in applied}
    named = {m.version: m.name for m in MIGRATIONS}
    return {
        "current": max(applied_versions, default=0),
        "latest": latest,
        "applied": applied,
        "pending": [
            {"version": m.version, "name": m.name}
            for m in sorted(MIGRATIONS, key=lambda x: x.version)
            if m.version not in applied_versions
        ],
        "known": [{"version": v, "name": named[v]} for v in sorted(named)],
    }
