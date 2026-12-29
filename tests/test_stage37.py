"""Stage 37 tests: warehouse insurance premiums, storage overstay accrual and
perishable-cargo spoilage settled through the ledger."""
import asyncio
import os

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.migrator import has_column, run_migrations
from app.core.parameters import PARAMETERS, by_group
from app.models.models import (
    Agent, Base, Human, LedgerTransaction, LogisticsShipment, Region,
)
from app.services.ledger_service import LedgerService
from app.services.logistics_service import LogisticsService
from app.services.world_service import WorldService


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="stage37.db"):
    db = os.path.join(tmp_path, name)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    s = Session()
    s.add(Agent(id=1, name="Controller One", topic="Anthropology",
                knowledge="k", memory=[]))
    await s.commit()
    await WorldService(s).seed_world()
    humans = list((await s.execute(
        select(Human).order_by(Human.id)
    )).scalars().all())
    regions = {
        r.code: r for r in (await s.execute(select(Region))).scalars().all()
    }
    return engine, s, humans, regions


async def _genesis_count(s: AsyncSession) -> int:
    return int((await s.execute(
        select(func.count(LedgerTransaction.id))
        .where(LedgerTransaction.kind == "genesis")
    )).scalar_one())


def test_migration_9_adds_insurance_column_and_parameters():
    logistics = by_group().get("logistics") or []
    keys = {row["key"] for row in logistics}
    for key in (
        "logistics.warehouse_insurance_fee_kg_per_kg",
        "logistics.spoilage_half_life_days_food",
        "logistics.spoilage_half_life_days_grain",
        "logistics.spoilage_half_life_days_wild_game",
        "logistics.spoilage_half_life_days_fish",
    ):
        assert key in keys, key
    for row in logistics:
        assert row["unit"] and row["source"] and row["description"]
    assert len(PARAMETERS) == 507

    async def scenario():
        db = os.path.join(os.environ.get("TEMP", "."), "stage37_legacy.db")
        engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
                await conn.execute(text(
                    "ALTER TABLE warehouses DROP COLUMN insurance_fee_per_kg"
                ))
                assert not await has_column(
                    conn, "warehouses", "insurance_fee_per_kg"
                )
            first = await run_migrations(engine)
            assert 9 in first["applied"]
            async with engine.begin() as conn:
                assert await has_column(
                    conn, "warehouses", "insurance_fee_per_kg"
                )
            second = await run_migrations(engine)
            assert second["applied"] == []
            assert 9 in second["skipped"]
        finally:
            await engine.dispose()
            try:
                os.remove(db)
            except OSError:
                pass
    run(scenario())


def test_spoilage_half_lives_and_default_insurance(tmp_path):
    async def scenario():
        engine, s, humans, regions = await _setup(tmp_path, "helpers.db")
        try:
            svc = LogisticsService(s)
            assert svc.spoilage_half_life_days("food") == 14.0
            assert svc.spoilage_half_life_days("grain") == 180.0
            assert svc.spoilage_half_life_days("wild_game") == 3.0
            assert svc.spoilage_half_life_days("fish") == 2.0
            assert svc.spoilage_half_life_days("coal") == 0.0
            assert svc.spoilage_half_life_days("water") == 0.0
            assert svc.spoilage_fraction("food", 14.0) == 0.5
            assert svc.spoilage_fraction("grain", 180.0) == 0.5
            assert svc.spoilage_fraction("coal", 365.0) == 0.0
            assert svc.spoilage_fraction("food", 0.0) == 0.0
            afar = regions["afar"].id
            warehouse = await svc.get_or_create_warehouse(1, afar)
            terms = svc.warehouse_fee_terms(warehouse)
            assert terms["insurance_fee_per_kg"] == 0.0
            updated = await svc.set_warehouse_terms(
                1, afar, insurance_fee_per_kg=0.01, minute=0
            )
            assert updated["insurance_fee_per_kg"] == 0.01
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_insurance_overstay_and_spoilage_are_ledgered(tmp_path):
    async def scenario():
        engine, s, humans, regions = await _setup(tmp_path, "fees.db")
        try:
            svc = LogisticsService(s)
            ledger = LedgerService(s)
            genesis_before = await _genesis_count(s)
            afar = regions["afar"].id
            home = regions["omo_kibish"].id
            afar_wh = await svc.get_or_create_warehouse(1, afar)
            await svc.set_warehouse_terms(
                1, afar, storage_fee_per_kg_day=0.001,
                handling_fee_per_kg=0.002, insurance_fee_per_kg=0.01,
                minute=0,
            )

            leg1 = LogisticsShipment(
                controller_agent_id=1, resource_type="food", unit="kg",
                quantity=5.0, mass_kg=5.0, from_region_id=home,
                to_region_id=afar, warehouse_id=afar_wh.id,
                porter_human_id=humans[0].id, vehicle_resource="porter",
                capacity_kg=25.0, trip_number=1, trips_total=1,
                leg_index=1, legs_total=2, route_id="route-37",
                depart_minute=0, arrive_minute=60, status="planned",
                extra_data={"source_warehouse_id": None},
            )
            s.add(leg1)
            await s.commit()

            dispatched = await svc.dispatch(leg1, 0, initiator_agent_id=1)
            assert dispatched["status"] == "in_transit"
            delivered = await svc.deliver(leg1, 60, initiator_agent_id=1)
            fee_types = sorted(f["fee_type"] for f in delivered["fees"])
            # handling 0.01 + 7 prepaid storage days 0.035 + insurance 0.05
            assert fee_types == ["handling", "insurance", "storage"]
            assert abs(sum(f["amount"] for f in delivered["fees"]) - 0.095) < 1e-6
            insurance_txs = list((await s.execute(
                select(LedgerTransaction).where(
                    LedgerTransaction.kind == "logistics_insurance_fee"
                )
            )).scalars().all())
            assert len(insurance_txs) == 1
            assert insurance_txs[0].meta["fee_amount"] == 0.05

            leg2 = LogisticsShipment(
                controller_agent_id=1, resource_type="food", unit="kg",
                quantity=5.0, mass_kg=5.0, from_region_id=afar,
                to_region_id=home, porter_human_id=humans[0].id,
                vehicle_resource="porter", capacity_kg=25.0,
                trip_number=1, trips_total=1, leg_index=2, legs_total=2,
                route_id="route-37", depart_minute=60, arrive_minute=120,
                status="planned",
                extra_data={"source_warehouse_id": afar_wh.id},
            )
            s.add(leg2)
            await s.commit()

            # 15 stored days: 8 overstay days and a 0.5243 spoilage fraction.
            later = 60 + 15 * 1440
            dispatched2 = await svc.dispatch(leg2, later, initiator_agent_id=1)
            spoilage = dispatched2["spoilage"]
            assert spoilage["resource"] == "food"
            assert spoilage["stored_days"] == 15.0
            assert spoilage["half_life_days"] == 14.0
            assert abs(spoilage["fraction"] - 0.524183) < 1e-4
            assert abs(spoilage["amount"] - 2.620915) < 1e-3
            assert abs(leg2.quantity - (5.0 - spoilage["amount"])) < 1e-6
            overstay = dispatched2["overstay_fee"]
            assert overstay["fee_type"] == "storage_overstay"
            assert abs(overstay["amount"] - 5.0 * 0.001 * 8) < 1e-6
            assert overstay["overstay_days"] == 8.0

            warehouses = {w["id"]: w for w in await svc.list_warehouses(1)}
            assert warehouses[afar_wh.id]["stock"] == {}
            assert abs(
                warehouses[afar_wh.id]["extra_data"]["spoilage_totals"]["food"]
                - spoilage["amount"]
            ) < 1e-6

            await svc.deliver(leg2, later + 60, initiator_agent_id=1)
            economics = await svc.economics_summary(1)
            assert economics["by_kind"]["logistics_insurance_fee"]["total_amount"] == 0.05
            assert abs(
                economics["spoilage"]["by_resource"]["food"] - spoilage["amount"]
            ) < 1e-6

            audit = await ledger.audit()
            assert audit["balanced"] is True
            assert audit["negative_accounts"] == []
            assert await _genesis_count(s) == genesis_before
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())
