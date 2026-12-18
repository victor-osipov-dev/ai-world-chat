"""Per-unit equipment condition, wear, breakdown and repair service.

The ledger tracks how many physical units of equipment the community owns.
`EquipmentState` tracks each produced unit individually (`unit_index` 1, 2, ...)
with a condition index (0-100) and operational status. Produced equipment starts
at 100; every production use wears the selected operational unit down; crossing
the critical condition marks that unit broken (it remains in inventory but
cannot be used). Recovery then plans an explicit repair task whose
`maintain_tool` operation consumes spare parts through the ledger and restores
that specific unit.

Reliability, wear-class and overhaul values are explicitly registered in
`app/core/parameters.py` as low-confidence simulation-scale estimates; they are
not presented as measured failure curves.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.core.parameters import (
    EQUIPMENT_WEAR_SPECS,
    INDUSTRIAL_EQUIPMENT_SPECS,
    INDUSTRIAL_REPAIR_SPECS,
    PARAMETERS,
    get as param,
)
from app.models.models import EquipmentState, EventLog, WorldEvent

# Physical equipment whose condition/wear/repair is modelled: fixed clay/stone
# installations, all built industrial machines and dedicated steel workshop
# hand tools. Natural knapping stones and generic cobble hammers remain
# consumable/reusable inventory materials.
TRACKED_EQUIPMENT: tuple[str, ...] = (
    "forge_hearth",
    "bloomery_furnace",
    *tuple(INDUSTRIAL_EQUIPMENT_SPECS.keys()),
    "steel_saw",
    "stone_axe",
    "hand_cart",
)

REPAIR_RECIPES: dict[str, dict] = {
    "forge_hearth": {
        "inputs": (
            ("clay", "production.repair_forge_hearth_clay_kg", "kg"),
            ("cobble", "production.repair_forge_hearth_cobble_kg", "kg"),
        ),
        "elapsed_hours_key": "production.repair_forge_hearth_elapsed_hours",
        "labor_hours_key": "production.repair_forge_hearth_labor_hours",
        "action_taken": "Re-line clay hearth, replace cracked stones and air-dry",
        "method": "clay_relining_and_air_dry",
        "skill_key": "production.min_toolmaking_skill",
        "source": (
            "Simulation-scale small clay-and-stone forge overhaul: "
            "production.repair_forge_hearth_* parameters (low confidence)."
        ),
    },
    "bloomery_furnace": {
        "inputs": (
            ("clay", "production.repair_bloomery_furnace_clay_kg", "kg"),
            ("cobble", "production.repair_bloomery_furnace_cobble_kg", "kg"),
        ),
        "elapsed_hours_key": "production.repair_bloomery_furnace_elapsed_hours",
        "labor_hours_key": "production.repair_bloomery_furnace_labor_hours",
        "action_taken": "Rebuild cracked clay/stone walls, re-line and air-dry",
        "method": "clay_relining_and_air_dry",
        "skill_key": "production.min_toolmaking_skill",
        "source": (
            "Simulation-scale small clay-and-stone bloomery overhaul: "
            "production.repair_bloomery_furnace_* parameters (low confidence)."
        ),
    },
}

REPAIR_RECIPES["stone_axe"] = {
    "inputs": (
        ("cobble", "production.repair_stone_axe_cobble_kg", "kg"),
        ("cordage", "production.repair_stone_axe_cordage_m", "m"),
    ),
    "elapsed_hours_key": "production.repair_stone_axe_elapsed_hours",
    "labor_hours_key": "production.repair_stone_axe_labor_hours",
    "action_taken": "Re-grind and pressure-flake the stone-axe edge, re-bind the haft with fresh cordage",
    "method": "edge_resharpening_and_haft_rebinding",
    "skill_key": "production.min_toolmaking_skill",
    "source": (
        "Simulation-scale hafted stone-axe refurbishment estimate: "
        "production.repair_stone_axe_* parameters (low confidence)."
    ),
}

REPAIR_RECIPES["hand_cart"] = {
    "inputs": (
        ("timber", "production.repair_hand_cart_timber_m3", "m3"),
        ("bloom_iron", "production.repair_hand_cart_bloom_iron_kg", "kg"),
    ),
    "elapsed_hours_key": "production.repair_hand_cart_elapsed_hours",
    "labor_hours_key": "production.repair_hand_cart_labor_hours",
    "action_taken": "Replace worn wheel spokes, bed boards and axle pins/straps on the hand cart",
    "method": "cart_axle_strap_and_wheel_refit",
    "skill_key": "production.min_toolmaking_skill",
    "source": (
        "Simulation-scale wooden hand-cart overhaul estimate: "
        "production.repair_hand_cart_* parameters (low confidence)."
    ),
}

for _resource, _spec in INDUSTRIAL_REPAIR_SPECS.items():
    REPAIR_RECIPES[_resource] = {
        "inputs": tuple(
            (part, f"production.repair_{_resource}_{part}_kg", "kg")
            for part in _spec["parts"]
        ),
        "elapsed_hours_key": f"production.repair_{_resource}_elapsed_hours",
        "labor_hours_key": f"production.repair_{_resource}_labor_hours",
        "action_taken": _spec["action"],
        "method": _spec["method"],
        "skill_key": "production.assembly_min_toolmaking_skill",
        "source": (
            f"Workshop-scale overhaul estimate for {_resource}: "
            f"production.repair_{_resource}_* parameters (low confidence)."
        ),
    }


def is_tracked_equipment(resource_type: str) -> bool:
    return str(resource_type) in TRACKED_EQUIPMENT


def equipment_wear_points(resource_type: str) -> float:
    """Wear points per use for a tracked equipment type (with global fallback)."""
    key = f"production.{resource_type}_wear_points_per_use"
    if key in PARAMETERS:
        return float(param(key))
    return float(param("production.equipment_wear_points_per_use"))


def repair_recipe(resource_type: str) -> dict | None:
    spec = REPAIR_RECIPES.get(str(resource_type))
    if spec is None:
        return None
    inputs = []
    for resource, amount_key, unit in spec["inputs"]:
        inputs.append({
            "resource": resource,
            "amount": round(float(param(amount_key)), 6),
            "unit": unit,
            "role": "spare_part",
            "parameter": amount_key,
        })
    elapsed_hours = float(param(spec["elapsed_hours_key"]))
    labor_hours = float(param(spec["labor_hours_key"]))
    skill_min = float(param(spec.get("skill_key", "production.min_toolmaking_skill")))
    return {
        "equipment": str(resource_type),
        "inputs": inputs,
        "elapsed_hours": elapsed_hours,
        "labor_hours": labor_hours,
        "elapsed_minutes": round(elapsed_hours * 60.0, 3),
        "labor_minutes": round(labor_hours * 60.0, 3),
        "action_taken": spec["action_taken"],
        "method": spec["method"],
        "skill": {"toolmaking": skill_min},
        "source": spec["source"],
        "wear_class": EQUIPMENT_WEAR_SPECS.get(str(resource_type)),
        "wear_points_per_use": equipment_wear_points(resource_type),
    }


def _unit_dict(row: EquipmentState) -> dict:
    return {
        "unit_index": int(row.unit_index or 1),
        "condition": round(float(row.condition or 0.0), 3),
        "status": row.status,
        "use_count": int(row.use_count or 0),
        "failure_count": int(row.failure_count or 0),
        "repair_count": int(row.repair_count or 0),
        "acquired_minute": row.acquired_minute,
        "last_used_minute": row.last_used_minute,
        "last_service_minute": row.last_service_minute,
    }


class EquipmentService:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def _rows(self, controller_agent_id: int,
                    resource_type: str) -> list[EquipmentState]:
        rows = list((await self.session.execute(
            select(EquipmentState).where(
                EquipmentState.controller_agent_id == int(controller_agent_id),
                EquipmentState.resource_type == str(resource_type),
            ).order_by(EquipmentState.unit_index, EquipmentState.id)
        )).scalars().all())
        return rows

    async def get_state(self, controller_agent_id: int,
                        resource_type: str,
                        unit_index: int = 1) -> EquipmentState | None:
        return (await self.session.execute(
            select(EquipmentState).where(
                EquipmentState.controller_agent_id == int(controller_agent_id),
                EquipmentState.resource_type == str(resource_type),
                EquipmentState.unit_index == int(unit_index),
            )
        )).scalar_one_or_none()

    async def list_units(self, controller_agent_id: int,
                         resource_type: str) -> list[dict]:
        rows = await self._rows(controller_agent_id, resource_type)
        return [_unit_dict(row) for row in rows]

    async def load_conditions(self, controller_agent_id: int) -> dict[str, dict]:
        rows = list((await self.session.execute(
            select(EquipmentState).where(
                EquipmentState.controller_agent_id == int(controller_agent_id)
            ).order_by(EquipmentState.resource_type, EquipmentState.unit_index,
                       EquipmentState.id)
        )).scalars().all())
        grouped: dict[str, list[EquipmentState]] = {}
        for row in rows:
            grouped.setdefault(row.resource_type, []).append(row)
        critical = float(param("production.equipment_critical_condition"))
        result: dict[str, dict] = {}
        for resource, units in grouped.items():
            units = sorted(units, key=lambda r: (int(r.unit_index or 1), r.id))
            unit_dicts = [_unit_dict(row) for row in units]
            usable = [
                row for row in units
                if row.status != "broken"
                and float(row.condition or 0.0) > critical
            ]
            unusable = [row for row in units if row not in usable]
            needs_repair = bool(units) and not usable
            repair_unit_indices = [
                int(row.unit_index or 1)
                for row in sorted(unusable, key=lambda r: (int(r.unit_index or 1), r.id))
            ]
            if needs_repair:
                target = sorted(unusable, key=lambda r: (int(r.unit_index or 1), r.id))[0]
                repair_unit_index = int(target.unit_index or 1)
                status = "broken"
                condition = float(target.condition or 0.0)
            elif unusable:
                repair_unit_index = None
                status = "degraded"
                best = max(usable, key=lambda r: (float(r.condition or 0.0),
                                                  -int(r.unit_index or 1)))
                condition = float(best.condition or 0.0)
            else:
                repair_unit_index = None
                status = "operational"
                best = max(usable, key=lambda r: (float(r.condition or 0.0),
                                                  -int(r.unit_index or 1)))
                condition = float(best.condition or 0.0)
            result[resource] = {
                "condition": round(condition, 3),
                "status": status,
                "broken": needs_repair,
                "needs_repair": needs_repair,
                "repair_unit_index": repair_unit_index,
                "repair_unit_indices": repair_unit_indices,
                "use_count": sum(int(r.use_count or 0) for r in units),
                "failure_count": sum(int(r.failure_count or 0) for r in units),
                "repair_count": sum(int(r.repair_count or 0) for r in units),
                "units_total": len(units),
                "units_operational": len(usable),
                "units_broken": len(unusable),
                "units": unit_dicts,
            }
        return result

    async def list_states(self, controller_agent_id: int | None = None) -> list[dict]:
        query = select(EquipmentState).order_by(
            EquipmentState.controller_agent_id, EquipmentState.resource_type,
            EquipmentState.unit_index, EquipmentState.id,
        )
        if controller_agent_id is not None:
            query = query.where(
                EquipmentState.controller_agent_id == int(controller_agent_id)
            )
        rows = list((await self.session.execute(query)).scalars().all())
        return [{
            "id": row.id,
            "controller_agent_id": row.controller_agent_id,
            "resource_type": row.resource_type,
            "unit_index": int(row.unit_index or 1),
            "unit_key": f"{row.resource_type}#{int(row.unit_index or 1)}",
            "condition": round(float(row.condition or 0.0), 3),
            "status": row.status,
            "broken": row.status == "broken",
            "use_count": int(row.use_count or 0),
            "failure_count": int(row.failure_count or 0),
            "repair_count": int(row.repair_count or 0),
            "acquired_minute": row.acquired_minute,
            "last_used_minute": row.last_used_minute,
            "last_service_minute": row.last_service_minute,
            "extra_data": row.extra_data or {},
        } for row in rows]

    async def _get_or_create(self, controller_agent_id: int,
                             resource_type: str, minute: int,
                             unit_index: int = 1) -> EquipmentState:
        state = await self.get_state(controller_agent_id, resource_type, unit_index)
        if state is not None:
            return state
        # Equipment already present in inventory from an earlier untracked
        # production/external delivery starts as a functional unit.
        state = EquipmentState(
            controller_agent_id=int(controller_agent_id),
            resource_type=str(resource_type),
            unit_index=int(unit_index),
            condition=float(param("production.equipment_repaired_condition")),
            status="operational",
            acquired_minute=int(minute),
            extra_data={"initialized_lazily": True},
        )
        self.session.add(state)
        await self.session.flush()
        return state

    async def record_produced(self, controller_agent_id: int, resource_type: str,
                              minute: int, goal_id: int | None = None,
                              actor_human_id: int | None = None,
                              operation_id: int | None = None) -> dict | None:
        """Register one newly produced physical equipment unit at full condition."""
        if not is_tracked_equipment(resource_type):
            return None
        rows = await self._rows(controller_agent_id, resource_type)
        next_index = max((int(r.unit_index or 1) for r in rows), default=0) + 1
        state = EquipmentState(
            controller_agent_id=int(controller_agent_id),
            resource_type=str(resource_type),
            unit_index=next_index,
            condition=float(param("production.equipment_repaired_condition")),
            status="operational",
            acquired_minute=int(minute),
            extra_data={
                "produced_minute": int(minute),
                "produced_by_goal_id": goal_id,
                "produced_by_operation_id": operation_id,
                "produced_by_human_id": actor_human_id,
            },
        )
        self.session.add(state)
        await self.session.flush()
        return {
            "resource_type": resource_type,
            "unit_index": next_index,
            "unit_key": f"{resource_type}#{next_index}",
            "condition": round(float(state.condition), 3),
            "status": state.status,
            "units_total": next_index,
        }

    async def apply_use(self, controller_agent_id: int, resource_type: str,
                        minute: int, goal_id: int | None = None,
                        operation_id: int | None = None,
                        process_id: str = "",
                        unit_index: int | None = None) -> dict | None:
        """Apply wear to one operational unit; break it below critical condition."""
        if not is_tracked_equipment(resource_type):
            return None
        rows = await self._rows(controller_agent_id, resource_type)
        if not rows:
            rows = [await self._get_or_create(
                controller_agent_id, resource_type, minute, unit_index or 1
            )]
        critical = float(param("production.equipment_critical_condition"))
        usable = [
            row for row in rows
            if row.status != "broken"
            and float(row.condition or 0.0) > critical
        ]
        if unit_index is not None:
            state = next(
                (row for row in rows
                 if int(row.unit_index or 1) == int(unit_index)), None
            )
            if state is None:
                raise ValueError(
                    f"Equipment unit {resource_type}#{unit_index} not found for "
                    f"controller {controller_agent_id}"
                )
        elif usable:
            # Use the healthiest operational unit; deterministic tie-break by
            # unit index so single-unit behaviour is unchanged.
            state = max(
                usable,
                key=lambda row: (float(row.condition or 0.0),
                                 -int(row.unit_index or 1)),
            )
        else:
            state = sorted(rows, key=lambda row: int(row.unit_index or 1))[0]

        before = float(state.condition or 0.0)
        if state.status == "broken" or before <= critical:
            state.status = "broken"
            state.condition = min(before, critical)
            await self.session.flush()
            return {
                "resource_type": resource_type,
                "unit_index": int(state.unit_index or 1),
                "condition_before": round(before, 3),
                "condition_after": round(float(state.condition), 3),
                "wear": 0.0,
                "status": "broken",
                "broken": True,
                "already_broken": True,
                "units_total": len(rows),
                "units_operational": len(usable),
            }
        wear = equipment_wear_points(resource_type)
        after = max(0.0, before - wear)
        state.condition = after
        state.use_count = int(state.use_count or 0) + 1
        state.last_used_minute = int(minute)
        broke = after <= critical
        if broke:
            state.status = "broken"
            state.failure_count = int(state.failure_count or 0) + 1
            self.session.add(EventLog(
                event_type="equipment_broken",
                agent_id=int(controller_agent_id),
                payload={
                    "resource_type": resource_type,
                    "unit_index": int(state.unit_index or 1),
                    "condition_before": round(before, 3),
                    "condition_after": round(after, 3),
                    "critical_condition": critical,
                    "minute": int(minute),
                    "goal_id": goal_id,
                    "operation_id": operation_id,
                    "process_id": process_id,
                },
            ))
            self.session.add(WorldEvent(
                event_type="equipment_broken",
                sim_minute=int(minute),
                target_agent_id=int(controller_agent_id),
                payload={
                    "resource_type": resource_type,
                    "unit_index": int(state.unit_index or 1),
                    "unit_key": f"{resource_type}#{int(state.unit_index or 1)}",
                    "condition": round(after, 3),
                    "goal_id": goal_id,
                    "process_id": process_id,
                    "message": (
                        f"Equipment '{resource_type}' unit #{int(state.unit_index or 1)} "
                        "broke down and needs repair with spare parts."
                    ),
                },
                wake_controller=True,
                processed=False,
            ))
        await self.session.flush()
        return {
            "resource_type": resource_type,
            "unit_index": int(state.unit_index or 1),
            "unit_key": f"{resource_type}#{int(state.unit_index or 1)}",
            "condition_before": round(before, 3),
            "condition_after": round(after, 3),
            "wear": round(wear, 3),
            "status": state.status,
            "broken": broke,
            "already_broken": False,
            "units_total": len(rows),
            "units_operational": sum(
                1 for row in rows
                if row.status != "broken"
                and float(row.condition or 0.0) > critical
            ),
        }

    async def complete_repair(self, controller_agent_id: int, resource_type: str,
                              minute: int, actor_human_id: int | None = None,
                              goal_id: int | None = None,
                              node_id: int | None = None,
                              consumed_inputs: list[dict] | None = None,
                              unit_index: int | None = None,
                              unit_indices: list[int] | None = None) -> dict:
        rows = await self._rows(controller_agent_id, resource_type)
        critical = float(param("production.equipment_critical_condition"))
        requested: list[int] = []
        if unit_indices is not None:
            requested = sorted({
                int(idx) for idx in unit_indices if int(idx) > 0
            })
            if not requested:
                raise ValueError(
                    f"complete_repair({resource_type}) requires at least one unit_index"
                )
        elif unit_index is not None:
            requested = [int(unit_index)]

        targets: list[EquipmentState] = []
        if not rows:
            for idx in (requested or [1]):
                targets.append(await self._get_or_create(
                    controller_agent_id, resource_type, minute, idx
                ))
        elif requested:
            by_index = {
                int(row.unit_index or 1): row for row in rows
            }
            missing = [idx for idx in requested if idx not in by_index]
            if missing:
                raise ValueError(
                    f"Equipment unit(s) {resource_type}#"
                    f"{','.join(str(x) for x in missing)} not found for "
                    f"controller {controller_agent_id}"
                )
            targets = [by_index[idx] for idx in requested]
        else:
            broken = [
                row for row in rows
                if row.status == "broken"
                or float(row.condition or 0.0) <= critical
            ]
            if broken:
                targets = sorted(broken, key=lambda row: int(row.unit_index or 1))
            else:
                targets = [sorted(rows, key=lambda row: int(row.unit_index or 1))[0]]

        repaired_condition = float(param("production.equipment_repaired_condition"))
        all_indices = [int(state.unit_index or 1) for state in targets]
        repaired_units: list[dict] = []
        for state in targets:
            condition_before = float(state.condition or 0.0)
            state.condition = repaired_condition
            state.status = "operational"
            state.last_service_minute = int(minute)
            state.repair_count = int(state.repair_count or 0) + 1
            repaired_unit = int(state.unit_index or 1)
            extra = dict(state.extra_data or {})
            extra["last_repair"] = {
                "minute": int(minute),
                "unit_index": repaired_unit,
                "group_unit_indices": list(all_indices),
                "goal_id": goal_id,
                "node_id": node_id,
                "actor_human_id": actor_human_id,
                "condition_before": round(condition_before, 3),
                "condition_after": round(repaired_condition, 3),
                "consumed_inputs": list(consumed_inputs or []),
            }
            state.extra_data = extra
            flag_modified(state, "extra_data")
            self.session.add(EventLog(
                event_type="equipment_repaired",
                agent_id=int(controller_agent_id),
                payload={
                    "resource_type": resource_type,
                    "unit_index": repaired_unit,
                    "group_unit_indices": list(all_indices),
                    "condition_before": round(condition_before, 3),
                    "condition_after": round(repaired_condition, 3),
                    "minute": int(minute),
                    "goal_id": goal_id,
                    "node_id": node_id,
                    "actor_human_id": actor_human_id,
                    "consumed_inputs": list(consumed_inputs or []),
                },
            ))
            self.session.add(WorldEvent(
                event_type="equipment_repaired",
                sim_minute=int(minute),
                target_agent_id=int(controller_agent_id),
                payload={
                    "resource_type": resource_type,
                    "unit_index": repaired_unit,
                    "unit_key": f"{resource_type}#{repaired_unit}",
                    "group_unit_indices": list(all_indices),
                    "condition": round(repaired_condition, 3),
                    "goal_id": goal_id,
                    "message": (
                        f"Equipment '{resource_type}' unit #{repaired_unit} repaired "
                        "and operational."
                    ),
                },
                wake_controller=True,
                processed=False,
            ))
            repaired_units.append({
                "unit_index": repaired_unit,
                "condition_before": round(condition_before, 3),
                "condition_after": round(repaired_condition, 3),
                "status": "operational",
                "repair_count": int(state.repair_count or 0),
            })
        await self.session.flush()
        first = repaired_units[0]
        return {
            "resource_type": resource_type,
            "unit_index": first["unit_index"],
            "unit_indices": all_indices,
            "unit_count": len(repaired_units),
            "condition_before": first["condition_before"],
            "condition_after": first["condition_after"],
            "status": "operational",
            "repair_count": first["repair_count"],
            "repaired_units": repaired_units,
        }
