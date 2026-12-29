"""Read-only live progress data collector for resumable simulation runs.

The dashboard is intentionally independent of SQLAlchemy sessions and of the
writer process: it reads ``state.json`` / JSONL logs plus a short-lived cached
read-only SQLite snapshot (WAL mode allows reads during chunk commits).
"""
from __future__ import annotations

import asyncio
import json
import math
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MINUTES_PER_DAY = 1440
DAYS_PER_YEAR = 365.0

_LOG_RE = re.compile(r"^\[(?P<ts>[^\]]+)\]\s*(?P<message>.*)$")
_ADVANCE_RE = re.compile(r"ADVANCE\s+(\d+)d\s+from minute\s+(\d+)")
_ADVANCED_RE = re.compile(
    r"ADVANCED\s+to minute\s+(\d+)[^(]*\([^)]*?(\d+)d elapsed\)\s+in\s+([\d.]+)s"
)
_WAKES_DONE_RE = re.compile(
    r"WAKES done .*?turns=(\d+).*?acked=(\d+).*?pending\s+(\d+)->(\d+)"
    r".*?failed_turns=(\d+)\s+in\s+([\d.]+)s"
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_now() -> str:
    return _utc_now().isoformat()


def _parse_iso(value: Any) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


def _iso_db(value: Any) -> str | None:
    """Normalize SQLite DateTime strings (naive UTC) to ISO-8601 UTC."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    text = str(value).strip()
    if not text:
        return None
    if "T" not in text and " " in text:
        text = text.replace(" ", "T", 1)
    if not (text.endswith("Z") or "+" in text[10:] or "-" in text[10:]):
        text += "Z"
    return text


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def _read_jsonl(path: Path, max_entries: int | None = None) -> list[dict]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    rows: list[dict] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            rows.append(item)
    if max_entries is not None and len(rows) > max_entries:
        rows = rows[-max_entries:]
    return rows


def _tail_lines(path: Path, limit: int = 200) -> list[str]:
    try:
        return path.read_text(encoding="utf-8").splitlines()[-limit:]
    except OSError:
        return []


def _parse_json(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        parsed = json.loads(value)
        return default if parsed is None else parsed
    except (ValueError, TypeError):
        return default


def _num(value: Any, default: float | None = None) -> float | None:
    if value is None or isinstance(value, bool):
        return default
    try:
        return float(value)
    except (ValueError, TypeError):
        return default


def _round(value: Any, digits: int = 2) -> float | None:
    parsed = _num(value)
    return None if parsed is None else round(parsed, digits)


def _format_event_summary(event_type: str, payload: dict) -> str:
    if event_type == "human_wake":
        parts = [str(payload.get("reason") or "wake")]
        for key in ("health", "hunger", "energy", "food", "water"):
            if key in payload and payload[key] is not None:
                parts.append(f"{key} {payload[key]}")
        who = payload.get("human_name") or payload.get("human_id") or "?"
        return f"{who}: " + ", ".join(parts)
    for key in ("title", "message", "reason", "name", "process_id", "goal_id"):
        if payload.get(key) not in (None, ""):
            value = payload[key]
            suffix = ""
            for extra in ("resource_type", "amount", "status", "kind", "human_name"):
                if extra in payload and payload[extra] not in (None, ""):
                    suffix += f", {extra}={payload[extra]}"
            return f"{key}={value}{suffix}"
    compact = ", ".join(
        f"{k}={v}" for k, v in list(payload.items())[:5]
        if isinstance(v, (str, int, float, bool))
    )
    return compact or event_type


class ProgressDashboardService:
    """Collects a consistent read-only snapshot for the live dashboard."""

    def __init__(self, run_dir: str | Path, db_ttl_seconds: float = 2.5):
        self.run_dir = Path(run_dir).resolve()
        self.db_ttl_seconds = max(0.0, float(db_ttl_seconds))
        self._db_lock = threading.Lock()
        self._db_cache: dict | None = None
        self._db_cache_at = 0.0

    async def snapshot(self) -> dict:
        return await asyncio.to_thread(self._collect)

    # ---------- DB snapshot ----------

    @staticmethod
    def _connect_readonly(db_path: Path) -> sqlite3.Connection:
        uri_path = db_path.as_posix()
        con = sqlite3.connect(
            f"file:{uri_path}?mode=ro", uri=True, timeout=2.5
        )
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA query_only=ON")
        con.execute("PRAGMA busy_timeout=2500")
        return con

    def _db_snapshot(self) -> dict:
        with self._db_lock:
            now = time.monotonic()
            if self._db_cache is not None and now - self._db_cache_at < self.db_ttl_seconds:
                return self._db_cache
            try:
                snapshot = self._read_db()
                snapshot["error"] = None
                self._db_cache = snapshot
                self._db_cache_at = now
                return snapshot
            except Exception as exc:  # database locked / missing / migrating
                if self._db_cache is not None:
                    stale = dict(self._db_cache)
                    stale["stale"] = True
                    stale["error"] = f"{type(exc).__name__}: {exc}"
                    return stale
                return {
                    "available": False,
                    "error": f"{type(exc).__name__}: {exc}",
                    "generated_at": _iso_now(),
                }

    @staticmethod
    def _safe_query(con: sqlite3.Connection, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        try:
            return list(con.execute(sql, params).fetchall())
        except sqlite3.Error:
            return []

    @staticmethod
    def _group_counts(con: sqlite3.Connection, table: str, column: str = "status") -> dict:
        rows = ProgressDashboardService._safe_query(
            con, f"SELECT {column} AS k, COUNT(*) AS n FROM {table} GROUP BY {column}"
        )
        return {str(r["k"]) if r["k"] is not None else "unknown": int(r["n"]) for r in rows}

    @staticmethod
    def _table_count(con: sqlite3.Connection, table: str) -> int:
        rows = ProgressDashboardService._safe_query(con, f"SELECT COUNT(*) AS n FROM {table}")
        return int(rows[0]["n"]) if rows else 0

    def _read_db(self) -> dict:
        db_path = self.run_dir / "world.db"
        if not db_path.exists():
            return {"available": False, "error": "world.db not found", "generated_at": _iso_now()}
        con = self._connect_readonly(db_path)
        try:
            state_rows = self._safe_query(
                con,
                "SELECT world_minute, tick_count, updated_at FROM simulation_state LIMIT 1",
            )
            sim_state = dict(state_rows[0]) if state_rows else {}
            if sim_state.get("updated_at") is not None:
                sim_state["updated_at"] = _iso_db(sim_state["updated_at"])

            pop_rows = self._safe_query(
                con,
                "SELECT COUNT(*) AS total, "
                "COALESCE(SUM(CASE WHEN alive THEN 1 ELSE 0 END), 0) AS alive, "
                "AVG(CASE WHEN alive THEN health END) AS avg_health, "
                "AVG(CASE WHEN alive THEN hunger END) AS avg_hunger, "
                "AVG(CASE WHEN alive THEN energy END) AS avg_energy, "
                "AVG(CASE WHEN alive THEN age_years END) AS avg_age "
                "FROM humans",
            )
            pop = dict(pop_rows[0]) if pop_rows else {}
            total = int(pop.get("total") or 0)
            alive = int(pop.get("alive") or 0)
            population = {
                "total": total,
                "alive": alive,
                "dead": max(0, total - alive),
                "avg_health": _round(pop.get("avg_health")),
                "avg_hunger": _round(pop.get("avg_hunger")),
                "avg_energy": _round(pop.get("avg_energy")),
                "avg_age": _round(pop.get("avg_age")),
            }

            profession_rows = self._safe_query(
                con,
                "SELECT COALESCE(profession, 'unknown') AS name, COUNT(*) AS count "
                "FROM humans WHERE alive = 1 GROUP BY profession ORDER BY count DESC",
            )
            region_rows = self._safe_query(
                con,
                "SELECT COALESCE(r.name, 'unknown') AS name, COUNT(*) AS count "
                "FROM humans h LEFT JOIN regions r ON r.id = h.region_id "
                "WHERE h.alive = 1 GROUP BY r.name ORDER BY count DESC",
            )

            balance_rows = self._safe_query(
                con,
                "SELECT a.resource_type, ROUND(SUM(a.balance), 3) AS balance "
                "FROM accounts a "
                "JOIN humans h ON h.id = a.owner_id AND h.alive = 1 "
                "WHERE a.owner_type = 'human' "
                "GROUP BY a.resource_type HAVING SUM(a.balance) > 0 "
                "ORDER BY balance DESC LIMIT 12",
            )

            message_rows = self._safe_query(
                con,
                "SELECT m.id, m.sender_id, COALESCE(a.name, '?') AS sender_name, "
                "COALESCE(a.topic, '') AS sender_topic, m.content, m.message_type, "
                "m.created_at FROM messages m LEFT JOIN agents a ON a.id = m.sender_id "
                "ORDER BY m.id DESC LIMIT 12",
            )
            messages = [
                {
                    "id": int(r["id"]),
                    "sender_id": r["sender_id"],
                    "sender_name": r["sender_name"],
                    "sender_topic": r["sender_topic"],
                    "content": r["content"],
                    "message_type": r["message_type"],
                    "created_at": _iso_db(r["created_at"]),
                }
                for r in message_rows
            ]

            goal_rows = self._safe_query(
                con,
                "SELECT agent_id, kind, title, status, progress, extra_data "
                "FROM agent_personal_goals ORDER BY agent_id, priority",
            )
            goals_by_agent: dict[int, list[dict]] = {}
            for r in goal_rows:
                extra = _parse_json(r["extra_data"], {})
                if not isinstance(extra, dict):
                    extra = {}
                evaluation = extra.get("evaluation") if isinstance(extra.get("evaluation"), dict) else {}
                goals_by_agent.setdefault(int(r["agent_id"]), []).append({
                    "kind": r["kind"],
                    "title": r["title"],
                    "status": r["status"],
                    "progress": _round(r["progress"], 3) or 0.0,
                    "focus": extra.get("focus") or "",
                    "counts": evaluation.get("counts") or {},
                })

            agent_rows = self._safe_query(
                con,
                "SELECT id, name, topic, knowledge, memory, is_active, last_active "
                "FROM agents ORDER BY id",
            )
            agents = []
            for r in agent_rows:
                memory = _parse_json(r["memory"], [])
                agents.append({
                    "id": int(r["id"]),
                    "name": r["name"],
                    "topic": r["topic"],
                    "knowledge": r["knowledge"],
                    "memory_count": len(memory) if isinstance(memory, list) else 0,
                    "is_active": bool(r["is_active"]),
                    "last_active": _iso_db(r["last_active"]),
                    "goals": goals_by_agent.get(int(r["id"]), []),
                })

            event_count_rows = self._safe_query(
                con,
                "SELECT event_type, processed, COUNT(*) AS n FROM world_events "
                "GROUP BY event_type, processed ORDER BY n DESC",
            )
            event_counts = []
            pending_events = 0
            processed_events = 0
            for r in event_count_rows:
                n = int(r["n"])
                if r["processed"]:
                    processed_events += n
                else:
                    pending_events += n
                event_counts.append({
                    "event_type": r["event_type"],
                    "processed": bool(r["processed"]),
                    "count": n,
                })
            event_rows = self._safe_query(
                con,
                "SELECT id, event_type, sim_minute, human_id, payload, processed "
                "FROM world_events ORDER BY id DESC LIMIT 10",
            )
            latest_events = []
            for r in event_rows:
                payload = _parse_json(r["payload"], {})
                if not isinstance(payload, dict):
                    payload = {}
                latest_events.append({
                    "id": int(r["id"]),
                    "event_type": r["event_type"],
                    "sim_minute": int(r["sim_minute"] or 0),
                    "human_id": r["human_id"],
                    "processed": bool(r["processed"]),
                    "summary": _format_event_summary(r["event_type"], payload),
                })

            ledger_rows = self._safe_query(
                con,
                "SELECT t.id, t.kind, t.description, t.sim_minute, "
                "COALESCE(a.name, '') AS initiator_name "
                "FROM ledger_transactions t "
                "LEFT JOIN agents a ON a.id = t.initiator_agent_id "
                "ORDER BY t.id DESC LIMIT 8",
            )
            ledger_recent = [
                {
                    "id": int(r["id"]),
                    "kind": r["kind"],
                    "description": r["description"],
                    "sim_minute": int(r["sim_minute"] or 0),
                    "initiator_name": r["initiator_name"],
                }
                for r in ledger_rows
            ]

            market_rows = self._safe_query(
                con,
                "SELECT resource_type, price, volume, trades FROM markets ORDER BY id",
            )
            markets = [
                {
                    "resource_type": r["resource_type"],
                    "price": _round(r["price"], 4),
                    "volume": _round(r["volume"], 3),
                    "trades": int(r["trades"] or 0),
                }
                for r in market_rows
            ]

            economy = {
                "programs": self._table_count(con, "programs"),
                "program_runs": self._group_counts(con, "program_runs"),
                "world_goals": self._group_counts(con, "world_goals"),
                "agreements": self._table_count(con, "agreements"),
                "agreements_active": int(
                    (self._safe_query(
                        con, "SELECT COUNT(*) AS n FROM agreements WHERE is_active = 1"
                    ) or [{"n": 0}])[0]["n"]
                ),
                "production_goals": self._group_counts(con, "production_goals"),
                "production_operations": self._table_count(con, "production_operations"),
                "market_orders": self._group_counts(con, "market_orders"),
                "market_trades": self._table_count(con, "market_trades"),
                "news": self._table_count(con, "news_events"),
                "libraries": self._table_count(con, "libraries"),
                "library_entries": self._table_count(con, "library_entries"),
                "information_records": self._table_count(con, "information_records"),
                "human_traits": self._table_count(con, "human_traits"),
                "warehouses": self._table_count(con, "warehouses"),
                "shipments": self._table_count(con, "logistics_shipments"),
                "rejected_programs": self._table_count(con, "rejected_programs"),
            }

            return {
                "available": True,
                "stale": False,
                "generated_at": _iso_now(),
                "simulation": sim_state,
                "population": population,
                "professions": [
                    {"name": r["name"], "count": int(r["count"])} for r in profession_rows
                ],
                "regions": [
                    {"name": r["name"], "count": int(r["count"])} for r in region_rows
                ],
                "balances": [
                    {"resource_type": r["resource_type"], "balance": r["balance"]}
                    for r in balance_rows
                ],
                "agents": agents,
                "messages": messages,
                "world_events": {
                    "pending": pending_events,
                    "processed": processed_events,
                    "counts": event_counts,
                    "latest": latest_events,
                },
                "economy": economy,
                "markets": markets,
                "ledger_recent": ledger_recent,
            }
        finally:
            con.close()

    # ---------- file/log snapshot ----------

    @staticmethod
    def _analyze_log(lines: list[str]) -> dict:
        entries = []
        for line in lines:
            match = _LOG_RE.match(line)
            if match:
                entries.append({"ts": match.group("ts"), "message": match.group("message")})
            elif line.strip():
                entries.append({"ts": None, "message": line.strip()})

        advance_rates: list[float] = []
        wake_durations: list[float] = []
        pending_adv_days: int | None = None
        last_marker = "unknown"
        last_entry: dict | None = None
        marker_info: dict = {}

        for entry in entries:
            message = entry["message"]
            advance_match = _ADVANCE_RE.search(message)
            if message.startswith("ADVANCE ") and advance_match:
                pending_adv_days = int(advance_match.group(1))
                last_marker = "advancing"
                last_entry = entry
                marker_info = {
                    "chunk_days": pending_adv_days,
                    "from_minute": int(advance_match.group(2)),
                }
            elif message.startswith("ADVANCED"):
                advanced_match = _ADVANCED_RE.search(message)
                duration = _num(advanced_match.group(3)) if advanced_match else None
                days = pending_adv_days or 0
                if duration is not None and days > 0:
                    advance_rates.append(duration / days)
                if advanced_match:
                    marker_info = {
                        "to_minute": int(advanced_match.group(1)),
                        "duration_s": duration,
                    }
                last_marker = "between"
                last_entry = entry
            elif message.startswith("WAKES process"):
                last_marker = "wakes"
                last_entry = entry
                marker_info = {}
            elif message.startswith("WAKES done"):
                wakes_match = _WAKES_DONE_RE.search(message)
                if wakes_match:
                    wake_durations.append(float(wakes_match.group(6)))
                    marker_info = {
                        "turns": int(wakes_match.group(1)),
                        "acked": int(wakes_match.group(2)),
                        "pending_before": int(wakes_match.group(3)),
                        "pending_after": int(wakes_match.group(4)),
                        "failed_turns": int(wakes_match.group(5)),
                        "duration_s": float(wakes_match.group(6)),
                    }
                last_marker = "between"
                last_entry = entry
            elif message.startswith("DONE"):
                last_marker = "done"
                last_entry = entry
                marker_info = {}
            elif message.startswith(("ERROR", "FATAL", "INTERRUPTED")):
                last_marker = "error"
                last_entry = entry
                marker_info = {}
            elif message.startswith("START"):
                last_marker = "starting"
                last_entry = entry
                marker_info = {}

        now = _utc_now()
        phase_since_dt = _parse_iso(last_entry["ts"]) if last_entry else None
        phase_elapsed = (
            max(0.0, (now - phase_since_dt).total_seconds()) if phase_since_dt else None
        )
        avg_rate = (
            sum(advance_rates[-10:]) / len(advance_rates[-10:])
            if advance_rates else None
        )
        avg_wake = (
            sum(wake_durations[-10:]) / len(wake_durations[-10:])
            if wake_durations else None
        )
        expected_s = None
        if last_marker == "advancing" and marker_info.get("chunk_days"):
            if avg_rate is not None:
                expected_s = marker_info["chunk_days"] * avg_rate
            elif marker_info["chunk_days"]:
                expected_s = 7.0 * marker_info["chunk_days"]
        elif last_marker == "wakes":
            expected_s = avg_wake

        status_labels = {
            "advancing": "Идёт расчёт мира",
            "wakes": "Пробуждение ИИ-агентов",
            "done": "Прогон завершён",
            "error": "Ошибка оркестратора",
            "starting": "Запуск",
            "between": "Подготовка следующего шага",
            "unknown": "Нет данных журнала",
        }
        return {
            "status": last_marker,
            "label": status_labels.get(last_marker, last_marker),
            "since": last_entry["ts"] if last_entry else None,
            "elapsed_s": round(phase_elapsed, 1) if phase_elapsed is not None else None,
            "info": marker_info,
            "expected_s": round(expected_s, 1) if expected_s is not None else None,
            "avg_advance_s_per_day": round(avg_rate, 3) if avg_rate is not None else None,
            "avg_wake_s": round(avg_wake, 1) if avg_wake is not None else None,
            "entries": entries[-30:],
        }

    @staticmethod
    def _parse_plan(state: dict, history: list[dict]) -> dict:
        plan_path_data = state.get("_plan")
        plan = plan_path_data or {}
        start_minute = plan.get("start_minute")
        if start_minute is None:
            if history:
                start_minute = history[0].get("world_minute_before") or history[0].get("world_minute")
            else:
                start_minute = state.get("world_minute") or 0
        start_minute = int(start_minute or 0)
        target_minute = plan.get("target_minute")
        target_minute = int(target_minute) if target_minute is not None else None
        days = plan.get("days")
        if days is None and target_minute is not None:
            days = (target_minute - start_minute) / MINUTES_PER_DAY
        return {
            "start_minute": start_minute,
            "target_minute": target_minute,
            "days": _num(days),
            "chunk_days": plan.get("chunk_days"),
            "wake_every_days": plan.get("wake_every_days"),
            "last_wake_minute": plan.get("last_wake_minute"),
            "created_at": plan.get("created_at"),
            "updated_at": plan.get("updated_at"),
        }

    def _collect(self) -> dict:
        now = _utc_now()
        state = _read_json(self.run_dir / "state.json") or {}
        plan_raw = _read_json(self.run_dir / "decade_plan.json") or {}
        state_with_plan = dict(state)
        state_with_plan["_plan"] = plan_raw
        history = _read_jsonl(self.run_dir / "events.jsonl")
        wake_results = _read_jsonl(self.run_dir / "wake_results.jsonl")
        log_lines = _tail_lines(self.run_dir / "decade_run.log", 200)
        phase = self._analyze_log(log_lines)
        db = self._db_snapshot()

        plan = self._parse_plan(state_with_plan, history)
        start_minute = int(plan["start_minute"])
        target_minute = plan["target_minute"]
        days_total = plan["days"]

        candidates = [
            _num(state.get("world_minute")),
            _num(db.get("simulation", {}).get("world_minute")) if db.get("available") else None,
            _num(history[-1].get("world_minute")) if history else None,
        ]
        current_minute = int(max(v for v in candidates if v is not None)) if any(
            v is not None for v in candidates
        ) else 0

        elapsed_days = max(0.0, (current_minute - start_minute) / MINUTES_PER_DAY)
        remaining_days = (
            max(0.0, (target_minute - current_minute) / MINUTES_PER_DAY)
            if target_minute is not None else None
        )
        fraction = None
        if days_total and days_total > 0:
            fraction = max(0.0, min(1.0, elapsed_days / days_total))

        avg_rate = phase.get("avg_advance_s_per_day")
        avg_wake = phase.get("avg_wake_s")
        wake_every = _num(plan.get("wake_every_days"))
        eta_seconds = None
        if phase["status"] == "done" or (fraction is not None and fraction >= 1.0):
            eta_seconds = 0.0
        elif remaining_days is not None and avg_rate is not None:
            eta_seconds = remaining_days * avg_rate
            if avg_wake is not None and wake_every and wake_every > 0:
                eta_seconds += math.ceil(remaining_days / wake_every) * avg_wake
            eta_seconds = max(0.0, round(eta_seconds, 1))

        plan_start_dt = _parse_iso(plan.get("created_at"))
        wall_elapsed_s = (
            round(max(0.0, (now - plan_start_dt).total_seconds()), 1)
            if plan_start_dt else None
        )

        chart_history = []
        for entry in history:
            wm = _num(entry.get("world_minute"))
            row = {
                "chunk": entry.get("chunk"),
                "at": entry.get("at"),
                "world_minute": int(wm) if wm is not None else None,
                "run_day": round(max(0.0, ((wm or start_minute) - start_minute) / MINUTES_PER_DAY), 3),
                "run_year": round(max(0.0, ((wm or start_minute) - start_minute) / MINUTES_PER_DAY / DAYS_PER_YEAR), 5),
                "alive": _num(entry.get("alive")),
                "dead": _num(entry.get("dead")),
                "avg_health": _num(entry.get("avg_health")),
                "avg_hunger": _num(entry.get("avg_hunger")),
                "food_total": _num(entry.get("food_total")),
                "water_total": _num(entry.get("water_total")),
                "gini_food": _num(entry.get("gini_food")),
                "transactions": _num(entry.get("transactions")),
                "births": _num(entry.get("births"), 0),
                "deaths": _num(entry.get("deaths"), 0),
                "balanced": entry.get("balanced"),
            }
            if row["world_minute"] is not None:
                chart_history.append(row)
        if len(chart_history) > 1500:
            step = math.ceil(len(chart_history) / 1500)
            chart_history = chart_history[::step] + [chart_history[-1]]

        total_births = sum(_num(e.get("births"), 0) or 0 for e in history)
        total_deaths = sum(_num(e.get("deaths"), 0) or 0 for e in history)
        last_history = history[-1] if history else {}
        db_generated = _parse_iso(db.get("generated_at")) if db.get("available") else None

        latest_metrics = {
            "alive": last_history.get("alive"),
            "dead": last_history.get("dead"),
            "avg_health": last_history.get("avg_health"),
            "avg_hunger": last_history.get("avg_hunger"),
            "food_total": last_history.get("food_total"),
            "water_total": last_history.get("water_total"),
            "gini_food": last_history.get("gini_food"),
            "gini_resources": last_history.get("gini_resources"),
            "transactions": last_history.get("transactions"),
            "balanced": last_history.get("balanced"),
            "births_total": round(total_births, 3),
            "deaths_total": round(total_deaths, 3),
            "chunk_at": last_history.get("at"),
        }
        if db.get("available"):
            pop = db.get("population") or {}
            if latest_metrics["alive"] is None:
                latest_metrics["alive"] = pop.get("alive")
            if latest_metrics["dead"] is None:
                latest_metrics["dead"] = pop.get("dead")
            if latest_metrics["avg_health"] is None:
                latest_metrics["avg_health"] = pop.get("avg_health")
            if latest_metrics["avg_hunger"] is None:
                latest_metrics["avg_hunger"] = pop.get("avg_hunger")

        wake_total = len(wake_results)
        wake_failures = [r for r in wake_results if r.get("status") != "ok"]
        wake_history_entries = []
        for row in wake_results[-20:]:
            action = row.get("action") or {}
            wake_history_entries.append({
                "turn": row.get("turn"),
                "at": row.get("at"),
                "status": row.get("status"),
                "agent_name": row.get("agent_name"),
                "agent_id": row.get("agent_id"),
                "latency_seconds": row.get("latency_seconds"),
                "events_acknowledged": row.get("events_acknowledged"),
                "groups_shown": row.get("groups_shown"),
                "pending_before": row.get("pending_before"),
                "pending_after": row.get("pending_after"),
                "action_type": action.get("type"),
                "content": (action.get("content") or "")[:600],
                "error": row.get("error"),
                "provider": row.get("provider"),
                "model": row.get("model"),
            })

        return {
            "generated_at": now.isoformat(),
            "run": {
                "run_id": state.get("run_id") or plan_raw.get("run_id") or self.run_dir.name,
                "world_minute": current_minute,
                "walls": {
                    "created_at": plan.get("created_at"),
                    "state_updated_at": state.get("updated_at"),
                    "db_generated_at": db.get("generated_at"),
                    "db_stale": bool(db.get("stale")),
                    "wall_elapsed_s": wall_elapsed_s,
                },
                "config": state.get("config") or {},
                "chunk_count": state.get("chunk_count") or 0,
                "wake_turns": state.get("wake_turns") or 0,
                "wakes_processed": state.get("wakes_processed") or 0,
                "wake_retry_turns": state.get("wake_retry_turns") or 0,
            },
            "progress": {
                "start_minute": start_minute,
                "target_minute": target_minute,
                "total_days": days_total,
                "total_years": (days_total / DAYS_PER_YEAR) if days_total else None,
                "elapsed_days": round(elapsed_days, 3),
                "remaining_days": round(remaining_days, 3) if remaining_days is not None else None,
                "year_elapsed": round(elapsed_days / DAYS_PER_YEAR, 4),
                "fraction": round(fraction, 6) if fraction is not None else None,
                "percent": round(fraction * 100.0, 2) if fraction is not None else None,
                "absolute_day": round(current_minute / MINUTES_PER_DAY, 3),
                "clock_hour": int((current_minute % MINUTES_PER_DAY) // 60),
                "clock_minute": int(current_minute % 60),
                "eta_seconds": eta_seconds,
                "avg_advance_s_per_day": avg_rate,
                "avg_wake_s": avg_wake,
                "wake_every_days": wake_every,
            },
            "phase": phase,
            "metrics": latest_metrics,
            "history": chart_history,
            "wake_results": {
                "total": wake_total,
                "failed": len(wake_failures),
                "recent": list(reversed(wake_history_entries)),
            },
            "log": phase["entries"][-15:],
            "db": db,
        }
