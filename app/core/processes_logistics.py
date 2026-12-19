"""Logistics vehicle construction processes (Stage 26).

A wooden two-wheel hand cart is produced through the ledger from timber and
bloom iron. It is a reusable community vehicle that increases the cargo mass a
porter can move per logistics trip from the manual carry capacity to the cart
capacity. No cart is ever created without its material chain.
"""
from __future__ import annotations

from app.core.parameters import get as param
from app.core.process_registry import (
    Flow, OperationTemplate, ProcessDefinition,
)


def _minutes(hours: float) -> float:
    return round(float(hours) * 60.0, 3)


def _hand_cart_process() -> ProcessDefinition:
    timber_m3 = float(param("production.hand_cart_timber_m3"))
    wood_kg = round(timber_m3 * float(param("production.wood_density_kg_per_m3")), 6)
    iron_kg = float(param("production.hand_cart_bloom_iron_kg"))
    total_kg = round(wood_kg + iron_kg, 6)
    elapsed_h = float(param("production.hand_cart_build_elapsed_hours"))
    labor_h = float(param("production.hand_cart_build_labor_hours"))
    return ProcessDefinition(
        id="build_hand_cart", name="Build wooden hand cart",
        purpose=("Build a two-wheeled wooden hand cart with wrought-iron axle "
                 "and fittings to carry up to the registered cart payload."),
        inputs=(
            Flow("timber", timber_m3, "m3", mass_kg=wood_kg),
            Flow("bloom_iron", iron_kg, "kg", mass_kg=iron_kg),
        ),
        outputs=(Flow("hand_cart", 1.0, "piece", mass_kg=total_kg, role="output"),),
        equipment=(),
        operations=(
            OperationTemplate(
                seq=1, action="assemble_parts", name="Build cart frame, bed and wheels",
                activity="crafting", minutes_per_batch=_minutes(elapsed_h),
                labor_minutes_per_batch=_minutes(labor_h), kind="transform",
                parameters={"fastening": "wood joints, iron axle pins and straps"},
                verification={"criteria": ["cart_wheels_round", "axle_fitted",
                                           "frame_mass_balance_ok"],
                              "method": "measure_weigh_and_roll_test"},
                preconditions=("timber and bloom iron are delivered to the workshop",
                               "builder has toolmaking competence"),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Verify hand cart",
                activity="social", minutes_per_batch=10.0, kind="verify",
                verification={"criteria": ["cart_rolls_under_load",
                                           "payload_capacity_checked",
                                           "mass_balance_ok"],
                              "method": "load_test_and_weigh"},
                preconditions=("hand cart exists",),
            ),
        ),
        constraints={
            "timber_m3": timber_m3,
            "wood_mass_kg": wood_kg,
            "bloom_iron_kg": iron_kg,
            "total_mass_kg": total_kg,
            "payload_capacity_kg": float(param("logistics.hand_cart_capacity_kg")),
            "wheels": 2,
            "elapsed_hours": elapsed_h,
            "labor_hours": labor_h,
        },
        applicability=("Community-workshop reusable vehicle for transporting "
                       "distant-deposit cargo on foot."),
        limits=(
            "Workshop prototype scale; rolling resistance, terrain slope and "
            "wheel/axle wear are simplified. Payload capacity is a low-confidence "
            "engineering estimate.",
            "Cart is treated as reusable community stock; per-unit vehicle wear "
            "is not yet tracked like Stage 25 workshop equipment.",
        ),
        controls=(
            "Timber volume and bloom iron mass balance exactly to cart mass.",
            "Cart payload is checked in a workshop load test.",
        ),
        sources=(
            "Traditional two-wheeled wooden hand-cart practice (frame, bed, "
            "spoked/disc wheels, iron axle); low-confidence workshop-scale estimate.",
            "app/core/parameters.py production.hand_cart_* and logistics.hand_cart_capacity_kg.",
        ),
        confidence="low", tech_level=2, verified=True,
        skill={"toolmaking": float(param("production.assembly_min_toolmaking_skill"))},
        physical_parameters=(
            "production.hand_cart_timber_m3",
            "production.hand_cart_bloom_iron_kg",
            "production.hand_cart_build_elapsed_hours",
            "production.hand_cart_build_labor_hours",
            "logistics.hand_cart_capacity_kg",
        ),
    )


def _tame_pack_animal_process() -> ProcessDefinition:
    """Capture/tame a pack animal from real game-pasture biomass and feed.

    Standing animal mass is withdrawn from the `wild_game` deposit ledger;
    feed grain and plant fibre are consumed through the same production-input
    path, so the pack animal is never minted for free. It is a tracked
    reusable vehicle asset (`pack_animal`) with capacity, per-trip feed and
    working-condition wear/rest recovery.
    """
    game_kg = float(param("production.pack_animal_wild_game_kg"))
    grain_kg = float(param("production.pack_animal_grain_kg"))
    fiber_kg = float(param("production.pack_animal_plant_fiber_kg"))
    mass_kg = float(param("production.pack_animal_mass_kg"))
    elapsed_h = float(param("production.pack_animal_tame_elapsed_hours"))
    labor_h = float(param("production.pack_animal_tame_labor_hours"))
    return ProcessDefinition(
        id="tame_pack_animal", name="Tame and provision a pack animal",
        purpose=("Capture a live pack animal from the savanna herd, tether, "
                 "feed and habituate it as a reusable cargo carrier."),
        inputs=(
            Flow("wild_game", game_kg, "kg", mass_kg=game_kg),
            Flow("grain", grain_kg, "kg", mass_kg=grain_kg),
            Flow("plant_fiber", fiber_kg, "kg", mass_kg=fiber_kg),
        ),
        outputs=(
            Flow("pack_animal", 1.0, "piece", mass_kg=mass_kg, role="output"),
        ),
        equipment=(),
        operations=(
            OperationTemplate(
                seq=1, action="assemble_parts",
                name="Capture, tether, feed and habituate pack animal",
                activity="crafting", minutes_per_batch=_minutes(elapsed_h),
                labor_minutes_per_batch=_minutes(labor_h), kind="transform",
                parameters={
                    "fastening": "plant-fibre tether and halter",
                    "temperature_c": 25.0,
                },
                verification={
                    "criteria": ["animal_mass_balance_ok", "tether_secure",
                                 "animal_habituated_to_halter"],
                    "method": "weigh_weigh_and_handling_test",
                },
                preconditions=(
                    "live pack stock from the savanna game herd is available",
                    "grain feed and plant fibre are delivered to the kraal",
                    "handler has hunting/toolmaking competence",
                ),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Verify pack animal",
                activity="social", minutes_per_batch=10.0, kind="verify",
                verification={
                    "criteria": ["animal_healthy", "saddle_fits", "carry_test_ok",
                                 "mass_balance_ok"],
                    "method": "walk_weigh_and_load_test",
                },
                preconditions=("pack animal exists",),
            ),
        ),
        constraints={
            "wild_game_kg": game_kg, "grain_kg": grain_kg,
            "plant_fiber_kg": fiber_kg, "live_mass_kg": mass_kg,
            "capacity_kg": float(param("logistics.pack_animal_capacity_kg")),
            "feed_kg_per_trip": float(
                param("logistics.pack_animal_feed_kg_per_trip")
            ),
            "elapsed_hours": elapsed_h, "labor_hours": labor_h,
        },
        applicability=("Community pack transport where a live savanna game "
                       "animal can be captured and tamed without a hand cart."),
        limits=(
            "Capturing live animals is represented as withdrawing standing "
            "herd biomass and feed from ledgered deposits; age/sex/breeding "
            "herds and animal welfare details are simplified.",
            "Feed is modeled as a grain ration per loaded trip plus rest "
            "recovery; grazing/water requirements are not independently "
            "ledgered.",
        ),
        controls=(
            "Game pasture mass + grain + fibre equals live pack-animal mass.",
            "Handling/load test and mass balance are checked.",
        ),
        sources=(
            "African wild ass/donkey domestication in NE Africa (Nubia, "
            "~5th millennium BCE); adult mass ~150-250 kg (Nowak, Walker's "
            "Mammals of the World); pack loads ~50-80 kg (FAO rural transport).",
            "app/core/parameters.py production.pack_animal_* and "
            "logistics.pack_animal_* low-confidence simulation-scale estimates.",
        ),
        confidence="low", tech_level=1, verified=True,
        skill={"hunting": 0.35, "toolmaking": float(
            param("production.min_toolmaking_skill")
        )},
        physical_parameters=(
            "production.pack_animal_wild_game_kg",
            "production.pack_animal_grain_kg",
            "production.pack_animal_plant_fiber_kg",
            "production.pack_animal_mass_kg",
            "production.pack_animal_tame_elapsed_hours",
            "production.pack_animal_tame_labor_hours",
            "logistics.pack_animal_capacity_kg",
            "logistics.pack_animal_feed_kg_per_trip",
        ),
    )


LOGISTICS_PROCESSES: tuple[ProcessDefinition, ...] = (
    _hand_cart_process(),
    _tame_pack_animal_process(),
)
