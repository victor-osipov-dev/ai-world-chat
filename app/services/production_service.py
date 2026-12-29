"""Production planning, dependency graphs and verified execution.

This service implements the architecture of the idea plan:

1. A goal request is validated against the nine-section TaskSpec standard.
2. The planner recursively decomposes it through the scientific process
   registry into a directed AND/OR dependency graph. Shared products/processes
   are represented once (a single metallurgy/knapping/gathering system serves
   many consumers), OR alternatives remain in the graph with a documented
   selection, and natural deposits are the bootstrap boundary.
3. Every selected process receives concrete atomic instructions. Incomplete
   instructions block the plan instead of being silently "assumed".
4. A completeness report is derived from the graph AND the live world state;
   research/unknown data and distant logistics remain explicit pending tasks.
5. Execution is performed by the simulator only: actors are selected by real
   competencies, operations consume time/energy, inputs are consumed through
   the ledger, and outputs/byproducts are credited through a provenance-checked
   `production` ledger transaction. Agents cannot declare a product finished.

Scheduling of production across the simulation clock is intentionally left to
the next stage; this module records operation durations and physically updates
the assigned human's energy/hunger, while keeping the clock untouched.
"""
from __future__ import annotations

import heapq
import logging
import math
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.core.atomic_actions import (
    ACTIONS, catalog_summary, expand_action, get_action, validate_operation,
)
from app.core.parameters import get as param
from app.core.process_registry import (
    DEFAULT_REGISTRY, ProcessDefinition, ProcessRegistry,
)
from app.core.task_spec import (
    TaskSpec, TaskSpecError, normalize_verification, validate_goal_request,
)
from app.models.models import (
    Account, Agent, Human, LogisticsShipment, ProductionEdge, ProductionGoal,
    ProductionNode, ProductionOperation, ProductionWorkBlock, Region,
    ResourceDeposit, SimulationState, EventLog, Warehouse, WorldEvent,
)
from app.services.equipment_service import (
    EquipmentService, is_tracked_equipment, repair_recipe,
    resolve_tracked_resource,
)
from app.services.ledger_service import LedgerService, EPS
from app.services.logistics_service import LogisticsError, LogisticsService
from app.services.routine_service import energy_delta_per_hour, hunger_per_hour

logger = logging.getLogger(__name__)

MAX_PLAN_DEPTH = 32
RELATIONS = ("requires", "produces", "uses", "maintains", "transports",
             "controlled_by", "depends_on")


class ProductionError(ValueError):
    pass


def _round(value: float, digits: int = 6) -> float:
    return round(float(value or 0.0), digits)


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return round(2 * r * math.asin(min(1.0, math.sqrt(a))), 1)


# Physical assay models turn a completed research task into measured values with
# explicit uncertainty. A research key without a registered physical model stays
# pending (never guessed).
def assay_measurements(research_key: str, properties: list | tuple) -> dict | None:
    if research_key != "iron_ore_grade":
        return None
    fe = round(float(param("production.iron_ore_fe_fraction")) * 100.0, 2)
    moisture = round(float(param("production.iron_ore_moisture_fraction")) * 100.0, 2)
    gangue = round(max(0.0, 100.0 - fe - moisture), 2)
    uncertainty = float(param("production.ore_assay_uncertainty_percent"))
    values = {
        "fe_percent": fe,
        "gangue_percent": gangue,
        "moisture_percent": moisture,
    }
    measured: dict = {}
    for prop in properties or []:
        prop = str(prop)
        if prop not in values:
            raise ProductionError(
                f"Assay model for '{research_key}' does not define property '{prop}'"
            )
        measured[prop] = {
            "value": values[prop],
            "unit": "percent",
            "uncertainty": uncertainty,
            "method": "field_sampling_and_assay",
        }
    if not measured:
        raise ProductionError(f"Research task '{research_key}' has no properties to measure")
    return {
        "research_key": research_key,
        "method": "field_sampling_and_assay",
        "measurements": measured,
        "uncertainty": uncertainty,
        "uncertainty_unit": "percentage points",
    }


@dataclass
class _Ctx:
    agent: Agent
    humans: list[Human]
    human_ids: list[int]
    home_region: Region | None
    home_region_id: int | None
    stocks: dict[str, float]
    deposits: dict[str, list[dict]]
    regions: dict[int, Region]
    minute: int
    equipment_conditions: dict[str, dict]
    warehouse_region_ids: tuple[int, ...] = ()


class _Planner:
    """In-memory graph builder for one production goal."""

    def __init__(self, ctx: _Ctx, registry: ProcessRegistry, root_spec: TaskSpec):
        self.ctx = ctx
        self.registry = registry
        self.root_spec = root_spec
        route = str((root_spec.result_requirements or {}).get("route") or "").strip().lower()
        self.route_preference = route
        self.nodes: dict[str, dict] = {}
        self.edges: dict[tuple, dict] = {}
        self.stock_alloc: dict[str, float] = {}
        self.edge_order: list[tuple] = []
        self.op_drafts: dict[str, list[dict]] = defaultdict(list)
        self.root_executable_spec: dict | None = None
        self.root_product_key: str | None = None
        self.carts_available = max(
            0, int(math.floor(float(self.ctx.stocks.get("hand_cart", 0.0)) + 1e-9))
        )
        self.carts_allocated = 0
        self.pack_animals_available = max(
            0, int(math.floor(float(self.ctx.stocks.get("pack_animal", 0.0)) + 1e-9))
        )
        self.pack_animals_allocated = 0
        self.logistics_vehicles: dict[str, str] = {}

    # ---------- low-level draft helpers ----------
    def _node(self, key: str, **fields) -> dict:
        if key in self.nodes:
            return self.nodes[key]
        node = {
            "key": key,
            "kind": fields.get("kind", "product"),
            "label": fields.get("label", key),
            "resource_type": fields.get("resource_type"),
            "unit": fields.get("unit"),
            "required_quantity": float(fields.get("required_quantity", 0.0)),
            "status": fields.get("status", "needed"),
            "reusable": bool(fields.get("reusable", False)),
            "region_id": fields.get("region_id"),
            "specification": dict(fields.get("specification") or {}),
            "extra_data": dict(fields.get("extra_data") or {}),
        }
        self.nodes[key] = node
        return node

    def _upsert_edge(self, source_key: str, target_key: str, relation: str,
                     group: str, logic: str, role: str, quantity_delta: float,
                     unit: str, selected: bool = True,
                     extra: dict | None = None) -> dict:
        key = (source_key, target_key, relation, group, role)
        edge = self.edges.get(key)
        if edge is None:
            edge = {
                "source_key": source_key,
                "target_key": target_key,
                "relation": relation,
                "requirement_group": group,
                "group_logic": logic,
                "role": role,
                "quantity": 0.0,
                "unit": unit,
                "selected": bool(selected),
                "extra_data": dict(extra or {}),
            }
            self.edges[key] = edge
            self.edge_order.append(key)
        else:
            if quantity_delta:
                edge["quantity"] = _round(float(edge["quantity"]) + float(quantity_delta), 9)
            if extra:
                edge["extra_data"].update(extra)
        if quantity_delta and edge["quantity"] == 0.0:
            edge["quantity"] = _round(quantity_delta, 9)
        return edge

    # ---------- world-state queries ----------
    def _pick_deposit(self, resource: str) -> dict | None:
        options = [
            d for d in self.ctx.deposits.get(resource, [])
            if float(d["balance"]) > EPS
        ]
        if not options:
            return None
        options.sort(key=lambda d: (0 if d["local"] else 1, d["distance_km"], -d["balance"]))
        return options[0]

    # ---------- reachability (used for OR alternative selection) ----------
    def _can_satisfy(self, resource: str, qty: float, stack: tuple[str, ...],
                     depth: int) -> bool:
        if depth > MAX_PLAN_DEPTH:
            return False
        if resource in stack:
            return False
        if self.ctx.stocks.get(resource, 0.0) >= qty - EPS:
            return True
        for process in self.registry.producing(resource):
            if not process.verified:
                continue
            if self._can_process(process, tuple(stack) + (resource,), depth + 1):
                return True
        return False

    def _prefer_high_tech(self) -> bool:
        return self.route_preference in ("industrial", "high_tech", "modern")

    def _prefer_low_tech(self) -> bool:
        return self.route_preference in ("bootstrap", "low_tech", "manual")

    def _option_tech_level(self, option) -> int:
        producers = [
            process for process in self.registry.producing(option.resource)
            if process.verified
        ]
        return max((int(process.tech_level) for process in producers), default=-1)

    def _ordered_options(self, options) -> list:
        ordered = list(options)
        if self._prefer_high_tech():
            order = sorted(
                range(len(ordered)), key=lambda i: -self._option_tech_level(ordered[i])
            )
            return [ordered[i] for i in order]
        if self._prefer_low_tech():
            order = sorted(
                range(len(ordered)), key=lambda i: self._option_tech_level(ordered[i])
            )
            return [ordered[i] for i in order]
        return ordered

    def _option_reachable(self, option, stack: tuple[str, ...], depth: int) -> bool:
        if option.reusable:
            node = self.nodes.get(f"product:{option.resource}")
            if node is not None:
                e = node["extra_data"]
                if (float(e.get("stock_allocated", 0.0))
                        + float(e.get("planned_output", 0.0))) >= option.amount - EPS:
                    return True
            if self.ctx.stocks.get(option.resource, 0.0) >= option.amount - EPS:
                return True
        return self._can_satisfy(option.resource, option.amount, stack, depth + 1)

    def _can_process(self, process: ProcessDefinition, stack: tuple[str, ...],
                     depth: int) -> bool:
        if depth > MAX_PLAN_DEPTH or not process.verified:
            return False
        if process.research_requirements:
            # Structurally the route exists; research is scheduled as a task
            # and will block execution until resolved.
            pass
        if process.source_deposit is not None:
            return self._pick_deposit(process.primary_output.resource) is not None
        for flow in process.inputs:
            if not self._can_satisfy(flow.resource, flow.amount, stack, depth + 1):
                return False
        for slot in process.equipment:
            checks = [self._option_reachable(opt, stack, depth + 1) for opt in slot.options]
            if slot.logic == "any":
                if not any(checks):
                    return False
            elif not all(checks):
                return False
        return True

    # ---------- graph construction ----------
    def ensure_product(self, resource: str, qty: float, unit: str,
                       stack: tuple[str, ...] = (), note: str = "") -> str:
        qty = float(qty)
        if qty <= 1e-12:
            return f"product:{resource}"
        key = f"product:{resource}"
        node = self.nodes.get(key)
        if node is None:
            node = self._node(
                key, kind="product", label=resource, resource_type=resource,
                unit=unit, status="needed",
                specification={"resource": resource, "unit": unit},
                extra_data={
                    "requested_total": 0.0, "stock_allocated": 0.0,
                    "planned_output": 0.0, "selected_process": None,
                    "blockers": [],
                },
            )
        node["required_quantity"] = _round(node["required_quantity"] + qty, 9)
        node["extra_data"]["requested_total"] = _round(
            node["extra_data"]["requested_total"] + qty, 9
        )
        extra = node["extra_data"]

        # Use existing community stock first.
        need_stock = node["required_quantity"] - extra["stock_allocated"]
        if need_stock > EPS:
            available = max(
                0.0,
                self.ctx.stocks.get(resource, 0.0) - self.stock_alloc.get(resource, 0.0),
            )
            alloc = min(available, need_stock)
            if alloc > EPS:
                extra["stock_allocated"] = _round(extra["stock_allocated"] + alloc, 9)
                self.stock_alloc[resource] = self.stock_alloc.get(resource, 0.0) + alloc

        uncovered = _round(
            node["required_quantity"] - extra["stock_allocated"] - extra["planned_output"], 9
        )
        if uncovered > 1e-7:
            if resource in stack:
                extra["blockers"].append(
                    f"dependency cycle: {resource} would be required to produce itself"
                )
                node["status"] = "blocked"
            else:
                self._plan_production(resource, unit, uncovered, node, stack, note)
        self._refresh_product_status(node)
        return key

    def _refresh_product_status(self, node: dict) -> None:
        extra = node["extra_data"]
        if extra.get("blockers") and not extra.get("selected_process"):
            node["status"] = "blocked"
            return
        pnode = self.nodes.get(extra.get("selected_process_node", ""))
        if pnode is not None:
            if pnode["status"] == "needs_research":
                node["status"] = "needs_research"
            elif pnode["status"] == "blocked":
                node["status"] = "blocked"
            else:
                node["status"] = "planned"
            return
        if extra["stock_allocated"] + EPS >= node["required_quantity"]:
            node["status"] = "available"
        elif extra.get("blockers"):
            node["status"] = "blocked"
        else:
            node["status"] = "needed"

    def _process_blockers(self, process: ProcessDefinition, stack: tuple[str, ...],
                          depth: int) -> list[str]:
        """Human-readable reasons a candidate process is not reachable."""
        if depth > MAX_PLAN_DEPTH:
            return ["maximum decomposition depth exceeded"]
        reasons: list[str] = []
        if process.source_deposit is not None:
            if self._pick_deposit(process.primary_output.resource) is None:
                reasons.append(
                    f"no deposit with remaining stock for '{process.primary_output.resource}'"
                )
            return reasons
        for flow in process.inputs:
            if not self._can_satisfy(flow.resource, flow.amount, stack, depth + 1):
                reasons.append(
                    f"input '{flow.resource}' has no reachable source or forms a "
                    f"dependency cycle"
                )
        for slot in process.equipment:
            checks = [self._option_reachable(opt, stack, depth + 1)
                      for opt in slot.options]
            ok = any(checks) if slot.logic == "any" else all(checks)
            if not ok:
                reasons.append(
                    f"no reachable option for equipment slot '{slot.slot}' "
                    f"({', '.join(o.resource for o in slot.options)})"
                )
        return reasons

    def _plan_production(self, resource: str, unit: str, qty: float,
                         product_node: dict, stack: tuple[str, ...],
                         note: str) -> bool:
        candidates = self.registry.producing(resource)
        verified = [p for p in candidates if p.verified]
        if self._prefer_high_tech():
            verified = sorted(verified, key=lambda p: -int(p.tech_level))
        elif self._prefer_low_tech():
            verified = sorted(verified, key=lambda p: int(p.tech_level))
        if not verified:
            reason = (
                "only unverified hypothesis processes produce this resource"
                if candidates else
                f"no verified process produces '{resource}'"
            )
            product_node["extra_data"]["blockers"].append(reason)
            product_node["status"] = "blocked"
            return False
        new_stack = tuple(stack) + (resource,)
        evaluated: list[tuple[ProcessDefinition, bool]] = []
        chosen = None
        for process in verified:
            reachable = self._can_process(process, new_stack, 1)
            evaluated.append((process, reachable))
            if reachable and chosen is None:
                chosen = process
        alternatives = []
        for process, reachable in evaluated:
            info = {
                "process_id": process.id,
                "name": process.name,
                "tech_level": process.tech_level,
                "reachable": reachable,
                "selected": process is chosen,
            }
            if not reachable:
                info["blockers"] = self._process_blockers(process, new_stack, 1)
            alternatives.append(info)
        product_node["extra_data"]["process_alternatives"] = alternatives
        if chosen is None:
            for process, reachable in evaluated:
                if reachable:
                    continue
                for reason in self._process_blockers(process, new_stack, 1):
                    msg = f"{process.id}: {reason}"
                    if msg not in product_node["extra_data"]["blockers"]:
                        product_node["extra_data"]["blockers"].append(msg)
            if not product_node["extra_data"]["blockers"]:
                product_node["extra_data"]["blockers"].append(
                    f"no acyclic reachable process for '{resource}' "
                    f"(input dependency cycle)"
                )
            product_node["status"] = "blocked"
            return False

        pnode = self._ensure_process_node(chosen, product_node, new_stack)
        if pnode["status"] == "blocked":
            product_node["extra_data"]["blockers"].extend(pnode["extra_data"].get("blockers", []))
            product_node["status"] = "blocked"
            return False

        primary = chosen.primary_output
        delta_batches = qty / float(primary.amount)
        self._add_process_batches(pnode, chosen, delta_batches, product_node, new_stack)
        product_node["extra_data"]["planned_output"] = _round(
            product_node["extra_data"]["planned_output"] + qty, 9
        )
        product_node["extra_data"]["selected_process"] = chosen.id
        product_node["extra_data"]["selected_process_node"] = pnode["key"]
        if pnode["status"] == "blocked":
            product_node["status"] = "blocked"
            return False
        if pnode["status"] == "needs_research":
            product_node["status"] = "needs_research"
        else:
            product_node["status"] = "planned"
        return True

    @staticmethod
    def _unit_mass_kg(flow) -> float:
        if flow.mass_kg is not None and flow.amount:
            return float(flow.mass_kg) / float(flow.amount)
        unit = str(flow.unit or "").lower()
        if unit in ("kg", "liter", "l"):
            return 1.0
        return float(param("logistics.default_unit_mass_kg"))

    def _requested_vehicle(self) -> str | None:
        raw = self._root_requirement(
            "vehicle", "transport_vehicle", "carrier", "logistics_vehicle"
        )
        if raw in (None, ""):
            return None
        token = str(raw).strip().lower().replace("-", "_").replace(" ", "_")
        aliases = {
            "porter": "porter", "walker": "porter", "human": "porter",
            "hand_cart": "hand_cart", "cart": "hand_cart",
            "pack_animal": "pack_animal", "pack": "pack_animal",
            "donkey": "pack_animal", "mule": "pack_animal",
            "animal": "pack_animal",
        }
        vehicle = aliases.get(token)
        if vehicle is None:
            raise ProductionError(
                f"Unknown logistics vehicle '{raw}'; expected porter, "
                "hand_cart or pack_animal"
            )
        return vehicle

    def _vehicle_capacity(self, vehicle: str) -> float:
        if vehicle == "hand_cart":
            return float(param("logistics.hand_cart_capacity_kg"))
        if vehicle == "pack_animal":
            return float(param("logistics.pack_animal_capacity_kg"))
        return float(param("logistics.porter_carry_capacity_kg"))

    def _logistics_vehicle(self, key: str | None,
                           total_mass: float) -> tuple[float, str]:
        porter_cap = float(param("logistics.porter_carry_capacity_kg"))
        explicit = self._requested_vehicle()
        if key is not None and key in self.logistics_vehicles:
            vehicle = self.logistics_vehicles[key]
            if explicit is None and vehicle == "porter" and total_mass > porter_cap + EPS:
                if self.carts_allocated < self.carts_available:
                    vehicle = "hand_cart"
                    self.carts_allocated += 1
                elif self.pack_animals_allocated < self.pack_animals_available:
                    vehicle = "pack_animal"
                    self.pack_animals_allocated += 1
                self.logistics_vehicles[key] = vehicle
            return self._vehicle_capacity(vehicle), vehicle
        if explicit is not None:
            vehicle = explicit
            if vehicle == "hand_cart":
                if self.carts_allocated >= self.carts_available:
                    raise ProductionError(
                        "Requested vehicle 'hand_cart' but no community hand "
                        "cart is available in stock"
                    )
                self.carts_allocated += 1
            elif vehicle == "pack_animal":
                if self.pack_animals_allocated >= self.pack_animals_available:
                    raise ProductionError(
                        "Requested vehicle 'pack_animal' but no community pack "
                        "animal is available in stock"
                    )
                self.pack_animals_allocated += 1
        elif total_mass <= porter_cap + EPS:
            vehicle = "porter"
        elif self.carts_allocated < self.carts_available:
            vehicle = "hand_cart"
            self.carts_allocated += 1
        elif self.pack_animals_allocated < self.pack_animals_available:
            vehicle = "pack_animal"
            self.pack_animals_allocated += 1
        else:
            vehicle = "porter"
        if key is not None:
            self.logistics_vehicles[key] = vehicle
        return self._vehicle_capacity(vehicle), vehicle

    def _root_requirement(self, *names):
        reqs = {
            str(k).strip().lower(): v
            for k, v in (self.root_spec.result_requirements or {}).items()
        }
        for name in names:
            if name in reqs and reqs[name] not in (None, ""):
                return reqs[name]
        return None

    @staticmethod
    def _requirement_bool(value) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return value != 0
        if isinstance(value, str):
            return value.strip().lower() in (
                "1", "true", "yes", "on", "staged", "staging", "multi_leg",
                "multi-leg", "relay",
            )
        return False

    def _staging_region_id(self, ref) -> int:
        if isinstance(ref, int) and not isinstance(ref, bool):
            rid = ref
        else:
            raw = str(ref).strip()
            if not raw:
                raise ProductionError("Staging waypoint region cannot be empty")
            if raw.isdigit():
                rid = int(raw)
            else:
                matches = [
                    region_id for region_id, region in self.ctx.regions.items()
                    if (str(region.code or "").lower() == raw.lower()
                        or str(region.name or "").lower() == raw.lower())
                ]
                if not matches:
                    raise ProductionError(
                        f"Unknown staging waypoint region '{raw}'"
                    )
                rid = sorted(matches)[0]
        if int(rid) not in self.ctx.regions:
            raise ProductionError(
                f"Unknown staging waypoint region id {rid}"
            )
        return int(rid)

    def _logistics_route_regions(self, origin_id: int,
                                 home_id: int | None) -> list[int]:
        """Choose the real-region path for a cargo movement.

        Default: direct origin -> home. Requirements can request staged
        multi-leg delivery:
        - ``via=<region code[,code...]>`` forces explicit intermediate
          warehouse region(s);
        - ``staging=true``/``multi_leg=true`` routes through the controller's
          existing regional warehouses (at least one intermediate stop),
          optionally constrained by ``max_leg_km``; if no staging path exists
          it falls back to the direct route.
        Leg distances are real great-circle distances between region coords.
        """
        if home_id is None or int(origin_id) == int(home_id):
            return [int(origin_id)] if home_id is None else [int(origin_id), int(home_id)]
        origin_id, home_id = int(origin_id), int(home_id)
        via_raw = self._root_requirement(
            "via", "staging_via", "waypoints", "waypoint", "logistics_via"
        )
        if via_raw not in (None, ""):
            refs = (list(via_raw) if isinstance(via_raw, (list, tuple))
                    else [part.strip() for part in
                          str(via_raw).replace(";", ",").split(",")
                          if part.strip()])
            waypoints: list[int] = []
            for ref in refs:
                rid = self._staging_region_id(ref)
                if rid == home_id:
                    raise ProductionError(
                        "Staging waypoint cannot be the destination region"
                    )
                if rid == origin_id:
                    continue
                if rid not in waypoints:
                    waypoints.append(rid)
            return [origin_id, *waypoints, home_id]

        staging = self._requirement_bool(self._root_requirement(
            "staging", "multi_leg", "logistics_staging", "logistics_multi_leg"
        ))
        if not staging:
            return [origin_id, home_id]
        max_leg_raw = self._root_requirement(
            "max_leg_km", "logistics_max_leg_km"
        )
        max_leg: float | None = None
        if max_leg_raw not in (None, ""):
            try:
                max_leg = float(max_leg_raw)
            except (TypeError, ValueError) as exc:
                raise ProductionError(
                    f"max_leg_km must be a positive number, got {max_leg_raw!r}"
                ) from exc
            if max_leg <= 0:
                raise ProductionError("max_leg_km must be positive")
        candidates = [
            rid for rid in sorted(self.ctx.warehouse_region_ids)
            if rid not in (origin_id, home_id) and rid in self.ctx.regions
        ]
        if not candidates:
            return [origin_id, home_id]
        nodes = [origin_id, *candidates, home_id]

        def leg_km(a: int, b: int) -> float:
            ra, rb = self.ctx.regions[a], self.ctx.regions[b]
            return float(_haversine_km(ra.lat, ra.lon, rb.lat, rb.lon))

        def edge_cost(a: int, b: int) -> float:
            # Terrain-weighted route cost: raw great-circle distance times the
            # registered land-cover/relief proxy of both endpoint regions.
            from app.services.terrain_service import region_terrain_factor
            ra, rb = self.ctx.regions[a], self.ctx.regions[b]
            factor = (region_terrain_factor(ra) + region_terrain_factor(rb)) / 2.0
            return leg_km(a, b) * factor

        # Shortest terrain-weighted path with at least one intermediate
        # warehouse region.
        best: dict[tuple[int, int], float] = {(origin_id, 0): 0.0}
        prev: dict[tuple[int, int], tuple[int, int]] = {}
        queue: list[tuple[float, int, int]] = [(0.0, origin_id, 0)]
        found: tuple[int, int] | None = None
        while queue:
            dist, node, used = heapq.heappop(queue)
            if dist > best.get((node, used), float("inf")) + 1e-9:
                continue
            if node == home_id and used:
                found = (home_id, 1)
                break
            for nxt in nodes:
                if nxt == node or nxt == origin_id:
                    continue
                if node == origin_id and nxt == home_id:
                    continue  # staging requested: require a real waypoint
                raw_edge = leg_km(node, nxt)
                if max_leg is not None and raw_edge > max_leg + 1e-9:
                    continue
                edge = edge_cost(node, nxt)
                nused = 1 if (used or nxt not in (origin_id, home_id)) else 0
                if nxt == home_id and not nused:
                    continue
                nd = round(dist + edge, 6)
                key = (nxt, nused)
                if nd + 1e-9 < best.get(key, float("inf")):
                    best[key] = nd
                    prev[key] = (node, used)
                    heapq.heappush(queue, (nd, nxt, nused))
        if found is None:
            return [origin_id, home_id]
        state_path = [found]
        while state_path[-1] in prev:
            state_path.append(prev[state_path[-1]])
        return [node for node, _ in reversed(state_path)]

    def _logistics_legs(self, route: list[int], dep: dict,
                        home_id: int | None) -> list[tuple[int, int, float]]:
        if (len(route) == 2 and int(route[0]) == int(dep["region_id"])
                and home_id is not None and int(route[1]) == int(home_id)):
            return [(
                int(route[0]), int(route[1]),
                round(float(dep["distance_km"]), 3),
            )]
        legs = []
        for from_id, to_id in zip(route, route[1:]):
            ra = self.ctx.regions.get(int(from_id))
            rb = self.ctx.regions.get(int(to_id))
            if ra is None or rb is None:
                raise ProductionError(
                    f"Route references unknown region {from_id}->{to_id}"
                )
            legs.append((
                int(from_id), int(to_id),
                round(float(_haversine_km(ra.lat, ra.lon, rb.lat, rb.lon)), 3),
            ))
        return legs

    def _logistics_task_spec(self, process: ProcessDefinition, dep: dict,
                             qty: float, logistics_key: str | None = None) -> dict:
        primary = process.primary_output
        home_id = self.ctx.home_region_id
        origin = self.ctx.regions.get(dep["region_id"])
        home = self.ctx.regions.get(home_id) if home_id else None
        qty = round(float(qty), 9)
        mass_per_unit = self._unit_mass_kg(primary)
        total_mass = round(qty * mass_per_unit, 6)
        capacity, vehicle = self._logistics_vehicle(logistics_key, total_mass)
        if capacity <= 0:
            capacity = float(param("logistics.porter_carry_capacity_kg"))
        # Split cargo into loads that fit the selected carrier capacity.
        amounts: list[float] = []
        remaining = qty
        guard = 0
        while remaining > 1e-7:
            guard += 1
            if guard > 10000:
                raise ProductionError("Logistics cargo needs more than 10000 trips")
            max_qty = capacity / mass_per_unit if mass_per_unit > 1e-12 else remaining
            amount = min(remaining, max_qty)
            if remaining - amount <= 1e-7:
                amount = remaining
            amount = round(amount, 9)
            if amount <= 0:
                break
            amounts.append(amount)
            remaining = round(remaining - amount, 9)
            if amount >= qty:
                break
        if not amounts:
            amounts = [qty]
        elif remaining > 1e-9:
            amounts[-1] = round(amounts[-1] + remaining, 9)
        trips_total = len(amounts)
        route = self._logistics_route_regions(int(dep["region_id"]), home_id)
        legs = self._logistics_legs(route, dep, home_id)
        legs_total = len(legs)
        staging = legs_total > 1
        route_id = (
            f"{logistics_key or primary.resource}|"
            + ">".join(str(rid) for rid in route)
        )[:200]
        waypoint_ids = route[1:-1]
        max_leg_raw = self._root_requirement(
            "max_leg_km", "logistics_max_leg_km"
        )
        if (max_leg_raw not in (None, "") and staging
                and self._root_requirement("via", "staging_via", "waypoints",
                                           "waypoint", "logistics_via")):
            try:
                max_leg = float(max_leg_raw)
            except (TypeError, ValueError) as exc:
                raise ProductionError(
                    f"max_leg_km must be a positive number, got {max_leg_raw!r}"
                ) from exc
            for _, _, dist in legs:
                if dist > max_leg + 1e-6:
                    raise ProductionError(
                        f"Staging leg distance {dist} km exceeds max_leg_km={max_leg}"
                    )
        mode = ("hand_cart with porter" if vehicle == "hand_cart"
                else ("pack animal with teamster" if vehicle == "pack_animal"
                      else "walking and manual carrying over unpaved terrain"))
        pack_feed = (float(param("logistics.pack_animal_feed_kg_per_trip"))
                     if vehicle == "pack_animal" else 0.0)
        from app.services.terrain_service import route_terrain_for_path
        terrain_meta = route_terrain_for_path(legs, self.ctx.regions)
        terrain_legs = terrain_meta["legs"]
        ops = []
        seq = 0
        for idx, amount in enumerate(amounts, start=1):
            load_mass = round(amount * mass_per_unit, 6)
            for leg_idx, ((from_id, to_id, leg_dist), terrain_leg) in enumerate(
                zip(legs, terrain_legs), start=1
            ):
                seq += 1
                ops.append({
                    "seq": seq, "action": "transport_material",
                    "parameters": {
                        "resource": primary.resource, "amount": amount,
                        "unit": primary.unit,
                        "from_region_id": from_id, "to_region_id": to_id,
                        "distance_km": leg_dist,
                        "round_trip_distance_km": round(2.0 * leg_dist, 3),
                        "deposit_id": dep["deposit_id"],
                        "trip_number": idx, "trips_total": trips_total,
                        "leg_index": leg_idx, "legs_total": legs_total,
                        "route_id": route_id,
                        "route_regions": list(route),
                        "staging": staging,
                        "waypoint_region_id": (
                            to_id if leg_idx < legs_total else None
                        ),
                        "final_destination_region_id": home_id,
                        "source_warehouse_required": leg_idx > 1,
                        "load_mass_kg": load_mass,
                        "mass_per_unit_kg": round(mass_per_unit, 9),
                        "capacity_kg": round(capacity, 6),
                        "vehicle_resource": vehicle,
                        "transport_mode": mode,
                        "terrain_factor": terrain_leg["terrain_factor"],
                        "terrain_classes": terrain_leg["terrain_classes"],
                        "route_terrain_factor": terrain_meta[
                            "route_terrain_factor"
                        ],
                        "feed_resource": "grain" if pack_feed > 0 else None,
                        "feed_kg_per_trip": round(pack_feed, 6),
                        "porter_carry_capacity_kg": float(
                            param("logistics.porter_carry_capacity_kg")
                        ),
                    },
                    "verification": (
                        f"trip {idx}/{trips_total} leg {leg_idx}/{legs_total}: "
                        "delivered quantity counted at destination warehouse"
                    ),
                })
        route_label = " -> ".join(
            (self.ctx.regions[rid].name if rid in self.ctx.regions
             else str(rid)) for rid in route
        )
        spec = TaskSpec(
            goal=(f"Transport {qty} {primary.unit} ({total_mass:g} kg) of "
                  f"{primary.resource} in {trips_total} trip(s) x {legs_total} "
                  f"leg(s) with {vehicle} along {route_label}"
                  + (f" via {len(waypoint_ids)} staging warehouse(s)"
                     if staging else "")),
            result_requirements={
                "output_resource": primary.resource, "quantity": qty,
                "unit": primary.unit, "delivered_to_region_id": home_id,
                "tolerance": "exact counted quantity",
                "trip_count": trips_total,
                "leg_count": legs_total,
                "route_regions": list(route),
                "waypoint_region_ids": list(waypoint_ids),
                "staging": staging,
                "total_mass_kg": total_mass,
                "capacity_kg": round(capacity, 6),
                "vehicle_resource": vehicle,
                **(
                    {
                        "feed_resource": "grain",
                        "feed_kg_per_trip": round(pack_feed, 6),
                        "total_feed_kg": round(pack_feed * trips_total, 6),
                    } if pack_feed > 0 else {}
                ),
            },
            inputs=[{"resource": primary.resource, "quantity": qty,
                     "unit": primary.unit, "at_region_id": dep["region_id"],
                     "mass_kg": total_mass}],
            preconditions=[
                f"stock at origin deposit {dep['deposit_id']} covers {qty} {primary.unit}",
                "route between regions is passable",
                f"carrier '{vehicle}' capacity {capacity:g} kg covers each trip load",
                *(
                    [f"pack animals are rested/operational and {pack_feed:g} kg "
                     "grain feed is available per trip"]
                    if pack_feed > 0 else []
                ),
                *(
                    ["staging warehouses at waypoint regions receive and hold cargo between legs"]
                    if staging else []
                ),
            ],
            operations=ops,
            actors=[{"role": "transporter", "region_id": home_id}],
            physical_constraints={
                "distance_km": dep["distance_km"],
                "route_distance_km": round(
                    sum(dist for _, _, dist in legs), 3
                ),
                "leg_count": legs_total,
                "route_regions": list(route),
                "waypoint_region_ids": list(waypoint_ids),
                "staging": staging,
                "mode": mode,
                "vehicle_resource": vehicle,
                "porter_carry_capacity_kg": float(
                    param("logistics.porter_carry_capacity_kg")
                ),
                "capacity_kg": round(capacity, 6),
                "total_mass_kg": total_mass,
                "trip_count": trips_total,
                "operation_count": len(ops),
                "route_terrain_factor": terrain_meta["route_terrain_factor"],
                "leg_terrain": [
                    {
                        "from_region_id": leg["from_region_id"],
                        "to_region_id": leg["to_region_id"],
                        "terrain_factor": leg["terrain_factor"],
                        "terrain_classes": leg["terrain_classes"],
                    }
                    for leg in terrain_legs
                ],
                **(
                    {
                        "feed_resource": "grain",
                        "feed_kg_per_trip": round(pack_feed, 6),
                        "total_feed_kg": round(pack_feed * trips_total, 6),
                    } if pack_feed > 0 else {}
                ),
            },
            outputs=[{"resource": primary.resource, "quantity": qty,
                      "unit": primary.unit, "region_id": home_id}],
            verification=[{"criterion": "delivered_quantity_matches_request",
                           "method": "count_at_destination_warehouse"}],
        )
        spec.validate_executable()
        return spec.to_dict()

    def _research_task_spec(self, req: dict, process: ProcessDefinition) -> dict:
        key = str(req.get("key") or "unknown_property")
        method = str(req.get("method") or "field_observation_and_assay")
        subject = str(req.get("subject") or process.primary_output.resource)
        properties = list(req.get("parameters_to_measure") or [key])
        action_params = {
            "subject": subject, "method": method,
            "parameters_to_measure": properties,
        }
        missing = validate_operation("research_assay", action_params)
        if missing:
            raise ProductionError(
                f"Research task for {process.id} has incomplete atomic instruction: {missing}"
            )
        steps = expand_action("research_assay", "fine", action_params)
        spec = TaskSpec(
            goal=str(req.get("description") or
                     f"Investigate {subject}: determine {', '.join(properties)}"),
            result_requirements={
                "output_resource": f"knowledge:{key}", "quantity": 1.0,
                "unit": "property", "property": key, "uncertainty_required": True,
            },
            inputs=[{"subject": subject, "process_id": process.id,
                     "method": method, "properties": properties}],
            preconditions=["access to the deposit/site is possible",
                           "method and instruments are defined"],
            operations=[{
                "seq": i + 1, "step": s["step"], "action": "research_assay",
                "parameters": action_params,
                "verification": "measured property with explicit uncertainty recorded",
            } for i, s in enumerate(steps)],
            actors=[{"role": "investigator", "competence": "observation/analysis"}],
            physical_constraints={
                "method": method, "site_access": "field visit to deposit/region",
                "parameters_to_measure": properties,
            },
            outputs=[{"knowledge_property": key, "status": "unmeasured",
                      "subject": subject}],
            verification=[{"criterion": f"{key} measured with uncertainty",
                           "method": method}],
        )
        spec.validate_executable()
        return spec.to_dict()

    def _busy_research(self, process: ProcessDefinition, pnode: dict) -> list[str]:
        keys = []
        for idx, req in enumerate(process.research_requirements):
            key = f"research:{process.id}:{req.get('key', idx)}"
            self._node(
                key, kind="research",
                label=str(req.get("description") or
                          f"Investigate {req.get('key', 'unknown')} for {process.name}"),
                resource_type=process.primary_output.resource, unit=None,
                status="needed",
                specification={
                    "research_requirement": req,
                    "task_spec": self._research_task_spec(req, process),
                },
                extra_data={"process_id": process.id, "key": req.get("key")},
            )
            keys.append(key)
        return keys

    def _equipment_needs_repair(self, resource: str,
                                process_id: str | None = None) -> bool:
        canonical = resolve_tracked_resource(resource, process_id)
        state = self.ctx.equipment_conditions.get(str(canonical))
        if state is None or repair_recipe(canonical) is None:
            return False
        if "needs_repair" in state:
            return bool(state.get("needs_repair"))
        critical = float(param("production.equipment_critical_condition"))
        return bool(state.get("broken") or float(state.get("condition", 100.0))
                    <= critical)

    def _repair_unit_index(self, resource: str,
                           process_id: str | None = None) -> int:
        canonical = resolve_tracked_resource(resource, process_id)
        state = self.ctx.equipment_conditions.get(str(canonical)) or {}
        target = state.get("repair_unit_index")
        return int(target) if target is not None else 1

    def _repair_unit_indices(self, resource: str,
                             process_id: str | None = None) -> list[int]:
        canonical = resolve_tracked_resource(resource, process_id)
        state = self.ctx.equipment_conditions.get(str(canonical)) or {}
        raw = state.get("repair_unit_indices")
        if raw:
            indices = sorted({int(x) for x in raw if int(x) > 0})
            if indices:
                return indices
        return [self._repair_unit_index(canonical)]

    def _ensure_logistics_repair_dependency(self, lnode: dict,
                                            stack: tuple[str, ...]) -> None:
        constraints = (
            (lnode.get("specification") or {})
            .get("task_spec", {})
            .get("physical_constraints", {})
        )
        vehicle = str(constraints.get("vehicle_resource") or "")
        if (vehicle in ("hand_cart", "pack_animal")
                and self._equipment_needs_repair(vehicle)):
            repair_key = self._ensure_repair_task(
                vehicle, stack,
                unit_indices=self._repair_unit_indices(vehicle),
            )
            self._upsert_edge(
                lnode["key"], repair_key, "depends_on",
                f"repair:{vehicle}", "all", "repair", 1.0, "task",
                True, {"equipment": vehicle},
            )

    def _ensure_reusable_equipment(self, option, stack: tuple[str, ...]) -> str:
        key = f"product:{option.resource}"
        node = self.nodes.get(key)
        if node is not None:
            extra = node["extra_data"]
            if (float(extra.get("stock_allocated", 0.0))
                    + float(extra.get("planned_output", 0.0))) >= option.amount - EPS:
                return key
        return self.ensure_product(option.resource, option.amount, option.unit,
                                   stack=stack, note="reusable_equipment")

    def _ensure_process_node(self, process: ProcessDefinition, product_node: dict,
                             stack: tuple[str, ...]) -> dict:
        pkey = f"process:{process.id}"
        pnode = self.nodes.get(pkey)
        if pnode is not None:
            return pnode
        pnode = self._node(
            pkey, kind="process", label=process.name, status="planned",
            resource_type=process.primary_output.resource,
            unit=process.primary_output.unit,
            specification={
                "process_id": process.id, "process": process.as_dict(),
                "skill": dict(process.skill), "constraints": dict(process.constraints),
            },
            extra_data={
                "process_id": process.id, "batches": 0.0,
                "deposit_id": None, "deposit_required": 0.0,
                "equipment_plan": [], "blockers": [],
                "research_keys": [],
            },
        )
        extra = pnode["extra_data"]
        # Byproduct nodes make outputs visible in the graph.
        for flow in process.outputs[1:]:
            bkey = f"product:{flow.resource}"
            bnode = self.nodes.get(bkey)
            if bnode is None:
                bnode = self._node(
                    bkey, kind="product", label=flow.resource,
                    resource_type=flow.resource, unit=flow.unit,
                    required_quantity=0.0, status="byproduct",
                    specification={"resource": flow.resource, "unit": flow.unit,
                                   "byproduct_of": process.id},
                    extra_data={"requested_total": 0.0, "stock_allocated": 0.0,
                                "planned_output": 0.0, "selected_process": None,
                                "blockers": [], "byproduct": True},
                )
            edge_extra = bnode["extra_data"]
            if edge_extra.get("byproduct") is None:
                edge_extra["byproduct"] = True

        # Natural source deposit (bootstrap boundary).
        if process.source_deposit is not None:
            resource = process.primary_output.resource
            dep = self._pick_deposit(resource)
            if dep is None:
                extra["blockers"].append(
                    f"no deposit with remaining stock for '{resource}'"
                )
                pnode["status"] = "blocked"
            else:
                extra["deposit_id"] = dep["deposit_id"]
                rkey = f"deposit:{dep['deposit_id']}:{resource}"
                rnode = self._node(
                    rkey, kind="resource",
                    label=f"{resource} stock: {dep['name']}",
                    resource_type=resource, unit=dep["unit"],
                    status="available" if dep["local"] else "needs_logistics",
                    region_id=dep["region_id"],
                    specification={
                        "deposit_id": dep["deposit_id"], "name": dep["name"],
                        "region_id": dep["region_id"], "unit": dep["unit"],
                        "source": dep["source"], "real_world_place": dep["place"],
                        "local": dep["local"], "distance_km": dep["distance_km"],
                    },
                    extra_data={
                        "deposit_id": dep["deposit_id"],
                        "balance_at_plan": dep["balance"],
                        "local": dep["local"],
                        "origin_region_id": dep["region_id"],
                        "distance_km": dep["distance_km"],
                    },
                )
                if not dep["local"] and self.ctx.home_region_id is not None:
                    lkey = (f"logistics:{resource}:{dep['region_id']}->"
                            f"{self.ctx.home_region_id}")
                    qty_hint = process.primary_output.amount
                    lnode = self._node(
                        lkey, kind="logistics",
                        label=(f"Transport {resource} from region "
                               f"{dep['region_id']} to region {self.ctx.home_region_id}"),
                        resource_type=resource, unit=process.primary_output.unit,
                        status="planned", region_id=self.ctx.home_region_id,
                        specification={
                            "task_spec": self._logistics_task_spec(
                                process, dep, qty_hint, logistics_key=lkey
                            ),
                            "resource": resource,
                            "origin_region_id": dep["region_id"],
                            "destination_region_id": self.ctx.home_region_id,
                            "distance_km": dep["distance_km"],
                        },
                        extra_data={
                            "origin_region_id": dep["region_id"],
                            "destination_region_id": self.ctx.home_region_id,
                            "distance_km": dep["distance_km"],
                            "deposit_id": dep["deposit_id"],
                        },
                    )
                    extra["logistics_key"] = lkey
                    extra["logistics_origin"] = dep["region_id"]
                    self._ensure_logistics_repair_dependency(lnode, stack)

        # Equipment slots with documented OR alternatives.
        for slot in process.equipment:
            evaluations = []
            chosen = None
            for option in self._ordered_options(slot.options):
                reachable = self._option_reachable(option, stack, 1)
                evaluations.append((option, reachable))
                if reachable and chosen is None:
                    chosen = option
            plan_entry = {"slot": slot.slot, "logic": slot.logic, "options": []}
            if chosen is None:
                extra["blockers"].append(
                    f"no reachable option for equipment slot '{slot.slot}'"
                )
                if pnode["status"] != "blocked":
                    pnode["status"] = "blocked"
            for option, reachable in evaluations:
                selected = option is chosen
                target_key = None
                if selected:
                    if option.reusable:
                        target_key = self._ensure_reusable_equipment(option, stack)
                        canonical = resolve_tracked_resource(
                            option.resource, process.id
                        )
                        if self._equipment_needs_repair(canonical):
                            repair_key = self._ensure_repair_task(
                                canonical, stack,
                                unit_indices=self._repair_unit_indices(canonical),
                            )
                            self._upsert_edge(
                                pnode["key"], repair_key, "depends_on",
                                f"repair:{canonical}", "all", "repair",
                                1.0, "task", True,
                                {"equipment": canonical,
                                 "source_resource": option.resource},
                            )
                    else:
                        # Created when the first batch is added below.
                        target_key = None
                else:
                    alt_key = f"product:{option.resource}"
                    if alt_key not in self.nodes:
                        self._node(
                            alt_key, kind="product", label=option.resource,
                            resource_type=option.resource, unit=option.unit,
                            status="rejected",
                            specification={"resource": option.resource,
                                           "unit": option.unit,
                                           "rejected_alternative_for": process.id},
                            extra_data={
                                "requested_total": 0.0, "stock_allocated": 0.0,
                                "planned_output": 0.0, "selected_process": None,
                                "blockers": [],
                                "rejected_reason": "no reachable source in current world state",
                            },
                        )
                    target_key = alt_key
                plan_entry["options"].append({
                    "option": option.as_dict(),
                    "selected": selected,
                    "reachable": reachable,
                    "target_key": target_key,
                })
            extra["equipment_plan"].append(plan_entry)

        # Unknown data becomes an explicit research task, never a guess.
        if process.research_requirements:
            extra["research_keys"] = self._busy_research(process, pnode)
            for idx, req in enumerate(process.research_requirements):
                rkey = f"research:{process.id}:{req.get('key', idx)}"
                self._upsert_edge(
                    pnode["key"], rkey, "depends_on", f"research:{rkey}",
                    "all", "research", 1.0, "task", True,
                    {"process_id": process.id,
                     "requirement": req.get("key")},
                )
            if pnode["status"] != "blocked":
                pnode["status"] = "needs_research"
        return pnode

    def _add_process_batches(self, pnode: dict, process: ProcessDefinition,
                             delta_batches: float, product_node: dict,
                             stack: tuple[str, ...]) -> None:
        extra = pnode["extra_data"]
        extra["batches"] = _round(extra["batches"] + delta_batches, 9)
        primary = process.primary_output

        # Material inputs (AND requirements).
        for flow in process.inputs:
            qty = flow.amount * delta_batches
            target = self.ensure_product(
                flow.resource, qty, flow.unit, stack=stack,
                note=f"input of {process.id}",
            )
            self._upsert_edge(
                pnode["key"], target, "requires",
                f"input:{flow.resource}", "all", "input", qty, flow.unit, True,
                {
                    "process_id": process.id,
                    "mass_kg_per_batch": flow.mass_kg,
                    "base_amount_per_batch": flow.amount,
                },
            )

        # Natural deposit source (extraction processes).
        if process.source_deposit is not None and extra.get("deposit_id") is not None:
            resource = primary.resource
            qty = primary.amount * delta_batches
            extra["deposit_required"] = _round(extra["deposit_required"] + qty, 9)
            rkey = f"deposit:{extra['deposit_id']}:{resource}"
            rnode = self.nodes.get(rkey)
            if rnode is not None:
                rnode["required_quantity"] = _round(rnode["required_quantity"] + qty, 9)
                balance = float(rnode["extra_data"].get("balance_at_plan", 0.0))
                if extra["deposit_required"] > balance + 1e-6:
                    msg = (f"deposit stock insufficient: need {_round(extra['deposit_required'], 4)} "
                           f"{process.source_deposit['unit']} of {resource}, "
                           f"available {balance}")
                    if msg not in extra["blockers"]:
                        extra["blockers"].append(msg)
                    pnode["status"] = "blocked"
            self._upsert_edge(
                pnode["key"], rkey, "requires", "input:source_deposit",
                "all", "raw_stock", qty, process.source_deposit["unit"], True,
                {
                    "deposit_id": extra["deposit_id"],
                    "local": bool(rnode["extra_data"].get("local")) if rnode else True,
                },
            )
            if extra.get("logistics_key"):
                lkey = extra["logistics_key"]
                # Logistics transports the extracted output: extraction happens
                # first at the origin, then the logistics trip, then downstream
                # consumers (tracked in the operation dependency graph).
                self._upsert_edge(
                    lkey, pnode["key"], "depends_on",
                    f"logistics:origin:{resource}", "all", "logistics", qty,
                    process.source_deposit["unit"], True,
                    {
                        "origin_region_id": extra.get("logistics_origin"),
                        "destination_region_id": self.ctx.home_region_id,
                    },
                )
                # Update the logistics task spec with total amount needed.
                lnode = self.nodes.get(lkey)
                if lnode is not None:
                    lnode["required_quantity"] = _round(
                        lnode["required_quantity"] + qty, 9
                    )
                    dep_snapshot = None
                    for d in self.ctx.deposits.get(resource, []):
                        if d["deposit_id"] == extra["deposit_id"]:
                            dep_snapshot = d
                            break
                    if dep_snapshot is not None:
                        lnode["specification"]["task_spec"] = self._logistics_task_spec(
                            process, dep_snapshot, extra["deposit_required"],
                            logistics_key=lkey,
                        )
                        self._ensure_logistics_repair_dependency(lnode, stack)
                self._upsert_edge(
                    lkey, product_node["key"], "transports", "delivery", "all",
                    "logistics", qty,
                    process.source_deposit["unit"], True,
                    {"resource": resource},
                )

        # Equipment options: selected reusable checked once, consumed scaled.
        for entry in extra.get("equipment_plan", []):
            for opt_entry in entry["options"]:
                if not opt_entry["selected"]:
                    tkey = opt_entry.get("target_key")
                    if tkey:
                        option = opt_entry["option"]
                        self._upsert_edge(
                            pnode["key"], tkey, "uses",
                            f"equipment:{entry['slot']}", "any",
                            "equipment_rejected", 0.0, option["unit"], False,
                            {
                                "process_id": process.id,
                                "reason": "no reachable source in current world state",
                                "alternative_resource": option["resource"],
                            },
                        )
                    continue
                option = opt_entry["option"]
                if option["reusable"]:
                    tkey = opt_entry.get("target_key") or f"product:{option['resource']}"
                    self._upsert_edge(
                        pnode["key"], tkey, "uses",
                        f"equipment:{entry['slot']}", "any", "equipment_reusable",
                        option["amount"] if extra["batches"] == delta_batches else 0.0,
                        option["unit"], True,
                        {"process_id": process.id, "reusable": True,
                         "consumed": False},
                    )
                else:
                    qty = option["amount"] * delta_batches
                    target = self.ensure_product(
                        option["resource"], qty, option["unit"], stack=stack,
                        note=f"consumable tool of {process.id}",
                    )
                    opt_entry["target_key"] = target
                    self._upsert_edge(
                        pnode["key"], target, "uses",
                        f"equipment:{entry['slot']}", "any",
                        "equipment_consumed", qty, option["unit"], True,
                        {"process_id": process.id, "reusable": False,
                         "consumed": True, "base_amount_per_batch": option["amount"]},
                    )

    # ---------- operations, task specs, finalization ----------
    def _scaled_flows(self, process: ProcessDefinition, batches: float) -> list[dict]:
        return [{
            "resource": f.resource,
            "amount": _round(f.amount * batches, 9),
            "unit": f.unit,
            "mass_kg": _round((f.mass_kg or 0.0) * batches, 9),
            "role": f.role,
        } for f in process.outputs]

    def _materialize_operations(self, pnode: dict, process: ProcessDefinition) -> list[dict]:
        key = pnode["key"]
        if key in self.op_drafts:
            return self.op_drafts[key]
        extra = pnode["extra_data"]
        batches = float(extra.get("batches", 0.0))
        primary = process.primary_output
        if batches <= 0:
            return []
        scaled_inputs = [{
            "resource": f.resource, "amount": _round(f.amount * batches, 9),
            "unit": f.unit, "mass_kg": _round((f.mass_kg or 0.0) * batches, 9),
            "role": "input",
        } for f in process.inputs]
        # add consumed tools as inputs
        equipment_reusable = []
        tool_names = []
        for entry in extra.get("equipment_plan", []):
            for opt_entry in entry["options"]:
                if not opt_entry["selected"]:
                    continue
                option = opt_entry["option"]
                if option["consumed"]:
                    scaled_inputs.append({
                        "resource": option["resource"],
                        "amount": _round(option["amount"] * batches, 9),
                        "unit": option["unit"],
                        "mass_kg": _round(option["amount"] * batches, 9),
                        "role": "equipment_consumed",
                    })
                else:
                    equipment_reusable.append({
                        "resource": option["resource"],
                        "amount": option["amount"], "unit": option["unit"],
                        "reusable": True,
                    })
                tool_names.append(option["resource"])
        scaled_outputs = self._scaled_flows(process, batches)
        primary_out = scaled_outputs[0]

        drafts = []
        for template in sorted(process.operations, key=lambda o: o.seq):
            action_meta = get_action(template.action)
            verification = dict(template.verification or {})
            if not verification.get("criteria"):
                verification["criteria"] = list(process.controls) or [
                    action_meta.verification
                ]
            if template.kind == "extract":
                params = {
                    "deposit_id": extra.get("deposit_id"),
                    "resource": primary.resource,
                    "amount": primary_out["amount"],
                    "unit": primary.unit,
                    "process_id": process.id,
                    "skill": dict(process.skill),
                }
                protected = set(params)
                for k, v in (template.parameters or {}).items():
                    if k not in protected:
                        params[k] = v
            elif template.kind in ("transform", "step"):
                params = {
                    "inputs": scaled_inputs,
                    "outputs": scaled_outputs,
                    "output": primary.resource,
                    "quantity": primary_out["amount"],
                    "unit": primary.unit,
                    "output_resource": primary.resource,
                    "output_quantity": primary_out["amount"],
                    "output_unit": primary.unit,
                    "tool": ", ".join(tool_names) if tool_names else "hand",
                    "equipment": equipment_reusable,
                    "process_id": process.id,
                    "skill": dict(process.skill),
                    "constraints": dict(process.constraints),
                    "verification": verification,
                }
                protected = set(params)
                for k, v in (template.parameters or {}).items():
                    if k not in protected:
                        params[k] = v
                first_input = scaled_inputs[0] if scaled_inputs else None
                params.setdefault(
                    "object_ref",
                    first_input["resource"] if first_input else primary.resource,
                )
                params.setdefault(
                    "resource",
                    first_input["resource"] if first_input else primary.resource,
                )
                params.setdefault(
                    "amount",
                    first_input["amount"] if first_input else primary_out["amount"],
                )
                if template.kind == "step":
                    params["step_only"] = True
            else:  # verify
                crit_items = normalize_verification(verification.get("criteria"))
                params = {
                    "target_resource": primary.resource,
                    "quantity": primary_out["amount"],
                    "unit": primary.unit,
                    "criteria": crit_items,
                    "verification": verification,
                    "process_id": process.id,
                    "process_controls": list(process.controls),
                    "measurements": dict(process.constraints),
                    "is_root": process.id == self.root_process_id(),
                    "skill": {},
                }
                protected = set(params)
                for k, v in (template.parameters or {}).items():
                    if k not in protected:
                        params[k] = v
            labor_base = (
                float(template.labor_minutes_per_batch)
                if template.labor_minutes_per_batch is not None
                else float(template.minutes_per_batch)
            )
            if template.kind == "verify":
                minutes = _round(max(
                    float(template.minutes_per_batch),
                    float(template.minutes_per_batch) * batches,
                ), 3)
                labor_minutes = _round(max(labor_base, labor_base * batches), 3)
            else:
                minutes = _round(float(template.minutes_per_batch) * batches, 3)
                labor_minutes = _round(labor_base * batches, 3)
            params["labor_minutes"] = labor_minutes
            params["elapsed_minutes"] = minutes
            preconditions = list(dict.fromkeys(
                list(template.preconditions) + list(action_meta.preconditions)
            ))
            drafts.append({
                "node_key": key,
                "process_id": process.id,
                "seq": template.seq,
                "category": action_meta.category,
                "action": template.action,
                "detail_level": "coarse",
                "parameters": params,
                "preconditions": preconditions,
                "verification": verification,
                "duration_minutes": minutes,
                "activity": template.activity,
                "template_kind": template.kind,
            })
        # validate the concrete instruction set
        for d in drafts:
            missing = validate_operation(d["action"], d["parameters"])
            if missing:
                pnode["extra_data"].setdefault("blockers", []).append(
                    f"operation {d['seq']} ({d['action']}) missing parameters: {missing}"
                )
                pnode["status"] = "blocked"
        self.op_drafts[key] = drafts
        return drafts

    def root_process_id(self) -> str | None:
        if not self.root_product_key:
            return None
        node = self.nodes.get(self.root_product_key)
        if not node:
            return None
        pkey = node["extra_data"].get("selected_process_node")
        if not pkey:
            return None
        pnode = self.nodes.get(pkey)
        return pnode["extra_data"].get("process_id") if pnode else None

    def _process_task_spec(self, pnode: dict, process: ProcessDefinition,
                           drafts: list[dict]) -> dict:
        batches = float(pnode["extra_data"].get("batches", 0.0))
        outputs = self._scaled_flows(process, batches)
        primary = outputs[0]
        input_summaries = [
            {"resource": f.resource, "quantity": _round(f.amount * batches, 9),
             "unit": f.unit}
            for f in process.inputs
        ]
        for entry in pnode["extra_data"].get("equipment_plan", []):
            for opt_entry in entry["options"]:
                if opt_entry["selected"]:
                    option = opt_entry["option"]
                    input_summaries.append({
                        "resource": option["resource"],
                        "quantity": option["amount"] * (1 if option["reusable"] else batches),
                        "unit": option["unit"],
                        "role": "reusable_equipment" if option["reusable"] else "consumable_tool",
                    })
        if process.source_deposit is not None:
            input_summaries.append({
                "resource": process.source_deposit["resource"],
                "quantity": _round(process.primary_output.amount * batches, 9),
                "unit": process.source_deposit["unit"],
                "role": "natural_deposit",
            })
        if not input_summaries:
            input_summaries = [{"resource": "unspecified", "quantity": 0, "unit": "unit"}]
        preconditions = list(dict.fromkeys(
            [p for d in drafts for p in d["preconditions"]]
        )) or ["all inputs are present and the process is verified"]
        ops_summary = [{
            "seq": d["seq"], "action": d["action"],
            "parameters": d["parameters"], "verification": d["verification"],
        } for d in drafts]
        verification = []
        for d in drafts:
            if d["template_kind"] == "verify":
                verification.extend(normalize_verification(
                    (d["verification"] or {}).get("criteria")
                ))
        if not verification:
            verification = normalize_verification(list(process.controls) or
                                                  ["process output matches specification"])
        actors = ([{"role": "maker", "skill": k, "min_skill": v}
                   for k, v in process.skill.items()]
                  if process.skill else [{"role": "worker", "note": "any able adult"}])
        spec = TaskSpec(
            goal=process.purpose,
            result_requirements={
                "output_resource": process.primary_output.resource,
                "quantity": primary["amount"],
                "unit": process.primary_output.unit,
                "quality": list(process.controls),
            },
            inputs=input_summaries,
            preconditions=preconditions,
            operations=ops_summary,
            actors=actors,
            physical_constraints=dict(process.constraints) or {
                "temperature_c": "ambient"
            },
            outputs=[{
                "resource": o["resource"], "quantity": o["amount"],
                "unit": o["unit"], "mass_kg": o["mass_kg"], "role": o["role"],
            } for o in outputs],
            verification=verification,
        )
        return spec.to_dict()

    # ---------- task-node operations (research assay / logistics) ----------
    @staticmethod
    def _task_verification(task_spec: dict) -> dict:
        criteria: list[str] = []
        method = "inspection"
        for item in task_spec.get("verification") or []:
            if isinstance(item, dict):
                crit = str(item.get("criterion") or "").strip()
                if crit:
                    criteria.append(crit)
                method = str(item.get("method") or method)
            else:
                crit = str(item).strip()
                if crit:
                    criteria.append(crit)
        return {"criteria": criteria or ["task_completed_as_specified"], "method": method}

    def _materialize_research_task(self, node: dict) -> list[dict]:
        key = node["key"]
        if key in self.op_drafts:
            return self.op_drafts[key]
        spec = node["specification"].get("task_spec") or {}
        req = node["specification"].get("research_requirement") or {}
        rkey = str(req.get("key") or "")
        props = list(req.get("parameters_to_measure") or [])
        # A research task is executable only when the simulator has a physical
        # assay model for it; otherwise it stays an explicit unknown, never a guess.
        try:
            model = assay_measurements(rkey, props)
            if model is None:
                raise ProductionError(
                    f"no physical assay model registered for research key '{rkey}'"
                )
        except ProductionError as exc:
            node["extra_data"]["execution_blocker"] = str(exc)
            self.op_drafts[key] = []
            return []
        ts_ops = spec.get("operations") or [{}]
        base = dict((ts_ops[0].get("parameters") or {}))
        elapsed_h = float(param("production.research_assay_elapsed_hours"))
        labor_h = float(param("production.research_assay_labor_hours"))
        params = {
            "subject": base.get("subject") or node.get("resource_type") or rkey,
            "method": base.get("method") or "field_sampling_and_assay",
            "parameters_to_measure": list(base.get("parameters_to_measure") or props),
            "research_key": rkey,
            "skill": {},
            "crew_limit": 1,
            "elapsed_minutes": _round(elapsed_h * 60.0, 3),
            "labor_minutes": _round(labor_h * 60.0, 3),
        }
        verification = self._task_verification(spec)
        preconditions = list(spec.get("preconditions") or [])
        if not preconditions:
            preconditions = ["access to the subject/site is possible",
                             "method and instruments are specified"]
        missing = validate_operation("research_assay", params)
        if missing:
            node["extra_data"]["execution_blocker"] = (
                f"research operation missing parameters: {missing}"
            )
            node["status"] = "blocked"
            self.op_drafts[key] = []
            return []
        drafts = [{
            "node_key": key,
            "process_id": key,
            "seq": 1,
            "category": get_action("research_assay").category,
            "action": "research_assay",
            "detail_level": "coarse",
            "parameters": params,
            "preconditions": preconditions,
            "verification": verification,
            "duration_minutes": params["elapsed_minutes"],
            "activity": "crafting",
            "template_kind": "research",
        }]
        self.op_drafts[key] = drafts
        return drafts

    def _materialize_logistics_task(self, node: dict) -> list[dict]:
        key = node["key"]
        if key in self.op_drafts:
            return self.op_drafts[key]
        spec = node["specification"].get("task_spec") or {}
        ts_ops = spec.get("operations") or []
        if not ts_ops:
            node["extra_data"]["execution_blocker"] = "logistics task has no atomic step"
            node["status"] = "blocked"
            self.op_drafts[key] = []
            return []
        result_req = spec.get("result_requirements") or {}
        first_base = dict((ts_ops[0].get("parameters") or {}))
        dist = float(first_base.get("distance_km") or
                     (node["extra_data"] or {}).get("distance_km") or 0.0)
        round_trip = float(first_base.get("round_trip_distance_km") or 2.0 * dist)
        speed = float(param("travel.walking_speed_km_per_hour"))
        walking_hours_day = float(param("travel.walking_hours_per_day"))
        walking_hours = (round_trip / speed) if speed > 0 else 0.0
        days = (walking_hours / walking_hours_day) if walking_hours_day > 0 else 0.0
        elapsed_minutes = max(1.0, round(days * 1440.0, 3))
        labor_minutes = max(1.0, round(walking_hours * 60.0, 3))
        verification = self._task_verification(spec)
        preconditions = list(spec.get("preconditions") or [])
        drafts: list[dict] = []
        for idx, ts_op in enumerate(ts_ops, start=1):
            base = dict(ts_op.get("parameters") or {})
            op_dist = float(base.get("distance_km") or dist)
            op_round_trip = float(
                base.get("round_trip_distance_km") or 2.0 * op_dist
            )
            op_terrain = float(
                base.get("terrain_factor")
                or base.get("route_terrain_factor") or 1.0
            )
            op_walking_hours = (
                (op_round_trip / speed) * op_terrain if speed > 0 else 0.0
            )
            op_days = (
                (op_walking_hours / walking_hours_day)
                if walking_hours_day > 0 else 0.0
            )
            op_elapsed_minutes = max(1.0, round(op_days * 1440.0, 3))
            op_labor_minutes = max(1.0, round(op_walking_hours * 60.0, 3))
            qty = float(base.get("amount", result_req.get("quantity", 0.0)) or 0.0)
            params = {
                **base,
                "amount": _round(qty, 9),
                "distance_km": _round(op_dist, 3),
                "round_trip_distance_km": _round(op_round_trip, 3),
                "terrain_adjusted_walking_hours": _round(op_walking_hours, 3),
                "terrain_adjusted_distance_km": _round(
                    op_dist * op_terrain, 3
                ),
                "walking_hours": _round(op_walking_hours, 3),
                "skill": {},
                "crew_limit": 1,
                "elapsed_minutes": op_elapsed_minutes,
                "labor_minutes": op_labor_minutes,
            }
            params["travel_days"] = _round(op_days, 4)
            # Ensure every required transport parameter is concrete.
            params.setdefault("resource", node.get("resource_type") or "")
            params.setdefault("unit", node.get("unit") or "unit")
            params.setdefault("from_region_id",
                              (node["extra_data"] or {}).get("origin_region_id"))
            params.setdefault("to_region_id",
                              (node["extra_data"] or {}).get("destination_region_id"))
            params.setdefault("deposit_id",
                              (node["extra_data"] or {}).get("deposit_id"))
            params.setdefault("trip_number", idx)
            params.setdefault("trips_total", len(ts_ops))
            params.setdefault("leg_index", 1)
            params.setdefault("legs_total", 1)
            params.setdefault("route_id", None)
            params.setdefault(
                "route_regions",
                [params.get("from_region_id"), params.get("to_region_id")],
            )
            params.setdefault("staging", False)
            missing = validate_operation("transport_material", params)
            if missing:
                node["extra_data"]["execution_blocker"] = (
                    f"logistics operation missing parameters: {missing}"
                )
                node["status"] = "blocked"
                self.op_drafts[key] = []
                return []
            drafts.append({
                "node_key": key,
                "process_id": key,
                "seq": int(ts_op.get("seq") or idx),
                "category": get_action("transport_material").category,
                "action": "transport_material",
                "detail_level": "coarse",
                "parameters": params,
                "preconditions": preconditions,
                "verification": verification,
                "duration_minutes": op_elapsed_minutes,
                "activity": "travel",
                "template_kind": "logistics",
            })
        self.op_drafts[key] = drafts
        return drafts

    # ---------- equipment repair task ----------
    def _ensure_repair_task(self, resource: str, stack: tuple[str, ...],
                            unit_index: int | None = None,
                            unit_indices: list[int] | None = None) -> str:
        key = f"repair:{resource}"
        if key in self.nodes:
            return key
        indices: list[int] = []
        if unit_indices is not None:
            indices = sorted({int(x) for x in unit_indices if int(x) > 0})
        if not indices:
            indices = [int(unit_index or 1)]
        unit_index = indices[0]
        unit_count = len(indices)
        recipe = repair_recipe(resource)
        if recipe is None:
            raise ProductionError(
                f"No repair recipe registered for equipment '{resource}'"
            )
        restored = float(param("production.equipment_repaired_condition"))
        scaled_inputs = [
            {
                "resource": item["resource"],
                "amount": round(float(item["amount"]) * unit_count, 6),
                "unit": item["unit"],
                "parameter": item.get("parameter"),
                "per_unit_amount": item["amount"],
            }
            for item in recipe["inputs"]
        ]
        inputs_summary = [
            {
                "resource": item["resource"],
                "quantity": item["amount"],
                "unit": item["unit"],
                "role": "spare_part",
            }
            for item in scaled_inputs
        ]
        spare_parts = [
            {
                "resource": item["resource"],
                "amount": item["amount"],
                "unit": item["unit"],
            }
            for item in scaled_inputs
        ]
        unit_list = ", ".join(f"#{idx}" for idx in indices)
        if unit_count == 1:
            goal_text = (
                f"Repair broken {resource} unit #{unit_index} and restore "
                f"condition to {restored:g}"
            )
        else:
            goal_text = (
                f"Repair {unit_count} broken {resource} units ({unit_list}) in one "
                f"workshop task and restore condition to {restored:g}"
            )
        spec = TaskSpec(
            goal=goal_text,
            result_requirements={
                "output_resource": resource,
                "quantity": float(unit_count),
                "unit": "piece",
                "unit_index": unit_index,
                "unit_indices": list(indices),
                "unit_count": unit_count,
                "restored_condition": restored,
                "repair_method": recipe["method"],
            },
            inputs=inputs_summary,
            preconditions=[
                f"{resource} unit(s) {unit_list} exist in community inventory and are broken",
                "spare parts are delivered at the workshop",
                "repairer has toolmaking competence",
            ],
            operations=[{
                "seq": 1,
                "action": "maintain_tool",
                "parameters": {
                    "tool_ref": resource,
                    "unit_index": unit_index,
                    "unit_indices": list(indices),
                    "unit_count": unit_count,
                    "action_taken": recipe["action_taken"],
                    "spare_parts": spare_parts,
                    "method": recipe["method"],
                },
                "verification": (
                    "spare parts consumed through ledger and equipment "
                    "functional test passes"
                ),
            }],
            actors=[{
                "role": "repairer",
                "skill": next(iter(recipe["skill"]), "toolmaking"),
                "min_skill": next(iter(recipe["skill"].values()), 0.3),
            }],
            physical_constraints={
                "method": recipe["method"],
                "elapsed_hours": round(float(recipe["elapsed_hours"]) * unit_count, 6),
                "labor_hours": round(float(recipe["labor_hours"]) * unit_count, 6),
                "per_unit_elapsed_hours": float(recipe["elapsed_hours"]),
                "per_unit_labor_hours": float(recipe["labor_hours"]),
                "restored_condition": restored,
                "unit_index": unit_index,
                "unit_indices": list(indices),
                "unit_count": unit_count,
            },
            outputs=[{
                "resource": resource,
                "quantity": float(unit_count),
                "unit": "piece",
                "unit_index": unit_index,
                "unit_indices": list(indices),
                "unit_count": unit_count,
                "state": "repaired",
                "condition": restored,
            }],
            verification=[
                {"criterion": "equipment_operational_after_repair",
                 "method": "functional_test"},
                {"criterion": "spare_parts_consumed_through_ledger",
                 "method": "ledger_audit"},
            ],
        )
        spec.validate_executable()
        self._node(
            key, kind="repair",
            label=(f"Repair {resource} unit #{unit_index}" if unit_count == 1
                   else f"Repair {resource} units {unit_list}"),
            resource_type=resource, unit="piece", status="planned",
            specification={
                "repair_resource": resource,
                "unit_index": unit_index,
                "unit_indices": list(indices),
                "unit_count": unit_count,
                "recipe": recipe,
                "task_spec": spec.to_dict(),
            },
            extra_data={
                "equipment": resource,
                "unit_index": unit_index,
                "unit_indices": list(indices),
                "unit_count": unit_count,
                "process_id": resource,
            },
        )
        for item in scaled_inputs:
            target = self.ensure_product(
                item["resource"], item["amount"], item["unit"],
                stack=stack, note=f"repair spare part for {resource}",
            )
            self._upsert_edge(
                key, target, "requires", f"spare:{item['resource']}",
                "all", "input", item["amount"], item["unit"], True,
                {
                    "parameter": item.get("parameter"),
                    "purpose": "equipment_repair",
                    "units_repaired": unit_count,
                },
            )
        return key

    def _materialize_repair_task(self, node: dict) -> list[dict]:
        key = node["key"]
        if key in self.op_drafts:
            return self.op_drafts[key]
        resource = str(
            (node["specification"] or {}).get("repair_resource")
            or (node["extra_data"] or {}).get("equipment")
            or ""
        )
        raw_indices = (
            (node["specification"] or {}).get("unit_indices")
            or (node["extra_data"] or {}).get("unit_indices")
        )
        if raw_indices:
            unit_indices = sorted({int(x) for x in raw_indices if int(x) > 0})
        else:
            raw_unit = (
                (node["specification"] or {}).get("unit_index")
                or (node["extra_data"] or {}).get("unit_index")
            )
            if raw_unit is None:
                raw_unit = (((node["specification"] or {}).get("task_spec") or {})
                            .get("result_requirements") or {}).get("unit_index")
            unit_indices = [int(raw_unit or 1)]
        unit_index = unit_indices[0]
        unit_count = len(unit_indices)
        recipe = repair_recipe(resource)
        if recipe is None:
            node["extra_data"] = {
                **(node["extra_data"] or {}),
                "execution_blocker": f"no repair recipe for equipment '{resource}'",
            }
            node["status"] = "blocked"
            self.op_drafts[key] = []
            return []
        inputs = [
            {
                "resource": item["resource"],
                "amount": round(float(item["amount"]) * unit_count, 6),
                "unit": item["unit"],
                "role": "spare_part",
            }
            for item in recipe["inputs"]
        ]
        elapsed_minutes = round(float(recipe["elapsed_minutes"]) * unit_count, 3)
        labor_minutes = round(float(recipe["labor_minutes"]) * unit_count, 3)
        params = {
            "tool_ref": resource,
            "unit_index": unit_index,
            "unit_indices": unit_indices,
            "unit_count": unit_count,
            "action_taken": recipe["action_taken"],
            "spare_parts": [
                {"resource": i["resource"], "amount": i["amount"],
                 "unit": i["unit"]} for i in inputs
            ],
            "inputs": inputs,
            "method": recipe["method"],
            "maintenance": True,
            "skill": dict(recipe["skill"]),
            "elapsed_minutes": elapsed_minutes,
            "labor_minutes": labor_minutes,
        }
        missing = validate_operation("maintain_tool", params)
        if missing:
            node["extra_data"] = {
                **(node["extra_data"] or {}),
                "execution_blocker": f"repair operation missing parameters: {missing}",
            }
            node["status"] = "blocked"
            self.op_drafts[key] = []
            return []
        spec = (node["specification"] or {}).get("task_spec") or {}
        verification = self._task_verification(spec)
        preconditions = list(spec.get("preconditions") or [])
        drafts = [{
            "node_key": key,
            "process_id": key,
            "seq": 1,
            "category": get_action("maintain_tool").category,
            "action": "maintain_tool",
            "detail_level": "coarse",
            "parameters": params,
            "preconditions": preconditions,
            "verification": verification,
            "duration_minutes": elapsed_minutes,
            "activity": "crafting",
            "template_kind": "repair",
        }]
        self.op_drafts[key] = drafts
        return drafts

    def finalize(self) -> None:
        # Materialize operations and output edges for every process node.
        for key, node in list(self.nodes.items()):
            if node["kind"] != "process":
                continue
            process = self.registry.get(node["extra_data"]["process_id"])
            if process is None:
                node["status"] = "blocked"
                node["extra_data"].setdefault("blockers", []).append("process missing from registry")
                continue
            batches = float(node["extra_data"].get("batches", 0.0))
            if batches <= 0:
                continue
            # produces edges (primary + byproducts)
            for flow in process.outputs:
                target_key = f"product:{flow.resource}"
                self._upsert_edge(
                    key, target_key, "produces", "output", "all",
                    "output" if flow.role == "output" else "byproduct",
                    flow.amount * batches, flow.unit, True,
                    {"process_id": process.id, "mass_kg_per_batch": flow.mass_kg,
                     "base_amount_per_batch": flow.amount},
                )
            # make sure every selected requirement group has a target and
            # materialize operations; update task spec.
            drafts = self._materialize_operations(node, process)
            # include rejected OR alternatives as unselected edges once
            for entry in node["extra_data"].get("equipment_plan", []):
                for opt_entry in entry["options"]:
                    if opt_entry["selected"]:
                        continue
                    option = opt_entry["option"]
                    tkey = opt_entry.get("target_key") or f"product:{option['resource']}"
                    self._upsert_edge(
                        key, tkey, "uses", f"equipment:{entry['slot']}", "any",
                        "equipment_rejected", 0.0, option["unit"], False,
                        {"process_id": process.id,
                         "reason": "no reachable source in current world state",
                         "alternative_resource": option["resource"]},
                    )
            task_spec = self._process_task_spec(node, process, drafts)
            node["specification"] = {
                "process_id": process.id,
                "process": process.as_dict(),
                "task_spec": task_spec,
                "skill": dict(process.skill),
                "constraints": dict(process.constraints),
            }
            node["status"] = ("needs_research"
                              if node["extra_data"].get("research_keys")
                              and node["status"] != "blocked"
                              else node["status"])

        # Materialize executable atomic operations for explicit task nodes:
        # research assays and distant-material logistics. Unsupported research
        # keys stay pending (no physical assay model -> no fake measurement).
        for key, node in list(self.nodes.items()):
            if node["kind"] == "research":
                self._materialize_research_task(node)
            elif node["kind"] == "logistics":
                self._materialize_logistics_task(node)
            elif node["kind"] == "repair":
                self._materialize_repair_task(node)

        # Preserve still-needed OR alternative nodes as rejected/unselected
        # for process nodes that were never reached (e.g. blocked early).

        # Fill the root executable specification.
        if self.root_product_key:
            root_node = self.nodes.get(self.root_product_key)
            pkey = root_node["extra_data"].get("selected_process_node") if root_node else None
            root_process_node = self.nodes.get(pkey) if pkey else None
            if root_process_node is not None:
                process = self.registry.get(root_process_node["extra_data"]["process_id"])
                drafts = self.op_drafts.get(root_process_node["key"], [])
                batches = float(root_process_node["extra_data"].get("batches", 0.0))
                outputs = self._scaled_flows(process, batches)
                root_process_inputs = []
                for ekey in self.edge_order:
                    e = self.edges[ekey]
                    if e["source_key"] != root_process_node["key"] or not e["selected"]:
                        continue
                    if e["relation"] not in ("requires", "uses"):
                        continue
                    tnode = self.nodes.get(e["target_key"])
                    if tnode is None:
                        continue
                    root_process_inputs.append({
                        "resource": tnode["resource_type"] or e["target_key"],
                        "quantity": e["quantity"], "unit": e["unit"],
                        "role": e["role"],
                    })
                if not root_process_inputs:
                    root_process_inputs = [{"resource": o["resource"],
                                            "quantity": o["amount"],
                                            "unit": o["unit"]}
                                           for o in outputs]
                preconditions = [
                    "all decomposed upstream tasks are completed and verified",
                    "assigned actor meets the competence requirement",
                ]
                for d in drafts:
                    preconditions.extend(p for p in d["preconditions"]
                                         if p not in preconditions)
                ops_summary = [{
                    "seq": d["seq"], "action": d["action"],
                    "parameters": d["parameters"], "verification": d["verification"],
                } for d in drafts]
                actors = ([{"role": "maker", "skill": k, "min_skill": v}
                           for k, v in process.skill.items()]
                          if process.skill else [{"role": "maker"}])
                verification = normalize_verification(self.root_spec.verification)
                if not verification:
                    verification = normalize_verification(
                        [c for d in drafts for c in
                         normalize_verification((d["verification"] or {}).get("criteria"))]
                    ) or normalize_verification(["product matches specification"])
                spec = TaskSpec(
                    goal=self.root_spec.goal,
                    result_requirements=dict(self.root_spec.result_requirements),
                    inputs=root_process_inputs,
                    preconditions=preconditions,
                    operations=ops_summary,
                    actors=actors,
                    physical_constraints=dict(process.constraints) or {
                        "temperature_c": "ambient"
                    },
                    outputs=[{
                        "resource": o["resource"], "quantity": o["amount"],
                        "unit": o["unit"], "mass_kg": o["mass_kg"], "role": o["role"],
                    } for o in outputs],
                    verification=verification,
                )
                missing = spec.missing_sections()
                if missing:
                    root_node["extra_data"].setdefault("blockers", []).append(
                        f"root task specification incomplete: {missing}"
                    )
                self.root_executable_spec = spec.to_dict()
            else:
                # No production process needed/available (e.g. covered by stock).
                self.root_executable_spec = TaskSpec.from_dict({
                    **self.root_spec.to_dict(),
                    "inputs": [{"resource": "existing_stock"}],
                    "preconditions": ["existing stock is verified"],
                    "operations": [{"seq": 1, "action": "measure_verify",
                                    "parameters": {},
                                    "verification": "stock availability check"}],
                    "actors": [{"role": "steward"}],
                    "physical_constraints": {"location": "community stock"},
                    "outputs": [{"resource": self.root_spec.result_requirements.get("output_resource"),
                                 "quantity": self.root_spec.result_requirements.get("quantity"),
                                 "unit": self.root_spec.result_requirements.get("unit")}],
                }).to_dict()


class ProductionService:
    def __init__(self, session: AsyncSession,
                 registry: ProcessRegistry | None = None):
        self.session = session
        self.ledger = LedgerService(session)
        self.registry = registry or DEFAULT_REGISTRY

    # ---------- context ----------
    async def _load_context(self, controller_agent_id: int) -> _Ctx:
        agent = await self.session.get(Agent, controller_agent_id)
        if agent is None:
            raise ProductionError(f"Controller agent {controller_agent_id} not found")
        humans = list((await self.session.execute(
            select(Human).where(
                Human.controller_agent_id == controller_agent_id,
                Human.alive == True,  # noqa: E712
            ).order_by(Human.id)
        )).scalars().all())
        if not humans:
            raise ProductionError(
                f"Controller {agent.name} has no living humans to plan or execute work"
            )
        human_ids = [h.id for h in humans]
        stocks = await self._stock_map(human_ids, controller_agent_id)

        regions = {
            r.id: r for r in (await self.session.execute(select(Region))).scalars().all()
        }
        region_counts: dict[int, int] = defaultdict(int)
        for h in humans:
            if h.region_id is not None:
                region_counts[h.region_id] += 1
        home_region_id = max(region_counts, key=region_counts.get) if region_counts else None
        home_region = regions.get(home_region_id) if home_region_id else None

        deposits_by_resource: dict[str, list[dict]] = defaultdict(list)
        deposits = list((await self.session.execute(
            select(ResourceDeposit).order_by(ResourceDeposit.id)
        )).scalars().all())
        deposit_accounts = {
            (a.owner_id, a.resource_type): float(a.balance or 0.0)
            for a in (await self.session.execute(
                select(Account).where(Account.owner_type == "deposit")
            )).scalars().all()
        }
        for dep in deposits:
            dep_region = regions.get(dep.region_id)
            distance = 0.0
            if dep_region and home_region:
                distance = _haversine_km(dep_region.lat, dep_region.lon,
                                         home_region.lat, home_region.lon)
            local = dep.region_id == home_region_id
            deposits_by_resource[dep.resource_type].append({
                "deposit_id": dep.id,
                "name": dep.name,
                "resource": dep.resource_type,
                "unit": dep.unit,
                "balance": deposit_accounts.get((dep.id, dep.resource_type), 0.0),
                "region_id": dep.region_id,
                "local": local,
                "distance_km": distance,
                "source": dep.source,
                "place": dep.real_world_place,
            })

        state = (await self.session.execute(
            select(SimulationState).limit(1)
        )).scalar_one_or_none()
        minute = int(state.world_minute) if state else 0
        equipment_conditions = await EquipmentService(self.session).load_conditions(
            controller_agent_id
        )
        warehouse_region_ids = tuple(sorted({
            int(w.region_id) for w in (await self.session.execute(
                select(Warehouse).where(
                    Warehouse.controller_agent_id == int(controller_agent_id)
                )
            )).scalars().all()
            if w.region_id is not None
        }))
        return _Ctx(
            agent=agent, humans=humans, human_ids=human_ids,
            home_region=home_region, home_region_id=home_region_id,
            stocks=dict(stocks), deposits=dict(deposits_by_resource),
            regions=regions, minute=minute,
            equipment_conditions=equipment_conditions,
            warehouse_region_ids=warehouse_region_ids,
        )

    async def _controller_humans(self, agent_id: int) -> list[Human]:
        return list((await self.session.execute(
            select(Human).where(
                Human.controller_agent_id == agent_id,
                Human.alive == True,  # noqa: E712
            ).order_by(Human.id)
        )).scalars().all())

    @staticmethod
    def _can_labor(human: Human | None) -> bool:
        """Dependent children below weaning age cannot be production crew."""
        if human is None or not human.alive:
            return False
        weaning_age = float(param("human.weaning_age_years"))
        return float(human.age_years or 0.0) >= weaning_age

    async def _stock_map(self, human_ids: list[int],
                         controller_agent_id: int | None = None) -> dict[str, float]:
        """Available community stock: living controller humans + warehouses.

        In-transit custody accounts are intentionally excluded: cargo on a trip
        is accounted for in the ledger but not available to production until it
        is delivered to a destination warehouse.
        """
        controllers: set[int] = set()
        if controller_agent_id is not None:
            controllers.add(int(controller_agent_id))
        if human_ids:
            rows = (await self.session.execute(
                select(Human.controller_agent_id).where(
                    Human.id.in_(human_ids),
                    Human.controller_agent_id.isnot(None),
                ).distinct()
            )).scalars().all()
            controllers.update(int(c) for c in rows if c is not None)
        stocks: dict[str, float] = defaultdict(float)
        if human_ids:
            accounts = (await self.session.execute(
                select(Account).where(
                    Account.owner_type == "human",
                    Account.owner_id.in_(human_ids),
                    Account.balance > 0,
                )
            )).scalars().all()
            for acc in accounts:
                stocks[acc.resource_type] += float(acc.balance or 0.0)
        if controllers:
            wh_ids = list((await self.session.execute(
                select(Warehouse.id).where(
                    Warehouse.controller_agent_id.in_(controllers)
                )
            )).scalars().all())
            if wh_ids:
                wh_accounts = (await self.session.execute(
                    select(Account).where(
                        Account.owner_type == "warehouse",
                        Account.owner_id.in_(wh_ids),
                        Account.balance > 0,
                    )
                )).scalars().all()
                for acc in wh_accounts:
                    stocks[acc.resource_type] += float(acc.balance or 0.0)
        return dict(stocks)

    # ---------- planning ----------
    async def plan_goal(self, controller_agent_id: int, output_resource: str,
                        quantity: float, unit: str, requirements: dict,
                        verification: Any, title: str | None = None,
                        commit: bool = True) -> dict:
        missing = validate_goal_request(
            output_resource, quantity, unit, requirements, verification
        )
        if missing:
            raise TaskSpecError(missing)
        root_spec = TaskSpec.from_goal_request(
            goal=title or "", output_resource=output_resource,
            quantity=quantity, unit=unit, requirements=requirements,
            verification=verification, title=title,
        )
        ctx = await self._load_context(controller_agent_id)

        candidates = [p for p in self.registry.producing(str(output_resource))
                      if p.verified]
        if not candidates:
            hypotheses = self.registry.producing(str(output_resource))
            if hypotheses:
                raise ProductionError(
                    f"Only unverified hypothesis processes exist for '{output_resource}'"
                )
            raise ProductionError(
                f"No verified process produces '{output_resource}'"
            )
        if not any(p.primary_output.unit == str(unit) for p in candidates):
            expected = ", ".join(sorted({p.primary_output.unit for p in candidates}))
            raise ProductionError(
                f"Unit mismatch for '{output_resource}': got '{unit}', expected one of {expected}"
            )

        planner = _Planner(ctx, self.registry, root_spec)
        product_key = planner.ensure_product(
            str(output_resource), float(quantity), str(unit)
        )
        planner.root_product_key = product_key
        planner.finalize()
        root_spec_dict = planner.root_executable_spec or root_spec.to_dict()

        goal = ProductionGoal(
            controller_agent_id=controller_agent_id,
            title=title or f"Produce {float(quantity)} {unit} {output_resource}",
            output_resource=str(output_resource),
            output_quantity=float(quantity),
            output_unit=str(unit),
            specification=root_spec_dict,
            status="planned",
            feasibility={}, result={},
            created_minute=ctx.minute,
        )
        self.session.add(goal)
        await self.session.flush()

        node_objs: dict[str, ProductionNode] = {}
        for key, draft in planner.nodes.items():
            node = ProductionNode(
                goal_id=goal.id,
                node_key=draft["key"],
                kind=draft["kind"],
                label=draft["label"][:300],
                resource_type=draft["resource_type"],
                unit=draft["unit"],
                required_quantity=_round(draft["required_quantity"], 9),
                status=draft["status"],
                reusable=draft["reusable"],
                region_id=draft["region_id"],
                specification=draft["specification"] or {},
                extra_data=draft["extra_data"] or {},
            )
            self.session.add(node)
            node_objs[key] = node
        await self.session.flush()

        for ekey in planner.edge_order:
            e = planner.edges[ekey]
            source = node_objs.get(e["source_key"])
            target = node_objs.get(e["target_key"])
            if source is None or target is None:
                continue
            self.session.add(ProductionEdge(
                goal_id=goal.id,
                source_node_id=source.id,
                target_node_id=target.id,
                relation=e["relation"],
                requirement_group=e["requirement_group"],
                group_logic=e["group_logic"],
                role=e["role"],
                quantity=_round(e["quantity"], 9),
                unit=e["unit"],
                selected=bool(e["selected"]),
                extra_data=e["extra_data"] or {},
            ))

        for node_key, drafts in planner.op_drafts.items():
            node = node_objs.get(node_key)
            if node is None:
                continue
            for d in drafts:
                labor_minutes = float(
                    (d["parameters"] or {}).get("labor_minutes",
                                                d["duration_minutes"])
                )
                hours = labor_minutes / 60.0
                delta = energy_delta_per_hour(d["activity"])
                energy_cost = max(0.0, round(-delta * hours, 4))
                self.session.add(ProductionOperation(
                    goal_id=goal.id,
                    node_id=node.id,
                    process_id=d["process_id"],
                    seq=d["seq"],
                    category=d["category"],
                    action=d["action"],
                    detail_level=d["detail_level"],
                    parameters=d["parameters"],
                    preconditions=d["preconditions"],
                    verification=d["verification"],
                    status="planned",
                    duration_minutes=_round(d["duration_minutes"], 3),
                    energy_cost_index=energy_cost,
                ))
        await self.session.flush()

        report = await self._build_report(goal)
        goal.feasibility = self._compact_report(report)
        goal.status = "planned" if report["design_complete"] else "blocked"
        self.session.add(EventLog(
            event_type="production_goal_planned",
            agent_id=controller_agent_id,
            payload={
                "goal_id": goal.id, "output_resource": goal.output_resource,
                "quantity": goal.output_quantity, "unit": goal.output_unit,
                "feasible": report["feasible"],
                "ready_to_execute": report["ready_to_execute"],
                "blockers": report["blockers"],
                "node_count": len(node_objs),
                "sim_minute": ctx.minute,
            },
        ))
        if commit:
            await self.session.commit()
        else:
            await self.session.flush()
        return await self.get_goal(goal.id)

    def _compact_report(self, report: dict) -> dict:
        return {
            "feasible": report["feasible"],
            "design_complete": report["design_complete"],
            "resources_secured": report["resources_secured"],
            "production_ready": report["production_ready"],
            "ready_to_execute": report["ready_to_execute"],
            "product_produced": report["product_produced"],
            "product_verified": report["product_verified"],
            "blockers": report["blockers"],
            "checks": report["checks"],
            "stages": report["stages"],
            "eligible_humans": report["eligible_humans"],
            "pending_operations": report["pending_operations"],
            "estimated_pending_minutes": report["estimated_pending_minutes"],
            "generated_minute": report["generated_minute"],
        }

    # ---------- reporting / completeness ----------
    async def _load_goal_parts(self, goal_id: int):
        goal = await self.session.get(ProductionGoal, goal_id)
        if goal is None:
            raise ProductionError(f"Production goal {goal_id} not found")
        nodes = list((await self.session.execute(
            select(ProductionNode).where(ProductionNode.goal_id == goal_id)
            .order_by(ProductionNode.id)
        )).scalars().all())
        edges = list((await self.session.execute(
            select(ProductionEdge).where(ProductionEdge.goal_id == goal_id)
            .order_by(ProductionEdge.id)
        )).scalars().all())
        ops = list((await self.session.execute(
            select(ProductionOperation).where(ProductionOperation.goal_id == goal_id)
            .order_by(ProductionOperation.node_id, ProductionOperation.seq,
                      ProductionOperation.id)
        )).scalars().all())
        return goal, nodes, edges, ops

    async def _build_report(self, goal: ProductionGoal) -> dict:
        goal_id = goal.id
        nodes = list((await self.session.execute(
            select(ProductionNode).where(ProductionNode.goal_id == goal_id)
            .order_by(ProductionNode.id)
        )).scalars().all())
        edges = list((await self.session.execute(
            select(ProductionEdge).where(ProductionEdge.goal_id == goal_id)
            .order_by(ProductionEdge.id)
        )).scalars().all())
        ops = list((await self.session.execute(
            select(ProductionOperation).where(ProductionOperation.goal_id == goal_id)
            .order_by(ProductionOperation.node_id, ProductionOperation.seq,
                      ProductionOperation.id)
        )).scalars().all())

        nodes_by_id = {n.id: n for n in nodes}
        nodes_by_key = {n.node_key: n for n in nodes}
        edges_from: dict[int, list[ProductionEdge]] = defaultdict(list)
        edges_to: dict[int, list[ProductionEdge]] = defaultdict(list)
        for e in edges:
            edges_from[e.source_node_id].append(e)
            edges_to[e.target_node_id].append(e)
        ops_by_node: dict[int, list[ProductionOperation]] = defaultdict(list)
        for op in ops:
            ops_by_node[op.node_id].append(op)

        humans = await self._controller_humans(goal.controller_agent_id)
        human_ids = [h.id for h in humans]
        stocks = await self._stock_map(human_ids)

        # closure from the root product node
        root_key = f"product:{goal.output_resource}"
        root_node = nodes_by_key.get(root_key)
        closure: set[int] = set()

        def visit(node: ProductionNode | None) -> None:
            if node is None or node.id in closure or node.status == "rejected":
                return
            closure.add(node.id)
            if node.kind == "product":
                producers = [
                    e for e in edges_to.get(node.id, [])
                    if e.relation == "produces" and e.selected
                    and (e.role == "output" or e.role == "byproduct")
                ]
                # primary producer only; byproduct producers are not required
                primary = [e for e in producers if e.role == "output"]
                for e in primary[:1]:
                    visit(nodes_by_id.get(e.source_node_id))
                for e in edges_to.get(node.id, []):
                    if e.relation == "transports" and e.selected:
                        visit(nodes_by_id.get(e.source_node_id))
            elif node.kind in ("process", "logistics"):
                for e in edges_from.get(node.id, []):
                    if not e.selected:
                        continue
                    if e.relation in ("requires", "uses", "depends_on"):
                        visit(nodes_by_id.get(e.target_node_id))
            # research / repair are leaf tasks

        visit(root_node)
        closure_nodes = [n for n in nodes if n.id in closure]
        closure_ids = {n.id for n in closure_nodes}
        process_nodes = [n for n in closure_nodes if n.kind == "process"]
        research_nodes = [n for n in closure_nodes if n.kind == "research"]
        logistics_nodes = [n for n in closure_nodes if n.kind == "logistics"]
        repair_nodes = [n for n in closure_nodes if n.kind == "repair"]
        product_nodes = [n for n in closure_nodes if n.kind == "product"]
        scope_edges = [e for e in edges
                       if e.source_node_id in closure_ids
                       or e.target_node_id in closure_ids]

        checks: dict[str, dict] = {}
        blockers: list[str] = []

        # 1. specification
        root_spec = TaskSpec.from_dict(goal.specification or {})
        missing_root = root_spec.missing_sections()
        spec_ok = not missing_root
        checks["specification_complete"] = {
            "ok": spec_ok,
            "detail": "all nine sections defined" if spec_ok
            else f"missing: {missing_root}",
        }
        if not spec_ok:
            blockers.append(f"root specification incomplete: {missing_root}")

        # 2. technology verified
        tech_problems: list[str] = []
        for pn in process_nodes:
            pid = (pn.extra_data or {}).get("process_id") or \
                (pn.specification or {}).get("process_id")
            process = self.registry.get(pid) if pid else None
            if process is None:
                tech_problems.append(f"{pn.node_key}: process '{pid}' not in registry")
                continue
            if not process.verified:
                tech_problems.append(f"{pid}: process is only a hypothesis")
            if not process.sources:
                tech_problems.append(f"{pid}: no scientific/technical sources")
            if not process.limits or not process.controls:
                tech_problems.append(f"{pid}: missing limits or quality controls")
        tech_ok = not tech_problems
        checks["technology_verified"] = {
            "ok": tech_ok,
            "detail": "all selected processes verified" if tech_ok
            else "; ".join(tech_problems),
        }
        blockers.extend(tech_problems)

        # 3. dependency closure and AND/OR group satisfaction
        closure_problems: list[str] = []
        if root_node is None:
            closure_problems.append(f"root product node '{root_key}' is absent")
        for pn in process_nodes:
            outgoing = [e for e in edges_from.get(pn.id, [])
                        if e.requirement_group]
            groups: dict[str, list[ProductionEdge]] = defaultdict(list)
            for e in outgoing:
                groups[e.requirement_group].append(e)
            if not groups:
                closure_problems.append(f"{pn.node_key}: no requirement groups")
            for group, gedges in groups.items():
                selected = [e for e in gedges if e.selected]
                logic = gedges[0].group_logic
                if logic == "any" and not selected:
                    closure_problems.append(
                        f"{pn.node_key}: OR group '{group}' has no selected option"
                    )
                if logic == "all" and len(selected) != len(gedges):
                    closure_problems.append(
                        f"{pn.node_key}: AND group '{group}' is missing selected edges"
                    )
                for e in selected:
                    target = nodes_by_id.get(e.target_node_id)
                    if target is None or target.status == "rejected":
                        closure_problems.append(
                            f"{pn.node_key}: selected '{group}' edge has no valid target"
                        )
            if pn.status == "blocked":
                for b in (pn.extra_data or {}).get("blockers", []):
                    closure_problems.append(f"{pn.node_key}: {b}")
                if not (pn.extra_data or {}).get("blockers"):
                    closure_problems.append(f"{pn.node_key}: blocked")
        for prod in product_nodes:
            if prod.status == "rejected":
                continue
            if prod.status == "byproduct" or (prod.extra_data or {}).get("byproduct"):
                continue
            has_producer = any(
                e.relation == "produces" and e.selected and e.role == "output"
                for e in edges_to.get(prod.id, [])
            )
            if prod.required_quantity > EPS and not has_producer:
                allocated = float((prod.extra_data or {}).get("stock_allocated", 0.0))
                if allocated + EPS < prod.required_quantity:
                    blockers_for_node = (prod.extra_data or {}).get("blockers") or []
                    closure_problems.append(
                        f"{prod.node_key}: no producer and insufficient stock "
                        f"({allocated}/{prod.required_quantity})"
                        + (f"; {blockers_for_node}" if blockers_for_node else "")
                    )
        closure_ok = not closure_problems
        checks["dependency_closure"] = {
            "ok": closure_ok,
            "detail": ("all AND/OR requirement groups satisfied"
                       if closure_ok else "; ".join(dict.fromkeys(closure_problems))),
        }
        for p in dict.fromkeys(closure_problems):
            if p not in blockers:
                blockers.append(p)

        # 4. quality control defined
        qc_problems = []
        if not normalize_verification(root_spec.verification):
            qc_problems.append("root task has no verification criteria")
        for pn in process_nodes:
            pid = (pn.extra_data or {}).get("process_id")
            process = self.registry.get(pid) if pid else None
            if process is None or not process.controls:
                qc_problems.append(f"{pn.node_key}: no process quality controls")
            node_ops = ops_by_node.get(pn.id, [])
            if not any(op.action == "measure_verify" for op in node_ops):
                qc_problems.append(f"{pn.node_key}: no measure_verify operation")
        for rn in research_nodes:
            ts = (rn.specification or {}).get("task_spec") or {}
            if not normalize_verification(ts.get("verification")):
                qc_problems.append(f"{rn.node_key}: no verification for research task")
        for rn in repair_nodes:
            ts = (rn.specification or {}).get("task_spec") or {}
            if not normalize_verification(ts.get("verification")):
                qc_problems.append(f"{rn.node_key}: no verification for repair task")
            if not any(op.action == "maintain_tool"
                       for op in ops_by_node.get(rn.id, [])):
                qc_problems.append(f"{rn.node_key}: no maintain_tool repair operation")
        qc_ok = not qc_problems
        checks["quality_control_defined"] = {
            "ok": qc_ok,
            "detail": "controls and verification for every task" if qc_ok
            else "; ".join(qc_problems),
        }
        blockers.extend(qc_problems)

        # 5. atomic instructions complete
        op_problems: list[str] = []
        for pn in process_nodes:
            node_ops = ops_by_node.get(pn.id, [])
            if not node_ops:
                op_problems.append(f"{pn.node_key}: no atomic operations materialized")
            for op in node_ops:
                missing = validate_operation(op.action, op.parameters or {})
                if missing:
                    op_problems.append(
                        f"{pn.node_key} op#{op.seq} ({op.action}) missing {missing}"
                    )
                if not normalize_verification((op.verification or {}).get("criteria")):
                    op_problems.append(
                        f"{pn.node_key} op#{op.seq} has no verification criteria"
                    )
        for rn in research_nodes:
            ts = (rn.specification or {}).get("task_spec") or {}
            ts_ops = ts.get("operations") or []
            if not ts_ops:
                op_problems.append(f"{rn.node_key}: research task has no atomic steps")
            for step in ts_ops:
                if step.get("action") == "research_assay":
                    missing = validate_operation(
                        "research_assay", step.get("parameters") or {}
                    )
                    if missing:
                        op_problems.append(
                            f"{rn.node_key}: research step missing {missing}"
                        )
        for ln in logistics_nodes:
            ts = (ln.specification or {}).get("task_spec") or {}
            ts_ops = ts.get("operations") or []
            if not ts_ops:
                op_problems.append(f"{ln.node_key}: logistics task has no atomic steps")
            for step in ts_ops:
                if step.get("action"):
                    missing = validate_operation(
                        step["action"], step.get("parameters") or {}
                    )
                    if missing:
                        op_problems.append(
                            f"{ln.node_key}: logistics step missing {missing}"
                        )
        for rn in repair_nodes:
            ts = (rn.specification or {}).get("task_spec") or {}
            ts_ops = ts.get("operations") or []
            if not ts_ops:
                op_problems.append(f"{rn.node_key}: repair task has no atomic steps")
            for step in ts_ops:
                if step.get("action") == "maintain_tool":
                    missing = validate_operation(
                        "maintain_tool", step.get("parameters") or {}
                    )
                    if missing:
                        op_problems.append(
                            f"{rn.node_key}: repair step missing {missing}"
                        )
            for op in ops_by_node.get(rn.id, []):
                missing = validate_operation(op.action, op.parameters or {})
                if missing:
                    op_problems.append(
                        f"{rn.node_key} op#{op.seq} ({op.action}) missing {missing}"
                    )
        ops_ok = not op_problems
        checks["atomic_instructions_defined"] = {
            "ok": ops_ok,
            "detail": "every task has complete atomic instructions" if ops_ok
            else "; ".join(op_problems),
        }
        blockers.extend(op_problems)

        # 6. research and logistics: either completed, or materialized as
        # executable atomic task operations (assays / transport trips).
        pending_research = [rn for rn in research_nodes if rn.status != "done"]
        unresolved_research = [
            rn for rn in pending_research
            if not any(
                op.status in ("planned", "scheduled", "running", "done")
                for op in ops_by_node.get(rn.id, [])
            ) or (rn.extra_data or {}).get("execution_blocker")
        ]
        research_ok = not unresolved_research
        if research_nodes and not pending_research:
            research_detail = "all unknown data resolved by executed research"
        elif research_ok and pending_research:
            research_detail = (
                f"{len(pending_research)} research task(s) executable as field assays"
            )
        elif research_ok:
            research_detail = "no unknown data left as guesses"
        else:
            research_detail = "pending research: " + "; ".join(
                f"{rn.label} [{rn.status}]" + (
                    f" ({rn.extra_data.get('execution_blocker')})"
                    if (rn.extra_data or {}).get("execution_blocker") else ""
                )
                for rn in unresolved_research
            )
        checks["research_resolved"] = {"ok": research_ok, "detail": research_detail}
        if not research_ok:
            blockers.append(research_detail)

        pending_logistics = [ln for ln in logistics_nodes if ln.status != "done"]
        unresolved_logistics = [
            ln for ln in pending_logistics
            if not any(
                op.status in ("planned", "scheduled", "running", "done")
                for op in ops_by_node.get(ln.id, [])
            ) or (ln.extra_data or {}).get("execution_blocker")
        ]
        logistics_ok = not unresolved_logistics
        if logistics_nodes and not pending_logistics:
            logistics_detail = "all materials are at the production site"
        elif logistics_ok and pending_logistics:
            logistics_detail = (
                f"{len(pending_logistics)} logistics task(s) executable as scheduled transport"
            )
        elif logistics_ok:
            logistics_detail = "all materials are at the production site"
        else:
            logistics_detail = "pending logistics: " + "; ".join(
                f"{ln.label} [{ln.status}]" + (
                    f" ({ln.extra_data.get('execution_blocker')})"
                    if (ln.extra_data or {}).get("execution_blocker") else ""
                )
                for ln in unresolved_logistics
            )
        checks["logistics_ready"] = {"ok": logistics_ok, "detail": logistics_detail}
        if not logistics_ok:
            blockers.append(logistics_detail)

        # 6b. equipment condition / repair tasks: any broken equipment needed by
        # this goal must have an executable repair task (or already be repaired).
        pending_repairs = [rn for rn in repair_nodes if rn.status != "done"]
        unresolved_repairs = [
            rn for rn in pending_repairs
            if not any(
                op.status in ("planned", "scheduled", "running", "done")
                for op in ops_by_node.get(rn.id, [])
            ) or (rn.extra_data or {}).get("execution_blocker")
        ]
        repair_ok = not unresolved_repairs
        if repair_nodes and not pending_repairs:
            repair_detail = "all required equipment repaired and operational"
        elif repair_ok and pending_repairs:
            repair_detail = (
                f"{len(pending_repairs)} repair task(s) executable with ledgered spare parts"
            )
        elif repair_ok:
            repair_detail = "all required equipment is operational"
        else:
            repair_detail = "pending equipment repair: " + "; ".join(
                f"{rn.label} [{rn.status}]" + (
                    f" ({rn.extra_data.get('execution_blocker')})"
                    if (rn.extra_data or {}).get("execution_blocker") else ""
                )
                for rn in unresolved_repairs
            )
        checks["equipment_operational"] = {
            "ok": repair_ok,
            "detail": repair_detail,
        }
        if not repair_ok:
            blockers.append(repair_detail)

        # 7. resources secured against live world state
        resource_problems: list[str] = []
        all_done = bool(ops) and all(op.status == "done" for op in ops)
        if not all_done:
            pending_extractions = [
                op for op in ops
                if op.action == "extract_from_deposit" and op.status != "done"
            ]
            for op in pending_extractions:
                params = op.parameters or {}
                dep_id = params.get("deposit_id")
                resource = params.get("resource")
                amount = float(params.get("amount") or 0.0)
                if dep_id is None:
                    resource_problems.append(
                        f"{op.process_id}: no deposit selected for {resource}"
                    )
                    continue
                acc = await self.ledger.find_account("deposit", int(dep_id), resource)
                balance = float(acc.balance or 0.0) if acc else 0.0
                if balance + EPS < amount:
                    resource_problems.append(
                        f"{resource} deposit #{dep_id} has {_round(balance, 4)} "
                        f"{params.get('unit')}, needs {_round(amount, 4)}"
                    )
            for prod in product_nodes:
                if prod.status == "rejected" or (prod.extra_data or {}).get("byproduct"):
                    continue
                has_producer = any(
                    e.relation == "produces" and e.selected and e.role == "output"
                    for e in edges_to.get(prod.id, [])
                )
                if not has_producer and prod.required_quantity > EPS:
                    available = stocks.get(prod.resource_type or "", 0.0)
                    if available + EPS < prod.required_quantity:
                        resource_problems.append(
                            f"stock of {prod.resource_type} is {_round(available, 4)}, "
                            f"needs {_round(prod.required_quantity, 4)}"
                        )
        resources_ok = not resource_problems
        checks["resources_available"] = {
            "ok": resources_ok,
            "detail": ("raw deposits and stocks cover all remaining needs"
                       if resources_ok else "; ".join(resource_problems)),
        }
        blockers.extend(resource_problems)

        # 8. actors / competence
        pending_ops = [op for op in ops
                       if op.status in ("planned", "scheduled", "running")]
        planned_ops = [op for op in pending_ops if op.status == "planned"]
        actor_problems: list[str] = []
        eligible_ids: set[int] = set()
        for op in pending_ops:
            req_skills = (op.parameters or {}).get("skill") or {}
            eligible = [
                h for h in humans
                if self._can_labor(h)
                and all(float((h.skills or {}).get(skill, 0.0)) >= float(minimum)
                        for skill, minimum in req_skills.items())
            ]
            if not eligible:
                actor_problems.append(
                    f"op {op.action} needs competencies {req_skills} but no living "
                    f"adult human of the controller qualifies"
                )
            else:
                eligible_ids.update(h.id for h in eligible)
        actors_ok = bool(humans) and not actor_problems and (
            bool(eligible_ids) or not pending_ops
        )
        checks["actors_available"] = {
            "ok": actors_ok,
            "detail": (f"{len(eligible_ids)} eligible living human(s) for pending work"
                       if actors_ok else "; ".join(actor_problems) or "no living humans"),
        }
        blockers.extend(actor_problems)

        # 9. energy for pending work (current energy + sleep/rest recovery over
        # each operation's elapsed/scheduled span; passive long jobs don't
        # require the whole multi-week energy budget up front)
        energy_problems: list[str] = []
        sleep_h = float(param("human.sleep_hours_per_day"))
        recovery_per_day = max(
            0.0,
            energy_delta_per_hour("sleep") * sleep_h
            + energy_delta_per_hour("rest") * max(0.0, 24.0 - sleep_h),
        )
        work_h_day = max(1e-6, float(param("production.work_window_hours")))
        total_pending_energy = round(sum(
            float(op.energy_cost_index or 0.0) for op in planned_ops
        ), 4)
        total_span_days = 0.0
        if planned_ops:
            for op in planned_ops:
                params = op.parameters or {}
                req_skills = params.get("skill") or {}
                candidates = [
                    h for h in humans
                    if self._can_labor(h)
                    and all(float((h.skills or {}).get(s, 0.0)) >= float(m)
                            for s, m in req_skills.items())
                ]
                if not candidates:
                    continue
                crew_limit = int(params.get("crew_limit") or 0)
                if crew_limit > 0:
                    crew_candidates = sorted(
                        candidates, key=lambda h: -float(h.energy or 0.0)
                    )[:crew_limit]
                else:
                    crew_candidates = candidates
                elapsed_days = max(0.0, float(op.duration_minutes or 0.0) / 1440.0)
                labor_hours = max(
                    0.0, float(params.get("labor_minutes", op.duration_minutes or 0.0))
                ) / 60.0
                labor_days = labor_hours / max(
                    1e-6, work_h_day * max(1, len(crew_candidates))
                )
                span_days = max(elapsed_days, labor_days)
                total_span_days += span_days
                recovery_days = max(0.0, span_days - 1.0)
                available = (
                    sum(float(h.energy or 0.0) for h in crew_candidates)
                    + len(crew_candidates) * recovery_per_day * recovery_days
                )
                cost = float(op.energy_cost_index or 0.0)
                if cost > EPS and available + EPS < cost:
                    energy_problems.append(
                        f"no qualified crew has {cost} energy index for {op.action} "
                        f"even with recovery over {span_days:.1f} day(s)"
                    )
            total_available_energy = (
                sum(float(h.energy or 0.0) for h in humans)
                + len(humans) * recovery_per_day * max(0.0, total_span_days - 1.0)
            )
            if total_available_energy + EPS < total_pending_energy:
                energy_problems.append(
                    f"pending work needs {total_pending_energy} energy index, living "
                    f"humans plus recovery provide {round(total_available_energy, 4)}"
                )
        energy_ok = not energy_problems
        checks["energy_available"] = {
            "ok": energy_ok,
            "detail": (f"pending work needs {total_pending_energy} energy index; "
                       f"living capacity and sleep/rest recovery cover it"
                       if energy_ok else "; ".join(energy_problems)),
        }
        blockers.extend(energy_problems)

        # lifecycle: produced / verified
        result = goal.result or {}
        produced_qty = float(result.get("produced_quantity", 0.0))
        live_output = stocks.get(goal.output_resource, 0.0)
        product_produced = (
            produced_qty + EPS >= goal.output_quantity
            and float(result.get("produced_quantity", 0.0)) > 0
            and live_output + EPS >= goal.output_quantity
        )
        product_verified = bool(
            product_produced and result.get("verification_passed") is True
            and result.get("verified_minute") is not None
        )
        checks["product_produced"] = {
            "ok": product_produced,
            "detail": (f"{_round(produced_qty, 6)} {goal.output_unit} recorded, "
                       f"{_round(live_output, 6)} in community inventory")
            if product_produced else "not produced yet",
        }
        checks["product_verified"] = {
            "ok": product_verified,
            "detail": "final verification operation passed"
            if product_verified else "not verified yet",
        }

        design_complete = spec_ok and tech_ok and closure_ok and qc_ok and ops_ok
        resources_secured = resources_ok
        production_ready = (
            design_complete and research_ok and logistics_ok and repair_ok
            and resources_ok and actors_ok and energy_ok
        )
        scheduled = any(op.status == "scheduled" for op in ops)
        in_production = any(
            op.status in ("done", "failed", "scheduled", "running") for op in ops
        ) or bool(result.get("in_production"))
        feasible = production_ready
        ready_to_execute = (
            feasible and not product_produced
            and all(op.status == "planned" for op in ops)
        )

        if goal.status == "failed":
            blockers.append("execution failed")

        stages = {
            "design_complete": design_complete,
            "resources_secured": resources_secured,
            "production_ready": production_ready,
            "scheduled": scheduled,
            "in_production": in_production,
            "product_produced": product_produced,
            "product_verified": product_verified,
            "equipment_operational": repair_ok,
        }
        return {
            "goal_id": goal.id,
            "output_resource": goal.output_resource,
            "output_quantity": goal.output_quantity,
            "output_unit": goal.output_unit,
            "generated_minute": int((await self._current_minute())),
            "feasible": feasible,
            "ready_to_execute": ready_to_execute,
            "design_complete": design_complete,
            "resources_secured": resources_secured,
            "production_ready": production_ready,
            "scheduled": scheduled,
            "in_production": in_production,
            "product_produced": product_produced,
            "product_verified": product_verified,
            "stages": stages,
            "checks": checks,
            "blockers": list(dict.fromkeys(blockers)),
            "eligible_humans": sorted(eligible_ids),
            "pending_operations": len(pending_ops),
            "estimated_pending_minutes": round(sum(
                float(op.duration_minutes or 0.0) for op in pending_ops
            ), 2),
            "closure_node_keys": sorted(n.node_key for n in closure_nodes),
            "closure_processes": sorted({
                (n.extra_data or {}).get("process_id") for n in process_nodes
                if (n.extra_data or {}).get("process_id")
            }),
            "closure_edges": len(scope_edges),
        }

    async def _current_minute(self) -> int:
        state = (await self.session.execute(
            select(SimulationState).limit(1)
        )).scalar_one_or_none()
        return int(state.world_minute) if state else 0

    def _ordered_operation_graph(
        self, nodes: list[ProductionNode], edges: list[ProductionEdge],
        ops: list[ProductionOperation],
    ) -> tuple[list[ProductionOperation], dict[int, set[int]]]:
        """Build operation-level dependency graph across process/task nodes.

        Within a node operations follow seq order. Across nodes:
        - a process/task `requires`/`uses` product -> depends on the primary
          producer's last operation and on any logistics trip delivering it;
        - a node `depends_on` another node (e.g. logistics depends on the
          origin extraction process, process depends on research assay) ->
          depends on the target node's last operation.
        Returns deterministic topological order and predecessor ids per op.
        """
        import heapq

        nodes_by_id = {n.id: n for n in nodes}
        ops_by_node: dict[int, list[ProductionOperation]] = defaultdict(list)
        for op in ops:
            ops_by_node[op.node_id].append(op)
        for node_ops in ops_by_node.values():
            node_ops.sort(key=lambda o: (o.seq, o.id))
        active_nodes = {nid for nid, node_ops in ops_by_node.items() if node_ops}
        deps: dict[int, set[int]] = {op.id: set() for op in ops}
        for node_ops in ops_by_node.values():
            for previous, current in zip(node_ops, node_ops[1:]):
                deps[current.id].add(previous.id)

        producer_of_product: dict[int, int] = {}
        transporters_of_product: dict[int, set[int]] = defaultdict(set)
        for e in edges:
            if not e.selected:
                continue
            if e.relation == "produces" and e.role == "output":
                producer_of_product[e.target_node_id] = e.source_node_id
            elif (e.relation == "transports" and e.selected
                  and e.source_node_id in active_nodes):
                transporters_of_product[e.target_node_id].add(e.source_node_id)

        node_preds: dict[int, set[int]] = defaultdict(set)
        for e in edges:
            if not e.selected:
                continue
            src, tgt = e.source_node_id, e.target_node_id
            if src not in active_nodes:
                continue
            if e.relation == "depends_on":
                if tgt in active_nodes and tgt != src:
                    node_preds[src].add(tgt)
            elif e.relation in ("requires", "uses"):
                producer = producer_of_product.get(tgt)
                if (producer is not None and producer in active_nodes
                        and producer != src):
                    node_preds[src].add(producer)
                elif (tgt in active_nodes and tgt != src
                      and nodes_by_id[tgt].kind != "product"):
                    node_preds[src].add(tgt)
                for transporter in transporters_of_product.get(tgt, set()):
                    if transporter != src:
                        node_preds[src].add(transporter)

        for node_id, pred_nodes in node_preds.items():
            first = ops_by_node[node_id][0]
            for pred_node in pred_nodes:
                deps[first.id].add(ops_by_node[pred_node][-1].id)

        key_by_id = {}
        for nid, node_ops in ops_by_node.items():
            for op in node_ops:
                key_by_id[op.id] = (op.node_id, op.seq, op.id)
        dependents: dict[int, list[int]] = defaultdict(list)
        for child_id, preds in deps.items():
            for pred_id in preds:
                dependents[pred_id].append(child_id)
        indegree = {op.id: len(deps[op.id]) for op in ops}
        op_by_id = {op.id: op for op in ops}
        ready: list[tuple] = []
        for op in ops:
            if indegree[op.id] == 0:
                heapq.heappush(ready, (key_by_id[op.id], op.id))
        ordered: list[ProductionOperation] = []
        while ready:
            _, op_id = heapq.heappop(ready)
            ordered.append(op_by_id[op_id])
            for child in dependents[op_id]:
                indegree[child] -= 1
                if indegree[child] == 0:
                    heapq.heappush(ready, (key_by_id[child], child))
        if len(ordered) != len(ops):
            raise ProductionError("Cycle detected in production operation graph")
        return ordered, deps

    # ---------- execution ----------
    async def execute_goal(self, goal_id: int, commit: bool = True) -> dict:
        goal = await self.session.get(ProductionGoal, goal_id)
        if goal is None:
            raise ProductionError(f"Production goal {goal_id} not found")
        if goal.status == "verified":
            raise ProductionError(f"Production goal {goal_id} is already verified")
        report = await self._build_report(goal)
        if not report["design_complete"]:
            goal.feasibility = self._compact_report(report)
            goal.status = "blocked"
            await self.session.commit()
            raise ProductionError(
                "Goal is not executable: " + "; ".join(report["blockers"])
            )
        if report["product_verified"]:
            raise ProductionError(f"Production goal {goal_id} is already verified")
        if not report["production_ready"]:
            goal.feasibility = self._compact_report(report)
            await self.session.commit()
            raise ProductionError(
                "Goal is not ready to execute: " + "; ".join(report["blockers"])
            )

        _, nodes, edges, ops = await self._load_goal_parts(goal_id)
        nodes_by_id = {n.id: n for n in nodes}
        ordered_ops, _ = self._ordered_operation_graph(nodes, edges, ops)
        process_nodes = [n for n in nodes if n.kind == "process"
                         and any(op.node_id == n.id for op in ops)]

        humans = await self._controller_humans(goal.controller_agent_id)
        human_ids = [h.id for h in humans]
        minute = await self._current_minute()
        cursor = minute
        result = {
            "operations": [],
            "production_transactions": [],
            "consumption_transactions": [],
            "in_production": True,
            "simulated_start_minute": minute,
        }
        goal.status = "in_progress"
        goal.result = {**(goal.result or {}), "in_production": True}
        await self.session.flush()

        try:
            for op in ordered_ops:
                if op.status == "done":
                    continue
                pn = nodes_by_id[op.node_id]
                record = await self._execute_operation(
                    goal, pn, op, humans, human_ids, cursor
                )
                cursor = record["ended_minute"]
                result["operations"].append(record)
                result["production_transactions"].extend(
                    record.get("production_transactions", [])
                )
                result["consumption_transactions"].extend(
                    record.get("consumption_transactions", [])
                )
                await self._mark_node_complete_if_ready(op.node_id, cursor)
        except ProductionError as exc:
            goal.status = "failed"
            goal.result = {**result, "error": str(exc)}
            await self.session.commit()
            raise

        # verify final output against the ledger and root verification ops
        stocks = await self._stock_map(human_ids)
        produced = float(stocks.get(goal.output_resource, 0.0))
        root_verify_ok = all(
            op.status == "done" and bool((op.result or {}).get("passed"))
            for op in ops
            if op.action == "measure_verify"
            and (op.parameters or {}).get("is_root")
        )
        verification_passed = bool(
            root_verify_ok and produced + EPS >= goal.output_quantity
            and all(op.status == "done" for op in ops)
        )
        result.update({
            "produced_resource": goal.output_resource,
            "produced_quantity": _round(
                min(produced, goal.output_quantity) if produced >= goal.output_quantity
                else produced, 9
            ),
            "community_balance_after": _round(produced, 9),
            "verification_passed": verification_passed,
            "verified_minute": cursor if verification_passed else None,
            "simulated_minutes": cursor - minute,
            "simulated_start_minute": minute,
            "operations_count": len(result["operations"]),
        })
        goal.result = result
        goal.completed_minute = cursor if verification_passed else None
        goal.status = "verified" if verification_passed else "failed"
        report = await self._build_report(goal)
        goal.feasibility = self._compact_report(report)
        self.session.add(EventLog(
            event_type="production_goal_verified" if verification_passed
            else "production_goal_failed",
            agent_id=goal.controller_agent_id,
            payload={
                "goal_id": goal.id, "output_resource": goal.output_resource,
                "output_quantity": goal.output_quantity,
                "verified": verification_passed,
                "simulated_minutes": cursor - minute,
                "operations": len(result["operations"]),
            },
        ))
        try:
            from app.services.contract_service import ContractService
            await ContractService(self.session).on_production_goal_result(
                goal, verification_passed
            )
        except Exception as exc:  # contract settlement must not hide production result
            logger.warning("Production contract settlement failed: %s", exc)
        if commit:
            await self.session.commit()
        else:
            await self.session.flush()
        return await self.get_goal(goal.id)

    # ---------- scheduling on the simulation clock ----------
    @staticmethod
    def _earliest_free_slot(busy: list[tuple[int, int]], t0: int, window_end: int,
                            max_len: float) -> tuple[int, int] | None:
        """Earliest free interval [start,end] in [t0, window_end] up to max_len."""
        if max_len <= 0 or t0 >= window_end:
            return None
        cur = t0
        for bs, be in sorted(busy):
            if be <= cur:
                continue
            if bs >= window_end:
                break
            if bs > cur:
                take = min(float(bs - cur), max_len)
                if take >= 1.0:
                    return cur, cur + int(round(take)) if take == int(take) else cur + take
            cur = max(cur, be)
            if cur >= window_end:
                return None
        if cur < window_end:
            take = min(float(window_end - cur), max_len)
            if take >= 1.0:
                return cur, cur + take
        return None

    async def schedule_goal(self, goal_id: int, start_minute: int | None = None,
                            commit: bool = True) -> dict:
        """Place every atomic operation on the simulation clock (public API)."""
        return await self._schedule_goal(
            goal_id, start_minute=start_minute, commit=commit,
            allow_reschedule=False,
        )

    async def _schedule_goal(self, goal_id: int, start_minute: int | None = None,
                             commit: bool = True,
                             allow_reschedule: bool = False) -> dict:
        """Schedule pending operations on the dependency DAG.

        Independent graph branches run in parallel on different humans; labour
        is reserved in work blocks 06:00-14:00 (<=8 h per human per day) and
        passive elapsed time is kept separate. `allow_reschedule=True` keeps
        already completed operations and schedules only the remaining ones.
        """
        goal = await self.session.get(ProductionGoal, goal_id)
        if goal is None:
            raise ProductionError(f"Production goal {goal_id} not found")
        if not allow_reschedule:
            if goal.status != "planned":
                raise ProductionError(
                    f"Goal {goal_id} cannot be scheduled from status '{goal.status}'"
                )
        elif goal.status not in ("planned", "scheduled", "in_progress"):
            raise ProductionError(
                f"Goal {goal_id} cannot be rescheduled from status '{goal.status}'"
            )
        _, nodes, edges, ops = await self._load_goal_parts(goal_id)
        pending_ops = [op for op in ops if op.status != "done"]
        if not pending_ops:
            raise ProductionError(f"Goal {goal_id} has no pending operations")
        if any(op.status != "planned" for op in pending_ops):
            raise ProductionError(
                f"Goal {goal_id} has pending operations that are not planned"
            )
        report = await self._build_report(goal)
        if not report["feasible"]:
            raise ProductionError(
                "Goal is not feasible for scheduling: " + "; ".join(report["blockers"])
            )
        humans = await self._controller_humans(goal.controller_agent_id)
        if not humans:
            raise ProductionError("No living humans available for scheduling")

        ordered_all, deps = self._ordered_operation_graph(nodes, edges, ops)
        ordered_ops = [op for op in ordered_all if op.status != "done"]
        if not ordered_ops:
            raise ProductionError("Goal has no pending operations to schedule")

        now = int(start_minute) if start_minute is not None else await self._current_minute()
        now = max(0, now)
        work_start_min = int(round(float(param("production.work_window_start_hour")) * 60))
        work_len_min = int(round(float(param("production.work_window_hours")) * 60))

        human_ids = [h.id for h in humans]
        existing = list((await self.session.execute(
            select(ProductionWorkBlock).where(
                ProductionWorkBlock.human_id.in_(human_ids),
                ProductionWorkBlock.status.in_(("scheduled", "done")),
                ProductionWorkBlock.end_minute > now,
            )
        )).scalars().all())
        busy: dict[int, list[tuple[float, float]]] = defaultdict(list)
        for block in existing:
            if allow_reschedule and block.goal_id == goal.id and block.status == "scheduled":
                continue
            busy[block.human_id].append((float(block.start_minute), float(block.end_minute)))

        def _eligible(skill_req: dict) -> list[Human]:
            found = [
                h for h in humans
                if self._can_labor(h) and all(
                    float((h.skills or {}).get(skill, 0.0)) >= float(minimum)
                    for skill, minimum in (skill_req or {}).items()
                )
            ]
            found.sort(key=lambda h: (
                -min((float((h.skills or {}).get(s, 0.0)) / float(m))
                     for s, m in (skill_req or {"general": 1}).items()),
                -float(h.energy or 0.0), h.id,
            ))
            return found

        def _next_available(human_id: int, at: int) -> int:
            cur = at
            for bs, be in sorted(busy.get(human_id, [])):
                if be <= cur:
                    continue
                if bs > cur:
                    break
                cur = int(be)
            return cur

        finish: dict[int, int] = {}
        for op in ordered_all:
            if op.status == "done":
                finish[op.id] = int(op.ended_minute or now)
        goal_start: int | None = (
            (goal.result or {}).get("scheduled_start_minute")
            if allow_reschedule else None
        )
        block_drafts: list[dict] = []
        for op in ordered_ops:
            params = dict(op.parameters or {})
            skill_req = params.get("skill") or {}
            eligible = _eligible(skill_req)
            if not eligible:
                raise ProductionError(
                    f"No living human meets competency {skill_req} for {op.process_id}"
                )
            crew_limit = int(params.get("crew_limit") or 0)
            if crew_limit > 0:
                # Fixed-size crew (e.g. one porter/investigator): pick the
                # earliest-available qualified humans so independent trips can
                # run in parallel with distinct people.
                ordered_crew = sorted(
                    enumerate(eligible),
                    key=lambda pair: (_next_available(pair[1].id, now), pair[0]),
                )
                crew_eligible = [h for _, h in ordered_crew[:crew_limit]]
            else:
                crew_eligible = eligible

            ready = max(now, max(
                (finish[pred] for pred in deps.get(op.id, set()) if pred in finish),
                default=now,
            ))
            elapsed = max(1.0, float(op.duration_minutes or 0.0))
            raw_labor = max(0.0, float(params.get("labor_minutes", elapsed)))
            # Schedule in whole-minute work blocks; round labour to nearest minute.
            labor_minutes = float(round(raw_labor)) if raw_labor > 0 else 0.0
            if raw_labor > 1e-6 and labor_minutes < 1.0:
                labor_minutes = 1.0
            op_blocks: list[dict] = []
            allocations: dict[int, float] = defaultdict(float)
            if labor_minutes <= 1e-9:
                op_start = float(ready)
                lead = crew_eligible[0]
                last_end: float | None = op_start
            else:
                remaining = labor_minutes
                day = int(ready // 1440)
                first_start: float | None = None
                last_end = None
                max_days_guard = 0
                while remaining > 1e-6:
                    max_days_guard += 1
                    if max_days_guard > 4000:
                        raise ProductionError("Scheduling exceeded 4000 days guard")
                    ws = day * 1440 + work_start_min
                    we = ws + work_len_min
                    if ready >= we:
                        day += 1
                        continue
                    t0 = (max(float(ready), float(ws))
                          if day == int(ready // 1440) else float(ws))
                    if t0 >= we:
                        day += 1
                        continue
                    candidates: list[tuple[int, int, Human, int]] = []
                    for priority, human in enumerate(crew_eligible):
                        used = 0.0
                        for bs, be in busy.get(human.id, []):
                            used += max(
                                0.0,
                                min(float(be), float(we)) - max(float(bs), float(ws)),
                            )
                        free = float(work_len_min) - used
                        if free < 1.0:
                            continue
                        max_len = int(min(remaining, free))
                        if max_len < 1:
                            continue
                        slot = self._earliest_free_slot(
                            busy.get(human.id, []), int(round(t0)), we, max_len
                        )
                        if slot is None:
                            continue
                        bs = int(round(slot[0]))
                        be = int(round(slot[1]))
                        if be <= bs:
                            continue
                        candidates.append((bs, priority, human, be))
                    if not candidates:
                        day += 1
                        continue
                    # Prefer earliest start, then competence/energy priority.
                    # This naturally parallelizes independent operations across
                    # different humans while allowing crews on large jobs.
                    candidates.sort(key=lambda item: (item[0], item[1]))
                    for bs, _, human, be in candidates:
                        if remaining <= 1e-6:
                            break
                        length = float(min(float(be - bs), remaining))
                        end = bs + length
                        if end > we:
                            end = float(we)
                        length = end - bs
                        if length < 1.0:
                            continue
                        op_blocks.append({
                            "human_id": human.id, "name": human.name,
                            "start_minute": bs, "end_minute": end,
                            "labor_minutes": length,
                        })
                        busy[human.id].append((float(bs), float(end)))
                        allocations[human.id] += length
                        remaining -= length
                        first_start = bs if first_start is None else min(first_start, bs)
                        last_end = end if last_end is None else max(last_end, end)
                    day += 1
                op_start = first_start if first_start is not None else float(ready)
                if last_end is None:
                    last_end = op_start
                lead = max(
                    crew_eligible,
                    key=lambda h: (allocations.get(h.id, 0.0), -h.id),
                )
            elapsed_end = op_start + elapsed
            op_end = max(elapsed_end, last_end if labor_minutes > 1e-9 else elapsed_end)
            op_lead = lead
            crew_summary = [
                {"human_id": h.id, "name": h.name,
                 "labor_minutes": _round(allocations.get(h.id, 0.0), 3)}
                for h in crew_eligible if allocations.get(h.id, 0.0) > 1e-6
            ] or [{"human_id": op_lead.id, "name": op_lead.name, "labor_minutes": 0.0}]
            params.update({
                "scheduled": True,
                "scheduled_start_minute": int(round(op_start)),
                "scheduled_end_minute": int(round(op_end)),
                "scheduled_lead_human_id": op_lead.id,
                "scheduled_crew": crew_summary,
                "scheduled_labor_minutes": _round(labor_minutes, 3),
            })
            op.parameters = params
            op.status = "scheduled"
            op.actor_human_id = op_lead.id
            op.started_minute = int(round(op_start))
            op.ended_minute = int(round(op_end))
            finish[op.id] = int(round(op_end))
            for b in op_blocks:
                block_drafts.append({
                    "goal_id": goal.id, "operation_id": op.id,
                    "human_id": b["human_id"],
                    "start_minute": int(round(b["start_minute"])),
                    "end_minute": int(round(b["end_minute"])),
                    "labor_minutes": _round(b["labor_minutes"], 3),
                    "status": "scheduled",
                })
            if goal_start is None:
                goal_start = int(round(op_start))

        # Create/update one ledger-custody shipment per scheduled transport trip.
        logistics = LogisticsService(self.session)
        for op in ordered_ops:
            if op.action == "transport_material" and op.status == "scheduled":
                try:
                    await logistics.ensure_shipment_for_operation(goal, op)
                except LogisticsError as exc:
                    raise ProductionError(
                        f"Shipment planning failed for operation {op.id}: {exc}"
                    ) from exc

        goal_end = max(
            [int(round(op.ended_minute)) for op in ops if op.ended_minute is not None]
            or [now]
        )
        intervals = []
        for op in ops:
            if op.started_minute is not None and op.ended_minute is not None:
                intervals.append((int(op.started_minute), 1))
                intervals.append((int(op.ended_minute), -1))
        current = 0
        peak = 0
        for _, delta in sorted(intervals, key=lambda item: (item[0], item[1])):
            current += delta
            peak = max(peak, current)

        for draft in block_drafts:
            self.session.add(ProductionWorkBlock(**draft))
        has_done = any(op.status == "done" for op in ops)
        goal.status = "in_progress" if has_done else "scheduled"
        existing_result = dict(goal.result or {})
        goal.result = {
            **existing_result,
            "scheduled": True,
            "scheduled_start_minute": goal_start,
            "scheduled_end_minute": goal_end,
            "operations": list(existing_result.get("operations") or [])
            if allow_reschedule else [],
            "peak_concurrent_operations": peak,
        }
        await self.session.flush()
        report = await self._build_report(goal)
        goal.feasibility = self._compact_report(report)
        self.session.add(EventLog(
            event_type="production_goal_scheduled",
            agent_id=goal.controller_agent_id,
            payload={
                "goal_id": goal.id,
                "scheduled_start_minute": goal_start,
                "scheduled_end_minute": goal_end,
                "operations": len(ordered_ops),
                "work_blocks": len(block_drafts),
                "peak_concurrent_operations": peak,
                "rescheduled": bool(allow_reschedule),
            },
        ))
        if commit:
            await self.session.commit()
        else:
            await self.session.flush()
        return await self.get_goal(goal.id)

    # ---------- task completion / recovery ----------
    async def _mark_node_complete_if_ready(self, node_id: int,
                                           minute: int) -> None:
        node = await self.session.get(ProductionNode, node_id)
        if node is None or node.status == "done":
            return
        node_ops = list((await self.session.execute(
            select(ProductionOperation).where(ProductionOperation.node_id == node_id)
        )).scalars().all())
        if not node_ops or not all(op.status == "done" for op in node_ops):
            return
        node.status = "done"
        extra = dict(node.extra_data or {})
        extra["completed_minute"] = int(minute)
        node.extra_data = extra
        flag_modified(node, "extra_data")

    async def _cancel_goal_pending_work(self, goal: ProductionGoal,
                                        reason: str) -> int:
        try:
            await LogisticsService(self.session).cancel_goal_shipments(
                goal.id, await self._current_minute(), reason
            )
        except Exception:
            logger.warning("Logistics shipment cancellation failed", exc_info=True)
        ops = list((await self.session.execute(
            select(ProductionOperation).where(
                ProductionOperation.goal_id == goal.id,
                ProductionOperation.status != "done",
            )
        )).scalars().all())
        for op in ops:
            op.status = "cancelled"
            op.result = {**(op.result or {}), "cancelled_reason": reason[:300]}
        blocks = list((await self.session.execute(
            select(ProductionWorkBlock).where(
                ProductionWorkBlock.goal_id == goal.id,
                ProductionWorkBlock.status == "scheduled",
            )
        )).scalars().all())
        for block in blocks:
            block.status = "cancelled"
        await self.session.flush()
        return len(ops)

    async def _reset_goal_for_reschedule(self, goal: ProductionGoal,
                                         now_minute: int,
                                         reason: str) -> None:
        ops = list((await self.session.execute(
            select(ProductionOperation).where(
                ProductionOperation.goal_id == goal.id,
                ProductionOperation.status != "done",
            )
        )).scalars().all())
        drop_keys = (
            "scheduled", "scheduled_start_minute", "scheduled_end_minute",
            "scheduled_lead_human_id", "scheduled_crew", "scheduled_labor_minutes",
        )
        for op in ops:
            params = {
                k: v for k, v in dict(op.parameters or {}).items()
                if k not in drop_keys
            }
            op.parameters = params
            flag_modified(op, "parameters")
            op.status = "planned"
            op.actor_human_id = None
            op.started_minute = None
            op.ended_minute = None
            op.result = {}
        blocks = list((await self.session.execute(
            select(ProductionWorkBlock).where(
                ProductionWorkBlock.goal_id == goal.id,
                ProductionWorkBlock.status == "scheduled",
            )
        )).scalars().all())
        for block in blocks:
            block.status = "cancelled"
        goal.status = "planned"
        goal.result = {**(goal.result or {}), "in_production": False,
                       "reschedule_reason": reason[:300]}
        await self.session.flush()

    async def _try_replan_goal(self, goal: ProductionGoal, now_minute: int,
                               error: str, attempt: int) -> int | None:
        """Replan a failed goal as a new goal from current community stocks."""
        await self._cancel_goal_pending_work(goal, f"replanning: {error}")
        spec = TaskSpec.from_dict(goal.specification or {})
        requirements = {
            k: v for k, v in (spec.result_requirements or {}).items()
            if k not in ("output_resource", "quantity", "unit")
        }
        verification = list(spec.verification or [])
        try:
            planned = await self.plan_goal(
                goal.controller_agent_id, goal.output_resource,
                goal.output_quantity, goal.output_unit,
                requirements, verification,
                title=f"{goal.title} (replanned)", commit=False,
            )
        except Exception as exc:
            logger.warning("Replanning goal #%s failed: %s", goal.id, exc)
            return None
        new_goal_id = int(planned["id"])
        if not planned["report"]["feasible"]:
            await self.cancel_goal(
                new_goal_id,
                reason="replan infeasible: " + "; ".join(planned["report"]["blockers"]),
                status="failed",
            )
            return None
        try:
            await self._schedule_goal(
                new_goal_id, start_minute=now_minute, commit=False,
                allow_reschedule=False,
            )
        except Exception as exc:
            logger.warning("Scheduling replanned goal #%s failed: %s", new_goal_id, exc)
            await self.cancel_goal(new_goal_id, reason=f"replan schedule failed: {exc}",
                                   status="failed")
            return None
        new_goal = await self.session.get(ProductionGoal, new_goal_id)
        if new_goal is not None:
            new_goal.result = {
                **(new_goal.result or {}),
                "replanned_from_goal_id": goal.id,
                "recovery_attempts": attempt,
                "replan_reason": error[:300],
            }
            flag_modified(new_goal, "result")
        old_result = dict(goal.result or {})
        history = list(old_result.get("recovery_history") or [])
        history.append({
            "minute": int(now_minute), "action": "replanned",
            "failed_goal_id": goal.id, "new_goal_id": new_goal_id,
            "reason": error[:300],
        })
        old_result.update({
            "recovery_attempts": attempt,
            "recovery_history": history,
            "replanned_to_goal_id": new_goal_id,
            "error": error[:500],
            "replanned_minute": int(now_minute),
        })
        goal.result = old_result
        goal.status = "replanned"
        goal.completed_minute = int(now_minute)
        self.session.add(EventLog(
            event_type="production_goal_replanned",
            agent_id=goal.controller_agent_id,
            payload={
                "goal_id": goal.id, "new_goal_id": new_goal_id,
                "reason": error[:300], "attempt": attempt,
            },
        ))
        self.session.add(WorldEvent(
            event_type="production_goal_replanned", sim_minute=int(now_minute),
            target_agent_id=goal.controller_agent_id,
            payload={
                "goal_id": goal.id, "new_goal_id": new_goal_id,
                "reason": error[:300],
            },
            wake_controller=True, processed=False,
        ))
        try:
            from app.services.contract_service import ContractService
            await ContractService(self.session).replace_production_goal(
                goal.id, new_goal_id, reason=error[:300]
            )
        except Exception:
            logger.warning("Updating production contract after replan failed", exc_info=True)
        await self.session.flush()
        return new_goal_id

    async def _recover_goal(self, goal: ProductionGoal,
                            op: ProductionOperation, error: str,
                            now_minute: int) -> dict | None:
        """Automatic recovery: reschedule on actor loss, replan on deficit."""
        base_attempts = int((goal.result or {}).get("recovery_attempts") or 0)
        max_attempts = int(float(param("production.max_recovery_attempts")))
        if base_attempts >= max_attempts:
            return None
        actor_loss = any(hint.lower() in error.lower() for hint in (
            "not alive", "no longer meets competency", "No living human",
            "No actor with competency",
        ))
        deficit = any(hint.lower() in error.lower() for hint in (
            "Not enough ", "does not have", "is not available",
            "Insufficient balance", "insufficient", "Reusable equipment",
            "broke down", "is broken", "needs repair",
        ))
        attempt = base_attempts
        if actor_loss:
            attempt += 1
            try:
                await self._reset_goal_for_reschedule(goal, now_minute, error)
                goal.result = {
                    **(goal.result or {}),
                    "recovery_attempts": attempt,
                }
                scheduled = await self._schedule_goal(
                    goal.id, start_minute=now_minute, commit=False,
                    allow_reschedule=True,
                )
                res = dict(goal.result or {})
                history = list(res.get("recovery_history") or [])
                history.append({
                    "minute": int(now_minute), "action": "rescheduled",
                    "failed_operation_id": op.id, "reason": error[:300],
                })
                res.update({
                    "recovery_attempts": attempt,
                    "recovery_history": history,
                    "rescheduled_minute": int(now_minute),
                    "rescheduled_work_blocks": len(scheduled.get("work_blocks") or []),
                })
                goal.result = res
                flag_modified(goal, "result")
                self.session.add(EventLog(
                    event_type="production_goal_rescheduled",
                    agent_id=goal.controller_agent_id,
                    payload={
                        "goal_id": goal.id, "operation_id": op.id,
                        "reason": error[:300], "attempt": attempt,
                        "scheduled_end_minute": scheduled["result"].get(
                            "scheduled_end_minute"
                        ),
                    },
                ))
                self.session.add(WorldEvent(
                    event_type="production_goal_rescheduled",
                    sim_minute=int(now_minute),
                    target_agent_id=goal.controller_agent_id,
                    payload={
                        "goal_id": goal.id, "reason": error[:300],
                        "scheduled_end_minute": scheduled["result"].get(
                            "scheduled_end_minute"
                        ),
                    },
                    wake_controller=True, processed=False,
                ))
                await self.session.flush()
                return {"action": "rescheduled", "goal_id": goal.id,
                        "attempt": attempt}
            except Exception as exc:
                logger.warning("Rescheduling goal #%s failed: %s", goal.id, exc)
                error = f"{error}; reschedule failed: {exc}"
                deficit = True
        if deficit and attempt < max_attempts:
            attempt += 1
            new_goal_id = await self._try_replan_goal(
                goal, now_minute, error, attempt
            )
            if new_goal_id is not None:
                return {"action": "replanned", "goal_id": goal.id,
                        "new_goal_id": new_goal_id, "attempt": attempt}
        return None

    async def process_due_operations(self, now_minute: int,
                                     commit: bool = False) -> dict:
        """Complete scheduled operations whose end minute has been reached.

        Called by WorldService.advance_clock, so production progresses
        autonomously as simulation time advances. If a scheduled actor died or
        inputs were consumed elsewhere, automatic recovery reschedules pending
        work (actor loss) or replans the goal from current stocks (deficit).
        """
        now_minute = int(now_minute)
        due = list((await self.session.execute(
            select(ProductionOperation).where(
                ProductionOperation.status == "scheduled",
                ProductionOperation.ended_minute <= now_minute,
            ).order_by(ProductionOperation.ended_minute, ProductionOperation.id)
        )).scalars().all())
        summary = {
            "completed_operations": [],
            "goals_verified": [],
            "goals_failed": [],
            "rescheduled_goals": [],
            "replanned_goals": [],
            "pending_operations": 0,
        }
        for op in due:
            # A previous failure in this loop may have rescheduled/cancelled it.
            if op.status != "scheduled" or op.ended_minute is None or \
                    int(op.ended_minute) > now_minute:
                continue
            goal = await self.session.get(ProductionGoal, op.goal_id)
            if goal is None or goal.status not in ("scheduled", "in_progress"):
                continue
            pnode = await self.session.get(ProductionNode, op.node_id)
            humans = await self._controller_humans(goal.controller_agent_id)
            human_ids = [h.id for h in humans]
            completion_minute = int(op.ended_minute or now_minute)
            try:
                record = await self._execute_operation(
                    goal, pnode, op, humans, human_ids, completion_minute,
                    scheduled_completion=True,
                )
            except Exception as exc:
                error_text = str(exc)
                op.result = {**(op.result or {}), "error": error_text}
                recovery = await self._recover_goal(
                    goal, op, error_text, now_minute
                )
                if recovery is not None:
                    if recovery["action"] == "rescheduled":
                        summary["rescheduled_goals"].append(goal.id)
                    elif recovery["action"] == "replanned":
                        summary["replanned_goals"].append(
                            recovery.get("new_goal_id")
                        )
                    await self.session.flush()
                    continue
                op.status = "failed"
                blocks = list((await self.session.execute(
                    select(ProductionWorkBlock).where(
                        ProductionWorkBlock.operation_id == op.id,
                        ProductionWorkBlock.status == "scheduled",
                    )
                )).scalars().all())
                for b in blocks:
                    b.status = "failed"
                goal.status = "failed"
                goal.completed_minute = now_minute
                goal.result = {
                    **(goal.result or {}),
                    "error": error_text,
                    "recovery_attempts": int(
                        (goal.result or {}).get("recovery_attempts") or 0
                    ),
                }
                self.session.add(EventLog(
                    event_type="production_goal_failed", agent_id=goal.controller_agent_id,
                    payload={"goal_id": goal.id, "operation_id": op.id,
                             "process_id": op.process_id, "error": error_text},
                ))
                self.session.add(WorldEvent(
                    event_type="production_goal_failed", sim_minute=now_minute,
                    target_agent_id=goal.controller_agent_id,
                    payload={"goal_id": goal.id, "error": error_text},
                    wake_controller=True, processed=False,
                ))
                summary["goals_failed"].append(goal.id)
                try:
                    from app.services.contract_service import ContractService
                    await ContractService(self.session).on_production_goal_result(
                        goal, False
                    )
                except Exception:
                    logger.warning("Contract failure settlement error", exc_info=True)
                await self.session.flush()
                continue

            blocks = list((await self.session.execute(
                select(ProductionWorkBlock).where(
                    ProductionWorkBlock.operation_id == op.id,
                    ProductionWorkBlock.status == "scheduled",
                )
            )).scalars().all())
            for b in blocks:
                b.status = "done"
            res = dict(goal.result or {})
            ops_list = list(res.get("operations") or [])
            ops_list.append(record)
            res["operations"] = ops_list
            res["in_production"] = True
            res["operations_count"] = len(ops_list)
            goal.result = res
            if goal.status == "scheduled":
                goal.status = "in_progress"
            await self._mark_node_complete_if_ready(op.node_id, completion_minute)
            await self.session.flush()
            summary["completed_operations"].append({
                "operation_id": op.id, "goal_id": goal.id,
                "process_id": op.process_id, "action": op.action,
                "ended_minute": completion_minute,
            })

            all_ops = list((await self.session.execute(
                select(ProductionOperation).where(
                    ProductionOperation.goal_id == goal.id
                )
            )).scalars().all())
            if all(x.status == "done" for x in all_ops):
                stocks = await self._stock_map(human_ids)
                produced = float(stocks.get(goal.output_resource, 0.0))
                root_verify_ok = all(
                    x.status == "done" and bool((x.result or {}).get("passed"))
                    for x in all_ops
                    if x.action == "measure_verify"
                    and (x.parameters or {}).get("is_root")
                )
                verification_passed = bool(
                    root_verify_ok and produced + EPS >= goal.output_quantity
                )
                scheduled_start = int((goal.result or {}).get("scheduled_start_minute")
                                      or goal.created_minute)
                res = dict(goal.result or {})
                res.update({
                    "produced_resource": goal.output_resource,
                    "produced_quantity": _round(
                        min(produced, goal.output_quantity)
                        if produced >= goal.output_quantity else produced, 9
                    ),
                    "community_balance_after": _round(produced, 9),
                    "verification_passed": verification_passed,
                    "verified_minute": now_minute if verification_passed else None,
                    "simulated_minutes": max(0, now_minute - scheduled_start),
                    "simulated_start_minute": scheduled_start,
                    "operations_count": len(all_ops),
                    "scheduled": True,
                })
                goal.result = res
                goal.completed_minute = now_minute if verification_passed else None
                goal.status = "verified" if verification_passed else "failed"
                report = await self._build_report(goal)
                goal.feasibility = self._compact_report(report)
                event_type = ("production_goal_verified" if verification_passed
                              else "production_goal_failed")
                self.session.add(EventLog(
                    event_type=event_type, agent_id=goal.controller_agent_id,
                    payload={
                        "goal_id": goal.id, "output_resource": goal.output_resource,
                        "output_quantity": goal.output_quantity,
                        "verified": verification_passed,
                        "simulated_minutes": max(0, now_minute - scheduled_start),
                        "operations": len(all_ops),
                    },
                ))
                self.session.add(WorldEvent(
                    event_type=event_type, sim_minute=now_minute,
                    target_agent_id=goal.controller_agent_id,
                    payload={
                        "goal_id": goal.id, "output_resource": goal.output_resource,
                        "verified": verification_passed,
                    },
                    wake_controller=True, processed=False,
                ))
                if verification_passed:
                    summary["goals_verified"].append(goal.id)
                else:
                    summary["goals_failed"].append(goal.id)
                try:
                    from app.services.contract_service import ContractService
                    await ContractService(self.session).on_production_goal_result(
                        goal, verification_passed
                    )
                except Exception:
                    logger.warning("Contract settlement error", exc_info=True)
                await self.session.flush()

        # Dispatch shipments whose scheduled departure minute has been reached
        # (cargo moves from available stock into in-transit ledger custody).
        summary["shipments_started"] = await LogisticsService(
            self.session
        ).start_due_shipments(now_minute)
        pending_count = int((await self.session.execute(
            select(func.count(ProductionOperation.id)).where(
                ProductionOperation.status.in_(("scheduled", "running"))
            )
        )).scalar_one())
        summary["pending_operations"] = pending_count
        if commit:
            await self.session.commit()
        else:
            await self.session.flush()
        return summary

    def _pick_actor(self, humans: list[Human], skill_req: dict,
                    activity: str, minutes: float) -> Human:
        hours = float(minutes) / 60.0
        cost = max(0.0, -energy_delta_per_hour(activity) * hours)
        eligible = [
            h for h in humans
            if self._can_labor(h) and all(
                float((h.skills or {}).get(skill, 0.0)) >= float(minimum)
                for skill, minimum in (skill_req or {}).items()
            )
        ]
        with_energy = [h for h in eligible if float(h.energy or 0.0) + EPS >= cost]
        if not with_energy:
            raise ProductionError(
                f"No actor with competency {skill_req or 'general'} and {_round(cost, 2)} "
                f"energy index for {activity}"
            )
        with_energy.sort(
            key=lambda h: (
                -min((float((h.skills or {}).get(s, 0.0)) / float(m))
                     for s, m in (skill_req or {"general": 1}).items()),
                -float(h.energy or 0.0),
                h.id,
            )
        )
        return with_energy[0]

    def _pick_crew(self, humans: list[Human], skill_req: dict,
                   activity: str, labor_minutes: float) -> list[tuple[Human, float]]:
        """Allocate an operation's labour hours across qualified living humans.

        One person's energy index caps at 100 (~one sustainable work day), so
        large extraction/building operations require a crew. Each crew member
        contributes hours up to their current energy capacity; total labour is
        split greedily by competence then energy.
        """
        total_hours = max(0.0, float(labor_minutes)) / 60.0
        eligible = [
            h for h in humans
            if self._can_labor(h) and all(
                float((h.skills or {}).get(skill, 0.0)) >= float(minimum)
                for skill, minimum in (skill_req or {}).items()
            )
        ]
        if not eligible:
            raise ProductionError(
                f"No living adult human meets competency requirement {skill_req or 'general'}"
            )
        if total_hours <= 1e-12:
            return [(eligible[0], 0.0)]
        delta = energy_delta_per_hour(activity)
        if delta >= 0:
            eligible.sort(key=lambda h: (-float(h.energy or 0.0), h.id))
            return [(eligible[0], total_hours)]
        cost_per_hour = -delta
        eligible.sort(
            key=lambda h: (
                -min((float((h.skills or {}).get(s, 0.0)) / float(m))
                     for s, m in (skill_req or {"general": 1}).items()),
                -float(h.energy or 0.0),
                h.id,
            )
        )
        remaining = total_hours
        capacities = {
            h.id: max(0.0, float(h.energy or 0.0) / cost_per_hour)
            for h in eligible
        }
        # Spread the work across a balanced crew instead of depleting one
        # person: aim for at most ~1 h per crew member first, expand the pool
        # only if more capacity is needed.
        desired = min(len(eligible), max(1, int(math.ceil(total_hours / 1.0))))
        pool: list[Human] = []
        pool_cap = 0.0
        for human in eligible:
            pool.append(human)
            pool_cap += capacities[human.id]
            if len(pool) >= desired and pool_cap + 1e-9 >= total_hours:
                break
        if pool_cap + 1e-9 < total_hours:
            total_capacity = sum(capacities.values())
            raise ProductionError(
                f"Qualified crew lacks energy for {activity}: needs {total_hours:.2f} h, "
                f"crew capacity {total_capacity:.2f} h with competency {skill_req or 'general'}"
            )
        crew: list[tuple[Human, float]] = []
        for human in pool:
            if remaining <= 1e-9:
                break
            share = total_hours * capacities[human.id] / pool_cap if pool_cap > 0 else 0.0
            take = min(remaining, capacities[human.id], share)
            if take > 1e-9:
                crew.append((human, take))
                remaining -= take
        # Any tiny remainder goes to the highest-capacity pool member.
        if remaining > 1e-6:
            extra = max(pool, key=lambda h: capacities[h.id])
            if crew and crew[-1][0].id == extra.id:
                crew[-1] = (extra, crew[-1][1] + remaining)
            else:
                crew.append((extra, remaining))
        return crew

    async def _accounts_for_resource(self, human_ids: list[int],
                                     resource: str,
                                     controller_agent_id: int | None = None
                                     ) -> list[Account]:
        accounts = list((await self.session.execute(
            select(Account).where(
                Account.owner_type == "human",
                Account.owner_id.in_(human_ids),
                Account.resource_type == resource,
                Account.balance > EPS,
            ).order_by(Account.id)
        )).scalars().all()) if human_ids else []
        controllers: set[int] = set()
        if controller_agent_id is not None:
            controllers.add(int(controller_agent_id))
        elif human_ids:
            rows = (await self.session.execute(
                select(Human.controller_agent_id).where(
                    Human.id.in_(human_ids),
                    Human.controller_agent_id.isnot(None),
                ).distinct()
            )).scalars().all()
            controllers.update(int(c) for c in rows if c is not None)
        if controllers:
            wh_ids = list((await self.session.execute(
                select(Warehouse.id).where(
                    Warehouse.controller_agent_id.in_(controllers)
                )
            )).scalars().all())
            if wh_ids:
                accounts.extend(list((await self.session.execute(
                    select(Account).where(
                        Account.owner_type == "warehouse",
                        Account.owner_id.in_(wh_ids),
                        Account.resource_type == resource,
                        Account.balance > EPS,
                    ).order_by(Account.id)
                )).scalars().all()))
        return accounts

    async def _consume_pack_animal_feed(self, goal: ProductionGoal,
                                        op: ProductionOperation,
                                        human_ids: list[int], params: dict,
                                        minute: int) -> list[dict]:
        feed = float(params.get("feed_kg_per_trip") or 0.0)
        if feed <= EPS:
            feed = float(param("logistics.pack_animal_feed_kg_per_trip"))
        if feed <= EPS:
            return []
        resource = str(params.get("feed_resource") or "grain")
        accounts = await self._accounts_for_resource(
            human_ids, resource, goal.controller_agent_id
        )
        available = sum(float(a.balance or 0.0) for a in accounts)
        if available + EPS < feed:
            raise ProductionError(
                f"Not enough {resource} to feed pack animal for transport "
                f"operation {op.id}: need {_round(feed)} kg, have {_round(available)}"
            )
        remaining = float(feed)
        records: list[dict] = []
        for account in accounts:
            if remaining <= EPS:
                break
            take = min(remaining, float(account.balance or 0.0))
            if take <= EPS:
                continue
            tx = await self.ledger.consume(
                account.id, take,
                description=(
                    f"Pack animal feed for transport trip "
                    f"{params.get('trip_number')}/{params.get('trips_total')} "
                    f"leg {params.get('leg_index')}/{params.get('legs_total')}: "
                    f"{_round(take)} kg {resource}"
                ),
                sim_minute=int(minute),
                initiator_agent_id=goal.controller_agent_id,
            )
            tx.meta = {
                **dict(tx.meta or {}),
                "production_goal_id": goal.id,
                "operation_id": op.id,
                "process_id": "transport_material",
                "purpose": "pack_animal_feed",
                "controller_agent_id": goal.controller_agent_id,
                "vehicle_resource": "pack_animal",
                "resource": resource,
                "input_resource": resource,
                "amount": _round(take, 6),
                "unit": account.unit or "kg",
                "feed_per_trip": _round(feed, 6),
                "trip_number": int(params.get("trip_number") or 1),
                "leg_index": int(params.get("leg_index") or 1),
                "account_id": account.id,
                "owner_type": account.owner_type,
                "owner_id": account.owner_id,
            }
            records.append({
                "transaction_id": tx.id,
                "resource": resource,
                "amount": _round(take, 6),
                "unit": account.unit or "kg",
                "account_id": account.id,
            })
            remaining -= take
        if remaining > EPS:
            raise ProductionError(
                f"Pack animal feed consumption short by {_round(remaining)} kg"
            )
        return records

    async def _pay_transport_wage(self, goal: ProductionGoal,
                                  op: ProductionOperation, actor: Human,
                                  human_ids: list[int], params: dict,
                                  shipment: LogisticsShipment,
                                  minute: int) -> dict:
        vehicle = str(
            params.get("vehicle_resource") or shipment.vehicle_resource
            or "porter"
        )
        role = "teamster" if vehicle in ("hand_cart", "pack_animal") else "porter"
        labor_hours = float(params.get("labor_minutes") or 0.0) / 60.0
        if labor_hours <= EPS:
            labor_hours = float(params.get("walking_hours") or 0.0)
        if labor_hours <= EPS:
            labor_hours = max(
                1.0, float(params.get("elapsed_minutes") or 0.0) / 60.0
            )
        walking_hours_day = float(param("travel.walking_hours_per_day"))
        labor_days = (
            labor_hours / walking_hours_day
            if walking_hours_day > 0 else labor_hours
        )
        rate = float(param("logistics.porter_wage_kg_food_per_labor_day"))
        min_wage = float(param("logistics.porter_min_wage_kg_food_per_trip"))
        multiplier = (
            float(param("logistics.teamster_wage_multiplier"))
            if role == "teamster" else 1.0
        )
        amount = round(
            max(min_wage, rate * labor_days * multiplier), 6
        )
        base_result = {
            "paid": False,
            "role": role,
            "resource": "food",
            "amount": 0.0,
            "labor_hours": _round(labor_hours, 3),
            "labor_days": _round(labor_days, 4),
            "rate": rate,
            "multiplier": multiplier,
            "actor_human_id": actor.id,
            "transaction_ids": [],
            "payments": [],
        }
        if amount <= EPS:
            return base_result
        payer_ids = [int(x) for x in human_ids if int(x) != int(actor.id)]
        accounts: list[Account] = []
        if payer_ids:
            accounts = list((await self.session.execute(
                select(Account).where(
                    Account.owner_type == "human",
                    Account.owner_id.in_(payer_ids),
                    Account.resource_type == "food",
                    Account.balance > EPS,
                ).order_by(Account.balance.desc(), Account.id)
            )).scalars().all())
        available = sum(float(a.balance or 0.0) for a in accounts)
        if available + EPS < amount:
            raise ProductionError(
                f"Insufficient food in community stock to pay {role} wage "
                f"for operation {op.id}: need {_round(amount)} kg, have "
                f"{_round(available)}"
            )
        target = await self.ledger.get_or_create_account(
            "human", actor.id, "food", "kg"
        )
        remaining = amount
        tx_ids: list[int] = []
        payments: list[dict] = []
        for account in accounts:
            if remaining <= EPS:
                break
            take = min(remaining, float(account.balance or 0.0))
            if take <= EPS:
                continue
            tx = await self.ledger.transfer(
                account.id, target.id, take, kind="logistics_wage",
                description=(
                    f"{role.capitalize()} wage to {actor.name} for shipment "
                    f"#{shipment.id} trip {params.get('trip_number')}/"
                    f"{params.get('trips_total')} leg {params.get('leg_index')}/"
                    f"{params.get('legs_total')}: {_round(take)} kg food"
                ),
                initiator_agent_id=goal.controller_agent_id,
                sim_minute=int(minute),
                meta={
                    "phase": "wage",
                    "production_goal_id": goal.id,
                    "operation_id": op.id,
                    "controller_agent_id": goal.controller_agent_id,
                    "shipment_id": shipment.id,
                    "warehouse_id": shipment.warehouse_id,
                    "trip_number": int(params.get("trip_number") or 1),
                    "leg_index": int(params.get("leg_index") or 1),
                    "vehicle_resource": vehicle,
                    "wage_role": role,
                    "worker_human_id": actor.id,
                    "payer_human_id": account.owner_id,
                    "payer_account_id": account.id,
                    "wage_resource": "food",
                    "wage_amount": _round(take, 6),
                    "total_wage": _round(amount, 6),
                    "labor_hours": _round(labor_hours, 3),
                    "labor_days": _round(labor_days, 4),
                    "rate_kg_food_per_labor_day": rate,
                    "multiplier": multiplier,
                    "distance_km": params.get("distance_km"),
                    "terrain_factor": params.get("terrain_factor"),
                },
            )
            tx_ids.append(tx.id)
            payments.append({
                "payer_human_id": account.owner_id,
                "account_id": account.id,
                "amount": _round(take, 6),
                "transaction_id": tx.id,
            })
            remaining -= take
        if remaining > EPS:
            raise ProductionError(
                f"Porter wage payment short by {_round(remaining)} kg food"
            )
        return {
            **base_result,
            "paid": True,
            "amount": amount,
            "transaction_ids": tx_ids,
            "payments": payments,
            "target_account_id": target.id,
        }

    async def _execute_operation(self, goal: ProductionGoal, pnode: ProductionNode,
                                 op: ProductionOperation, humans: list[Human],
                                 human_ids: list[int], cursor: int,
                                 scheduled_completion: bool = False) -> dict:
        params = op.parameters or {}
        skill_req = params.get("skill") or {}
        action_meta = get_action(op.action)
        action_activity = action_meta.activity
        # operation templates carry an activity; use the template's activity if
        # it is more specific than the catalogue default (e.g. measure_verify).
        activity = params.get("activity") or (
            "social" if op.action == "measure_verify" else action_activity
        )
        # Verify template activity stored implicitly via duration/action; our
        # planner used template.activity; derive from process op if available.
        # We use the catalog's activity as the physical contract here.
        if op.action in ("extract_from_deposit",):
            activity = "foraging"
        elif op.action in ("measure_verify",):
            activity = "social"
        else:
            activity = "crafting"
        elapsed_minutes = float(op.duration_minutes or 0.0)
        if elapsed_minutes <= 0:
            elapsed_minutes = 1.0
        labor_minutes = float(params.get("labor_minutes", elapsed_minutes))
        if labor_minutes < 0:
            labor_minutes = 0.0
        if scheduled_completion:
            lead_id = params.get("scheduled_lead_human_id") or op.actor_human_id
            actor = await self.session.get(Human, int(lead_id)) if lead_id else None
            if actor is None or not actor.alive:
                raise ProductionError(
                    f"Scheduled actor for {op.process_id} op#{op.seq} is not alive"
                )
            if not self._can_labor(actor):
                raise ProductionError(
                    f"Scheduled actor {actor.name} is a dependent child and cannot "
                    f"perform {op.process_id} labor"
                )
            if not all(
                float((actor.skills or {}).get(skill, 0.0)) >= float(minimum)
                for skill, minimum in (skill_req or {}).items()
            ):
                raise ProductionError(
                    f"Scheduled actor {actor.name} no longer meets competency {skill_req}"
                )
            crew: list[tuple[Human, float]] = [(actor, 0.0)]
            hours = 0.0
            energy_delta = 0.0
        else:
            crew = self._pick_crew(humans, skill_req, activity, labor_minutes)
            actor = crew[0][0]
            hours = labor_minutes / 60.0
            energy_delta = energy_delta_per_hour(activity) * hours
        # Preconditions
        missing = validate_operation(op.action, params)
        if missing:
            raise ProductionError(
                f"Operation {op.id} ({op.action}) is not executable: missing {missing}"
            )
        # Reusable equipment wear/condition check happens before any material
        # effect: a unit that breaks during this use cannot finish the product.
        equipment_usage: list[dict] = []
        equipment_svc = EquipmentService(self.session)
        for equip in params.get("equipment") or []:
            equip_resource = str(equip.get("resource") or "")
            usage = await equipment_svc.apply_use(
                goal.controller_agent_id, equip_resource, int(cursor),
                goal_id=goal.id, operation_id=op.id, process_id=op.process_id,
            )
            if usage is not None:
                equipment_usage.append(usage)
                tracked_name = str(usage.get("resource_type") or equip_resource)
                unit_bit = (
                    f" unit #{usage['unit_index']}"
                    if usage.get("unit_index") is not None else ""
                )
                if usage.get("broken"):
                    if usage.get("already_broken"):
                        raise ProductionError(
                            f"Equipment '{tracked_name}'{unit_bit} is broken; "
                            f"repair required before {op.process_id}"
                        )
                    raise ProductionError(
                        f"Equipment '{tracked_name}'{unit_bit} broke down during "
                        f"{op.process_id} (condition {usage['condition_after']}); "
                        "repair required"
                    )
        op.actor_human_id = actor.id
        if scheduled_completion:
            op.started_minute = int(params.get("scheduled_start_minute", op.started_minute or cursor))
            op.ended_minute = cursor
        else:
            op.started_minute = cursor
            op.ended_minute = cursor + max(1, int(round(elapsed_minutes)))
        op.status = "done"
        record: dict = {
            "operation_id": op.id,
            "node": pnode.node_key,
            "process_id": op.process_id,
            "seq": op.seq,
            "action": op.action,
            "actor_human_id": actor.id,
            "actor_name": actor.name,
            "started_minute": op.started_minute,
            "ended_minute": op.ended_minute,
            "duration_minutes": _round(elapsed_minutes, 3),
            "labor_minutes": _round(labor_minutes, 3),
            "energy_delta": _round(energy_delta, 4),
            "scheduled_completion": scheduled_completion,
            "equipment_usage": equipment_usage,
        }

        if params.get("step_only"):
            record["result"] = {
                "step_completed": True,
                "step": op.action,
                "elapsed_minutes": _round(elapsed_minutes, 3),
                "labor_minutes": _round(labor_minutes, 3),
                "verification": op.verification or {},
            }
        elif op.action == "extract_from_deposit":
            dep_id = int(params["deposit_id"])
            resource = str(params["resource"])
            amount = float(params["amount"])
            unit = str(params["unit"])
            source = await self.ledger.find_account("deposit", dep_id, resource)
            if source is None or float(source.balance or 0.0) + EPS < amount:
                raise ProductionError(
                    f"Deposit #{dep_id} does not have {amount} {unit} of {resource}"
                )
            target = await self.ledger.get_or_create_account(
                "human", actor.id, resource, unit
            )
            tx = await self.ledger.transfer(
                source.id, target.id, amount, kind="extraction",
                description=(f"{actor.name} extracts {amount} {unit} {resource} "
                             f"for {goal.title}"),
                initiator_agent_id=goal.controller_agent_id,
                sim_minute=cursor,
                meta={
                    "production_goal_id": goal.id,
                    "operation_id": op.id,
                    "process_id": op.process_id,
                    "deposit_id": dep_id,
                },
            )
            record["result"] = {
                "extracted": _round(amount, 9), "resource": resource,
                "unit": unit, "deposit_id": dep_id,
                "transaction_id": tx.id, "actor_account_id": target.id,
            }

        elif op.action == "maintain_tool":
            # Repair task: consume spare parts through the ledger and restore
            # the existing equipment's condition; no new equipment unit is minted.
            raw_inputs = params.get("inputs") or []
            planned_consumption: list[tuple[dict, list[tuple[Account, float]]]] = []
            for flow in raw_inputs:
                resource = flow["resource"]
                need = float(flow["amount"])
                accs = await self._accounts_for_resource(
                    human_ids, resource, goal.controller_agent_id
                )
                available = sum(float(a.balance or 0.0) for a in accs)
                if available + EPS < need:
                    raise ProductionError(
                        f"Not enough spare part {resource} for repair: "
                        f"need {need}, have {available}"
                    )
                remaining = need
                plan: list[tuple[Account, float]] = []
                for acc in accs:
                    if remaining <= EPS:
                        break
                    take = min(remaining, float(acc.balance or 0.0))
                    if take > EPS:
                        plan.append((acc, take))
                        remaining -= take
                planned_consumption.append((flow, plan))
            input_txs: list[int] = []
            input_meta: list[dict] = []
            for flow, plan in planned_consumption:
                resource = flow["resource"]
                for acc, take in plan:
                    tx = await self.ledger.consume(
                        acc.id, take,
                        description=(f"{actor.name} consumes {take} "
                                     f"{flow.get('unit', 'unit')} {resource} as a "
                                     f"spare part for {params.get('tool_ref')} repair"),
                        sim_minute=cursor,
                        initiator_agent_id=goal.controller_agent_id,
                    )
                    tx.meta = {
                        **(tx.meta or {}),
                        "production_goal_id": goal.id,
                        "operation_id": op.id,
                        "process_id": op.process_id,
                        "input_resource": resource,
                        "maintenance": True,
                        "tool_ref": params.get("tool_ref"),
                        "equipment_unit_index": int(
                            params.get("unit_index") or 1
                        ),
                        "equipment_unit_indices": list(
                            params.get("unit_indices")
                            or [int(params.get("unit_index") or 1)]
                        ),
                        "equipment_unit_count": int(
                            params.get("unit_count")
                            or len(params.get("unit_indices") or [1])
                        ),
                    }
                    input_txs.append(tx.id)
                    input_meta.append({
                        "resource": resource, "amount": _round(take, 9),
                        "unit": flow.get("unit", "unit"),
                        "account_id": acc.id, "transaction_id": tx.id,
                    })
            if not input_txs:
                raise ProductionError(
                    f"Repair operation {op.id} has no spare parts to consume"
                )
            repair = await equipment_svc.complete_repair(
                goal.controller_agent_id, str(params["tool_ref"]), int(cursor),
                actor_human_id=actor.id, goal_id=goal.id, node_id=op.node_id,
                consumed_inputs=input_meta,
                unit_index=int(params.get("unit_index") or 1),
                unit_indices=list(
                    params.get("unit_indices")
                    or [int(params.get("unit_index") or 1)]
                ),
            )
            record["consumption_transactions"] = input_txs
            record["result"] = {
                "inputs": input_meta,
                "repair": repair,
                "transaction_ids": [],
            }

        elif "inputs" in params and "outputs" in params:
            # Transformation: check reusable equipment first.
            for equip in params.get("equipment") or []:
                res = equip["resource"]
                needed = float(equip["amount"])
                accs = await self._accounts_for_resource(
                    human_ids, res, goal.controller_agent_id
                )
                have = sum(float(a.balance or 0.0) for a in accs)
                if have + EPS < needed:
                    raise ProductionError(
                        f"Reusable equipment '{res}' is not available ({have} < {needed})"
                    )
            raw_inputs = params.get("inputs") or []
            # Pre-validate all consumable inputs before changing any balance.
            planned_consumption: list[tuple[dict, list[tuple[Account, float]]]] = []
            for flow in raw_inputs:
                resource = flow["resource"]
                need = float(flow["amount"])
                accs = await self._accounts_for_resource(
                    human_ids, resource, goal.controller_agent_id
                )
                available = sum(float(a.balance or 0.0) for a in accs)
                if available + EPS < need:
                    raise ProductionError(
                        f"Not enough {resource} for {op.action}: need {need}, have {available}"
                    )
                remaining = need
                plan: list[tuple[Account, float]] = []
                for acc in accs:
                    if remaining <= EPS:
                        break
                    take = min(remaining, float(acc.balance or 0.0))
                    if take > EPS:
                        plan.append((acc, take))
                        remaining -= take
                planned_consumption.append((flow, plan))
            input_txs: list[int] = []
            input_meta: list[dict] = []
            for flow, plan in planned_consumption:
                resource = flow["resource"]
                for acc, take in plan:
                    tx = await self.ledger.consume(
                        acc.id, take,
                        description=(f"{actor.name} consumes {take} {flow.get('unit','unit')} "
                                     f"{resource} for {op.process_id} ({goal.title})"),
                        sim_minute=cursor,
                        initiator_agent_id=goal.controller_agent_id,
                    )
                    tx.meta = {
                        **(tx.meta or {}),
                        "production_goal_id": goal.id,
                        "operation_id": op.id,
                        "process_id": op.process_id,
                        "input_resource": resource,
                    }
                    input_txs.append(tx.id)
                    input_meta.append({
                        "resource": resource, "amount": _round(take, 9),
                        "unit": flow.get("unit", "unit"),
                        "account_id": acc.id, "transaction_id": tx.id,
                    })
            if not input_txs:
                raise ProductionError(f"Operation {op.id} has no consumed inputs")
            output_txs: list[int] = []
            for flow in params.get("outputs") or []:
                resource = flow["resource"]
                amount = float(flow["amount"])
                unit = flow["unit"]
                tx = await self.ledger.production_output(
                    "human", actor.id, resource, amount, unit,
                    process_id=op.process_id,
                    inputs=input_meta,
                    input_transaction_ids=input_txs,
                    description=(f"{actor.name} produces {amount} {unit} {resource} "
                                 f"via {op.process_id} for {goal.title}"),
                    sim_minute=cursor,
                    initiator_agent_id=goal.controller_agent_id,
                    meta={
                        "production_goal_id": goal.id,
                        "operation_id": op.id,
                        "node_id": pnode.id,
                        "role": flow.get("role", "output"),
                        "mass_kg": flow.get("mass_kg"),
                    },
                )
                output_txs.append(tx.id)
                record.setdefault("production_transactions", []).append({
                    "transaction_id": tx.id, "resource": resource,
                    "amount": _round(amount, 9), "unit": unit,
                    "role": flow.get("role", "output"),
                    "unit_mass_kg": flow.get("mass_kg"),
                })
            equipment_states = []
            for flow in params.get("outputs") or []:
                if (flow.get("role", "output") == "output"
                        and is_tracked_equipment(flow["resource"])):
                    amount = max(0.0, float(flow.get("amount", 0.0)))
                    if flow.get("unit") == "piece":
                        units_created = max(1, int(round(amount)))
                    else:
                        units_created = 1
                    for _unit_no in range(units_created):
                        state_record = await equipment_svc.record_produced(
                            goal.controller_agent_id, flow["resource"], int(cursor),
                            goal_id=goal.id, actor_human_id=actor.id,
                            operation_id=op.id,
                        )
                        if state_record is not None:
                            equipment_states.append(state_record)
            record["consumption_transactions"] = input_txs
            record["result"] = {
                "inputs": input_meta,
                "outputs": [
                    {"resource": f["resource"], "amount": _round(f["amount"], 9),
                     "unit": f["unit"], "role": f.get("role", "output")}
                    for f in params.get("outputs") or []
                ],
                "transaction_ids": output_txs,
                **({"equipment_states": equipment_states} if equipment_states else {}),
            }

        elif op.action == "research_assay":
            research_key = str(params.get("research_key") or "")
            props = list(params.get("parameters_to_measure") or [])
            measured = assay_measurements(research_key, props)
            if measured is None:
                raise ProductionError(
                    f"No physical assay model registered for research key "
                    f"'{research_key}'; measurement cannot be fabricated"
                )
            node = await self.session.get(ProductionNode, op.node_id)
            if node is None:
                raise ProductionError(f"Research node for operation {op.id} not found")
            completed_minute = int(cursor)
            result_obj = {
                **measured,
                "subject": params.get("subject"),
                "actor_human_id": actor.id,
                "actor_name": actor.name,
                "completed_minute": completed_minute,
                "goal_id": goal.id,
                "operation_id": op.id,
                "evidence": "field_sample_assay_record",
            }
            spec = dict(node.specification or {})
            spec["research_result"] = result_obj
            node.specification = spec
            flag_modified(node, "specification")
            extra = dict(node.extra_data or {})
            extra["research_result"] = result_obj
            extra["research_completed_minute"] = completed_minute
            node.extra_data = extra
            flag_modified(node, "extra_data")
            record["result"] = {
                "passed": True,
                "research_key": research_key,
                "subject": params.get("subject"),
                "method": measured["method"],
                "measurements": measured["measurements"],
                "uncertainty": measured["uncertainty"],
                "uncertainty_unit": measured["uncertainty_unit"],
                "completed_minute": completed_minute,
            }
            self.session.add(EventLog(
                event_type="production_research_completed",
                agent_id=goal.controller_agent_id,
                payload={
                    "goal_id": goal.id, "node_id": node.id,
                    "research_key": research_key,
                    "actor_human_id": actor.id,
                    "measurements": measured["measurements"],
                    "completed_minute": completed_minute,
                },
            ))

        elif op.action == "transport_material":
            resource = str(params["resource"])
            amount = float(params["amount"])
            unit = str(params.get("unit") or "unit")
            node = await self.session.get(ProductionNode, op.node_id)
            completed_minute = int(cursor)
            vehicle = str(params.get("vehicle_resource") or "porter")
            feed_records: list[dict] = []
            if vehicle == "hand_cart":
                cart_usage = await equipment_svc.apply_use(
                    goal.controller_agent_id, "hand_cart", completed_minute,
                    goal_id=goal.id, operation_id=op.id,
                    process_id="transport_material",
                    load_mass_kg=float(params.get("load_mass_kg") or 0.0),
                    capacity_kg=float(params.get("capacity_kg") or 0.0),
                    terrain_factor=float(params.get("terrain_factor") or 1.0),
                )
                if cart_usage is not None:
                    record.setdefault("equipment_usage", []).append(cart_usage)
                    if cart_usage.get("broken"):
                        op.status = "failed"
                        unit_bit = f" unit #{cart_usage.get('unit_index')}"
                        if cart_usage.get("already_broken"):
                            raise ProductionError(
                                f"Equipment 'hand_cart'{unit_bit} is broken; "
                                "repair required before transport_material"
                            )
                        raise ProductionError(
                            f"Equipment 'hand_cart'{unit_bit} broke down during "
                            f"transport_material (condition "
                            f"{cart_usage.get('condition_after')}); repair required"
                        )
            elif vehicle == "pack_animal":
                # Feed is physically consumed for the trip before transport.
                feed_records = await self._consume_pack_animal_feed(
                    goal, op, human_ids, params, completed_minute,
                )
                pack_usage = await equipment_svc.apply_use(
                    goal.controller_agent_id, "pack_animal", completed_minute,
                    goal_id=goal.id, operation_id=op.id,
                    process_id="transport_material",
                    load_mass_kg=float(params.get("load_mass_kg") or 0.0),
                    capacity_kg=float(params.get("capacity_kg") or 0.0),
                    terrain_factor=float(params.get("terrain_factor") or 1.0),
                    empty_fraction=float(param(
                        "logistics.pack_animal_empty_wear_fraction"
                    )),
                )
                if pack_usage is not None:
                    record.setdefault("equipment_usage", []).append(pack_usage)
                    if pack_usage.get("broken"):
                        op.status = "failed"
                        unit_bit = f" unit #{pack_usage.get('unit_index')}"
                        if pack_usage.get("already_broken"):
                            raise ProductionError(
                                f"Equipment 'pack_animal'{unit_bit} is broken; "
                                "rest/feed recovery required before transport_material"
                            )
                        raise ProductionError(
                            f"Equipment 'pack_animal'{unit_bit} broke down during "
                            f"transport_material (condition "
                            f"{pack_usage.get('condition_after')}); rest/feed "
                            "repair required"
                        )
            logistics = LogisticsService(self.session)
            shipment = await logistics.get_shipment_for_operation(op.id)
            if shipment is None:
                shipment = await logistics.ensure_shipment_for_operation(
                    goal, op, depart_minute=completed_minute,
                    arrive_minute=completed_minute,
                )
            wage = await self._pay_transport_wage(
                goal, op, actor, human_ids, params, shipment, completed_minute,
            )
            try:
                if shipment.status == "planned":
                    await logistics.dispatch(
                        shipment, completed_minute, goal_id=goal.id,
                        initiator_agent_id=goal.controller_agent_id,
                    )
                if shipment.status == "in_transit":
                    delivered = await logistics.deliver(
                        shipment, completed_minute, goal_id=goal.id,
                        initiator_agent_id=goal.controller_agent_id,
                    )
                elif shipment.status == "delivered":
                    delivered = {
                        "shipment_id": shipment.id,
                        "status": "delivered",
                        "already_delivered": True,
                        "warehouse_id": shipment.warehouse_id,
                        "delivery_transaction_id": (
                            shipment.extra_data or {}
                        ).get("delivery_transaction_id"),
                        "delivered_minute": shipment.delivered_minute,
                    }
                else:
                    raise ProductionError(
                        f"Shipment #{shipment.id} for operation {op.id} is "
                        f"'{shipment.status}' and cannot be delivered"
                    )
            except LogisticsError as exc:
                raise ProductionError(str(exc)) from exc
            shipment = await self.session.get(LogisticsShipment, shipment.id)
            extra_shipment = shipment.extra_data or {}
            delivery = {
                "shipment_id": shipment.id,
                "resource": resource,
                "amount": _round(amount, 9),
                "unit": unit,
                "mass_kg": _round(shipment.mass_kg, 6),
                "deposit_id": params.get("deposit_id"),
                "from_region_id": params.get("from_region_id"),
                "to_region_id": params.get("to_region_id"),
                "distance_km": params.get("distance_km"),
                "round_trip_distance_km": params.get("round_trip_distance_km"),
                "porter_human_id": actor.id,
                "porter_name": actor.name,
                "delivered_minute": completed_minute,
                "delivery_verified": True,
                "ledger_transfer": True,
                "warehouse_id": shipment.warehouse_id,
                "warehouse_account_id": delivered.get("warehouse_account_id"),
                "dispatch_transaction_ids": list(
                    extra_shipment.get("dispatch_transaction_ids") or []
                ),
                "delivery_transaction_id": delivered.get("delivery_transaction_id"),
                "trip_number": int(params.get("trip_number") or 1),
                "trips_total": int(params.get("trips_total") or 1),
                "leg_index": int(params.get("leg_index") or 1),
                "legs_total": int(params.get("legs_total") or 1),
                "route_id": params.get("route_id") or shipment.route_id,
                "route_regions": list(
                    params.get("route_regions")
                    or extra_shipment.get("route_regions") or []
                ),
                "staging": bool(params.get("staging")),
                "waypoint_region_id": params.get("waypoint_region_id"),
                "load_mass_kg": params.get("load_mass_kg"),
                "vehicle_resource": vehicle,
                "terrain_factor": params.get("terrain_factor"),
                "route_terrain_factor": params.get("route_terrain_factor"),
                "feed_consumed": feed_records,
                "wage": wage,
                "fees": delivered.get("fees") or [],
                "fee_transaction_ids": delivered.get("fee_transaction_ids") or [],
            }
            if node is not None:
                extra = dict(node.extra_data or {})
                extra["delivery"] = delivery
                deliveries = list(extra.get("deliveries") or [])
                deliveries.append(delivery)
                extra["deliveries"] = deliveries
                extra["delivered_minute"] = completed_minute
                extra["last_shipment_id"] = shipment.id
                node.extra_data = extra
                flag_modified(node, "extra_data")
            record["result"] = {
                "passed": True,
                "delivered": _round(amount, 9),
                "resource": resource,
                "unit": unit,
                "delivered_to_human_id": actor.id,
                "delivered_minute": completed_minute,
                "stock_verified": True,
                "delivery": delivery,
                "shipment_id": shipment.id,
                "shipment_status": shipment.status,
                "warehouse_id": shipment.warehouse_id,
                "route_id": delivery["route_id"],
                "leg_index": delivery["leg_index"],
                "legs_total": delivery["legs_total"],
                "dispatch_transaction_ids": delivery["dispatch_transaction_ids"],
                "delivery_transaction_id": delivery["delivery_transaction_id"],
                "terrain_factor": delivery["terrain_factor"],
                "wage_transaction_ids": (wage or {}).get("transaction_ids") or [],
                "wage_amount": (wage or {}).get("amount", 0.0),
                "feed_transaction_ids": [
                    row["transaction_id"] for row in feed_records
                ],
                "fee_transaction_ids": delivery["fee_transaction_ids"],
            }
            self.session.add(EventLog(
                event_type="production_logistics_delivered",
                agent_id=goal.controller_agent_id,
                payload={
                    "goal_id": goal.id, "node_id": op.node_id,
                    "resource": resource, "amount": amount,
                    "from_region_id": params.get("from_region_id"),
                    "to_region_id": params.get("to_region_id"),
                    "porter_human_id": actor.id,
                    "completed_minute": completed_minute,
                    "shipment_id": shipment.id,
                    "warehouse_id": shipment.warehouse_id,
                    "delivery_transaction_id": delivery["delivery_transaction_id"],
                    "trip_number": delivery["trip_number"],
                    "trips_total": delivery["trips_total"],
                    "leg_index": delivery["leg_index"],
                    "legs_total": delivery["legs_total"],
                    "route_id": delivery["route_id"],
                    "staging": delivery["staging"],
                    "waypoint_region_id": delivery["waypoint_region_id"],
                    "terrain_factor": delivery["terrain_factor"],
                    "wage_amount": (wage or {}).get("amount", 0.0),
                    "wage_role": (wage or {}).get("role"),
                    "wage_transaction_ids": (wage or {}).get("transaction_ids") or [],
                    "feed_transaction_ids": [
                        row["transaction_id"] for row in feed_records
                    ],
                    "fee_transaction_ids": delivery["fee_transaction_ids"],
                },
            ))

        elif op.action == "measure_verify":
            target_resource = str(params["target_resource"])
            qty = float(params["quantity"])
            accs = await self._accounts_for_resource(
                    human_ids, target_resource, goal.controller_agent_id
                )
            balance = sum(float(a.balance or 0.0) for a in accs)
            criteria = normalize_verification(params.get("criteria"))
            process = self.registry.get(op.process_id or "")
            mass_ok = process.mass_balance_ok() if process else True
            checks = []
            all_criteria_ok = True
            for criterion in criteria:
                # deterministic simulation check: the criterion is satisfied
                # when the product exists in the measured quantity and the
                # verified process mass balance holds.
                ok = balance + EPS >= qty and mass_ok
                if not ok:
                    all_criteria_ok = False
                checks.append({"criterion": criterion["criterion"], "ok": ok,
                               "method": criterion["method"]})
            if params.get("is_root"):
                required_ok = balance + EPS >= goal.output_quantity and \
                    bool(normalize_verification(goal.specification.get("verification")))
            else:
                required_ok = True
            passed = bool(all_criteria_ok and required_ok)
            record["result"] = {
                "passed": passed,
                "target_resource": target_resource,
                "measured_balance": _round(balance, 9),
                "required_quantity": qty,
                "mass_balance_ok": mass_ok,
                "checks": checks,
                "is_root": bool(params.get("is_root")),
                "measurements": params.get("measurements") or {},
            }
            if not passed:
                op.status = "failed"
                raise ProductionError(
                    f"Verification failed for {op.process_id} on {target_resource}: "
                    f"balance {balance} < {qty} or criteria failed"
                )

        else:
            raise ProductionError(
                f"Operation action '{op.action}' has no executor implementation"
            )

        # Apply physical effort to each crew member after successful action.
        # For clock-scheduled operations the effort was already simulated by
        # RoutineService during the reserved work blocks; do not charge twice.
        if scheduled_completion:
            crew_info = list(params.get("scheduled_crew") or [])
            total_energy_delta = 0.0
        else:
            crew_info = []
            total_energy_delta = 0.0
            for member, member_hours in crew:
                member_delta = energy_delta_per_hour(activity) * member_hours
                member.energy = max(0.0, min(100.0, float(member.energy or 0.0) + member_delta))
                member.hunger = max(0.0, min(100.0, (
                    float(member.hunger or 0.0) + hunger_per_hour(activity) * member_hours
                )))
                total_energy_delta += member_delta
                crew_info.append({
                    "human_id": member.id,
                    "name": member.name,
                    "labor_minutes": _round(member_hours * 60.0, 3),
                    "energy_delta": _round(member_delta, 4),
                })
        record["crew"] = crew_info
        record["energy_delta"] = _round(total_energy_delta, 4)
        record["actor_human_id"] = actor.id
        record["actor_name"] = actor.name
        # Stage 32: real work contributes to emergent profession/cultural practice.
        try:
            from app.services.culture_service import CultureService
            practice_key = self._practice_key_for_operation(op, params)
            practice_minutes = max(1.0, labor_minutes if labor_minutes > 0 else elapsed_minutes)
            await CultureService(self.session).record_practice(
                actor.id, practice_key, practice_minutes, int(cursor),
                process_id=op.process_id, region_id=actor.region_id,
            )
            record["practice"] = {
                "practice_key": practice_key,
                "minutes": _round(practice_minutes, 3),
                "profession": actor.profession or "",
            }
        except Exception:
            logger.warning("operation practice recording failed", exc_info=True)
        op.result = {**(record.get("result") or {}), "crew": crew_info}
        if not scheduled_completion:
            op.energy_cost_index = max(0.0, round(-total_energy_delta, 4))
        await self.session.flush()
        return record

    @staticmethod
    def _practice_key_for_operation(op: ProductionOperation,
                                    params: dict | None = None) -> str:
        action = str(op.action or "")
        process_id = str(op.process_id or "").lower()
        if action == "transport_material":
            return "transport"
        if action == "research_assay":
            return "researching"
        if action == "maintain_tool" or op.category == "maintenance":
            return "repairing"
        if op.category == "extraction" or action in (
            "extract_from_deposit", "gather_surface",
        ):
            return "extraction"
        if process_id.startswith("build_") or action == "build_structure":
            return "building"
        if any(token in process_id for token in (
            "smelt", "forge", "refine", "cast", "roll", "bof", "blast",
            "coke", "calcine", "separate_air", "press", "oil",
        )):
            return "smithing"
        if process_id.startswith("assemble") or action == "assemble_parts":
            return "crafting"
        return "crafting"

    # ---------- serialization / queries ----------
    @staticmethod
    def _serialize_node(node: ProductionNode) -> dict:
        return {
            "id": node.id, "key": node.node_key, "kind": node.kind,
            "label": node.label, "resource_type": node.resource_type,
            "unit": node.unit, "required_quantity": node.required_quantity,
            "status": node.status, "reusable": node.reusable,
            "region_id": node.region_id,
            "specification": node.specification or {},
            "extra_data": node.extra_data or {},
        }

    @staticmethod
    def _serialize_edge(edge: ProductionEdge) -> dict:
        return {
            "id": edge.id, "source_node_id": edge.source_node_id,
            "target_node_id": edge.target_node_id, "relation": edge.relation,
            "requirement_group": edge.requirement_group,
            "group_logic": edge.group_logic, "role": edge.role,
            "quantity": edge.quantity, "unit": edge.unit,
            "selected": edge.selected, "extra_data": edge.extra_data or {},
        }

    @staticmethod
    def _serialize_op(op: ProductionOperation) -> dict:
        return {
            "id": op.id, "node_id": op.node_id, "process_id": op.process_id,
            "seq": op.seq, "category": op.category, "action": op.action,
            "detail_level": op.detail_level, "parameters": op.parameters or {},
            "preconditions": op.preconditions or [],
            "verification": op.verification or {}, "status": op.status,
            "actor_human_id": op.actor_human_id,
            "duration_minutes": op.duration_minutes,
            "started_minute": op.started_minute,
            "ended_minute": op.ended_minute,
            "energy_cost_index": op.energy_cost_index,
            "result": op.result or {},
        }

    async def get_goal(self, goal_id: int) -> dict:
        goal, nodes, edges, ops = await self._load_goal_parts(goal_id)
        blocks = list((await self.session.execute(
            select(ProductionWorkBlock).where(ProductionWorkBlock.goal_id == goal_id)
            .order_by(ProductionWorkBlock.start_minute, ProductionWorkBlock.id)
        )).scalars().all())
        report = await self._build_report(goal)
        return {
            "id": goal.id,
            "controller_agent_id": goal.controller_agent_id,
            "title": goal.title,
            "output_resource": goal.output_resource,
            "output_quantity": goal.output_quantity,
            "output_unit": goal.output_unit,
            "status": goal.status,
            "specification": goal.specification or {},
            "spec": goal.specification or {},
            "feasibility": self._compact_report(report),
            "report": report,
            "result": goal.result or {},
            "created_minute": goal.created_minute,
            "completed_minute": goal.completed_minute,
            "nodes": [self._serialize_node(n) for n in nodes],
            "edges": [self._serialize_edge(e) for e in edges],
            "operations": [self._serialize_op(op) for op in ops],
            "work_blocks": [{
                "id": b.id, "operation_id": b.operation_id,
                "human_id": b.human_id, "start_minute": b.start_minute,
                "end_minute": b.end_minute, "labor_minutes": b.labor_minutes,
                "status": b.status,
            } for b in blocks],
        }

    async def cancel_goal(self, goal_id: int, reason: str = "",
                          status: str = "cancelled") -> dict:
        """Cancel a planned/scheduled goal and its pending work blocks."""
        goal = await self.session.get(ProductionGoal, goal_id)
        if goal is None:
            raise ProductionError(f"Production goal {goal_id} not found")
        try:
            await LogisticsService(self.session).cancel_goal_shipments(
                goal_id, await self._current_minute(), reason
            )
        except Exception:
            logger.warning("Logistics shipment cancellation failed", exc_info=True)
        ops = list((await self.session.execute(
            select(ProductionOperation).where(
                ProductionOperation.goal_id == goal_id,
                ProductionOperation.status.in_(("planned", "scheduled", "running")),
            )
        )).scalars().all())
        for op in ops:
            op.status = "cancelled"
            op.result = {**(op.result or {}), "cancelled_reason": reason}
        blocks = list((await self.session.execute(
            select(ProductionWorkBlock).where(
                ProductionWorkBlock.goal_id == goal_id,
                ProductionWorkBlock.status == "scheduled",
            )
        )).scalars().all())
        for block in blocks:
            block.status = "cancelled"
        goal.status = status
        goal.result = {**(goal.result or {}), "cancelled_reason": reason}
        await self.session.flush()
        return {"goal_id": goal_id, "status": status, "cancelled_operations": len(ops)}

    async def get_report(self, goal_id: int) -> dict:
        goal = await self.session.get(ProductionGoal, goal_id)
        if goal is None:
            raise ProductionError(f"Production goal {goal_id} not found")
        return await self._build_report(goal)

    async def list_goals(self, controller_agent_id: int | None = None,
                         limit: int = 50) -> list[dict]:
        query = select(ProductionGoal).order_by(ProductionGoal.id.desc()).limit(limit)
        if controller_agent_id is not None:
            query = query.where(ProductionGoal.controller_agent_id == controller_agent_id)
        goals = (await self.session.execute(query)).scalars().all()
        return [{
            "id": g.id, "controller_agent_id": g.controller_agent_id,
            "title": g.title, "output_resource": g.output_resource,
            "output_quantity": g.output_quantity, "output_unit": g.output_unit,
            "status": g.status,
            "feasible": bool((g.feasibility or {}).get("feasible")),
            "ready_to_execute": bool((g.feasibility or {}).get("ready_to_execute")),
            "created_minute": g.created_minute,
            "completed_minute": g.completed_minute,
        } for g in goals]

    def list_processes(self) -> dict:
        return {
            "registry_valid": self.registry.validate_all(),
            "processes": self.registry.summary(),
        }

    def get_process(self, process_id: str) -> dict:
        process = self.registry.get(process_id)
        if process is None:
            raise ProductionError(f"Process '{process_id}' not found")
        return {
            "process": process.as_dict(),
            "validation": self.registry.validate_process(process),
            "mass_balance": {
                "input_kg": process.input_mass_kg(),
                "output_kg": process.output_mass_kg(),
                "ok": process.mass_balance_ok(),
            },
        }
