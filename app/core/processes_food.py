"""Small-scale food preservation processes.

`smoke_dry_fish` turns fresh fish into generic preserved `food` using plant
fibre/kindling. Mass is conserved explicitly: fresh fish plus fibre equals
preserved food plus the moisture driven off (accounted as water byproduct).
Energy/moisture losses are approximate; confidence is deliberately low.
"""
from __future__ import annotations

from app.core.parameters import get as param
from app.core.process_registry import (
    Flow, OperationTemplate, ProcessDefinition,
)


def _minutes(hours: float) -> float:
    return round(float(hours) * 60.0, 3)


def _smoke_dry_fish_process() -> ProcessDefinition:
    fish_kg = float(param("production.smoke_fish_fish_kg"))
    fiber_kg = float(param("production.smoke_fish_plant_fiber_kg"))
    food_kg = float(param("production.smoke_fish_food_kg"))
    water_kg = float(param("production.smoke_fish_water_kg"))
    elapsed_h = float(param("production.smoke_fish_elapsed_hours"))
    labor_h = float(param("production.smoke_fish_labor_hours"))
    return ProcessDefinition(
        id="smoke_dry_fish",
        name="Smoke-dry fish into preserved food",
        purpose=(
            "Preserve surplus fresh fish over a small smoke-drying rack so "
            "it can be stored and eaten later instead of spoiling."
        ),
        inputs=(
            Flow("fish", fish_kg, "kg", mass_kg=fish_kg),
            Flow("plant_fiber", fiber_kg, "kg", mass_kg=fiber_kg),
        ),
        outputs=(
            Flow("food", food_kg, "kg", mass_kg=food_kg, role="output"),
            Flow("water", water_kg, "liter", mass_kg=water_kg, role="byproduct"),
        ),
        equipment=(),
        operations=(
            OperationTemplate(
                seq=1,
                action="dry",
                name="Prepare fish and smoke-dry over a raised rack",
                activity="crafting",
                minutes_per_batch=_minutes(elapsed_h),
                labor_minutes_per_batch=_minutes(labor_h),
                kind="transform",
                parameters={
                    "method": "raised rack over small smoke fire",
                    "target_moisture_fraction": round(
                        max(0.0, 1.0 - food_kg / max(fish_kg, 1e-9)), 4
                    ),
                    "duration_hours": elapsed_h,
                },
                verification={
                    "criteria": [
                        "fish_dried_and_smoked",
                        "mass_balance_ok",
                        "batch_labeled_by_day",
                    ],
                    "method": "inspect_and_weigh",
                },
                preconditions=(
                    "fresh fish and dry plant fibre are delivered to the rack",
                    "raised shaded rack with airflow is available",
                ),
            ),
            OperationTemplate(
                seq=2,
                action="measure_verify",
                name="Weigh preserved food and check dryness",
                activity="social",
                minutes_per_batch=10.0,
                kind="verify",
                verification={
                    "criteria": [
                        "food_mass_recorded",
                        "strips_dry_and_cool",
                        "mass_balance_ok",
                    ],
                    "method": "weigh_and_inspect",
                },
                preconditions=("smoked batch exists",),
            ),
        ),
        constraints={
            "fresh_fish_kg": fish_kg,
            "plant_fiber_kg": fiber_kg,
            "preserved_food_kg": food_kg,
            "water_byproduct_l": water_kg,
            "elapsed_hours": elapsed_h,
            "labor_hours": labor_h,
            "target_moisture_fraction": round(
                max(0.0, 1.0 - food_kg / max(fish_kg, 1e-9)), 4
            ),
        },
        applicability=(
            "Riverine or coastal communities with surplus fish and dry plant "
            "fibre/kindling for a small smoking rack."
        ),
        limits=(
            "Yield and fuel ratio are low-confidence simulation-scale estimates, "
            "not measured drying curves; rack construction/reuse is not modeled "
            "as a separate structure; moisture is credited as generic water "
            "byproduct only to keep mass conservation explicit.",
            "Energy density is the generic `food` parameter (1500 kcal/kg), not "
            "a detailed lipid/protein drying model.",
        ),
        controls=(
            "Fresh fish + plant fibre mass equals preserved food + moisture "
            "byproduct mass; batch weight and dryness are recorded.",
            "Spoilage of preserved food is not separately modeled yet.",
        ),
        sources=(
            "FAO traditional fish smoking/drying practice (~60-80% fresh-mass "
            "yield; small-scale artisanal batch durations of several hours); "
            "low-confidence simulation-scale estimate.",
            "app/core/parameters.py production.smoke_fish_*.",
        ),
        confidence="low",
        tech_level=0,
        verified=True,
        skill={"foraging": 0.15},
        physical_parameters=(
            "production.smoke_fish_fish_kg",
            "production.smoke_fish_plant_fiber_kg",
            "production.smoke_fish_food_kg",
            "production.smoke_fish_water_kg",
            "production.smoke_fish_elapsed_hours",
            "production.smoke_fish_labor_hours",
        ),
    )


FOOD_PROCESSES: tuple[ProcessDefinition, ...] = (
    _smoke_dry_fish_process(),
)
