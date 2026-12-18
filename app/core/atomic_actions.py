"""Atomic operation vocabulary of the production simulator.

An operation type is atomic at the level where it has unambiguous inputs,
an executable physical model and a verifiable result. The catalogue covers all
required categories (transport, extraction, processing, separation,
transformation, forming, joining, measurement, control, maintenance,
biological, information, communication, exchange, organisation) and supports
hybrid depth: coarse execution or an expanded sequence of finer steps for the
same operation when the scheduler or a plan needs more detail.

Empirical magnitudes (duration, energy, rate) are not stored here: process
definitions receive them from the central parameter registry
(`app/core/parameters.py`) so every number keeps its unit and source.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict

ACTION_CATEGORIES: tuple[str, ...] = (
    "transport", "extraction", "processing", "separation", "transformation",
    "forming", "joining", "measurement", "control", "maintenance",
    "biological", "information", "communication", "exchange", "organization",
)


@dataclass(frozen=True)
class AtomicAction:
    kind: str
    category: str
    label: str
    required_params: tuple[str, ...]
    activity: str                         # MET activity key in parameters.py
    preconditions: tuple[str, ...]
    effects: str
    verification: str
    fine_steps: tuple[str, ...]
    detail_levels: tuple[str, ...] = ("coarse", "fine")

    def as_dict(self) -> dict:
        return asdict(self)


def _a(kind, category, label, required, activity, preconditions, effects,
       verification, fine_steps) -> AtomicAction:
    return AtomicAction(
        kind=kind, category=category, label=label,
        required_params=tuple(required), activity=activity,
        preconditions=tuple(preconditions), effects=effects,
        verification=verification, fine_steps=tuple(fine_steps),
    )


ACTIONS: dict[str, AtomicAction] = {
    # --- transport ---
    "move_to": _a(
        "move_to", "transport", "Move to a place",
        ("actor_id", "from_ref", "to_ref", "distance_km"), "travel",
        ("actor is alive and able to walk", "route is known"),
        "actor position changes", "position and arrival time recorded",
        ("plan_route", "walk", "rest_if_needed", "record_arrival"),
    ),
    "carry": _a(
        "carry", "transport", "Carry a load",
        ("actor_id", "resource", "amount", "unit", "from_ref", "to_ref"), "foraging",
        ("load exists at origin", "load mass within carrying capacity"),
        "resource moves with actor", "load mass measured at destination",
        ("inspect_load", "lift_safely", "walk_loaded", "put_down", "weigh"),
    ),
    "transport_material": _a(
        "transport_material", "transport", "Transport material between regions",
        ("resource", "amount", "unit", "from_region_id", "to_region_id", "distance_km"),
        "travel",
        ("material is stocked at origin", "route is passable"),
        "material is delivered to destination", "delivered mass counted at destination",
        ("load_at_origin", "travel_route", "unload_and_count"),
    ),
    # --- extraction ---
    "extract_from_deposit": _a(
        "extract_from_deposit", "extraction", "Extract from a real deposit",
        ("deposit_id", "resource", "amount", "unit"), "foraging",
        ("deposit account has enough stock", "actor is at the region"),
        "resource transferred from deposit to actor through the ledger",
        "ledger transfer matches requested quantity and deposit decreases by it",
        ("locate_deposit", "inspect_stock", "extract_quantity", "record_extraction"),
    ),
    "gather_surface": _a(
        "gather_surface", "extraction", "Gather surface material",
        ("actor_id", "resource", "amount", "unit", "place_ref"), "foraging",
        ("material is present at place", "actor can reach it"),
        "material enters actor inventory", "amount recorded by ledger transfer",
        ("find_material", "collect", "clean", "weigh"),
    ),
    # --- processing / separation ---
    "cut_stock": _a(
        "cut_stock", "processing", "Cut stock to size",
        ("inputs", "output", "quantity", "unit", "tool"), "crafting",
        ("stock exists and is held", "cutting tool is present"),
        "stock is cut and waste separated", "dimensions measured within tolerance",
        ("measure_stock", "mark_line", "cut", "measure_result"),
    ),
    "sort_inspect": _a(
        "sort_inspect", "separation", "Sort and inspect raw material",
        ("resource", "amount", "unit", "criteria"), "crafting",
        ("material is available",),
        "selected and rejected fractions separated", "fractions weighed and logged",
        ("spread_material", "inspect_each", "separate_fractions", "weigh_fractions"),
    ),
    # --- transformation ---
    "heat": _a(
        "heat", "transformation", "Heat a workpiece",
        ("object_ref", "target_temperature_c", "fuel_or_power", "method"), "crafting",
        ("fuel or power is available", "temperature range is within process limits"),
        "workpiece temperature rises within limits", "temperature and time recorded",
        ("prepare_fire_or_heater", "load_workpiece", "monitor_temperature", "remove_workpiece"),
    ),
    "carbonize": _a(
        "carbonize", "transformation", "Carbonize biomass in a kiln",
        ("inputs", "output", "quantity", "unit", "temperature_range_c"), "crafting",
        ("dry biomass is stocked", "kiln is available and sealed"),
        "wood converted to charcoal with measured yield", "charcoal mass and quality checked",
        ("stack_biomass", "ignite_kiln", "seal_and_control_air", "cool", "weigh_charcoal"),
    ),
    "smelt": _a(
        "smelt", "transformation", "Smelt ore to metal",
        ("inputs", "output", "quantity", "unit", "temperature_c", "furnace_ref"), "crafting",
        ("verified assay of ore", "furnace and fuel/charcoal are present", "temperature within range"),
        "metal produced and slag separated", "metal mass, composition and slag recorded",
        ("charge_furnace", "ignite_and_blow", "tap_slag", "extract_bloom", "weigh_products"),
    ),
    "dry": _a(
        "dry", "transformation", "Dry a material over time",
        ("object_ref", "target_moisture_fraction", "method", "duration_hours"), "crafting",
        ("material is stacked safely", "air flow / ventilation is available"),
        "moisture removed to target fraction; evaporated water and dry mass recorded",
        "target moisture reached and dry mass measured",
        ("stack_material", "record_start_mass", "wait_and_ventilate", "measure_final_mass"),
    ),
    "separate_air": _a(
        "separate_air", "separation", "Separate atmospheric air into oxygen, nitrogen and argon",
        ("inputs", "output", "quantity", "unit", "method", "temperature_c"), "crafting",
        ("air intake and compression are available", "oxygen plant is operational",
         "temperature/pressure is within the separation method limits"),
        "air is separated into oxygen, nitrogen, argon and fuel exhaust with measured masses",
        "product gas masses and mass balance are recorded",
        ("intake_and_filter_air", "compress_and_cool", "separate_by_distillation_or_adsorption",
         "collect_oxygen_nitrogen_argon", "weigh_and_record_gases"),
    ),
    "calcine": _a(
        "calcine", "transformation", "Calcine limestone to lime",
        ("inputs", "output", "quantity", "unit", "temperature_c", "kiln_ref"), "crafting",
        ("limestone is crushed and charged", "kiln/furnace reaches calcination temperature"),
        "CaCO3 converted to CaO and CO2 with measured masses", "lime mass and CO2 byproduct recorded",
        ("charge_limestone", "heat_to_temperature", "soak", "discharge_and_weigh"),
    ),
    "press_extract": _a(
        "press_extract", "separation", "Press oil or liquid from material",
        ("inputs", "output", "quantity", "unit", "method"), "crafting",
        ("feedstock is cleaned and crushed", "press/mortar is available"),
        "oil and press cake separated with measured masses", "oil and cake masses recorded",
        ("clean_seed", "crush_feedstock", "press", "separate_oil_and_cake", "weigh_products"),
    ),
    "coat_surface": _a(
        "coat_surface", "processing", "Apply a protective coating",
        ("object_ref", "coating_resource", "amount", "unit", "method"), "crafting",
        ("object surface is clean and dry", "coating material is available"),
        "coating applied and cured; material absorbed recorded", "coverage inspected and coating mass accounted",
        ("clean_surface", "apply_coating", "spread_evenly", "cure", "inspect_coverage"),
    ),
    "build_structure": _a(
        "build_structure", "forming", "Build a structure or furnace",
        ("inputs", "output", "quantity", "unit", "site_ref"), "crafting",
        ("site is prepared", "building materials are at the site"),
        "structure/furnace built and ready for drying/use", "dimensions, materials and curing verified",
        ("prepare_site", "lay_foundation", "build_walls_or_frame", "finish_and_cure", "inspect"),
    ),
    # --- forming / joining ---
    "knap_stone": _a(
        "knap_stone", "forming", "Knap stone into a tool",
        ("inputs", "output", "quantity", "unit", "tool"), "crafting",
        ("raw stone is held", "hammerstone is present", "actor has toolmaking skill"),
        "stone tool and debitage produced", "edge, dimensions and mass checked",
        ("inspect_core", "strike_platform", "detach_flake", "check_edge", "record_debitage"),
    ),
    "shape_wood": _a(
        "shape_wood", "forming", "Shape a wooden part",
        ("inputs", "output", "quantity", "unit", "tool"), "crafting",
        ("timber blank is held", "cutting edge is present", "actor has toolmaking skill"),
        "wooden part shaped and waste recorded", "length, diameter and straightness measured",
        ("measure_stock", "mark_cut", "cut_groove", "split_waste", "finish_surface"),
    ),
    "forge_metal": _a(
        "forge_metal", "forming", "Heat and forge metal",
        ("inputs", "output", "quantity", "unit", "tool", "temperature_c"), "crafting",
        ("metal stock exists", "hearth and hammer are available", "temperature is in range"),
        "forged metal part produced", "dimensions and hardness check recorded",
        ("heat_metal", "hold_with_tongs", "hammer_into_shape", "inspect_dimensions"),
    ),
    "cast_roll": _a(
        "cast_roll", "forming", "Cast and roll metal stock",
        ("inputs", "output", "quantity", "unit", "mill_ref", "temperature_c"), "crafting",
        ("molten or solid metal stock meets specification", "caster/rolling mill is available",
         "temperature is within the hot-working range"),
        "rolled plate/sheet produced with trimmed scrap", "thickness, width and mass checked",
        ("cast_slab", "reheat_slab", "roll_to_thickness", "cool_and_trim", "measure_sheet"),
    ),
    "twist_fiber": _a(
        "twist_fiber", "joining", "Twist fiber into cordage",
        ("inputs", "output", "quantity", "unit"), "crafting",
        ("plant fiber is dry and held",),
        "cordage produced with fiber waste", "length and mass checked under hand pull",
        ("sort_fibers", "separate_strands", "twist_plies", "finish_ends", "measure_length"),
    ),
    "assemble_parts": _a(
        "assemble_parts", "joining", "Assemble components",
        ("inputs", "outputs", "quantity", "unit"), "crafting",
        ("all components are present with required dimensions", "actor has required skill"),
        "assembled product and trim waste produced", "assembly dimensions, fixation and mass checked",
        ("lay_out_parts", "fit_components", "bind_or_join", "trim_excess", "inspect_assembly"),
    ),
    # --- measurement / control / maintenance ---
    "measure_verify": _a(
        "measure_verify", "measurement", "Measure and verify result",
        ("target_resource", "quantity", "unit", "criteria"), "social",
        ("product exists in the actor/community inventory", "required criteria are defined"),
        "measurement record with pass/fail stored", "all criteria evaluated against measured values",
        ("collect_product", "measure_dimensions_mass", "check_criteria", "record_verdict"),
    ),
    "control_heat": _a(
        "control_heat", "control", "Regulate a process",
        ("parameter", "target_value", "unit", "actuator_ref"), "crafting",
        ("actuator and sensor are available",),
        "parameter kept within allowed range", "measured value within target +/- tolerance",
        ("read_sensor", "compare_target", "adjust_actuator", "log_value"),
    ),
    "maintain_tool": _a(
        "maintain_tool", "maintenance", "Maintain or repair a tool",
        ("tool_ref", "action_taken", "spare_parts"), "crafting",
        ("tool exists and is accessible",),
        "tool condition restored or improved", "functional test passes after maintenance",
        ("inspect_tool", "disassemble_if_needed", "clean_or_replace", "reassemble", "test"),
    ),
    # --- biological ---
    "eat": _a(
        "eat", "biological", "Eat food",
        ("human_id", "resource", "amount", "unit"), "rest",
        ("food is in human inventory",),
        "food consumed and hunger reduced", "ledger consumption recorded",
        ("take_food", "eat", "record_consumption"),
    ),
    "drink": _a(
        "drink", "biological", "Drink water",
        ("human_id", "amount_liters"), "rest",
        ("water is in human inventory",),
        "water consumed", "ledger consumption recorded",
        ("take_water", "drink", "record_consumption"),
    ),
    "rest": _a(
        "rest", "biological", "Sleep or rest",
        ("human_id", "hours"), "sleep",
        ("human is alive",),
        "energy restored, hunger accrues", "energy index recorded",
        ("stop_activity", "sleep_or_rest", "wake"),
    ),
    # --- information / communication / exchange / organisation ---
    "observe": _a(
        "observe", "information", "Observe the environment",
        ("actor_id", "subject", "property"), "social",
        ("actor is present and able to perceive",),
        "observation recorded as world knowledge", "observation linked to time and place",
        ("position_self", "sense_subject", "record_observation"),
    ),
    "research_assay": _a(
        "research_assay", "information", "Investigate unknown properties",
        ("subject", "method", "parameters_to_measure"), "crafting",
        ("access to the subject/site exists", "method and instruments are specified"),
        "measured properties with uncertainty replace unknown data", "independent replicate or check recorded",
        ("plan_sampling", "collect_samples", "analyse_samples", "estimate_uncertainty", "record_model"),
    ),
    "record_result": _a(
        "record_result", "information", "Record a verifiable result",
        ("subject", "result", "unit"), "social",
        ("measurement or event exists",),
        "result stored with author, time and evidence", "record readable and hash/reference present",
        ("collect_evidence", "write_record", "store_record"),
    ),
    "communicate": _a(
        "communicate", "communication", "Communicate with people",
        ("sender_id", "channel", "message"), "social",
        ("sender and channel exist",),
        "message delivered", "delivery receipt stored",
        ("compose_message", "send", "confirm_receipt"),
    ),
    "share_knowledge": _a(
        "share_knowledge", "communication", "Teach or publish knowledge",
        ("sender_id", "audience", "subject"), "social",
        ("sender has the knowledge", "audience is reachable"),
        "knowledge available to audience", "audience comprehension/acknowledgement recorded",
        ("prepare_explanation", "demonstrate", "let_learner_practise", "assess"),
    ),
    "exchange_resource": _a(
        "exchange_resource", "exchange", "Exchange resources",
        ("party_a", "party_b", "give_resource", "give_amount", "receive_resource", "receive_amount"),
        "social",
        ("both parties hold the offered resources", "agreement is accepted"),
        "both legs move through the ledger", "balances before/after and agreement id recorded",
        ("agree_terms", "verify_stock", "execute_leg_a", "execute_leg_b", "verify_ledger"),
    ),
    "contract_task": _a(
        "contract_task", "exchange", "Delegate a task by contract",
        ("parties", "specification", "acceptance_criteria"), "social",
        ("specification is executable", "parties can accept/decline"),
        "obligations recorded and traceable", "signatures and acceptance record present",
        ("define_specification", "offer_terms", "await_acceptance", "register_contract"),
    ),
    "assign_actor": _a(
        "assign_actor", "organization", "Assign a person or group to a task",
        ("task_ref", "actor_ref", "role"), "social",
        ("actor has required competence or will be trained",),
        "responsibility assigned", "assignment recorded and actor acknowledged",
        ("list_requirements", "check_competence", "assign_role", "confirm"),
    ),
    "schedule_work": _a(
        "schedule_work", "organization", "Schedule production work",
        ("task_ref", "actor_ref", "start_minute", "duration_minutes"), "social",
        ("task and actor exist", "time is available"),
        "work block reserved in the schedule", "schedule shows block and actor",
        ("check_calendar", "reserve_time", "notify_actor"),
    ),
}


def get_action(kind: str) -> AtomicAction:
    if kind not in ACTIONS:
        raise KeyError(f"Unknown atomic action type: {kind}")
    return ACTIONS[kind]


def missing_action_params(kind: str, params: dict) -> list[str]:
    action = get_action(kind)
    missing = []
    for name in action.required_params:
        value = (params or {}).get(name)
        if value is None or value == "" or (isinstance(value, (list, dict)) and not value):
            missing.append(name)
    return missing


def validate_operation(kind: str, params: dict) -> list[str]:
    """Return undefined mandatory parameters for one atomic instruction."""
    action = get_action(kind)
    missing = missing_action_params(kind, params)
    if action.verification and not str((params or {}).get("verification") or
                                       action.verification).strip():
        missing.append("verification")
    return missing


def expand_action(kind: str, detail_level: str = "coarse",
                  params: dict | None = None) -> list[dict]:
    """Expand an operation at the requested depth (hybrid depth model).

    `coarse` returns the single physical operation; `fine` returns its
    sequenced sub-steps. Both keep the same inputs/verification contract.
    """
    action = get_action(kind)
    if detail_level not in action.detail_levels:
        raise ValueError(
            f"Unsupported detail level '{detail_level}' for {kind}; "
            f"supported: {', '.join(action.detail_levels)}"
        )
    base_params = dict(params or {})
    if detail_level == "coarse":
        return [{
            "step": kind,
            "action": kind,
            "category": action.category,
            "detail_level": "coarse",
            "params": base_params,
            "verification": action.verification,
        }]
    return [{
        "step": step,
        "action": kind,
        "category": action.category,
        "detail_level": "fine",
        "params": base_params,
        "verification": action.verification,
    } for step in action.fine_steps]


def catalog_summary() -> dict:
    return {
        "categories": list(ACTION_CATEGORIES),
        "actions": {k: v.as_dict() for k, v in ACTIONS.items()},
        "count": len(ACTIONS),
    }
