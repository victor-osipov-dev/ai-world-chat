"""Heavy-industry equipment construction chains and oxygen production.

These Stage 24 processes close the industrial machinery gaps of the BF-BOF
steel route:
- atmospheric air is extracted from a real local air source (`extract_air`);
- a built `industrial_oxygen_plant` separates air into oxygen, nitrogen, argon
  and charcoal-generator exhaust (`separate_air`) with explicit mass balance;
- every reusable industrial machine used by the BF-BOF / rolling / press /
  finishing processes is produced by its own construction process from clay,
  cobble and bloom (wrought) iron through the ledger.

All machines are community-workshop prototypes scaled down from full industrial
plants; every material mass and labour/elapsed time is registered in
`app/core/parameters.py` with a low-confidence source and explicit limits.
No factory or tool is ever created for free.
"""
from __future__ import annotations

from app.core.parameters import (
    INDUSTRIAL_EQUIPMENT_SPECS, get as param,
)
from app.core.process_registry import (
    Flow, OperationTemplate, ProcessDefinition, RequirementOption,
    RequirementSlot,
)


def _minutes(hours: float) -> float:
    return round(float(hours) * 60.0, 3)


AIR_BATCH_KG = 10.0
O2_FRAC = float(param("production.air_oxygen_mass_fraction"))
N2_FRAC = float(param("production.air_nitrogen_mass_fraction"))
AR_FRAC = float(param("production.air_argon_mass_fraction"))
CHAR_PER_AIR = float(param("production.air_separation_charcoal_kg_per_kg_air"))
AIR_CHARCOAL = round(AIR_BATCH_KG * CHAR_PER_AIR, 6)
AIR_O2 = round(AIR_BATCH_KG * O2_FRAC, 6)
AIR_N2 = round(AIR_BATCH_KG * N2_FRAC, 6)
AIR_AR = round(AIR_BATCH_KG * AR_FRAC, 6)
AIR_EXHAUST = round(AIR_CHARCOAL, 6)


def _extract_air_process() -> ProcessDefinition:
    rate = float(param("production.collect_air_kg_per_hour"))
    minutes = round(60.0 / rate, 6)
    return ProcessDefinition(
        id="extract_air", name="Extract atmospheric air",
        purpose="Draw atmospheric air at the community site as the feedstock for oxygen separation.",
        outputs=(Flow("air", 1.0, "kg", mass_kg=1.0, role="output"),),
        source_deposit={"resource": "air", "unit": "kg", "mass_kg_per_unit": 1.0},
        operations=(
            OperationTemplate(
                seq=1, action="extract_from_deposit", name="Draw air through intake",
                activity="foraging", minutes_per_batch=minutes, kind="extract",
                verification={"criteria": ["air_mass_recorded",
                                           "deposit_balance_decreases"],
                              "method": "flow_meter_and_ledger_receipt"},
                preconditions=("air intake and local atmosphere are accessible",),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Verify air intake",
                activity="social", minutes_per_batch=10.0, kind="verify",
                verification={"criteria": ["air_mass_recorded",
                                           "intake_conditions_recorded"],
                              "method": "flow_meter_and_weather_check"},
                preconditions=("intake transaction exists",),
            ),
        ),
        constraints={"intake_rate_kg_per_hour": rate,
                     "temperature_c": "ambient",
                     "composition": "dry_air_mass_fractions_registered"},
        applicability="Real local atmosphere at Omo Kibish; intake for an oxygen plant.",
        limits=("Air is drawn from a local atmospheric stock account; only the "
                "small extracted fraction is tracked, not global atmospheric mixing.",
                "Intake rate is a simulation-scale estimate for a small compressor/fan."),
        controls=("Ledger receipt and deposit balance decrease.",
                  "Intake mass and local conditions recorded."),
        sources=("Standard dry air composition (NASA Earth Fact Sheet / US Standard Atmosphere).",
                 "app/core/parameters.py production.collect_air_kg_per_hour (estimate)."),
        confidence="low", tech_level=0, verified=True,
        skill={}, physical_parameters=("production.collect_air_kg_per_hour",),
    )


def _air_separation_process() -> ProcessDefinition:
    elapsed_h = float(param("production.air_separation_elapsed_hours"))
    labor_h = float(param("production.air_separation_labor_hours"))
    temp_c = float(param("production.air_separation_temp_c"))
    return ProcessDefinition(
        id="separate_air", name="Separate air into industrial gases",
        purpose="Compress and separate air into oxygen, nitrogen and argon using a built oxygen plant.",
        inputs=(
            Flow("air", AIR_BATCH_KG, "kg", mass_kg=AIR_BATCH_KG),
            Flow("charcoal", AIR_CHARCOAL, "kg", mass_kg=AIR_CHARCOAL),
        ),
        outputs=(
            Flow("oxygen", AIR_O2, "kg", mass_kg=AIR_O2, role="output"),
            Flow("nitrogen", AIR_N2, "kg", mass_kg=AIR_N2, role="byproduct"),
            Flow("argon", AIR_AR, "kg", mass_kg=AIR_AR, role="byproduct"),
            Flow("air_separation_exhaust", AIR_EXHAUST, "kg",
                 mass_kg=AIR_EXHAUST, role="byproduct"),
        ),
        equipment=(RequirementSlot(
            slot="oxygen_plant",
            options=(
                RequirementOption(
                    "industrial_oxygen_plant", 1.0, "piece",
                    reusable=True, consumed=False,
                    note="built air-separation oxygen plant with compressor and vessels",
                ),
            ),
            logic="any",
        ),),
        operations=(
            OperationTemplate(
                seq=1, action="separate_air", name="Compress and separate air",
                activity="crafting",
                minutes_per_batch=_minutes(elapsed_h),
                labor_minutes_per_batch=_minutes(labor_h),
                kind="transform",
                parameters={"method": "cryogenic_distillation_or_psa",
                            "temperature_c": temp_c},
                verification={"criteria": ["oxygen_nitrogen_argon_masses_recorded",
                                           "mass_balance_ok"],
                              "method": "gas_flow_meter_and_weigh"},
                preconditions=("oxygen plant is built and operational",
                               "air and charcoal fuel are charged"),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Verify separated gas batch",
                activity="social", minutes_per_batch=10.0, kind="verify",
                verification={"criteria": ["oxygen_mass_recorded",
                                           "byproduct_gases_recorded",
                                           "mass_balance_ok"],
                              "method": "gas_analysis_and_weigh"},
                preconditions=("separated gases and exhaust exist",),
            ),
        ),
        constraints={
            "air_batch_kg": AIR_BATCH_KG,
            "oxygen_mass_fraction": O2_FRAC,
            "nitrogen_mass_fraction": N2_FRAC,
            "argon_mass_fraction": AR_FRAC,
            "charcoal_kg_per_kg_air": CHAR_PER_AIR,
            "temperature_c": temp_c,
            "method": "cryogenic_distillation_or_psa",
        },
        applicability="Industrial oxygen production for BOF steelmaking from a built air-separation plant.",
        limits=("Prototype community-workshop scale; dry air composition is simplified to O2/N2/Ar, trace CO2/Ne neglected (0.04%).",
                "Charcoal fuel/generator energy and exhaust mass are lumped into one exhaust flow; low-confidence estimate, not a detailed cryogenic plant model."),
        controls=("Gas product and exhaust masses close exactly against air + charcoal input.",
                  "Oxygen flow/mass recorded before BOF charging."),
        sources=("NASA Earth Fact Sheet / US Standard Atmosphere dry-air composition: ~23.2% O2, 75.5% N2, 1.3% Ar by mass.",
                 "Cryogenic/PSA air separation energy ~0.4-0.6 kWh/kg O2 converted to a charcoal-fuel estimate.",
                 "app/core/parameters.py production.air_* values."),
        confidence="low", tech_level=4, verified=True,
        skill={"toolmaking": float(param("production.min_toolmaking_skill"))},
        physical_parameters=("production.air_oxygen_mass_fraction",
                             "production.air_nitrogen_mass_fraction",
                             "production.air_argon_mass_fraction",
                             "production.air_separation_charcoal_kg_per_kg_air",
                             "production.air_separation_elapsed_hours",
                             "production.air_separation_labor_hours",
                             "production.air_separation_temp_c"),
    )


def _equipment_build_process(resource: str, spec: dict) -> ProcessDefinition:
    clay = float(param(f"production.{resource}_clay_kg"))
    cobble = float(param(f"production.{resource}_cobble_kg"))
    iron = float(param(f"production.{resource}_bloom_iron_kg"))
    elapsed_h = float(param(f"production.{resource}_build_elapsed_hours"))
    labor_h = float(param(f"production.{resource}_build_labor_hours"))
    total_mass = round(clay + cobble + iron, 6)
    action = spec.get("action", "assemble_parts")
    params = (
        {"site_ref": "community workshop / machine foundation"}
        if action == "build_structure"
        else {"fastening": "wrought-iron bolts/straps and fitted joints"}
    )
    skill_key = (
        "production.min_toolmaking_skill"
        if action == "build_structure"
        else "production.assembly_min_toolmaking_skill"
    )
    pid = spec["process_id"]
    return ProcessDefinition(
        id=pid, name=spec["name"], purpose=spec["purpose"],
        inputs=(
            Flow("clay", clay, "kg", mass_kg=clay),
            Flow("cobble", cobble, "kg", mass_kg=cobble),
            Flow("bloom_iron", iron, "kg", mass_kg=iron),
        ),
        outputs=(Flow(resource, 1.0, "piece", mass_kg=total_mass, role="output"),),
        equipment=(),
        operations=(
            OperationTemplate(
                seq=1, action=action, name=spec["name"], activity="crafting",
                minutes_per_batch=_minutes(elapsed_h),
                labor_minutes_per_batch=_minutes(labor_h),
                kind="transform", parameters=params,
                verification={"criteria": [f"{resource}_geometry_ok",
                                           "all_parts_fitted",
                                           "mass_balance_ok"],
                              "method": "inspection_measure_and_weigh"},
                preconditions=("clay, cobble and bloom iron are delivered to the workshop",
                               "site/foundation is prepared",
                               "builder has toolmaking competence"),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name=f"Verify built {resource}",
                activity="social", minutes_per_batch=10.0, kind="verify",
                verification={"criteria": [f"{resource}_assembled",
                                           "functional_checks_passed",
                                           "mass_balance_ok"],
                              "method": "inspection_functional_test_and_weigh"},
                preconditions=(f"{resource} structure exists",),
            ),
        ),
        constraints={
            "clay_kg": clay, "cobble_kg": cobble, "bloom_iron_kg": iron,
            "total_mass_kg": total_mass,
            "elapsed_hours": elapsed_h, "labor_hours": labor_h,
            "construction_method": action,
            "workshop_scale": "community_workshop_prototype",
        },
        applicability=spec["applicability"] if "applicability" in spec else (
            "Community-workshop prototype built from real ledger materials; "
            "serves as reusable equipment for industrial production."
        ),
        limits=(spec["limits"],
                "Material masses/elapsed/labour times are low-confidence "
                "simulation-scale estimates, not full-scale plant engineering."),
        controls=(f"Geometry, fit and functional checks for {resource}.",
                  "Material mass balance of clay+cobble+bloom_iron equals built equipment mass."),
        sources=(spec["source"],
                 f"app/core/parameters.py production.{resource}_*_kg / build_* values."),
        confidence="low", tech_level=int(spec.get("tech_level", 4)), verified=True,
        skill={"toolmaking": float(param(skill_key))},
        physical_parameters=(
            f"production.{resource}_clay_kg",
            f"production.{resource}_cobble_kg",
            f"production.{resource}_bloom_iron_kg",
            f"production.{resource}_build_elapsed_hours",
            f"production.{resource}_build_labor_hours",
        ),
    )


def _steel_saw_process() -> ProcessDefinition:
    sheet = float(param("production.steel_saw_sheet_kg"))
    elapsed_h = float(param("production.steel_saw_forge_elapsed_hours"))
    labor_h = float(param("production.steel_saw_forge_labor_hours"))
    temp_c = float(param("production.forge_temp_c"))
    return ProcessDefinition(
        id="forge_steel_saw", name="Forge steel saw",
        purpose="Forge a workshop steel saw from 2 mm steel sheet stock for cutting ash timber.",
        inputs=(Flow("steel_sheet", sheet, "kg", mass_kg=sheet),),
        outputs=(Flow("steel_saw", 1.0, "piece", mass_kg=sheet, role="output"),),
        equipment=(RequirementSlot(
            slot="forge_furnace",
            options=(
                RequirementOption(
                    "industrial_forge_furnace", 1.0, "piece",
                    reusable=True, consumed=False,
                    note="industrial forge furnace built from clay, cobble and bloom iron",
                ),
            ),
            logic="any",
        ),),
        operations=(
            OperationTemplate(
                seq=1, action="forge_metal", name="Forge and finish steel saw",
                activity="crafting", minutes_per_batch=_minutes(elapsed_h),
                labor_minutes_per_batch=_minutes(labor_h), kind="transform",
                parameters={"temperature_c": temp_c},
                verification={"criteria": ["saw_geometry_ok", "tooth_edge_checked",
                                           "mass_balance_ok"],
                              "method": "measure_and_functional_test"},
                preconditions=("steel sheet stock is delivered",
                               "industrial forge furnace is operational"),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Verify steel saw",
                activity="social", minutes_per_batch=10.0, kind="verify",
                verification={"criteria": ["steel_saw_finished", "mass_balance_ok"],
                              "method": "visual_and_functional_check"},
                preconditions=("steel saw exists",),
            ),
        ),
        constraints={"sheet_thickness_mm": 2.0, "steel_sheet_kg": sheet,
                     "forge_temperature_c": temp_c,
                     "finished_mass_kg": sheet},
        applicability="Industrial workshop steel saw for ash handle blank cutting; alternative to bootstrap stone axe.",
        limits=("Hand-forged saw simplified to one steel-sheet input; tooth hardening "
                "and handle fitting are folded into the forging operation.",
                "Material/labour values are low-confidence simulation-scale estimates."),
        controls=("Saw mass equals steel-sheet input; cutting edge checked.",
                  "Mass balance of steel sheet to saw recorded."),
        sources=("Blacksmith saw-forging practice from steel sheet/blade stock; "
                 "app/core/parameters.py production.steel_saw_* and forge_temp_c values."),
        confidence="low", tech_level=4, verified=True,
        skill={"toolmaking": float(param("production.assembly_min_toolmaking_skill"))},
        physical_parameters=("production.steel_saw_sheet_kg",
                             "production.steel_saw_forge_elapsed_hours",
                             "production.steel_saw_forge_labor_hours",
                             "production.forge_temp_c"),
    )


HEAVY_PROCESSES: tuple[ProcessDefinition, ...] = (
    _extract_air_process(),
    _air_separation_process(),
    _steel_saw_process(),
    *[
        _equipment_build_process(resource, spec)
        for resource, spec in INDUSTRIAL_EQUIPMENT_SPECS.items()
    ],
)
