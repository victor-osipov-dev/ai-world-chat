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


LOGISTICS_PROCESSES: tuple[ProcessDefinition, ...] = (_hand_cart_process(),)
