"""Gas-species and process-thermodynamics accounting (Stage 31).

The registry already closes process mass balances; this service makes the
gaseous part explicit and checks the chemistry/heat implications of key
industrial steps:
- BOF off-gas split into CO and CO2, with a carbon balance against pig-iron
  and crude-steel carbon contents;
- coke-oven byproducts split into fuel gas, coal tar and coke breeze;
- limestone calcination stoichiometry and endothermic reaction heat;
- air-separation species (O2/N2/Ar/exhaust) and theoretical chemical energy
  of BOF CO off-gas.

Values are explicitly low-confidence simulation-scale estimates registered in
`app/core/parameters.py`; they are not a full CFD/thermochemical plant model.
"""
from __future__ import annotations

from app.core.parameters import PARAMETERS, get as param
from app.core.process_registry import ProcessRegistry, default_registry

CARBON_MOLAR_MASS = 12.011
OXYGEN_MOLAR_MASS = 15.999
H2O_MOLAR_MASS = 18.015
CAO_MOLAR_MASS = 56.077

GAS_SPECIES: dict[str, dict] = {
    "oxygen": {
        "formula": "O2", "molar_mass": 2 * OXYGEN_MOLAR_MASS,
        "carbon_fraction": 0.0, "oxygen_fraction": 1.0, "combustible": False,
    },
    "nitrogen": {
        "formula": "N2", "molar_mass": 28.014,
        "carbon_fraction": 0.0, "oxygen_fraction": 0.0, "combustible": False,
    },
    "argon": {
        "formula": "Ar", "molar_mass": 39.948,
        "carbon_fraction": 0.0, "oxygen_fraction": 0.0, "combustible": False,
    },
    "carbon_dioxide": {
        "formula": "CO2", "molar_mass": CARBON_MOLAR_MASS + 2 * OXYGEN_MOLAR_MASS,
        "carbon_fraction": CARBON_MOLAR_MASS / (
            CARBON_MOLAR_MASS + 2 * OXYGEN_MOLAR_MASS
        ),
        "oxygen_fraction": (2 * OXYGEN_MOLAR_MASS) / (
            CARBON_MOLAR_MASS + 2 * OXYGEN_MOLAR_MASS
        ),
        "combustible": False,
    },
    "bof_offgas_co": {
        "formula": "CO", "molar_mass": CARBON_MOLAR_MASS + OXYGEN_MOLAR_MASS,
        "carbon_fraction": CARBON_MOLAR_MASS / (
            CARBON_MOLAR_MASS + OXYGEN_MOLAR_MASS
        ),
        "oxygen_fraction": OXYGEN_MOLAR_MASS / (
            CARBON_MOLAR_MASS + OXYGEN_MOLAR_MASS
        ),
        "combustible": True,
        "lhv_parameter": "thermo.co_lhv_mj_per_kg",
    },
    "bof_offgas_co2": {
        "formula": "CO2", "molar_mass": CARBON_MOLAR_MASS + 2 * OXYGEN_MOLAR_MASS,
        "carbon_fraction": CARBON_MOLAR_MASS / (
            CARBON_MOLAR_MASS + 2 * OXYGEN_MOLAR_MASS
        ),
        "oxygen_fraction": (2 * OXYGEN_MOLAR_MASS) / (
            CARBON_MOLAR_MASS + 2 * OXYGEN_MOLAR_MASS
        ),
        "combustible": False,
    },
    "water_vapor": {
        "formula": "H2O", "molar_mass": H2O_MOLAR_MASS,
        "carbon_fraction": 0.0, "oxygen_fraction": OXYGEN_MOLAR_MASS / H2O_MOLAR_MASS,
        "combustible": False,
    },
}


def _round(value: float, digits: int = 6) -> float:
    return round(float(value or 0.0), digits)


class ThermoService:
    def __init__(self, session=None,
                 registry: ProcessRegistry | None = None):
        self.session = session
        self.registry = registry or default_registry()

    # ---------- registry gas inventory ----------
    def process_gas_outputs(self, process_id: str) -> dict:
        process = self.registry.get(process_id)
        if process is None:
            return {}
        outputs = {}
        for flow in process.outputs:
            if flow.resource in GAS_SPECIES:
                outputs[flow.resource] = {
                    "kg_per_batch": _round(flow.amount, 6),
                    "mass_kg_per_batch": _round(flow.mass_kg, 6)
                    if flow.mass_kg is not None else _round(flow.amount, 6),
                    "unit": flow.unit,
                    "role": flow.role,
                    "formula": GAS_SPECIES[flow.resource]["formula"],
                }
        return outputs

    def gas_inventory(self) -> dict:
        by_species: dict[str, list[dict]] = {res: [] for res in GAS_SPECIES}
        lumped: dict[str, list[dict]] = {}
        for process in self.registry.all():
            if not process.verified:
                continue
            for flow in process.outputs:
                if flow.role != "byproduct" and flow.role != "output":
                    continue
                if flow.resource in GAS_SPECIES:
                    by_species.setdefault(flow.resource, []).append({
                        "process_id": process.id,
                        "kg_per_batch": _round(flow.amount, 6),
                        "role": flow.role,
                    })
                elif any(token in flow.resource.lower()
                         for token in ("gas", "exhaust", "volatiles")):
                    lumped.setdefault(flow.resource, []).append({
                        "process_id": process.id,
                        "kg_per_batch": _round(flow.amount, 6),
                        "role": flow.role,
                    })
        species = {}
        for res, entries in by_species.items():
            if not entries:
                continue
            spec = dict(GAS_SPECIES[res])
            if spec.get("lhv_parameter"):
                spec["lhv_mj_per_kg"] = float(param(spec["lhv_parameter"]))
            species[res] = {
                **spec,
                "processes": entries,
                "process_count": len(entries),
            }
        return {
            "species": species,
            "lumped_byproducts": {
                res: {"processes": entries, "process_count": len(entries)}
                for res, entries in sorted(lumped.items())
            },
        }

    # ---------- BOF off-gas / carbon balance ----------
    def bof_balance(self) -> dict:
        pig = float(param("production.bof_pig_iron_kg_per_steel_kg"))
        oxygen = float(param("production.bof_oxygen_kg_per_steel_kg"))
        lime = float(param("production.bof_lime_kg_per_steel_kg"))
        steel = float(param("production.bof_steel_kg_per_batch"))
        slag = float(param("production.bof_slag_kg_per_batch"))
        co = float(param("production.bof_offgas_co_kg_per_batch"))
        co2 = float(param("production.bof_offgas_co2_kg_per_batch"))
        pig_c = float(param("thermo.pig_iron_carbon_fraction"))
        steel_c = float(param("thermo.crude_steel_carbon_fraction"))
        carbon_in = pig * pig_c
        carbon_in_steel = steel * steel_c
        carbon_in_co = co * GAS_SPECIES["bof_offgas_co"]["carbon_fraction"]
        carbon_in_co2 = co2 * GAS_SPECIES["bof_offgas_co2"]["carbon_fraction"]
        carbon_out = carbon_in_steel + carbon_in_co + carbon_in_co2
        carbon_diff = carbon_out - carbon_in
        mass_in = pig + oxygen + lime
        mass_out = steel + slag + co + co2
        mass_diff = mass_out - mass_in
        lhv = float(param("thermo.co_lhv_mj_per_kg"))
        oxygen_in = oxygen + lime * (OXYGEN_MOLAR_MASS / CAO_MOLAR_MASS)
        oxygen_in_gas = (
            co * GAS_SPECIES["bof_offgas_co"]["oxygen_fraction"]
            + co2 * GAS_SPECIES["bof_offgas_co2"]["oxygen_fraction"]
        )
        return {
            "inputs": {
                "pig_iron_kg": _round(pig),
                "oxygen_kg": _round(oxygen),
                "quicklime_kg": _round(lime),
                "total_kg": _round(mass_in),
                "carbon_kg": _round(carbon_in),
            },
            "outputs": {
                "crude_steel_kg": _round(steel),
                "bof_slag_kg": _round(slag),
                "bof_offgas_co_kg": _round(co),
                "bof_offgas_co2_kg": _round(co2),
                "offgas_total_kg": _round(co + co2),
                "total_kg": _round(mass_out),
            },
            "carbon_balance": {
                "carbon_in_kg": _round(carbon_in),
                "carbon_in_steel_kg": _round(carbon_in_steel),
                "carbon_in_co_kg": _round(carbon_in_co),
                "carbon_in_co2_kg": _round(carbon_in_co2),
                "carbon_out_kg": _round(carbon_out),
                "difference_kg": _round(carbon_diff),
                "relative_error": _round(
                    abs(carbon_diff) / carbon_in if carbon_in > 0 else 0.0, 6
                ),
                "closed": bool(
                    abs(carbon_diff) <= 0.001
                    and (carbon_in <= 0 or abs(carbon_diff) / carbon_in <= 0.01)
                ),
            },
            "oxygen_balance": {
                "oxygen_in_kg": _round(oxygen_in),
                "oxygen_in_offgas_kg": _round(oxygen_in_gas),
                "oxygen_retained_in_steel_slag_kg": _round(
                    oxygen_in - oxygen_in_gas
                ),
            },
            "mass_balance": {
                "input_kg": _round(mass_in),
                "output_kg": _round(mass_out),
                "difference_kg": _round(mass_diff),
                "closed": bool(abs(mass_diff) <= 1e-6),
            },
            "offgas_energy": {
                "co_lhv_mj_per_kg": lhv,
                "co_chemical_energy_mj": _round(co * lhv),
                "basis": "theoretical LHV if all CO is oxidized to CO2; no recovery efficiency assumed",
            },
        }

    # ---------- calcination / air separation ----------
    def calcination_balance(self, limestone_kg: float = 1.0) -> dict:
        kg = max(0.0, float(limestone_kg))
        lime_yield = float(param("production.calcination_lime_yield"))
        quicklime = kg * lime_yield
        co2 = kg * (1.0 - lime_yield)
        heat_per_kg = float(param("thermo.caco3_calcination_kj_per_kg"))
        heat_kj = kg * heat_per_kg
        return {
            "limestone_kg": _round(kg),
            "quicklime_kg": _round(quicklime),
            "carbon_dioxide_kg": _round(co2),
            "mass_balance": {
                "input_kg": _round(kg),
                "output_kg": _round(quicklime + co2),
                "closed": bool(abs((quicklime + co2) - kg) <= 1e-6),
            },
            "reaction": "CaCO3 -> CaO + CO2",
            "endothermic": True,
            "heat_demand_kj_per_kg_caco3": heat_per_kg,
            "reaction_heat_kj": _round(heat_kj),
            "reaction_heat_mj": _round(heat_kj / 1000.0),
            "basis": "thermochemical reaction enthalpy only; kiln efficiency/heat losses not included",
        }

    def air_separation_balance(self) -> dict:
        process = self.registry.get("separate_air")
        if process is None:
            return {}
        outputs = {
            flow.resource: _round(flow.amount, 6)
            for flow in process.outputs
        }
        inputs = {
            flow.resource: _round(flow.amount, 6)
            for flow in process.inputs
        }
        mass_in = sum(float(flow.mass_kg if flow.mass_kg is not None
                            else flow.amount) for flow in process.inputs)
        mass_out = sum(float(flow.mass_kg if flow.mass_kg is not None
                             else flow.amount) for flow in process.outputs)
        return {
            "inputs_kg_per_batch": inputs,
            "outputs_kg_per_batch": outputs,
            "gas_products_kg": {
                res: outputs[res] for res in
                ("oxygen", "nitrogen", "argon")
                if res in outputs
            },
            "exhaust_kg": outputs.get("air_separation_exhaust", 0.0),
            "mass_in_kg": _round(mass_in),
            "mass_out_kg": _round(mass_out),
            "mass_closed": bool(abs(mass_in - mass_out) <= 1e-6),
            "oxygen_purity_mass_fraction_of_products": _round(
                outputs.get("oxygen", 0.0)
                / max(1e-12, sum(outputs.get(r, 0.0)
                                 for r in ("oxygen", "nitrogen", "argon"))),
                6,
            ),
            "limits": (
                "lumped charcoal exhaust; cryogenic/PSA work and N2/Ar/"
                "trace CO2 separation energy not resolved"
            ),
        }

    def metrics(self) -> dict:
        return {
            "gas_inventory": self.gas_inventory(),
            "bof": self.bof_balance(),
            "calcination": self.calcination_balance(1.0),
            "air_separation": self.air_separation_balance(),
            "parameters": {
                "thermo.co_lhv_mj_per_kg":
                    float(param("thermo.co_lhv_mj_per_kg")),
                "thermo.caco3_calcination_kj_per_kg":
                    float(param("thermo.caco3_calcination_kj_per_kg")),
                "thermo.pig_iron_carbon_fraction":
                    float(param("thermo.pig_iron_carbon_fraction")),
                "thermo.crude_steel_carbon_fraction":
                    float(param("thermo.crude_steel_carbon_fraction")),
            },
            "notes": [
                "Gas species are explicit ledgered byproduct resources; lumped "
                "combustible gas/exhaust flows remain documented simplifications.",
                "Heat figures are reaction enthalpies / theoretical LHV, not "
                "captured energy; furnace efficiencies and sensible heat are not "
                "claimed.",
            ],
        }
