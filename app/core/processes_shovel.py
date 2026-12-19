"""Steel bayonet-shovel production chain (Stage 19).

This module registers two scientifically documented technology routes:

- a **low-technology / bootstrap route** (manual ore beneficiation, charcoal,
  clay-and-stone bloomery, forging and heat treatment, stone-axe woodworking,
  manual linseed-oil pressing and coating);
- a **modern industrial route** (coal coking, crushed/fluxed blast furnace,
  basic oxygen furnace, continuous casting + hot rolling, industrial blanking
  and heat treatment). Its industrial equipment (coke oven, lime kiln, blast
  furnace, BOF converter, rolling mill, press/shear, heat-treatment furnace,
  oxygen plant) is built by real construction chains in `processes_heavy.py`
  from clay, cobble and bloom iron, and oxygen comes from air separation with a
  built oxygen plant; no factory or machine is ever created for free.

Every flow is mass-balanced, every coefficient comes from
`app/core/parameters.py`, and unknown data (e.g. ore grade) remains an
explicit research task at planning time via `research_requirements`.
"""
from __future__ import annotations

import math

from app.core.parameters import get as param
from app.core.process_registry import (
    Flow, OperationTemplate, ProcessDefinition, RequirementOption,
    RequirementSlot,
)

# ---------------- geometry-derived masses (all from parameters) -------------
STEEL_DENSITY = float(param("production.steel_density_kg_per_m3"))
ASH_DENSITY = float(param("production.ash_air_dry_density_kg_per_m3"))
WOOD_DENSITY = float(param("production.wood_density_kg_per_m3"))

BLADE_L = float(param("production.shovel_blade_length_m"))
BLADE_W = float(param("production.shovel_blade_width_m"))
BLADE_T = float(param("production.shovel_blade_thickness_m"))
BLADE_MASS = round(BLADE_L * BLADE_W * BLADE_T * STEEL_DENSITY, 6)

HANDLE_L = float(param("production.shovel_handle_length_m"))
HANDLE_D = float(param("production.shovel_handle_diameter_m"))
HANDLE_VOL = math.pi * (HANDLE_D / 2.0) ** 2 * HANDLE_L
HANDLE_MASS = round(HANDLE_VOL * ASH_DENSITY, 6)

RIVET_D = float(param("production.shovel_rivet_diameter_m"))
RIVET_L = float(param("production.shovel_rivet_length_m"))
RIVET_VOL = math.pi * (RIVET_D / 2.0) ** 2 * RIVET_L
RIVET_MASS = round(RIVET_VOL * STEEL_DENSITY, 6)

HANDLE_WASTE_FRAC = float(param("production.handle_wood_waste_fraction"))
SAW_WASTE_FRAC = float(param("production.ash_sawing_waste_fraction"))
MOIST_GREEN = float(param("production.ash_green_moisture_wet_basis"))
MOIST_DRY = float(param("production.ash_air_dry_moisture_wet_basis"))
DRIED_BLANK_MASS = round(HANDLE_MASS / (1.0 - HANDLE_WASTE_FRAC), 6)
GREEN_BLANK_MASS = round(
    DRIED_BLANK_MASS * (1.0 - MOIST_DRY) / (1.0 - MOIST_GREEN), 6
)
EVAP_WATER_MASS = round(GREEN_BLANK_MASS - DRIED_BLANK_MASS, 6)
TURN_WASTE_MASS = round(DRIED_BLANK_MASS - HANDLE_MASS, 6)
ROUNDWOOD_MASS = round(GREEN_BLANK_MASS / (1.0 - SAW_WASTE_FRAC), 6)
SAW_WASTE_MASS = round(ROUNDWOOD_MASS - GREEN_BLANK_MASS, 6)

HANDLE_OIL = float(param("production.handle_oil_kg"))
BLADE_OIL = float(param("production.blade_oil_kg"))
COAT_CURE_H = float(param("production.coating_cure_hours"))
FLAX_OIL_FRAC = float(param("production.flaxseed_oil_fraction"))

ORE_FE = float(param("production.iron_ore_fe_fraction"))
CONC_FE = float(param("production.iron_concentrate_fe_fraction"))
TAIL_FE = float(param("production.iron_tailings_fe_fraction"))
CONC_YIELD = round((ORE_FE - TAIL_FE) / (CONC_FE - TAIL_FE), 6)
TAIL_YIELD = round(1.0 - CONC_YIELD, 6)

CHAR_YIELD = float(param("production.charcoal_yield_fraction"))
COKE_YIELD = float(param("production.coking_yield_fraction"))
LIME_CRUSH_YIELD = float(param("production.limestone_crushing_yield"))
LIME_YIELD = float(param("production.calcination_lime_yield"))
ROLL_YIELD = float(param("production.rolling_yield_fraction"))

BLADE_FORGING_LOSS = float(param("production.forging_loss_fraction"))
BLOOM_FOR_BLADE = round(BLADE_MASS / (1.0 - BLADE_FORGING_LOSS), 6)
BLADE_FORGE_SCALE = round(BLOOM_FOR_BLADE - BLADE_MASS, 6)
FORGE_CHARCOAL_BLADE = float(param("production.forge_charcoal_kg_per_blade"))

RIVET_LOSS = float(param("production.rivet_forging_loss_fraction"))
RIVET_BLOOM = round(RIVET_MASS / (1.0 - RIVET_LOSS), 6)
RIVET_SCALE = round(RIVET_BLOOM - RIVET_MASS, 6)
RIVET_CHARCOAL = float(param("production.rivet_charcoal_kg"))

CUT_WASTE_FRAC = float(param("production.blade_sheet_cutting_waste_fraction"))
INDUSTRIAL_BLADE_SHEET = round(BLADE_MASS / (1.0 - CUT_WASTE_FRAC), 6)
INDUSTRIAL_BLADE_OFFCUT = round(INDUSTRIAL_BLADE_SHEET - BLADE_MASS, 6)

ROLL_CRUDE_INPUT = round(1.0 / ROLL_YIELD, 6)
ROLL_SCRAP = round(ROLL_CRUDE_INPUT - 1.0, 6)

COAL_PER_COKE = round(1.0 / COKE_YIELD, 6)
COKE_BYPRODUCT = round(COAL_PER_COKE - 1.0, 6)
COKE_OVEN_GAS = round(float(param("production.coke_oven_gas_kg_per_coke_kg")), 6)
COAL_TAR = round(float(param("production.coal_tar_kg_per_coke_kg")), 6)
COKE_BREEZE = round(COKE_BYPRODUCT - COKE_OVEN_GAS - COAL_TAR, 6)

BLOOMERY_CONC = float(param("production.bloomery_concentrate_kg_per_bloom_kg"))
BLOOMERY_CHAR = float(param("production.bloomery_charcoal_kg_per_bloom_kg"))
BLOOMERY_LIME = float(param("production.bloomery_limestone_kg_per_bloom_kg"))
BLOOMERY_SLAG = float(param("production.bloomery_slag_kg_per_bloom_kg"))
BLOOMERY_EXHAUST = float(param("production.bloomery_exhaust_kg_per_bloom_kg"))

BF_ORE = float(param("production.blast_furnace_ore_kg_per_pig_kg"))
BF_COKE = float(param("production.blast_furnace_coke_kg_per_pig_kg"))
BF_LIME = float(param("production.blast_furnace_limestone_kg_per_pig_kg"))
BF_SLAG = float(param("production.blast_furnace_slag_kg_per_pig_kg"))
BF_GAS = float(param("production.blast_furnace_gas_kg_per_pig_kg"))

BOF_PIG = float(param("production.bof_pig_iron_kg_per_steel_kg"))
BOF_O2 = float(param("production.bof_oxygen_kg_per_steel_kg"))
BOF_LIME = float(param("production.bof_lime_kg_per_steel_kg"))
BOF_STEEL = float(param("production.bof_steel_kg_per_batch"))
BOF_SLAG = float(param("production.bof_slag_kg_per_batch"))
BOF_OFFGAS_CO = float(param("production.bof_offgas_co_kg_per_batch"))
BOF_OFFGAS_CO2 = float(param("production.bof_offgas_co2_kg_per_batch"))

SHOVEL_MASS = round(
    BLADE_MASS + BLADE_OIL + HANDLE_MASS + HANDLE_OIL + RIVET_MASS, 6
)
OILED_HANDLE_MASS = round(HANDLE_MASS + HANDLE_OIL, 6)
OILED_BLADE_MASS = round(BLADE_MASS + BLADE_OIL, 6)
CHARCOAL_VOLATILES = round(
    (1.0 / CHAR_YIELD) - 1.0, 6
)
TIMBER_PER_CHARCOAL_M3 = round((1.0 / CHAR_YIELD) / WOOD_DENSITY, 9)


def _minutes(hours: float) -> float:
    return round(float(hours) * 60.0, 3)


def _extract(pid: str, resource: str, rate_key: str, description: str,
             confidence: str = "low",
             research: tuple[dict, ...] = ()) -> ProcessDefinition:
    rate = float(param(rate_key))
    minutes = round(60.0 / rate, 3)
    return ProcessDefinition(
        id=pid, name=f"Collect {resource}", purpose=description,
        outputs=(Flow(resource, 1.0, "kg", mass_kg=1.0, role="output"),),
        source_deposit={"resource": resource, "unit": "kg", "mass_kg_per_unit": 1.0},
        research_requirements=tuple(research),
        operations=(
            OperationTemplate(
                seq=1, action="extract_from_deposit",
                name=f"Extract {resource} from a real deposit",
                activity="foraging", minutes_per_batch=minutes, kind="extract",
                verification={"criteria": ["quantity_matches_request",
                                           "deposit_balance_decreases"],
                              "method": "ledger_receipt"},
                preconditions=("deposit stock >= quantity", "actor is in region"),
            ),
            OperationTemplate(
                seq=2, action="measure_verify",
                name=f"Verify extracted {resource}", activity="social",
                minutes_per_batch=10.0, kind="verify",
                verification={"criteria": ["amount_recorded", "unit_matches"],
                              "method": "ledger_stock_check"},
                preconditions=("extraction transaction exists",),
            ),
        ),
        constraints={"input_rate_per_hour": rate, "input_unit": "kg",
                     "temperature_c": "ambient"},
        applicability=f"Real deposit of {resource}; manual extraction.",
        limits=("Extraction cannot exceed deposit balance or regeneration.",
                "Rate is a simulation-scale estimate."),
        controls=("Ledger receipt and deposit balance decrease.",
                  "Mass/unit measured and recorded."),
        sources=("app/core/parameters.py production.* collection rates "
                 "(simulation-scale estimates from human foraging/harvest work).",),
        confidence=confidence, tech_level=0, verified=True,
        skill={}, physical_parameters=(rate_key,),
    )


def _build_process(pid: str, name: str, product: str, output_mass: float,
                   clay_kg: float, cobble_kg: float, elapsed_h: float,
                   labor_h: float) -> ProcessDefinition:
    return ProcessDefinition(
        id=pid, name=name, purpose=f"Build a usable {product} from clay and stone.",
        inputs=(Flow("clay", clay_kg, "kg", mass_kg=clay_kg),
                Flow("cobble", cobble_kg, "kg", mass_kg=cobble_kg)),
        outputs=(Flow(product, 1.0, "piece", mass_kg=round(clay_kg + cobble_kg, 6),
                      role="output"),),
        operations=(
            OperationTemplate(
                seq=1, action="build_structure", name=name, activity="crafting",
                minutes_per_batch=_minutes(elapsed_h), kind="transform",
                labor_minutes_per_batch=_minutes(labor_h),
                parameters={"site_ref": "community workshop / furnace site"},
                verification={"criteria": ["dimensions_match_design",
                                           "walls_cured_and_ready"],
                              "method": "visual_and_measurement_check"},
                preconditions=("clay and cobble are at the site", "site is prepared"),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Verify structure and drying",
                activity="social", minutes_per_batch=10.0, kind="verify",
                verification={"criteria": ["structure_complete",
                                           "mass_balance_ok",
                                           "ready_for_firing"],
                              "method": "inspection_and_measurement"},
                preconditions=("structure exists",),
            ),
        ),
        constraints={"max_temperature_c": 1250.0 if "bloomery" in pid else 900.0,
                     "materials": "clay and stone", "curing": "air-dry before use"},
        applicability="Bootstrap clay-and-stone furnace/hearth built on site.",
        limits=("Bellows/leather are not separately tracked yet; construction is a "
                "simplified clay/stone kit. This limitation is explicit.",
                "Single actor labour compressed; helpful for small batch scale."),
        controls=("Dimensions and drying state checked before first use.",
                  "Mass of clay+cobble equals mass of structure."),
        sources=("app/core/parameters.py production.build_* and furnace material "
                 "parameters (simulation-scale estimates).",),
        confidence="low", tech_level=1, verified=True,
        skill={"toolmaking": float(param("production.min_toolmaking_skill"))},
        physical_parameters=(
            "production.build_bloomery_elapsed_hours"
            if "bloomery" in pid else "production.build_forge_elapsed_hours",
            "production.build_bloomery_labor_hours"
            if "bloomery" in pid else "production.build_forge_labor_hours",
            "production.bloomery_clay_kg" if "bloomery" in pid else "production.forge_clay_kg",
            "production.bloomery_cobble_kg" if "bloomery" in pid else "production.forge_cobble_kg",
        ),
    )


SHOVEL_PROCESSES: tuple[ProcessDefinition, ...] = (
    # ---- extraction of new raw materials ----
    _extract("extract_iron_ore", "iron",
             "production.collect_iron_ore_kg_per_hour",
             "Collect iron-bearing ore from a real deposit.",
             research=({
                 "key": "iron_ore_grade",
                 "description": "Assay iron-ore Fe grade, gangue and moisture before setting beneficiation yield",
                 "method": "field_sampling_and_assay",
                 "parameters_to_measure": ["fe_percent", "gangue_percent", "moisture_percent"],
             },)),
    _extract("gather_coal", "coal", "production.collect_coal_kg_per_hour",
             "Collect coal from a real deposit for coking."),
    _extract("gather_limestone", "limestone",
             "production.collect_limestone_kg_per_hour",
             "Collect limestone for flux/crushing."),
    _extract("gather_ash_timber", "ash_timber",
             "production.collect_ash_timber_kg_per_hour",
             "Fell and collect ash roundwood from a real forest deposit."),
    _extract("gather_flax_seed", "flax_seed",
             "production.collect_flax_seed_kg_per_hour",
             "Harvest flax seed for linseed oil."),
    _extract("gather_clay", "clay", "production.collect_clay_kg_per_hour",
             "Dig clay from a floodplain deposit."),

    # ---- steel-shovel component chains: mining / beneficiation / fuels ----
    ProcessDefinition(
        id="beneficiate_iron_ore", name="Beneficiate iron ore",
        purpose="Crush, grind and sort ore into iron concentrate and tailings.",
        inputs=(Flow("iron", 1.0, "kg", mass_kg=1.0),),
        outputs=(
            Flow("iron_concentrate", CONC_YIELD, "kg", mass_kg=CONC_YIELD, role="output"),
            Flow("iron_tailings", TAIL_YIELD, "kg", mass_kg=TAIL_YIELD, role="byproduct"),
        ),
        equipment=(RequirementSlot(
            slot="crusher",
            options=(
                RequirementOption("cobble", 1.5, "kg", reusable=True, consumed=False,
                                  note="manual hammerstone crushing/grinding"),
                RequirementOption("industrial_crusher", 1.0, "piece", reusable=True,
                                  consumed=False, note="industrial crusher built by build_industrial_crusher"),
            ),
            logic="any",
        ),),
        operations=(
            OperationTemplate(
                seq=1, action="sort_inspect", name="Crush, grind and sort ore",
                activity="crafting",
                minutes_per_batch=_minutes(param("production.ore_beneficiation_elapsed_hours")),
                kind="transform",
                labor_minutes_per_batch=_minutes(param("production.ore_beneficiation_labor_hours")),
                parameters={"criteria": "crushed_and_magnetic_or_density_sorted"},
                verification={"criteria": ["concentrate_and_tailings_weighed",
                                           "fe_balance_documented"],
                              "method": "weigh_and_assay"},
                preconditions=("ore sample grade is known/researched",
                               "hammerstone or crusher is available"),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Weigh concentrate and tailings",
                activity="social", minutes_per_batch=10.0, kind="verify",
                verification={"criteria": ["mass_balance_ok",
                                           "concentrate_grade_checked"],
                              "method": "weigh_and_assay"},
                preconditions=("concentrate and tailings exist",),
            ),
        ),
        constraints={
            "ore_fe_fraction": ORE_FE, "concentrate_fe_fraction": CONC_FE,
            "tailings_fe_fraction": TAIL_FE,
            "concentrate_mass_yield": CONC_YIELD,
            "process_temperature_c": "ambient",
        },
        applicability="Low-technology manual ore dressing with hammerstones; industrial option exists as OR alternative.",
        limits=("Mass yield is derived from Fe grades: (ore - tailings)/(concentrate - tailings).",
                "Fe units are tracked in parameters/controls; assay research required."),
        controls=("Fe-grade balance closes: ore Fe = concentrate Fe + tailings Fe.",
                  "Concentrate and tailings masses weighed."),
        sources=("app/core/parameters.py production.iron_* grades (USGS/worldsteel order-of-magnitude).",
                 "Iron-ore beneficiation practice (crushing, grinding, gravity/magnetic separation)."),
        confidence="low", tech_level=1, verified=True,
        skill={"toolmaking": float(param("production.min_toolmaking_skill"))},
        physical_parameters=(
            "production.iron_ore_fe_fraction",
            "production.iron_concentrate_fe_fraction",
            "production.iron_tailings_fe_fraction",
            "production.ore_beneficiation_elapsed_hours",
            "production.ore_beneficiation_labor_hours",
        ),
    ),
    ProcessDefinition(
        id="crush_limestone", name="Crush limestone",
        purpose="Crush limestone to 10-50 mm flux chips and fines.",
        inputs=(Flow("limestone", 1.0, "kg", mass_kg=1.0),),
        outputs=(
            Flow("crushed_limestone", LIME_CRUSH_YIELD, "kg",
                 mass_kg=LIME_CRUSH_YIELD, role="output"),
            Flow("limestone_dust", round(1.0 - LIME_CRUSH_YIELD, 6), "kg",
                 mass_kg=round(1.0 - LIME_CRUSH_YIELD, 6), role="byproduct"),
        ),
        equipment=(RequirementSlot(
            slot="crusher",
            options=(
                RequirementOption("cobble", 1.5, "kg", reusable=True, consumed=False,
                                  note="manual hammerstone"),
                RequirementOption("industrial_crusher", 1.0, "piece", reusable=True,
                                  consumed=False, note="industrial crusher built by build_industrial_crusher"),
            ),
            logic="any",
        ),),
        operations=(
            OperationTemplate(
                seq=1, action="sort_inspect", name="Crush and sort limestone",
                activity="crafting",
                minutes_per_batch=_minutes(param("production.limestone_crushing_elapsed_hours")),
                kind="transform",
                labor_minutes_per_batch=_minutes(param("production.limestone_crushing_labor_hours")),
                parameters={"criteria": "10_to_50_mm_flux_chips"},
                verification={"criteria": ["chip_size_checked", "mass_balance_ok"],
                              "method": "sieve_and_weigh"},
                preconditions=("limestone is held", "hammerstone is available"),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Verify crushed limestone",
                activity="social", minutes_per_batch=10.0, kind="verify",
                verification={"criteria": ["mass_balance_ok", "size_ok"],
                              "method": "sieve_and_weigh"},
                preconditions=("crushed limestone exists",),
            ),
        ),
        constraints={"crushing_yield_fraction": LIME_CRUSH_YIELD,
                     "target_size_mm": "10-50"},
        applicability="Manual flux crushing; industrial crusher is an OR alternative.",
        limits=("Yield is a simulation-scale estimate; fines are recorded as byproduct.",),
        controls=("Mass balance and chip-size check.",),
        sources=("app/core/parameters.py production.limestone_crushing_* estimates.",),
        confidence="low", tech_level=1, verified=True,
        skill={"toolmaking": float(param("production.min_toolmaking_skill"))},
        physical_parameters=("production.limestone_crushing_yield",
                             "production.limestone_crushing_elapsed_hours",
                             "production.limestone_crushing_labor_hours"),
    ),
    ProcessDefinition(
        id="carbonize_charcoal", name="Carbonize wood into charcoal",
        purpose="Slow pyrolysis of stacked wood in an earth-covered clamp/kiln.",
        inputs=(Flow("timber", TIMBER_PER_CHARCOAL_M3, "m3",
                     mass_kg=round(TIMBER_PER_CHARCOAL_M3 * WOOD_DENSITY, 6)),),
        outputs=(
            Flow("charcoal", 1.0, "kg", mass_kg=1.0, role="output"),
            Flow("charcoal_volatiles", CHARCOAL_VOLATILES, "kg",
                 mass_kg=CHARCOAL_VOLATILES, role="byproduct"),
        ),
        operations=(
            OperationTemplate(
                seq=1, action="carbonize", name="Stack, ignite, smother and cool charcoal clamp",
                activity="crafting",
                minutes_per_batch=_minutes(param("production.charcoal_kiln_elapsed_hours")),
                kind="transform",
                labor_minutes_per_batch=_minutes(param("production.charcoal_kiln_labor_hours")),
                parameters={"temperature_range_c": "300-500"},
                verification={"criteria": ["charcoal_weighed", "mass_balance_ok"],
                              "method": "weigh_and_visual_check"},
                preconditions=("dry wood is stacked", "clamp is covered with earth"),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Weigh charcoal and check quality",
                activity="social", minutes_per_batch=10.0, kind="verify",
                verification={"criteria": ["charcoal_mass_recorded",
                                           "volatiles_byproduct_recorded",
                                           "mass_balance_ok"],
                              "method": "weigh_and_inspect"},
                preconditions=("charcoal exists",),
            ),
        ),
        constraints={
            "temperature_range_c": "300-500",
            "charcoal_yield_fraction": CHAR_YIELD,
            "wood_density_kg_per_m3": WOOD_DENSITY,
        },
        applicability="Earth-covered clamp kiln using local wood; FAO simple charcoal technologies.",
        limits=("Yield 25% is mid-range of traditional earth kilns (10-35%).",
                "Emission gas/particulates not tracked; volatiles mass is recorded as byproduct."),
        controls=("Charcoal + volatile byproduct mass equals wood input.",
                  "Charcoal weighed and visually checked."),
        sources=("FAO Forestry Paper 41, Simple Technologies for Charcoal Making "
                 "(traditional kiln yields and times).",
                 "app/core/parameters.py production.charcoal_* and wood_density."),
        confidence="medium", tech_level=1, verified=True,
        skill={"toolmaking": float(param("production.min_toolmaking_skill"))},
        physical_parameters=("production.charcoal_yield_fraction",
                             "production.wood_density_kg_per_m3",
                             "production.charcoal_kiln_elapsed_hours",
                             "production.charcoal_kiln_labor_hours"),
    ),

    # ---- ash handle chain (sawing, 9-month air drying, turning, oiling) ----
    ProcessDefinition(
        id="saw_ash_blank", name="Saw green ash handle blank",
        purpose="Cut a green ash blank from roundwood for a 1.2 m handle.",
        inputs=(Flow("ash_timber", ROUNDWOOD_MASS, "kg",
                     mass_kg=ROUNDWOOD_MASS),),
        outputs=(
            Flow("green_ash_blank", GREEN_BLANK_MASS, "kg",
                 mass_kg=GREEN_BLANK_MASS, role="output"),
            Flow("ash_sawdust", SAW_WASTE_MASS, "kg", mass_kg=SAW_WASTE_MASS,
                 role="byproduct"),
        ),
        equipment=(RequirementSlot(
            slot="wood_cutting_tool",
            options=(
                RequirementOption("stone_axe", 1.0, "piece", reusable=True,
                                  consumed=False, note="bootstrap hafted stone axe"),
                RequirementOption("steel_saw", 1.0, "piece", reusable=True,
                                  consumed=False, note="industrial saw forged by forge_steel_saw"),
            ),
            logic="any",
        ),),
        operations=(
            OperationTemplate(
                seq=1, action="shape_wood", name="Cross-cut and split the ash blank",
                activity="crafting",
                minutes_per_batch=_minutes(param("production.saw_ash_blank_hours")),
                kind="transform",
                labor_minutes_per_batch=_minutes(param("production.saw_ash_blank_hours")),
                verification={"criteria": ["blank_length_ok",
                                           "saw_waste_recorded"],
                              "method": "measure_and_weigh"},
                preconditions=("fresh ash log is held", "cutting tool is available"),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Measure green blank and sawdust",
                activity="social", minutes_per_batch=10.0, kind="verify",
                verification={"criteria": ["mass_balance_ok", "length_recorded"],
                              "method": "measuring_tape_and_scale"},
                preconditions=("green blank and sawdust exist",),
            ),
        ),
        constraints={
            "roundwood_mass_kg": ROUNDWOOD_MASS,
            "green_blank_mass_kg": GREEN_BLANK_MASS,
            "sawdust_mass_kg": SAW_WASTE_MASS,
            "green_moisture_fraction": MOIST_GREEN,
            "sawing_waste_fraction": SAW_WASTE_FRAC,
        },
        applicability="Manual low-technology conversion of fresh ash roundwood into handle blanks.",
        limits=("Waste fractions are estimates; sawdust is tracked as a real byproduct.",),
        controls=("Mass balance covers sawdust; blank length checked against 1.2 m handle.",
                  "Green blank is sent to the drying operation before turning."),
        sources=("Wood drying practice and hardwood conversion; FAO wood processing "
                 "references (estimate).",
                 "app/core/parameters.py production.ash_* and saw_ash_blank_hours."),
        confidence="low", tech_level=1, verified=True,
        skill={"toolmaking": float(param("production.min_toolmaking_skill"))},
        physical_parameters=("production.ash_green_moisture_wet_basis",
                             "production.ash_sawing_waste_fraction",
                             "production.ash_air_dry_density_kg_per_m3",
                             "production.saw_ash_blank_hours"),
    ),
    ProcessDefinition(
        id="air_dry_ash_blank", name="Air-dry ash handle blank",
        purpose="Air-dry green ash to ~12% moisture (6-12 months, passive).",
        inputs=(Flow("green_ash_blank", GREEN_BLANK_MASS, "kg",
                     mass_kg=GREEN_BLANK_MASS),),
        outputs=(
            Flow("dried_ash_blank", DRIED_BLANK_MASS, "kg",
                 mass_kg=DRIED_BLANK_MASS, role="output"),
            Flow("water", EVAP_WATER_MASS, "liter", mass_kg=EVAP_WATER_MASS,
                 role="byproduct"),
        ),
        operations=(
            OperationTemplate(
                seq=1, action="dry", name="Stack, ventilate and air-dry the ash blank",
                activity="crafting",
                minutes_per_batch=float(param("production.ash_air_dry_days")) * 1440.0,
                kind="transform",
                labor_minutes_per_batch=float(
                    param("production.ash_air_dry_supervision_minutes")
                ),
                parameters={
                    "target_moisture_fraction": MOIST_DRY,
                    "method": "shaded_air_drying_with_spacers",
                    "duration_hours": float(param("production.ash_air_dry_days")) * 24.0,
                },
                verification={"criteria": ["moisture_at_12_percent_or_below",
                                           "no_cracks_or_warping",
                                           "dry_mass_and_evaporated_water_recorded"],
                              "method": "moisture_check_and_weigh"},
                preconditions=("green blank is cut and labelled", "dry shaded rack is available"),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Weigh dry blank and check moisture",
                activity="social", minutes_per_batch=10.0, kind="verify",
                verification={"criteria": ["target_moisture_achieved",
                                           "mass_balance_ok"],
                              "method": "moisture_meter_or_oven_test"},
                preconditions=("dried blank exists",),
            ),
        ),
        constraints={
            "green_moisture_fraction": MOIST_GREEN,
            "target_moisture_fraction": MOIST_DRY,
            "air_dry_days": float(param("production.ash_air_dry_days")),
            "passive_storage": "ventilated drying rack, no active heating",
            "temperature_c": "ambient",
        },
        applicability="Natural seasoning of hardwood handle blanks; 6-12+ months.",
        limits=("Elapsed time is 270 days while direct labour is only 10 minutes per batch.",
                "Moisture loss is tracked as water byproduct (mass-preserving).",
                "Batch scaling is linear in the model; a real kiln charges many blanks together."),
        controls=("Mass balance: green blank = dry blank + evaporated water.",
                  "Final moisture verified at <=12% before turning."),
        sources=("Hardwood air-drying recommendation 6-12+ months (forest products "
                 "extension publications; user specification).",
                 "app/core/parameters.py production.ash_air_dry_* and moisture fractions."),
        confidence="medium", tech_level=1, verified=True,
        skill={"toolmaking": float(param("production.min_toolmaking_skill"))},
        physical_parameters=("production.ash_air_dry_days",
                             "production.ash_air_dry_supervision_minutes",
                             "production.ash_green_moisture_wet_basis",
                             "production.ash_air_dry_moisture_wet_basis"),
    ),
    ProcessDefinition(
        id="turn_ash_handle", name="Turn and sand ash handle",
        purpose="Shape a 1.2 m ash handle with 35 mm grip and tapered socket end.",
        inputs=(Flow("dried_ash_blank", DRIED_BLANK_MASS, "kg",
                     mass_kg=DRIED_BLANK_MASS),),
        outputs=(
            Flow("ash_handle", HANDLE_MASS, "kg", mass_kg=HANDLE_MASS, role="output"),
            Flow("ash_wood_waste", TURN_WASTE_MASS, "kg", mass_kg=TURN_WASTE_MASS,
                 role="byproduct"),
        ),
        equipment=(RequirementSlot(
            slot="wood_shaping_tool",
            options=(
                RequirementOption("stone_axe", 1.0, "piece", reusable=True,
                                  consumed=False, note="stone axe/adze hand shaping"),
                RequirementOption("wood_lathe", 1.0, "piece", reusable=True,
                                  consumed=False, note="industrial wood lathe built by build_wood_lathe"),
            ),
            logic="any",
        ),),
        operations=(
            OperationTemplate(
                seq=1, action="shape_wood", name="Turn/taper and sand the handle",
                activity="crafting",
                minutes_per_batch=_minutes(param("production.turn_ash_handle_hours")),
                kind="transform",
                labor_minutes_per_batch=_minutes(param("production.turn_ash_handle_hours")),
                verification={"criteria": ["length_within_1_2m_tolerance",
                                           "grip_diameter_near_35mm",
                                           "socket_taper_matches_blade_socket",
                                           "wood_waste_recorded"],
                              "method": "measure_and_visual_check"},
                preconditions=("dry blank is held", "shaping tool is available",
                               "actor has toolmaking skill"),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Measure handle dimensions and mass",
                activity="social", minutes_per_batch=10.0, kind="verify",
                verification={"criteria": ["handle_dimensions_ok", "mass_balance_ok"],
                              "method": "caliper_and_scale"},
                preconditions=("shaped handle exists",),
            ),
        ),
        constraints={
            "handle_length_m": HANDLE_L,
            "handle_diameter_m": HANDLE_D,
            "handle_mass_kg": HANDLE_MASS,
            "turning_waste_fraction": HANDLE_WASTE_FRAC,
            "air_dry_density_kg_per_m3": ASH_DENSITY,
        },
        applicability="Bootstrap hand shaping or carved wooden lathe; industrial lathe is an OR alternative.",
        limits=("Waste fraction 30% is an estimate; turning waste is recorded as wood byproduct.",),
        controls=("Handle dimensions, socket taper and mass verified.",
                  "Dried blank mass = handle + wood waste."),
        sources=("Wood turning practice and ash handle dimensions (user specification).",
                 "app/core/parameters.py production.ash_air_dry_density_* and turn hours."),
        confidence="low", tech_level=1, verified=True,
        skill={"toolmaking": float(param("production.min_toolmaking_skill"))},
        physical_parameters=("production.shovel_handle_length_m",
                             "production.shovel_handle_diameter_m",
                             "production.handle_wood_waste_fraction",
                             "production.turn_ash_handle_hours"),
    ),

    # ---- linseed oil / coating chain ----
    ProcessDefinition(
        id="press_flaxseed_oil", name="Press linseed oil",
        purpose="Crush and press flax seed into linseed oil and press cake.",
        inputs=(Flow("flax_seed", 1.0, "kg", mass_kg=1.0),),
        outputs=(
            Flow("linseed_oil", FLAX_OIL_FRAC, "kg", mass_kg=FLAX_OIL_FRAC,
                 role="output"),
            Flow("flax_cake", round(1.0 - FLAX_OIL_FRAC, 6), "kg",
                 mass_kg=round(1.0 - FLAX_OIL_FRAC, 6), role="byproduct"),
        ),
        equipment=(RequirementSlot(
            slot="press",
            options=(
                RequirementOption("cobble", 1.5, "kg", reusable=True, consumed=False,
                                  note="stone mortar/pestle for tiny oil batches"),
                RequirementOption("oil_press", 1.0, "piece", reusable=True,
                                  consumed=False, note="mechanical oil press built by build_oil_press"),
            ),
            logic="any",
        ),),
        operations=(
            OperationTemplate(
                seq=1, action="press_extract", name="Crush seed and press out oil",
                activity="crafting",
                minutes_per_batch=_minutes(param("production.flaxseed_press_elapsed_hours")),
                kind="transform",
                labor_minutes_per_batch=_minutes(param("production.flaxseed_press_labor_hours")),
                parameters={"method": "stone_mortar_cold_press"},
                verification={"criteria": ["oil_and_cake_weighed",
                                           "seed_mass_balance_ok"],
                              "method": "weigh"},
                preconditions=("flax seed is clean and dry", "stone mortar/press is available"),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Weigh oil and press cake",
                activity="social", minutes_per_batch=10.0, kind="verify",
                verification={"criteria": ["oil_mass_recorded", "mass_balance_ok"],
                              "method": "weigh"},
                preconditions=("oil and cake exist",),
            ),
        ),
        constraints={"oil_fraction": FLAX_OIL_FRAC, "press_temperature_c": "ambient",
                     "seed_mass_kg": 1.0},
        applicability="Small-batch linseed oil pressing with stone mortar/press; cold press.",
        limits=("Oil yield 30% is mid-range of 25-35%; press cake is a real byproduct.",),
        controls=("Oil + press cake mass equals seed input.",),
        sources=("Oilseed cold-pressing yield range; app/core/parameters.py "
                 "production.flaxseed_oil_fraction and press hours (estimate).",),
        confidence="low", tech_level=1, verified=True,
        skill={"toolmaking": float(param("production.min_toolmaking_skill"))},
        physical_parameters=("production.flaxseed_oil_fraction",
                             "production.flaxseed_press_elapsed_hours",
                             "production.flaxseed_press_labor_hours"),
    ),
    ProcessDefinition(
        id="oil_ash_handle", name="Oil the ash handle",
        purpose="Apply a thin linseed-oil protective finish to the wooden handle.",
        inputs=(
            Flow("ash_handle", HANDLE_MASS, "kg", mass_kg=HANDLE_MASS),
            Flow("linseed_oil", HANDLE_OIL, "kg", mass_kg=HANDLE_OIL),
        ),
        outputs=(
            Flow("oiled_ash_handle", OILED_HANDLE_MASS, "kg",
                 mass_kg=OILED_HANDLE_MASS, role="output"),
        ),
        operations=(
            OperationTemplate(
                seq=1, action="coat_surface", name="Wipe linseed oil onto handle and cure",
                activity="crafting",
                minutes_per_batch=_minutes(COAT_CURE_H), kind="transform",
                labor_minutes_per_batch=15.0,
                parameters={"coating_resource": "linseed_oil",
                            "amount": HANDLE_OIL, "unit": "kg",
                            "method": "wipe_thin_film_and_cure"},
                verification={"criteria": ["oil_mass_recorded",
                                           "surface_evenly_coated",
                                           "cured_without_tackiness"],
                              "method": "visual_and_touch_check"},
                preconditions=("handle is dry and dust-free", "linseed oil is available"),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Verify cured handle coating",
                activity="social", minutes_per_batch=10.0, kind="verify",
                verification={"criteria": ["mass_balance_ok", "coating_cured"],
                              "method": "visual_and_weigh"},
                preconditions=("oiled handle exists",),
            ),
        ),
        constraints={"oil_mass_kg": HANDLE_OIL, "cure_hours": COAT_CURE_H,
                     "temperature_c": "ambient"},
        applicability="Linseed oil cures by air oxidation into a water-resistant film; low-tech finish.",
        limits=("Oil absorbed mass is tracked in the ledger; drying oil rags fire risk not modelled.",),
        controls=("Mass balance: handle + oil = oiled handle; cured film inspected.",),
        sources=("Wood-finishing practice: boiled/raw linseed oil protective finish (extension guides).",
                 "app/core/parameters.py production.handle_oil_kg and coating_cure_hours."),
        confidence="medium", tech_level=1, verified=True,
        skill={"toolmaking": float(param("production.min_toolmaking_skill"))},
        physical_parameters=("production.handle_oil_kg",
                             "production.coating_cure_hours"),
    ),
    ProcessDefinition(
        id="coat_blade", name="Oil the steel blade",
        purpose="Apply a thin linseed-oil rust-preventive film to the finished blade.",
        inputs=(
            Flow("shovel_blade", 1.0, "piece", mass_kg=BLADE_MASS),
            Flow("linseed_oil", BLADE_OIL, "kg", mass_kg=BLADE_OIL),
        ),
        outputs=(
            Flow("oiled_shovel_blade", 1.0, "piece", mass_kg=OILED_BLADE_MASS,
                 role="output"),
        ),
        operations=(
            OperationTemplate(
                seq=1, action="coat_surface", name="Wipe thin linseed-oil film on blade",
                activity="crafting",
                minutes_per_batch=_minutes(COAT_CURE_H), kind="transform",
                labor_minutes_per_batch=15.0,
                parameters={"coating_resource": "linseed_oil",
                            "amount": BLADE_OIL, "unit": "kg",
                            "method": "wipe_thin_film_and_cure"},
                verification={"criteria": ["oil_mass_recorded", "surface_coated"],
                              "method": "visual_and_touch_check"},
                preconditions=("blade is clean and dry", "linseed oil is available"),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Verify blade coating",
                activity="social", minutes_per_batch=10.0, kind="verify",
                verification={"criteria": ["mass_balance_ok", "coating_cured"],
                              "method": "visual_and_weigh"},
                preconditions=("oiled blade exists",),
            ),
        ),
        constraints={"oil_mass_kg": BLADE_OIL, "cure_hours": COAT_CURE_H,
                     "temperature_c": "ambient"},
        applicability="Linseed-oil rust-preventive wipe for carbon-steel tools; a transparent protective coating.",
        limits=("Abrasion/wear of the oil film is not yet modelled; mass absorbed is tracked.",),
        controls=("Mass balance: blade + oil = oiled blade; film inspected.",),
        sources=("Tool-care practice: linseed oil as protective film on steel/wood tools "
                 "(traditional and museum conservation references).",
                 "app/core/parameters.py production.blade_oil_kg and coating_cure_hours."),
        confidence="medium", tech_level=1, verified=True,
        skill={"toolmaking": float(param("production.min_toolmaking_skill"))},
        physical_parameters=("production.blade_oil_kg", "production.coating_cure_hours"),
    ),

    # ---- bootstrap iron/steel and blade ----
    _build_process(
        "build_bloomery_furnace", "Build clay-and-stone bloomery furnace",
        "bloomery_furnace",
        round(float(param("production.bloomery_clay_kg"))
              + float(param("production.bloomery_cobble_kg")), 6),
        float(param("production.bloomery_clay_kg")),
        float(param("production.bloomery_cobble_kg")),
        float(param("production.build_bloomery_elapsed_hours")),
        float(param("production.build_bloomery_labor_hours")),
    ),
    _build_process(
        "build_forge_hearth", "Build clay-and-stone forge hearth", "forge_hearth",
        round(float(param("production.forge_clay_kg"))
              + float(param("production.forge_cobble_kg")), 6),
        float(param("production.forge_clay_kg")),
        float(param("production.forge_cobble_kg")),
        float(param("production.build_forge_elapsed_hours")),
        float(param("production.build_forge_labor_hours")),
    ),
    ProcessDefinition(
        id="smelt_bloomery", name="Smelt bloom iron in a bloomery",
        purpose="Reduce beneficiated iron concentrate with charcoal in a clay bloomery.",
        inputs=(
            Flow("iron_concentrate", BLOOMERY_CONC, "kg", mass_kg=BLOOMERY_CONC),
            Flow("charcoal", BLOOMERY_CHAR, "kg", mass_kg=BLOOMERY_CHAR),
            Flow("crushed_limestone", BLOOMERY_LIME, "kg", mass_kg=BLOOMERY_LIME),
        ),
        outputs=(
            Flow("bloom_iron", 1.0, "kg", mass_kg=1.0, role="output"),
            Flow("bloomery_slag", BLOOMERY_SLAG, "kg", mass_kg=BLOOMERY_SLAG,
                 role="byproduct"),
            Flow("bloomery_exhaust", BLOOMERY_EXHAUST, "kg",
                 mass_kg=BLOOMERY_EXHAUST, role="byproduct"),
        ),
        equipment=(
            RequirementSlot(
                slot="bloomery_furnace",
                options=(
                    RequirementOption("bloomery_furnace", 1.0, "piece",
                                      reusable=True, consumed=False,
                                      note="clay-and-stone furnace built from clay + cobble"),
                    RequirementOption("blast_furnace", 1.0, "piece", reusable=True,
                                      consumed=False,
                                      note="industrial blast furnace built by build_blast_furnace"),
                ),
                logic="any",
            ),
            RequirementSlot(
                slot="air_blast",
                options=(
                    RequirementOption("cobble", 1.5, "kg", reusable=True, consumed=False,
                                      note="manual hammerstones/tuyere maintenance kit"),
                    RequirementOption("industrial_blower", 1.0, "piece", reusable=True,
                                      consumed=False,
                                      note="mechanical blower built by build_industrial_blower"),
                ),
                logic="any",
            ),
        ),
        operations=(
            OperationTemplate(
                seq=1, action="smelt", name="Charge, blow and tap the bloomery",
                activity="crafting",
                minutes_per_batch=_minutes(float(param("production.bloomery_smelt_elapsed_hours"))),
                kind="transform",
                labor_minutes_per_batch=_minutes(float(param("production.bloomery_smelt_labor_hours"))),
                parameters={"temperature_c": float(param("production.bloomery_temp_c")),
                            "furnace_ref": "bloomery_furnace"},
                verification={"criteria": ["bloom_iron_weighed", "slag_and_exhaust_weighed",
                                           "mass_balance_ok"],
                              "method": "weigh_and_visual_check"},
                preconditions=("furnace is built and dry", "concentrate, charcoal and flux are dry",
                               "actor has toolmaking skill"),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Inspect bloom and weigh products",
                activity="social", minutes_per_batch=10.0, kind="verify",
                verification={"criteria": ["iron_bloom_present", "mass_balance_ok"],
                              "method": "weigh_and_visual_check"},
                preconditions=("bloom, slag and exhaust are separated",),
            ),
        ),
        constraints={
            "temperature_c": float(param("production.bloomery_temp_c")),
            "charge_masses_kg": {
                "iron_concentrate": BLOOMERY_CONC, "charcoal": BLOOMERY_CHAR,
                "crushed_limestone": BLOOMERY_LIME,
            },
            "output_masses_kg": {
                "bloom_iron": 1.0, "bloomery_slag": BLOOMERY_SLAG,
                "bloomery_exhaust": BLOOMERY_EXHAUST,
            },
            "air_supply": "manual hand blast through clay tuyere (bellows simplified)",
        },
        applicability="Direct reduction bloomery smelting; produces low-carbon bloom iron for forging.",
        limits=("Charge/output ratios are simulation-scale experimental-archaeology estimates.",
                "Hand bellows leather/wood construction is folded into the furnace/air-blast kit "
                "and not yet a separate ledgered item; flagged as a model limitation."),
        controls=("Mass balance of charge vs bloom + slag + exhaust verified.",
                  "Bloom presence and slag separation checked."),
        sources=("Experimental archaeometallurgy of bloomery iron smelting "
                 "(charge ratios and 8-12 h campaign times; estimates).",
                 "app/core/parameters.py production.bloomery_* values."),
        confidence="low", tech_level=2, verified=True,
        skill={"toolmaking": float(param("production.assembly_min_toolmaking_skill"))},
        physical_parameters=(
            "production.bloomery_concentrate_kg_per_bloom_kg",
            "production.bloomery_charcoal_kg_per_bloom_kg",
            "production.bloomery_limestone_kg_per_bloom_kg",
            "production.bloomery_slag_kg_per_bloom_kg",
            "production.bloomery_exhaust_kg_per_bloom_kg",
            "production.bloomery_temp_c",
            "production.bloomery_smelt_elapsed_hours",
            "production.bloomery_smelt_labor_hours",
        ),
    ),
    ProcessDefinition(
        id="forge_heat_treat_blade", name="Forge and heat-treat shovel blade",
        purpose="Forge a bayonet-shovel blade from bloom iron, harden/temper the edge and finish it.",
        inputs=(
            Flow("bloom_iron", BLOOM_FOR_BLADE, "kg", mass_kg=BLOOM_FOR_BLADE),
            Flow("charcoal", FORGE_CHARCOAL_BLADE, "kg", mass_kg=FORGE_CHARCOAL_BLADE),
        ),
        outputs=(
            Flow("shovel_blade", 1.0, "piece", mass_kg=BLADE_MASS, role="output"),
            Flow("forge_scale", BLADE_FORGE_SCALE, "kg", mass_kg=BLADE_FORGE_SCALE,
                 role="byproduct"),
            Flow("forge_exhaust", FORGE_CHARCOAL_BLADE, "kg",
                 mass_kg=FORGE_CHARCOAL_BLADE, role="byproduct"),
        ),
        equipment=(
            RequirementSlot(
                slot="forge_hearth",
                options=(
                    RequirementOption("forge_hearth", 1.0, "piece", reusable=True,
                                      consumed=False, note="clay-and-stone forge hearth"),
                    RequirementOption("industrial_forge_furnace", 1.0, "piece",
                                      reusable=True, consumed=False,
                                      note="industrial forge furnace built by build_industrial_forge_furnace"),
                ),
                logic="any",
            ),
            RequirementSlot(
                slot="hammer",
                options=(
                    RequirementOption("cobble", 1.5, "kg", reusable=True, consumed=False,
                                      note="stone hammer/anvil kit for early ironworking"),
                    RequirementOption("power_hammer", 1.0, "piece", reusable=True,
                                      consumed=False, note="power hammer built by build_power_hammer"),
                ),
                logic="any",
            ),
        ),
        operations=(
            OperationTemplate(
                seq=1, action="heat", name="Reforge heat the bloom",
                activity="crafting", minutes_per_batch=60.0, kind="step",
                labor_minutes_per_batch=30.0,
                parameters={"target_temperature_c": float(param("production.forge_temp_c")),
                            "fuel_or_power": "charcoal", "method": "reheat_in_forge"},
                verification={"criteria": ["charge_at_forging_temperature"],
                              "method": "colour_and_scale_observation"},
                preconditions=("forge hearth is ready", "charcoal is available"),
            ),
            OperationTemplate(
                seq=2, action="forge_metal", name="Forge blade, socket and stiffening ribs",
                activity="crafting",
                minutes_per_batch=_minutes(float(param("production.forge_blade_elapsed_hours"))),
                kind="transform",
                labor_minutes_per_batch=_minutes(float(param("production.forge_blade_labor_hours"))),
                parameters={"temperature_c": float(param("production.forge_temp_c"))},
                verification={"criteria": ["blade_dimensions_200x280x2mm_within_tolerance",
                                           "socket_fits_handle_cone",
                                           "forge_scale_weighed", "mass_balance_ok"],
                              "method": "measure_and_weigh"},
                preconditions=("bloom iron is hot and malleable", "hammer and anvil/hearth are present"),
            ),
            OperationTemplate(
                seq=3, action="heat", name="Austenitize and quench cutting edge",
                activity="crafting", minutes_per_batch=90.0, kind="step",
                labor_minutes_per_batch=30.0,
                parameters={"target_temperature_c": float(param("production.hardening_temp_c")),
                            "fuel_or_power": "charcoal",
                            "method": "heat_to_850c_and_quench_water"},
                verification={"criteria": ["edge_quenched_hard"],
                              "method": "file_test"},
                preconditions=("blade forged to shape",),
            ),
            OperationTemplate(
                seq=4, action="heat", name="Temper hardened edge",
                activity="crafting", minutes_per_batch=60.0, kind="step",
                labor_minutes_per_batch=20.0,
                parameters={"target_temperature_c": float(param("production.temper_temp_c")),
                            "fuel_or_power": "charcoal", "method": "temper_300c_and_air_cool"},
                verification={"criteria": ["edge_toughness_improved"],
                              "method": "file_and_visual_check"},
                preconditions=("edge is quenched",),
            ),
            OperationTemplate(
                seq=5, action="cut_stock", name="Grind edge and dress socket",
                activity="crafting", minutes_per_batch=60.0, kind="step",
                labor_minutes_per_batch=45.0,
                verification={"criteria": ["edge_sharp", "surface_cleaned"],
                              "method": "visual_and_feel_test"},
                preconditions=("blade is tempered",),
            ),
            OperationTemplate(
                seq=6, action="measure_verify", name="Verify blade dimensions and hardness",
                activity="social", minutes_per_batch=10.0, kind="verify",
                verification={"criteria": ["blade_geometry_ok", "edge_hardness_check_ok",
                                           "mass_balance_ok"],
                              "method": "caliper_and_file_test"},
                preconditions=("finished blade exists",),
            ),
        ),
        constraints={
            "blade_length_m": BLADE_L, "blade_width_m": BLADE_W,
            "blade_thickness_m": BLADE_T, "blade_mass_kg": BLADE_MASS,
            "forging_loss_fraction": BLADE_FORGING_LOSS,
            "forge_temp_c": float(param("production.forge_temp_c")),
            "hardening_temp_c": float(param("production.hardening_temp_c")),
            "temper_temp_c": float(param("production.temper_temp_c")),
            "quench_medium": "water (quench water not separately ledgered yet)",
        },
        applicability="Bootstrap forging of a carbon-steel shovel blade from bloom iron; industrial route is an OR alternative.",
        limits=("Forge scale and charcoal exhaust are recorded as byproducts; gas/air split simplified.",
                "Quench water is not ledgered in this stage; noted explicitly.",
                "Stone hammer/anvil assumed usable for small iron forging; historically early iron was worked with stone/bronze tools."),
        controls=("Blade dimensions and socket fit verified; hardness checked by file; mass balance closed.",
                  "Socket taper matches turned ash handle for rivet assembly."),
        sources=("Blacksmith forging and heat-treatment of plain carbon steel ~1050-1250 C, "
                 "hardening ~800-900 C, tempering 200-600 C (user specification; Metals Handbook).",
                 "app/core/parameters.py production.shovel_blade_* and forge_* values."),
        confidence="low", tech_level=2, verified=True,
        skill={"toolmaking": float(param("production.assembly_min_toolmaking_skill"))},
        physical_parameters=(
            "production.shovel_blade_length_m", "production.shovel_blade_width_m",
            "production.shovel_blade_thickness_m", "production.steel_density_kg_per_m3",
            "production.forging_loss_fraction", "production.forge_charcoal_kg_per_blade",
            "production.forge_blade_elapsed_hours", "production.forge_blade_labor_hours",
            "production.forge_temp_c", "production.hardening_temp_c",
            "production.temper_temp_c",
        ),
    ),
    ProcessDefinition(
        id="forge_rivet", name="Forge steel rivet",
        purpose="Forge a 5x50 mm steel rivet from bloom iron.",
        inputs=(
            Flow("bloom_iron", RIVET_BLOOM, "kg", mass_kg=RIVET_BLOOM),
            Flow("charcoal", RIVET_CHARCOAL, "kg", mass_kg=RIVET_CHARCOAL),
        ),
        outputs=(
            Flow("steel_rivet", 1.0, "piece", mass_kg=RIVET_MASS, role="output"),
            Flow("rivet_scale", RIVET_SCALE, "kg", mass_kg=RIVET_SCALE,
                 role="byproduct"),
            Flow("rivet_exhaust", RIVET_CHARCOAL, "kg", mass_kg=RIVET_CHARCOAL,
                 role="byproduct"),
        ),
        equipment=(
            RequirementSlot(
                slot="forge_hearth",
                options=(
                    RequirementOption("forge_hearth", 1.0, "piece", reusable=True,
                                      consumed=False, note="shared clay forge hearth"),
                    RequirementOption("industrial_forge_furnace", 1.0, "piece",
                                      reusable=True, consumed=False,
                                      note="industrial forge furnace built by build_industrial_forge_furnace"),
                ),
                logic="any",
            ),
            RequirementSlot(
                slot="hammer",
                options=(
                    RequirementOption("cobble", 1.5, "kg", reusable=True, consumed=False,
                                      note="shared hammer/anvil"),
                ),
                logic="any",
            ),
        ),
        operations=(
            OperationTemplate(
                seq=1, action="forge_metal", name="Heat, forge head and trim rivet",
                activity="crafting",
                minutes_per_batch=_minutes(float(param("production.rivet_forge_elapsed_hours"))),
                kind="transform",
                labor_minutes_per_batch=_minutes(float(param("production.rivet_forge_labor_hours"))),
                parameters={"temperature_c": float(param("production.forge_temp_c"))},
                verification={"criteria": ["rivet_diameter_5mm", "rivet_length_50mm",
                                           "mass_balance_ok"],
                              "method": "caliper_and_weigh"},
                preconditions=("forge hearth and hammer are present", "bloom iron and charcoal available"),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Measure rivet",
                activity="social", minutes_per_batch=10.0, kind="verify",
                verification={"criteria": ["rivet_dimensions_ok", "mass_balance_ok"],
                              "method": "caliper_and_weigh"},
                preconditions=("steel rivet exists",),
            ),
        ),
        constraints={
            "rivet_diameter_m": RIVET_D, "rivet_length_m": RIVET_L,
            "rivet_mass_kg": RIVET_MASS,
            "forging_loss_fraction": RIVET_LOSS,
            "forge_temp_c": float(param("production.forge_temp_c")),
        },
        applicability="Bootstrap forging of a steel rivet from bloom iron; shares forge hearth with blade.",
        limits=("Rivet is forged from bloom iron rather than rolled wire (wire drawing not built yet).",),
        controls=("Rivet dimensions and mass checked; mass balance includes scale and charcoal exhaust.",),
        sources=("Rivet geometry and forging practice (user specification).",
                 "app/core/parameters.py production.shovel_rivet_* and forge hours."),
        confidence="low", tech_level=2, verified=True,
        skill={"toolmaking": float(param("production.min_toolmaking_skill"))},
        physical_parameters=(
            "production.shovel_rivet_diameter_m", "production.shovel_rivet_length_m",
            "production.steel_density_kg_per_m3",
            "production.rivet_forging_loss_fraction", "production.rivet_charcoal_kg",
            "production.rivet_forge_elapsed_hours", "production.rivet_forge_labor_hours",
            "production.forge_temp_c",
        ),
    ),
    ProcessDefinition(
        id="assemble_shovel", name="Assemble bayonet shovel",
        purpose="Fit oiled handle into blade socket, set rivet and verify final shovel.",
        inputs=(
            Flow("oiled_shovel_blade", 1.0, "piece", mass_kg=OILED_BLADE_MASS),
            Flow("oiled_ash_handle", OILED_HANDLE_MASS, "kg", mass_kg=OILED_HANDLE_MASS),
            Flow("steel_rivet", 1.0, "piece", mass_kg=RIVET_MASS),
        ),
        outputs=(
            Flow("shovel", 1.0, "piece", mass_kg=SHOVEL_MASS, role="output"),
        ),
        equipment=(RequirementSlot(
            slot="assembly_hammer",
            options=(
                RequirementOption("cobble", 1.5, "kg", reusable=True, consumed=False,
                                  note="hammerstone for riveting/peening"),
                RequirementOption("rivet_hammer", 1.0, "piece", reusable=True,
                                  consumed=False, note="steel riveting hammer built by build_rivet_hammer"),
            ),
            logic="any",
        ),),
        operations=(
            OperationTemplate(
                seq=1, action="assemble_parts", name="Fit handle, insert rivet and peen it over",
                activity="crafting",
                minutes_per_batch=_minutes(float(param("production.assemble_shovel_hours"))),
                kind="transform",
                labor_minutes_per_batch=_minutes(float(param("production.assemble_shovel_hours"))),
                verification={"criteria": ["handle_seated_in_socket",
                                           "rivet_peened_and_locked",
                                           "total_mass_within_1_6_2_0kg",
                                           "mass_balance_ok"],
                              "method": "visual_pull_test_and_weigh"},
                preconditions=("oiled blade, oiled handle and rivet are present",
                               "hammer is available"),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Final shovel inspection",
                activity="social", minutes_per_batch=10.0, kind="verify",
                verification={"criteria": ["no_handle_play", "blade_geometry_ok",
                                           "coating_intact", "total_mass_ok",
                                           "mass_balance_ok"],
                              "method": "pull_test_measure_and_weigh"},
                preconditions=("assembled shovel exists",),
            ),
        ),
        constraints={
            "handle_length_m": HANDLE_L,
            "blade_dimensions_m": [BLADE_L, BLADE_W, BLADE_T],
            "nominal_mass_kg": SHOVEL_MASS,
            "acceptable_mass_range_kg": [1.6, 2.0],
            "socket_fit": "tapered handle cone in formed blade socket",
        },
        applicability="Final assembly of bootstrap or industrial shovel components.",
        limits=("Peening force and fatigue life are pass/fail checks, not a structural FEA model.",),
        controls=("No axial/wobble play in the handle; total mass and dimensions checked.",
                  "Component mass sum equals final shovel mass."),
        sources=("User specification: 200x280 mm blade, ~1.2 m ash handle, 5x50 mm rivet, "
                 "1.6-2.0 kg total mass; assembly sequence (peen rivet, pull test).",
                 "app/core/parameters.py production.shovel_* and assemble_shovel_hours."),
        confidence="medium", tech_level=1, verified=True,
        skill={"toolmaking": float(param("production.assembly_min_toolmaking_skill"))},
        physical_parameters=(
            "production.shovel_blade_length_m", "production.shovel_blade_width_m",
            "production.shovel_blade_thickness_m", "production.shovel_handle_length_m",
            "production.shovel_handle_diameter_m", "production.shovel_rivet_diameter_m",
            "production.shovel_rivet_length_m", "production.assemble_shovel_hours",
        ),
    ),

    # ---- modern industrial route (documented, equipment gaps explicit) ----
    ProcessDefinition(
        id="coke_from_coal", name="Produce metallurgical coke",
        purpose="Carbonize coal in a coke oven to metallurgical coke.",
        inputs=(Flow("coal", COAL_PER_COKE, "kg", mass_kg=COAL_PER_COKE),),
        outputs=(
            Flow("coke", 1.0, "kg", mass_kg=1.0, role="output"),
            Flow("coke_oven_gas", COKE_OVEN_GAS, "kg", mass_kg=COKE_OVEN_GAS,
                 role="byproduct"),
            Flow("coal_tar", COAL_TAR, "kg", mass_kg=COAL_TAR,
                 role="byproduct"),
            Flow("coke_breeze", COKE_BREEZE, "kg", mass_kg=COKE_BREEZE,
                 role="byproduct"),
        ),
        equipment=(RequirementSlot(
            slot="coke_oven",
            options=(
                RequirementOption("industrial_coke_oven", 1.0, "piece",
                                  reusable=True, consumed=False,
                                  note="industrial coke oven battery built by build_industrial_coke_oven"),
            ),
            logic="any",
        ),),
        operations=(
            OperationTemplate(
                seq=1, action="carbonize", name="Carbonize coal without air in coke oven",
                activity="crafting",
                minutes_per_batch=_minutes(float(param("production.coke_oven_elapsed_hours"))),
                kind="transform",
                labor_minutes_per_batch=_minutes(float(param("production.coke_oven_labor_hours"))),
                parameters={"temperature_range_c": "950-1100"},
                verification={"criteria": ["coke_weighed", "byproducts_recorded",
                                           "mass_balance_ok"],
                              "method": "weigh_and_quality_check"},
                preconditions=("coke oven is operational", "coal is charged"),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Verify coke batch",
                activity="social", minutes_per_batch=10.0, kind="verify",
                verification={"criteria": ["coke_mass_recorded", "mass_balance_ok"],
                              "method": "weigh_and_inspect"},
                preconditions=("coke exists",),
            ),
        ),
        constraints={"temperature_range_c": "950-1100", "coke_yield_fraction": COKE_YIELD,
                     "coking_cycle_hours": float(param("production.coke_oven_elapsed_hours")),
                     "coke_oven_gas_kg": COKE_OVEN_GAS, "coal_tar_kg": COAL_TAR,
                     "coke_breeze_kg": COKE_BREEZE},
        applicability="Industrial by-product coke oven route (BF-BOF steelmaking).",
        limits=("Coke-oven gas is a lumped fuel-gas mass (CO/H2/CH4 mixture LHV not "
                "yet split); coal tar and coke breeze close the coal mass balance; "
                "fractions are low-confidence estimates.",),
        controls=("Coke + coke_oven_gas + coal_tar + coke_breeze = coal input; "
                  "coke quality check.",),
        sources=("worldsteel cokemaking data: coke yield ~65-75%, by-product gas/tar "
                 "fractions; user specification.",
                 "app/core/parameters.py production.coking_yield_fraction, "
                 "coke_oven_gas_kg_per_coke_kg, coal_tar_kg_per_coke_kg."),
        confidence="low", tech_level=4, verified=True,
        skill={"toolmaking": float(param("production.min_toolmaking_skill"))},
        physical_parameters=("production.coking_yield_fraction",
                             "production.coke_oven_gas_kg_per_coke_kg",
                             "production.coal_tar_kg_per_coke_kg",
                             "production.coke_oven_elapsed_hours",
                             "production.coke_oven_labor_hours"),
    ),
    ProcessDefinition(
        id="calcine_lime", name="Calcine limestone to quicklime",
        purpose="Thermally decompose CaCO3 to CaO flux for BOF steelmaking.",
        inputs=(Flow("crushed_limestone", 1.0, "kg", mass_kg=1.0),),
        outputs=(
            Flow("quicklime", LIME_YIELD, "kg", mass_kg=LIME_YIELD, role="output"),
            Flow("carbon_dioxide", round(1.0 - LIME_YIELD, 6), "kg",
                 mass_kg=round(1.0 - LIME_YIELD, 6), role="byproduct"),
        ),
        equipment=(RequirementSlot(
            slot="lime_kiln",
            options=(
                RequirementOption("industrial_lime_kiln", 1.0, "piece",
                                  reusable=True, consumed=False,
                                  note="lime kiln built by build_industrial_lime_kiln"),
            ),
            logic="any",
        ),),
        operations=(
            OperationTemplate(
                seq=1, action="calcine", name="Calcining limestone to quicklime",
                activity="crafting",
                minutes_per_batch=_minutes(float(param("production.calcination_elapsed_hours"))),
                kind="transform",
                labor_minutes_per_batch=_minutes(float(param("production.calcination_labor_hours"))),
                parameters={"temperature_c": float(param("production.calcination_temp_c")),
                            "kiln_ref": "lime_kiln"},
                verification={"criteria": ["quicklime_and_co2_weighed",
                                           "stoichiometric_mass_balance_ok"],
                              "method": "weigh_and_chemical_check"},
                preconditions=("lime kiln is available", "crushed limestone is charged"),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Verify lime conversion",
                activity="social", minutes_per_batch=10.0, kind="verify",
                verification={"criteria": ["mass_balance_ok", "lime_quality_ok"],
                              "method": "weigh_and_test"},
                preconditions=("quicklime exists",),
            ),
        ),
        constraints={"temperature_c": float(param("production.calcination_temp_c")),
                     "stoichiometry": "CaCO3 -> CaO + CO2",
                     "lime_yield_fraction": LIME_YIELD},
        applicability="Industrial lime kiln; stoichiometric decomposition of pure limestone.",
        limits=("Assumes pure CaCO3; real limestone has minor impurities.",
                "Lime kiln is a community-workshop prototype built via build_industrial_lime_kiln."),
        controls=("Stoichiometric yield 56% lime + 44% CO2 mass balance.",
                  "Quicklime quality checked."),
        sources=("CRC Handbook stoichiometry CaCO3 (100.09) -> CaO (56.08) + CO2 (44.01); "
                 "lime-kiln temperature ~900 C.",
                 "app/core/parameters.py production.calcination_* values."),
        confidence="medium", tech_level=4, verified=True,
        skill={"toolmaking": float(param("production.min_toolmaking_skill"))},
        physical_parameters=("production.calcination_lime_yield",
                             "production.calcination_temp_c",
                             "production.calcination_elapsed_hours",
                             "production.calcination_labor_hours"),
    ),
    ProcessDefinition(
        id="smelt_blast_furnace", name="Smelt pig iron in blast furnace",
        purpose="Reduce iron concentrate with coke and limestone flux in a blast furnace.",
        inputs=(
            Flow("iron_concentrate", BF_ORE, "kg", mass_kg=BF_ORE),
            Flow("coke", BF_COKE, "kg", mass_kg=BF_COKE),
            Flow("crushed_limestone", BF_LIME, "kg", mass_kg=BF_LIME),
        ),
        outputs=(
            Flow("pig_iron", 1.0, "kg", mass_kg=1.0, role="output"),
            Flow("blast_furnace_slag", BF_SLAG, "kg", mass_kg=BF_SLAG,
                 role="byproduct"),
            Flow("blast_furnace_gas", BF_GAS, "kg", mass_kg=BF_GAS, role="byproduct"),
        ),
        equipment=(
            RequirementSlot(
                slot="blast_furnace",
                options=(
                    RequirementOption("blast_furnace", 1.0, "piece",
                                      reusable=True, consumed=False,
                                      note="industrial blast furnace + hot blast stoves built by build_blast_furnace"),
                ),
                logic="any",
            ),
        ),
        operations=(
            OperationTemplate(
                seq=1, action="smelt", name="Charge, hot-blast and tap the blast furnace",
                activity="crafting",
                minutes_per_batch=_minutes(float(param("production.blast_furnace_elapsed_hours"))),
                kind="transform",
                labor_minutes_per_batch=_minutes(float(param("production.blast_furnace_labor_hours"))),
                parameters={"temperature_c": float(param("production.blast_furnace_temp_c")),
                            "furnace_ref": "blast_furnace"},
                verification={"criteria": ["pig_iron_tapped", "slag_and_gas_recorded",
                                           "mass_balance_ok"],
                              "method": "weigh_and_analyse"},
                preconditions=("blast furnace and stoves are operational",
                               "coke, concentrate and flux are charged"),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Verify pig iron batch",
                activity="social", minutes_per_batch=10.0, kind="verify",
                verification={"criteria": ["pig_iron_mass_recorded", "mass_balance_ok"],
                              "method": "weigh_and_sample"},
                preconditions=("pig iron exists",),
            ),
        ),
        constraints={
            "temperature_c": float(param("production.blast_furnace_temp_c")),
            "ore_per_pig_iron_kg": BF_ORE, "coke_per_pig_iron_kg": BF_COKE,
            "limestone_per_pig_iron_kg": BF_LIME,
            "slag_per_pig_iron_kg": BF_SLAG,
            "gas_per_pig_iron_kg": BF_GAS,
        },
        applicability="Industrial BF-BOF steelmaking route; requires coke and a blast furnace.",
        limits=("Blast air/O2 and gas composition are simplified; gas mass closes the process boundary.",
                "Blast furnace is a community-workshop prototype built via build_blast_furnace; "
                "hot-blast stoves are folded into furnace construction mass."),
        controls=("Charge/product mass balance; pig iron and slag weighed/sampled.",
                  "Blast furnace must be present as produced equipment."),
        sources=("worldsteel statistics via user specification: ~1370 kg ore + 780 kg coke "
                 "per 1000 kg pig iron; slag ~350 kg/t; flux ~200 kg/t estimates.",
                 "app/core/parameters.py production.blast_furnace_* values."),
        confidence="low", tech_level=4, verified=True,
        skill={"toolmaking": float(param("production.assembly_min_toolmaking_skill"))},
        physical_parameters=(
            "production.blast_furnace_ore_kg_per_pig_kg",
            "production.blast_furnace_coke_kg_per_pig_kg",
            "production.blast_furnace_limestone_kg_per_pig_kg",
            "production.blast_furnace_slag_kg_per_pig_kg",
            "production.blast_furnace_gas_kg_per_pig_kg",
            "production.blast_furnace_temp_c",
            "production.blast_furnace_elapsed_hours",
            "production.blast_furnace_labor_hours",
        ),
    ),
    ProcessDefinition(
        id="refine_bof", name="Refine pig iron in BOF",
        purpose="Decarbonize pig iron with oxygen in a basic oxygen furnace to crude steel.",
        inputs=(
            Flow("pig_iron", BOF_PIG, "kg", mass_kg=BOF_PIG),
            Flow("oxygen", BOF_O2, "kg", mass_kg=BOF_O2),
            Flow("quicklime", BOF_LIME, "kg", mass_kg=BOF_LIME),
        ),
        outputs=(
            Flow("crude_steel", BOF_STEEL, "kg", mass_kg=BOF_STEEL, role="output"),
            Flow("bof_slag", BOF_SLAG, "kg", mass_kg=BOF_SLAG, role="byproduct"),
            Flow("bof_offgas_co", BOF_OFFGAS_CO, "kg", mass_kg=BOF_OFFGAS_CO,
                 role="byproduct"),
            Flow("bof_offgas_co2", BOF_OFFGAS_CO2, "kg", mass_kg=BOF_OFFGAS_CO2,
                 role="byproduct"),
        ),
        equipment=(RequirementSlot(
            slot="bof_converter",
            options=(
                RequirementOption("bof_converter", 1.0, "piece", reusable=True,
                                  consumed=False,
                                  note="basic oxygen furnace + oxygen lance built by build_bof_converter"),
            ),
            logic="any",
        ),),
        operations=(
            OperationTemplate(
                seq=1, action="smelt", name="Blow oxygen through pig iron in BOF",
                activity="crafting",
                minutes_per_batch=_minutes(float(param("production.bof_elapsed_hours"))),
                kind="transform",
                labor_minutes_per_batch=_minutes(float(param("production.bof_labor_hours"))),
                parameters={"temperature_c": float(param("production.bof_temp_c")),
                            "furnace_ref": "bof_converter"},
                verification={"criteria": ["crude_steel_tapped", "bof_slag_recorded",
                                           "mass_balance_ok"],
                              "method": "weigh_and_sample"},
                preconditions=("BOF converter is operational", "pig iron, oxygen and lime are charged"),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Verify steel heat",
                activity="social", minutes_per_batch=10.0, kind="verify",
                verification={"criteria": ["steel_mass_recorded", "mass_balance_ok"],
                              "method": "weigh_and_analyse"},
                preconditions=("crude steel exists",),
            ),
        ),
        constraints={
            "temperature_c": float(param("production.bof_temp_c")),
            "pig_iron_per_steel_batch": BOF_PIG, "oxygen_kg": BOF_O2,
            "lime_kg": BOF_LIME, "steel_output_kg": BOF_STEEL,
            "slag_kg": BOF_SLAG,
            "offgas_co_kg": BOF_OFFGAS_CO, "offgas_co2_kg": BOF_OFFGAS_CO2,
            "offgas_total_kg": round(BOF_OFFGAS_CO + BOF_OFFGAS_CO2, 6),
        },
        applicability="Industrial BF-BOF route; oxygen supply comes from the air-separation plant.",
        limits=("No scrap coolant stream is modelled: pig iron is the complete metallic charge "
                "at 0.90 kg per 1.0 kg charge; slag (0.06 kg) and off-gas CO/CO2 (0.09 kg) "
                "are explicit outputs of the 0.85 kg crude-steel yield.",
                "Off-gas CO/CO2 split is a low-confidence simplification of BOF decarburization; "
                "sensible heat and N2/Ar traces are not in the gas mass.",
                "Oxygen comes from separate_air through a built industrial_oxygen_plant; BOF converter "
                "is a community-workshop prototype built via build_bof_converter."),
        controls=("Charge/output mass balance (1.0 kg input = steel + slag + CO + CO2); "
                  "steel sampled for carbon content.",
                  "BOF converter must be produced equipment."),
        sources=("Basic oxygen steelmaking practice (oxygen ~50-60 m3/t steel; lime ~20 kg/t, "
                 "BOF slag ~60 kg/t, off-gas CO/CO2); worldsteel data (simulation-scale estimates).",
                 "app/core/parameters.py production.bof_* values and thermo.pig_iron_carbon_fraction / crude_steel_carbon_fraction."),
        confidence="low", tech_level=4, verified=True,
        skill={"toolmaking": float(param("production.assembly_min_toolmaking_skill"))},
        physical_parameters=(
            "production.bof_pig_iron_kg_per_steel_kg",
            "production.bof_oxygen_kg_per_steel_kg",
            "production.bof_lime_kg_per_steel_kg",
            "production.bof_steel_kg_per_batch",
            "production.bof_slag_kg_per_batch",
            "production.bof_offgas_co_kg_per_batch",
            "production.bof_offgas_co2_kg_per_batch",
            "production.bof_temp_c", "production.bof_elapsed_hours",
            "production.bof_labor_hours",
            "thermo.pig_iron_carbon_fraction",
            "thermo.crude_steel_carbon_fraction",
        ),
    ),
    ProcessDefinition(
        id="cast_roll_steel_sheet", name="Cast and hot-roll steel sheet",
        purpose="Continuously cast crude steel and hot-roll ~2 mm sheet.",
        inputs=(Flow("crude_steel", ROLL_CRUDE_INPUT, "kg",
                     mass_kg=ROLL_CRUDE_INPUT),),
        outputs=(
            Flow("steel_sheet", 1.0, "kg", mass_kg=1.0, role="output"),
            Flow("rolling_scrap", ROLL_SCRAP, "kg", mass_kg=ROLL_SCRAP,
                 role="byproduct"),
        ),
        equipment=(RequirementSlot(
            slot="caster_rolling_mill",
            options=(
                RequirementOption("caster_rolling_mill", 1.0, "piece",
                                  reusable=True, consumed=False,
                                  note="continuous caster + hot rolling mill built by build_caster_rolling_mill"),
            ),
            logic="any",
        ),),
        operations=(
            OperationTemplate(
                seq=1, action="cast_roll", name="Cast slab, reheat and hot-roll sheet",
                activity="crafting",
                minutes_per_batch=_minutes(float(param("production.cast_roll_elapsed_hours"))),
                kind="transform",
                labor_minutes_per_batch=_minutes(float(param("production.cast_roll_labor_hours"))),
                parameters={"mill_ref": "continuous_caster_and_hot_strip_mill",
                            "temperature_c": 1150.0},
                verification={"criteria": ["sheet_thickness_~2mm", "scrap_weighed",
                                           "mass_balance_ok"],
                              "method": "micrometer_and_weigh"},
                preconditions=("caster/rolling mill is operational", "crude steel is tapped"),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Verify sheet thickness and mass",
                activity="social", minutes_per_batch=10.0, kind="verify",
                verification={"criteria": ["sheet_mass_recorded", "mass_balance_ok"],
                              "method": "measure_and_weigh"},
                preconditions=("steel sheet exists",),
            ),
        ),
        constraints={"thickness_mm": 2.0, "hot_working_temp_c": 1150.0,
                     "rolling_yield_fraction": ROLL_YIELD,
                     "slab_reheat_temp_c": 1100.0},
        applicability="Industrial continuous casting + hot strip rolling route.",
        limits=("Scale/crop loss is combined into rolling_scrap (12%); cold rolling/skin pass not modelled.",
                "Caster/rolling mill is a community-workshop prototype built via build_caster_rolling_mill."),
        controls=("Sheet thickness, mass and scrap balance verified.",),
        sources=("Hot-rolling yield ~85-92%; continuous casting and hot strip mill practice "
                 "(steelmaking references; user specification).",
                 "app/core/parameters.py production.rolling_yield_fraction and cast_roll times."),
        confidence="low", tech_level=4, verified=True,
        skill={"toolmaking": float(param("production.assembly_min_toolmaking_skill"))},
        physical_parameters=("production.rolling_yield_fraction",
                             "production.cast_roll_elapsed_hours",
                             "production.cast_roll_labor_hours"),
    ),
    ProcessDefinition(
        id="cut_form_blade_industrial", name="Industrial blade blanking, pressing and heat treatment",
        purpose="Cut, press/form and heat-treat a shovel blade from 2 mm steel sheet.",
        inputs=(Flow("steel_sheet", INDUSTRIAL_BLADE_SHEET, "kg",
                     mass_kg=INDUSTRIAL_BLADE_SHEET),),
        outputs=(
            Flow("shovel_blade", 1.0, "piece", mass_kg=BLADE_MASS, role="output"),
            Flow("sheet_offcut", INDUSTRIAL_BLADE_OFFCUT, "kg",
                 mass_kg=INDUSTRIAL_BLADE_OFFCUT, role="byproduct"),
        ),
        equipment=(
            RequirementSlot(
                slot="press_shear",
                options=(
                    RequirementOption("press_shear", 1.0, "piece", reusable=True,
                                      consumed=False,
                                      note="blanking press/shear + forming die built by build_press_shear"),
                ),
                logic="any",
            ),
            RequirementSlot(
                slot="heat_treatment_furnace",
                options=(
                    RequirementOption("heat_treatment_furnace", 1.0, "piece",
                                      reusable=True, consumed=False,
                                      note="hardening/tempering furnace built by build_heat_treatment_furnace"),
                ),
                logic="any",
            ),
        ),
        operations=(
            OperationTemplate(
                seq=1, action="cut_stock", name="Blank, press-form socket/ribs and trim",
                activity="crafting",
                minutes_per_batch=_minutes(float(param("production.industrial_blade_elapsed_hours"))),
                kind="transform",
                labor_minutes_per_batch=_minutes(float(param("production.industrial_blade_labor_hours"))),
                verification={"criteria": ["blade_dimensions_ok", "sheet_offcut_weighed",
                                           "mass_balance_ok"],
                              "method": "gauge_and_weigh"},
                preconditions=("press/shear and die are operational", "steel sheet is available"),
            ),
            OperationTemplate(
                seq=2, action="heat", name="Austenitize, quench and temper the edge",
                activity="crafting", minutes_per_batch=120.0, kind="step",
                labor_minutes_per_batch=20.0,
                parameters={"target_temperature_c": float(param("production.hardening_temp_c")),
                            "fuel_or_power": "furnace",
                            "method": "quench_and_temper_in_furnace"},
                verification={"criteria": ["edge_hardened_and_tempered"],
                              "method": "hardness_test"},
                preconditions=("blade is formed",),
            ),
            OperationTemplate(
                seq=3, action="measure_verify", name="Verify industrial blade",
                activity="social", minutes_per_batch=10.0, kind="verify",
                verification={"criteria": ["geometry_ok", "hardness_ok", "mass_balance_ok"],
                              "method": "gauge_and_hardness_test"},
                preconditions=("finished blade exists",),
            ),
        ),
        constraints={"blade_length_m": BLADE_L, "blade_width_m": BLADE_W,
                     "blade_thickness_m": BLADE_T, "blade_mass_kg": BLADE_MASS,
                     "sheet_cutting_waste_fraction": CUT_WASTE_FRAC,
                     "hardening_temp_c": float(param("production.hardening_temp_c")),
                     "temper_temp_c": float(param("production.temper_temp_c"))},
        applicability="Industrial press/heat-treatment route; modern alternative to hand forging.",
        limits=("Industrial press and heat-treatment furnace are community-workshop prototypes "
                "built via build_press_shear and build_heat_treatment_furnace.",),
        controls=("Blade geometry, hardness and mass balance checked.",),
        sources=("User specification: 200x280x2 mm blade, ~1200 C quench / 300-600 C temper; "
                 "industrial blanking/pressing practice.",
                 "app/core/parameters.py production.shovel_blade_*, hardening/temper temps."),
        confidence="low", tech_level=5, verified=True,
        skill={"toolmaking": float(param("production.assembly_min_toolmaking_skill"))},
        physical_parameters=(
            "production.shovel_blade_length_m", "production.shovel_blade_width_m",
            "production.shovel_blade_thickness_m", "production.steel_density_kg_per_m3",
            "production.blade_sheet_cutting_waste_fraction",
            "production.hardening_temp_c", "production.temper_temp_c",
            "production.industrial_blade_elapsed_hours",
            "production.industrial_blade_labor_hours",
        ),
    ),
)
