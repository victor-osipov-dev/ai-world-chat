"""Orchestrate a decade-long resumable run with periodic real-LLM wakes.

Advances the run in fixed chunks, processes pending wake events with the
configured real provider every N simulated days, and records progress so the
process can be restarted without losing the plan.
"""
import argparse
import asyncio
import json
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.run_resumable_simulation import (  # noqa: E402
    MINUTES_PER_DAY, advance_run, process_wakes,
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def atomic_write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--days", type=int, default=3650)
    parser.add_argument("--chunk-days", type=int, default=30)
    parser.add_argument("--wake-every-days", type=int, default=30)
    parser.add_argument("--max-wake-turns", type=int, default=30)
    parser.add_argument("--max-critical-wake-turns", type=int, default=8)
    parser.add_argument("--batch-groups", type=int, default=12)
    args = parser.parse_args()

    run_dir = Path(args.run_dir).resolve()
    log_path = run_dir / "decade_run.log"
    plan_path = run_dir / "decade_plan.json"

    def log(message: str) -> None:
        line = f"[{now_iso()}] {message}"
        print(line, flush=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    state_path = run_dir / "state.json"
    if not state_path.exists():
        log(f"ERROR: no state.json in {run_dir}")
        return 1
    state = json.loads(state_path.read_text(encoding="utf-8"))

    if plan_path.exists():
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
    else:
        start_minute = int(state["world_minute"])
        plan = {
            "run_id": state.get("run_id", run_dir.name),
            "start_minute": start_minute,
            "target_minute": start_minute + args.days * MINUTES_PER_DAY,
            "days": args.days,
            "chunk_days": args.chunk_days,
            "wake_every_days": args.wake_every_days,
            "last_wake_minute": start_minute,
            "created_at": now_iso(),
            "updated_at": now_iso(),
        }
        atomic_write_json(plan_path, plan)

    log(
        f"START run={plan['run_id']} days={plan['days']} "
        f"start_minute={plan['start_minute']} target_minute={plan['target_minute']} "
        f"chunk_days={plan['chunk_days']} wake_every_days={plan['wake_every_days']}"
    )

    async def orchestrator() -> None:
        while True:
            state = json.loads(state_path.read_text(encoding="utf-8"))
            current = int(state["world_minute"])
            target = int(plan["target_minute"])
            if current >= target:
                break
            remaining = target - current
            step_days = min(int(plan["chunk_days"]), remaining // MINUTES_PER_DAY)
            if step_days <= 0:
                break
            log(f"ADVANCE {step_days}d from minute {current} (remaining {remaining // MINUTES_PER_DAY}d)")
            started = time.monotonic()
            try:
                state = await advance_run(
                    run_dir, days=step_days, chunk_days=step_days
                )
            except Exception:
                log("ERROR advance_run:\n" + traceback.format_exc())
                await asyncio.sleep(30)
                continue
            current = int(state["world_minute"])
            log(
                f"ADVANCED to minute {current} (day {current // MINUTES_PER_DAY}, "
                f"{(current - plan['start_minute']) // MINUTES_PER_DAY}d elapsed) "
                f"in {time.monotonic() - started:.1f}s"
            )

            last_wake = int(plan.get("last_wake_minute") or plan["start_minute"])
            wake_due = (
                current - last_wake >= int(plan["wake_every_days"]) * MINUTES_PER_DAY
                or current >= target
            )
            if wake_due:
                log("WAKES process pending queue with real LLM controllers")
                wstarted = time.monotonic()
                try:
                    wake = await process_wakes(
                        run_dir,
                        max_turns=args.max_wake_turns,
                        batch_groups=args.batch_groups,
                    )
                except Exception:
                    log("ERROR process_wakes:\n" + traceback.format_exc())
                    await asyncio.sleep(15)
                    continue
                failed = sum(
                    1 for row in (wake.get("results") or [])
                    if row.get("status") != "ok"
                )
                log(
                    f"WAKES done provider={wake.get('provider')} model={wake.get('model')} "
                    f"turns={wake.get('turns')} acked={wake.get('events_acknowledged')} "
                    f"pending {wake.get('pending_before')}->{wake.get('pending_after')} "
                    f"failed_turns={failed} in {time.monotonic() - wstarted:.1f}s"
                )
                plan["last_wake_minute"] = current
                plan["updated_at"] = now_iso()
                atomic_write_json(plan_path, plan)
            else:
                # Event-driven critical reaction: deaths, severe hunger/health,
                # broken equipment, defaults/breaches wake controllers now
                # instead of waiting for the next strategic checkpoint.
                wstarted = time.monotonic()
                try:
                    critical = await process_wakes(
                        run_dir,
                        max_turns=args.max_critical_wake_turns,
                        batch_groups=args.batch_groups,
                        critical_only=True,
                    )
                except Exception:
                    log("ERROR process_critical_wakes:\n" + traceback.format_exc())
                    await asyncio.sleep(10)
                    critical = None
                if critical and (
                    critical.get("turns")
                    or critical.get("critical_pending_before")
                ):
                    failed = sum(
                        1 for row in (critical.get("results") or [])
                        if row.get("status") != "ok"
                    )
                    log(
                        f"CRITICAL_WAKES done provider={critical.get('provider')} "
                        f"turns={critical.get('turns')} "
                        f"acked={critical.get('events_acknowledged')} "
                        f"critical {critical.get('critical_pending_before')}->"
                        f"{critical.get('critical_pending_after')} "
                        f"pending {critical.get('pending_before')}->"
                        f"{critical.get('pending_after')} "
                        f"failed_turns={failed} in {time.monotonic() - wstarted:.1f}s"
                    )

        log("DONE all simulated days completed")

    try:
        asyncio.run(orchestrator())
    except KeyboardInterrupt:
        log("INTERRUPTED")
        return 130
    except Exception:
        log("FATAL:\n" + traceback.format_exc())
        return 1

    final_state = json.loads(state_path.read_text(encoding="utf-8"))
    log(
        "FINAL world_minute={} (day {}) chunks={} wake_turns={} wakes_processed={}".format(
            final_state.get("world_minute"),
            int(final_state.get("world_minute") or 0) // MINUTES_PER_DAY,
            final_state.get("chunk_count"),
            final_state.get("wake_turns"),
            final_state.get("wakes_processed"),
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
