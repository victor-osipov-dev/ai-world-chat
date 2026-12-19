"""Terrain classification and route surface multipliers (Stage 34).

The seeded world provides real place coordinates and a biome/land-cover text
for each region. Without a digital elevation model, terrain difficulty is a
registered low-confidence proxy: biome keywords map to a class
(grassland/riverine/arid/wetland/boreal/plateau/forest/highland) whose
multiplier lives in `logistics.terrain_factor_<class>` parameters. It is used
for loaded-cart wear and route choice, not presented as a measured friction or
slope coefficient.
"""
from __future__ import annotations

from app.core.parameters import get as param

_TERRAIN_KEYWORDS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("mountain", "highland", "andes"), "highland"),
    (("plateau", "highveld"), "plateau"),
    (("rainforest", "forest"), "forest"),
    (("taiga", "boreal"), "boreal"),
    (("delta", "mangrove", "swamp", "wetland"), "wetland"),
    (("desert", "semi-arid", "arid", "salt flat"), "arid"),
    (("river", "alluvial", "lake", "freshwater", "basin"), "riverine"),
    (("savanna", "grassland", "scrubland"), "grassland"),
)


def terrain_class(region) -> str:
    text = str(getattr(region, "biome", "") or "").lower()
    for tokens, name in _TERRAIN_KEYWORDS:
        if any(token in text for token in tokens):
            return name
    return "grassland"


def terrain_factor_for_class(terrain: str) -> float:
    name = str(terrain or "grassland").lower()
    key = f"logistics.terrain_factor_{name}"
    try:
        return float(param(key))
    except KeyError:
        return float(param("logistics.terrain_factor_grassland"))


def region_terrain_factor(region) -> float:
    if region is None:
        return 1.0
    return terrain_factor_for_class(terrain_class(region))


def route_terrain_avg(regions: list) -> float:
    """Average terrain multiplier over the regions a route crosses."""
    if not regions:
        return 1.0
    return round(
        sum(region_terrain_factor(region) for region in regions) / len(regions), 6
    )


def route_terrain_for_path(leg_paths: list[tuple], region_lookup: dict) -> dict:
    """Terrain metadata for a multi-leg route.

    `leg_paths` yields (from_region_id, to_region_id, distance_km). Each leg
    uses the average terrain multiplier of its endpoints; whole-route average
    is distance-weighted.
    """
    legs: list[dict] = []
    weighted_sum = 0.0
    total_distance = 0.0
    for from_id, to_id, distance in leg_paths:
        left = region_lookup.get(int(from_id))
        right = region_lookup.get(int(to_id))
        factors = [region_terrain_factor(r) for r in (left, right) if r is not None]
        factor = round(sum(factors) / len(factors), 6) if factors else 1.0
        classes = [terrain_class(r) for r in (left, right) if r is not None]
        legs.append({
            "from_region_id": int(from_id),
            "to_region_id": int(to_id),
            "distance_km": round(float(distance), 3),
            "terrain_factor": factor,
            "terrain_classes": classes,
        })
        weighted_sum += factor * float(distance)
        total_distance += float(distance)
    overall = (round(weighted_sum / total_distance, 6)
               if total_distance > 0 else 1.0)
    return {
        "route_terrain_factor": overall,
        "legs": legs,
    }


def region_edge_cost(left, right, from_id: int, to_id: int) -> dict:
    """Great-circle distance plus terrain-weighted cost for a route edge."""
    import math

    lat1, lon1 = math.radians(float(left.lat)), math.radians(float(left.lon))
    lat2, lon2 = math.radians(float(right.lat)), math.radians(float(right.lon))
    a = (math.sin((lat2 - lat1) / 2.0) ** 2
         + math.cos(lat1) * math.cos(lat2)
         * math.sin((lon2 - lon1) / 2.0) ** 2)
    distance = 6371.0088 * 2.0 * math.asin(min(1.0, math.sqrt(a)))
    factor = (region_terrain_factor(left) + region_terrain_factor(right)) / 2.0
    return {
        "from_region_id": int(from_id),
        "to_region_id": int(to_id),
        "distance_km": round(distance, 3),
        "terrain_factor": round(factor, 6),
        "terrain_cost_km": round(distance * factor, 3),
    }


def terrain_weighted_path_cost(region_ids: list[int], regions: dict) -> dict:
    """Sum raw and terrain-weighted edge costs along an explicit region path."""
    raw = 0.0
    weighted = 0.0
    edges: list[dict] = []
    for from_id, to_id in zip(region_ids, region_ids[1:]):
        left, right = regions.get(int(from_id)), regions.get(int(to_id))
        if left is None or right is None:
            continue
        edge = region_edge_cost(left, right, from_id, to_id)
        raw += edge["distance_km"]
        weighted += edge["terrain_cost_km"]
        edges.append(edge)
    return {
        "distance_km": round(raw, 3),
        "terrain_cost_km": round(weighted, 3),
        "edges": edges,
    }
