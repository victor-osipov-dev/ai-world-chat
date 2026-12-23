"""Stage 36 tests: explicit gas-mixture compositions, sensible heat,
furnace thermal efficiency and heat-recovery balances."""
import asyncio

from app.api.routes import world_thermodynamics
from app.core.parameters import PARAMETERS, by_group, get as param
from app.services.thermo_service import GAS_MIXTURES, ThermoService


def run(coro):
    return asyncio.run(coro)


def test_gas_mixtures_resolve_composition_and_heating_value():
    svc = ThermoService()
    for name in GAS_MIXTURES:
        mixture = svc.gas_mixture(name)
        assert mixture, name
        assert abs(mixture["sum_mole_fractions"] - 1.0) < 1e-9, name
        assert mixture["needed_normalization"] is False
        assert abs(sum(mixture["mass_fractions"].values()) - 1.0) < 1e-5, name
        assert mixture["mixture_molar_mass_kg_per_kmol"] > 0
        assert 0 <= mixture["carbon_mass_fraction"] < 0.5
        assert mixture["confidence"] == "low"

    coke = svc.gas_mixture("coke_oven_gas")
    blast = svc.gas_mixture("blast_furnace_gas")
    # Coke-oven gas is a rich H2/CH4 fuel; blast-furnace gas is dilute.
    assert 30.0 < coke["lhv_mj_per_kg"] < 40.0
    assert 1.5 < blast["lhv_mj_per_kg"] < 3.5
    assert coke["lhv_mj_per_kg"] > blast["lhv_mj_per_kg"]
    assert coke["carbon_mass_fraction"] > blast["carbon_mass_fraction"]
    assert coke["mass_fractions"]["h2"] > blast["mass_fractions"]["h2"]
    assert coke["mole_fractions"]["h2"] == 0.58

    heat = svc.mixture_combustion_heat("coke_oven_gas", 2.0)
    assert heat["lhv_mj_per_kg"] == coke["lhv_mj_per_kg"]
    assert abs(heat["chemical_energy_mj"]
               - round(2.0 * coke["lhv_mj_per_kg"], 6)) < 1e-6
    assert "combustion efficiency not included" in heat["basis"]


def test_sensible_heat_furnace_efficiency_and_recovery():
    svc = ThermoService()
    assert svc.sensible_heat(1.0, 1.05, 20.0, 1020.0) == 1050.0
    assert svc.sensible_heat(1.0, 1.05, 1020.0, 20.0) == 0.0

    calc = svc.calcination_furnace_balance(1.0)
    assert calc["reaction_heat_kj"] == 1778.0
    assert calc["charge_sensible_heat_kj"] > 0
    assert calc["product_sensible_heat_kj"] > 0
    assert abs(
        calc["useful_heat_kj"] - (
            calc["reaction_heat_kj"]
            + calc["charge_sensible_heat_kj"]
            + calc["product_sensible_heat_kj"]
        )
    ) < 1e-3
    efficiency = param("thermo.furnace_thermal_efficiency")
    recovery = param("thermo.heat_recovery_fraction")
    assert 0 < efficiency < 1 and 0 < recovery < 1
    assert abs(calc["fuel_chemical_energy_kj"]
               - calc["useful_heat_kj"] / efficiency) < 1e-3
    assert abs(calc["recovered_heat_kj"]
               - calc["offgas_sensible_heat_kj"] * recovery) < 1e-3
    assert abs(calc["net_fuel_after_recovery_kj"]
               - (calc["fuel_chemical_energy_kj"] - calc["recovered_heat_kj"])) < 1e-3
    assert calc["recovered_heat_kj"] < calc["offgas_sensible_heat_kj"]

    big = svc.calcination_furnace_balance(100.0)
    assert big["limestone_kg"] == 100.0
    assert abs(big["reaction_heat_kj"] - 100 * calc["reaction_heat_kj"]) < 1e-3
    assert abs(big["fuel_chemical_energy_kj"]
               - 100 * calc["fuel_chemical_energy_kj"]) < 1e-2
    assert big["kiln_temperature_c"] == param("production.calcination_temp_c")

    bof = svc.bof_thermal_balance()
    assert bof["carbon_oxidized_chemical_heat_kj"] > 0
    assert bof["product_sensible_heat_kj"] > 0
    assert abs(
        bof["net_heat_kj"] - (
            bof["carbon_oxidized_chemical_heat_kj"]
            - bof["product_sensible_heat_kj"]
        )
    ) < 1e-3
    assert bof["autogenous_on_carbon_alone"] == (bof["net_heat_kj"] >= 0)
    assert abs(bof["recovered_heat_kj"]
               - bof["offgas_sensible_heat_kj"] * recovery) < 1e-3
    # Carbon-only heat is an explicit lower bound: Si/Mn/Fe oxidation is absent.
    assert "not modelled" in bof["basis"]
    assert bof["bof_temperature_c"] == param("production.bof_temp_c")


def test_thermodynamics_api_exposes_mixtures_and_recovery():
    async def scenario():
        data = await world_thermodynamics()
        assert set(data["gas_mixtures"]) == set(GAS_MIXTURES)
        assert data["gas_mixtures"]["coke_oven_gas"]["lhv_mj_per_kg"] > 0
        assert data["bof_thermal"]["bof_temperature_c"] == 1650.0
        assert data["calcination_furnace"]["fuel_chemical_energy_kj"] > 0
        assert data["heat_recovery"]["heat_recovery_fraction"] == 0.25
        assert data["heat_recovery"]["fuel_gas_lhv_mj_per_kg"]["coke_oven_gas"] > 0
        assert "recovered heat" in " ".join(data["notes"]).lower()

    run(scenario())

    assert len(PARAMETERS) == 502
    thermo = by_group().get("thermo") or []
    keys = {row["key"] for row in thermo}
    for species in ("co", "co2", "h2", "ch4", "n2"):
        assert f"thermo.coke_oven_gas_mole_fraction_{species}" in keys
    for key in (
        "thermo.h2_lhv_mj_per_kg",
        "thermo.ch4_lhv_mj_per_kg",
        "thermo.cp_flue_gas_kj_per_kg_k",
        "thermo.cp_steel_kj_per_kg_k",
        "thermo.cp_slag_kj_per_kg_k",
        "thermo.cp_limestone_kj_per_kg_k",
        "thermo.cp_quicklime_kj_per_kg_k",
        "thermo.ambient_temperature_c",
        "thermo.flue_gas_exit_temperature_c",
        "thermo.furnace_thermal_efficiency",
        "thermo.heat_recovery_fraction",
        "thermo.carbon_to_co_kj_per_kg_c",
        "thermo.carbon_to_co2_kj_per_kg_c",
    ):
        assert key in keys, key
    for row in thermo:
        assert row["unit"] and row["source"] and row["description"]
