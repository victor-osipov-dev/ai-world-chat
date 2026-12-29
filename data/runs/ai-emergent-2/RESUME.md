# ai-emergent-2 — resumable checkpoint

Committed SQLite snapshot (WAL checkpointed, integrity_check=ok) at:

- **world minute:** 1711080 (**day 1188**)
- **chunks:** 296
- **AI wake turns:** 154 (6219 wake events acknowledged)
- **population:** 17 alive / 36 dead (Amina Koroma 13, Bekele Tadesse 4)
- **ledger:** balanced = true

The run was paused at this exact chunk boundary for the commit. `world.lock`
is intentionally not committed; SQLite WAL/SHM files are ignored because the
WAL was merged into `world.db` before committing.

## Continue

From the repository root, with the normal provider configuration in `.env`
(`LLM_PROVIDER=opencode` by default):

```bash
python scripts/run_decade.py \
  --run-dir data/runs/ai-emergent-2 \
  --days 3650 \
  --chunk-days 4 \
  --wake-every-days 30 \
  --max-wake-turns 30 \
  --max-critical-wake-turns 8 \
  --batch-groups 12
```

If the orchestrator was interrupted while running, a stale `world.lock` may
remain; remove `data/runs/ai-emergent-2/world.lock` before restarting.

For a single manual step instead of the orchestrator:

```bash
python scripts/run_resumable_simulation.py --run-dir data/runs/ai-emergent-2 --status
python scripts/run_resumable_simulation.py --run-dir data/runs/ai-emergent-2 --days 4 --chunk-days 4
python scripts/run_resumable_simulation.py --run-dir data/runs/ai-emergent-2 --process-wakes --max-wake-turns 30
```

Read-only progress dashboard:

```bash
python scripts/run_progress_dashboard.py \
  --run-dir data/runs/ai-emergent-2 \
  --host 127.0.0.1 --port 8765
```
