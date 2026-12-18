"""Stage 13 tests: every constant has a unit and a real-world basis."""
import asyncio
import os

from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession

from app.core.parameters import (
    MINUTES_PER_DAY, PARAMETERS, all_parameters, by_group, get,
    met_kcal_per_hour, work_kcal_per_hour,
)
from app.models.models import Agent, Base, Human
from app.services.routine_service import (
    FOOD_KCAL_PER_KG, hunger_per_hour, energy_delta_per_hour,
)
from app.services.scenario_service import ScenarioService
from app.services.travel_service import WALKING_SPEED_KM_PER_DAY, estimate_travel
from app.services.world_service import WorldService


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="params.db"):
    db = os.path.join(tmp_path, name)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    s = Session()
    s.add(Agent(id=1, name="Controller One", topic="Anthropology", knowledge="k", memory=[]))
    await s.commit()
    await WorldService(s).seed_world()
    return engine, s


def test_every_parameter_has_unit_source_and_group():
    assert len(PARAMETERS) >= 40
    for key, param in PARAMETERS.items():
        assert param.key == key
        assert param.unit, f"{key} has no unit"
        assert param.source, f"{key} has no real-world source"
        assert param.group, f"{key} has no group"
        if isinstance(param.value, (int, float)) and not isinstance(param.value, bool):
            if param.value < 0:
                # Negative Celsius temperatures are physically valid parameters.
                assert param.unit == "degC", f"{key} must be non-negative"
            else:
                assert param.value >= 0, f"{key} must be non-negative"
    groups = by_group()
    for expected in ("physiology", "activity", "food", "health", "demography",
                     "travel", "android", "world"):
        assert expected in groups, f"missing group {expected}"
    assert {p["key"] for p in all_parameters()} == set(PARAMETERS)


def test_physical_derivations_match_their_units():
    # 1 MET is ~1.05 kcal per kg per hour.
    assert met_kcal_per_hour("foraging") == round(4.5 * 70.0 * 1.05, 3)
    assert met_kcal_per_hour("sleep") == round(0.9 * 70.0 * 1.05, 3)
    # Rest and sleep are below/near rest, so they cost no work energy.
    assert work_kcal_per_hour("sleep") == 0.0
    assert work_kcal_per_hour("rest") == 0.0
    assert work_kcal_per_hour("foraging") == round((4.5 - 1.0) * 70.0 * 1.05, 3)

    # 30 km/day = 5 km/h walking for 6 h.
    assert WALKING_SPEED_KM_PER_DAY == 30.0
    trip = estimate_travel(5.35, 35.80, 5.36, 35.81)
    assert trip["minutes"] >= 4 * 60

    # One day of mixed food is 2250 kcal / 1500 kcal/kg = 1.5 kg.
    assert FOOD_KCAL_PER_KG["food"] == 1500.0
    assert abs(get("human.daily_energy_need_kcal") / FOOD_KCAL_PER_KG["food"] - 1.5) < 1e-9
    assert get("human.water_liters_per_day") == 2.5
    assert get("demography.gestation_days") == 280.0

    # Activity cost in hunger points equals kcal / daily need.
    expected_hunger = met_kcal_per_hour("foraging") / get("human.daily_energy_need_kcal") * 100
    assert abs(hunger_per_hour("foraging") - expected_hunger) < 1e-4
    assert energy_delta_per_hour("foraging") < 0
    assert energy_delta_per_hour("sleep") > 0


def test_scenario_defaults_are_derived_from_parameters(tmp_path):
    async def scenario():
        engine, s = await _setup(tmp_path, "scenario.db")
        try:
            defaults = await ScenarioService(s).get_settings()
            assert defaults["demography.gestation_days"] == 280.0
            assert abs(defaults["demography.base_conception_chance"]
                       - get("demography.fertility_births_per_woman_year") / 365) < 1e-9
            assert abs(defaults["demography.infant_mortality"]
                       - get("demography.infant_mortality_per_year") / 365) < 1e-6
            assert defaults["androids.labor_equivalent"] == get("android.labor_equivalent")
            assert defaults["androids.energy_per_work_hour"] == round(
                get("android.work_power_kw") / get("android.battery_kwh") * 100.0, 3
            )
            assert defaults["androids.recharge_per_hour"] == round(
                get("android.recharge_power_kw") / get("android.battery_kwh") * 100.0, 3
            )
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_market_prices_and_goal_saturation_are_calibrated():
    from app.services.market_service import (
        DEFAULT_MARKETS, MARKET_NUMERAIRES, labor_price,
    )
    from app.services.personal_goal_service import saturate_evidence

    for resource, numeraire in MARKET_NUMERAIRES.items():
        base, paired = DEFAULT_MARKETS[resource]
        assert paired == numeraire
        assert base == labor_price(resource, numeraire)
        assert base == round(
            get(f"market.labor_hours_per_kg.{resource}")
            / get(f"market.labor_hours_per_kg.{numeraire}"), 4
        )
    # Exchange ratios are relative labor time, not arbitrary numbers.
    assert DEFAULT_MARKETS["grain"][0] == 1.0  # grain and food have equal labor content
    assert DEFAULT_MARKETS["food"][0] == round(1.4 / 0.5, 4)

    # Evidence accumulates with diminishing returns: half at K, 3/4 at 2K.
    assert saturate_evidence(0) == 0.0
    assert saturate_evidence(2) == 0.5
    assert saturate_evidence(4) == 0.75
    assert 0 < saturate_evidence(1) < saturate_evidence(2) < saturate_evidence(6) < 1.0


def test_routine_drinks_the_real_daily_water_need(tmp_path):
    async def scenario():
        engine, s = await _setup(tmp_path, "water.db")
        try:
            humans = list((await s.execute(
                select(Human).where(Human.alive == True)
            )).scalars().all())
            result = await WorldService(s).advance_clock(24 * 60)
            expected = len(humans) * get("human.water_liters_per_day")
            consumed = result["routine"]["consumed"].get("water", 0.0)
            assert abs(consumed - expected) < 0.1, (consumed, expected)
            assert result["routine"]["deaths"] == []
            for human in humans:
                await s.refresh(human)
                assert human.alive is True
                assert human.hunger < 50
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())
