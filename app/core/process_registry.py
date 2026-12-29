"""Scientific registry of production processes.

Each process is a documented, physically bounded transformation with inputs,
outputs (including byproducts), equipment, constraints, limits, quality
controls, real-world sources and an explicit confidence level. Process
definitions never contain hidden magic numbers: every magnitude comes from
`app/core/parameters.py` and mass balances are checked when the registry is
validated.

A process marked ``verified=False`` is only a hypothesis: it can be described
or proposed by agents, but the planner will not select it for executable plans
until it has passed validation/experimentation.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Iterable

from app.core.atomic_actions import ACTIONS, get_action
from app.core.parameters import get as param

CONFIDENCE_LEVELS = ("high", "medium", "low")


@dataclass(frozen=True)
class Flow:
    resource: str
    amount: float
    unit: str
    mass_kg: float | None = None
    role: str = "input"     # input | output | byproduct

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class RequirementOption:
    resource: str
    amount: float
    unit: str
    reusable: bool = True
    consumed: bool = False
    note: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class RequirementSlot:
    slot: str
    options: tuple[RequirementOption, ...]
    logic: str = "any"      # alternatives; one option satisfies the slot

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class OperationTemplate:
    seq: int
    action: str
    name: str
    activity: str
    minutes_per_batch: float          # elapsed time per base batch
    kind: str = "transform"           # extract | transform | step | verify
    verification: dict = field(default_factory=dict)
    preconditions: tuple[str, ...] = ()
    notes: str = ""
    labor_minutes_per_batch: float | None = None  # human effort; defaults to elapsed
    parameters: dict = field(default_factory=dict)  # action-specific physical params

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class ProcessDefinition:
    id: str
    name: str
    purpose: str
    outputs: tuple[Flow, ...]                # primary output first
    inputs: tuple[Flow, ...] = ()
    source_deposit: dict | None = None       # {"resource","unit","mass_kg_per_unit"}
    equipment: tuple[RequirementSlot, ...] = ()
    operations: tuple[OperationTemplate, ...] = ()
    constraints: dict = field(default_factory=dict)
    applicability: str = ""
    limits: tuple[str, ...] = ()
    controls: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()
    confidence: str = "medium"
    tech_level: int = 1
    verified: bool = True
    skill: dict = field(default_factory=dict)
    physical_parameters: tuple[str, ...] = ()
    research_requirements: tuple[dict, ...] = ()
    notes: str = ""

    @property
    def primary_output(self) -> Flow:
        return self.outputs[0]

    def input_mass_kg(self) -> float | None:
        if self.source_deposit is not None:
            unit_mass = float(self.source_deposit.get("mass_kg_per_unit", 1.0))
            return round(self.primary_output.amount * unit_mass, 9)
        if not self.inputs:
            return None
        if any(f.mass_kg is None for f in self.inputs):
            return None
        return round(sum(float(f.mass_kg) for f in self.inputs), 9)

    def output_mass_kg(self) -> float | None:
        if any(f.mass_kg is None for f in self.outputs):
            return None
        return round(sum(float(f.mass_kg) for f in self.outputs), 9)

    def mass_balance_ok(self) -> bool:
        im, om = self.input_mass_kg(), self.output_mass_kg()
        if im is None or om is None:
            return False
        return abs(im - om) <= max(1e-4, 1e-3 * max(im, om))

    def as_dict(self) -> dict:
        return {
            "id": self.id, "name": self.name, "purpose": self.purpose,
            "outputs": [f.as_dict() for f in self.outputs],
            "inputs": [f.as_dict() for f in self.inputs],
            "source_deposit": self.source_deposit,
            "equipment": [s.as_dict() for s in self.equipment],
            "operations": [o.as_dict() for o in self.operations],
            "constraints": self.constraints,
            "applicability": self.applicability,
            "limits": list(self.limits),
            "controls": list(self.controls),
            "sources": list(self.sources),
            "confidence": self.confidence,
            "tech_level": self.tech_level,
            "verified": self.verified,
            "skill": self.skill,
            "physical_parameters": list(self.physical_parameters),
            "research_requirements": list(self.research_requirements),
            "notes": self.notes,
        }


# ---- derived physical quantities (all from parameters.py) -----------------
_WOOD_DENSITY = float(param("production.wood_density_kg_per_m3"))
_SHAFT_LENGTH = float(param("production.shaft_length_m"))
_SHAFT_DIAMETER = float(param("production.shaft_diameter_m"))
_SHAFT_WASTE_FRACTION = float(param("production.shaft_wood_waste_fraction"))
_SHAFT_VOLUME_M3 = math.pi * (_SHAFT_DIAMETER / 2.0) ** 2 * _SHAFT_LENGTH
_TIMBER_INPUT_M3 = _SHAFT_VOLUME_M3 / (1.0 - _SHAFT_WASTE_FRACTION)
_SHAFT_WOOD_KG = round(_SHAFT_VOLUME_M3 * _WOOD_DENSITY, 6)
_TIMBER_INPUT_KG = round(_TIMBER_INPUT_M3 * _WOOD_DENSITY, 6)
_SHAFT_WASTE_KG = round(_TIMBER_INPUT_KG - _SHAFT_WOOD_KG, 6)

_BLADE_IN_KG = float(param("production.obsidian_blade_input_kg"))
_BLADE_OUT_KG = float(param("production.obsidian_blade_output_kg"))
_BLADE_DEBITAGE_KG = round(_BLADE_IN_KG - _BLADE_OUT_KG, 6)
_FLAKE_IN_KG = float(param("production.obsidian_flake_input_kg"))
_FLAKE_OUT_KG = float(param("production.obsidian_flake_output_kg"))
_FLAKE_DEBITAGE_KG = round(_FLAKE_IN_KG - _FLAKE_OUT_KG, 6)

_CORDAGE_LENGTH_M = float(param("production.cordage_length_m"))
_CORDAGE_KG_PER_M = float(param("production.cordage_linear_mass_kg_per_m"))
_FIBER_WASTE_KG_PER_M = float(param("production.fiber_waste_kg_per_m"))
_CORDAGE_MASS_KG = round(_CORDAGE_LENGTH_M * _CORDAGE_KG_PER_M, 6)
_CORDAGE_FIBER_INPUT_KG = round(
    _CORDAGE_LENGTH_M * (_CORDAGE_KG_PER_M + _FIBER_WASTE_KG_PER_M), 6
)
_CORDAGE_WASTE_KG = round(_CORDAGE_FIBER_INPUT_KG - _CORDAGE_MASS_KG, 6)

_AXE_TRIM_WASTE_KG = float(param("production.axe_trim_waste_kg"))
_AXE_TOTAL_INPUT_MASS = round(_BLADE_OUT_KG + _SHAFT_WOOD_KG + _CORDAGE_MASS_KG, 6)
_AXE_OUT_MASS = round(_AXE_TOTAL_INPUT_MASS - _AXE_TRIM_WASTE_KG, 6)
_HAMMER_MASS_KG = float(param("production.hammerstone_mass_kg"))
_VERIFY_MIN = float(param("production.verification_minutes"))
_TOOL_SKILL = float(param("production.min_toolmaking_skill"))
_ASSEMBLY_SKILL = float(param("production.assembly_min_toolmaking_skill"))
_HANDLE_TOLERANCE_M = float(param("production.handle_length_tolerance_m"))


def _minutes_from_hours(hours: float) -> float:
    return round(float(hours) * 60.0, 3)


def _extract_process(pid: str, resource: str, unit: str, rate_key: str,
                     mass_per_unit: float, description: str,
                     deposit_note: str, confidence: str = "low") -> ProcessDefinition:
    rate = float(param(rate_key))
    minutes = round(60.0 / rate, 3)
    return ProcessDefinition(
        id=pid,
        name=f"Collect {resource}",
        purpose=description,
        outputs=(Flow(resource, 1.0, unit, mass_kg=round(mass_per_unit, 6),
                      role="output"),),
        source_deposit={
            "resource": resource,
            "unit": unit,
            "mass_kg_per_unit": float(mass_per_unit),
        },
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
                name=f"Verify extracted {resource}",
                activity="social", minutes_per_batch=_VERIFY_MIN, kind="verify",
                verification={"criteria": ["amount_recorded", "unit_matches"],
                              "method": "ledger_stock_check"},
                preconditions=("extraction transaction exists",),
            ),
        ),
        constraints={
            "input_rate_per_hour": rate,
            "input_unit": unit,
            "mass_per_unit_kg": float(mass_per_unit),
            "temperature_c": "ambient",
        },
        applicability=f"Local deposit of {resource} in the actor's region; {deposit_note}",
        limits=(
            "Extraction cannot exceed remaining deposit balance or natural regeneration.",
            "Rate is a simulation-scale estimate until calibrated.",
        ),
        controls=(
            "Ledger receipt for extraction and balance decrease of the deposit account.",
            "Measured quantity and unit must match the requested amount.",
        ),
        sources=(
            "app/core/parameters.py production.* collection rates (derived from "
            "human foraging rate 0.7 kg/h, Hawkes et al. Hadza ethnography; "
            "simulation-scale estimate)",
        ),
        confidence=confidence,
        tech_level=0,
        verified=True,
        skill={},
        physical_parameters=(rate_key,),
        notes=deposit_note,
    )


PROCESSES: tuple[ProcessDefinition, ...] = (
    _extract_process(
        "gather_obsidian", "obsidian", "kg",
        "production.collect_obsidian_kg_per_hour", 1.0,
        "Collect river-transported obsidian nodules from the local deposit.",
        "Omo Kibish obsidian source; rate includes walking and selection.",
        confidence="low",
    ),
    _extract_process(
        "gather_timber", "timber", "m3",
        "production.collect_timber_m3_per_hour", _WOOD_DENSITY,
        "Collect deadwood/timber from the local riparian woodland.",
        "Derived from 0.7 kg/h wood gathering and 650 kg/m3 wood density.",
        confidence="low",
    ),
    _extract_process(
        "gather_plant_fiber", "plant_fiber", "kg",
        "production.collect_fiber_kg_per_hour", 1.0,
        "Collect riparian reed/doum-palm bast fibre for cordage.",
        "Omo River floodplain plant fibre; rate is an ethnographic-scale estimate.",
        confidence="low",
    ),
    _extract_process(
        "gather_cobble", "cobble", "kg",
        "production.collect_cobble_kg_per_hour", 1.0,
        "Collect an unmodified river cobble to serve as a hammerstone.",
        "Alluvial cobble from the Omo River bed; natural tool, not manufactured.",
        confidence="medium",
    ),
    _extract_process(
        "gather_fish", "fish", "kg",
        "production.collect_fish_kg_per_hour", 1.0,
        "Catch/hand-collect fresh fish from a real river or lake deposit.",
        "Omo River fish stock; rate is a low-confidence simulation-scale estimate.",
        confidence="low",
    ),
    ProcessDefinition(
        id="knap_obsidian_blade",
        name="Knap an obsidian blade",
        purpose="Detach a usable sharp obsidian blade from a raw nodule.",
        inputs=(Flow("obsidian", _BLADE_IN_KG, "kg", mass_kg=_BLADE_IN_KG),),
        outputs=(
            Flow("stone_blade", _BLADE_OUT_KG, "kg", mass_kg=_BLADE_OUT_KG, role="output"),
            Flow("stone_debitage", _BLADE_DEBITAGE_KG, "kg",
                 mass_kg=_BLADE_DEBITAGE_KG, role="byproduct"),
        ),
        equipment=(
            RequirementSlot(
                slot="hammerstone",
                options=(RequirementOption("cobble", _HAMMER_MASS_KG, "kg",
                                           reusable=True, consumed=False,
                                           note="natural cobble hammerstone"),),
                logic="any",
            ),
        ),
        operations=(
            OperationTemplate(
                seq=1, action="knap_stone", name="Knap the obsidian core and detach a blade",
                activity="crafting",
                minutes_per_batch=_minutes_from_hours(param("production.knap_blade_hours")),
                kind="transform",
                verification={"criteria": ["blade_edge_sharp",
                                           "blade_mass_matches_output",
                                           "debitage_mass_recorded"],
                              "method": "visual_and_mass_check"},
                preconditions=("raw obsidian is held", "hammerstone is present",
                               "actor has toolmaking skill"),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Measure blade and record debitage",
                activity="social", minutes_per_batch=_VERIFY_MIN, kind="verify",
                verification={"criteria": ["edge_sharp", "mass_balance_ok",
                                           "debitage_recorded"],
                              "method": "dimension_and_mass_check"},
                preconditions=("blade and debitage exist in inventory",),
            ),
        ),
        constraints={
            "raw_mass_kg": _BLADE_IN_KG,
            "output_mass_kg": _BLADE_OUT_KG,
            "debitage_mass_kg": _BLADE_DEBITAGE_KG,
            "edge_angle_deg": "20-35 (estimated)",
            "process_temperature_c": "ambient",
            "max_workpiece_mass_kg": _HAMMER_MASS_KG,
        },
        applicability="Local obsidian and a natural hammerstone; no kiln or metal tools required.",
        limits=(
            "Mass of blade + debitage must equal consumed obsidian.",
            "Blade mass is fixed by the replica specification; a larger blade needs rescaling.",
        ),
        controls=(
            "Mass balance: consumed obsidian = blade + debitage.",
            "Blade edge and dimensions checked before acceptance.",
        ),
        sources=(
            "Andrefsky, Lithic Debitage (2005): knapping debitage dominates core mass.",
            "Experimental stone-tool replication estimates (~0.5-2 h per usable blade).",
            "app/core/parameters.py production.* knapping masses and durations.",
        ),
        confidence="low",
        tech_level=1,
        skill={"toolmaking": _TOOL_SKILL},
        physical_parameters=(
            "production.obsidian_blade_input_kg",
            "production.obsidian_blade_output_kg",
            "production.knap_blade_hours",
        ),
        notes="Byproduct stone_debitage is tracked in the ledger as a real material flow.",
    ),
    ProcessDefinition(
        id="knap_obsidian_flake",
        name="Knap a sharp obsidian flake",
        purpose="Detach a small sharp flake used as a cutting edge for woodworking.",
        inputs=(Flow("obsidian", _FLAKE_IN_KG, "kg", mass_kg=_FLAKE_IN_KG),),
        outputs=(
            Flow("obsidian_flake", _FLAKE_OUT_KG, "kg",
                 mass_kg=_FLAKE_OUT_KG, role="output"),
            Flow("stone_debitage", _FLAKE_DEBITAGE_KG, "kg",
                 mass_kg=_FLAKE_DEBITAGE_KG, role="byproduct"),
        ),
        equipment=(
            RequirementSlot(
                slot="hammerstone",
                options=(RequirementOption("cobble", _HAMMER_MASS_KG, "kg",
                                           reusable=True, consumed=False,
                                           note="natural cobble hammerstone"),),
                logic="any",
            ),
        ),
        operations=(
            OperationTemplate(
                seq=1, action="knap_stone", name="Knap a sharp cutting flake",
                activity="crafting",
                minutes_per_batch=_minutes_from_hours(param("production.knap_flake_hours")),
                kind="transform",
                verification={"criteria": ["flake_edge_sharp",
                                           "flake_mass_matches_output"],
                              "method": "visual_and_mass_check"},
                preconditions=("raw obsidian is held", "hammerstone is present",
                               "actor has toolmaking skill"),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Measure flake and record debitage",
                activity="social", minutes_per_batch=_VERIFY_MIN, kind="verify",
                verification={"criteria": ["edge_sharp", "mass_balance_ok"],
                              "method": "dimension_and_mass_check"},
                preconditions=("flake and debitage exist in inventory",),
            ),
        ),
        constraints={
            "raw_mass_kg": _FLAKE_IN_KG,
            "output_mass_kg": _FLAKE_OUT_KG,
            "debitage_mass_kg": _FLAKE_DEBITAGE_KG,
            "process_temperature_c": "ambient",
        },
        applicability="Local obsidian and a natural hammerstone; bootstrap cutting edge.",
        limits=("Mass of flake + debitage must equal consumed obsidian.",),
        controls=("Mass balance and edge check.",),
        sources=(
            "Andrefsky, Lithic Debitage (2005).",
            "Experimental stone-tool replication estimates (~30 min per usable flake).",
            "app/core/parameters.py production.* values.",
        ),
        confidence="low",
        tech_level=1,
        skill={"toolmaking": _TOOL_SKILL},
        physical_parameters=(
            "production.obsidian_flake_input_kg",
            "production.obsidian_flake_output_kg",
            "production.knap_flake_hours",
        ),
    ),
    ProcessDefinition(
        id="shape_wood_shaft",
        name="Shape a wooden axe shaft",
        purpose="Cut and shape a straight 45 cm wooden handle from raw timber.",
        inputs=(
            Flow("timber", round(_TIMBER_INPUT_M3, 9), "m3", mass_kg=_TIMBER_INPUT_KG),
        ),
        outputs=(
            Flow("wood_shaft", _SHAFT_WOOD_KG, "kg", mass_kg=_SHAFT_WOOD_KG, role="output"),
            Flow("wood_waste", _SHAFT_WASTE_KG, "kg",
                 mass_kg=_SHAFT_WASTE_KG, role="byproduct"),
        ),
        equipment=(
            RequirementSlot(
                slot="cutting_edge",
                options=(
                    RequirementOption("obsidian_flake", _FLAKE_OUT_KG, "kg",
                                      reusable=False, consumed=True,
                                      note="sharp flake used for cutting and scraping; "
                                           "edge wear consumes the flake"),
                    RequirementOption("quartz_flake", _FLAKE_OUT_KG, "kg",
                                      reusable=False, consumed=True,
                                      note="alternative raw material with no known local deposit"),
                ),
                logic="any",
            ),
        ),
        operations=(
            OperationTemplate(
                seq=1, action="shape_wood", name="Cut, split and finish the shaft blank",
                activity="crafting",
                minutes_per_batch=_minutes_from_hours(param("production.shape_shaft_hours")),
                kind="transform",
                verification={"criteria": ["handle_length_within_tolerance",
                                           "diameter_matches_spec",
                                           "wood_waste_recorded"],
                              "method": "measurement_and_visual_check"},
                preconditions=("timber blank is held", "cutting edge is present",
                               "actor has toolmaking skill"),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Measure shaft length, diameter and straightness",
                activity="social", minutes_per_batch=_VERIFY_MIN, kind="verify",
                verification={"criteria": ["handle_length_within_tolerance",
                                           "diameter_within_spec", "mass_balance_ok"],
                              "method": "measurement_check"},
                preconditions=("shaped shaft and wood waste exist",),
            ),
        ),
        constraints={
            "handle_length_m": _SHAFT_LENGTH,
            "handle_length_tolerance_m": _HANDLE_TOLERANCE_M,
            "diameter_m": _SHAFT_DIAMETER,
            "timber_input_m3": round(_TIMBER_INPUT_M3, 9),
            "wood_density_kg_per_m3": _WOOD_DENSITY,
            "max_workpiece_mass_kg": _SHAFT_WOOD_KG * 2,
        },
        applicability="Hand woodworking with a stone cutting edge; no fire-hardening required.",
        limits=(
            "Shaft volume is derived from geometry (pi*r^2*L) and wood density from USDA FPL.",
            "Waste fraction is an estimate (30%) pending workshop calibration.",
        ),
        controls=(
            "Length 0.45 m +/- 0.02 m, diameter 0.03 m, mass balance uses wood density.",
            "Cutting edge is consumed; alternative quartz route exists but is unavailable locally.",
        ),
        sources=(
            "USDA Forest Products Laboratory, Wood Handbook: acacia/tropical hardwood density ~600-750 kg/m3.",
            "Replica/ethnographic haft dimensions (0.4-0.5 m handle, ~3 cm diameter).",
            "app/core/parameters.py production.shaft_* and production.shape_shaft_hours (estimate).",
        ),
        confidence="low",
        tech_level=1,
        skill={"toolmaking": _TOOL_SKILL},
        physical_parameters=(
            "production.wood_density_kg_per_m3",
            "production.shaft_length_m",
            "production.shaft_diameter_m",
            "production.shaft_wood_waste_fraction",
            "production.shape_shaft_hours",
        ),
    ),
    ProcessDefinition(
        id="twist_cordage",
        name="Twist plant-fibre cordage",
        purpose="Twist bast fibre into 1 m of two-ply binding cord.",
        inputs=(
            Flow("plant_fiber", _CORDAGE_FIBER_INPUT_KG, "kg",
                 mass_kg=_CORDAGE_FIBER_INPUT_KG),
        ),
        outputs=(
            Flow("cordage", _CORDAGE_LENGTH_M, "m",
                 mass_kg=_CORDAGE_MASS_KG, role="output"),
            Flow("plant_fiber_waste", _CORDAGE_WASTE_KG, "kg",
                 mass_kg=_CORDAGE_WASTE_KG, role="byproduct"),
        ),
        operations=(
            OperationTemplate(
                seq=1, action="twist_fiber", name="Separate strands, twist plies and finish ends",
                activity="crafting",
                minutes_per_batch=_minutes_from_hours(
                    float(param("production.twist_cordage_hours"))
                    * _CORDAGE_LENGTH_M
                ),
                kind="transform",
                verification={"criteria": ["cordage_length_matches_spec",
                                           "hand_pull_test_passes",
                                           "fibre_waste_recorded"],
                              "method": "length_and_pull_test"},
                preconditions=("dry plant fibre is held",),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Measure cordage length and mass",
                activity="social", minutes_per_batch=_VERIFY_MIN, kind="verify",
                verification={"criteria": ["length_matches_spec", "mass_balance_ok"],
                              "method": "measurement_check"},
                preconditions=("cordage and fibre waste exist",),
            ),
        ),
        constraints={
            "cordage_length_m": _CORDAGE_LENGTH_M,
            "linear_mass_kg_per_m": _CORDAGE_KG_PER_M,
            "fibre_waste_kg_per_m": _FIBER_WASTE_KG_PER_M,
            "twist_hours_per_m": float(param("production.twist_cordage_hours")),
        },
        applicability="Hand twisting of reed/doum-palm bast fibre; no tools required.",
        limits=(
            "Cordage mass + fibre waste equals plant fibre input.",
            "Hand-pull test is qualitative; no numerical tensile strength model yet.",
        ),
        controls=("Mass balance from linear density; length measured against 1 m reference.",),
        sources=(
            "Ethnographic accounts of hand-twisted bast cordage (e.g., Van Stone; estimate).",
            "app/core/parameters.py production.cordage_* and twist_cordage_hours (estimate).",
        ),
        confidence="low",
        tech_level=1,
        skill={"toolmaking": _TOOL_SKILL},
        physical_parameters=(
            "production.cordage_length_m",
            "production.cordage_linear_mass_kg_per_m",
            "production.fiber_waste_kg_per_m",
            "production.twist_cordage_hours",
        ),
    ),
    ProcessDefinition(
        id="assemble_stone_axe",
        name="Assemble hafted stone axe",
        purpose="Haft an obsidian blade to a wooden shaft and bind it with cordage.",
        inputs=(
            Flow("stone_blade", _BLADE_OUT_KG, "kg", mass_kg=_BLADE_OUT_KG),
            Flow("wood_shaft", _SHAFT_WOOD_KG, "kg", mass_kg=_SHAFT_WOOD_KG),
            Flow("cordage", _CORDAGE_LENGTH_M, "m", mass_kg=_CORDAGE_MASS_KG),
        ),
        outputs=(
            Flow("stone_axe", 1.0, "piece", mass_kg=_AXE_OUT_MASS, role="output"),
            Flow("wood_trim_waste", _AXE_TRIM_WASTE_KG, "kg",
                 mass_kg=_AXE_TRIM_WASTE_KG, role="byproduct"),
        ),
        operations=(
            OperationTemplate(
                seq=1, action="assemble_parts",
                name="Fit blade, wrap binding and knot haft",
                activity="crafting",
                minutes_per_batch=_minutes_from_hours(param("production.assemble_axe_hours")),
                kind="transform",
                verification={"criteria": ["blade_fixed_securely", "binding_secure",
                                           "handle_length_within_tolerance"],
                              "method": "visual_and_measurement_check"},
                preconditions=(
                    "stone blade, wooden shaft and cordage are present",
                    "actor has assembly toolmaking skill",
                ),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Verify final axe dimensions and hafting",
                activity="social", minutes_per_batch=_VERIFY_MIN, kind="verify",
                verification={"criteria": ["edge_sharp", "binding_secure",
                                           "handle_length_within_tolerance",
                                           "mass_balance_ok"],
                              "method": "measurement_and_functional_check"},
                preconditions=("assembled axe exists in inventory",),
            ),
        ),
        constraints={
            "handle_length_m": _SHAFT_LENGTH,
            "handle_length_tolerance_m": _HANDLE_TOLERANCE_M,
            "mass_kg": _AXE_OUT_MASS,
            "total_input_mass_kg": _AXE_TOTAL_INPUT_MASS,
            "trim_waste_kg": _AXE_TRIM_WASTE_KG,
        },
        applicability="Bootstrap hafted stone axe from local obsidian, timber and plant fibre.",
        limits=(
            "Single-piece assembly only; batch scaling multiplies all flows linearly.",
            "Hafting reliability is a pass/fail inspection, not a fatigue model.",
        ),
        controls=(
            "Blade sharp and securely bound; handle length 0.45 m +/- 0.02 m.",
            "Input mass = axe mass + trim waste (mass balance in registry).",
        ),
        sources=(
            "Replica hafted stone-axe dimensions and binding practice (experimental archaeology, estimate).",
            "app/core/parameters.py production.assemble_axe_hours and axe_trim_waste_kg (estimates).",
        ),
        confidence="low",
        tech_level=1,
        skill={"toolmaking": _ASSEMBLY_SKILL},
        physical_parameters=(
            "production.shaft_length_m",
            "production.handle_length_tolerance_m",
            "production.assemble_axe_hours",
            "production.axe_trim_waste_kg",
        ),
    ),
)

DEFAULT_REGISTRY = None  # set below after class definition


class ProcessRegistry:
    """Collection of process definitions with validation and lookup helpers."""

    def __init__(self, processes: Iterable[ProcessDefinition] = ()):
        self._processes: dict[str, ProcessDefinition] = {}
        for process in processes:
            if process.id in self._processes:
                raise ValueError(f"Duplicate process id: {process.id}")
            self._processes[process.id] = process

    def all(self) -> list[ProcessDefinition]:
        return [self._processes[k] for k in sorted(self._processes)]

    def get(self, process_id: str) -> ProcessDefinition | None:
        return self._processes.get(process_id)

    def producing(self, resource: str, verified_only: bool = False) -> list[ProcessDefinition]:
        found = [
            p for p in self._processes.values()
            if p.outputs and p.outputs[0].resource == resource
            and (not verified_only or p.verified)
        ]
        return sorted(found, key=lambda p: (p.tech_level, p.id))

    def validate_process(self, process: ProcessDefinition) -> list[str]:
        problems: list[str] = []
        for field_name in ("id", "name", "purpose", "applicability", "confidence"):
            if not str(getattr(process, field_name) or "").strip():
                problems.append(f"{field_name} is empty")
        if process.confidence not in CONFIDENCE_LEVELS:
            problems.append(f"confidence must be one of {CONFIDENCE_LEVELS}")
        if not process.outputs:
            problems.append("no outputs")
        if not process.operations and process.verified:
            problems.append("no executable operations")
        if process.verified and not process.sources:
            problems.append("verified process has no scientific/technical sources")
        if process.verified and not process.controls:
            problems.append("verified process has no quality controls")
        if process.verified and not process.limits:
            problems.append("verified process has no documented limits")
        if not process.constraints:
            problems.append("no physical constraints")
        if process.source_deposit is not None:
            src = process.source_deposit
            for key in ("resource", "unit", "mass_kg_per_unit"):
                if key not in src:
                    problems.append(f"source_deposit missing {key}")
            if process.inputs:
                problems.append("extraction process cannot also have material inputs")
            if process.outputs and src.get("resource") != process.outputs[0].resource:
                problems.append("source_deposit resource must match primary output")
        elif not process.inputs:
            problems.append("process needs inputs or a natural source deposit")
        # operation templates
        for op in process.operations:
            if op.action not in ACTIONS:
                problems.append(f"operation {op.seq} uses unknown action '{op.action}'")
                continue
            if op.activity not in ("sleep", "rest", "foraging", "hunting",
                                   "social", "crafting", "travel"):
                problems.append(f"operation {op.seq} has unknown activity '{op.activity}'")
            if op.minutes_per_batch is None or float(op.minutes_per_batch) <= 0:
                problems.append(f"operation {op.seq} needs positive minutes_per_batch")
            if op.labor_minutes_per_batch is not None and float(op.labor_minutes_per_batch) < 0:
                problems.append(f"operation {op.seq} has negative labour minutes")
            if not isinstance(op.parameters, dict):
                problems.append(f"operation {op.seq} parameters must be a dict")
            if op.kind not in ("extract", "transform", "step", "verify"):
                problems.append(f"operation {op.seq} has invalid kind '{op.kind}'")
            if not op.verification or not op.verification.get("criteria"):
                problems.append(f"operation {op.seq} has no verification criteria")
        if process.verified:
            kinds = {op.kind for op in process.operations}
            if process.source_deposit is not None and "extract" not in kinds:
                problems.append("extraction process needs an extract operation")
            if process.source_deposit is None and "transform" not in kinds:
                problems.append("transformation process needs a transform operation")
            if "verify" not in kinds:
                problems.append("verified process needs a measure_verify operation")
        # mass balance
        im, om = process.input_mass_kg(), process.output_mass_kg()
        if im is None or om is None:
            problems.append("missing mass_kg on flows; physical mass balance is unverifiable")
        elif not process.mass_balance_ok():
            problems.append(
                f"mass balance fails: inputs {im} kg != outputs {om} kg"
            )
        # every coefficient referenced must exist in parameters registry
        for key in process.physical_parameters:
            try:
                param(key)
            except KeyError:
                problems.append(f"unknown physical parameter '{key}'")
        return problems

    def validate_all(self) -> dict:
        results = {}
        for pid, process in self._processes.items():
            problems = self.validate_process(process)
            results[pid] = {"valid": not problems, "problems": problems}
        return {
            "valid": all(r["valid"] for r in results.values()),
            "processes": results,
            "count": len(results),
        }

    def summary(self) -> list[dict]:
        return [p.as_dict() for p in self.all()]


DEFAULT_REGISTRY = ProcessRegistry(PROCESSES)


def _build_default_registry() -> ProcessRegistry:
    global DEFAULT_REGISTRY
    try:
        from app.core.processes_shovel import SHOVEL_PROCESSES
    except Exception:  # pragma: no cover - only during partial imports
        SHOVEL_PROCESSES = ()
    try:
        from app.core.processes_heavy import HEAVY_PROCESSES
    except Exception:  # pragma: no cover - only during partial imports
        HEAVY_PROCESSES = ()
    try:
        from app.core.processes_logistics import LOGISTICS_PROCESSES
    except Exception:  # pragma: no cover - only during partial imports
        LOGISTICS_PROCESSES = ()
    try:
        from app.core.processes_food import FOOD_PROCESSES
    except Exception:  # pragma: no cover - only during partial imports
        FOOD_PROCESSES = ()
    DEFAULT_REGISTRY = ProcessRegistry(
        tuple(PROCESSES) + tuple(SHOVEL_PROCESSES) + tuple(HEAVY_PROCESSES)
        + tuple(LOGISTICS_PROCESSES) + tuple(FOOD_PROCESSES)
    )
    return DEFAULT_REGISTRY


# Built at import time; kept behind a function so shovel processes can import
# the dataclasses from this module without a circular-definition problem.
_build_default_registry()


def default_registry() -> ProcessRegistry:
    return DEFAULT_REGISTRY
