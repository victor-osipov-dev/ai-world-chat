"""Run isolated population-scaling experiments (2..100 humans per controller).

Each configuration creates a fresh temporary database seeded from the real
Omo Kibish atlas, advances the simulation without LLM calls (routine economy
through the ledger), then reports survival, health, resource inequality,
trade/travel activity and conservation metrics.

Usage (from the project root):
    python scripts/run_population_experiment.py
    python scripts/run_population_experiment.py --sizes 2,10,50,100 --days 14 --agents 2
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.experiment_service import run_population_experiment  # noqa: E402


def _summary_row(result: dict) -> dict:
    m = result["metrics"]
    pop = m["population"]
    ineq = m["inequality"]
    econ = m["economy"]
    contracts = m["contracts"]
    mobility = m["mobility"]
    return {
        "pool_size": result["config"]["pool_size_per_controller"],
        "agents": result["config"]["agent_count"],
        "total_humans": result["config"]["total_humans"],
        "days": result["config"]["days"],
        "alive": pop["alive"],
        "dead": pop["dead"],
        "survival_rate": pop["survival_rate"],
        "avg_health": pop["avg_health"],
        "avg_hunger": pop["avg_hunger"],
        "food_total": m["resources"]["human_food_total"],
        "water_total": m["resources"]["human_water_total"],
        "gini_food": ineq["gini_food"],
        "gini_water": ineq["gini_water"],
        "gini_resources": ineq["gini_total_resources"],
        "transactions": econ["transactions_total"],
        "trades_completed": contracts["trades"]["completed"],
        "journeys_arrived": mobility["arrived"],
        "balanced": m["conservation"]["balanced"],
        "duration_s": result["duration_seconds"],
    }


def _markdown(rows: list[dict], days: int, agents: int) -> str:
    headers = [
        "humans/controller", "agents", "total humans", "alive", "survival",
        "avg health", "avg hunger", "food total", "gini food", "gini water",
        "transactions", "balanced", "time (s)",
    ]
    lines = [
        f"# Population experiment ({days} days, {agents} controller(s) per run)",
        "",
        "| " + " | ".join(headers) + " |",
        "|" + "|".join(["---"] * len(headers)) + "|",
    ]
    for r in rows:
        lines.append("| " + " | ".join(str(x) for x in [
            r["pool_size"], r["agents"], r["total_humans"], r["alive"], r["survival_rate"],
            r["avg_health"], r["avg_hunger"], r["food_total"], r["gini_food"],
            r["gini_water"], r["transactions"], r["balanced"], r["duration_s"],
        ]) + " |")
    lines.append("")
    lines.append(
        "Notes: experiments are isolated fresh worlds starting at Omo Kibish; "
        "humans follow the default routine schedule without LLM decisions; "
        "added population beyond the curated roster is provisioned from real "
        "local deposits through the double-entry ledger."
    )
    return "\n".join(lines) + "\n"


async def _main(args: argparse.Namespace) -> int:
    sizes = [int(s.strip()) for s in args.sizes.split(",") if s.strip()]
    results = []
    for size in sizes:
        print(f"Running experiment: {size} humans/controller, {args.agents} controller(s), {args.days} day(s)...",
              flush=True)
        result = await run_population_experiment(
            pool_size=size, days=args.days, agent_count=args.agents, random_seed=args.seed,
        )
        results.append(result)
        row = _summary_row(result)
        print(
            f"  -> alive {row['alive']}/{row['total_humans']} (survival {row['survival_rate']}), "
            f"health {row['avg_health']}, food {row['food_total']}, "
            f"gini food {row['gini_food']}, balanced={row['balanced']}, {row['duration_s']}s",
            flush=True,
        )

    rows = [_summary_row(r) for r in results]
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "days": args.days,
        "agents": args.agents,
        "random_seed": args.seed,
        "summary": rows,
        "results": results,
    }
    if args.output:
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Saved JSON report: {out}")
    md = _markdown(rows, args.days, args.agents)
    if args.markdown:
        md_path = Path(args.markdown)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(md, encoding="utf-8")
        print(f"Saved Markdown report: {md_path}")
    else:
        print()
        print(md)
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", default="2,5,10,25,50,100")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--agents", type=int, default=1)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--output", default="data/experiments/pool_experiment.json")
    parser.add_argument("--markdown", default="data/experiments/pool_experiment.md")
    raise SystemExit(asyncio.run(_main(parser.parse_args())))
