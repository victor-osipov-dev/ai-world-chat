"""Inspect a saved resumable run: demography, specialization, culture, market,
information and ledger health. Read-only; writes ``inspection.json`` and
``inspection.md`` next to ``world.db`` unless ``--no-write`` is given.

Usage::

    python scripts/inspect_run.py --run-dir data/runs/big-200
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

MINUTES_PER_DAY = 1440


def _gini(values: list[float]) -> float:
    vals = sorted(max(0.0, float(v)) for v in values)
    n = len(vals)
    if n == 0:
        return 0.0
    total = sum(vals)
    if total <= 0:
        return 0.0
    cumulative = 0.0
    weighted = 0.0
    for idx, value in enumerate(vals, start=1):
        cumulative += value
        weighted += idx * value
    return round((2 * weighted) / (n * total) - (n + 1) / n, 4)


async def inspect_run(run_dir: Path) -> dict:
    from sqlalchemy import func, select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from app.models.models import (
        Account, Agreement, EquipmentState, EventLog, Human, HumanTrait,
        InformationRecord, LedgerEntry, LedgerTransaction, Library, LibraryEntry,
        LogisticsShipment, Market, MarketOrder, MarketPricePoint, MarketTrade,
        Message, ProductionGoal, ProductionOperation, Region, SimulationState,
        Warehouse, WorldEvent,
    )

    db_path = run_dir / "world.db"
    if not db_path.exists():
        raise RuntimeError(f"{db_path} not found")
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}",
                                 connect_args={"timeout": 30})
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with Session() as s:
            sim = (await s.execute(select(SimulationState).limit(1))).scalar_one()
            humans = list((await s.execute(select(Human))).scalars().all())
            alive = [h for h in humans if h.alive]
            regions = {
                r.id: r.name for r in
                (await s.execute(select(Region))).scalars().all()
            }

            # --- demography ---
            demography = {
                "total_humans": len(humans),
                "alive": len(alive),
                "dead": len(humans) - len(alive),
                "sex": dict(Counter(h.sex for h in alive)),
                "avg_age": round(sum(h.age_years for h in alive) / max(1, len(alive)), 2),
                "avg_health": round(sum(h.health or 0 for h in alive) / max(1, len(alive)), 2),
                "avg_hunger": round(sum(h.hunger or 0 for h in alive) / max(1, len(alive)), 2),
                "with_mother": sum(1 for h in humans if h.mother_id),
                "with_father": sum(1 for h in humans if h.father_id),
                "paired": sum(1 for h in alive if h.spouse_id),
                "by_region": {
                    regions.get(rid) or str(rid): len(group)
                    for rid, group in _group_by(alive, lambda h: h.region_id).items()
                },
            }
            demo_events = list((await s.execute(
                select(EventLog).where(EventLog.event_type == "demography_simulation")
            )).scalars().all())
            births = sum(len((ev.payload or {}).get("births") or []) for ev in demo_events)
            deaths = sum(len((ev.payload or {}).get("deaths") or []) for ev in demo_events)
            conceptions = sum(len((ev.payload or {}).get("conceptions") or []) for ev in demo_events)
            demography.update({
                "birth_events": births,
                "death_events": deaths,
                "conception_events": conceptions,
                "born_in_simulation": sum(1 for h in humans if h.mother_id or h.father_id),
            })

            # --- specialization ---
            professions = Counter((h.profession or "unassigned") for h in alive)
            skill_values = {"foraging": [], "hunting": [], "toolmaking": []}
            top_skill = Counter()
            practice_totals: dict[str, float] = {}
            for h in alive:
                skills = h.skills or {}
                for key in skill_values:
                    val = skills.get(key)
                    if isinstance(val, (int, float)):
                        skill_values[key].append(float(val))
                if skills:
                    best = max(skills.items(), key=lambda kv: kv[1] if isinstance(kv[1], (int, float)) else -1)
                    top_skill[best[0]] += 1
                for key, val in (h.practice or {}).items():
                    if isinstance(val, (int, float)):
                        practice_totals[key] = practice_totals.get(key, 0.0) + float(val)
            specialization = {
                "professions": dict(professions.most_common()),
                "skill_avg": {
                    k: round(sum(v) / len(v), 3) if v else None
                    for k, v in skill_values.items()
                },
                "skill_max": {k: round(max(v), 3) if v else None for k, v in skill_values.items()},
                "top_skill_counts": dict(top_skill.most_common()),
                "practice_hours": {
                    k: round(v / 60.0, 1) for k, v in sorted(practice_totals.items())
                },
            }

            # --- culture / traits ---
            traits = list((await s.execute(select(HumanTrait))).scalars().all())
            trait_counts = Counter((t.category, t.name) for t in traits)
            trait_sources = Counter(t.source for t in traits)
            learners = {t.human_id for t in traits if t.learned_from_human_id}
            teachers = Counter(t.learned_from_human_id for t in traits
                               if t.learned_from_human_id)
            by_region_traits: dict[str, set[tuple[str, str]]] = {}
            human_region = {h.id: regions.get(h.region_id) or str(h.region_id) for h in humans}
            for t in traits:
                reg = human_region.get(t.human_id, "unknown")
                by_region_traits.setdefault(reg, set()).add((t.category, t.name))
            culture = {
                "total_traits": len(traits),
                "distinct_traits": len(trait_counts),
                "by_source": dict(trait_sources),
                "by_category": dict(Counter(t.category for t in traits)),
                "trait_counts": [
                    {"category": c, "name": n, "carriers": count}
                    for (c, n), count in trait_counts.most_common()
                ],
                "learners": len(learners),
                "teachers": len(teachers),
                "top_teachers": teachers.most_common(5),
                "regions_with_traits": len(by_region_traits),
                "distinct_traits_per_region": {
                    reg: len(names) for reg, names in sorted(by_region_traits.items())
                },
            }

            # --- information / libraries ---
            infos = list((await s.execute(select(InformationRecord))).scalars().all())
            libraries = list((await s.execute(select(Library))).scalars().all())
            library_entries = int((await s.execute(
                select(func.count()).select_from(LibraryEntry)
            )).scalar_one())
            information = {
                "records": len(infos),
                "by_kind": dict(Counter(i.kind for i in infos)),
                "by_topic": {
                    f"{k}:{topic}": count
                    for (k, topic), count in Counter(
                        (i.kind, i.topic) for i in infos
                    ).items()
                },
                "rumors_with_provenance": sum(
                    1 for i in infos if i.kind == "rumor" and i.provenance
                ),
                "avg_rumor_confidence": (
                    round(sum(i.confidence for i in infos if i.kind == "rumor")
                          / max(1, sum(1 for i in infos if i.kind == "rumor")), 3)
                    if any(i.kind == "rumor" for i in infos) else None
                ),
                "libraries": len(libraries),
                "library_entries": library_entries,
                "latest_records": [
                    {"kind": i.kind, "topic": i.topic, "title": i.title,
                     "confidence": i.confidence, "minute": i.created_minute}
                    for i in sorted(infos, key=lambda x: x.id, reverse=True)[:8]
                ],
            }

            # --- economy / market ---
            markets = list((await s.execute(select(Market))).scalars().all())
            trades = list((await s.execute(select(MarketTrade))).scalars().all())
            orders = list((await s.execute(select(MarketOrder))).scalars().all())
            agreements = list((await s.execute(select(Agreement))).scalars().all())
            messages = int((await s.execute(
                select(func.count()).select_from(Message)
            )).scalar_one())
            production_goals = int((await s.execute(
                select(func.count()).select_from(ProductionGoal)
            )).scalar_one())
            operations = list((await s.execute(select(ProductionOperation))).scalars().all())
            production = {
                "goals": production_goals,
                "operations": len(operations),
                "operation_status": dict(Counter(o.status for o in operations)),
                "equipment": int((await s.execute(
                    select(func.count()).select_from(EquipmentState)
                )).scalar_one()),
                "warehouses": int((await s.execute(
                    select(func.count()).select_from(Warehouse)
                )).scalar_one()),
                "shipments": int((await s.execute(
                    select(func.count()).select_from(LogisticsShipment)
                )).scalar_one()),
            }
            economy = {
                "markets": [
                    {"resource": m.resource_type, "price": round(m.price, 4),
                     "base_price": round(m.base_price, 4),
                     "volume": round(m.volume or 0.0, 3), "trades": m.trades or 0}
                    for m in markets
                ],
                "market_trades": len(trades),
                "market_trade_volume": round(sum(t.quantity for t in trades), 4),
                "orders_by_status": dict(Counter(o.status for o in orders)),
                "price_points": int((await s.execute(
                    select(func.count()).select_from(MarketPricePoint)
                )).scalar_one()),
                "agreements": len(agreements),
                "messages": messages,
                "production": production,
            }

            # --- ledger / inequality ---
            ledger_kinds = {
                str(kind): int(count) for kind, count in (await s.execute(
                    select(LedgerTransaction.kind, func.count())
                    .group_by(LedgerTransaction.kind)
                )).all()
            }
            # double-entry check: every transaction's entries must sum to zero
            unbalanced = int((await s.execute(
                select(func.count()).select_from(
                    select(LedgerEntry.transaction_id)
                    .group_by(LedgerEntry.transaction_id)
                    .having(func.abs(func.sum(LedgerEntry.amount)) > 1e-4)
                    .subquery()
                )
            )).scalar_one())
            human_ids = {h.id for h in alive}
            accounts = list((await s.execute(
                select(Account).where(Account.owner_type == "human")
            )).scalars().all())
            balances: dict[int, dict[str, float]] = {}
            for acc in accounts:
                if acc.owner_id in human_ids and acc.balance:
                    balances.setdefault(acc.owner_id, {})[acc.resource_type] = acc.balance
            food_keys = ("food", "fish", "wild_game", "grain")
            food_totals = []
            all_totals = []
            for hid in human_ids:
                bal = balances.get(hid, {})
                food_totals.append(sum(v for k, v in bal.items() if k in food_keys))
                all_totals.append(sum(max(0.0, v) for v in bal.values()))
            ledger = {
                "transactions_by_kind": ledger_kinds,
                "unbalanced_transactions": unbalanced,
                "gini_food": _gini(food_totals),
                "gini_total_resources": _gini(all_totals),
                "total_food": round(sum(food_totals), 3),
                "total_water": round(sum(
                    (balances.get(hid, {}) or {}).get("water", 0.0) for hid in human_ids
                ), 3),
                "median_food": round(sorted(food_totals)[len(food_totals) // 2], 3) if food_totals else 0.0,
                "min_food": round(min(food_totals), 3) if food_totals else 0.0,
                "max_food": round(max(food_totals), 3) if food_totals else 0.0,
            }

            events_by_type = {
                str(kind): int(count) for kind, count in (await s.execute(
                    select(EventLog.event_type, func.count()).group_by(EventLog.event_type)
                )).all()
            }
            world_events = {
                str(kind): int(count) for kind, count in (await s.execute(
                    select(WorldEvent.event_type, func.count()).group_by(WorldEvent.event_type)
                )).all()
            }
            return {
                "run_id": run_dir.name,
                "inspected_at": datetime.now(timezone.utc).isoformat(),
                "world_minute": int(sim.world_minute),
                "day": int(sim.world_minute) // MINUTES_PER_DAY,
                "demography": demography,
                "specialization": specialization,
                "culture": culture,
                "information": information,
                "economy": economy,
                "ledger": ledger,
                "event_log_types": events_by_type,
                "world_event_types": world_events,
            }
    finally:
        await engine.dispose()


def _group_by(items, key_fn):
    groups: dict = {}
    for item in items:
        groups.setdefault(key_fn(item), []).append(item)
    return groups


def render_markdown(data: dict) -> str:
    demo = data["demography"]
    spec = data["specialization"]
    cult = data["culture"]
    info = data["information"]
    econ = data["economy"]
    led = data["ledger"]
    lines = [
        f"# Run inspection: {data['run_id']}",
        "",
        f"- world minute **{data['world_minute']}** (day {data['day']})",
        f"- inspected {data['inspected_at']}",
        "",
        "## Demography",
        f"- alive **{demo['alive']}** / total {demo['total_humans']} (dead {demo['dead']})",
        f"- births in simulation {demo['birth_events']} · conceptions {demo['conception_events']} · deaths {demo['death_events']}",
        f"- avg health {demo['avg_health']} · avg hunger {demo['avg_hunger']} · avg age {demo['avg_age']}",
        f"- pairs {demo['paired']} · with mother {demo['with_mother']} · sex {demo['sex']}",
        f"- regions {demo['by_region']}",
        "",
        "## Specialization",
        f"- professions {spec['professions']}",
        f"- skill avg {spec['skill_avg']} · max {spec['skill_max']}",
        f"- top skill per human {spec['top_skill_counts']}",
        f"- practice hours {spec['practice_hours']}",
        "",
        "## Culture",
        f"- {cult['total_traits']} trait records, {cult['distinct_traits']} distinct, sources {cult['by_source']}",
        f"- learners {cult['learners']} · teachers {cult['teachers']} · top teachers {cult['top_teachers']}",
        f"- distinct traits per region {cult['distinct_traits_per_region']}",
        "- traits: " + ", ".join(
            f"{t['category']}/{t['name']}×{t['carriers']}" for t in cult["trait_counts"][:15]
        ),
        "",
        "## Information",
        f"- records {info['records']} by kind {info['by_kind']}",
        f"- rumors with provenance {info['rumors_with_provenance']} · avg rumor confidence {info['avg_rumor_confidence']}",
        f"- libraries {info['libraries']} · entries {info['library_entries']}",
        "- recent: " + "; ".join(
            f"{r['kind']}:{r['topic']} ({r['confidence']})" for r in info["latest_records"]
        ),
        "",
        "## Economy",
        f"- market trades {econ['market_trades']} volume {econ['market_trade_volume']} · orders {econ['orders_by_status']}",
        "- markets: " + "; ".join(
            f"{m['resource']} {m['base_price']}->{m['price']} (vol {m['volume']}, {m['trades']} trades)"
            for m in econ["markets"]
        ),
        f"- agreements {econ['agreements']} · messages {econ['messages']}",
        f"- production {econ['production']}",
        "",
        "## Ledger",
        f"- kinds {led['transactions_by_kind']}",
        f"- unbalanced transactions **{led['unbalanced_transactions']}**",
        f"- gini food {led['gini_food']} · gini total resources {led['gini_total_resources']}",
        f"- food total {led['total_food']} (min {led['min_food']}, median {led['median_food']}, max {led['max_food']}) · water {led['total_water']}",
        "",
        "## Events logged",
        f"- event_logs {data['event_log_types']}",
        f"- world_events {data['world_event_types']}",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", default=str(ROOT / "data" / "runs" / "main"))
    parser.add_argument("--no-write", action="store_true")
    args = parser.parse_args(argv)
    run_dir = Path(args.run_dir).resolve()
    data = asyncio.run(inspect_run(run_dir))
    markdown = render_markdown(data)
    if not args.no_write:
        (run_dir / "inspection.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (run_dir / "inspection.md").write_text(markdown, encoding="utf-8")
    print(markdown)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
