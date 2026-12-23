"""Stage 35 tests: pack animals (capacity/feed/wear), warehouse ownership and
ledgered storage/handling fees, porter/teamster wages and terrain routing."""
import asyncio
import os

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.routes import (
    WarehouseTermsRequest, world_logistics_economics, world_warehouse_terms,
    world_logistics,
)
from app.core.migrator import has_column, run_migrations
from app.core.parameters import PARAMETERS, by_group, get as param
from app.core.process_registry import default_registry
from app.models.models import (
    Account, Agent, Base, EquipmentState, Human, LedgerTransaction,
    LogisticsShipment, Region, ResourceDeposit, Warehouse,
)
from app.services.equipment_service import (
    EquipmentService, TRACKED_EQUIPMENT, equipment_wear_points,
    load_stress_factor, repair_recipe,
)
from app.services.ledger_service import LedgerService
from app.services.logistics_service import LogisticsError, LogisticsService
from app.services.production_service import ProductionError, ProductionService
from app.services.terrain_service import (
    region_terrain_factor, route_terrain_for_path, terrain_weighted_path_cost,
)
from app.services.world_service import WorldService


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="stage35.db", two_agents=False):
    db = os.path.join(tmp_path, name)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    s = Session()
    s.add(Agent(id=1, name="Controller One", topic="Anthropology",
                knowledge="k", memory=[]))
    if two_agents:
        s.add(Agent(id=2, name="Controller Two", topic="Economics",
                    knowledge="k", memory=[]))
    await s.commit()
    await WorldService(s).seed_world()
    humans = list((await s.execute(select(Human).order_by(Human.id))).scalars().all())
    return engine, s, humans


async def _deliver(s, human, resource, qty):
    ledger = LedgerService(s)
    dep = (await s.execute(
        select(ResourceDeposit).where(ResourceDeposit.resource_type == resource)
        .order_by(ResourceDeposit.id).limit(1)
    )).scalar_one()
    src = await ledger.find_account("deposit", dep.id, resource)
    dst = await ledger.get_or_create_account("human", human.id, resource, dep.unit)
    await ledger.transfer(
        src.id, dst.id, qty, kind="extraction",
        description=f"Stage 35 stock: {resource}", sim_minute=360,
        meta={"test_stock": resource},
    )
    await s.commit()


async def _genesis_count(s):
    return int((await s.execute(
        select(func.count(LedgerTransaction.id)).where(
            LedgerTransaction.kind == "genesis"
        )
    )).scalar_one())


def test_stage35_parameters_process_migration_and_api(tmp_path):
    assert len(PARAMETERS) == 502
    groups = by_group()
    assert len(groups["logistics"]) == 20
    assert len(groups["equipment"]) == 4
    for key in (
        "logistics.pack_animal_capacity_kg",
        "logistics.pack_animal_feed_kg_per_trip",
        "logistics.pack_animal_empty_wear_fraction",
        "logistics.porter_wage_kg_food_per_labor_day",
        "logistics.porter_min_wage_kg_food_per_trip",
        "logistics.teamster_wage_multiplier",
        "logistics.warehouse_storage_fee_kg_per_kg_day",
        "logistics.warehouse_handling_fee_kg_per_kg",
        "logistics.warehouse_storage_included_days",
        "production.pack_animal_wild_game_kg",
        "production.pack_animal_mass_kg",
        "production.pack_animal_tame_elapsed_hours",
        "production.repair_pack_animal_grain_kg",
        "production.pack_animal_wear_points_per_use",
    ):
        assert key in PARAMETERS, key
        assert PARAMETERS[key].source and PARAMETERS[key].description
    registry = default_registry()
    assert len(registry.all()) == 56
    assert registry.validate_all()["valid"] is True
    tame = registry.get("tame_pack_animal")
    assert tame is not None and tame.verified and tame.mass_balance_ok()
    assert [(f.resource, f.amount, f.unit) for f in tame.inputs] == [
        ("wild_game", 160.0, "kg"), ("grain", 8.0, "kg"),
        ("plant_fiber", 2.0, "kg"),
    ]
    assert [(f.resource, f.amount, f.unit) for f in tame.outputs] == [
        ("pack_animal", 1.0, "piece"),
    ]
    assert tame.output_mass_kg() == 170.0
    assert "pack_animal" in TRACKED_EQUIPMENT
    assert len(TRACKED_EQUIPMENT) == 23
    assert equipment_wear_points("pack_animal") == 3.0
    recipe = repair_recipe("pack_animal")
    assert recipe is not None
    assert {(i["resource"], i["amount"], i["unit"]) for i in recipe["inputs"]} == {
        ("grain", 2.5, "kg"),
    }
    assert recipe["elapsed_minutes"] == 12 * 60
    assert recipe["method"] == "fodder_rest_and_hoof_care"

    async def scenario():
        db = os.path.join(tmp_path, "legacy_warehouse.db")
        engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
                # Replace warehouses with the pre-Stage-35 legacy shape.
                await conn.execute(text("DROP TABLE warehouses"))
                await conn.execute(text(
                    "CREATE TABLE warehouses ("
                    "id INTEGER PRIMARY KEY, "
                    "controller_agent_id INTEGER NOT NULL, "
                    "region_id INTEGER NOT NULL, "
                    "name VARCHAR(160) NOT NULL, "
                    "created_at DATETIME)"
                ))
                await conn.execute(text(
                    "INSERT INTO warehouses (id, controller_agent_id, region_id, "
                    "name) VALUES (1, 1, 1, 'Legacy warehouse')"
                ))
                assert not await has_column(conn, "warehouses", "owner_type")
            first = await run_migrations(engine)
            assert 8 in first["applied"]
            assert first["current"] >= 8
            async with engine.begin() as conn:
                for column in (
                    "owner_type", "owner_human_id", "fee_resource",
                    "storage_fee_per_kg_day", "handling_fee_per_kg",
                    "extra_data",
                ):
                    assert await has_column(conn, "warehouses", column), column
                row = (await conn.execute(text(
                    "SELECT name, owner_type, fee_resource FROM warehouses "
                    "WHERE id=1"
                ))).one()
                assert tuple(row) == ("Legacy warehouse", "controller", "food")
                indexes = {
                    str(r[1]) for r in (await conn.execute(text(
                        "PRAGMA index_list(warehouses)"
                    ))).all()
                }
                assert "ix_warehouses_owner_human_id" in indexes
            again = await run_migrations(engine)
            assert again["applied"] == []
            assert 8 in again["skipped"]
            from app.main import app
            paths = app.openapi()["paths"]
            assert "/api/world/warehouses/terms" in paths
            assert "/api/world/logistics/economics" in paths
        finally:
            await engine.dispose()

    run(scenario())


def test_pack_animal_production_feed_wear_and_rest_repair(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "pack_animal.db")
        try:
            human = humans[0]
            await _deliver(s, human, "wild_game", 160.0)
            await _deliver(s, human, "grain", 30.0)
            await _deliver(s, human, "plant_fiber", 2.0)
            ledger = LedgerService(s)
            eq = EquipmentService(s)
            svc = ProductionService(s)
            logistics = LogisticsService(s)
            genesis_before = await _genesis_count(s)

            # Build/tame a pack animal through its real material chain.
            build = await svc.plan_goal(
                1, "pack_animal", 1, "piece",
                {"species": "pack_donkey"}, ["animal_healthy", "mass_balance_ok"],
                title="Tame a pack animal",
            )
            assert build["report"]["feasible"] is True, build["report"]["blockers"]
            assert "tame_pack_animal" in build["report"]["closure_processes"]
            build_sched = await svc.schedule_goal(build["id"])
            build_done = await svc.process_due_operations(
                build_sched["result"]["scheduled_end_minute"], commit=True
            )
            assert build_done["goals_verified"] == [build["id"]]
            stocks = await svc._stock_map([h.id for h in humans])
            assert abs(stocks.get("pack_animal", 0.0) - 1.0) < 1e-9
            units = await eq.list_units(1, "pack_animal")
            assert len(units) == 1 and units[0]["condition"] == 100.0
            balances = await ledger.account_balances("human", human.id)
            assert abs(balances["wild_game"]["balance"]) < 1e-9
            assert abs(balances["grain"]["balance"] - 22.0) < 1e-6  # 30 - 8 tame feed
            assert abs(balances["plant_fiber"]["balance"]) < 1e-9

            # A 100 kg coal transport automatically selects the pack animal
            # (60 kg capacity: 2 trips of 60 + 40 kg).
            goal = await svc.plan_goal(
                1, "coal", 100.0, "kg", {"grade": "raw"},
                ["coal_quality_ok"], title="Coal by pack animal",
            )
            assert goal["report"]["feasible"] is True, goal["report"]["blockers"]
            lnode = next(n for n in goal["nodes"] if n["kind"] == "logistics")
            spec = lnode["specification"]["task_spec"]
            reqs = spec["result_requirements"]
            assert reqs["vehicle_resource"] == "pack_animal"
            assert reqs["capacity_kg"] == 60.0
            assert reqs["trip_count"] == 2
            assert reqs["feed_resource"] == "grain"
            assert reqs["feed_kg_per_trip"] == 1.5
            assert reqs["total_feed_kg"] == 3.0
            ops = [op for op in goal["operations"]
                   if op["action"] == "transport_material"]
            assert [op["parameters"]["amount"] for op in ops] == [60.0, 40.0]
            assert all(op["parameters"]["vehicle_resource"] == "pack_animal"
                       for op in ops)
            assert all(op["parameters"]["feed_kg_per_trip"] == 1.5 for op in ops)
            # Terrain affects walking duration and wear (highlands -> Omo).
            ethiopia = (await s.execute(select(Region).where(
                Region.code == "ethiopian_highlands"
            ))).scalar_one()
            home = (await s.execute(select(Region).where(
                Region.code == "omo_kibish"
            ))).scalar_one()
            expected_terrain = round(
                (region_terrain_factor(ethiopia) + region_terrain_factor(home)) / 2,
                6,
            )
            assert abs(ops[0]["parameters"]["terrain_factor"] - expected_terrain) < 1e-6
            assert ops[0]["parameters"]["terrain_factor"] > 1.0
            assert (ops[0]["parameters"]["terrain_adjusted_walking_hours"]
                    > ops[0]["parameters"]["round_trip_distance_km"]
                    / param("travel.walking_speed_km_per_hour"))

            sched = await svc.schedule_goal(goal["id"])
            done = await svc.process_due_operations(
                sched["result"]["scheduled_end_minute"], commit=True
            )
            assert done["goals_verified"] == [goal["id"]], done
            state = await eq.get_state(1, "pack_animal", 1)
            assert state.status == "operational"
            assert state.use_count == 2
            empty_fraction = float(param(
                "logistics.pack_animal_empty_wear_fraction"
            ))
            wear1 = round(3.0 * load_stress_factor(
                60.0, 60.0, empty_fraction)[0] * expected_terrain, 6)
            wear2 = round(3.0 * load_stress_factor(
                40.0, 60.0, empty_fraction)[0] * expected_terrain, 6)
            assert abs(float(state.condition) - round(100.0 - wear1 - wear2, 6)) < 1e-5
            assert state.condition < 97.0

            # Feed grain consumed through the ledger per trip (2 x 1.5 kg).
            feed_txs = [
                tx for tx in (await s.execute(
                    select(LedgerTransaction).where(
                        LedgerTransaction.kind == "consumption"
                    ).order_by(LedgerTransaction.id)
                )).scalars().all()
                if (tx.meta or {}).get("purpose") == "pack_animal_feed"
            ]
            assert len(feed_txs) == 2
            assert abs(sum(float(tx.meta.get("amount") or 0.0)
                           for tx in feed_txs) - 3.0) < 1e-6
            grain_now = (await ledger.account_balances("human", human.id))["grain"]["balance"]
            assert abs(grain_now - 19.0) < 1e-6  # 22 - 3

            # Teamster wage paid to each porter in the ledger.
            wage_txs = list((await s.execute(
                select(LedgerTransaction).where(
                    LedgerTransaction.kind == "logistics_wage"
                ).order_by(LedgerTransaction.id)
            )).scalars().all())
            assert len(wage_txs) == 2
            assert all((tx.meta or {}).get("wage_role") == "teamster"
                       for tx in wage_txs)
            assert all((tx.meta or {}).get("wage_resource") == "food"
                       and float(tx.meta.get("total_wage") or 0.0) > 0
                       for tx in wage_txs)

            # Ledgered warehouse fees (handling + 7-day storage) by default
            # accrue to the controller treasury; warehouse stock still only
            # holds cargo.
            warehouses = await logistics.list_warehouses(1)
            assert len(warehouses) == 1
            wh = warehouses[0]
            assert wh["owner_type"] == "controller"
            assert "coal" in wh["stock"]
            assert abs(wh["stock"]["coal"]["balance"] - 100.0) < 1e-6
            assert wh["fees_collected"]["handling:food"] == round(100.0 * 0.002, 6)
            assert wh["fees_collected"]["storage:food"] == round(100.0 * 0.001 * 7, 6)
            treasury = await ledger.find_account("treasury", 1, "food")
            assert treasury is not None
            assert abs(float(treasury.balance) - 0.9) < 1e-6
            economics = await logistics.economics_summary(1)
            assert economics["by_kind"]["logistics_handling_fee"]["transactions"] == 2
            assert economics["by_kind"]["logistics_storage_fee"]["transactions"] == 2
            assert economics["by_kind"]["logistics_wage"]["transactions"] == 2
            assert economics["wages_by_role"]["teamster"] > 0
            assert economics["pack_animal_feed"]["total_grain_kg"] == 3.0

            # Broken pack animal must be rested/fed before the next trip.
            state.condition = 19.0
            state.status = "broken"
            await s.commit()
            assert abs(float(state.condition) - 19.0) < 1e-6
            # Verify it would break on a load, then plan an explicit repair.
            state.condition = 22.0
            state.status = "operational"
            await s.commit()
            broken = await eq.apply_use(
                1, "pack_animal", 900, process_id="transport_material",
                load_mass_kg=60.0, capacity_kg=60.0, terrain_factor=1.0,
                empty_fraction=empty_fraction,
            )
            assert broken["broken"] is True
            assert abs(broken["condition_after"] - 19.0) < 1e-6
            await s.commit()
            # Existing 100 kg coal stock covers 140 kg goal partially, forcing
            # new transport; the broken pack animal requires a repair task.
            repair_goal = await svc.plan_goal(
                1, "coal", 150.0, "kg", {"grade": "raw"},
                ["coal_quality_ok"], title="Coal with broken pack animal",
            )
            assert repair_goal["report"]["feasible"] is True, repair_goal["report"]["blockers"]
            assert "repair:pack_animal" in repair_goal["report"]["closure_node_keys"]
            repair_op = next(
                op for op in repair_goal["operations"]
                if op["action"] == "maintain_tool"
            )
            assert repair_op["parameters"]["tool_ref"] == "pack_animal"
            assert repair_op["parameters"]["inputs"][0]["resource"] == "grain"
            assert repair_op["parameters"]["inputs"][0]["amount"] == 2.5
            rsched = await svc.schedule_goal(repair_goal["id"])
            rdone = await svc.process_due_operations(
                rsched["result"]["scheduled_end_minute"], commit=True
            )
            assert rdone["goals_verified"] == [repair_goal["id"]], rdone
            final_state = await eq.get_state(1, "pack_animal", 1)
            assert final_state.status == "operational"
            assert final_state.repair_count == 1
            assert final_state.use_count == 4
            maint = [
                tx for tx in (await s.execute(
                    select(LedgerTransaction).where(
                        LedgerTransaction.kind == "consumption"
                    )
                )).scalars().all()
                if (tx.meta or {}).get("maintenance") is True
            ]
            assert any((tx.meta or {}).get("tool_ref") == "pack_animal"
                       and (tx.meta or {}).get("input_resource") == "grain"
                       for tx in maint)
            assert await _genesis_count(s) == genesis_before
            audit = await ledger.audit()
            assert audit["balanced"] is True
            assert audit["unproven_production"] == []
            await s.commit()
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())


def test_warehouse_ownership_fees_and_porter_wage_ledger(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "warehouse_econ.db", two_agents=True)
        try:
            ledger = LedgerService(s)
            logistics = LogisticsService(s)
            svc = ProductionService(s)
            home_region = (await s.execute(select(Region).where(
                Region.code == "omo_kibish"
            ))).scalar_one()
            ctrl1_humans = [h for h in humans if h.controller_agent_id == 1]
            ctrl2_humans = [h for h in humans if h.controller_agent_id == 2]
            assert len(ctrl1_humans) == 6 and len(ctrl2_humans) == 6
            owner = ctrl2_humans[0]
            genesis_before = await _genesis_count(s)

            # Assign the regional warehouse a human owner (another controller)
            # with explicit storage/handling fee terms.
            terms_api = await world_warehouse_terms(
                WarehouseTermsRequest(
                    controller_agent_id=1, region_id=home_region.id,
                    owner_type="human", owner_human_id=owner.id,
                    fee_resource="food", storage_fee_per_kg_day=0.01,
                    handling_fee_per_kg=0.02, name="Omo Toll Warehouse",
                    minute=400,
                ),
                session=s,
            )
            await s.commit()
            wh = terms_api["warehouse"]
            assert wh["owner_type"] == "human"
            assert wh["owner_human_id"] == owner.id
            assert wh["name"] == "Omo Toll Warehouse"
            assert wh["storage_fee_per_kg_day"] == 0.01
            assert wh["handling_fee_per_kg"] == 0.02
            assert wh["storage_included_days"] == 7.0

            # Invalid ownership/rates are rejected.
            try:
                await logistics.set_warehouse_terms(
                    1, home_region.id, owner_type="alien",
                )
                assert False, "invalid owner_type must fail"
            except LogisticsError:
                pass
            try:
                await logistics.set_warehouse_terms(
                    1, home_region.id, handling_fee_per_kg=-1.0,
                )
                assert False, "negative fee must fail"
            except LogisticsError:
                pass

            owner_before = (await ledger.account_balances(
                "human", owner.id
            ))["food"]["balance"]
            ctrl1_food_before = 0.0
            for h in ctrl1_humans:
                ctrl1_food_before += (await ledger.account_balances(
                    "human", h.id
                ))["food"]["balance"]

            # 1 kg coal trip by a porter; wages and fees are settled entirely
            # through the double-entry ledger.
            goal = await svc.plan_goal(
                1, "coal", 1.0, "kg", {"grade": "raw"},
                ["coal_quality_ok"], title="Porter coal with toll warehouse",
            )
            assert goal["report"]["feasible"] is True, goal["report"]["blockers"]
            transport_op = next(
                op for op in goal["operations"]
                if op["action"] == "transport_material"
            )
            assert transport_op["parameters"]["vehicle_resource"] == "porter"
            sched = await svc.schedule_goal(goal["id"])
            done = await svc.process_due_operations(
                sched["result"]["scheduled_end_minute"], commit=True
            )
            assert done["goals_verified"] == [goal["id"]], done
            final = await svc.get_goal(goal["id"])
            lnode = next(n for n in final["nodes"] if n["kind"] == "logistics")
            delivery = lnode["extra_data"]["delivery"]
            assert delivery["vehicle_resource"] == "porter"
            assert delivery["wage"]["paid"] is True
            assert delivery["wage"]["role"] == "porter"
            assert delivery["wage"]["amount"] > 0
            assert delivery["wage"]["transaction_ids"]
            assert len(delivery["fees"]) == 2
            fee_by_type = {f["fee_type"]: f for f in delivery["fees"]}
            assert abs(fee_by_type["handling"]["amount"] - 0.02) < 1e-6
            assert abs(fee_by_type["storage"]["amount"] - 0.07) < 1e-6
            assert all(f["resource"] == "food" for f in delivery["fees"])

            # Owner (controller 2 human) received handling + storage fees in
            # the ledger; controller 1's humans paid fees and funded the wage.
            owner_after = (await ledger.account_balances(
                "human", owner.id
            ))["food"]["balance"]
            assert abs(owner_after - (owner_before + 0.09)) < 1e-6
            ctrl1_food_after = 0.0
            for h in ctrl1_humans:
                ctrl1_food_after += (await ledger.account_balances(
                    "human", h.id
                ))["food"]["balance"]
            # Wage is a transfer among controller-1 humans; fees leave the
            # community to the owner, so controller 1 loses exactly 0.09.
            assert abs(ctrl1_food_after - (ctrl1_food_before - 0.09)) < 1e-6

            fee_txs = [
                tx for tx in (await s.execute(
                    select(LedgerTransaction).where(
                        LedgerTransaction.kind.in_((
                            "logistics_handling_fee", "logistics_storage_fee",
                        ))
                    )
                )).scalars().all()
            ]
            assert len(fee_txs) == 2
            assert {tx.kind for tx in fee_txs} == {
                "logistics_handling_fee", "logistics_storage_fee",
            }
            assert all((tx.meta or {}).get("owner_type") == "human"
                       and (tx.meta or {}).get("owner_human_id") == owner.id
                       and (tx.meta or {}).get("controller_agent_id") == 1
                       for tx in fee_txs)
            wage_txs = list((await s.execute(
                select(LedgerTransaction).where(
                    LedgerTransaction.kind == "logistics_wage"
                )
            )).scalars().all())
            assert len(wage_txs) == 1
            assert wage_txs[0].meta["wage_role"] == "porter"
            assert wage_txs[0].meta["worker_human_id"] in {
                h.id for h in ctrl1_humans
            }
            assert wage_txs[0].meta["wage_amount"] > 0

            whs = await logistics.list_warehouses(1)
            toll = next(w for w in whs if w["id"] == wh["id"])
            assert toll["stock"]["coal"]["balance"] == 1.0
            assert toll["fees_collected"]["handling:food"] == 0.02
            assert toll["fees_collected"]["storage:food"] == 0.07

            econ = await world_logistics_economics(
                controller_agent_id=1, session=s
            )
            assert econ["wages_by_role"]["porter"] > 0
            assert econ["by_kind"]["logistics_handling_fee"]["total_amount"] == 0.02
            assert econ["by_kind"]["logistics_storage_fee"]["total_amount"] == 0.07
            metrics = await world_logistics(
                controller_agent_id=1, status=None, limit=50, session=s
            )
            assert metrics["cargo_capacity_kg"]["pack_animal"] == 60.0
            assert metrics["warehouse_fee_defaults"]["fee_resource"] == "food"
            assert metrics["economics"]["by_kind"]["logistics_wage"]["transactions"] == 1

            # Explicit unknown vehicle is rejected by the planner.
            try:
                await svc.plan_goal(
                    1, "coal", 2.0, "kg",
                    {"grade": "raw", "vehicle": "magic_carpet"},
                    ["coal_quality_ok"], title="Bad carrier",
                )
                assert False, "unknown vehicle must fail planning"
            except ProductionError as exc:
                assert "Unknown logistics vehicle" in str(exc)

            # Terrain-weighted path cost is > raw distance on rough terrain.
            from app.models.models import Region as RegionModel
            regions = {
                int(r.id): r for r in (await s.execute(
                    select(RegionModel)
                )).scalars().all()
            }
            ethiopia = next(r for r in regions.values()
                            if r.code == "ethiopian_highlands")
            cost = terrain_weighted_path_cost(
                [int(ethiopia.id), int(home_region.id)], regions
            )
            assert cost["terrain_cost_km"] > cost["distance_km"]
            assert cost["edges"][0]["terrain_factor"] > 1.0

            assert await _genesis_count(s) == genesis_before
            audit = await ledger.audit()
            assert audit["balanced"] is True
            assert audit["unproven_production"] == []
            assert audit["negative_accounts"] == []
            await s.commit()
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())
