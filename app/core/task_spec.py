"""Standard specification for production tasks (the "task contract" format).

Every production goal and every decomposed sub-task uses the same nine
sections. A task is not executable until every mandatory parameter is defined:
"get enough iron" is rejected, while "produce 1 piece of hafted stone axe with
handle 0.45 m +/- 0.02 m, edge sharp, binding secure, verified by inspection"
is a valid production order that the planner can decompose.

The module is deliberately independent of the database and the simulator so
that specifications can be validated before anything is written to the world.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

TASK_SECTIONS: tuple[str, ...] = (
    "goal",                  # what must be achieved
    "result_requirements",   # quantity, quality, dimensions, tolerances
    "inputs",                # materials, energy, water, tools/equipment
    "preconditions",         # what must be true before starting
    "operations",            # concrete atomic instructions
    "actors",                # people, competencies, equipment, organisations
    "physical_constraints",  # time, temperature, mass, power, distance, load
    "outputs",               # products, consumed items, byproducts/waste
    "verification",          # objective acceptance checks
)


class TaskSpecError(ValueError):
    """Raised when a task specification has undefined mandatory parameters."""

    def __init__(self, missing: list[str], message: str | None = None):
        self.missing = list(missing)
        super().__init__(
            message
            or "Task specification is incomplete; undefined mandatory parameters: "
            + ", ".join(self.missing)
        )


def normalize_verification(items: Any) -> list[dict]:
    """Normalise acceptance checks to a list of {criterion, method, params}."""
    if items is None:
        return []
    if isinstance(items, (str, dict)):
        items = [items]
    result: list[dict] = []
    for item in items:
        if isinstance(item, str):
            text = item.strip()
            if text:
                result.append({"criterion": text, "method": "inspection", "params": {}})
        elif isinstance(item, dict):
            criterion = str(item.get("criterion") or item.get("check") or "").strip()
            if criterion:
                result.append({
                    "criterion": criterion,
                    "method": str(item.get("method") or "inspection"),
                    "params": dict(item.get("params") or {}),
                })
    return result


def validate_goal_request(output_resource: str, quantity: Any, unit: str,
                          requirements: Any, verification: Any) -> list[str]:
    """Return mandatory parameters missing from a top-level production order.

    A goal without a concrete quantity, unit, result requirements or objective
    verification criteria is not a production task yet: it must be refined
    (e.g. calculate demand from a product spec) before planning.
    """
    missing: list[str] = []
    if not str(output_resource or "").strip():
        missing.append("output_resource")
    try:
        qty = float(quantity)
    except (TypeError, ValueError):
        qty = 0.0
    if not (qty > 0):
        missing.append("quantity (> 0)")
    if not str(unit or "").strip():
        missing.append("unit")
    if not isinstance(requirements, dict) or not requirements:
        missing.append("result_requirements (quality/dimensions/tolerances)")
    if not normalize_verification(verification):
        missing.append("verification criteria")
    return missing


@dataclass
class TaskSpec:
    goal: str
    result_requirements: dict = field(default_factory=dict)
    inputs: list = field(default_factory=list)
    preconditions: list = field(default_factory=list)
    operations: list = field(default_factory=list)
    actors: list = field(default_factory=list)
    physical_constraints: dict = field(default_factory=dict)
    outputs: list = field(default_factory=list)
    verification: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "goal": self.goal,
            "result_requirements": self.result_requirements,
            "inputs": self.inputs,
            "preconditions": self.preconditions,
            "operations": self.operations,
            "actors": self.actors,
            "physical_constraints": self.physical_constraints,
            "outputs": self.outputs,
            "verification": self.verification,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "TaskSpec":
        return cls(
            goal=str(data.get("goal", "")),
            result_requirements=dict(data.get("result_requirements") or {}),
            inputs=list(data.get("inputs") or []),
            preconditions=list(data.get("preconditions") or []),
            operations=list(data.get("operations") or []),
            actors=list(data.get("actors") or []),
            physical_constraints=dict(data.get("physical_constraints") or {}),
            outputs=list(data.get("outputs") or []),
            verification=list(data.get("verification") or []),
        )

    @classmethod
    def from_goal_request(cls, goal: str, output_resource: str, quantity: float,
                          unit: str, requirements: dict,
                          verification: Any,
                          title: str | None = None) -> "TaskSpec":
        missing = validate_goal_request(
            output_resource, quantity, unit, requirements, verification
        )
        if missing:
            raise TaskSpecError(missing)
        result_requirements = {
            "output_resource": str(output_resource).strip(),
            "quantity": float(quantity),
            "unit": str(unit).strip(),
            **dict(requirements),
        }
        return cls(
            goal=str(goal or title or "").strip() or
            f"Produce {float(quantity)} {unit} {output_resource}",
            result_requirements=result_requirements,
            verification=normalize_verification(verification),
        )

    def missing_sections(self) -> list[str]:
        """Sections with undefined/empty mandatory content."""
        missing: list[str] = []
        if not str(self.goal or "").strip():
            missing.append("goal")
        req = self.result_requirements or {}
        if not req:
            missing.append("result_requirements")
        else:
            try:
                qty = float(req.get("quantity", 0))
            except (TypeError, ValueError):
                qty = 0.0
            if not (qty > 0):
                missing.append("result_requirements.quantity")
            if not str(req.get("unit") or "").strip():
                missing.append("result_requirements.unit")
            if not str(req.get("output_resource") or "").strip():
                missing.append("result_requirements.output_resource")
            extra = {
                k: v for k, v in req.items()
                if k not in ("output_resource", "quantity", "unit")
            }
            if not extra:
                missing.append("result_requirements.quality_or_tolerance")
        if not self.inputs:
            missing.append("inputs")
        if not self.preconditions:
            missing.append("preconditions")
        if not self.operations:
            missing.append("operations")
        if not self.actors:
            missing.append("actors")
        if not self.physical_constraints:
            missing.append("physical_constraints")
        if not self.outputs:
            missing.append("outputs")
        if not normalize_verification(self.verification):
            missing.append("verification")
        return missing

    def is_executable(self) -> bool:
        return not self.missing_sections()

    def validate_executable(self) -> None:
        missing = self.missing_sections()
        if missing:
            raise TaskSpecError(missing)
