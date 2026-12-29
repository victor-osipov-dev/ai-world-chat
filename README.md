# AI Communication World v0.1

Experimental AI society where agents communicate, negotiate, and create programs.

## Quick Start

1. Install dependencies:
```bash
pip install -r requirements.txt
```

2. (Optional) Place your GGUF model in `models/` directory

3. Run the server:
```bash
python run.py
```

4. Open http://localhost:8000 in your browser

## Architecture

```
┌─────────────────────────────────────┐
│           Web Panel (HTML)          │
└─────────────────────────────────────┘
                 │
┌─────────────────────────────────────┐
│          FastAPI Backend            │
└─────────────────────────────────────┘
                 │
┌─────────────────────────────────────┐
│   Agent Service │ Chat Service      │
│   Program Svc   │ Agreement Svc     │
│   World Svc     │ Ledger Svc        │
│   Demography    │ Scenario Service  │
│   Market Svc    │ Event Journal Svc │
│   Scheduler     │ Production Svc    │
│   Parameters    │ LLM Service       │
└─────────────────────────────────────┘
                 │
┌─────────────────────────────────────┐
│            SQLite Database          │
└─────────────────────────────────────┘
```

## API Endpoints

### Agents
- `GET /api/agents` - List all agents
- `POST /api/agents` - Create new agent
- `GET /api/agents/{id}` - Get agent details (including its two personal goals)
- `GET /api/agents/{id}/goals` - The agent's diagnostic goals (`survival`, `realism`) with live progress (`?evaluate=false` to skip re-scoring)
- `POST /api/agents/{id}/goals/evaluate` - Re-score both goals from the current simulation state
- `POST /api/agents/{id}/goals/focus` - Set a goal's strategic focus (body: `{"kind": "survival", "focus": "Store water"}`; empty focus clears it)
- `POST /api/agents/{id}/wake` - Wake agent (one turn)

### Chat
- `GET /api/messages` - Get messages
- `POST /api/messages` - Send message

### Programs
- `GET /api/programs` - List programs
- `POST /api/programs` - Create program

### Agreements
- `GET /api/agreements` - List agreements
- `POST /api/agreements` - Create agreement
- `POST /api/agreements/{id}/join` - Join agreement

### Scheduler
- `GET /api/scheduler/stats` - Get statistics
- `POST /api/scheduler/tick` - Execute one tick (advances simulation clock)
- `POST /api/scheduler/start` - Start scheduler
- `POST /api/scheduler/stop` - Stop scheduler

### World (real geography + simulation clock)
- `GET /api/world/state` - Simulation time, origin, regions, deposits, humans, conservation audit
- `POST /api/world/advance` - Advance simulation clock (body: `{"minutes": 60}`)
- `GET /api/world/humans` - List humans (optional `controller_agent_id`)
- `GET /api/world/map?layer=land|land_110m|lakes|rivers|countries` - Natural Earth GeoJSON layers
- `GET /api/world/ledger/audit` - Double-entry resource conservation audit
- `GET /api/programs/{id}/versions` - Immutable program version history
- `GET /api/programs/{id}/versions/diff?from_version=&to_version=` - Unified diff between two versions (default: previous → latest; `to_version=1` compares against an empty file)
- `POST /api/programs/{id}/versions/{version}/rollback` - Roll back as a new version
- `POST /api/programs/{id}/versions/{version}/sign` - Sign (approve) one exact version (body: `{"agent_id": 1, "note": "..."}`; idempotent)
- `GET /api/programs/{id}/versions/{version}/signatures` - Signatures of one version, with signer names
- `GET /api/programs/{id}/signatures/verify?version=` - Re-verify signatures against the stored snapshots (detects drift/forgery)
- `GET /api/system/migrations` - Schema migration status (applied/pending versions)
- `GET /api/system/parameters` - Every simulation parameter with its unit and real-world source (optional `?group=physiology`)
- `GET /api/world/agreements` - List agreements, ledger-backed loans, trades and program contracts
- `POST /api/world/agreements/loan` - Propose a loan between two simulated humans (optional `collateral_resource`, `collateral_amount`, `grace_hours`)
- `POST /api/world/agreements/trade` - Propose a spot trade (resource for resource) between two humans
- `POST /api/world/agreements/contract` - Propose a program contract (body: `{"creator_agent_id": 1, "program_id": 2, "parties": ["Aya", "Mala"], "title": "...", "params": {...}}`)
- `POST /api/world/agreements/{id}/sign` - Sign a proposed loan/trade/program contract (executes when all parties signed)
- `POST /api/world/agreements/{id}/repay` - Repay an active/overdue loan (releases collateral from escrow)
- `POST /api/world/agreements/{id}/execute` - Retry a failed program contract after fixing its program
- `POST /api/world/travel` - Send a human to another region (body: `{"human_id": 1, "region": "lake_victoria"}`)
- `GET /api/world/metrics` - Population, inequality (Gini), economy, contracts, mobility, institutions, personal goals and conservation metrics
- `GET /api/world/personal-goals` - Fresh survival + realism scores for every controller (progress bars in the UI)
- `GET /api/world/demography` - Age structure, births, deaths and pregnancies
- `GET /api/world/scenarios` - What-if presets and every configurable scenario setting
- `GET /api/world/settings` / `POST /api/world/settings` - Read or change scenario knobs (body: `{"changes": {"demography.fertility_multiplier": 0.01}}`)
- `POST /api/world/settings/reset` - Remove overrides and return to defaults
- `POST /api/world/scenarios/{name}/run` - Compare a preset against the baseline on two isolated fresh worlds (body: `{"days": 7, "agent_count": 1, "pool_size": 5, "random_seed": 42}`)
- `GET /api/world/markets` - Market prices, change vs base, volume, trades, open orders, active news, recent trades
- `GET /api/world/markets/{resource}/history` - Recorded price points with their cause (`news`/`orders`/`tick`)
- `POST /api/world/markets/orders` - Place a limit order (body: `{"agent_id": 1, "human_id": 1, "resource": "water", "side": "sell", "quantity": 1, "limit_price": 1.5}`)
- `POST /api/world/markets/orders/{id}/cancel` - Cancel an open order and release its escrow (body: `{"agent_id": 1}`)
- `GET /api/world/news` / `POST /api/world/news` - List or publish news (body: `{"headline": "...", "resource_type": "food", "sentiment": -1, "magnitude": -0.3, "expires_days": 7}`)
- `GET /api/world/equipment` - Per-unit equipment condition (0-100), `unit_index`/`unit_key`, status, wear/use counts, breakdowns, repairs and service timestamps (optional `?controller_agent_id=`)
- `GET /api/world/thermodynamics` - Explicit gas-species inventory, BOF carbon/off-gas/mass balance, calcination heat demand and air-separation gas accounting, plus fuel-gas mixture compositions/LHV, sensible-heat furnace balances at a nominal efficiency and heat-recovery potential
- `GET /api/world/events` - Controller event journal with `pending`/`processed`/`all` filter, event type, pagination, pending/processed totals, pending counts by event type/priority and time span (omit `controller_agent_id` for all controllers); events expose `priority`/`priority_label`/`dedup_key`
- `GET /api/world/events/queue` - Priority/deduplicated pending queue grouped by entity (controller, event type, dedup key) with occurrence counts, minute spans, omitted-group summary and priority/entity breakdowns
- `GET /api/world/events/stream` - Server-Sent Events stream pushing the grouped pending queue (`text/event-stream`) to the UI journal
- `POST /api/world/events/ack` - Acknowledge pending controller events (body: `{"controller_agent_id": 1, "event_ids": [1, 2]}` or `{"up_to_minute": 1200}`; omitted filters acknowledge all pending for that controller)
- `GET /api/world/logistics` - Carrying capacities, regional warehouses, logistics shipments, in-transit custody balances (optional `?controller_agent_id=&status=&limit=`)
- `GET /api/world/warehouses` / `GET /api/world/shipments` - Warehouse stock by region or shipment trips/legs with porter, vehicle, `leg_index`/`legs_total`/`route_id`/`route_regions`, departure/arrival and custody state
- `GET /api/world/culture` / `GET /api/world/culture/humans/{human_id}` - Emergent professions, practice hours, cultural trait distribution and per-human trait provenance (who learned what from whom and when)
- `GET /api/world/information` - In-world observations, rumor testimony (origin/provenance chain, decayed confidence), research syntheses and per-kind metrics (filters: `controller_agent_id`, `kind`, `region_id`, `topic`, `library_id`, `limit`)
- `POST /api/world/information/observe` / `POST /api/world/information/rumor` / `POST /api/world/information/research` - Record an observation of real regional state, relay hearsay testimony (requires co-location or a carrier in another region), or aggregate accessible records into a research synthesis without inventing measurements
- `GET/POST /api/world/libraries` / `GET /api/world/libraries/{id}/records` / `POST /api/world/libraries/{id}/archive` - Ledger-material-backed community libraries: catalog archived records and archive one or all local observations/rumors/research
- `GET /api/world/personal-goals/weights` - Registered personal-goal weight vectors with normalization, endpoint and monotone evidence-saturation calibration checks
- `GET /api/world/equipment/reliability` - Reference-vs-observed equipment reliability calibration (uses, failures, repairs, normalized wear and calibration ratio per tracked type)
- `GET /api/world/terrain` - Terrain classes and registered rolling-resistance multipliers for all real regions
- `POST /api/world/warehouses/terms` - Configure regional warehouse ownership/stewardship (`controller` or `human`) and storage/handling/insurance fee terms
- `GET /api/world/logistics/economics` - Ledger totals for porter/teamster wages, warehouse handling/storage/insurance fees, spoilage losses and pack-animal feed
- `GET /api/world/production/processes` - Scientific process registry with validation and mass balances
- `GET /api/world/production/processes/{id}` - One process definition with inputs/outputs, limits, sources and mass balance
- `GET /api/world/production/actions?kind=&detail=coarse|fine` - Atomic operation vocabulary and hybrid-depth expansion
- `POST /api/world/production/goals` - Plan a production goal into an AND/OR dependency graph and completeness report (body: `{"controller_agent_id": 1, "output_resource": "shovel", "quantity": 1, "unit": "piece", "requirements": {"handle_material": "ash"}, "verification": ["functional_ok"]}`)
- `GET /api/world/production/goals` / `GET /api/world/production/goals/{id}` - List or inspect goals with nodes, typed edges, operations and report
- `GET /api/world/production/goals/{id}/report` - Objective completeness report against live world state (design/resources/readiness/research/logistics/production/verification)
- `POST /api/world/production/goals/{id}/execute` - Execute concrete atomic instructions through the simulator; products/byproducts are credited only with process provenance
- `POST /api/world/production/goals/{id}/schedule` - Schedule all operations on the simulation clock as a dependency DAG (independent branches run in parallel) with per-human work blocks (`{"start_minute": ...}` optional); progress then happens autonomously during `POST /api/world/advance`, including automatic recovery (reschedule on actor loss, replan on input deficit)
- `POST /api/world/agreements/production` - Propose a delegated production contract (client human, supplier controller, product spec, deadline, optional escrow payment); supplier signs via `POST /api/world/agreements/{id}/sign`
- `POST /api/world/pool` - Grow a controller's living human pool (body: `{"agent_id": 1, "size": 25}`, 2–100); newcomers are provisioned from local deposits via the ledger
- `GET /api/llm/status` - Active LLM provider (local or `jcode`) and availability

Advancing the clock also resolves routine actions automatically (sleep, eating, drinking,
foraging, hunting, travel, health), completes human journeys, and enforces loans: due loans
become overdue, and after the grace period (`LOAN_GRACE_HOURS`, default 24) a defaulted loan
seizes escrowed collateral to the lender, collects the borrower's remaining holdings of the loan
resource up to the amount due, records any shortfall, and wakes both controllers.

Programs receive a read-only world snapshot through the `world_api` module (`world_api.data()`,
`world_api.my_humans()`, ...) and can queue ledger-backed transfers with
`world_api.transfer(from_human, to_human, resource, amount, reason)`. Transfers are validated and
executed only for humans controlled by the agent running the program. When a program runs as a
program contract, `world_api.contract()` returns its agreement id, title, params and signed
parties, and transfers may only come from those parties.

On startup `init_db()` creates missing tables and then runs the lightweight migrations in
`app/core/migrator.py` (ordered, idempotent, recorded in `schema_migrations`, including composite
indexes for hot simulation queries). The migrator ships helpers for harder SQLite changes:
`add_column_if_missing`, `rename_column_if_exists`, `drop_column_if_exists` and `rebuild_table`
(recreate a table with a new schema while copying mapped rows, optionally filtered). Migration 4
(`equipment_per_unit`) rebuilds `equipment_states` into per-unit rows, preserving legacy records as
unit #1; migration 5 (`drop_androids`) removes the retired `androids` table from existing databases
while leaving ledger history intact; migration 6 (`logistics_multileg_columns`) adds shipment
`leg_index`/`legs_total`/`route_id` columns and their index to existing databases. Each version
of a program is an immutable snapshot; the dashboard's **Versions** button lists snapshots,
shows the unified diff of each change and lets the selected agent sign a version. A signature
binds the agent to that exact snapshot digest and can be re-verified later
(`/api/programs/{id}/signatures/verify`), so changed or forged content is detected.

### Population experiments (2–100 humans per controller)

Set `SEED_POOL_SIZE=25` in `.env` for a fresh world so every active controller starts
with 25 humans (2–100), or grow a live pool via `POST /api/world/pool` / the UI form.

Run isolated fresh-world experiments across pool sizes (routine economy without LLM calls):

```bash
python scripts/run_population_experiment.py --sizes 2,5,10,25,50,100 --days 7 --agents 1
```

Reports are written to `data/experiments/pool_experiment.json` and `.md` (survival,
health, food/water totals, Gini inequality, transactions, conservation).

### Demography and what-if scenarios

Humans age from their exact birth minute, die from an age-dependent mortality curve,
conceive when a living, healthy adult pair shares a region, carry a pregnancy in
`strategic_plan.pregnancy`, and give birth to a child that inherits the mother's
controller, health and skills. Every birth goes through `WorldService.spawn_human`,
so it is provisioned from local deposits via the double-entry ledger - no resource is
ever minted.

Children record their biological mother and father, and conceiving pairs form a
pair-bond (`mother_id`, `father_id`, `spouse_id` on `humans`, added to existing
databases by migration 3). Close kin (shared parent, parent/child) never conceive.
The metrics include a `family` block (couples, partnered adults, births with known
parents, distinct mothers, average children per mother, largest sibship, orphans).

Scenario knobs are stored in `world_settings` and validated by `ScenarioService`
(`demography.fertility_multiplier`, `demography.mortality_multiplier`,
`demography.gestation_days`, ages, health threshold, ...). Presets include
`baseline`, `birth_rate_minimum` (fertility 0.01), `population_boom`,
`high_mortality` (10x), `rapid_generations` (30-day gestation lab shortcut) and
`market_news` (news delivered to agents).

Compare a scenario against the baseline on identical fresh worlds:

```bash
python scripts/run_scenario_experiment.py --scenarios birth_rate_minimum,high_mortality --days 30 --pool 10
# PowerShell-safe custom settings:
python scripts/run_scenario_experiment.py --scenarios baseline --days 7 --pool 2 --settings-file my_settings.json
```

Reports are written to `data/experiments/scenario_experiment.json` and `.md`; both
runs use the same random seed and pool size, so deltas come only from the scenario.
The dashboard's "Scenario experiment (what-if)" control does the same through the API.
The `market_news` preset publishes deterministic news (a drought and a fishing
discovery) at the start of the variant run.

### Markets and news

The market is a barter limit-order book: each market trades one resource against a
numeraire (for example water priced in food). Placing an order locks the offered
resource in a `market_escrow` account; matching transfers both legs through the
ledger (`market_trade`), refunds any price improvement to the buyer, and
cancellation releases the escrow. No resource is minted.

Prices are emergent, not computed from news: after a trade the price is the last
executed trade price; before any trade it is the midpoint of the best bid/ask (or
the only side), otherwise the base price. News is information for the agents (and
is recorded with the prices at publication), and it can target one resource or the
whole market and expires after a number of days. Only the orders and trades that
agents decide to place move the market - there is no "news → price" formula.

```bash
# Deliver a news shock to two identical fresh worlds (prices stay equal
# without agent decisions; the report shows the active news)
python scripts/run_scenario_experiment.py --scenarios market_news --days 1 --pool 2
```

Agents see the headlines in their prompt and trade with the `[[ORDER: ...]]` marker
(or publish more news with `[[NEWS: ...]]`); the dashboard shows prices, trades and
active news. A real order moves the quote: for example a buy order for 1 water at
price 2 moves the water quote from 0.6 to 2.0, and the next match executes at the
resting order's price.

Agent markers for the simulation: `[[PLAN: name | plan]]`,
`[[TIME_PLAN: name | sleep=8, foraging=8, ...]]`, `[[MOVE: name | region]]`,
`[[TRADE: from=...; give=...; amount=...; to=...; receive=...; receive_amount=...]]`,
`[[LOAN: lender=...; borrower=...; resource=...; amount=...; due_hours=...; interest=...; collateral_resource=...; collateral_amount=...; grace_hours=...]]`,
`[[CONTRACT: program_id=...; parties=A, B; title=...; key=value...]]`,
`[[SIGN: id]]`, `[[REPAY: id]]`, `[[FOCUS: survival|realism | short strategy]]`,
`[[ORDER: human | side=buy|sell; resource=water; quantity=1; price=1.5]]`,
`[[NEWS: headline | resource=food; sentiment=-0.6; magnitude=-0.3; expires_days=7]]`,
`[[PRODUCE: title | output=shovel; quantity=1; unit=piece; requirements=handle_material=ash, blade_size_mm=200x280x2; verify=functional_ok]]`,
`[[DELEGATE: title | client=Aya; supplier=2; output=stone_axe; quantity=1; unit=piece; requirements=handle_length_m=0.45, edge=sharp; verify=edge_sharp; deadline_hours=168; payment_resource=fish; payment_amount=2]]`.

## Production goals, dependency graph and execution

A production goal is validated against the nine-section `TaskSpec` standard
(`app/core/task_spec.py`): goal, result requirements, inputs, preconditions,
operations, actors, physical constraints, outputs and verification. Incomplete
orders (missing quantity, unit, requirements or verification) are rejected with
the list of undefined parameters.

`ProductionService` recursively decomposes the goal through verified processes
from the scientific registry (`app/core/process_registry.py` and
`app/core/processes_shovel.py`) into a directed AND/OR graph:

- input/equipment requirement groups are ANDed; alternatives inside a group are
  ORed, and rejected alternatives stay in the graph with their reasons;
- shared products/processes are represented once (one forge hearth serves blade
  and rivet; one hammerstone serves both knapping operations);
- natural deposits are the bootstrap boundary; distant deposits become explicit
  `transport_material` logistics tasks (one porter walks a round trip at
  5 km/h × 6 h/day); unknown data (e.g. ore grade) becomes an explicit
  `research_assay` task with a physical assay model instead of a guessed
  coefficient;
- every process has a concrete nine-section task spec and atomic operations from
  the 35-action vocabulary across 15 categories (hybrid `coarse`/`fine` depth);
- process definitions record scientific/technical sources, limits, quality
  controls, confidence and a verified mass balance; unverified hypotheses are
  never selected.

Operations separate elapsed time from direct human labour (e.g. air-drying an
ash handle takes 270 days elapsed with only 10 minutes of supervision). Large
operations can use a crew: qualified living humans split the labour hours
according to their competencies and available energy. Execution consumes inputs
and credits outputs/byproducts through ledger transactions of kind `production`
carrying `process_id` and the consumed input transaction ids; the audit reports
`unproven_production` and any imbalance. The agent marker `[[PRODUCE: ...]]`
commissions a goal from a normal LLM turn.

The steel bayonet-shovel chain (`app/core/processes_shovel.py` +
`app/core/processes_heavy.py`) has two documented routes: a bootstrap route
(manual ore beneficiation, charcoal from wood in an earth clamp, clay-and-stone
bloomery, forging/hardening/tempering, stone-axe ash-handle woodworking with
270-day air drying, linseed-oil pressing/coating, rivet forging, assembly) and
a modern industrial BF-BOF route (coking, lime calcination, blast furnace, BOF,
continuous casting + hot rolling, industrial blanking/heat treatment, steel-saw
cutting and oil pressing). Every industrial machine — coke oven, lime kiln,
blast furnace, BOF converter, caster/rolling mill, oxygen plant, press/shear,
heat-treatment furnace, forge furnace, rivet hammer, wood lathe, oil press,
crusher, blower, power hammer — is now built by its own ledgered construction
process from clay, cobble and bloom iron (`processes_heavy.py`); oxygen comes
from atmospheric air extraction + air separation in a built oxygen plant.
Requests may specify `route=industrial` (or `high_tech`/`modern`) to select the
higher-tech reachable processes/equipment, or `route=bootstrap` to prefer
low-tech options; by default the registry order (bootstrap-first) is kept. No
factory or tool is ever created for free.

Demo runs (isolated fresh temp worlds):

```bash
python scripts/run_production_demo.py          # stone axe: plan + verified execution
python scripts/run_shovel_demo.py              # steel shovel: bootstrap vs industrial route
python scripts/run_parallel_recovery_demo.py   # parallel DAG + research/logistics + recovery
python scripts/run_breakdown_repair_demo.py    # equipment wear, breakdown, ledgered repair
python scripts/run_event_awareness_demo.py     # production/equipment events in agent prompt
python scripts/run_industrial_chain_demo.py    # closed machinery + BF-BOF oxygen steel route
python scripts/run_per_unit_equipment_demo.py  # per-unit wear, second furnace, repair #1 only
python scripts/run_logistics_demo.py           # capacity, hand cart, in-transit custody, warehouses
python scripts/run_llm_breakdown_wake.py       # real OpenCode Go breakdown -> wake -> action
python scripts/run_llm_decision_quality.py     # real LLM strategic decision benchmark
python scripts/run_staged_logistics_demo.py    # Stage 29 staged multi-leg logistics
```

The current seed has 53 real deposits (including the local atmosphere source
`air` at Omo Kibish), so the baseline genesis count with 12 seed humans is
53 + 12*3 = 89. Results are written to `data/experiments/production_demo.{json,md}`
and `data/experiments/shovel_demo.{json,md}`. Latest shovel run (now with the
atmosphere source; baseline 89): from scratch the plan has 99 nodes / 124 edges /
29 processes and reports `feasible=True` with 67 operations (one executable
ore-grade research assay + four executable transport tasks); the parallel
schedule has 651 work blocks and peaks at 8 concurrent operations; processing
due operations at their scheduled minutes verifies one 1.775 kg shovel with 38
provenance-checked production transactions, research measurements (Fe 50% ±2 pp,
moisture 5%, gangue 45%), four delivered logistics trips, a balanced ledger and
no new `genesis` (89 -> 89). The scheduled span is ~634 days because the single
porter's round trip to the Pilbara iron deposit is very long; the older synthetic
"delivered materials" immediate run still verifies in 421,849 minutes (~293 days,
270 of them passive drying). Earlier Stage 20-22 demo files recorded before the
air deposit have historical `genesis 88 -> 88` values; re-running them now gives
89 -> 89.

### Personal goals (diagnostic scores)

Every controller agent has two diagnostic personal-goal rows in
`agent_personal_goals`, scored automatically from the real simulation as
observability metrics (not mandatory prompt instructions):

1. **Survive** (priority 1): alive ratio, average health, humans with secure food and
   water, and humans with low hunger.
2. **Increase realism** (priority 2): only grounded, ledger-backed consequences —
   distinct programs with validated `program_transfer` ledger rows, settled cooperation
   agreements (trades, signed loans, settled contracts) and `ProductionGoal.status ==
   "verified"`. Static code, bare program runs, focus notes and web searches earn no
   credit.

The prompt does not impose these goals or a goal cycle; agents see a neutral
description of the world, an honest group aggregate, and optional background notes.
Agents may optionally keep a private focus note with `[[FOCUS: survival | ...]]` /
`[[FOCUS: realism | ...]]`. Existing agents receive diagnostic rows from schema
migration 2; new agents get them on creation.

### Parameters, units and real-world sources

Every non-trivial constant lives in `app/core/parameters.py` as a
`Parameter(key, value, unit, source, description, group)` - no bare "magic numbers"
inside the services. Values are anchored to real references, for example:

- energy and water needs: 2250 kcal/day (FAO/WHO), 2.5 L/day (EFSA);
- activity costs: MET values from the Compendium of Physical Activities;
- food energy: kcal/kg from USDA FoodData Central;
- sleep and work: 8 h each (AASM, ILO);
- demography: 280-day gestation (ACOG), annual mortality/fertility rates converted
  to per-day probabilities (UN WPP, Gompertz);
- travel: 5 km/h walking for 6 h/day (Tobler's hiking function);
- production task times: field assay 4 h elapsed / 3 h labour, ore moisture 5%,
  assay uncertainty ±2 percentage points (low-confidence estimates), automatic
  recovery limit 2 attempts (simulation policy);
- equipment reliability: per-unit condition index 0-100 with wear classes
  `masonry_installation` 2.0, `mechanical_machinery` 1.5, `hand_tool` 4.0,
  `stone_tool` 3.0 and `wooden_vehicle` 2.0 points per use, breakdown threshold
  20/100, repair restores 100 for the repaired unit(s); forge-hearth overhaul uses
  8 kg clay + 5 kg cobble (8 h elapsed / 3 h labour), bloomery overhaul 35 kg clay
  + 15 kg cobble (24 h / 8 h), stone-axe overhaul 0.5 kg cobble + 0.25 m cordage
  (1.5 h / 0.75 h), hand-cart overhaul 0.005 m3 timber + 0.35 kg bloom iron
  (4 h / 2 h), industrial machinery overhaul recipes (clay/cobble/bloom-iron or
  steel-sheet spare parts with elapsed/labour times) are all explicitly
  low-confidence simulation-scale estimates, not measured failure curves;
  when several units of the same equipment are broken, one batched repair task
  scales spare parts and time by unit count and restores all of them;
- logistics: porter carrying capacity 25 kg, two-wheel hand-cart payload 100 kg,
  cart construction 0.02 m3 timber (13 kg) + 1.5 kg bloom iron = 14.5 kg
  (8 h elapsed / 4 h labour), all low-confidence estimates with explicit limits.

The 0-100 fields are documented indices rather than arbitrary scales: `hunger` is the
percentage of the daily kcal requirement that is unmet, `energy` is the percentage of
the 2500 kcal work capacity available, and `health` is physiological function
(0 = death, 100 = baseline). `GET /api/system/parameters` returns every parameter with
its unit and source, grouped for the dashboard.

## Clock scheduling and delegated production contracts

`ProductionService.schedule_goal` converts a feasible plan into a timed schedule
on an operation-level dependency DAG (processes, research assays and logistics
trips):
- independent branches run in parallel on different people; within each node
  `seq` order holds, consumers wait for producers and for logistics delivery;
  the scheduler picks the earliest-available qualified humans, so one 16-hour
  build can use a crew while four transport trips run concurrently with four
  porters; the result reports `peak_concurrent_operations`;
- work is placed in the community window 06:00–14:00, at most 8 h per person
  per day (ILO 8-hour day), with no overlapping blocks; `crew_limit=1` is used
  for a single porter or investigator;
- each operation's direct labour is split across qualified living humans (large
  jobs use a crew); the allocation is persisted as `ProductionWorkBlock` rows;
- passive elapsed time is preserved separately: drying an ash handle takes
  270 days elapsed but only a 10-minute work block; the energy feasibility check
  includes sleep/rest recovery over an operation's span instead of demanding
  weeks of energy up front;
- research assays measure physical values with explicit uncertainty (iron ore:
  Fe 50%, moisture 5%, gangue 45%, ±2 percentage points) and write the result
  to the node; a research key without a registered physical model stays
  unresolved instead of receiving a fabricated value;
- logistics trips move already-extracted community material in time: extraction
  debits the real deposit through the ledger once, the porter's round-trip
  duration is `2 × distance / (5 km/h × 6 h/day)`, delivery is verified against
  community stock and consumers wait for it (no second extraction);
- during `WorldService.advance_clock`, `RoutineService` splits simulation steps
  at work-block boundaries and treats an assigned human as doing `crafting` for
  exactly those minutes (energy/hunger are charged once, no routine foraging in
  the block). When an operation's scheduled end minute is reached,
  `ProductionService.process_due_operations` applies its ledger effects,
  verifies the goal and emits `production_goal_verified` / `production_goal_failed`
  events to wake the controller. `POST /api/world/advance` returns `production`
  and `production_contracts` summaries, including `rescheduled_goals` and
  `replanned_goals`.

Automatic recovery in `process_due_operations` (bounded by
`production.max_recovery_attempts = 2`):
- if the scheduled actor died or lost the required competency, pending
  operations/work blocks are reset and the same goal is rescheduled from the
  current minute onto living qualified humans (`production_goal_rescheduled`
  log + controller event); completed operations and inventories are kept;
- if an input/deposit/equipment shortage makes an operation fail (e.g. stored
  obsidian was consumed elsewhere), pending work is cancelled and the goal is
  replanned as a new goal from current community stocks
  (`production_goal_replanned`); the new plan adds the missing upstream chain
  (e.g. `gather_obsidian`) and reuses existing stocks. Active delegated
  production contracts are moved to the new `goal_id` via
  `ContractService.replace_production_goal` and settle normally when the new
  goal is verified.

Delegation uses ledger-backed **production contracts** (`kind="production_task"`):
- the client controller proposes a task for another controller with a full
  `TaskSpec` and deadline; an optional payment is locked in the
  `production_escrow` account;
- when the supplier controller signs, the goal is planned for the supplier and,
  if feasible now, automatically scheduled;
- on verified completion the output is transferred from the supplier's humans
  to the client human (`production_delivery`), escrow payment is released to
  the supplier (`production_payment`), and both controllers receive completion
  events; on failure or deadline expiry the remaining operations/work blocks
  are cancelled and escrow is refunded (`production_escrow_refund`);
- the agent marker `[[DELEGATE: ...]]` commissions a contract from a normal LLM
  turn. Latest Stage 20 test run (`tests/test_stage20.py`, 5 tests): a delegated
  stone axe was produced over 3 simulated days, delivered to the client and paid
  with 2 kg fish from escrow with a balanced ledger and unchanged `genesis`.
  Demo script: `python scripts/run_scheduled_delegation_demo.py` →
  `data/experiments/scheduled_delegation_demo.{json,md}` (successful contract
  plus a 0.6-minute deadline breach with escrow refund).

Stage 21 (`tests/test_stage21.py`, 5 tests; total suite 81) adds parallel
branches, executable research/logistics and automatic recovery:
- from-scratch shovel: 67 operations including one research assay and four
  logistics trips, parallel schedule peak 8 concurrent operations, full
  completion verified with balanced ledger and unchanged `genesis`;
- actor death before an operation completes → `production_goal_rescheduled`
  onto living humans, goal verified, dead actor never assigned again;
- obsidian deficit after scheduling → old goal `replanned`, new goal adds
  `gather_obsidian`, verifies from current stocks;
- delegated contract survives that replan, delivers one stone axe to the client
  and releases 2 kg fish from escrow with balanced ledger and unchanged genesis.
  Demo script: `python scripts/run_parallel_recovery_demo.py` →
  `data/experiments/parallel_recovery_demo.{json,md}`.

## Per-unit equipment condition, wear, breakdown and repair

`EquipmentState` (`equipment_states`) tracks each physical unit individually:
`unit_index` (1, 2, ...) with a unique index
`(controller_agent_id, resource_type, unit_index)`, a `0-100` condition and an
operational status. Production, use and repair work per unit:

- 18 equipment types are tracked: `forge_hearth`, `bloomery_furnace`, the 15
  built industrial machines (`industrial_coke_oven`, `industrial_lime_kiln`,
  `blast_furnace`, `bof_converter`, `caster_rolling_mill`, `press_shear`,
  `heat_treatment_furnace`, `industrial_oxygen_plant`, `industrial_crusher`,
  `industrial_blower`, `industrial_forge_furnace`, `power_hammer`,
  `rivet_hammer`, `wood_lathe`, `oil_press`) and the dedicated steel hand tool
  `steel_saw`; natural cobble/knapping stones remain materials;
- producing equipment via its real construction process registers a new unit at
  condition 100 (`operational`); a `quantity=2` order produces two units (#1 and
  #2) with independent use/failure/repair counters;
- every production use applies the registered wear class to the healthiest
  operational unit:
  - `masonry_installation` 2.0 points/use (~40 uses new-to-20),
  - `mechanical_machinery` 1.5 points/use (~53 uses),
  - `hand_tool` 4.0 points/use (~20 uses);
  each type has `production.<resource>_wear_points_per_use`; crossing
  `production.equipment_critical_condition = 20` marks only that unit `broken`
  and emits `equipment_broken` (EventLog + WorldEvent with `unit_index` and
  `unit_key`); the operation that broke it fails without producing output;
- `EquipmentService.load_conditions` aggregates units per type with
  `status=operational|degraded|broken`, `needs_repair`, `repair_unit_index`,
  `units_total/operational/broken` and the per-unit list; `GET
  /api/world/equipment` exposes `unit_index` and `unit_key` on every row;
- when no operational unit remains, the planner inserts `repair:<resource>`
  targeting the lowest-index broken unit (`unit_index` in the TaskSpec result
  requirements, physical constraints, outputs and `maintain_tool` operation).
  The registered overhaul recipe consumes spare parts through ledger
  `consumption` transactions (`maintenance=true`, `tool_ref`,
  `equipment_unit_index`), restores only that unit to 100, increments its
  `repair_count` and emits `equipment_repaired`; no replacement unit is minted;
- if one of two units breaks during scheduled use, recovery replans the goal; if
  the other unit is still operational, the new plan continues without a repair
  task. If every unit is broken, the replanned goal repairs one unit first.
  Active delegated contracts follow the new `goal_id`; recovery remains bounded
  by `production.max_recovery_attempts = 2`.

Stage 22 tests (`tests/test_stage22.py`, 4 tests) cover the original single-unit
furnace flow (condition 100 -> 98 per smelt; repair recipe consumes 35 kg clay +
15 kg cobble and leaves one unit at 98; breakdown at 21 -> 19 triggers replan,
repair and verified goal; delegated `bloom_iron` contract survives the replan).

Stage 25 tests (`tests/test_stage25.py`, 3 tests; total 94 before Stage 26) cover per-unit
reliability:
- building two bloomeries yields units #1/#2; breaking #1 via real wear and
  smelting with #2 schedules no repair; breaking #2 triggers auto-repair of #1
  only (spare parts via ledger, #1 back to 98, #2 stays broken, stock still 2);
- all 18 tracked types validate wear classes and overhaul recipes (industrial
  machines + `steel_saw`); direct service checks show per-unit wear on
  `blast_furnace`/4-point `steel_saw` wear, `degraded` aggregate state, and
  `complete_repair(unit_index=1)` leaving unit #2 untouched;
- migration 4 rebuilds a legacy `equipment_states` table without `unit_index`,
  preserves its row as unit #1 with condition/use/repair data intact, recreates
  the unique index and is idempotent.
- `tests/test_stage24.py` also asserts the six machines built and used by the
  BF-BOF steel route each appear as unit #1 with `use_count >= 1` and condition
  below 100 (98.0-98.5).
- Demo script: `python scripts/run_per_unit_equipment_demo.py` →
  `data/experiments/per_unit_equipment_demo.{json,md}` (2 furnaces, #1 breaks
  21->19, smelt on #2 -> 98 without repair, #2 breaks 21->19, repair of #1 24 h
  with 2 spare-part transactions, #1 98, #2 19 broken, stock 2, balanced ledger,
  genesis 89 -> 89).

## Event-driven agent awareness

The agent prompt now contains a `PRODUCTION, EQUIPMENT AND PENDING EVENTS`
section:

- unprocessed `WorldEvent`s targeted at that controller (latest 12, at or
  before the current world minute) are shown with readable payload details:
  `equipment_broken`/`equipment_repaired` (resource, condition, reason),
  `production_goal_replanned`/`rescheduled`/`verified`/`failed` (goal ids,
  output, reason/error, scheduled end), and production-contract events;
  when the pending queue is longer than 12, a `PENDING QUEUE SUMMARY` reports
  the exact total, omitted count by event type and pending minute span so long
  event queues are never silently truncated;
- the last 5 processed events stay visible as recent history after
  `WorldService.mark_events_processed`; events for other controllers never
  appear in this prompt;
- the controller's latest production goals are listed with status, resource,
  quantity, scheduled end, replan target, error and blockers; the prompt also
  lists the verified production outputs accepted by `[[PRODUCE]]`, so the model
  cannot invent an unregistered product name;
- tracked equipment per-unit condition/status/use/failure/repair counts are shown,
  with a `[units: #1 broken 19.0, #2 operational 98.0]` breakdown whenever
  multiple units exist or any unit is broken;
- `_contracts_block` lists delegated `production_task` contracts with client,
  supplier, output, deadline, `goal_id`, scheduled flag, replan count and
  payment/escrow status;
- the system instructions include an `EVENT-DRIVEN PRODUCTION AND EQUIPMENT`
  rule telling the woken agent to treat pending events as authoritative, check
  whether the simulator already replanned/rescheduled the goal, and take a
  concrete action (`[[PRODUCE]]`, `[[DELEGATE]]`, message) without inventing
  results.

Stage 23 tests (`tests/test_stage23.py`, 3 tests; total 88):
- prompt contains pending `equipment_broken` and `production_goal_replanned`
  details, production goals and equipment state, excludes another controller's
  event, and moves processed events into recent history;
- `Scheduler._tick` wakes the agent from an unprocessed `equipment_broken`
  event, passes the event into the prompt, executes its
  `[[PRODUCE: Emergency stone axe | ...]]` marker into a real planned goal,
  marks events processed and logs `event_agent_activated` (generation is a
  deterministic test stub; the real OpenCode Go run is covered by the Stage 27
  breakdown-wake demo and `tests/test_stage27.py`);
- the contracts prompt block exposes delegated production task details.
  Demo script: `python scripts/run_event_awareness_demo.py` →
  `data/experiments/event_awareness_demo.{json,md}`.

## Industrial machinery, oxygen and BF-BOF route

`app/core/processes_heavy.py` adds 17 processes to the scientific registry
(53 total) and closes the industrial machinery gap:

- `extract_air`: draws atmospheric air from a real local source deposit
  `air` in Omo Kibish (`world_seed.json`, dry-air composition from NASA/US
  Standard Atmosphere; 53 deposits total);
- `separate_air`: 10 kg air + 0.5 kg charcoal → 2.32 kg oxygen + 7.55 kg
  nitrogen + 0.13 kg argon + 0.5 kg exhaust (mass in = out = 10.5 kg) with a
  built `industrial_oxygen_plant` and the new `separate_air` atomic action.
  Charcoal energy/exhaust is an explicit low-confidence simplification; all
  coefficients are registered in `app/core/parameters.py` (`production.air_*`);
- `forge_steel_saw`: forges a workshop steel saw from `steel_sheet` using an
  `industrial_forge_furnace`, so the industrial route does not need a stone
  axe;
- 15 equipment construction chains (`build_industrial_coke_oven`,
  `build_industrial_lime_kiln`, `build_blast_furnace`,
  `build_bof_converter`, `build_caster_rolling_mill`, `build_press_shear`,
  `build_heat_treatment_furnace`, `build_oxygen_plant`,
  `build_industrial_crusher`, `build_industrial_blower`,
  `build_industrial_forge_furnace`, `build_power_hammer`,
  `build_rivet_hammer`, `build_wood_lathe`, `build_oil_press`) from clay,
  cobble and bloom iron with exact mass balance and low-confidence
  prototype-workshop parameters `production.<machine>_*`;
- route preference in `_Planner`: a task requirement `route=industrial`
  (`high_tech`/`modern`) prefers higher-tech reachable processes and equipment
  options (e.g. `cut_form_blade_industrial`, `forge_steel_saw`, wood lathe, oil
  press, press/shear, heat-treatment furnace, coke oven, blast furnace, BOF,
  rolling mill, oxygen plant); `route=bootstrap` prefers low-tech options;
  default registry order is unchanged. Unreachable cyclic alternatives fall
  back to manual options (e.g. manual cobble crushing when bloom iron needed
  for the crusher would create a cycle);
- industrial operation skills use the existing `toolmaking` skill (0.4
  threshold) instead of an undefined `assembly` skill.

Stage 24 tests (`tests/test_stage24.py`, 3 tests; total 91 before Stage 25):
- heavy processes validate with exact mass balance; default vs
  `route=industrial` blade planning selects bootstrap forge vs industrial
  press/furnace route;
- from-scratch `coke`, `quicklime`, `oxygen`, `pig_iron`, `crude_steel`,
  `steel_sheet` and a `route=industrial` shovel are all feasible and closed,
  with machine build chains + `separate_air`; the industrial shovel has 124
  nodes / 181 edges / 91 operations / 42 processes, includes all machine build
  chains and excludes `forge_heat_treat_blade` and `assemble_stone_axe`;
- scheduled execution of `steel_sheet` from delivered clay/cobble/iron/
  limestone/coal/timber completes 36/36 operations verified, produces 1 kg
  steel sheet, one unit each of the six industrial machines, oxygen-separation
  N2/Ar/exhaust byproducts, 31 provenance-checked production transactions,
  balanced ledger, zero unproven/negative accounts and unchanged `genesis`
  (89 -> 89).
  Demo script: `python scripts/run_industrial_chain_demo.py` →
  `data/experiments/industrial_chain_demo.{json,md}` (now includes
  `equipment_health` for the six built and used machines).

## Stage 25: per-unit equipment reliability and industrial overhaul

- `EquipmentState` gained `unit_index` and a unique per-unit index; migration 4
  (`equipment_per_unit`) rebuilds legacy rows as unit #1.
- `record_produced` creates one row per produced piece; `apply_use` wears the
  healthiest operational unit; `complete_repair` restores specific unit(s)
  (Stage 28 adds batched repair of all broken units).
- `TRACKED_EQUIPMENT` started with 18 types: 2 clay/stone installations, 15 built
  industrial machines and `steel_saw`; all have registered wear classes
  (`masonry_installation` 2.0, `mechanical_machinery` 1.5, `hand_tool` 4.0
  condition points/use) and low-confidence overhaul recipes with spare parts,
  elapsed/labour hours and methods in `app/core/parameters.py` (397 parameters
  at Stage 25; 20 types / 402 parameters after Stage 28).
- The planner targets `repair:<resource>` at a specific `unit_index`; if another
  unit is still operational, production continues on it without repair.
- `GET /api/world/equipment` exposes `unit_index`/`unit_key`; the agent prompt
  shows per-unit breakdowns when relevant.
- Demo: `python scripts/run_per_unit_equipment_demo.py` →
  `data/experiments/per_unit_equipment_demo.{json,md}`.

## Stage 26: carrying capacity, hand cart, in-transit custody and warehouses

- New ledger-owned locations: warehouses (`warehouses`: controller + real region,
  stock lives in `owner_type="warehouse"` accounts) and shipments
  (`logistics_shipments`: one row per porter trip with resource, quantity, mass,
  origin/destination region, destination warehouse, porter, vehicle, capacity,
  trip number, departure/arrival minutes and status
  `planned|in_transit|delivered|cancelled`).
- `LogisticsService` (`app/services/logistics_service.py`) implements the
  double-entry lifecycle:
  - `dispatch` moves cargo out of available community stock (living humans and
    controller warehouses) into a segregated `owner_type="in_transit"` ledger
    account via `logistics_dispatch` transactions; the material is still in the
    ledger but unavailable to production;
  - `deliver` transfers the custody balance into the destination region's
    warehouse account via `logistics_delivery`;
  - cancellation/replan refunds any in-transit cargo via `logistics_refund`;
  - `start_due_shipments` dispatches trips when their departure minute is reached
    inside `process_due_operations`;
  - `GET /api/world/logistics`, `/api/world/warehouses`, `/api/world/shipments`
    expose capacities, stock, in-transit totals and shipment state.
- Carrying capacity: `logistics.porter_carry_capacity_kg = 25` kg and
  `logistics.hand_cart_capacity_kg = 100` kg. `_logistics_task_spec` computes
  cargo mass from the registry flow `mass_kg` and splits it into sequential
  trips (`trip_number`, `trips_total`, `load_mass_kg`, `capacity_kg`,
  `vehicle_resource`); `_materialize_logistics_task` emits one
  `transport_material` operation per trip.
- Vehicle: `build_hand_cart` (`app/core/processes_logistics.py`, registry now 55
  processes) builds a 14.5 kg wooden cart from 0.02 m3 timber (13 kg) + 1.5 kg
  bloom iron (exact mass balance, `toolmaking` 0.4, 8 h elapsed / 4 h labour).
  If a cart is in community stock and cargo exceeds 25 kg, the planner allocates
  it to that logistics node and uses the 100 kg capacity; otherwise it uses
  porters. Carts are real ledger products, never free fixtures.
- Warehouse stock is included in `_stock_map`/`_accounts_for_resource` for
  production and reporting; in-transit custody is deliberately excluded.
- Stage 29 extends the same logistics nodes with staged multi-leg routes and
  intermediate warehouse custody (see below).

Stage 26 tests (`tests/test_stage26.py`, 4 tests; total 98):
- 1 kg coal journey from the Ethiopian Highlands (615.9 km): planned shipment,
  mid-trip in-transit balance 1 kg with zero available stock and empty warehouse,
  arrival credits the Omo Kibish warehouse, goal verifies, ledger balanced and
  genesis unchanged;
- 100 kg coal with porter capacity splits into four 25 kg trips with explicit trip
  numbers/totals/capacity;
- `build_hand_cart` validates and is actually built through its chain (12
  operations include bloomery, charcoal, bloom iron and cart assembly); the same
  100 kg deposit cargo then fits one 100 kg hand-cart trip;
- cancelling a goal mid-trip refunds the in-transit cargo to available stock via
  `logistics_refund`, leaves the warehouse untouched and keeps ledger balanced.
- Demo: `python scripts/run_logistics_demo.py` →
  `data/experiments/logistics_demo.{json,md}` (402 registered parameters after
  Stage 28, genesis 89 -> 89).

## Stage 27: controller event journal, queue summaries and real LLM wake action

- New `EventJournalService` (`app/services/event_journal_service.py`):
  - `controller_summary` / `global_summary` report pending and processed counts,
    pending counts by event type, earliest/latest pending minute and how many
    controllers have pending events;
  - `journal` returns newest-first per-controller or world events with filters
    `status=all|pending|processed`, `event_type`, pagination, readable summary
    strings and summary counters; other controllers' events can never leak into
    a controller-scoped journal;
  - `acknowledge` marks only the requesting controller's pending events
    (`event_ids` and/or `up_to_minute` optional), reports ignored/missing ids
    and writes a `controller_events_acknowledged` log entry; events are never
    deleted.
- API: `GET /api/world/events` and `POST /api/world/events/ack`.
- UI: the World panel shows a controller event journal with controller and
  status selectors, pending/processed counters, pending-by-type breakdown,
  latest events and an "Ack pending" button.
- Long pending queues in the agent prompt: the block still expands the latest
  12 events, but now reports the real total and adds a `PENDING QUEUE SUMMARY`
  with omitted counts by event type and the pending minute span. The prompt also
  lists the verified production outputs accepted by `[[PRODUCE]]` and the
  system instruction requires `output=` to come from that list.
- `[[PRODUCE]]` / `[[DELEGATE]]` parsing accepts both the canonical
  `[[PRODUCE: title | ...]]` form and the bracket-then-text variant
  `[[PRODUCE]] title | ...` emitted by real models; malformed specs remain
  rejected by the same parsers.
- Real LLM scenario: `scripts/run_llm_breakdown_wake.py` builds a bloomery,
  breaks it on a scheduled smelt, lets automatic replanning create pending
  events, then runs the live `Scheduler._tick` wake with OpenCode Go
  (`subq-savant-1.4-free`). The saved report
  `data/experiments/llm_breakdown_wake_demo.{json,md}` records the journal before
  wake (3 pending: `equipment_broken`, `production_goal_replanned`,
  `production_goal_verified`), the raw model output, executed `[[PRODUCE]]` /
  `[[FOCUS]]` / program actions, a feasible planned production goal and the
  ledger audit (`balanced=True`, `unproven=0`, `negative=0`, `genesis 89 -> 89`,
  pending events 0 after wake). The demo is stochastic; the report keeps the
  exact prompt and outcome rather than asserting a fixed reply.
- Benchmark `scripts/run_llm_decision_quality.py` now counts and validates
  `PRODUCE` and `DELEGATE` markers (using the agent's static spec parsers) in
  addition to orders, news, focus, plans, contracts and programs; the task
  prompt explicitly mentions production/delegation markers.

Stage 27 tests (`tests/test_stage27.py`, 3 tests; total 101):
- event journal summary/filter/pagination, world journal, selective and
  time-bounded acknowledgement, ignored foreign event ids, acknowledgement log,
  and invalid input/unknown controller rejection;
- long pending queue prompt summarizes 13 omitted events by type and minute
  range while expanding only the latest 12, isolates the other controller and
  keeps the short-queue prompt unchanged;
- `PRODUCE`/`DELEGATE` parser validation, rejection of malformed specs,
  canonical and bracket-then-text variants, and `CooperationService` extraction.

## Stage 28: android removal, natural-tool/vehicle wear and batched repairs

- **Androids removed entirely**: `Android` model/table, `AndroidService`, API
  endpoints (`GET/POST /api/world/androids`), UI panel, `androids.*` parameters
  and scenario preset, experiment metrics and the Stage 12 test file. Migration 5
  (`drop_androids`) drops a legacy `androids` table from existing databases while
  preserving all ledger transactions for audit.
- **Natural stone axes and hand carts are now per-unit tracked equipment**:
  - `TRACKED_EQUIPMENT` has 20 types (18 previous + `stone_axe` + `hand_cart`),
    with wear classes `stone_tool` 3.0 and `wooden_vehicle` 2.0 points/use and
    low-confidence overhaul recipes:
    - `stone_axe`: 0.5 kg cobble + 0.25 m cordage, 1.5 h elapsed / 0.75 h labour;
    - `hand_cart`: 0.005 m3 timber + 0.35 kg bloom iron, 4 h / 2 h.
  - A produced stone axe (from the real `assemble_stone_axe` chain) becomes unit
    #1 and wears whenever selected as a reusable woodworking tool; a produced
    hand cart becomes unit #1 and wears 2 points on every `transport_material`
    trip using `vehicle_resource=hand_cart`. If the cart breaks mid-trip, the
    operation recovers through replanning and the replanned logistics goal adds
    an explicit `repair:hand_cart` dependency with ledgered timber/bloom-iron
    spare parts before the next trip.
  - A broken stone axe is automatically repaired before the next woodworking
    goal; both tools keep their ledger stock and are never duplicated on repair.
- **Batched multi-unit repair**: `EquipmentService.load_conditions` exposes
  `repair_unit_indices` for all broken units; the planner creates one
  `repair:<resource>` task with `unit_indices` and `unit_count`, scales spare
  part amounts and elapsed/labour time by unit count, consumes total parts
  through the ledger, and `complete_repair(..., unit_indices=[...])` restores
  every target unit in one task with per-unit `equipment_repaired` events
  (`group_unit_indices`). Report closure now follows logistics `depends_on`
  edges so the repair prerequisite is part of feasibility checks.
- Parameter registry is **402 parameters** after android removal and new
  wear/repair entries; the scientific registry remains **55 processes**.
- Demo: `python scripts/run_per_unit_equipment_demo.py` →
  `data/experiments/per_unit_equipment_demo.{json,md}` now shows both broken
  furnaces repaired in one group task (both final states operational, 20 tracked
  types, 402 parameters, balanced ledger, genesis 89 -> 89).

Stage 28 tests (`tests/test_stage28.py`, 4 tests; total 101):
- android model/service/API/parameters/scenario removal and migration 5 dropping
  a legacy `androids` table idempotently;
- real produced stone axe tracked as unit #1, worn 21 -> 18 and broken, then a
  woodworking goal plans and executes `repair:stone_axe` (cobble + cordage)
  before using the repaired axe (condition 97, repair_count 1, use_count 2);
- real built hand cart tracked as unit #1, worn 100 -> 98 on a 100 kg coal trip,
  broken, then the next 100 kg logistics goal repairs it via ledgered timber and
  bloom iron before the trip (condition 98, repair_count 1, use_count 3, one
  cart stock, balanced ledger);
- three-unit `stone_axe` group repair: degraded while one unit remains usable,
  all broken -> one batched `complete_repair(unit_indices=[1,2,3])` restores all
  units with per-unit repair events and group metadata.

## Stage 29: staged multi-leg logistics through intermediate warehouses

- **Route planning** (`_Planner._logistics_route_regions` / `_logistics_legs`):
  - default remains a direct single-leg trip (old behavior unchanged);
  - `via=<region code[,code...]>` (aliases `waypoints`/`staging_via`) forces
    explicit intermediate real region(s), e.g. `via=afar` for Ethiopian
    Highlands coal -> Afar -> Omo Kibish; unknown regions fail planning;
  - `staging=true` / `multi_leg=true` routes through existing controller
    regional warehouses (at least one intermediate stop) using a real
    coordinate shortest path over region coordinates, optionally constrained by
    `max_leg_km`; if no feasible staging path exists it falls back to direct;
  - each leg's distance/time is computed from real great-circle region
    coordinates (5 km/h x 6 h/day round-trip walking), and cargo is split into
    capacity-sized trips that traverse every leg sequentially (e.g. 30 kg coal
    via Afar: 2 trips x 2 legs = 4 `transport_material` operations).
- **Shipment schema and custody**: `logistics_shipments` gains `leg_index`,
  `legs_total`, `route_id` (migration 6 `logistics_multileg_columns` adds them
  idempotently to existing DBs). TaskSpecs carry `leg_count`,
  `route_regions`, `waypoint_region_ids`, `staging`, and each operation has
  `leg_index`/`legs_total`/`route_id`/`waypoint_region_id`.
  - leg 1 dispatch pulls community stock into in-transit custody and leg 1
    delivery credits the intermediate controller warehouse account at the
    waypoint region;
  - later legs dispatch **only** from the staging warehouse account at
    `from_region_id` (ledger-enforced via `_source_accounts_for_shipment`,
    metadata `source_warehouse_id`), then deliver into the next step's warehouse;
  - `shipment_dict` / `/api/world/shipments` expose the route and leg fields;
  - cancelling or replanning after an intermediate leg was delivered refunds
    the staged warehouse stock via a `logistics_refund` transaction
    (`phase=staged_refund`, `logistics_staged_cargo_refunded` event) and
    cancels active downstream legs; delivered final cargo is left untouched.
- Demo: `python scripts/run_staged_logistics_demo.py` →
  `data/experiments/staged_logistics_demo.{json,md}`: 1 kg coal planned via
  Afar (276.3 km + 891.3 km, 2 legs); leg 1 departs into in-transit (available
  coal 0), arrives at Afar (intermediate warehouse holds 1 kg, home warehouse
  empty, leg 2 planned), leg 2 dispatches Afar stock and delivers into the Omo
  Kibish warehouse; goal verified, ledger balanced, `unproven=0`,
  `negative=0`, genesis 89 -> 89.

Stage 29 tests (`tests/test_stage29.py`, 4 tests; total 105):
- migration 6 adds shipment leg columns/index idempotently to a pre-Stage-29
  table;
- 2-leg Ethiopian Highlands -> Afar -> Omo coal route: real distances, leg-1
  in-transit custody, staged 1 kg at Afar with empty home warehouse, leg-2
  dispatch sourced from the Afar warehouse only, final home warehouse delivery,
  route metadata on dispatch/delivery ledger transactions and unchanged genesis;
- `staging=true` selects the shortest existing-warehouse path (Afar rather than
  Lake Victoria) and splits 30 kg into 2 trips x 2 legs; tight `max_leg_km`
  falls back to direct; explicit multi-waypoint route has 3 legs; unknown
  waypoint is rejected;
- cancelling while cargo is staged between legs refunds the intermediate
  warehouse via `logistics_refund` (`phase=staged_refund`), cancels downstream
  work, restores available stock, leaves home warehouse empty, and keeps ledger
  balanced.

## Stage 30: event queue priorities, deduplication and SSE push

- Added priority/dedup metadata to `EventJournalService`:
  - `EVENT_PRIORITY_MAP` (simulation triage policy; payload `priority` can
    override) with levels `critical`/`high`/`normal`/`low`; `event_priority`,
    `priority_label`, `event_entity` (equipment unit, goal, agreement,
    shipment, human, resource) and `event_dedup_key`;
  - `group_events` collapses pending events by `(controller, event_type,
    dedup_key/entity)` while preserving all event ids, occurrence count, first/
    last minute and newest representative line;
  - `pending_queue(controller_agent_id, minute, limit)` sorts groups by
    priority/recency and returns top groups plus a summary (`pending_total`,
    `group_count`, `duplicates_collapsed`, `omitted_groups`, `omitted_events`,
    `omitted_by_type`, `priority_groups`, `by_entity_kind`, minute bounds);
  - `journal` events expose `priority`, `priority_label`, `dedup_key`, and
    controller/global summaries include `pending_by_priority`.
- Agent prompt (`_production_events_block`) uses the grouped priority queue:
  - compact queues (<=12 unique events, no duplicates) keep the legacy header
    and chronological lines; longer/duplicate queues show
    `PENDING EVENTS FOR YOU (N unprocessed in G unique group(s); showing top
    K by priority/recency...)` with `[P100 critical]`/`[P90 critical]` lines and
    duplicate collapse (`[x7 occurrences; minutes ...]`);
  - `PENDING QUEUE SUMMARY` reports omitted groups/events by type, duplicates
    collapsed, priority groups, entity groups and minute range; other
    controllers' events never appear.
- API/UI: `GET /api/world/events/queue` and
  `GET /api/world/events/stream` (long-lived SSE stream; each frame is a JSON
  queue snapshot). The journal panel shows a `world-event-stream-status`, a
  grouped queue summary and opens an `EventSource` for the selected controller;
  SSE message changes trigger a journal refresh (polling fallback remains).

Stage 30 tests (`tests/test_stage30.py`, 3 tests; total 108):
- priority/dedup grouping with 3 equipment_broken + 2 production_goal_verified
  collapses into 4 groups/7 events (3 duplicates collapsed), entity override
  for goal events, top-2 omission summary, priority/entity/minute bounds,
  explicit `dedup_key` + payload priority override, journal priority counts and
  route/stream contract, unknown controller 404;
- grouped prompt output for 21 pending events in 7 groups (15 duplicate
  collapses, primary/recency order, summary counts, other controller excluded);
- UI contains the SSE stream endpoint, EventSource hooks and queue summary
  elements.

## Stage 31: explicit gas species, BOF carbon balance and calcination heat

- Registry gas flows are now explicit species instead of lumped placeholders:
  - `refine_bof`: 0.90 kg pig iron + 0.08 kg O2 + 0.02 kg quicklime -> 0.85 kg
    crude steel + 0.06 kg slag + 0.0854 kg `bof_offgas_co` + 0.0046 kg
    `bof_offgas_co2` (total in = out = 1.00 kg);
  - `coke_from_coal`: 1.428571 kg coal -> 1.0 kg coke + 0.20 kg
    `coke_oven_gas` + 0.06 kg `coal_tar` + 0.168571 kg `coke_breeze`
    (coal mass closes exactly);
  - `calcine_lime` already emitted stoichiometric `carbon_dioxide` (0.44 kg
    per kg crushed limestone); `separate_air` gas products remain O2/N2/Ar/exhaust.
- New `app/services/thermo_service.py` (`ThermoService`):
  - `GAS_SPECIES` elemental/molar table (O2, N2, Ar, CO2, CO, water vapour);
  - `gas_inventory` lists explicit species by process and separately tracks
    documented lumped gas/exhaust/volatile byproducts;
  - `bof_balance` verifies mass and carbon closure using pig-iron carbon 4.3%,
    crude-steel carbon 0.1% (`thermo.pig_iron_carbon_fraction`,
    `thermo.crude_steel_carbon_fraction`), oxygen partition and theoretical
    CO chemical energy (10.1 MJ/kg CO LHV; no recovery efficiency claimed);
  - `calcination_balance` checks CaCO3 -> CaO + CO2 stoichiometry and computes
    reaction heat demand 1778 kJ/kg CaCO3 (CRC enthalpy, endothermic);
  - `air_separation_balance` verifies 10.5 kg in = O2/N2/Ar/exhaust out and
    oxygen purity of separated gas products;
  - `metrics` combines all of the above; 4 new `thermo.*` parameters (registry
    total 410).
- API: `GET /api/world/thermodynamics` returns the metrics; registry remains
  55 valid processes.

Stage 31 tests (`tests/test_stage31.py`, 3 tests; total 111):
- explicit BOF CO/CO2 and coke gas/tar/breeze flows, exact mass balances and
  valid registry; BOF/coke/calcination/air-separation gas accounting;
- ThermoService carbon closure (relative error <1%), O2 partition, CO
  chemical energy, calcination heat (1 kg and 100 kg), air-separation closure
  and gas species/lumped inventory; API route and parameter group registration.

## Stage 32: emergent professions, culture and in-world information

- **Profile fields and tables**: `Human.profession` and `Human.practice` JSON
  (migration 7 `human_culture_profession_columns`); new tables `human_traits`,
  `information_records`, `libraries`, `library_entries`.
- **CultureService** (`app/services/culture_service.py`):
  - seeding gives each human a community language trait and a subsistence
    disposition inferred from actual skills (region/code provenance);
  - `record_practice` accumulates practice minutes from routine time
    (foraging/hunting/social/crafting) and real production/logistics/research
    operations; at 8 h with skill >=0.25 a profession emerges
    (`profession_emerged`), at 12 h a practice-derived custom/craft/knowledge
    trait emerges (`culture_trait_emerged`);
  - social time transmits traits between co-present people
    (`_teach`/`social_learning_group`, `source=social_learning`,
    `learned_from_human_id`, `culture_trait_learned`);
  - newborns inherit language and (probability 0.75) other traits
    (`inherit_traits`, `culture_trait_inherited`); demography wires this in.
- **InformationService** (`app/services/information_service.py`):
  - `observe` reads real ledgered deposit balances and regional population
    counts with `confidence=1.0` and `source=real_simulation_state`;
  - `relay_rumor` copies the original value unchanged, records a provenance
    chain with hop count, decays confidence by 0.65 per hop (minimum 0.15),
    and requires a co-located carrier when the listener is in another region;
  - `create_library` consumes ledgered `timber` (0.003 m3) and `plant_fiber`
    (1.0 kg) from community stock before a library exists;
    `archive_record`/`archive_local_records` are local and idempotent;
  - `research` aggregates only accessible own-region records plus library
    holdings, computes means/min/max and confidence-weighted means from the
    reported readings (no fabricated measurements), records provenance and
    2 h `researching` practice; it refuses topics with no evidence;
  - `auto_observe` records at most one community survey per region per 1440
    simulated minutes, called from `WorldService.advance_clock`.
- **Prompt/API**: `AgentService._culture_information_block` adds professions,
  traits, recent in-world records and local libraries to the system prompt;
  `WorldService._human_dicts` includes `profession`/`practice`; API endpoints
  for culture, information and libraries (see list above).

Stage 32 tests (`tests/test_stage32.py`, 4 tests): parameters/migration 7;
profession/trait emergence, social learning and inheritance; observations,
two rumor hops, cross-region carrier enforcement, library material consumption,
archiving, evidence-only research and automatic survey interval; three-day
routine integration, API/OpenAPI and prompt block with balanced ledger.

## Stage 33: calibrated personal-goal weights

- The survival/realism weights (8 after Stage 40) are registered in
  `app/core/parameters.py` under group `goals` with unit `weight`, source and
  description: survival 0.35/0.20/0.20/0.15/0.10 and realism
  `program_effects=0.35`, `settled_cooperation=0.40`, `verified_production=0.25`.
- `PersonalGoalService`: `survival_weights()`/`realism_weights()` read the
  registry; evaluations record `weights_source=parameter_registry` and expose
  weights at top level and inside `evaluation`; `calibrate_goal_weights()`
  checks normalization, full-state survival=1.0, zero-consequence realism=0.0,
  half saturation at 2 items and monotone saturation; API
  `GET /api/world/personal-goals/weights`.

Stage 33 tests (`tests/test_stage33.py`, 2 tests): parameter registration and
calibration checks; agent evaluation weights/source and API.

## Stage 34: reliability calibration, natural cobble tools and loaded-cart wear

- **Terrain** (`app/services/terrain_service.py`): real region biomes map to
  terrain classes with registered multipliers (`logistics.terrain_factor_*`,
  1.0-1.45), plus `route_terrain_for_path`, `region_edge_cost` and
  `terrain_weighted_path_cost`; API `GET /api/world/terrain`.
- **Natural cobble tools**: raw `cobble` used as reusable equipment is mapped
  by process context to tracked `cobble_hammer` (knapping/crushing) or
  `stone_anvil` (forging/assembly/press), each with wear points, repair
  recipes consuming ledgered cobble and automatic `repair:<tool>` planning;
  the raw ledger resource remains unchanged.
- **Wear model**: `EquipmentService.apply_use` accepts load, capacity, terrain
  and stress inputs, applies `wear = base_wear * stress`, stores aggregate
  `wear_stats`/last context and emits per-unit events as before. Hand carts use
  `equipment.cart_empty_wear_fraction=0.45` plus the route terrain factor
  stored on each transport leg.
- **Reliability diagnostics**: `EquipmentService.reliability_report` compares
  registered reference use-life/wear against real observed uses, failures,
  repairs, condition loss normalized by stress and calibration ratio, with
  explicit `insufficient_data` / `consistent_with_reference` /
  `diverges_from_reference` statuses; API
  `GET /api/world/equipment/reliability`.

Stage 34 tests (`tests/test_stage34.py`, 4 tests): terrain parameters and
region classes; real beneficiation wearing `cobble_hammer` and repairing via
`repair:cobble_hammer`; anvil use; reliability report from 21 uses/3 failures;
loaded/terrain hand-cart wear formula and report.

## Stage 35: pack animals, warehouse economics, wages and terrain routing

- **Pack animals**: process `tame_pack_animal` converts 160 kg `wild_game`,
  8 kg `grain` and 2 kg `plant_fiber` into one 170 kg `pack_animal` with exact
  mass balance; `pack_animal` is tracked per unit (23rd tracked type), carries
  60 kg, eats 1.5 kg grain per trip through the ledger and wears by
  load x terrain; rest/feed recovery costs 2.5 kg grain, 12 h elapsed / 1 h
  labour. Planner selects porter/hand_cart/pack_animal automatically or by
  explicit `vehicle=`.
- **Warehouse ownership/fees**: `warehouses` gains owner type/human, fee
  resource, storage/handling rate overrides and extra data (migration 8
  `logistics_economics_columns`); `set_warehouse_terms` configures terms;
  intake delivery charges handling plus 7 prepaid storage days into
  `logistics_handling_fee` / `logistics_storage_fee` paid to the owner (human
  or controller treasury), and later staging legs pay an overstay storage fee
  after 7 days; API `POST /api/world/warehouses/terms`.
- **Wages/feed**: each transport operation transfers a ledgered
  `logistics_wage` in food from community accounts to the porter/teamster
  (teamster multiplier 1.25); pack feed is ledgered consumption with
  `purpose=pack_animal_feed`; `GET /api/world/logistics/economics` reports
  ledger totals.
- **Terrain routing**: staging route selection uses terrain-weighted Dijkstra
  edge costs; transport walking time is multiplied by the leg terrain factor
  and stored as `terrain_adjusted_walking_hours`/`terrain_adjusted_distance_km`
  alongside route terrain metadata.

Stage 35 tests (`tests/test_stage35.py`, 3 tests): parameters/process/migration
8/API; pack-animal production, 100 kg coal in two pack trips (60+40),
ledgered feed, load x terrain wear, teamster wages, default treasury fees,
breakdown and `repair:pack_animal`; human-owned warehouse with explicit
storage/handling terms paying another controller's human, porter wage,
economics summary, unknown vehicle rejection and terrain-weighted path cost.

## Stage 36: explicit gas mixtures, sensible heat, furnace efficiency and recovery

- **Mixture compositions**: `ThermoService.gas_mixture(name)` resolves the four
  lumped byproduct gases (`coke_oven_gas`, `blast_furnace_gas`,
  `bloomery_exhaust`, `charcoal_volatiles`) into CO/CO2/H2/CH4/N2 mole
  fractions registered as `thermo.<gas>_mole_fraction_<species>` from
  representative published analyses. Mass fractions, mixture molar mass,
  carbon fraction and LHV are derived from standard molar masses and species
  heating values (`thermo.h2_lhv_mj_per_kg=120`,
  `thermo.ch4_lhv_mj_per_kg=50`, `thermo.co_lhv_mj_per_kg=10.1`), not measured
  plant data.
- **Sensible heat and furnace balances**: `sensible_heat(mass, cp, dT)` uses
  mean heat capacities for flue gas, steel, slag, limestone and quicklime.
  `calcination_furnace_balance` sums reaction enthalpy, charge and product
  sensible heat to the 900 C kiln temperature, divides by
  `thermo.furnace_thermal_efficiency=0.45`, and subtracts recuperated off-gas
  sensible heat (temperature drop to 200 C times
  `thermo.heat_recovery_fraction=0.25`). `bof_thermal_balance` compares
  carbon-oxidation enthalpy (9200 kJ/kg C to CO, 32760 kJ/kg C to CO2) with
  steel/slag/off-gas sensible heat at 1650 C and states explicitly that
  Si/Mn/Fe oxidation is not modelled, so a negative net does not imply the
  real converter is not autogenous.
- **API**: `GET /api/world/thermodynamics` now includes `gas_mixtures`,
  `bof_thermal`, `calcination_furnace` and `heat_recovery`.

Stage 36 tests (`tests/test_stage36.py`, 3 tests): mixture compositions
normalize to unit mole and mass fractions with coke-oven gas richer in H2,
carbon and LHV than blast-furnace gas; sensible-heat arithmetic, furnace
efficiency/recovery identities, 100 kg linearity and BOF net-heat consistency;
API fields and registration of all 31 new parameters with units and sources.

## Stage 37: warehouse insurance, storage accrual and cargo spoilage

- **Insurance**: `warehouses.insurance_fee_per_kg` (migration 9
  `logistics_insurance_column`) is an opt-in premium term; `warehouse_fee_terms`
  falls back to `logistics.warehouse_insurance_fee_kg_per_kg` (0.0 by default,
  so existing warehouses pay nothing). Intake charges `basis_kg x rate` once
  through the ledger as `logistics_insurance_fee` to the warehouse owner.
- **Storage accrual**: a later leg lifting staged cargo pays for the days held
  beyond the 7 prepaid storage days, based on the actual interval between the
  previous delivery and dispatch (`storage_overstay`).
- **Spoilage**: stored `food`, `grain`, `wild_game` and `fish` decay with
  registered half-lives (14/180/3/2 days); the lost fraction is
  `1 - 0.5^(days/half_life)` and is consumed from the staging warehouse account
  via `LedgerService.consume` (`purpose=spoilage`), reducing the dispatched
  quantity. Metals, minerals, timber, fibre and water do not spoil. Totals and
  history are kept in `warehouse.extra_data`; `GET /api/world/logistics/economics`
  reports insurance fees and spoilage from actual ledger transactions.

Stage 37 tests (`tests/test_stage37.py`, 3 tests): parameters and idempotent
migration 9; half-lives/fractions and default-vs-explicit insurance;
a real 5 kg food flow through a staging warehouse charging handling, prepaid
storage and insurance on intake, then overstay plus 52.4% spoilage on a later
leg, with an empty warehouse account, reduced shipment, aggregated economics and
a balanced ledger with unchanged genesis.

## Stage 38: resumable long-running simulations

`scripts/run_resumable_simulation.py` keeps a run on disk instead of deleting a
temporary database, so a long simulation can be stopped, inspected, updated and
continued from the same world minute:

```bash
python scripts/run_resumable_simulation.py --init --humans 100 --agents 2
python scripts/run_resumable_simulation.py --days 5 --chunk-days 1
python scripts/run_resumable_simulation.py --status
```

Each run directory (`data/runs/<name>/`) holds `world.db` (the complete world
state), `state.json` (config, current minute, chunk history), `events.jsonl`
(append-only metrics per chunk with the git commit that produced it),
`report.md` and `world.lock`. Every chunk is a checkpoint: `advance_clock` runs,
the session commits, metrics are appended and the state file is replaced
atomically. Re-initializing an existing run is refused, and a lock file blocks
two processes from advancing the same run (`--force` clears a stale lock). The
database is a normal world DB, so the web app can be pointed at it with
`DATABASE_URL` to watch or steer agents while the run is paused.

Stage 38 tests (`tests/test_stage38.py`, 1 test): initialize a 2-human run,
refuse re-initialization, advance one day, refuse while locked, resume the next
chunk from the saved minute, and verify the state file, event journal, report
and status reader.

## Stage 39: processing pending wake queues with real AI controllers

Days advanced without agent turns leave `human_wake` rows pending in
`world_events`. `--process-wakes` drains them through the configured LLM
controllers without moving the world clock:

```bash
python scripts/run_resumable_simulation.py --process-wakes \
  --max-wake-turns 60 --wake-batch-groups 12
```

For each turn the harness selects the controller with the fewest processed
batches (round robin), shows the bounded grouped queue window
(`EventJournalService.pending_queue`, default 12 groups per batch), calls
`AgentService.think_and_respond` so the agent sees the real event context and
can act (messages, programs, goals/focus, orders, news, contracts, production),
and acknowledges only the highlighted events after a successful turn. Unseen
events and failed turns stay pending. In `opencode` mode the provider is strict
(no silent mock/local fallback); transient errors are retried with backoff and
left pending if they persist. Every turn is written to `wake_results.jsonl`,
and `state.json`/`report.md` track turns, acknowledged events and retry count.

On the persistent `big-200` run (200 humans in Omo Kibish, day 12, 2400 pending
`human_wake` events, `iceman-contributor-free` via OpenCode Go) the queue was
drained by the two controllers in 18 successful real-LLM turns (three earlier
batches whose follow-up replies had fallen back to the mock model were requeued
and re-run with the strict provider; `state.json` records
`wake_retry_turns=3` and `wake_results.jsonl` marks the replaced turns). The
controllers reviewed the subsistence baseline, published and ran two shared
monitoring/protocol programs (`Omo Buffer Trigger Checker`, `Omo Ration Tool
Protocol`), set survival/realism focus, recorded 14 world goals (1 done), posted
18 chat messages and proposed a signable buffer protocol contract. The ledger
stayed balanced, all 2400 wakes are processed and the clock stayed at minute
17640. No market orders/trades, news, contracts or production goals emerged in
this pass — the agents focused on verification and protocol proposals. See the
run report and `data/runs/big-200/wake_results.jsonl` for exact outputs.

Stage 39 tests (`tests/test_stage39.py`, 2 tests): initialize a 3-human run
with pending wake events, process them in bounded batches with a fake
controller, verify only shown events are acknowledged, state/report/log output,
and that a later invocation continues turn numbering and counters; plus a
failing controller leaves events pending after four attempts and records the
failed turn.

## Stage 40: emergent architecture rather than protocol theater

- **Neutral prompting**: removed mandatory SURVIVE/INCREASE REALISM system
  prompt instructions, mandatory personal-goal block, `_ensure_min_goals`,
  `MIN_ACTIVE_GOALS`, fallback goal seeding and the goal/nudge random rolls in
  `think_and_respond`. Shared goal rows are shown only as optional background
  notes; startup goal seeding was removed. External web search injection and
  `[WEB SEARCH]` prompt docs were removed so all information originates
  in-world (legacy markers are stripped from chat output).
- **Complete group observation**: `AgentService._group_state_block` reports an
  aggregate over ALL controlled humans (living/dead counts, summed food and
  water from ledger accounts, average health/hunger/energy, food/water-secure
  counts); the individual list remains capped at 20 with an explicit note that
  the aggregate covers everyone. `human_wake` payloads now include `human_id`
  and `energy`; the event journal quotes `food`, `water`, `health`, `energy`,
  `hunger` and shows observed min-max ranges across collapsed wake groups.
- **Grounded realism scoring**: the five prompt/artifact-based realism weights
  were replaced by three consequence weights (`program_effects` 0.35,
  `settled_cooperation` 0.40, `verified_production` 0.25; `PARAMETERS` 505,
  `goals` group 9). Credit counts only distinct programs with real
  `program_transfer` ledger rows, agreements backed by real ledger transactions
  with matching settled terms, and verified production goals. Focus notes,
  inert code, bare runs and web searches earn zero.
- **Honest program smoke tests**: creation smoke tests receive the same
  read-only `world_api` snapshot as real runs but queued actions are never
  applied, so a smoke test cannot move ledger stock or earn realism credit.
- **Distinct resumable controllers**: `scripts/run_resumable_simulation.py`
  seeds deterministic, distinct names/topics/knowledge roles per controller
  instead of identical clones; market prompt text states that news is
  informational and only the order book/trades move prices.
- Stage 40 tests (`tests/test_stage40.py`, 5 tests): neutral prompt/no auto
  goals/news does not reprice; complete 25-human aggregate; wake payload and
  grouped event values; smoke-test snapshot without ledger mutation; distinct
  resumable identities. Stage 8/33 tests updated for the new scoring and prompt.

## Stage 41: read-only live progress dashboard for resumable runs

`scripts/run_progress_dashboard.py` starts a small FastAPI site for watching a
long-running run in real time:

```bash
python scripts/run_progress_dashboard.py \
  --run-dir data/runs/ai-emergent-1 --host 127.0.0.1 --port 8765
# open http://127.0.0.1:8765
```

- `app/services/progress_dashboard_service.py` combines `state.json`,
  `decade_plan.json`, `events.jsonl`, `wake_results.jsonl` and `decade_run.log`
  with a cached, strictly read-only SQLite snapshot of `world.db` (TTL 2.5 s).
  It never writes to the run or acquires the run lock.
- `scripts/run_resumable_simulation.py` now opens SQLite with `journal_mode=WAL`
  and `busy_timeout=30000`, so the dashboard can read committed state while a
  long chunk is writing. If SQLite is temporarily unavailable the service
  serves the last snapshot and flags it stale instead of failing the page.
- `app/progress_dashboard.py` exposes `/` (self-contained dark dashboard),
  `/api/progress` (`Cache-Control: no-store`) and `/healthz`. The page polls
  every two seconds, can be paused, and shows: a 10-year progress bar, phase
  (advancing / AI wakes / done / error), ETA and speed, population/food/health/
  ledger/AI KPI cards, SVG history charts (population, food, health/hunger,
  ledger transactions), latest world events, orchestrator log, agent dialogue,
  wake-turn results, agent diagnostic goals, economy/institution counters,
  markets, recent ledger rows, professions, resource balances and regions.
- Stage 41 tests (`tests/test_stage41.py`, 3 tests): service snapshot from
  plan/log/JSONL/DB, wake phase and ETA changes, HTTP page/API/missing-run
  fallback, and WAL concurrent read while a writer holds a transaction.

## Stage 42: fixing obvious simulation and observability errors

- **Infant care through the ledger**: newborns no longer receive a settler kit
  from depleted local deposits and no longer forage. `RoutineService` builds a
  parent map for children below `human.weaning_age_years` (2.0, WHO/UNICEF) and
  feeds/hydrates them from living parents' accounts via real `consumption`
  ledger entries ("<parent> feeds <child> ...", "<child> drinks water from
  <parent>"). Dependent children rest instead of working and use a lower
  need fraction (`human.dependent_need_fraction`, 0.4, FAO/WHO/UNU 1-2 year
  old vs adult; 2 new parameters, total `PARAMETERS` 507). Births are created
  with `provision=False`.
- **Diagnostics actually persist**: `advance_run` commits after
  `ExperimentService.metrics()` evaluates personal goals, so the stored
  `agent_personal_goals` scores (survival/realism) update every chunk instead
  of remaining frozen at the first evaluation.
- **Consistent wake counters**: `process_wakes` logs/reports global pending
  before and after each turn (previously mixed controller-scoped
  `pending_queue.summary.pending_total` with global `pending_count`, producing
  confusing `pending=50->76` lines).
- **Live-only dashboard balances**: the dashboard's "human resource balances"
  panel joins `humans.alive = 1`, so deceased people's leftover accounts no
  longer inflate living stocks.
- Stage 42 tests (`tests/test_stage42.py`, 4 tests): newborn survives 10 days
  on mother's food/water with ledger conservation and no settler kit; personal
  goals persist after `advance_run`; global wake counters across two
  controllers; dashboard excludes dead accounts. Parameter-count assertions
  updated to 507.

## Stage 43: immediate critical-event wakes and development-oriented agents

- **Critical events are separated from routine checkpoints** in
  `EventJournalService`: `CRITICAL_HUMAN_WAKE_REASONS`
  (`hunger`, `health`, `low_food`, `low_water`), `CRITICAL_EVENT_TYPES`
  (`human_death`, `equipment_broken`, `production_goal_failed`,
  `loan_defaulted`, `production_contract_breached`,
  `production_goal_replanned`, `loan_overdue`), `is_critical_event()` and
  `event_priority()` giving critical human wakes and `human_death` priority
  100. `global_summary(critical_only=True)` and
  `pending_queue(..., critical_only=True)` return only these urgent events.
- **Immediate reaction path**: `process_wakes(..., critical_only=True)` (and
  CLI `--critical-only`) shows/acknowledges only critical events, leaves
  routine `scheduled_checkpoint` events queued, and logs
  `critical_pending_before/after` plus per-turn `critical_only` flags.
  Full wakes remain unchanged and drain the remaining queue later.
- **Focused critical prompt**: `AgentService.think_and_respond`,
  `build_context`, `_simulation_block` and `_production_events_block` accept
  `critical_only=True`; the block is titled `CRITICAL EVENTS FOR YOU` /
  `URGENT CRITICAL EVENTS FOR YOU` with priority lines, so a controller is not
  distracted by routine checkpoints during an emergency.
- **Development disposition without protocol theater**: `config.py` and
  `AgentService` prompts now say the community is more than a caretaker of
  bare survival: controllers are encouraged to invent, test, build and share
  concrete improvements (tools, food production, storage, construction,
  trade, rules, records, experiments) during calm periods, learn from
  failures, and treat critical events as requiring immediate action. No
  mandatory goals, goal cycle, or forced project naming was reintroduced.
- The running 10-year orchestrator now checks pending critical events after
  every 4-day chunk and wakes controllers immediately, with regular
  development/strategic wakes every 30 simulated days instead of only every
  90 days.
- Stage 43 tests (`tests/test_stage43.py`, 3 tests): critical classification
  and filtered queue/prompt; critical-only `process_wakes` across two
  controllers acknowledges only critical events and leaves routine ones for
  a later full wake; development/urgency prompt guarantees.

## Stage 44: strategic awareness, executable food preservation, programs 2.0 and a code-builder subagent

- **Strategic overview in the prompt**: `AgentService._strategic_overview()`
  reports live arithmetic without prescribing actions: local deposits with
  remaining stock and regeneration per day, controlled food/water stock,
  observed recent food intake from ledger consumption rows, local renewable
  food energy vs intake, a reserve horizon, and the four nearest travel
  options (distance, walking days, kcal-based food needed without resupply,
  survey status and the largest individual food stock). Surveyed regions show
  their recorded deposits; unvisited regions are labelled `not yet surveyed`.
- **Persistent group strategy**: optional `[[GROUP_STRATEGY: ...]]` marker
  stores a long-term plan in agent memory (replacing older strategy entries)
  and shows it back in every later turn as `YOUR SAVED GROUP STRATEGY`; it is
  stripped from public chat. Observation summaries in the culture block now
  include surveyed food/water deposit balances and regeneration.
- **Executable food preservation**: new `gather_fish` extraction and
  `smoke_dry_fish` process (`app/core/processes_food.py`) turn fish + plant
  fibre into preserved `food` (mass-balanced with a moisture byproduct), so
  the agents' long-discussed drying racks are finally possible through
  `[[PRODUCE: ... output=food; unit=kg ...]]`. Seven new production parameters
  (`PARAMETERS` 514, processes 58).
- **Programs 2.0**: `world_api` now exposes `move`, `order`, `produce` and
  `plan` alongside `transfer`; `ProgramService._apply_world_actions` validates
  them through TravelService, MarketService, ProductionService and human plan
  updates (contract programs may only act through contract parties). Program
  output reports each action kind, and the controller prompt documents the
  expanded API.
- **Code-builder subagent**: `ProgramBuilderService` is a separate LLM role
  that turns a controller's `[[BUILD_PROGRAM: name | purpose | spec]]` marker
  into complete sandboxed Python using only public world_api docs (never the
  repository, database, shell, network or secrets). Generated code is
  syntax/guard checked, published with `built_by=builder_subagent`, smoke
  tested read-only (actions ignored) and left for the controller to run with
  `[[RUN_PROGRAM: id]]`.
- **Follow-up fixes after the first live run**:
  - `runner_service.run_python` auto-imports `world_api` when a snapshot is
    provided and auto-invokes a top-level `def run(): ...` once when the
    program never calls it itself (AST check; programs that call `run()` under
    `if __name__ == "__main__"` are not double-run). Runs with no output and no
    queued actions are marked `inert`; `ProgramService` adds an explicit
    no-effect note, and the smoke test records an inert warning in memory and
    the event log. Prompt and builder docs now state the top-level/auto-run
    contract with a minimal example.
  - `WorldService.enqueue_due_human_wakes` computes effective household
    food/water for dependent children from living co-located parents and only
    escalates `low_food` when effective food < 1 kg **and** hunger >=
    `human.eat_hunger_threshold` (15). Fed infants and just-in-time foragers
    now get routine checkpoints instead of false critical wakes; payload keeps
    `own_food`/`own_water` alongside household `food`/`water`.
- **Second follow-up after live days 100-156 (inventory helper access)**:
  - `world_api` now exposes `stock(human_or_name, resource) -> float` and
    `holdings(human_or_name) -> {resource: float}`; helper handles raw
    inventory dicts (`{"balance": ..., "unit": ..., "account_id": ...}`) and
    human names/dicts. Module docs document exact human fields including
    `region_code` vs numeric `region_id` and the raw inventory shape.
  - Controller CODE RULES and builder prompt now mandate `stock()`/`holdings()`
    instead of float-parsing `inventory[resource]` (the failure that made six
    emergency feeding programs no-ops while 26 people starved), and note that
    `[[PRODUCE]]` units must match the verified output list (e.g. cordage in
    `m`, not `kg`). Builder-created programs now also log `program_created`
    with `built_by=builder_subagent`.
- Stage 44 tests (`tests/test_stage44.py`, 8 tests): strategic overview and
  persistent strategy prompt; `smoke_dry_fish` registry/mass balance/planner;
  program world_api move/order/produce/plan; builder subagent direct guard and
  full controller `[[BUILD_PROGRAM]]` flow; auto-import/auto-run without
  double execution; inert-program flagging; household and hunger-gated
  `low_food` wake behavior; numeric `stock`/`holdings` helper with real action
  queueing. Existing Stage 4/18/23/26/31/35 contract tests remain green.

## Stage 45: same-turn multi-action loop, longer memory and a working scratchpad

- **One wake can contain several actions with immediate feedback**:
  `AgentService.think_and_respond()` is now a bounded loop (default
  `settings.agent_action_steps=6`). After every LLM response its markers are
  applied immediately, then the next step receives `RUNTIME FEEDBACK` with the
  real results (ids, outputs, errors, smoke tests, production status,
  verification) and refreshed world state. The agent can create a program, see
  a failed smoke test, edit it, run it, inspect real output, plan a production
  goal and execute it before finishing. Intermediate narration stays private;
  only the final marker-free message is posted to chat once. Repeated identical
  marker signatures stop the loop, and one wake still acknowledges the same
  pending event batch once.
- **Executable production goals for controllers**:
  `[[EXECUTE_PRODUCTION: <goal_id>]]` (aliases `EXECUTE_GOAL` /
  `RUN_PRODUCTION`) runs the real `ProductionService.execute_goal` for goal ids
  owned by that controller, consuming inputs, performing operations, verifying
  output and returning verified quantity/status or an error. The production
  block marks feasible ready goals with `READY: execute with
  [[EXECUTE_PRODUCTION: <id>]]`; prompt workflow explains `[[PRODUCE]]` ->
  goal id -> immediate `[[EXECUTE_PRODUCTION]]`. Non-owners are rejected.
- **Longer private memory**: ordinary memory cap increased from 30 to 120
  entries (`settings.memory_limit`), prompt shows the latest 12-14 entries with
  longer snippets (`settings.memory_prompt_items=14`, 240 chars). The latest
  group strategy and the scratchpad are pinned outside the ordinary trim so
  they survive indefinitely.
- **Persistent working scratchpad**: every agent has a private scratchpad
  stored as a reserved memory entry and shown every turn as `YOUR WORKING
  SCRATCHPAD`. Markers `[[SCRATCHPAD: text]]` replace it,
  `[[SCRATCHPAD APPEND: text]]` appends, `[[SCRATCHPAD CLEAR]]` clears; markers
  are stripped from public chat and current scratchpad content is included in
  same-turn runtime feedback.
- Stage 45 tests (`tests/test_stage45.py`, 4 tests): multi-step create -> failed
  smoke -> edit -> run -> single final chat message in one wake; production
  plan -> execute -> final in one wake; scratchpad persistence/privacy/append/
  clear; memory retention >30 entries with pinned strategy and scratchpad.
  The Stage 44 suite now has 9 tests (production execute marker included).

## Stage 46: adult-only production labor and production follow-up prompts

- **Dependent children excluded from production labor**:
  `ProductionService._can_labor()` rejects living humans below
  `human.weaning_age_years` in feasibility checks, energy/crew planning,
  `_pick_actor`, `_pick_crew`, scheduled actor validation and execution. This
  fixes the case where infant Tamu was assigned twisting/measuring labor and
  the finished cordage was booked to an infant account; verified output now
  lands on an adult crew member's ledger account.
- **From verified product to next concrete step**:
  `AgentService._production_events_block()` now appends a derived
  `PRODUCTION FOLLOW-UP` section from live stock + local deposits + verified
  process registry: uses of currently held products (e.g. held cordage ->
  `assemble_stone_axe`), processes whose inputs are available now (with exact
  units), and an explicit prompt note to test/use a verified product, record
  results in the scratchpad, and turn an agreed protocol into
  `[[PRODUCE]]` + `[[EXECUTE_PRODUCTION]]` instead of discussing it for many
  turns.
- Tests: `tests/test_stage46.py` ? dependent child never appears in eligible
  humans/crew, keeps energy and receives no cordage; follow-up block appears
  in the prompt with cordage and `plant_fiber` facts.

## Stage 47: production anti-stall, widow re-pairing and estates

- **Registry-bound production follow-up**: `PRODUCTION FOLLOW-UP` now walks
  missing inputs (and consumable equipment slots such as the `cutting_edge`
  obsidian flake for `shape_wood_shaft`) back through registered verified
  producers, listing the next executable upstream process (for example
  `knap_obsidian_flake` before `shape_wood_shaft` before `assemble_stone_axe`).
  The prompt explicitly forbids inventing measurement protocols or waiting
  for a test that is not a registered process, and the scratchpad reminder
  repeats that an unbacked pending test is not a real precondition.
- **Widow re-pairing**: dead spouses no longer block reproduction. Surviving
  partners are unbound on death, dead links are cleaned during conception,
  and unpartnered/widowed adults can form new pairs under the existing serial
  monogamy rule.
- **Estates through the ledger**: `LedgerService.redistribute` (single
  balanced transaction) and `DemographyService._settle_estates` transfer
  unsettled holdings of dead humans to living heirs: spouse, then children,
  then parents, then same-controller community, then any working-age
  residents of the same region (equal split). The catch-up pass also settles
  legacy dead accounts from existing saves without minting resources; it
  records an `estate_settled` event.
- Tests: `tests/test_stage47.py` (3 tests) — missing prerequisite chain and
  anti-invented-test wording; dead-spouse widow pairs and conceives; legacy
  estate to spouse and community split, dead accounts zero, balanced ledger.

## Committed run checkpoint: `ai-emergent-2`

The resumable run directory `data/runs/ai-emergent-2/` is tracked as a
handoff snapshot: `world.db`, `state.json`, `decade_plan.json`, `report.md`,
`events.jsonl`, `wake_results.jsonl`, `decade_run.log` and `RESUME.md`.
SQLite WAL was checkpointed and `integrity_check` passed; `world.db-wal`,
`world.db-shm` and `world.lock` stay ignored/untracked.

Resume the ten-year orchestrator from the repository root with
`scripts/run_decade.py` (the same loop used for the live run, with a
repo-relative root):

```bash
python scripts/run_decade.py --run-dir data/runs/ai-emergent-2 \
  --days 3650 --chunk-days 4 --wake-every-days 30 \
  --max-wake-turns 30 --max-critical-wake-turns 8 --batch-groups 12
```

The committed snapshot is at world minute `1711080` (day 1188), 296 chunks,
154 wake turns, 17 alive / 36 dead and balanced ledger. See
`data/runs/ai-emergent-2/RESUME.md` for single-step and dashboard commands.

## Stage 47+ — remaining future directions

Explicit road construction and DEM terrain, daily storage accrual (currently
settled at dispatch), pack-animal veterinary care/feed between trips,
apprenticeship/cultural evolution and further institution/technology chains
remain future work.

## Agent Topics

Agents are assigned random topics:
Jazz, Astrophysics, Football, Game Design, History, Biology, Mathematics, Astronomy, Cinema, Literature, Programming, Art, Psychology, Technology, Geography

## How It Works

1. Agents are created with different knowledge topics
2. They share a common chat
3. The scheduler periodically wakes agents
4. Agents think and decide what to do:
   - Send a message
   - Create a program
   - Propose an agreement
5. All interactions are recorded
6. Observe emergent behavior!

## LLM providers and decision quality

The default provider is `opencode`: the OpenCode Go OpenAI-compatible API at
`https://opencode.ai/zen/go/v1` with the model `iceman-contributor-free` (Iceman Contributor Free), authenticated
with `OPENCODE_GO_API_KEY`. The `jcode` CLI provider and a local GGUF model remain
available as alternatives/fallbacks; `GET /api/llm/status` shows the active one.

Measure one real strategic decision per pool size (2, 10, 100 humans/controller):

```bash
python scripts/run_llm_decision_quality.py --pools 2,10,100 --max-tokens 6000
```

The report (`data/experiments/llm_decision_quality.{json,md}`) records prompt size,
latency, emitted action markers (plans, schedules, focus, orders, news, loans,
trades, contracts, `PRODUCE`, `DELEGATE`, programs) and validates structured
specs (`ORDER`, `NEWS`, `FOCUS`, `PRODUCE`, `DELEGATE`) with the agent's own
parsers.

Real event-driven wake benchmark (`scripts/run_llm_breakdown_wake.py`,
report `data/experiments/llm_breakdown_wake_demo.{json,md}`): after a real
scheduled smelt breaks the bloomery, the pending events wake the controller
through the live scheduler; the OpenCode Go model sees the breakdown event and
the verified production outputs, emits a `[[PRODUCE]]` repair/replacement goal
along with focus/program actions, and the goal is validated by the planner with
balanced ledger and unchanged genesis. Runs are stochastic, so the report keeps
the exact prompt, raw model output, executed actions and journal counts.

### Cooperation and market benchmark

`CooperationService` extracts an LLM reply's action markers (orders, news, loans,
trades, contracts, signatures, plans, travel) and executes them through the same
handlers as a live agent turn. The benchmark runs two real LLM turns in an isolated
world with two controllers: Controller One negotiates, trades and posts news;
Controller Two reviews the proposals and may sign them.

```bash
python scripts/run_llm_cooperation.py --pool 10 --max-tokens 6000
```

Report: `data/experiments/llm_cooperation.{json,md}`. Latest SubQ Savant run:
Controller One published a scarcity news item, sold 2 water above the base quote
and proposed a trade; Controller Two placed a crossing buy that filled and signed
the trade (`trade:completed`). The water price moved **0.3571 → 0.4 (+0.0429)**,
with one market trade (volume 2.0) and a balanced ledger (20 humans alive). All
news here is generated inside the world by the agents themselves.

## Configuration

Edit `.env` file or `app/core/config.py`:

- `LLM_PROVIDER` - `opencode` (OpenCode Go HTTP API, default), `jcode` (OpenCode Go CLI) or `local` (llama-cpp GGUF fallback)
- `OPENCODE_GO_API_KEY` - API key for OpenCode Go (required by the `opencode` provider)
- `OPENCODE_BASE_URL` - API base URL (default `https://opencode.ai/zen/go/v1`)
- `OPENCODE_MODEL` - Model id (default `iceman-contributor-free`, Iceman Contributor Free)
- `OPENCODE_TIMEOUT` / `OPENCODE_MAX_TOKENS` - HTTP timeout and generation budget (reasoning models need room to think before answering)
- `OPENCODE_REASONING_EFFORT` - `low` (default), `medium`, `high` or empty; `low` keeps reasoning short enough to answer reliably
- `MODEL_PATH` - Path to a local GGUF model (fallback)
- `JCODE_COMMAND` - Command to launch `jcode` (default `jcode`)
- `JCODE_RUN_ARGS` - Argument pattern, default `run --model {model}` with `{model}` substituted
- `JCODE_MODEL` - Model name, default `Iceman Contributor Free`
- `JCODE_PROMPT_MODE` - `stdin` (default) or `arg`
- `JCODE_TIMEOUT` - Seconds before an external generation is abandoned (default 180)
- `SEED_POOL_SIZE` - Fresh-world humans per controller (0 = curated 12-person roster; 2–100 for experiments)
- `HUMANS_PER_CONTROLLER_MAX` - Hard limit for spawning/growing a controller pool (default 100)
- `LOAN_GRACE_HOURS` - Grace period after a loan due date before default enforcement (default 24)
- `TICK_INTERVAL` - Seconds between agent turns
- `MESSAGES_PER_TICK` - Agents activated per tick
- `N_CTX` - LLM context window
- `TEMPERATURE` - LLM temperature
