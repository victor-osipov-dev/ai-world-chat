"""Configurable scenario knobs for the world simulation.

Settings live in `world_settings` (key/value JSON) with typed defaults defined
here. Experiments apply a preset (for example "birth_rate_minimum") to a fresh
world, advance it and compare the resulting metrics with a baseline run.

Only keys declared in `SCENARIO_DEFAULTS` can be changed, so a typo can never
silently alter an experiment.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.parameters import get as param
from app.models.models import WorldSetting

SCENARIO_DEFAULTS: dict[str, object] = {
    # Demography (Stage 10)
    "demography.enabled": True,
    "demography.fertility_multiplier": 1.0,
    "demography.mortality_multiplier": 1.0,
    "demography.gestation_days": param("demography.gestation_days"),
    "demography.min_parent_age": param("demography.min_reproductive_age"),
    "demography.max_mother_age": param("demography.max_mother_age"),
    "demography.max_father_age": param("demography.max_father_age"),
    # Annual epidemiological rates converted to per-day probabilities.
    "demography.base_conception_chance": round(
        param("demography.fertility_births_per_woman_year") / 365.0, 8
    ),
    "demography.infant_mortality": round(
        param("demography.infant_mortality_per_year") / 365.0, 8
    ),
    "demography.adult_mortality": round(
        param("demography.adult_mortality_per_year") / 365.0, 8
    ),
    "demography.old_age_mortality": round(
        param("demography.old_age_mortality_per_year") / 365.0, 8
    ),
    "demography.lifespan_years": param("demography.max_lifespan_years"),
    "demography.maternal_health_min": param("demography.maternal_health_min"),
    "demography.max_births_per_step": param("demography.max_births_per_step"),
    # Markets and news (Stage 11). Prices are emergent from orders/trades, so
    # there is deliberately no "news -> price" knob.
    "market.enabled": True,
    # Android labor (Stage 12)
    "androids.enabled": True,
    "androids.count_per_controller": 0,
    "androids.max_per_controller": param("android.max_per_controller"),
    "androids.labor_equivalent": param("android.labor_equivalent"),
    "androids.work_rate_per_hour": param("android.work_kg_per_hour"),
    # Energy index is a percentage of the battery: kW draw / battery kWh × 100.
    "androids.energy_per_work_hour": round(
        param("android.work_power_kw") / param("android.battery_kwh") * 100.0, 3
    ),
    "androids.recharge_per_hour": round(
        param("android.recharge_power_kw") / param("android.battery_kwh") * 100.0, 3
    ),
}

# Lab presets: each is a short human-readable experiment.
SCENARIO_PRESETS: dict[str, dict] = {
    "baseline": {
        "description": "Unchanged world: natural fertility and mortality.",
        "changes": {},
    },
    "birth_rate_minimum": {
        "description": "What if fertility collapses to the minimum?",
        "changes": {"demography.fertility_multiplier": 0.01},
    },
    "population_boom": {
        "description": "What if fertility triples?",
        "changes": {"demography.fertility_multiplier": 3.0},
    },
    "high_mortality": {
        "description": "What if mortality (disease, disaster) is 10x?",
        "changes": {"demography.mortality_multiplier": 10.0},
    },
    "rapid_generations": {
        "description": "Lab shortcut: 30-day gestation to observe generations quickly.",
        "changes": {"demography.gestation_days": 30.0},
    },
    "market_news": {
        "description": "What if major news reaches the agents? (drought + discovery; no automatic repricing)",
        "changes": {},
    },
    "androids": {
        "description": "What if a community acquires one android? (1 per controller, extremely expensive)",
        "changes": {"androids.count_per_controller": 1},
    },
}

# News published when a scenario starts (deterministic, so runs are comparable).
SCENARIO_NEWS: dict[str, list[dict]] = {
    "market_news": [
        {
            "headline": "Drought hits the Horn of Africa: food and water shortages",
            "category": "drought",
            "resource_type": None,
            "sentiment": -1.0,
            "magnitude": -0.3,
            "expires_days": 14,
        },
        {
            "headline": "New fishing grounds discovered near Lake Turkana",
            "category": "discovery",
            "resource_type": "fish",
            "sentiment": 0.8,
            "magnitude": 0.25,
            "expires_days": 10,
        },
    ],
}


class ScenarioService:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_settings(self) -> dict:
        """Defaults merged with persisted overrides."""
        result = dict(SCENARIO_DEFAULTS)
        rows = (await self.session.execute(select(WorldSetting))).scalars().all()
        for row in rows:
            if row.key in result:
                result[row.key] = row.value
        return result

    async def get(self, key: str, default=None):
        if key not in SCENARIO_DEFAULTS:
            raise ValueError(f"Unknown scenario setting: {key}")
        return (await self.get_settings()).get(key, default)

    @staticmethod
    def _coerce(key: str, value):
        default = SCENARIO_DEFAULTS[key]
        if isinstance(default, bool):
            if not isinstance(value, bool):
                raise ValueError(f"{key} must be a boolean")
            return value
        if isinstance(default, int) and not isinstance(default, bool):
            try:
                number = int(value)
            except (TypeError, ValueError):
                raise ValueError(f"{key} must be an integer")
            if number < 0:
                raise ValueError(f"{key} must be non-negative")
            return number
        if isinstance(default, float):
            try:
                number = float(value)
            except (TypeError, ValueError):
                raise ValueError(f"{key} must be a number")
            if number < 0:
                raise ValueError(f"{key} must be non-negative")
            return number
        return value

    @staticmethod
    def _validate_range(key: str, value) -> None:
        if key.endswith("_multiplier") and value > 1000:
            raise ValueError(f"{key} must be <= 1000")
        if key.endswith("_chance") and value > 1:
            raise ValueError(f"{key} must be between 0 and 1")
        if key.endswith("_days") and value > 720:
            raise ValueError(f"{key} must be <= 720 days")
        if key.endswith("_age") or key.endswith("_years"):
            if value > 120:
                raise ValueError(f"{key} must be <= 120")

    async def set_settings(self, changes: dict, commit: bool = True) -> dict:
        """Validate and persist a batch of scenario changes."""
        if not isinstance(changes, dict) or not changes:
            raise ValueError("changes must be a non-empty object")
        unknown = [k for k in changes if k not in SCENARIO_DEFAULTS]
        if unknown:
            raise ValueError(f"Unknown scenario settings: {', '.join(sorted(unknown))}")
        applied: dict = {}
        for key, raw in changes.items():
            value = self._coerce(key, raw)
            self._validate_range(key, value)
            row = (await self.session.execute(
                select(WorldSetting).where(WorldSetting.key == key)
            )).scalar_one_or_none()
            if row is None:
                row = WorldSetting(key=key, value=value)
                self.session.add(row)
            else:
                row.value = value
            applied[key] = value
        if commit:
            await self.session.commit()
        else:
            await self.session.flush()
        return applied

    async def reset(self, commit: bool = True) -> int:
        """Remove all overrides, returning to the declared defaults."""
        rows = (await self.session.execute(select(WorldSetting))).scalars().all()
        for row in rows:
            await self.session.delete(row)
        if commit:
            await self.session.commit()
        else:
            await self.session.flush()
        return len(rows)

    async def apply_preset(self, name: str, commit: bool = True) -> dict:
        preset = SCENARIO_PRESETS.get(name)
        if preset is None:
            raise ValueError(f"Unknown scenario preset: {name}")
        if not preset["changes"]:
            return {}
        return await self.set_settings(preset["changes"], commit=commit)

    @staticmethod
    def scripted_news(name: str) -> list[dict]:
        """Deterministic news items published at the start of a scenario."""
        return [dict(item) for item in SCENARIO_NEWS.get(name, [])]

    @staticmethod
    def catalog() -> list[dict]:
        return [
            {"name": name, "description": preset["description"], "changes": preset["changes"]}
            for name, preset in SCENARIO_PRESETS.items()
        ]
