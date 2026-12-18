"""Compare what-if scenarios against the baseline on identical fresh worlds.

Each scenario runs twice (baseline and variant) with the same pool size and
random seed, without LLM calls: routine economy, demography and the ledger
decide the outcome. Results are saved as JSON and Markdown.

Usage (from the project root):
    python scripts/run_scenario_experiment.py
    python scripts/run_scenario_experiment.py --scenarios birth_rate_minimum,high_mortality --days 30 --pool 10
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

from app.services.experiment_service import run_scenario_experiment  # noqa: E402


def _markdown(rows: list[dict]) -> str:
    headers = [
        "scenario", "alive base", "alive variant", "births", "deaths",
        "avg age", "survival", "food price base→variant", "active news",
        "androids", "effective workers", "android produced", "ledger balanced",
    ]
    lines = [
        "# Scenario experiments",
        "",
        "| " + " | ".join(headers) + " |",
        "|" + "|".join(["---"] * len(headers)) + "|",
    ]
    for row in rows:
        lines.append("| " + " | ".join(str(x) for x in [
            row["scenario"], row["alive_baseline"], row["alive_variant"],
            row["births_variant"], row["deaths_variant"], row["avg_age_variant"],
            row["survival_variant"],
            f"{row['price_food_baseline']}→{row['price_food_variant']}",
            row["active_news_variant"], row["androids_variant"],
            row["effective_workers_variant"], row["android_produced_variant"],
            row["balanced"],
        ]) + " |")
    lines.append("")
    lines.append(
        "Notes: baseline and variant are separate fresh worlds with the same "
        "seed and pool size; the variant applies the scenario knobs "
        "(fertility/mortality/gestation/market news). No resource is minted: "
        "births are provisioned from local deposits through the double-entry ledger."
    )
    return "\n".join(lines) + "\n"


async def _main(args: argparse.Namespace) -> int:
    scenarios = [s.strip() for s in args.scenarios.split(",") if s.strip()]
    if args.settings_file:
        settings_override = json.loads(
            Path(args.settings_file).read_text(encoding="utf-8")
        )
    else:
        settings_override = json.loads(args.settings) if args.settings else None
    summaries: list[dict] = []
    reports: list[dict] = []
    for name in scenarios:
        print(f"Running scenario {name}: {args.days} day(s), pool {args.pool}, "
              f"{args.agents} controller(s)...", flush=True)
        report = await run_scenario_experiment(
            name, days=args.days, agent_count=args.agents,
            random_seed=args.seed, pool_size=args.pool,
            settings_override=settings_override,
        )
        baseline, variant = report["baseline"], report["variant"]
        row = {
            "scenario": name,
            "alive_baseline": baseline["alive"],
            "alive_variant": variant["alive"],
            "births_variant": variant["births"],
            "deaths_variant": variant["deaths"],
            "avg_age_variant": variant["avg_age"],
            "survival_variant": variant["survival_rate"],
            "price_food_baseline": baseline.get("price_food"),
            "price_food_variant": variant.get("price_food"),
            "active_news_variant": variant.get("active_news"),
            "androids_variant": variant.get("androids"),
            "effective_workers_variant": variant.get("effective_workers"),
            "android_produced_variant": variant.get("android_produced"),
            "balanced": variant["ledger_balanced"] and baseline["ledger_balanced"],
            "delta": report["delta"],
            "duration_seconds": round(
                report["runs"]["baseline"]["duration_seconds"]
                + report["runs"]["variant"]["duration_seconds"], 2,
            ),
        }
        summaries.append(row)
        reports.append({
            "scenario": name,
            "config": report["config"],
            "baseline": baseline,
            "variant": variant,
            "delta": report["delta"],
        })
        print(
            f"  -> alive {row['alive_baseline']} -> {row['alive_variant']}, "
            f"births {row['births_variant']}, deaths {row['deaths_variant']}, "
            f"balanced={row['balanced']}, {row['duration_seconds']}s",
            flush=True,
        )

    full = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "days": args.days,
        "agents": args.agents,
        "pool_size": args.pool,
        "random_seed": args.seed,
        "settings_override": settings_override,
        "summary": summaries,
        "scenarios": reports,
    }
    if args.output:
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(full, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Saved JSON report: {out}")
    md = _markdown(summaries)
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
    parser.add_argument("--scenarios", default="baseline,birth_rate_minimum,high_mortality")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--agents", type=int, default=1)
    parser.add_argument("--pool", type=int, default=12)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--settings", default="",
                        help="JSON scenario settings applied to every variant, e.g. "
                             "'{\"demography.fertility_multiplier\": 0.01}'")
    parser.add_argument("--settings-file", default="",
                        help="Path to a JSON file with scenario settings (PowerShell-safe)")
    parser.add_argument("--output", default="data/experiments/scenario_experiment.json")
    parser.add_argument("--markdown", default="data/experiments/scenario_experiment.md")
    raise SystemExit(asyncio.run(_main(parser.parse_args())))
