"""Stage 31 tests: explicit gas species, BOF carbon/off-gas balance,
calcination heat demand and air-separation gas accounting."""
import asyncio

from app.api.routes import world_thermodynamics
from app.core.parameters import PARAMETERS, by_group, get as param
from app.core.process_registry import default_registry
from app.services.thermo_service import ThermoService


def run(coro):
    return asyncio.run(coro)


def test_explicit_gas_species_and_process_mass_balances():
    registry = default_registry()
    validation = registry.validate_all()
    assert validation["valid"] is True, validation
    assert len(registry.all()) == 56

    bof = registry.get("refine_bof")
    assert bof is not None and bof.mass_balance_ok()
    bof_out = {flow.resource: flow for flow in bof.outputs}
    assert set(bof_out) == {
        "crude_steel", "bof_slag", "bof_offgas_co", "bof_offgas_co2",
    }
    assert bof_out["crude_steel"].amount == 0.85
    assert bof_out["bof_slag"].amount == 0.06
    assert bof_out["bof_offgas_co"].amount == 0.0854
    assert bof_out["bof_offgas_co2"].amount == 0.0046
    assert round(sum(flow.amount for flow in bof.outputs), 6) == 1.0
    assert round(sum(flow.amount for flow in bof.inputs), 6) == 1.0
    assert any("off-gas" in limit.lower() for limit in bof.limits)

    coke = registry.get("coke_from_coal")
    assert coke is not None and coke.mass_balance_ok()
    coke_out = {flow.resource: flow.amount for flow in coke.outputs}
    assert coke_out == {
        "coke": 1.0,
        "coke_oven_gas": 0.2,
        "coal_tar": 0.06,
        "coke_breeze": 0.168571,
    }
    assert round(sum(coke_out.values()), 6) == coke.inputs[0].amount == 1.428571
    assert "coke_oven_gas" in coke.physical_parameters[0] or any(
        "coke_oven_gas" in key for key in coke.physical_parameters
    )

    calcine = registry.get("calcine_lime")
    calcine_out = {flow.resource: flow.amount for flow in calcine.outputs}
    assert calcine_out == {"quicklime": 0.56, "carbon_dioxide": 0.44}
    assert calcine.mass_balance_ok()

    air = registry.get("separate_air")
    air_out = {flow.resource: flow.amount for flow in air.outputs}
    assert air_out == {
        "oxygen": 2.32, "nitrogen": 7.55, "argon": 0.13,
        "air_separation_exhaust": 0.5,
    }
    assert air.mass_balance_ok()
    assert round(sum(flow.amount for flow in air.inputs), 6) == 10.5
    assert round(sum(air_out.values()), 6) == 10.5


def test_thermo_service_carbon_balance_calcination_heat_and_gas_inventory():
    svc = ThermoService(registry=default_registry())
    metrics = svc.metrics()

    bof = metrics["bof"]
    assert bof["mass_balance"]["closed"] is True
    assert bof["mass_balance"]["input_kg"] == 1.0
    assert bof["mass_balance"]["output_kg"] == 1.0
    assert bof["outputs"]["offgas_total_kg"] == 0.09
    carbon = bof["carbon_balance"]
    assert carbon["closed"] is True
    assert abs(carbon["carbon_in_kg"] - 0.0387) < 1e-6
    assert carbon["carbon_in_co_kg"] > carbon["carbon_in_co2_kg"] > 0
    assert abs(carbon["difference_kg"]) < 0.001
    assert carbon["relative_error"] < 0.01
    oxygen = bof["oxygen_balance"]
    assert oxygen["oxygen_in_offgas_kg"] > 0
    assert oxygen["oxygen_retained_in_steel_slag_kg"] > 0
    energy = bof["offgas_energy"]
    assert energy["co_lhv_mj_per_kg"] == 10.1
    assert abs(
        energy["co_chemical_energy_mj"] - round(0.0854 * 10.1, 6)
    ) < 1e-6
    assert "no recovery efficiency" in energy["basis"]

    calc = metrics["calcination"]
    assert calc["limestone_kg"] == 1.0
    assert calc["quicklime_kg"] == 0.56
    assert calc["carbon_dioxide_kg"] == 0.44
    assert calc["mass_balance"]["closed"] is True
    assert calc["endothermic"] is True
    assert calc["reaction"] == "CaCO3 -> CaO + CO2"
    assert calc["reaction_heat_kj"] == 1778.0
    assert calc["reaction_heat_mj"] == 1.778
    hot = svc.calcination_balance(100.0)
    assert hot["quicklime_kg"] == 56.0
    assert hot["reaction_heat_kj"] == 177800.0

    air = metrics["air_separation"]
    assert air["mass_closed"] is True
    assert air["mass_in_kg"] == 10.5 and air["mass_out_kg"] == 10.5
    assert air["gas_products_kg"] == {
        "oxygen": 2.32, "nitrogen": 7.55, "argon": 0.13,
    }
    assert air["exhaust_kg"] == 0.5
    assert abs(
        air["oxygen_purity_mass_fraction_of_products"] - 0.232
    ) < 1e-6

    inv = metrics["gas_inventory"]
    species = inv["species"]
    for name in ("oxygen", "nitrogen", "argon", "carbon_dioxide",
                 "bof_offgas_co", "bof_offgas_co2"):
        assert name in species, name
        assert species[name]["formula"]
        assert species[name]["processes"]
    assert species["bof_offgas_co"]["lhv_mj_per_kg"] == 10.1
    assert species["bof_offgas_co"]["combustible"] is True
    assert species["bof_offgas_co2"]["combustible"] is False
    assert species["bof_offgas_co"]["carbon_fraction"] > 0
    assert species["carbon_dioxide"]["carbon_fraction"] > 0
    lumped = inv["lumped_byproducts"]
    for name in ("coke_oven_gas", "air_separation_exhaust",
                 "blast_furnace_gas", "bloomery_exhaust",
                 "charcoal_volatiles"):
        assert name in lumped, name
        assert lumped[name]["processes"]


def test_thermodynamics_api_and_parameter_registration():
    async def scenario():
        data = await world_thermodynamics()
        assert data["bof"]["carbon_balance"]["closed"] is True
        assert data["calcination"]["reaction_heat_kj"] == 1778.0
        assert data["air_separation"]["mass_closed"] is True
        assert "gas_inventory" in data and "notes" in data
        from app.main import app
        assert "/api/world/thermodynamics" in app.openapi()["paths"]
    run(scenario())
    assert len(PARAMETERS) == 507
    thermo = by_group().get("thermo") or []
    keys = {row["key"] for row in thermo}
    assert {
        "thermo.co_lhv_mj_per_kg",
        "thermo.caco3_calcination_kj_per_kg",
        "thermo.pig_iron_carbon_fraction",
        "thermo.crude_steel_carbon_fraction",
    } <= keys
    for row in thermo:
        assert row["unit"] and row["source"] and row["description"]
    for key in (
        "production.bof_offgas_co_kg_per_batch",
        "production.bof_offgas_co2_kg_per_batch",
        "production.coke_oven_gas_kg_per_coke_kg",
        "production.coal_tar_kg_per_coke_kg",
    ):
        assert key in PARAMETERS
        assert PARAMETERS[key].group == "production"
