"""Central registry of simulation parameters with units and real-world sources.

Every non-trivial constant used by the simulation lives here instead of being
a magic literal inside a service. Each entry records:

- ``value``  - the number (or string) used by the code,
- ``unit``   - its physical/social unit (kcal/day, L/day, h, kg, kWh, ...),
- ``source`` - the real-world basis (study, standard or reference range),
- ``description`` and ``group`` for documentation and the UI.

Indices such as ``health`` (0 = death, 100 = age-appropriate baseline), ``hunger``
(percent of the daily energy requirement unmet) and ``energy`` (percent of the
daily work capacity available) are normalized *indices*, but they are anchored
to physical quantities below - they are not arbitrary "100 of something".
"""
from __future__ import annotations

from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Parameter:
    key: str
    value: float | int | str
    unit: str
    source: str
    description: str = ""
    group: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


HOURS_PER_DAY = 24
MINUTES_PER_HOUR = 60
MINUTES_PER_DAY = HOURS_PER_DAY * MINUTES_PER_HOUR
DAYS_PER_YEAR = 365
MINUTES_PER_YEAR = MINUTES_PER_DAY * DAYS_PER_YEAR


def _p(key, value, unit, source, description="", group=""):
    return Parameter(key, value, unit, source, description, group)


PARAMETERS: dict[str, Parameter] = {
    # ---------- human physiology ----------
    "human.body_mass_kg": _p(
        "human.body_mass_kg", 70.0, "kg",
        "FAO/WHO reference adult body mass (70 kg) for energy calculations.",
        "Reference adult used to convert MET values into kcal.",
        "physiology",
    ),
    "human.basal_energy_kcal_per_day": _p(
        "human.basal_energy_kcal_per_day", 1700.0, "kcal/day",
        "Mifflin-St Jeor equation for a 70 kg, 170 cm, 35 year old adult "
        "(~1650-1750 kcal/day).",
        "Basal metabolic rate.",
        "physiology",
    ),
    "human.daily_energy_need_kcal": _p(
        "human.daily_energy_need_kcal", 2250.0, "kcal/day",
        "FAO/WHO/UNU (2004) energy requirements for an adult with moderate activity.",
        "Daily energy requirement; hunger is measured as the unmet share of it.",
        "physiology",
    ),
    "human.water_liters_per_day": _p(
        "human.water_liters_per_day", 2.5, "L/day",
        "EFSA (2010) adequate water intake: 2.0 L/day for women, 2.5 L/day for men.",
        "Drinking water requirement.",
        "physiology",
    ),
    "human.weaning_age_years": _p(
        "human.weaning_age_years", 2.0, "years",
        "WHO/UNICEF recommend breastfeeding up to 2 years with complementary foods.",
        "Age below which a child is fed and hydrated from living parents' ledger accounts.",
        "physiology",
    ),
    "human.dependent_need_fraction": _p(
        "human.dependent_need_fraction", 0.4, "fraction",
        "FAO/WHO/UNU (2004): ~900 kcal/day for a 1-2 year old vs 2250 kcal adult (~0.4).",
        "Share of adult energy/water needs used for a dependent child under weaning age.",
        "physiology",
    ),
    "human.sleep_hours_per_day": _p(
        "human.sleep_hours_per_day", 8.0, "h/day",
        "AASM/Sleep Research Society (2015): 7-9 h for adults.",
        "Sleep needed to restore work capacity.",
        "physiology",
    ),
    "human.work_hours_per_day": _p(
        "human.work_hours_per_day", 8.0, "h/day",
        "ILO Convention 1 (1919): 8-hour working day.",
        "Sustainable paid/moderate work per day.",
        "physiology",
    ),
    "human.energy_capacity_kcal": _p(
        "human.energy_capacity_kcal", 2500.0, "kcal",
        "Work capacity above BMR: 8 h of moderate work (~250 kcal/h) plus daily "
        "activity (ILO 8-hour day, FAO activity factors).",
        "Energy index 100 = this much work capacity available.",
        "physiology",
    ),
    "human.kcal_per_met_hour_per_kg": _p(
        "human.kcal_per_met_hour_per_kg", 1.05, "kcal/(MET·h·kg)",
        "1 MET = 3.5 mL O2/kg/min ≈ 1.05 kcal/kg/h (ACSM metabolic equations).",
        "Converts MET activity values to kcal.",
        "physiology",
    ),
    "human.kcal_per_kg_fat": _p(
        "human.kcal_per_kg_fat", 7700.0, "kcal/kg",
        "Energy density of adipose tissue (~7700 kcal/kg; Wishnofsky 1958).",
        "Anchors long-term energy deficit and starvation.",
        "physiology",
    ),
    "human.water_gather_liters_per_hour": _p(
        "human.water_gather_liters_per_hour", 2.0, "L/h",
        "Carrying capacity for a hand-carried water container; typical "
        "round-trip collection rate in rural water surveys (~2-5 L/h).",
        "Rate at which a foraging hour can top up a household's water stock.",
        "physiology",
    ),
    "human.water_reserve_days": _p(
        "human.water_reserve_days", 5.0, "days",
        "Emergency reserve: 5 days × 2.5 L/day = 12.5 L carried stock.",
        "Water stock level below which foraging tops up.",
        "physiology",
    ),
    "human.eat_hunger_threshold": _p(
        "human.eat_hunger_threshold", 15.0, "hunger index",
        "Snacking threshold: ~340 kcal of deficit (15% of 2250 kcal), i.e. eat "
        "a meal when noticeably hungry rather than continuously.",
        "", "physiology",
    ),
    "human.foraging_kg_per_hour": _p(
        "human.foraging_kg_per_hour", 0.7, "kg/h",
        "Gathered food returns of Hadza foragers (Hawkes, O'Connell & Blurton "
        "Jones) of roughly 0.5-1 kg per foraging hour.",
        "Base gather rate before skill.",
        "labor",
    ),
    "human.hunting_kg_per_hour": _p(
        "human.hunting_kg_per_hour", 1.1, "kg/h",
        "Hunting returns from Hadza/San ethnography: high variance but ~1 kg "
        "of meat per hunt-hour on average.",
        "Base hunting rate before skill.",
        "labor",
    ),

    # ---------- activity MET values (Compendium of Physical Activities) ----------
    "activity.sleep.met": _p(
        "activity.sleep.met", 0.9, "MET",
        "Compendium of Physical Activities (Ainsworth et al., 2011): sleeping 0.95.",
        "", "activity",
    ),
    "activity.rest.met": _p(
        "activity.rest.met", 1.0, "MET",
        "Compendium: sitting/resting quietly 1.0-1.3.", "", "activity",
    ),
    "activity.foraging.met": _p(
        "activity.foraging.met", 4.5, "MET",
        "Compendium: walking 5 km/h with gathering/carrying 4.0-5.0.", "", "activity",
    ),
    "activity.hunting.met": _p(
        "activity.hunting.met", 5.5, "MET",
        "Compendium: fast walking/running with a load 5.0-6.0.", "", "activity",
    ),
    "activity.social.met": _p(
        "activity.social.met", 1.5, "MET",
        "Compendium: standing, talking, light interaction 1.5.", "", "activity",
    ),
    "activity.crafting.met": _p(
        "activity.crafting.met", 2.5, "MET",
        "Compendium: light manual work, tool making 2.5.", "", "activity",
    ),
    "activity.travel.met": _p(
        "activity.travel.met", 5.0, "MET",
        "Compendium: walking with a backpack 5.0 or walking 5.6 km/h.", "", "activity",
    ),

    # ---------- food energy content (USDA FoodData Central) ----------
    "food.food.kcal_per_kg": _p(
        "food.food.kcal_per_kg", 1500.0, "kcal/kg",
        "Mixed prepared food ~1.5 kcal/g (USDA FoodData Central; meat + tubers mix).",
        "", "food",
    ),
    "food.fish.kcal_per_kg": _p(
        "food.fish.kcal_per_kg", 1400.0, "kcal/kg",
        "Fresh fish ~1.4 kcal/g (USDA: tilapia 960, salmon 2080).", "", "food",
    ),
    "food.wild_game.kcal_per_kg": _p(
        "food.wild_game.kcal_per_kg", 1400.0, "kcal/kg",
        "Lean game meat ~1.4 kcal/g (USDA: venison 1580).", "", "food",
    ),
    "food.grain.kcal_per_kg": _p(
        "food.grain.kcal_per_kg", 3500.0, "kcal/kg",
        "Dry grain ~3.5 kcal/g (USDA: wheat 3390, maize 3650).", "", "food",
    ),
    "food.water.kcal_per_kg": _p(
        "food.water.kcal_per_kg", 0.0, "kcal/kg",
        "Water provides no energy.", "", "food",
    ),

    # ---------- health dynamics ----------
    "health.dehydration_loss_per_hour": _p(
        "health.dehydration_loss_per_hour", 1.4, "index points/h",
        "Survival without water is ~3 days: 100 points / 72 h ≈ 1.4/h.",
        "Health index declines while water is unavailable.", "health",
    ),
    "health.starvation_loss_per_hour": _p(
        "health.starvation_loss_per_hour", 3.0, "index points/h",
        "Severe starvation (hunger ≥ 90%) leads to collapse in ~1.5-2 days.",
        "", "health",
    ),
    "health.undernutrition_loss_per_hour": _p(
        "health.undernutrition_loss_per_hour", 1.0, "index points/h",
        "Moderate undernutrition (hunger ≥ 70%).", "", "health",
    ),
    "health.recovery_per_hour": _p(
        "health.recovery_per_hour", 0.5, "index points/h",
        "Recovery when fed (hunger ≤ 25%) and rested.", "", "health",
    ),
    "health.severe_hunger": _p(
        "health.severe_hunger", 90.0, "hunger index",
        "90% of the daily energy requirement unmet.", "", "health",
    ),
    "health.moderate_hunger": _p(
        "health.moderate_hunger", 70.0, "hunger index",
        "70% of the daily energy requirement unmet.", "", "health",
    ),
    "health.fed_hunger": _p(
        "health.fed_hunger", 25.0, "hunger index",
        "At most a quarter of the daily requirement unmet.", "", "health",
    ),
    "health.recovery_energy_min": _p(
        "health.recovery_energy_min", 40.0, "energy index",
        "Recovery requires at least 40% work capacity.", "", "health",
    ),

    # ---------- market valuation ----------
    "market.labor_hours_per_kg.food": _p(
        "market.labor_hours_per_kg.food", 1.4, "h/kg",
        "Foraging return 0.7 kg/h (Hadza ethnography) -> 1/0.7 = 1.43 h per kg.",
        "Labor content used to set exchange ratios between resources.", "market",
    ),
    "market.labor_hours_per_kg.water": _p(
        "market.labor_hours_per_kg.water", 0.5, "h/L",
        "Water collection at 2 L/h carrying rate (rural water surveys).",
        "", "market",
    ),
    "market.labor_hours_per_kg.fish": _p(
        "market.labor_hours_per_kg.fish", 1.4, "h/kg",
        "Fishing/gathering effort comparable to foraging.", "", "market",
    ),
    "market.labor_hours_per_kg.wild_game": _p(
        "market.labor_hours_per_kg.wild_game", 0.9, "h/kg",
        "Hunting return 1.1 kg/h -> 0.91 h per kg (Hadza/San ethnography).",
        "", "market",
    ),
    "market.labor_hours_per_kg.grain": _p(
        "market.labor_hours_per_kg.grain", 1.4, "h/kg",
        "Grain gathering/processing comparable to foraging.", "", "market",
    ),
    "market.labor_hours_per_kg.wood": _p(
        "market.labor_hours_per_kg.wood", 0.4, "h/kg",
        "Fuelwood collection and transport ~0.4 h per kg.", "", "market",
    ),

    # ---------- agent goal scoring ----------
    "personal_goal.realism_half_saturation": _p(
        "personal_goal.realism_half_saturation", 2.0, "items",
        "Diminishing returns for verified evidence (Michaelis-Menten response): "
        "after 2 independent items an agent gets half credit, after 4 three quarters.",
        "Half-saturation constant for realism progress.", "goals",
    ),
    # ---------- calibrated personal-goal weights (Stage 33) ----------
    "personal_goal.survival_weight_alive_ratio": _p(
        "personal_goal.survival_weight_alive_ratio", 0.35, "weight",
        "Normative survival priority: demographic survival of the controlled "
        "group carries the largest single share (35%), consistent with the "
        "survival-first agent objective; calibrated policy weight, low confidence.",
        "Weight of living-alive ratio in survival progress.", "goals",
    ),
    "personal_goal.survival_weight_health_norm": _p(
        "personal_goal.survival_weight_health_norm", 0.20, "weight",
        "Health status share (20%) reflects WHO-style health functioning as a "
        "core survival dimension; calibrated policy weight, low confidence.",
        "Weight of normalized health in survival progress.", "goals",
    ),
    "personal_goal.survival_weight_fed_ratio": _p(
        "personal_goal.survival_weight_fed_ratio", 0.20, "weight",
        "Food security share (20%) uses FAO/WHO daily energy need (2250 kcal) "
        "as the secure-stock threshold; calibrated policy weight, low confidence.",
        "Weight of food-secure ratio in survival progress.", "goals",
    ),
    "personal_goal.survival_weight_water_ratio": _p(
        "personal_goal.survival_weight_water_ratio", 0.15, "weight",
        "Water security share (15%) uses EFSA adequate intake (2.5 L/day) as "
        "the secure-stock threshold; calibrated policy weight, low confidence.",
        "Weight of water-secure ratio in survival progress.", "goals",
    ),
    "personal_goal.survival_weight_low_hunger_ratio": _p(
        "personal_goal.survival_weight_low_hunger_ratio", 0.10, "weight",
        "Low-hunger share (10%) uses the moderate-undernutrition hunger "
        "threshold; calibrated policy weight, low confidence.",
        "Weight of low-hunger ratio in survival progress.", "goals",
    ),
    "personal_goal.realism_weight_program_effects": _p(
        "personal_goal.realism_weight_program_effects", 0.35, "weight",
        "Grounded program consequences share (35%) in realism progress: "
        "distinct programs whose successful run executed at least one "
        "validated ledger transfer through world_api. Static code, smoke "
        "tests and declarations earn no credit; calibrated policy weight, "
        "low confidence.",
        "Weight of programs with executed ledger effects in realism progress.",
        "goals",
    ),
    "personal_goal.realism_weight_settled_cooperation": _p(
        "personal_goal.realism_weight_settled_cooperation", 0.40, "weight",
        "Settled cooperation share (40%) in realism progress: agreements "
        "involving the controller's humans that actually settled through "
        "the ledger (completed trades, active/repaid loans, executed "
        "program contracts with accepted transfers, completed production "
        "contracts). Unsigned proposals and signatures without a ledger "
        "row earn no credit; calibrated policy weight, low confidence.",
        "Weight of ledger-settled agreements in realism progress.", "goals",
    ),
    "personal_goal.realism_weight_verified_production": _p(
        "personal_goal.realism_weight_verified_production", 0.25, "weight",
        "Verified production share (25%) in realism progress: production "
        "goals whose output was objectively verified against the world "
        "state; planned or claimed production earns no credit; calibrated "
        "policy weight, low confidence.",
        "Weight of verified production goals in realism progress.", "goals",
    ),

    # ---------- world seeding ----------
    "world.adult_age_min": _p(
        "world.adult_age_min", 18.0, "years",
        "WHO reproductive-age adult lower bound used for seeded humans.",
        "", "world",
    ),
    "world.adult_age_max": _p(
        "world.adult_age_max", 35.0, "years",
        "Median age of peak fertility (~30) with a margin; seeded adults are 18-35.",
        "", "world",
    ),
    "world.settler_water_liters": _p(
        "world.settler_water_liters", 6.0, "L",
        "2-3 days of drinking water (EFSA 2.5 L/day) carried by a new settler.",
        "", "world",
    ),
    "world.settler_food_kg": _p(
        "world.settler_food_kg", 2.0, "kg",
        "~1.5 days of mixed food (2 kg × 1500 kcal/kg ≈ 3000 kcal).",
        "", "world",
    ),
    "world.wake_min_minutes": _p(
        "world.wake_min_minutes", 60.0, "min",
        "Shortest event-driven checkpoint (1 hour).", "", "world",
    ),
    "world.wake_max_minutes": _p(
        "world.wake_max_minutes", 240.0, "min",
        "Longest routine checkpoint before a scheduled wake (4 hours).", "", "world",
    ),

    # ---------- demography ----------
    "demography.gestation_days": _p(
        "demography.gestation_days", 280.0, "days",
        "ACOG: average human gestation is 280 days (40 weeks) from LMP.",
        "", "demography",
    ),
    "demography.min_reproductive_age": _p(
        "demography.min_reproductive_age", 15.0, "years",
        "WHO: median age at first birth 20; biological minimum ~12-15.",
        "", "demography",
    ),
    "demography.max_mother_age": _p(
        "demography.max_mother_age", 49.0, "years",
        "Menopause median age ~51 (ACOG); 49 is a conservative cutoff.",
        "", "demography",
    ),
    "demography.max_father_age": _p(
        "demography.max_father_age", 65.0, "years",
        "Paternal fertility declines but does not stop; 65 is a modelling cutoff.",
        "", "demography",
    ),
    "demography.infant_mortality_per_year": _p(
        "demography.infant_mortality_per_year", 0.25, "deaths/child-year",
        "Pre-industrial infant mortality 20-30% (UNICEF historical estimates; "
        "Hunter-gatherer demographic studies).",
        "Annual risk for children under 5.",
        "demography",
    ),
    "demography.adult_mortality_per_year": _p(
        "demography.adult_mortality_per_year", 0.008, "deaths/person-year",
        "Crude adult mortality consistent with pre-industrial life expectancy "
        "at birth of ~35 (UN WPP historical series).",
        "", "demography",
    ),
    "demography.old_age_mortality_per_year": _p(
        "demography.old_age_mortality_per_year", 0.05, "deaths/person-year",
        "Gompertz mortality: ~5%/year at 60, doubling every ~8 years.",
        "", "demography",
    ),
    "demography.max_lifespan_years": _p(
        "demography.max_lifespan_years", 70.0, "years",
        "Maximum human lifespan ~122 (Jeanne Calment); 70 is the old-age curve anchor.",
        "", "demography",
    ),
    "demography.fertility_births_per_woman_year": _p(
        "demography.fertility_births_per_woman_year", 0.365, "births/(woman·year)",
        "Natural fertility ~ 8-12 births per woman over 25 reproductive years "
        "(Hutterite maximum ~12; historical average 4-6).",
        "Baseline conception rate before multipliers.",
        "demography",
    ),
    "demography.maternal_health_min": _p(
        "demography.maternal_health_min", 50.0, "health index",
        "WHO: severe maternal morbidity below half of baseline function.",
        "", "demography",
    ),
    "demography.max_births_per_step": _p(
        "demography.max_births_per_step", 50, "births",
        "Safety bound for one simulation step (village-scale births).",
        "", "demography",
    ),

    # ---------- travel ----------
    "travel.walking_speed_km_per_hour": _p(
        "travel.walking_speed_km_per_hour", 5.0, "km/h",
        "Tobler's hiking function: ~5 km/h on flat terrain without a load.",
        "", "travel",
    ),
    "travel.walking_hours_per_day": _p(
        "travel.walking_hours_per_day", 6.0, "h/day",
        "Sustainable walking day with supplies (rest, camp, water stops).",
        "", "travel",
    ),
    "travel.min_journey_hours": _p(
        "travel.min_journey_hours", 4.0, "h",
        "Minimum effort for a local trip (arrival/camp handling).",
        "", "travel",
    ),

    # ---------- production chains (bootstrap example) ----------
    # All production quantities are expressed as parameters with explicit
    # units and sources. Process definitions reference these keys instead of
    # embedding literals. Several are simulation-scale estimates (confidence
    # is recorded on each ProcessDefinition) and can be recalibrated later
    # without changing the graph/decomposition code.
    "production.wood_density_kg_per_m3": _p(
        "production.wood_density_kg_per_m3", 650.0, "kg/m3",
        "USDA Forest Products Laboratory, Wood Handbook (acacia/dense tropical "
        "hardwood ~600-750 kg/m3 at 12% moisture).",
        "Converts timber volume (m3) to mass for physical mass balances.",
        "production",
    ),
    "production.shaft_length_m": _p(
        "production.shaft_length_m", 0.45, "m",
        "Replica/ethnographic hafted stone-axe handle length (~0.4-0.5 m), "
        "simulation-scale target specification.",
        "Used to derive shaft volume from geometry.",
        "production",
    ),
    "production.shaft_diameter_m": _p(
        "production.shaft_diameter_m", 0.03, "m",
        "Hand-held wooden shaft diameter (~3 cm) for an axe haft; derived from "
        "ergonomic grip and replica dimensions.",
        "Used to derive shaft volume from geometry.",
        "production",
    ),
    "production.shaft_wood_waste_fraction": _p(
        "production.shaft_wood_waste_fraction", 0.30, "fraction",
        "Wood removed when shaping a round shaft from a split/rough blank; "
        "estimate (30%) pending workshop calibration.",
        "Raw timber demand = finished shaft volume / (1 - waste).",
        "production",
    ),
    "production.collect_obsidian_kg_per_hour": _p(
        "production.collect_obsidian_kg_per_hour", 0.5, "kg/h",
        "Raw-material procurement rate for river-transported obsidian cobbles "
        "including walking and selection; estimate, low confidence.",
        "Duration of the extract_from_deposit operation.",
        "production",
    ),
    "production.collect_timber_m3_per_hour": _p(
        "production.collect_timber_m3_per_hour", 0.001, "m3/h",
        "Derived from human foraging/wood-gathering return 0.7 kg/h "
        "(app/core/parameters.py) / wood density 650 kg/m3 ≈ 0.00108 m3/h.",
        "Duration of deadwood/timber collection.",
        "production",
    ),
    "production.collect_fiber_kg_per_hour": _p(
        "production.collect_fiber_kg_per_hour", 0.4, "kg/h",
        "Hand collection of riparian reed/palm bast fibre; ethnographic-scale "
        "estimate, low confidence.",
        "Duration of plant-fibre collection.",
        "production",
    ),
    "production.collect_fish_kg_per_hour": _p(
        "production.collect_fish_kg_per_hour", 0.7, "kg/h",
        "Hand fishing/collecting return ~0.7 kg/h, comparable to Hadza "
        "foraging returns (Hawkes et al.); simulation-scale estimate, low confidence.",
        "Duration of fish extraction from a local fish deposit.",
        "production",
    ),
    "production.smoke_fish_fish_kg": _p(
        "production.smoke_fish_fish_kg", 1.0, "kg",
        "Fresh fish input for one small traditional smoke-drying batch; "
        "low-confidence ethnographic scale.",
        "Fresh fish input per batch of preserved food.",
        "production",
    ),
    "production.smoke_fish_plant_fiber_kg": _p(
        "production.smoke_fish_plant_fiber_kg", 0.05, "kg",
        "Dry plant fibre/kindling used to tend a small smoking fire; "
        "low-confidence estimate.",
        "Plant fibre fuel per batch.",
        "production",
    ),
    "production.smoke_fish_food_kg": _p(
        "production.smoke_fish_food_kg", 0.72, "kg",
        "Preserved fish yield ~72% of fresh mass after smoking/drying; "
        "FAO traditional fish processing ranges (~60-80%); low confidence.",
        "Generic preserved food output per batch.",
        "production",
    ),
    "production.smoke_fish_water_kg": _p(
        "production.smoke_fish_water_kg", 0.33, "kg",
        "Moisture driven off during smoking/drying, accounted as condensed "
        "water byproduct to keep mass balance explicit; low confidence.",
        "Water/moisture byproduct per batch.",
        "production",
    ),
    "production.smoke_fish_elapsed_hours": _p(
        "production.smoke_fish_elapsed_hours", 6.0, "h",
        "Tending a small smoke-drying rack for roughly half a day; "
        "ethnographic-scale estimate, low confidence.",
        "Elapsed time per smoking batch.",
        "production",
    ),
    "production.smoke_fish_labor_hours": _p(
        "production.smoke_fish_labor_hours", 2.0, "h",
        "Active labor for preparing fish, starting/tending the fire and "
        "checking dryness; low-confidence estimate.",
        "Active labor per smoking batch.",
        "production",
    ),
    "production.collect_cobble_kg_per_hour": _p(
        "production.collect_cobble_kg_per_hour", 10.0, "kg/h",
        "Gathering a river cobble (1.5 kg) from the river bed takes ~9 minutes "
        "including walking; estimate.",
        "Duration of hammerstone raw-material collection.",
        "production",
    ),
    "production.obsidian_blade_input_kg": _p(
        "production.obsidian_blade_input_kg", 0.35, "kg",
        "Raw obsidian nodule mass per usable blade; knapping debitage is a "
        "large share of core mass (Andrefsky, Lithic Debitage, 2005); estimate.",
        "Input mass of the knap_obsidian_blade process.",
        "production",
    ),
    "production.obsidian_blade_output_kg": _p(
        "production.obsidian_blade_output_kg", 0.08, "kg",
        "Mass of one usable obsidian blade (~8 cm); estimate from replica "
        "specifications.",
        "Primary output mass and product specification.",
        "production",
    ),
    "production.obsidian_flake_input_kg": _p(
        "production.obsidian_flake_input_kg", 0.20, "kg",
        "Raw obsidian nodule mass per usable cutting flake; estimate.",
        "Input mass of the knap_obsidian_flake process.",
        "production",
    ),
    "production.obsidian_flake_output_kg": _p(
        "production.obsidian_flake_output_kg", 0.03, "kg",
        "Mass of one sharp obsidian cutting flake (~5 cm); estimate.",
        "Primary output mass of the flake process.",
        "production",
    ),
    "production.hammerstone_mass_kg": _p(
        "production.hammerstone_mass_kg", 1.5, "kg",
        "Hand-sized river cobble used as a hammerstone (~1-2 kg).",
        "Reusable equipment requirement; natural cobble from the river bed.",
        "production",
    ),
    "production.knap_blade_hours": _p(
        "production.knap_blade_hours", 1.0, "h",
        "Experimental stone-tool replication: ~0.5-2 h to prepare a core and "
        "detach a usable blade; simulation-scale estimate.",
        "Duration of the blade knapping operation.",
        "production",
    ),
    "production.knap_flake_hours": _p(
        "production.knap_flake_hours", 0.5, "h",
        "Experimental replication: ~30 min to detach a usable sharp flake; "
        "simulation-scale estimate.",
        "Duration of the flake knapping operation.",
        "production",
    ),
    "production.shape_shaft_hours": _p(
        "production.shape_shaft_hours", 2.0, "h",
        "Hand shaping a 45 cm hardwood shaft with a stone flake (replica "
        "woodworking experiments); estimate.",
        "Duration of shaft shaping.",
        "production",
    ),
    "production.cordage_length_m": _p(
        "production.cordage_length_m", 1.0, "m",
        "Binding length needed to lash a stone blade to a 45 cm haft (multiple "
        "wraps + knot), replica estimate.",
        "Primary output quantity of twist_cordage per batch.",
        "production",
    ),
    "production.cordage_linear_mass_kg_per_m": _p(
        "production.cordage_linear_mass_kg_per_m", 0.055, "kg/m",
        "Hand-twisted bast cordage linear density (~55 g/m for a 5-6 mm "
        "binding cord); estimate.",
        "Converts cordage length to mass for mass balance.",
        "production",
    ),
    "production.fiber_waste_kg_per_m": _p(
        "production.fiber_waste_kg_per_m", 0.005, "kg/m",
        "Short rejected fibre ends lost while twisting 1 m of cordage; estimate.",
        "Input plant fibre = cordage mass + fibre waste.",
        "production",
    ),
    "production.twist_cordage_hours": _p(
        "production.twist_cordage_hours", 0.75, "h/m",
        "Hand twisting 1 m of 2-ply bast cordage; ethnographic-scale estimate.",
        "Duration of cordage twisting per 1 m batch.",
        "production",
    ),
    "production.axe_trim_waste_kg": _p(
        "production.axe_trim_waste_kg", 0.005, "kg",
        "Wood trimmed from the shaft end when fitting the blade and binding; "
        "estimate.",
        "Byproduct mass of final assembly.",
        "production",
    ),
    "production.assemble_axe_hours": _p(
        "production.assemble_axe_hours", 1.0, "h",
        "Fitting the blade, wrapping the binding and knotting the haft; "
        "replica/ethnographic estimate.",
        "Duration of final assembly.",
        "production",
    ),
    "production.verification_minutes": _p(
        "production.verification_minutes", 10.0, "min",
        "Inspection and measurement of the produced part (dimensions, edge, "
        "binding) before acceptance.",
        "Duration of the measure/verify operation per batch.",
        "production",
    ),
    "production.handle_length_tolerance_m": _p(
        "production.handle_length_tolerance_m", 0.02, "m",
        "Acceptance tolerance ±2 cm on a 45 cm hand-shaped haft.",
        "Verification criterion for the final axe.",
        "production",
    ),
    "production.min_toolmaking_skill": _p(
        "production.min_toolmaking_skill", 0.30, "skill index 0..1",
        "Minimum observed toolmaking competence for knapping/shaping tasks; "
        "seeded humans range 0.30-0.65 (world_seed.json).",
        "Competence gate for assigning an actor.",
        "production",
    ),
    "production.assembly_min_toolmaking_skill": _p(
        "production.assembly_min_toolmaking_skill", 0.40, "skill index 0..1",
        "Hafting requires more skill than raw flake detachment; estimate based "
        "on seeded toolmaking distribution.",
        "Competence gate for final assembly.",
        "production",
    ),
    "production.energy_per_hour_crafting_kcal": _p(
        "production.energy_per_hour_crafting_kcal", 110.0, "kcal/h",
        "Compendium of Physical Activities (Ainsworth et al., 2011): light "
        "manual work/crafting 2.5 MET × 70 kg × 1.05 kcal/(MET·h·kg) - BMR.",
        "Energy cost rate for crafting operations (for documentation).",
        "production",
    ),

    # ---------- steel shovel chain (Stage 19) ----------
    "production.steel_density_kg_per_m3": _p(
        "production.steel_density_kg_per_m3", 7850.0, "kg/m3",
        "Density of carbon steel ~7.75-8.05 g/cm3 (engineering handbooks).",
        "Converts blade/rivet dimensions to mass for the mass balance.",
        "production",
    ),
    "production.ash_air_dry_density_kg_per_m3": _p(
        "production.ash_air_dry_density_kg_per_m3", 700.0, "kg/m3",
        "Air-dry ash wood (Fraxinus spp.) density ~670-710 kg/m3 at ~12% "
        "moisture content (wood property databases; user specification).",
        "Converts handle volume to dry mass.",
        "production",
    ),
    "production.shovel_blade_length_m": _p(
        "production.shovel_blade_length_m", 0.28, "m",
        "Bayonet shovel blade length ~280 mm (user specification; common "
        "200x280 mm blade).",
        "Blade geometry and mass calculation.",
        "production",
    ),
    "production.shovel_blade_width_m": _p(
        "production.shovel_blade_width_m", 0.20, "m",
        "Bayonet shovel blade width ~200 mm (user specification).",
        "Blade geometry and mass calculation.",
        "production",
    ),
    "production.shovel_blade_thickness_m": _p(
        "production.shovel_blade_thickness_m", 0.002, "m",
        "Steel blade thickness 1.5-2.0 mm; 2 mm chosen for a robust shovel "
        "(user specification).",
        "Blade mass calculation.",
        "production",
    ),
    "production.shovel_handle_length_m": _p(
        "production.shovel_handle_length_m", 1.2, "m",
        "Wooden shovel handle length ~1.2-1.5 m; 1.2 m selected "
        "(user specification).",
        "Handle geometry and mass calculation.",
        "production",
    ),
    "production.shovel_handle_diameter_m": _p(
        "production.shovel_handle_diameter_m", 0.035, "m",
        "Shovel handle diameter ~30-40 mm; 35 mm selected (user specification).",
        "Handle geometry and mass calculation.",
        "production",
    ),
    "production.shovel_rivet_diameter_m": _p(
        "production.shovel_rivet_diameter_m", 0.005, "m",
        "Steel rivet diameter 5 mm (user specification: ~5x50 mm rivet).",
        "Rivet mass calculation.",
        "production",
    ),
    "production.shovel_rivet_length_m": _p(
        "production.shovel_rivet_length_m", 0.050, "m",
        "Steel rivet length 50 mm (user specification).",
        "Rivet mass calculation.",
        "production",
    ),
    "production.handle_wood_waste_fraction": _p(
        "production.handle_wood_waste_fraction", 0.30, "fraction",
        "Wood removed when turning/sanding a handle blank to final round "
        "profile and cone; estimate (30%), low confidence.",
        "Finished handle mass = dried blank mass * (1 - waste).",
        "production",
    ),
    "production.ash_sawing_waste_fraction": _p(
        "production.ash_sawing_waste_fraction", 0.35, "fraction",
        "Sawdust, slabs, cracks and defect trimming when cutting handle blanks "
        "from ash roundwood; estimate (35%), low confidence.",
        "Green blank mass = roundwood input * (1 - sawing waste).",
        "production",
    ),
    "production.ash_green_moisture_wet_basis": _p(
        "production.ash_green_moisture_wet_basis", 0.45, "fraction",
        "Freshly felled hardwood moisture content ~40-60% wet basis (forest "
        "products drying references); 45% estimate.",
        "Dry matter fraction of green ash wood.",
        "production",
    ),
    "production.ash_air_dry_moisture_wet_basis": _p(
        "production.ash_air_dry_moisture_wet_basis", 0.12, "fraction",
        "Air-dried wood target moisture content ~12% (wood drying practice).",
        "Mass remaining after air drying.",
        "production",
    ),
    "production.ash_air_dry_days": _p(
        "production.ash_air_dry_days", 270.0, "days",
        "Natural air drying of hardwood boards takes 6-12+ months (user "
        "specification; forest products extension guidance); 9 months midpoint.",
        "Elapsed duration of the passive drying operation.",
        "production",
    ),
    "production.ash_air_dry_supervision_minutes": _p(
        "production.ash_air_dry_supervision_minutes", 10.0, "min",
        "Human labour for stacking, checking and turning the drying blanks "
        "over the 9-month period; estimate.",
        "Labour time of the drying batch (elapsed time is much longer).",
        "production",
    ),
    "production.saw_ash_blank_hours": _p(
        "production.saw_ash_blank_hours", 3.0, "h",
        "Cutting one handle blank from ash roundwood with a stone axe/manual "
        "saw; low-technology estimate, low confidence.",
        "Labour and elapsed time for sawing.",
        "production",
    ),
    "production.turn_ash_handle_hours": _p(
        "production.turn_ash_handle_hours", 4.0, "h",
        "Shaping, tapering and sanding a wooden handle by manual lathe or hand "
        "tools; estimate.",
        "Labour and elapsed time for handle finishing.",
        "production",
    ),
    "production.handle_oil_kg": _p(
        "production.handle_oil_kg", 0.05, "kg",
        "Linseed oil absorbed per wooden handle (~50 g for 0.8 kg ash handle); "
        "estimate from wood finishing practice.",
        "Coating input mass for the handle.",
        "production",
    ),
    "production.blade_oil_kg": _p(
        "production.blade_oil_kg", 0.03, "kg",
        "Linseed oil wiped onto the steel blade (~30 g) to give a protective "
        "film; estimate.",
        "Coating input mass for the blade.",
        "production",
    ),
    "production.coating_cure_hours": _p(
        "production.coating_cure_hours", 24.0, "h",
        "Drying/curing time for a thin linseed-oil film before handling; "
        "practical finishing guidance, estimate.",
        "Elapsed time of the coating operation.",
        "production",
    ),
    "production.flaxseed_oil_fraction": _p(
        "production.flaxseed_oil_fraction", 0.30, "fraction",
        "Cold pressing linseed yields ~25-35% oil by seed mass (oilseed "
        "processing references); 30% estimate.",
        "Oil + press cake mass equals seed input.",
        "production",
    ),
    "production.flaxseed_press_elapsed_hours": _p(
        "production.flaxseed_press_elapsed_hours", 2.0, "h",
        "Manual crushing and pressing of a small flaxseed batch; estimate.",
        "Elapsed time of oil pressing.",
        "production",
    ),
    "production.flaxseed_press_labor_hours": _p(
        "production.flaxseed_press_labor_hours", 1.0, "h",
        "Human labour for crushing/pressing the small oil batch; estimate.",
        "Labour time of oil pressing.",
        "production",
    ),
    "production.assemble_shovel_hours": _p(
        "production.assemble_shovel_hours", 1.5, "h",
        "Fitting the handle in the socket, drilling/riveting and final wipe-"
        "down; estimate from user sequence of operations.",
        "Labour and elapsed time of final assembly.",
        "production",
    ),
    "production.iron_ore_fe_fraction": _p(
        "production.iron_ore_fe_fraction", 0.50, "mass fraction Fe",
        "Typical iron ore Fe content ~45-60% (USGS Mineral Commodity "
        "Summaries / worldsteel raw-material statistics); 50% simulation-scale.",
        "Iron units in ore; used with concentrate/tailings grades to derive "
        "beneficiation mass yield.",
        "production",
    ),
    "production.iron_concentrate_fe_fraction": _p(
        "production.iron_concentrate_fe_fraction", 0.62, "mass fraction Fe",
        "Iron ore concentrate grade ~60-65% Fe (user specification; USGS / "
        "worldsteel industry data).",
        "Concentrate grade and Fe balance.",
        "production",
    ),
    "production.iron_tailings_fe_fraction": _p(
        "production.iron_tailings_fe_fraction", 0.35, "mass fraction Fe",
        "Tailings Fe content ~30-40% in simple gravity/magnetic beneficiation; "
        "simulation-scale estimate consistent with Fe balance.",
        "Derives mass yield from ore and concentrate grades.",
        "production",
    ),
    "production.ore_beneficiation_elapsed_hours": _p(
        "production.ore_beneficiation_elapsed_hours", 2.0, "h",
        "Manual crushing, grinding and hand sorting of 1 kg ore; low-technology "
        "estimate (industrial ball mills are much faster).",
        "Elapsed time per input kg of ore for the manual route.",
        "production",
    ),
    "production.ore_beneficiation_labor_hours": _p(
        "production.ore_beneficiation_labor_hours", 1.5, "h",
        "Human labour for manual beneficiation of 1 kg ore; estimate.",
        "Labour time per input kg of ore.",
        "production",
    ),
    "production.charcoal_yield_fraction": _p(
        "production.charcoal_yield_fraction", 0.25, "fraction",
        "Traditional earth-kiln charcoal yields ~10-35% of wood mass (FAO, "
        "Simple Technologies for Charcoal Making, Forestry Paper 41); 25% used.",
        "Charcoal output and volatile byproduct mass.",
        "production",
    ),
    "production.charcoal_kiln_elapsed_hours": _p(
        "production.charcoal_kiln_elapsed_hours", 96.0, "h",
        "Earth-kiln carbonization takes ~2-7 days (FAO Forestry Paper 41); "
        "4 days used.",
        "Elapsed time of charcoal burning.",
        "production",
    ),
    "production.charcoal_kiln_labor_hours": _p(
        "production.charcoal_kiln_labor_hours", 4.0, "h",
        "Labour to stack wood, tend and open an earth kiln; estimate.",
        "Labour time of charcoal burning.",
        "production",
    ),
    "production.limestone_crushing_yield": _p(
        "production.limestone_crushing_yield", 0.90, "fraction",
        "Crushed limestone yield ~90% (10% dust/loss) from manual crushing; "
        "estimate.",
        "Crushed flux vs dust byproduct mass balance.",
        "production",
    ),
    "production.limestone_crushing_elapsed_hours": _p(
        "production.limestone_crushing_elapsed_hours", 1.0, "h",
        "Manual crushing of a small limestone batch; estimate.",
        "Elapsed time per batch.",
        "production",
    ),
    "production.limestone_crushing_labor_hours": _p(
        "production.limestone_crushing_labor_hours", 0.8, "h",
        "Human labour for manual limestone crushing; estimate.",
        "Labour time per batch.",
        "production",
    ),
    "production.bloomery_concentrate_kg_per_bloom_kg": _p(
        "production.bloomery_concentrate_kg_per_bloom_kg", 2.0, "kg/kg",
        "Bloomery charge ~2 kg iron concentrate per 1 kg bloom iron (62% Fe "
        "concentrate, ~75-80% iron recovery); experimental bloomery estimate, "
        "low confidence.",
        "Bloomery input demand.",
        "production",
    ),
    "production.bloomery_charcoal_kg_per_bloom_kg": _p(
        "production.bloomery_charcoal_kg_per_bloom_kg", 1.5, "kg/kg",
        "Bloomery charcoal consumption ~1.5 kg per kg bloom iron; experimental "
        "archaeometallurgy estimate, low confidence.",
        "Bloomery input demand and exhaust mass.",
        "production",
    ),
    "production.bloomery_limestone_kg_per_bloom_kg": _p(
        "production.bloomery_limestone_kg_per_bloom_kg", 0.30, "kg/kg",
        "Limestone flux addition ~0.3 kg per kg bloom iron in experimental "
        "bloomery runs; estimate, low confidence.",
        "Bloomery input demand and slag mass.",
        "production",
    ),
    "production.bloomery_slag_kg_per_bloom_kg": _p(
        "production.bloomery_slag_kg_per_bloom_kg", 1.8, "kg/kg",
        "Bloomery slag mass ~1.8 kg per kg bloom iron (gangue + flux + oxidized "
        "iron); derived to satisfy mass balance with charge above, estimate.",
        "Bloomery byproduct mass.",
        "production",
    ),
    "production.bloomery_exhaust_kg_per_bloom_kg": _p(
        "production.bloomery_exhaust_kg_per_bloom_kg", 1.0, "kg/kg",
        "Bloomery off-gas/charcoal fines mass ~1.0 kg per kg bloom iron; "
        "simplified process-boundary mass estimate (air not tracked).",
        "Bloomery byproduct mass.",
        "production",
    ),
    "production.bloomery_temp_c": _p(
        "production.bloomery_temp_c", 1200.0, "degC",
        "Bloomery smelting temperature ~1100-1300 degC; 1200 degC nominal "
        "(archaeometallurgy experimental data).",
        "Physical constraint and verification of smelt operation.",
        "production",
    ),
    "production.bloomery_smelt_elapsed_hours": _p(
        "production.bloomery_smelt_elapsed_hours", 10.0, "h",
        "A bloomery smelt campaign lasts ~8-12 h; 10 h used (experimental "
        "archaeometallurgy estimates).",
        "Elapsed time of the smelt operation.",
        "production",
    ),
    "production.bloomery_smelt_labor_hours": _p(
        "production.bloomery_smelt_labor_hours", 6.0, "h",
        "Human labour for charging, bellows work and tapping a small bloomery "
        "run; estimate (team labour compressed to one actor).",
        "Labour time of the smelt operation.",
        "production",
    ),
    "production.forging_loss_fraction": _p(
        "production.forging_loss_fraction", 0.15, "fraction",
        "Iron loss as scale/sparks during heating and forging ~10-20%; 15% "
        "estimate.",
        "Bloom iron input per finished blade and forge scale byproduct.",
        "production",
    ),
    "production.forge_charcoal_kg_per_blade": _p(
        "production.forge_charcoal_kg_per_blade", 1.2, "kg",
        "Charcoal burned reheating a blade for forging, hardening and tempering; "
        "low-technology estimate.",
        "Forge fuel input and exhaust mass.",
        "production",
    ),
    "production.forge_temp_c": _p(
        "production.forge_temp_c", 1150.0, "degC",
        "Forging temperature for carbon steel ~1000-1250 degC; 1150 degC "
        "nominal (Metals Handbook / user specification).",
        "Physical constraint of forge heating.",
        "production",
    ),
    "production.hardening_temp_c": _p(
        "production.hardening_temp_c", 850.0, "degC",
        "Austenitizing temperature for plain carbon steel ~800-900 degC; "
        "850 degC nominal.",
        "Hardening step constraint.",
        "production",
    ),
    "production.temper_temp_c": _p(
        "production.temper_temp_c", 300.0, "degC",
        "Tempering temperature 200-600 degC depending on toughness; 300 degC "
        "chosen (user range 300-600, low end for hardness).",
        "Tempering step constraint.",
        "production",
    ),
    "production.forge_blade_elapsed_hours": _p(
        "production.forge_blade_elapsed_hours", 12.0, "h",
        "Heating, forging, hardening, tempering and grinding one blade with "
        "manual equipment; low-technology estimate.",
        "Elapsed time of blade production.",
        "production",
    ),
    "production.forge_blade_labor_hours": _p(
        "production.forge_blade_labor_hours", 8.0, "h",
        "Human labour for forging and heat-treating one blade; estimate.",
        "Labour time of blade production.",
        "production",
    ),
    "production.rivet_forging_loss_fraction": _p(
        "production.rivet_forging_loss_fraction", 0.15, "fraction",
        "Scale/trim loss when forging a small rivet ~15%; estimate.",
        "Bloom iron input per rivet and waste mass.",
        "production",
    ),
    "production.rivet_charcoal_kg": _p(
        "production.rivet_charcoal_kg", 0.10, "kg",
        "Charcoal used to heat a rivet blank in the forge; estimate.",
        "Rivet forge fuel input and exhaust mass.",
        "production",
    ),
    "production.rivet_forge_elapsed_hours": _p(
        "production.rivet_forge_elapsed_hours", 1.0, "h",
        "Heating, forging and trimming one rivet; estimate.",
        "Elapsed time of rivet forging.",
        "production",
    ),
    "production.rivet_forge_labor_hours": _p(
        "production.rivet_forge_labor_hours", 0.5, "h",
        "Human labour for forging one rivet; estimate.",
        "Labour time of rivet forging.",
        "production",
    ),
    "production.blade_sheet_cutting_waste_fraction": _p(
        "production.blade_sheet_cutting_waste_fraction", 0.18, "fraction",
        "Sheet offcut loss when cutting a 200x280 mm blade blank from rolled "
        "sheet (edge trim, crop, cut-out); estimate, low confidence.",
        "Steel sheet input per blade and offcut byproduct.",
        "production",
    ),
    "production.industrial_blade_elapsed_hours": _p(
        "production.industrial_blade_elapsed_hours", 4.0, "h",
        "Industrial cutting/pressing/heat-treatment cycle per blade including "
        "furnace time; estimate.",
        "Elapsed time for the industrial blade process.",
        "production",
    ),
    "production.industrial_blade_labor_hours": _p(
        "production.industrial_blade_labor_hours", 0.5, "h",
        "Direct labour per blade in a mechanised press/heat-treatment shop; "
        "estimate.",
        "Labour time for the industrial blade process.",
        "production",
    ),
    "production.coking_yield_fraction": _p(
        "production.coking_yield_fraction", 0.70, "fraction",
        "Metallurgical coke yield from dry coal ~65-75% (worldsteel/cokemaking "
        "industry data); 70% used.",
        "Coke output and byproduct mass from coal.",
        "production",
    ),
    "production.coke_oven_gas_kg_per_coke_kg": _p(
        "production.coke_oven_gas_kg_per_coke_kg", 0.20, "kg/kg coke",
        "By-product coke-oven gas ~14-17% of dry coal charge; with 1.4286 kg "
        "coal per kg coke, ~0.20 kg gas per kg coke (low-confidence "
        "worldsteel/cokemaking estimate).",
        "Coke-oven gas byproduct mass per kg coke.",
        "production",
    ),
    "production.coal_tar_kg_per_coke_kg": _p(
        "production.coal_tar_kg_per_coke_kg", 0.06, "kg/kg coke",
        "Coal tar ~3-5% of dry coal charge; ~0.06 kg per kg coke at 70% yield "
        "(low-confidence cokemaking estimate).",
        "Coal-tar byproduct mass per kg coke.",
        "production",
    ),
    "production.coke_oven_elapsed_hours": _p(
        "production.coke_oven_elapsed_hours", 18.0, "h",
        "Coking cycle ~12-24 h in a coke oven; 18 h nominal.",
        "Elapsed time of coking.",
        "production",
    ),
    "production.coke_oven_labor_hours": _p(
        "production.coke_oven_labor_hours", 2.0, "h",
        "Labour per tonne-scale coke batch in an industrial oven; estimate for "
        "simulation-scale batch.",
        "Labour time of coking.",
        "production",
    ),
    "production.blast_furnace_ore_kg_per_pig_kg": _p(
        "production.blast_furnace_ore_kg_per_pig_kg", 1.37, "kg/kg",
        "World steelmaking statistics: ~1370 kg iron ore per 1000 kg pig iron "
        "(user specification; worldsteel raw-material data).",
        "Blast-furnace ore input per kg pig iron.",
        "production",
    ),
    "production.blast_furnace_coke_kg_per_pig_kg": _p(
        "production.blast_furnace_coke_kg_per_pig_kg", 0.78, "kg/kg",
        "World steelmaking statistics: ~780 kg coke per 1000 kg pig iron "
        "(user specification; worldsteel raw-material data).",
        "Blast-furnace coke input per kg pig iron.",
        "production",
    ),
    "production.blast_furnace_limestone_kg_per_pig_kg": _p(
        "production.blast_furnace_limestone_kg_per_pig_kg", 0.20, "kg/kg",
        "Limestone flux ~150-250 kg per tonne pig iron; 200 kg used (estimate "
        "from blast-furnace flux practice).",
        "Blast-furnace flux input per kg pig iron.",
        "production",
    ),
    "production.blast_furnace_slag_kg_per_pig_kg": _p(
        "production.blast_furnace_slag_kg_per_pig_kg", 0.35, "kg/kg",
        "Blast-furnace slag ~300-400 kg per tonne pig iron; 350 kg used.",
        "Slag byproduct mass.",
        "production",
    ),
    "production.blast_furnace_gas_kg_per_pig_kg": _p(
        "production.blast_furnace_gas_kg_per_pig_kg", 1.0, "kg/kg",
        "Process-boundary gas/volatile mass assigned to close the mass balance "
        "at 2350 kg inputs per 1000 kg pig iron; blast air/O2 not tracked yet.",
        "Off-gas byproduct mass (simplified boundary).",
        "production",
    ),
    "production.blast_furnace_temp_c": _p(
        "production.blast_furnace_temp_c", 1500.0, "degC",
        "Raceway/flame temperature in a blast furnace ~1500-2200 degC; 1500 "
        "degC nominal for slag/metal tapping constraints.",
        "Physical constraint of blast-furnace smelting.",
        "production",
    ),
    "production.blast_furnace_elapsed_hours": _p(
        "production.blast_furnace_elapsed_hours", 8.0, "h",
        "Continuous blast furnace; per batch campaign time scaled to 8 h; "
        "simulation approximation.",
        "Elapsed time per batch.",
        "production",
    ),
    "production.blast_furnace_labor_hours": _p(
        "production.blast_furnace_labor_hours", 1.0, "h",
        "Direct labour supervision for one batch in an industrial furnace; "
        "estimate.",
        "Labour time per batch.",
        "production",
    ),
    "production.bof_pig_iron_kg_per_steel_kg": _p(
        "production.bof_pig_iron_kg_per_steel_kg", 0.90, "kg/kg",
        "BOF metallic charge ~90% hot metal + coolant/ore; simplified here to "
        "pig iron 0.90 kg per kg crude steel output basis.",
        "BOF pig-iron input.",
        "production",
    ),
    "production.bof_oxygen_kg_per_steel_kg": _p(
        "production.bof_oxygen_kg_per_steel_kg", 0.08, "kg/kg",
        "Oxygen consumption in BOF ~50-60 m3/t steel (~0.08 kg/kg using O2 "
        "density 1.43 kg/m3); estimate.",
        "BOF oxygen input.",
        "production",
    ),
    "production.bof_lime_kg_per_steel_kg": _p(
        "production.bof_lime_kg_per_steel_kg", 0.02, "kg/kg",
        "Burnt lime flux ~20 kg per tonne steel in BOF; estimate.",
        "BOF lime input.",
        "production",
    ),
    "production.bof_steel_kg_per_batch": _p(
        "production.bof_steel_kg_per_batch", 0.85, "kg/kg input",
        "Crude steel output 0.85 kg per 1.0 kg charge (0.90 kg hot metal + "
        "0.08 kg oxygen + 0.02 kg lime); slag 0.06 kg and off-gas 0.09 kg "
        "close the mass balance (low-confidence simplified BOF yield).",
        "Primary BOF steel output.",
        "production",
    ),
    "production.bof_slag_kg_per_batch": _p(
        "production.bof_slag_kg_per_batch", 0.06, "kg/kg input",
        "BOF slag ~60 kg per 1000 kg charge in this simplified boundary; "
        "estimate.",
        "BOF slag byproduct.",
        "production",
    ),
    "production.bof_offgas_co_kg_per_batch": _p(
        "production.bof_offgas_co_kg_per_batch", 0.0854, "kg/kg input",
        "Carbon monoxide mass from BOF decarburization per 1.0 kg charge; "
        "chosen so carbon from 0.90 kg hot metal (4.3% C) closes against "
        "0.85 kg steel (0.1% C) and 0.0046 kg CO2 (low-confidence).",
        "BOF off-gas CO byproduct.",
        "production",
    ),
    "production.bof_offgas_co2_kg_per_batch": _p(
        "production.bof_offgas_co2_kg_per_batch", 0.0046, "kg/kg input",
        "Carbon dioxide mass in BOF off-gas per 1.0 kg charge; carbon balance "
        "with CO and steel (low-confidence estimate).",
        "BOF off-gas CO2 byproduct.",
        "production",
    ),
    "production.bof_temp_c": _p(
        "production.bof_temp_c", 1650.0, "degC",
        "BOF tapping temperature ~1600-1700 degC; 1650 degC nominal.",
        "Physical constraint of BOF refining.",
        "production",
    ),
    "production.bof_elapsed_hours": _p(
        "production.bof_elapsed_hours", 1.0, "h",
        "BOF blow and tap ~20-40 min plus charging; 1 h batch time in this "
        "simulation, estimate.",
        "Elapsed time per batch.",
        "production",
    ),
    "production.bof_labor_hours": _p(
        "production.bof_labor_hours", 0.25, "h",
        "Direct labour per BOF batch; estimate.",
        "Labour time per batch.",
        "production",
    ),
    "production.calcination_lime_yield": _p(
        "production.calcination_lime_yield", 0.56, "kg/kg",
        "Stoichiometry CaCO3 (100.09) -> CaO (56.08) + CO2 (44.01); 0.56 kg "
        "quicklime and 0.44 kg CO2 per kg pure CaCO3 (CRC Handbook).",
        "Lime kiln mass balance.",
        "production",
    ),
    "production.calcination_temp_c": _p(
        "production.calcination_temp_c", 900.0, "degC",
        "Limestone calcination temperature ~825-900 degC; 900 degC nominal.",
        "Physical constraint of lime calcination.",
        "production",
    ),
    "production.calcination_elapsed_hours": _p(
        "production.calcination_elapsed_hours", 4.0, "h",
        "Lime kiln batch time; simulation-scale estimate.",
        "Elapsed time per lime batch.",
        "production",
    ),
    "production.calcination_labor_hours": _p(
        "production.calcination_labor_hours", 1.0, "h",
        "Direct labour per lime batch; estimate.",
        "Labour time per lime batch.",
        "production",
    ),
    "production.rolling_yield_fraction": _p(
        "production.rolling_yield_fraction", 0.88, "fraction",
        "Hot rolling yield ~85-92% (crop ends, scale, edge trim); 88% used, "
        "estimate.",
        "Steel sheet output and rolling scrap byproduct.",
        "production",
    ),
    "production.cast_roll_elapsed_hours": _p(
        "production.cast_roll_elapsed_hours", 12.0, "h",
        "Continuous casting + slab reheating + hot rolling batch time; "
        "simulation approximation.",
        "Elapsed time per steel sheet batch.",
        "production",
    ),
    "production.cast_roll_labor_hours": _p(
        "production.cast_roll_labor_hours", 2.0, "h",
        "Direct labour per cast/roll batch; estimate.",
        "Labour time per steel sheet batch.",
        "production",
    ),
    "production.build_bloomery_elapsed_hours": _p(
        "production.build_bloomery_elapsed_hours", 48.0, "h",
        "Building and drying a small clay-and-stone bloomery furnace; estimate "
        "(requires drying before firing).",
        "Elapsed time to build the furnace.",
        "production",
    ),
    "production.build_bloomery_labor_hours": _p(
        "production.build_bloomery_labor_hours", 16.0, "h",
        "Human labour to gather clay/cobble and build the bloomery; estimate.",
        "Labour time to build the furnace.",
        "production",
    ),
    "production.build_forge_elapsed_hours": _p(
        "production.build_forge_elapsed_hours", 12.0, "h",
        "Building and drying a clay-and-stone forge hearth; estimate.",
        "Elapsed time to build the hearth.",
        "production",
    ),
    "production.build_forge_labor_hours": _p(
        "production.build_forge_labor_hours", 6.0, "h",
        "Human labour to build the forge hearth; estimate.",
        "Labour time to build the hearth.",
        "production",
    ),
    "production.bloomery_clay_kg": _p(
        "production.bloomery_clay_kg", 180.0, "kg",
        "Clay for a small clay-and-stone bloomery furnace (shaft, tuyere, "
        "lining); estimate.",
        "Blast/bloomery furnace construction input.",
        "production",
    ),
    "production.bloomery_cobble_kg": _p(
        "production.bloomery_cobble_kg", 100.0, "kg",
        "Stone/cobble for the bloomery furnace base and walls; estimate.",
        "Furnace construction input.",
        "production",
    ),
    "production.forge_clay_kg": _p(
        "production.forge_clay_kg", 40.0, "kg",
        "Clay for a small forge hearth; estimate.",
        "Forge hearth construction input.",
        "production",
    ),
    "production.forge_cobble_kg": _p(
        "production.forge_cobble_kg", 30.0, "kg",
        "Stone/cobble for the forge hearth base; estimate.",
        "Forge hearth construction input.",
        "production",
    ),

    # ---------- manual collection rates for shovel-chain raw materials ----------
    "production.collect_iron_ore_kg_per_hour": _p(
        "production.collect_iron_ore_kg_per_hour", 15.0, "kg/h",
        "Manual surface collection of iron-ore fragments with hand tools; "
        "simulation-scale estimate, low confidence.",
        "Duration of manual iron-ore extraction.",
        "production",
    ),
    "production.collect_coal_kg_per_hour": _p(
        "production.collect_coal_kg_per_hour", 20.0, "kg/h",
        "Manual outcrop coal gathering; simulation-scale estimate, low confidence.",
        "Duration of coal extraction.",
        "production",
    ),
    "production.collect_limestone_kg_per_hour": _p(
        "production.collect_limestone_kg_per_hour", 15.0, "kg/h",
        "Manual limestone gathering from surface outcrops; estimate.",
        "Duration of limestone extraction.",
        "production",
    ),
    "production.collect_ash_timber_kg_per_hour": _p(
        "production.collect_ash_timber_kg_per_hour", 10.0, "kg/h",
        "Felling and trimming ash trees with simple tools; simulation-scale "
        "estimate, low confidence.",
        "Duration of ash roundwood collection.",
        "production",
    ),
    "production.collect_flax_seed_kg_per_hour": _p(
        "production.collect_flax_seed_kg_per_hour", 4.0, "kg/h",
        "Hand harvesting/threshing flax seed; simulation-scale estimate.",
        "Duration of flax-seed collection.",
        "production",
    ),
    "production.collect_clay_kg_per_hour": _p(
        "production.collect_clay_kg_per_hour", 10.0, "kg/h",
        "Digging floodplain clay with hands/simple tools; estimate.",
        "Duration of clay collection.",
        "production",
    ),
    "production.work_window_start_hour": _p(
        "production.work_window_start_hour", 6.0, "hour of day",
        "Production work window starts at 06:00, matching the default "
        "community day schedule (wake at 06:00 after 8 h sleep).",
        "Earliest hour for scheduled production work blocks.",
        "production",
    ),
    "production.work_window_hours": _p(
        "production.work_window_hours", 8.0, "h/day",
        "ILO Convention 1 (1919): 8-hour working day; production reserves at "
        "most 8 h per person per day.",
        "Daily labour capacity for scheduled production work.",
        "production",
    ),
    "production.research_assay_elapsed_hours": _p(
        "production.research_assay_elapsed_hours", 4.0, "h",
        "Field sampling, sample preparation and assay workflow (USGS field "
        "methods; simulation-scale estimate, low confidence).",
        "Elapsed time for one field assay/research task.",
        "production",
    ),
    "production.research_assay_labor_hours": _p(
        "production.research_assay_labor_hours", 3.0, "h",
        "Direct human labour for sampling, sample preparation, assay and "
        "recording; simulation-scale estimate.",
        "Labour time for one field assay/research task.",
        "production",
    ),
    "production.iron_ore_moisture_fraction": _p(
        "production.iron_ore_moisture_fraction", 0.05, "mass fraction H2O",
        "Surface iron-ore moisture ~3-8% (USGS/industry order-of-magnitude); "
        "5% used as an explicit assayed value, low confidence.",
        "Moisture measured by the iron-ore grade assay.",
        "production",
    ),
    "production.ore_assay_uncertainty_percent": _p(
        "production.ore_assay_uncertainty_percent", 2.0, "percentage points",
        "Hand sampling and field assay uncertainty estimate +/-2 percentage "
        "points; low confidence, pending calibration.",
        "Explicit uncertainty reported with assayed ore properties.",
        "production",
    ),
    "production.max_recovery_attempts": _p(
        "production.max_recovery_attempts", 2, "attempts",
        "Simulation policy limit: at most two automatic recovery attempts "
        "(reschedule/replan) before a production goal fails.",
        "Bounds automatic recovery to prevent infinite retry loops.",
        "production",
    ),
    "production.equipment_wear_points_per_use": _p(
        "production.equipment_wear_points_per_use", 2.0, "condition points/use",
        "Simulation-scale condition-based wear (0-100 index, 2 points per "
        "production use; 40 uses from new to the 20-point breakdown threshold). "
        "Low-confidence maintenance-engineering estimate, not a measured "
        "equipment reliability curve.",
        "Condition lost by reusable equipment each time it is used by an operation.",
        "production",
    ),
    "production.equipment_critical_condition": _p(
        "production.equipment_critical_condition", 20.0, "condition points",
        "Equipment is declared broken when its 0-100 condition falls to or below "
        "20 points; simulation-scale threshold for a major overhaul.",
        "Breakdown threshold on the equipment condition index.",
        "production",
    ),
    "production.equipment_repaired_condition": _p(
        "production.equipment_repaired_condition", 100.0, "condition points",
        "A completed overhaul/repair restores the equipment condition index to "
        "100 (all worn clay/stone/iron parts replaced); simulation policy.",
        "Condition restored by a repair task.",
        "production",
    ),
    "production.repair_forge_hearth_clay_kg": _p(
        "production.repair_forge_hearth_clay_kg", 8.0, "kg",
        "Clay for re-lining/repointing a small clay-and-stone forge hearth; "
        "simulation-scale material estimate (low confidence).",
        "Clay spare part consumed by forge-hearth repair.",
        "production",
    ),
    "production.repair_forge_hearth_cobble_kg": _p(
        "production.repair_forge_hearth_cobble_kg", 5.0, "kg",
        "Cobble/stone for replacing cracked hearth stones in a small forge; "
        "simulation-scale material estimate (low confidence).",
        "Cobble spare part consumed by forge-hearth repair.",
        "production",
    ),
    "production.repair_forge_hearth_elapsed_hours": _p(
        "production.repair_forge_hearth_elapsed_hours", 8.0, "h",
        "Cleaning, re-lining with clay and air-drying a small forge hearth; "
        "simulation-scale estimate (low confidence).",
        "Elapsed time of forge-hearth repair.",
        "production",
    ),
    "production.repair_forge_hearth_labor_hours": _p(
        "production.repair_forge_hearth_labor_hours", 3.0, "h",
        "Direct labour to re-line and finish a small forge hearth; "
        "simulation-scale estimate (low confidence).",
        "Labour time of forge-hearth repair.",
        "production",
    ),
    "production.repair_bloomery_furnace_clay_kg": _p(
        "production.repair_bloomery_furnace_clay_kg", 35.0, "kg",
        "Clay for re-lining a small clay-and-stone bloomery furnace after "
        "thermal/mechanical wear; simulation-scale estimate (low confidence).",
        "Clay spare part consumed by bloomery-furnace repair.",
        "production",
    ),
    "production.repair_bloomery_furnace_cobble_kg": _p(
        "production.repair_bloomery_furnace_cobble_kg", 15.0, "kg",
        "Cobble/stone for rebuilding cracked walls of a small bloomery furnace; "
        "simulation-scale estimate (low confidence).",
        "Cobble spare part consumed by bloomery-furnace repair.",
        "production",
    ),
    "production.repair_bloomery_furnace_elapsed_hours": _p(
        "production.repair_bloomery_furnace_elapsed_hours", 24.0, "h",
        "Rebuilding and air-drying the clay lining of a small bloomery furnace; "
        "simulation-scale estimate (low confidence).",
        "Elapsed time of bloomery-furnace repair.",
        "production",
    ),
    "production.repair_bloomery_furnace_labor_hours": _p(
        "production.repair_bloomery_furnace_labor_hours", 8.0, "h",
        "Direct labour to rebuild and finish a small bloomery furnace; "
        "simulation-scale estimate (low confidence).",
        "Labour time of bloomery-furnace repair.",
        "production",
    ),
    "production.collect_air_kg_per_hour": _p(
        "production.collect_air_kg_per_hour", 3600.0, "kg/h",
        "Air intake of a small industrial compressor/fan ~1 kg/s = 3600 kg/h; "
        "simulation-scale estimate (low confidence).",
        "Rate at which the oxygen plant draws atmospheric air from the local air source.",
        "production",
    ),
    "production.air_oxygen_mass_fraction": _p(
        "production.air_oxygen_mass_fraction", 0.232, "mass fraction",
        "Dry air composition ~23.2% O2 by mass (NASA Earth Fact Sheet / US Standard Atmosphere).",
        "Oxygen mass fraction separated from air.",
        "production",
    ),
    "production.air_nitrogen_mass_fraction": _p(
        "production.air_nitrogen_mass_fraction", 0.755, "mass fraction",
        "Dry air composition ~75.5% N2 by mass (NASA Earth Fact Sheet / US Standard Atmosphere).",
        "Nitrogen byproduct mass fraction separated from air.",
        "production",
    ),
    "production.air_argon_mass_fraction": _p(
        "production.air_argon_mass_fraction", 0.013, "mass fraction",
        "Dry air composition ~1.3% Ar by mass (NASA Earth Fact Sheet / US Standard Atmosphere); "
        "CO2/neon trace fractions neglected and documented.",
        "Argon byproduct mass fraction separated from air.",
        "production",
    ),
    "production.air_separation_charcoal_kg_per_kg_air": _p(
        "production.air_separation_charcoal_kg_per_kg_air", 0.05, "kg charcoal/kg air",
        "Small cryogenic/PSA air separation needs ~0.4-0.6 kWh/kg O2; with a "
        "low-technology charcoal-fired generator (~20-30% conversion) this is "
        "modeled as ~0.05 kg charcoal per kg air (~0.22 kg charcoal/kg O2), "
        "low-confidence estimate. Charcoal ash/flue mass is recorded as exhaust.",
        "Fuel input per kg of atmospheric air processed by the oxygen plant.",
        "production",
    ),
    "production.air_separation_elapsed_hours": _p(
        "production.air_separation_elapsed_hours", 2.0, "h",
        "Batch campaign time for separating 10 kg of air in a small oxygen "
        "plant; simulation-scale estimate (low confidence).",
        "Elapsed time per 10 kg air separation batch.",
        "production",
    ),
    "production.air_separation_labor_hours": _p(
        "production.air_separation_labor_hours", 0.5, "h",
        "Direct labour to charge, monitor and draw products from a small air "
        "separation batch; simulation-scale estimate (low confidence).",
        "Direct labour per 10 kg air separation batch.",
        "production",
    ),
    "production.air_separation_temp_c": _p(
        "production.air_separation_temp_c", -185.0, "degC",
        "Cryogenic air distillation operates near -196..-185 C; -185 C nominal "
        "(PSA alternatives could operate near ambient).",
        "Nominal separation temperature used in process constraints.",
        "production",
    ),

    # ---------- Stage 31: thermodynamic / gas chemistry references ----------
    "thermo.co_lhv_mj_per_kg": _p(
        "thermo.co_lhv_mj_per_kg", 10.1, "MJ/kg CO",
        "Lower heating value of carbon monoxide 10.1 MJ/kg (NIST Chemistry "
        "WebBook / standard thermochemistry: 283 kJ/mol CO).",
        "Theoretical chemical energy available if BOF CO off-gas is oxidized.",
        "thermo",
    ),
    "thermo.caco3_calcination_kj_per_kg": _p(
        "thermo.caco3_calcination_kj_per_kg", 1778.0, "kJ/kg CaCO3",
        "CaCO3 -> CaO + CO2 reaction enthalpy ~178 kJ/mol (CRC Handbook); "
        "178 / 0.10009 kg/mol = 1778 kJ/kg CaCO3.",
        "Endothermic heat demand of limestone calcination per kg CaCO3.",
        "thermo",
    ),
    "thermo.pig_iron_carbon_fraction": _p(
        "thermo.pig_iron_carbon_fraction", 0.043, "mass fraction C",
        "Blast-furnace hot metal typically contains ~4.0-4.5% carbon; 4.3% "
        "used for BOF carbon-balance closure (low-confidence estimate).",
        "Carbon content of BOF pig iron charge.",
        "thermo",
    ),
    "thermo.crude_steel_carbon_fraction": _p(
        "thermo.crude_steel_carbon_fraction", 0.001, "mass fraction C",
        "BOF crude steel carbon ~0.05-0.10%; 0.1% used in the simplified "
        "carbon balance before secondary metallurgy (low confidence).",
        "Residual carbon content of BOF crude steel.",
        "thermo",
    ),

    # ---------- Stage 36: gas mixtures, sensible heat, efficiency, recovery ----------
    # Representative dry-gas volumetric analyses. Ranges are documented in the
    # source text; each value is a low-confidence nominal within the range.
    "thermo.coke_oven_gas_mole_fraction_h2": _p(
        "thermo.coke_oven_gas_mole_fraction_h2", 0.58, "mole fraction",
        "Typical by-product coke-oven gas: H2 55-60 vol% (worldsteel/cokemaking "
        "gas analyses).",
        "Hydrogen share of coke-oven gas by volume.",
        "thermo",
    ),
    "thermo.coke_oven_gas_mole_fraction_ch4": _p(
        "thermo.coke_oven_gas_mole_fraction_ch4", 0.26, "mole fraction",
        "Typical coke-oven gas: CH4 23-27 vol%.",
        "Methane share of coke-oven gas by volume.",
        "thermo",
    ),
    "thermo.coke_oven_gas_mole_fraction_co": _p(
        "thermo.coke_oven_gas_mole_fraction_co", 0.06, "mole fraction",
        "Typical coke-oven gas: CO 5-7 vol%.",
        "Carbon-monoxide share of coke-oven gas by volume.",
        "thermo",
    ),
    "thermo.coke_oven_gas_mole_fraction_co2": _p(
        "thermo.coke_oven_gas_mole_fraction_co2", 0.02, "mole fraction",
        "Typical coke-oven gas: CO2 1-3 vol%.",
        "Carbon-dioxide share of coke-oven gas by volume.",
        "thermo",
    ),
    "thermo.coke_oven_gas_mole_fraction_n2": _p(
        "thermo.coke_oven_gas_mole_fraction_n2", 0.08, "mole fraction",
        "Typical coke-oven gas: N2 3-8 vol%.",
        "Nitrogen share of coke-oven gas by volume.",
        "thermo",
    ),
    "thermo.blast_furnace_gas_mole_fraction_co": _p(
        "thermo.blast_furnace_gas_mole_fraction_co", 0.22, "mole fraction",
        "Typical blast-furnace top gas: CO 20-25 vol%.",
        "Carbon-monoxide share of blast-furnace gas by volume.",
        "thermo",
    ),
    "thermo.blast_furnace_gas_mole_fraction_co2": _p(
        "thermo.blast_furnace_gas_mole_fraction_co2", 0.20, "mole fraction",
        "Typical blast-furnace top gas: CO2 17-22 vol%.",
        "Carbon-dioxide share of blast-furnace gas by volume.",
        "thermo",
    ),
    "thermo.blast_furnace_gas_mole_fraction_h2": _p(
        "thermo.blast_furnace_gas_mole_fraction_h2", 0.03, "mole fraction",
        "Typical blast-furnace top gas: H2 2-4 vol%.",
        "Hydrogen share of blast-furnace gas by volume.",
        "thermo",
    ),
    "thermo.blast_furnace_gas_mole_fraction_n2": _p(
        "thermo.blast_furnace_gas_mole_fraction_n2", 0.55, "mole fraction",
        "Typical blast-furnace top gas: N2 50-55 vol% (hot blast nitrogen).",
        "Nitrogen share of blast-furnace gas by volume.",
        "thermo",
    ),
    "thermo.bloomery_exhaust_mole_fraction_co": _p(
        "thermo.bloomery_exhaust_mole_fraction_co", 0.10, "mole fraction",
        "Experimental bloomery off-gas is highly variable; CO 5-15 vol% "
        "nominal (archaeometallurgy furnace runs, low confidence).",
        "Carbon-monoxide share of bloomery exhaust by volume.",
        "thermo",
    ),
    "thermo.bloomery_exhaust_mole_fraction_co2": _p(
        "thermo.bloomery_exhaust_mole_fraction_co2", 0.16, "mole fraction",
        "Experimental bloomery off-gas: CO2 10-20 vol% nominal (low confidence).",
        "Carbon-dioxide share of bloomery exhaust by volume.",
        "thermo",
    ),
    "thermo.bloomery_exhaust_mole_fraction_h2": _p(
        "thermo.bloomery_exhaust_mole_fraction_h2", 0.02, "mole fraction",
        "Experimental bloomery off-gas: H2 ~1-3 vol% from charcoal volatiles "
        "and moisture (low confidence).",
        "Hydrogen share of bloomery exhaust by volume.",
        "thermo",
    ),
    "thermo.bloomery_exhaust_mole_fraction_n2": _p(
        "thermo.bloomery_exhaust_mole_fraction_n2", 0.72, "mole fraction",
        "Bloomery off-gas is mostly nitrogen from combustion air (low confidence).",
        "Nitrogen share of bloomery exhaust by volume.",
        "thermo",
    ),
    "thermo.charcoal_volatiles_mole_fraction_co": _p(
        "thermo.charcoal_volatiles_mole_fraction_co", 0.28, "mole fraction",
        "Charcoal retort pyrolysis gas: CO 20-35 vol% (highly variable feedstock, "
        "low confidence).",
        "Carbon-monoxide share of charcoal volatiles by volume.",
        "thermo",
    ),
    "thermo.charcoal_volatiles_mole_fraction_co2": _p(
        "thermo.charcoal_volatiles_mole_fraction_co2", 0.22, "mole fraction",
        "Charcoal retort pyrolysis gas: CO2 15-30 vol% (low confidence).",
        "Carbon-dioxide share of charcoal volatiles by volume.",
        "thermo",
    ),
    "thermo.charcoal_volatiles_mole_fraction_ch4": _p(
        "thermo.charcoal_volatiles_mole_fraction_ch4", 0.12, "mole fraction",
        "Charcoal retort pyrolysis gas: CH4 8-18 vol% (low confidence).",
        "Methane share of charcoal volatiles by volume.",
        "thermo",
    ),
    "thermo.charcoal_volatiles_mole_fraction_h2": _p(
        "thermo.charcoal_volatiles_mole_fraction_h2", 0.28, "mole fraction",
        "Charcoal retort pyrolysis gas: H2 20-35 vol% (low confidence).",
        "Hydrogen share of charcoal volatiles by volume.",
        "thermo",
    ),
    "thermo.charcoal_volatiles_mole_fraction_n2": _p(
        "thermo.charcoal_volatiles_mole_fraction_n2", 0.10, "mole fraction",
        "Charcoal retort pyrolysis gas: N2 ~5-10 vol% (low confidence).",
        "Nitrogen share of charcoal volatiles by volume.",
        "thermo",
    ),
    "thermo.h2_lhv_mj_per_kg": _p(
        "thermo.h2_lhv_mj_per_kg", 120.0, "MJ/kg H2",
        "Lower heating value of hydrogen 119.96 MJ/kg (NIST Chemistry WebBook: "
        "241.8 kJ/mol H2O liquid basis, 2.016 kg/kmol).",
        "Theoretical chemical energy of H2 in a fuel-gas mixture.",
        "thermo",
    ),
    "thermo.ch4_lhv_mj_per_kg": _p(
        "thermo.ch4_lhv_mj_per_kg", 50.0, "MJ/kg CH4",
        "Lower heating value of methane 50.0 MJ/kg (NIST Chemistry WebBook: "
        "802.3 kJ/mol full combustion, 16.043 kg/kmol).",
        "Theoretical chemical energy of CH4 in a fuel-gas mixture.",
        "thermo",
    ),
    "thermo.carbon_to_co_kj_per_kg_c": _p(
        "thermo.carbon_to_co_kj_per_kg_c", 9200.0, "kJ/kg C",
        "C + 1/2 O2 -> CO enthalpy -110.5 kJ/mol (CRC/NIST); "
        "110.5 / 0.012011 = 9200 kJ/kg C.",
        "Heat released when carbon oxidizes to CO.",
        "thermo",
    ),
    "thermo.carbon_to_co2_kj_per_kg_c": _p(
        "thermo.carbon_to_co2_kj_per_kg_c", 32760.0, "kJ/kg C",
        "C + O2 -> CO2 enthalpy -393.5 kJ/mol (CRC/NIST); "
        "393.5 / 0.012011 = 32760 kJ/kg C.",
        "Heat released when carbon oxidizes to CO2.",
        "thermo",
    ),
    "thermo.cp_flue_gas_kj_per_kg_k": _p(
        "thermo.cp_flue_gas_kj_per_kg_k", 1.05, "kJ/(kg.K)",
        "Mean specific heat of N2/CO2/H2O flue gas over 20-1000 C is ~1.0-1.2 "
        "kJ/(kg.K) (NIST Shomate data); 1.05 used.",
        "Specific heat capacity used for off-gas sensible heat.",
        "thermo",
    ),
    "thermo.cp_steel_kj_per_kg_k": _p(
        "thermo.cp_steel_kj_per_kg_k", 0.55, "kJ/(kg.K)",
        "Mean specific heat of iron/steel from 20 C to 1600 C is ~0.50-0.65 "
        "kJ/(kg.K) (NIST/CRC); 0.55 used.",
        "Specific heat capacity used for molten steel sensible heat.",
        "thermo",
    ),
    "thermo.cp_slag_kj_per_kg_k": _p(
        "thermo.cp_slag_kj_per_kg_k", 1.1, "kJ/(kg.K)",
        "Mean specific heat of molten silicate slag ~1.0-1.2 kJ/(kg.K) "
        "(metallurgical data); 1.1 used.",
        "Specific heat capacity used for slag sensible heat.",
        "thermo",
    ),
    "thermo.cp_limestone_kj_per_kg_k": _p(
        "thermo.cp_limestone_kj_per_kg_k", 0.90, "kJ/(kg.K)",
        "Specific heat of calcite ~0.84-0.92 kJ/(kg.K) (CRC Handbook); 0.90 used.",
        "Specific heat capacity used for limestone charge heating.",
        "thermo",
    ),
    "thermo.cp_quicklime_kj_per_kg_k": _p(
        "thermo.cp_quicklime_kj_per_kg_k", 0.85, "kJ/(kg.K)",
        "Specific heat of calcium oxide ~0.75-0.90 kJ/(kg.K) (CRC Handbook); "
        "0.85 used.",
        "Specific heat capacity used for quicklime product heating.",
        "thermo",
    ),
    "thermo.ambient_temperature_c": _p(
        "thermo.ambient_temperature_c", 20.0, "degC",
        "Reference ambient temperature for sensible-heat integration.",
        "Cold-end temperature of charges and products.",
        "thermo",
    ),
    "thermo.flue_gas_exit_temperature_c": _p(
        "thermo.flue_gas_exit_temperature_c", 200.0, "degC",
        "Heat-recovery flue exit above acid dew point ~150 C; 200 C nominal "
        "for a simple recuperator (low confidence).",
        "Temperature to which off-gas can be cooled for heat recovery.",
        "thermo",
    ),
    "thermo.furnace_thermal_efficiency": _p(
        "thermo.furnace_thermal_efficiency", 0.45, "fraction",
        "Charcoal-fired kiln/furnace useful heat fraction ~30-60%; 45% nominal "
        "for low-technology firing (low-confidence engineering estimate).",
        "Fraction of fuel chemical energy delivered as useful process heat.",
        "thermo",
    ),
    "thermo.heat_recovery_fraction": _p(
        "thermo.heat_recovery_fraction", 0.25, "fraction",
        "Simple recuperative recovery recovers ~20-30% of off-gas sensible heat; "
        "25% nominal (low-confidence engineering estimate).",
        "Fraction of off-gas sensible heat that can be recuperated.",
        "thermo",
    ),
    "production.steel_saw_sheet_kg": _p(
        "production.steel_saw_sheet_kg", 0.35, "kg",
        "Steel stock for one workshop steel saw blade/back forged from "
        "2 mm steel sheet; simulation-scale estimate (low confidence).",
        "Steel sheet input for a steel saw.",
        "production",
    ),
    "production.steel_saw_forge_elapsed_hours": _p(
        "production.steel_saw_forge_elapsed_hours", 2.0, "h",
        "Heating, forging and finishing one steel saw from sheet stock; "
        "simulation-scale estimate (low confidence).",
        "Elapsed time for forging a steel saw.",
        "production",
    ),
    "production.steel_saw_forge_labor_hours": _p(
        "production.steel_saw_forge_labor_hours", 1.0, "h",
        "Direct labour to forge and finish one steel saw; simulation-scale "
        "estimate (low confidence).",
        "Labour time for forging a steel saw.",
        "production",
    ),
}

# Community-workshop scale industrial machinery. These are deliberately smaller
# than full-scale plants (which weigh tonnes and cost millions) so that one
# community can bootstrap them; material masses and labour times are explicit
# low-confidence simulation-scale estimates registered below with sources.
INDUSTRIAL_EQUIPMENT_SPECS: dict[str, dict] = {
    "industrial_coke_oven": {
        "process_id": "build_industrial_coke_oven",
        "name": "Build industrial coke oven",
        "purpose": "Build a small batch coke-oven battery from masonry and a wrought-iron frame for carbonizing coal without air.",
        "clay": 120.0, "cobble": 80.0, "bloom_iron": 5.0,
        "elapsed": 72.0, "labor": 24.0, "action": "build_structure",
        "tech_level": 4,
        "source": "Worldsteel by-product coke oven practice; scaled down to a community-workshop batch oven (masonry/refractory + wrought-iron doors), low confidence.",
        "limits": "Prototype workshop scale, not a full coke-oven battery (~tens of tonnes); firing/refractory brick chemistry simplified.",
    },
    "industrial_lime_kiln": {
        "process_id": "build_industrial_lime_kiln",
        "name": "Build industrial lime kiln",
        "purpose": "Build a small masonry lime kiln with a wrought-iron grate for calcining crushed limestone.",
        "clay": 80.0, "cobble": 100.0, "bloom_iron": 2.0,
        "elapsed": 48.0, "labor": 18.0, "action": "build_structure",
        "tech_level": 4,
        "source": "Lime-kiln practice (vertical masonry kiln with iron grate); scaled to community-workshop batch size, low confidence.",
        "limits": "Prototype workshop scale; refractory brick composition and fuel-firing details simplified.",
    },
    "blast_furnace": {
        "process_id": "build_blast_furnace",
        "name": "Build industrial blast furnace",
        "purpose": "Build a small clay/stone/iron blast furnace with hot-blast stoves for smelting iron concentrate with coke.",
        "clay": 200.0, "cobble": 300.0, "bloom_iron": 10.0,
        "elapsed": 120.0, "labor": 48.0, "action": "build_structure",
        "tech_level": 4,
        "source": "Worldsteel blast-furnace practice (refractory shaft, hot-blast stoves, iron shell); scaled to a community-workshop furnace, low confidence.",
        "limits": "Prototype workshop scale; hot-blast stove/air main construction folded into furnace mass; no full-scale refractory engineering.",
    },
    "bof_converter": {
        "process_id": "build_bof_converter",
        "name": "Build BOF converter",
        "purpose": "Build a small basic oxygen furnace vessel with oxygen lance and trunnion frame.",
        "clay": 40.0, "cobble": 50.0, "bloom_iron": 12.0,
        "elapsed": 72.0, "labor": 24.0, "action": "assemble_parts",
        "tech_level": 4,
        "source": "BOF steelmaking vessel practice (refractory-lined steel shell, lance); scaled to workshop prototype with wrought-iron shell, low confidence.",
        "limits": "Prototype workshop scale; uses wrought-iron shell rather than rolled steel plate to bootstrap; gas cleaning and lance cooling not modeled.",
    },
    "caster_rolling_mill": {
        "process_id": "build_caster_rolling_mill",
        "name": "Build caster and rolling mill",
        "purpose": "Build a small continuous caster and hot strip rolling mill from masonry foundation, cobble and wrought-iron frames/rolls.",
        "clay": 30.0, "cobble": 100.0, "bloom_iron": 15.0,
        "elapsed": 96.0, "labor": 36.0, "action": "assemble_parts",
        "tech_level": 4,
        "source": "Continuous casting + hot rolling mill practice (roll stands, frames, slab path); scaled to workshop prototype, low confidence.",
        "limits": "Prototype workshop scale; power drive/gearing simplified into wrought-iron mass, rolling speed/cooling not separately modeled.",
    },
    "press_shear": {
        "process_id": "build_press_shear",
        "name": "Build blanking press and shear",
        "purpose": "Build a manual/mechanical blanking shear and forming press with die set for blade blanks.",
        "clay": 5.0, "cobble": 40.0, "bloom_iron": 6.0,
        "elapsed": 48.0, "labor": 18.0, "action": "assemble_parts",
        "tech_level": 4,
        "source": "Sheet-metal blanking press/shear practice; scaled to a workshop press with wrought-iron frame and stone base, low confidence.",
        "limits": "Prototype workshop scale; press drive and die steel metallurgy simplified.",
    },
    "heat_treatment_furnace": {
        "process_id": "build_heat_treatment_furnace",
        "name": "Build heat-treatment furnace",
        "purpose": "Build a small masonry heat-treatment furnace with wrought-iron fittings for hardening and tempering blades.",
        "clay": 50.0, "cobble": 80.0, "bloom_iron": 3.0,
        "elapsed": 48.0, "labor": 18.0, "action": "build_structure",
        "tech_level": 4,
        "source": "Heat-treatment furnace practice (refractory chamber, controlled heating); scaled to community-workshop furnace, low confidence.",
        "limits": "Prototype workshop scale; atmosphere control, thermocouples and quench tank not separately built.",
    },
    "industrial_oxygen_plant": {
        "process_id": "build_oxygen_plant",
        "name": "Build industrial oxygen plant",
        "purpose": "Build a small cryogenic/PSA air-separation oxygen plant with compressor, cold box/columns and storage vessel.",
        "clay": 20.0, "cobble": 40.0, "bloom_iron": 8.0,
        "elapsed": 48.0, "labor": 18.0, "action": "assemble_parts",
        "tech_level": 4,
        "source": "Air-separation oxygen plant practice (compressor, cold box/PSA vessels, iron piping); scaled to workshop prototype, low confidence.",
        "limits": "Prototype workshop scale; compressor/power drive simplified into wrought-iron mass and charcoal fuel input; gas purity and storage pressure not modeled.",
    },
    "industrial_crusher": {
        "process_id": "build_industrial_crusher",
        "name": "Build industrial crusher",
        "purpose": "Build a small mechanized jaw/roller crusher with stone foundation and wrought-iron jaws for ore and limestone.",
        "clay": 5.0, "cobble": 60.0, "bloom_iron": 6.0,
        "elapsed": 36.0, "labor": 12.0, "action": "assemble_parts",
        "tech_level": 3,
        "source": "Mechanized jaw/roller crusher practice; scaled to workshop prototype, low confidence.",
        "limits": "Prototype workshop scale; power drive and replaceable jaw wear parts not separately modeled.",
    },
    "industrial_blower": {
        "process_id": "build_industrial_blower",
        "name": "Build industrial blower",
        "purpose": "Build a small mechanical bellows/blower with wrought-iron fan and wooden/stone housing for forced air blast.",
        "clay": 5.0, "cobble": 20.0, "bloom_iron": 3.0,
        "elapsed": 24.0, "labor": 10.0, "action": "assemble_parts",
        "tech_level": 3,
        "source": "Mechanical forge/furnace blower practice; scaled to workshop prototype, low confidence.",
        "limits": "Prototype workshop scale; power drive simplified into wrought-iron mass.",
    },
    "industrial_forge_furnace": {
        "process_id": "build_industrial_forge_furnace",
        "name": "Build industrial forge furnace",
        "purpose": "Build a larger masonry forge furnace with wrought-iron hearth fittings for sustained forging heats.",
        "clay": 40.0, "cobble": 60.0, "bloom_iron": 3.0,
        "elapsed": 36.0, "labor": 14.0, "action": "build_structure",
        "tech_level": 3,
        "source": "Blacksmith forge furnace practice (masonry hearth, iron fittings); scaled to workshop prototype, low confidence.",
        "limits": "Prototype workshop scale; forced-air blower and fuel handling not coupled to furnace mass.",
    },
    "power_hammer": {
        "process_id": "build_power_hammer",
        "name": "Build power hammer",
        "purpose": "Build a small trip/power hammer with wrought-iron head, frame and stone anvil base.",
        "clay": 2.0, "cobble": 20.0, "bloom_iron": 4.0,
        "elapsed": 36.0, "labor": 14.0, "action": "assemble_parts",
        "tech_level": 3,
        "source": "Mechanical power-hammer practice (iron head, frame, anvil); scaled to workshop prototype, low confidence.",
        "limits": "Prototype workshop scale; drive linkage/water wheel or engine not separately modeled.",
    },
    "rivet_hammer": {
        "process_id": "build_rivet_hammer",
        "name": "Build steel riveting hammer",
        "purpose": "Forge and fit a dedicated steel riveting/peening hammer with cobble-backed anvil block.",
        "clay": 1.0, "cobble": 3.0, "bloom_iron": 0.5,
        "elapsed": 6.0, "labor": 2.0, "action": "assemble_parts",
        "tech_level": 2,
        "source": "Blacksmith hand-tool practice (hammer head + anvil block); material estimate scaled, low confidence.",
        "limits": "Small hand tool; wear not tracked individually in Stage 24.",
    },
    "wood_lathe": {
        "process_id": "build_wood_lathe",
        "name": "Build wood lathe",
        "purpose": "Build a spring-pole/treadle wood lathe with wrought-iron centers and stone-weighted base.",
        "clay": 2.0, "cobble": 30.0, "bloom_iron": 3.0,
        "elapsed": 36.0, "labor": 14.0, "action": "assemble_parts",
        "tech_level": 3,
        "source": "Traditional spring-pole/treadle wood lathe practice; scaled to workshop prototype, low confidence.",
        "limits": "Prototype workshop scale; drive power and tool rest details simplified.",
    },
    "oil_press": {
        "process_id": "build_oil_press",
        "name": "Build oil press",
        "purpose": "Build a wedge/screw oil press with wrought-iron screw and stone press bed for linseed oil.",
        "clay": 2.0, "cobble": 20.0, "bloom_iron": 2.0,
        "elapsed": 24.0, "labor": 10.0, "action": "assemble_parts",
        "tech_level": 2,
        "source": "Traditional wedge/screw oil-press practice; scaled to workshop prototype, low confidence.",
        "limits": "Prototype workshop scale; throughput/yield remain those of the existing press_extract process.",
    },
}

for _resource, _spec in INDUSTRIAL_EQUIPMENT_SPECS.items():
    _source_base = _spec["source"]
    PARAMETERS[f"production.{_resource}_clay_kg"] = _p(
        f"production.{_resource}_clay_kg", float(_spec["clay"]), "kg",
        f"{_source_base} Clay/masonry mass for one {_resource}.",
        f"Clay construction input for {_resource}.", "production",
    )
    PARAMETERS[f"production.{_resource}_cobble_kg"] = _p(
        f"production.{_resource}_cobble_kg", float(_spec["cobble"]), "kg",
        f"{_source_base} Stone/cobble mass for one {_resource}.",
        f"Cobble construction input for {_resource}.", "production",
    )
    PARAMETERS[f"production.{_resource}_bloom_iron_kg"] = _p(
        f"production.{_resource}_bloom_iron_kg", float(_spec["bloom_iron"]), "kg",
        f"{_source_base} Wrought/bloom-iron mass for frames, fittings or working parts of one {_resource}.",
        f"Bloom-iron construction input for {_resource}.", "production",
    )
    PARAMETERS[f"production.{_resource}_build_elapsed_hours"] = _p(
        f"production.{_resource}_build_elapsed_hours", float(_spec["elapsed"]), "h",
        f"{_source_base} Build/assembly/curing elapsed time for one {_resource}.",
        f"Elapsed time to build {_resource}.", "production",
    )
    PARAMETERS[f"production.{_resource}_build_labor_hours"] = _p(
        f"production.{_resource}_build_labor_hours", float(_spec["labor"]), "h",
        f"{_source_base} Direct labour to build/assemble one {_resource}.",
        f"Labour time to build {_resource}.", "production",
    )


# Stage 25: per-unit reliability, wear classes and overhaul recipes for tracked
# equipment (masonry installations, mechanical machinery and dedicated hand
# tools). All values are explicit low-confidence simulation-scale engineering
# estimates, not measured failure curves.
EQUIPMENT_WEAR_CLASSES: dict[str, dict] = {
    "masonry_installation": {
        "points_per_use": 2.0,
        "source": (
            "Masonry/refractory installation wear estimate: about 40 production "
            "heats/uses between major relines on a small batch furnace "
            "(2 condition points per use on the 0-100 index). Low-confidence "
            "maintenance-engineering estimate, not a measured failure curve."
        ),
    },
    "mechanical_machinery": {
        "points_per_use": 1.5,
        "source": (
            "Mechanical machinery wear estimate: bearing, jaw, roll and drive "
            "overhaul roughly every 50-60 batch uses for workshop-scale "
            "equipment (1.5 condition points per use). Low-confidence estimate, "
            "not a measured failure curve."
        ),
    },
    "hand_tool": {
        "points_per_use": 4.0,
        "source": (
            "Dedicated steel hand-tool wear estimate: edge, die or haft "
            "refurbishment after roughly 20 heavy uses (4 condition points per "
            "use). Low-confidence simulation-scale estimate."
        ),
    },
    "stone_tool": {
        "points_per_use": 3.0,
        "source": (
            "Hafted stone-axe wear estimate: edge resharpening, re-flaking and "
            "haft re-binding after roughly 25-30 heavy uses (3 condition points "
            "per use on the 0-100 index). Low-confidence experimental-"
            "archaeology estimate, not a measured use-life curve."
        ),
    },
    "wooden_vehicle": {
        "points_per_use": 2.0,
        "source": (
            "Wooden hand-cart wear estimate: wheel/axle pin, strap and bed "
            "overhaul after roughly 40 loaded trips (2 condition points per "
            "trip). Low-confidence workshop estimate, not a measured fatigue "
            "curve."
        ),
    },
    "cobble_hammer": {
        "points_per_use": 2.5,
        "source": (
            "Natural river-cobble hammer/stone-tool wear estimate: edge "
            "crushing, re-pecking and re-grinding after roughly 30 heavy "
            "knapping/crushing uses (2.5 condition points per use on the 0-100 "
            "index). Low-confidence experimental-archaeology estimate, not a "
            "measured use-life curve."
        ),
    },
    "stone_anvil": {
        "points_per_use": 1.0,
        "source": (
            "Natural cobble anvil/press-stone wear estimate: surface pitting "
            "and re-dressing after roughly 80 uses (1.0 condition point per "
            "use). Low-confidence experimental-archaeology estimate, not a "
            "measured use-life curve."
        ),
    },
    "pack_animal": {
        "points_per_use": 3.0,
        "source": (
            "Pack animal (donkey-sized) working-condition wear estimate: "
            "loaded trip fatigue, saddle/hoof strain and recovery need about "
            "27 loaded trips from condition 100 to the critical threshold 20 "
            "(3 condition points per trip). Low-confidence simulation-scale "
            "husbandry estimate, not a veterinary fatigue curve."
        ),
    },
}

EQUIPMENT_WEAR_SPECS: dict[str, str] = {
    "forge_hearth": "masonry_installation",
    "bloomery_furnace": "masonry_installation",
    "industrial_coke_oven": "masonry_installation",
    "industrial_lime_kiln": "masonry_installation",
    "blast_furnace": "masonry_installation",
    "bof_converter": "masonry_installation",
    "heat_treatment_furnace": "masonry_installation",
    "industrial_forge_furnace": "masonry_installation",
    "caster_rolling_mill": "mechanical_machinery",
    "press_shear": "mechanical_machinery",
    "industrial_oxygen_plant": "mechanical_machinery",
    "industrial_crusher": "mechanical_machinery",
    "industrial_blower": "mechanical_machinery",
    "power_hammer": "mechanical_machinery",
    "wood_lathe": "mechanical_machinery",
    "oil_press": "mechanical_machinery",
    "rivet_hammer": "hand_tool",
    "steel_saw": "hand_tool",
    "stone_axe": "stone_tool",
    "hand_cart": "wooden_vehicle",
    "cobble_hammer": "cobble_hammer",
    "stone_anvil": "stone_anvil",
    "pack_animal": "pack_animal",
}

for _resource, _wear_class in EQUIPMENT_WEAR_SPECS.items():
    _wc = EQUIPMENT_WEAR_CLASSES[_wear_class]
    PARAMETERS[f"production.{_resource}_wear_points_per_use"] = _p(
        f"production.{_resource}_wear_points_per_use",
        float(_wc["points_per_use"]), "condition points/use",
        f"{_wc['source']} Wear class: {_wear_class}. Applied to one unit of {_resource} per production use.",
        f"Condition lost by one {_resource} unit each production use.",
        "production",
    )


# Overhaul recipes for workshop-scale industrial machines and the dedicated steel
# saw. Spare-part masses are estimated as roughly a quarter of the masonry/stone
# build mass and 20-30% of the metal working parts; repair times are a fraction
# of build time (low-confidence maintenance estimates, not manufacturer data).
INDUSTRIAL_REPAIR_SPECS: dict[str, dict] = {
    "industrial_coke_oven": {
        "parts": {"clay": 30.0, "cobble": 20.0, "bloom_iron": 1.5},
        "elapsed": 36.0, "labor": 12.0,
        "action": "Rebuild coke-oven door seals, patch refractory masonry and refit iron frame",
        "method": "masonry_relining_and_door_refit",
    },
    "industrial_lime_kiln": {
        "parts": {"clay": 20.0, "cobble": 25.0, "bloom_iron": 0.6},
        "elapsed": 24.0, "labor": 8.0,
        "action": "Re-line lime-kiln shaft, replace cracked stones and reset iron grate",
        "method": "masonry_relining_and_grate_refit",
    },
    "blast_furnace": {
        "parts": {"clay": 50.0, "cobble": 75.0, "bloom_iron": 3.0},
        "elapsed": 72.0, "labor": 24.0,
        "action": "Re-line blast-furnace shaft, replace cracked refractory and refit iron shell",
        "method": "refractory_relining_and_shell_refit",
    },
    "bof_converter": {
        "parts": {"clay": 10.0, "cobble": 12.0, "bloom_iron": 3.5},
        "elapsed": 36.0, "labor": 14.0,
        "action": "Re-line BOF vessel, refit lance and service trunnion frame",
        "method": "vessel_relining_and_lance_service",
    },
    "caster_rolling_mill": {
        "parts": {"clay": 8.0, "cobble": 25.0, "bloom_iron": 4.0},
        "elapsed": 48.0, "labor": 18.0,
        "action": "Refit rolls, bearings and guide frames on caster/rolling mill",
        "method": "roll_and_bearing_overhaul",
    },
    "press_shear": {
        "parts": {"clay": 1.5, "cobble": 10.0, "bloom_iron": 1.8},
        "elapsed": 24.0, "labor": 8.0,
        "action": "Resurface shear blades, refurbish press die and tighten frame",
        "method": "blade_and_die_refurbishment",
    },
    "heat_treatment_furnace": {
        "parts": {"clay": 12.0, "cobble": 20.0, "bloom_iron": 0.9},
        "elapsed": 24.0, "labor": 8.0,
        "action": "Replace heat-treatment furnace lining and refit iron door",
        "method": "furnace_relining_and_door_refit",
    },
    "industrial_oxygen_plant": {
        "parts": {"clay": 5.0, "cobble": 10.0, "bloom_iron": 2.5},
        "elapsed": 24.0, "labor": 10.0,
        "action": "Service compressor seals, pressure vessels and gas piping of oxygen plant",
        "method": "compressor_and_pressure_vessel_service",
    },
    "industrial_crusher": {
        "parts": {"clay": 1.2, "cobble": 15.0, "bloom_iron": 1.8},
        "elapsed": 18.0, "labor": 6.0,
        "action": "Replace crusher jaw/roller wear faces and rebuild stone foundation",
        "method": "jaw_and_roller_replacement",
    },
    "industrial_blower": {
        "parts": {"clay": 1.0, "cobble": 5.0, "bloom_iron": 0.9},
        "elapsed": 12.0, "labor": 4.0,
        "action": "Refit blower fan, shaft and housing seals",
        "method": "fan_and_shaft_overhaul",
    },
    "industrial_forge_furnace": {
        "parts": {"clay": 10.0, "cobble": 15.0, "bloom_iron": 0.9},
        "elapsed": 18.0, "labor": 6.0,
        "action": "Re-line forge-furnace hearth and refit iron tuyere/hearth fittings",
        "method": "forge_relining_and_fittings_refit",
    },
    "power_hammer": {
        "parts": {"clay": 0.5, "cobble": 5.0, "bloom_iron": 1.2},
        "elapsed": 18.0, "labor": 6.0,
        "action": "Refit power-hammer ram, guides and anvil foundation",
        "method": "ram_and_guide_overhaul",
    },
    "rivet_hammer": {
        "parts": {"clay": 0.2, "cobble": 1.0, "bloom_iron": 0.15},
        "elapsed": 4.0, "labor": 1.5,
        "action": "Dress hammer face, re-seat head and replace worn anvil block",
        "method": "hammer_dressing_and_handle_refit",
    },
    "wood_lathe": {
        "parts": {"clay": 0.5, "cobble": 8.0, "bloom_iron": 0.9},
        "elapsed": 12.0, "labor": 4.0,
        "action": "Refit lathe centres, bearing blocks and weighted base",
        "method": "lathe_centre_and_bearing_refit",
    },
    "oil_press": {
        "parts": {"clay": 0.5, "cobble": 5.0, "bloom_iron": 0.6},
        "elapsed": 8.0, "labor": 3.0,
        "action": "Refit oil-press screw, wedge and press-bed stones",
        "method": "press_screw_and_bed_refurbishment",
    },
    "steel_saw": {
        "parts": {"steel_sheet": 0.12},
        "elapsed": 2.0, "labor": 1.0,
        "action": "Re-tooth, set and re-handle the workshop steel saw",
        "method": "saw_retooth_and_set",
    },
}

for _resource, _spec in INDUSTRIAL_REPAIR_SPECS.items():
    for _part, _amount in _spec["parts"].items():
        PARAMETERS[f"production.repair_{_resource}_{_part}_kg"] = _p(
            f"production.repair_{_resource}_{_part}_kg", float(_amount), "kg",
            f"Low-confidence simulation-scale overhaul estimate for {_resource}: "
            f"{_part} spare/relining mass consumed per repair ({_spec['action'].lower()}).",
            f"{_part} spare part consumed by {_resource} repair.", "production",
        )
    PARAMETERS[f"production.repair_{_resource}_elapsed_hours"] = _p(
        f"production.repair_{_resource}_elapsed_hours", float(_spec["elapsed"]), "h",
        f"Low-confidence simulation-scale elapsed time estimate for overhaul of "
        f"{_resource} ({_spec['method']}).",
        f"Elapsed time of {_resource} repair.", "production",
    )
    PARAMETERS[f"production.repair_{_resource}_labor_hours"] = _p(
        f"production.repair_{_resource}_labor_hours", float(_spec["labor"]), "h",
        f"Low-confidence simulation-scale direct labour estimate for overhaul of "
        f"{_resource} ({_spec['method']}).",
        f"Labour time of {_resource} repair.", "production",
    )

# Stage 28: wear/repair for natural hafted stone tools and built wooden hand
# carts. All values are explicitly low-confidence simulation-scale estimates.
for _key, _val, _unit, _source, _desc in (
    (
        "production.repair_stone_axe_cobble_kg", 0.5, "kg",
        "Grinding/pressure-flaking stone for refurbishing one hafted stone-axe "
        "edge; low-confidence experimental-archaeology estimate.",
        "Abrasive cobble consumed by stone-axe repair.",
    ),
    (
        "production.repair_stone_axe_cordage_m", 0.25, "m",
        "Fresh plant-fibre cordage to re-bind one stone-axe haft; low-confidence "
        "experimental-archaeology estimate.",
        "Cordage consumed by stone-axe repair.",
    ),
    (
        "production.repair_stone_axe_elapsed_hours", 1.5, "h",
        "Resharpening/re-flaking, re-binding and drying one stone-axe haft; "
        "low-confidence simulation-scale estimate.",
        "Elapsed time for stone-axe repair.",
    ),
    (
        "production.repair_stone_axe_labor_hours", 0.75, "h",
        "Direct labour to refurbish one hafted stone axe; low-confidence estimate.",
        "Labour time for stone-axe repair.",
    ),
    (
        "production.repair_hand_cart_timber_m3", 0.005, "m3",
        "Replacement wheel spokes/bed boards (~3.25 kg at 650 kg/m3) for a wooden "
        "hand cart; low-confidence workshop estimate.",
        "Timber input consumed by hand-cart repair.",
    ),
    (
        "production.repair_hand_cart_bloom_iron_kg", 0.35, "kg",
        "Replacement wrought-iron axle pins and straps for one hand cart; "
        "low-confidence workshop estimate.",
        "Bloom iron input consumed by hand-cart repair.",
    ),
    (
        "production.repair_hand_cart_elapsed_hours", 4.0, "h",
        "Dismantling, fitting new spokes/straps, re-pinning and testing one hand "
        "cart; low-confidence workshop estimate.",
        "Elapsed time for hand-cart repair.",
    ),
    (
        "production.repair_hand_cart_labor_hours", 2.0, "h",
        "Direct labour to overhaul one wooden hand cart; low-confidence estimate.",
        "Labour time for hand-cart repair.",
    ),
):
    PARAMETERS[_key] = _p(_key, _val, _unit, _source, _desc, "production")


# Stage 26: logistics carrying capacity, hand cart vehicle and in-transit/warehouse
# custody. Values are explicitly low-confidence simulation-scale estimates.
PARAMETERS["logistics.porter_carry_capacity_kg"] = _p(
    "logistics.porter_carry_capacity_kg", 25.0, "kg",
    "Manual carrying over rough terrain: ergonomics/ILO-style guidance limits "
    "repeated adult load carrying to about 20-25 kg; 25 kg payload is used as "
    "the per-trip porter capacity (low-confidence simulation-scale estimate).",
    "Maximum cargo mass one porter carries per logistics trip.", "logistics",
)
PARAMETERS["logistics.hand_cart_capacity_kg"] = _p(
    "logistics.hand_cart_capacity_kg", 100.0, "kg",
    "Two-wheeled wooden hand cart on unpaved terrain: workshop-scale payload "
    "about 100 kg, low-confidence engineering estimate (not a vehicle "
    "certification).",
    "Maximum cargo mass carried per trip with a built hand cart.", "logistics",
)
PARAMETERS["logistics.default_unit_mass_kg"] = _p(
    "logistics.default_unit_mass_kg", 1.0, "kg/unit",
    "Fallback mass per unit only when a registry flow has no mass_kg and the "
    "unit is not kg/liter; low-confidence default, flagged in task parameters.",
    "Fallback mass for unknown non-mass units in cargo capacity calculations.",
    "logistics",
)
PARAMETERS["production.hand_cart_timber_m3"] = _p(
    "production.hand_cart_timber_m3", 0.02, "m3",
    "Wooden hand-cart frame, bed and wheels: ~0.02 m3 of hardwood ~13 kg at "
    "650 kg/m3; workshop-scale low-confidence estimate.",
    "Timber volume input for one hand cart.", "production",
)
PARAMETERS["production.hand_cart_bloom_iron_kg"] = _p(
    "production.hand_cart_bloom_iron_kg", 1.5, "kg",
    "Wrought-iron axle, pins and tyre straps for one wooden hand cart; "
    "low-confidence workshop-scale estimate.",
    "Bloom iron input for one hand cart.", "production",
)
PARAMETERS["production.hand_cart_build_elapsed_hours"] = _p(
    "production.hand_cart_build_elapsed_hours", 8.0, "h",
    "Cutting, joining, wheel making and iron fitting for one hand cart; "
    "low-confidence workshop-scale estimate.",
    "Elapsed time to build one hand cart.", "production",
)
PARAMETERS["production.hand_cart_build_labor_hours"] = _p(
    "production.hand_cart_build_labor_hours", 4.0, "h",
    "Direct labour to build and fit one hand cart; low-confidence estimate.",
    "Labour time to build one hand cart.", "production",
)


# Stage 32: emergent professions, cultural transmission and in-world knowledge.
PARAMETERS["culture.profession_min_practice_hours"] = _p(
    "culture.profession_min_practice_hours", 8.0, "h",
    "Emergent-role threshold: a person needs roughly one working day of "
    "accumulated practice in one activity (8 h) before that activity is "
    "recognized as their profession; simulation-scale policy, low confidence.",
    "Minimum practice hours in the leading activity before a profession appears.",
    "culture",
)
PARAMETERS["culture.profession_skill_min"] = _p(
    "culture.profession_skill_min", 0.25, "fraction",
    "Minimum matched skill level (0..1) required for skill-gated professions; "
    "low-confidence simulation threshold.",
    "Skill floor for recognizing a profession from practice.",
    "culture",
)
PARAMETERS["culture.innovation_practice_hours"] = _p(
    "culture.innovation_practice_hours", 12.0, "h",
    "Practice accumulation that turns repeated action into a shared custom or "
    "craft tradition (one and a half working days); simulation-scale policy, "
    "low confidence.",
    "Practice threshold for a practice-derived cultural trait.",
    "culture",
)
PARAMETERS["culture.social_learning_rate_per_hour"] = _p(
    "culture.social_learning_rate_per_hour", 0.25, "strength/h",
    "During social time, a listener gains up to 0.25 trait-strength points per "
    "social hour from a co-present carrier; encoding rate for social "
    "transmission, low confidence (not an empirical measurement).",
    "Rate at which social time transmits cultural traits between people.",
    "culture",
)
PARAMETERS["culture.social_learning_min_minutes"] = _p(
    "culture.social_learning_min_minutes", 30.0, "min",
    "Minimum co-present social time before teaching/learning is evaluated; "
    "simulation-scale threshold, low confidence.",
    "Social minutes needed for social learning.",
    "culture",
)
PARAMETERS["culture.trait_inherit_probability"] = _p(
    "culture.trait_inherit_probability", 0.75, "fraction",
    "Children inherit a parent's cultural trait with 75% probability as a "
    "model of vertical cultural transmission (low-confidence simulation "
    "encoding; not a measured heritability).",
    "Probability that a newborn inherits a parent's trait.",
    "culture",
)

PARAMETERS["information.rumor_confidence_decay"] = _p(
    "information.rumor_confidence_decay", 0.65, "fraction/hop",
    "Each retelling multiplies reported confidence by 0.65 (testimony decay "
    "with hearsay hops); communication-model encoding, low confidence.",
    "Confidence multiplier per rumor relay hop.",
    "information",
)
PARAMETERS["information.min_rumor_confidence"] = _p(
    "information.min_rumor_confidence", 0.15, "confidence",
    "Rumors whose transmitted confidence would fall below 0.15 are not "
    "recorded as new hearsay; low-confidence encoding.",
    "Minimum confidence for recording a relayed rumor.",
    "information",
)
PARAMETERS["information.library_timber_m3"] = _p(
    "information.library_timber_m3", 0.003, "m3",
    "Timber for shelves/tablets/rack to found one small community archive: "
    "0.003 m3 ~= 2 kg hardwood at the registered wood density (650 kg/m3); "
    "low-confidence workshop-scale estimate.",
    "Timber volume consumed from community stock to found a library.",
    "information",
)
PARAMETERS["information.library_plant_fiber_kg"] = _p(
    "information.library_plant_fiber_kg", 1.0, "kg",
    "Plant fibre for lashings/bindings/cordage on archive shelves and "
    "tablets for one community archive; low-confidence workshop-scale estimate.",
    "Plant fibre consumed from community stock to found a library.",
    "information",
)
PARAMETERS["information.research_hours"] = _p(
    "information.research_hours", 2.0, "h",
    "Time a researcher spends comparing observations, testimony and archived "
    "records to compile a synthesis; low-confidence simulation-scale estimate.",
    "Labour time recorded for an in-world research synthesis.",
    "information",
)
PARAMETERS["information.observation_interval_minutes"] = _p(
    "information.observation_interval_minutes", 1440.0, "min",
    "Automatic community surveys of real regional stocks are recorded at most "
    "once per simulated day per controller/region; simulation policy.",
    "Minimum simulated minutes between automatic community observations.",
    "information",
)

# Stage 34: natural cobble tool refurbishment, load/terrain wear and
# reliability calibration diagnostics.
PARAMETERS["production.repair_cobble_hammer_cobble_kg"] = _p(
    "production.repair_cobble_hammer_cobble_kg", 0.75, "kg",
    "Fresh river cobble mass for re-pecking/grinding a worn natural cobble "
    "hammer face; low-confidence experimental-archaeology estimate.",
    "Cobble consumed to refurbish one natural cobble hammer unit.",
    "production",
)
PARAMETERS["production.repair_cobble_hammer_elapsed_hours"] = _p(
    "production.repair_cobble_hammer_elapsed_hours", 1.0, "h",
    "Selecting, pecking and grinding a usable cobble hammer face; "
    "low-confidence experimental-archaeology estimate.",
    "Elapsed time to refurbish one cobble hammer.",
    "production",
)
PARAMETERS["production.repair_cobble_hammer_labor_hours"] = _p(
    "production.repair_cobble_hammer_labor_hours", 0.5, "h",
    "Direct labour to re-peck and grind one cobble hammer; low-confidence "
    "estimate.",
    "Labour time to refurbish one cobble hammer.",
    "production",
)
PARAMETERS["production.repair_stone_anvil_cobble_kg"] = _p(
    "production.repair_stone_anvil_cobble_kg", 2.0, "kg",
    "Fresh cobble mass for re-dressing a pitted natural anvil/press block; "
    "low-confidence experimental-archaeology estimate.",
    "Cobble consumed to re-dress one natural stone anvil.",
    "production",
)
PARAMETERS["production.repair_stone_anvil_elapsed_hours"] = _p(
    "production.repair_stone_anvil_elapsed_hours", 2.0, "h",
    "Cleaning, levelling and re-dressing a natural cobble anvil block; "
    "low-confidence experimental-archaeology estimate.",
    "Elapsed time to re-dress one stone anvil.",
    "production",
)
PARAMETERS["production.repair_stone_anvil_labor_hours"] = _p(
    "production.repair_stone_anvil_labor_hours", 1.0, "h",
    "Direct labour to re-dress one natural stone anvil; low-confidence "
    "estimate.",
    "Labour time to re-dress one stone anvil.",
    "production",
)

# Terrain multipliers are a low-confidence surface/land-cover proxy for
# loaded-cart rolling resistance and route cost. They are not measured
# rolling-resistance coefficients; biome keywords come from seeded real places.
_TERRAIN_PARAMS = (
    ("grassland", 1.0, "Savanna/grassland/riverine plains: nominal rolling "
                       "surface (1.0x)."),
    ("riverine", 1.0, "Alluvial plains, river valleys and lake margins: "
                      "nominal rolling surface (1.0x)."),
    ("arid", 1.15, "Desert/semi-arid scrubland: loose sand/gravel increases "
                   "loaded-wheel effort (1.15x)."),
    ("wetland", 1.2, "Delta/mangrove/wetland: soft ground raises rolling "
                     "resistance (1.20x)."),
    ("boreal", 1.25, "Taiga/wetland mosaics: rough rooty ground/soft patches "
                     "(1.25x)."),
    ("plateau", 1.3, "Highveld/plateau: undulating rocky ground (1.30x)."),
    ("forest", 1.3, "Tropical rainforest: roots, mud and dense cover "
                    "(1.30x)."),
    ("highland", 1.45, "Mountain/highland terrain: steep, rocky slopes "
                       "(1.45x)."),
)
for _name, _value, _note in _TERRAIN_PARAMS:
    PARAMETERS[f"logistics.terrain_factor_{_name}"] = _p(
        f"logistics.terrain_factor_{_name}", _value, "multiplier",
        "Low-confidence land-cover/terrain proxy for loaded cart wear and "
        f"route cost ({_note}) Inspired by Tobler hiking-function surface/"
        "slope effects, but without a DEM this is a biome-class multiplier, "
        "not a measured friction coefficient.",
        f"Terrain roughness multiplier for {_name} route segments.",
        "logistics",
    )

PARAMETERS["equipment.cart_empty_wear_fraction"] = _p(
    "equipment.cart_empty_wear_fraction", 0.45, "fraction",
    "Even an empty hand cart wears its wheels/axle; 45% of full-load wear is "
    "assigned at zero load, rising linearly to 100% at rated capacity "
    "(low-confidence Palmgren-Miner style load-damage encoding).",
    "Fraction of nominal cart wear occurring at zero payload.",
    "equipment",
)
PARAMETERS["equipment.calibration_min_uses"] = _p(
    "equipment.calibration_min_uses", 20.0, "uses",
    "Minimum observed equipment uses needed before an empirical/reference "
    "reliability calibration ratio is reported as meaningful; simulation-scale "
    "diagnostic threshold, low confidence.",
    "Minimum uses for reliability calibration diagnostics.",
    "equipment",
)
PARAMETERS["equipment.calibration_min_failures"] = _p(
    "equipment.calibration_min_failures", 3.0, "failures",
    "Minimum observed failures before an empirical failure-rate comparison is "
    "reported as meaningful; simulation-scale diagnostic threshold, low "
    "confidence.",
    "Minimum failures for empirical failure-rate diagnostics.",
    "equipment",
)
PARAMETERS["equipment.calibration_tolerance_fraction"] = _p(
    "equipment.calibration_tolerance_fraction", 0.25, "fraction",
    "Observed normalized wear within +/-25% of the registered reference wear "
    "per use is treated as consistent in the calibration diagnostic; "
    "low-confidence tolerance.",
    "Relative tolerance for reliability calibration consistency.",
    "equipment",
)

# Stage 35: pack animals, ledgered transport wages, warehouse fees/ownership.
PARAMETERS["logistics.pack_animal_capacity_kg"] = _p(
    "logistics.pack_animal_capacity_kg", 60.0, "kg",
    "Donkey/mule pack load in traditional caravan practice is roughly 50-80 kg "
    "(FAO/Rural Transport literature; adult African wild ass/donkey mass "
    "150-250 kg); 60 kg used as low-confidence simulation-scale payload.",
    "Maximum cargo mass carried per trip by one pack animal.",
    "logistics",
)
PARAMETERS["logistics.pack_animal_feed_kg_per_trip"] = _p(
    "logistics.pack_animal_feed_kg_per_trip", 1.5, "kg grain/trip",
    "Concentrated grain ration supplement per loaded pack-animal trip in "
    "addition to grazing; simulation-scale low-confidence feeding estimate "
    "(FAO animal feeding practice; not a full long-distance ration).",
    "Grain consumed from community stock per pack-animal trip.",
    "logistics",
)
PARAMETERS["logistics.pack_animal_empty_wear_fraction"] = _p(
    "logistics.pack_animal_empty_wear_fraction", 0.6, "fraction",
    "An animal still tires and wears saddle/hooves even lightly loaded; 60% of "
    "full-load condition wear is assigned at zero payload, rising linearly to "
    "100% at rated capacity (low-confidence load-damage encoding).",
    "Fraction of nominal pack-animal wear at zero payload.",
    "logistics",
)
PARAMETERS["production.pack_animal_wild_game_kg"] = _p(
    "production.pack_animal_wild_game_kg", 160.0, "kg",
    "Standing mass of a captured savanna game animal (wild ass/young equine "
    "stock) represented as wild_game deposit biomass; adult African wild ass "
    "~150-250 kg (Nowak, Walker's Mammals), 160 kg low-confidence estimate.",
    "Game-pasture biomass captured for one pack animal.",
    "production",
)
PARAMETERS["production.pack_animal_grain_kg"] = _p(
    "production.pack_animal_grain_kg", 8.0, "kg",
    "Grain feed to settle/habituate a newly captured pack animal during "
    "taming; low-confidence simulation-scale estimate.",
    "Grain feed input for taming one pack animal.",
    "production",
)
PARAMETERS["production.pack_animal_plant_fiber_kg"] = _p(
    "production.pack_animal_plant_fiber_kg", 2.0, "kg",
    "Plant fibre for tether ropes, halter and padding during capture/taming; "
    "low-confidence estimate.",
    "Plant fibre input for taming one pack animal.",
    "production",
)
PARAMETERS["production.pack_animal_mass_kg"] = _p(
    "production.pack_animal_mass_kg", 170.0, "kg",
    "Mass balance closure of captured game biomass + feed + fibre (160+8+2 kg) "
    "for one tamed pack animal; simulation-scale estimate.",
    "Live mass of one pack animal asset.",
    "production",
)
PARAMETERS["production.pack_animal_tame_elapsed_hours"] = _p(
    "production.pack_animal_tame_elapsed_hours", 72.0, "h",
    "Capture, tethering, feeding and habituation over about three days; "
    "low-confidence simulation-scale estimate.",
    "Elapsed time to tame and provision one pack animal.",
    "production",
)
PARAMETERS["production.pack_animal_tame_labor_hours"] = _p(
    "production.pack_animal_tame_labor_hours", 24.0, "h",
    "Direct human labour for capture, tethering, feeding and habituation; "
    "low-confidence simulation-scale estimate.",
    "Labour time to tame and provision one pack animal.",
    "production",
)
PARAMETERS["production.repair_pack_animal_grain_kg"] = _p(
    "production.repair_pack_animal_grain_kg", 2.5, "kg",
    "Grain feed during rest and recovery of a worn pack animal; low-confidence "
    "husbandry estimate.",
    "Grain consumed to restore one pack animal to full working condition.",
    "production",
)
PARAMETERS["production.repair_pack_animal_elapsed_hours"] = _p(
    "production.repair_pack_animal_elapsed_hours", 12.0, "h",
    "Rest, feed and hoof/saddle care over half a day to recover working "
    "condition; low-confidence husbandry estimate.",
    "Elapsed rest/recovery time for one pack animal.",
    "production",
)
PARAMETERS["production.repair_pack_animal_labor_hours"] = _p(
    "production.repair_pack_animal_labor_hours", 1.0, "h",
    "Direct human labour to feed, inspect and tend one resting pack animal; "
    "low-confidence estimate.",
    "Labour time to tend one recovering pack animal.",
    "production",
)

PARAMETERS["logistics.porter_wage_kg_food_per_labor_day"] = _p(
    "logistics.porter_wage_kg_food_per_labor_day", 0.05, "kg food/labor-day",
    "Ledger compensation rate for a porter/teamster: 0.05 kg mixed food per "
    "walking labour-day (about 75 kcal/day as a simulation-scale token wage; "
    "explicitly low-confidence because community food stocks are small at "
    "world start; not a historical wage reconstruction).",
    "Food transferred to the porter per walking labour-day.",
    "logistics",
)
PARAMETERS["logistics.porter_min_wage_kg_food_per_trip"] = _p(
    "logistics.porter_min_wage_kg_food_per_trip", 0.01, "kg food/trip",
    "Minimum token food wage per completed transport trip so even short "
    "journeys have a nonzero ledger payment; low-confidence simulation policy.",
    "Minimum food wage per completed transport operation.",
    "logistics",
)
PARAMETERS["logistics.teamster_wage_multiplier"] = _p(
    "logistics.teamster_wage_multiplier", 1.25, "multiplier",
    "Teamsters handling a hand cart or pack animal receive 1.25x the basic "
    "porter token wage to reflect additional handling/care; low-confidence "
    "policy weight.",
    "Wage multiplier for hand-cart and pack-animal trips.",
    "logistics",
)
PARAMETERS["logistics.warehouse_storage_fee_kg_per_kg_day"] = _p(
    "logistics.warehouse_storage_fee_kg_per_kg_day", 0.001,
    "kg food per kg-day",
    "Default warehouse storage fee of 0.001 kg mixed food per kg of cargo per "
    "day (simulation-scale token fee; low confidence, not a market rent "
    "estimate).",
    "Default storage fee rate per kg-day of warehouse cargo.",
    "logistics",
)
PARAMETERS["logistics.warehouse_handling_fee_kg_per_kg"] = _p(
    "logistics.warehouse_handling_fee_kg_per_kg", 0.002, "kg food/kg",
    "Default warehouse intake/handling fee of 0.002 kg mixed food per kg of "
    "cargo transferred into the warehouse; low-confidence simulation policy.",
    "Default handling fee per kg transferred into a warehouse.",
    "logistics",
)
PARAMETERS["logistics.warehouse_storage_included_days"] = _p(
    "logistics.warehouse_storage_included_days", 7.0, "days",
    "Storage fee charged on intake covers the first 7 days; longer staging "
    "accrues an extra overstay fee at dispatch; low-confidence policy.",
    "Days of storage prepaid at warehouse intake.",
    "logistics",
)
PARAMETERS["logistics.warehouse_insurance_fee_kg_per_kg"] = _p(
    "logistics.warehouse_insurance_fee_kg_per_kg", 0.0, "kg food/kg",
    "Default cargo-insurance premium per kg stored. 0 by default: insurance is "
    "an opt-in warehouse term, and no actuarial loss data exists, so any "
    "positive premium is a low-confidence policy value, not a measured rate.",
    "Default optional insurance premium per kg of warehouse cargo.",
    "logistics",
)
PARAMETERS["logistics.spoilage_half_life_days_food"] = _p(
    "logistics.spoilage_half_life_days_food", 14.0, "days",
    "Mixed prepared food keeps roughly 1-4 weeks unrefrigerated; a 14-day "
    "half-life is a low-confidence nominal.",
    "Half-life of stored mixed food.",
    "logistics",
)
PARAMETERS["logistics.spoilage_half_life_days_grain"] = _p(
    "logistics.spoilage_half_life_days_grain", 180.0, "days",
    "Dry grain stores for months (FAO post-harvest guidance: 6-12 months at "
    "low moisture); 180-day half-life nominal.",
    "Half-life of stored dry grain.",
    "logistics",
)
PARAMETERS["logistics.spoilage_half_life_days_wild_game"] = _p(
    "logistics.spoilage_half_life_days_wild_game", 3.0, "days",
    "Fresh meat without refrigeration spoils within days (USDA cold-chain "
    "guidance); 3-day half-life nominal.",
    "Half-life of stored fresh meat.",
    "logistics",
)
PARAMETERS["logistics.spoilage_half_life_days_fish"] = _p(
    "logistics.spoilage_half_life_days_fish", 2.0, "days",
    "Fresh fish spoils faster than meat (USDA); 2-day half-life nominal.",
    "Half-life of stored fresh fish.",
    "logistics",
)


def get(key: str):
    """Return a parameter's value (KeyError for unknown keys)."""
    return PARAMETERS[key].value


def describe(key: str) -> dict:
    return PARAMETERS[key].as_dict()


def all_parameters() -> list[dict]:
    return [p.as_dict() for p in PARAMETERS.values()]


def by_group() -> dict[str, list[dict]]:
    groups: dict[str, list[dict]] = {}
    for param in PARAMETERS.values():
        groups.setdefault(param.group or "other", []).append(param.as_dict())
    return groups


def met_kcal_per_hour(activity: str, body_mass_kg: float | None = None) -> float:
    """Total energy cost of an activity in kcal per hour (MET × kg × 1.05)."""
    met = float(PARAMETERS[f"activity.{activity}.met"].value)
    mass = float(body_mass_kg if body_mass_kg is not None else PARAMETERS["human.body_mass_kg"].value)
    return round(met * mass * float(PARAMETERS["human.kcal_per_met_hour_per_kg"].value), 3)


def work_kcal_per_hour(activity: str, body_mass_kg: float | None = None) -> float:
    """Energy above rest (MET - 1) spent working, in kcal per hour."""
    met = float(PARAMETERS[f"activity.{activity}.met"].value)
    mass = float(body_mass_kg if body_mass_kg is not None else PARAMETERS["human.body_mass_kg"].value)
    return round(
        max(0.0, met - 1.0) * mass
        * float(PARAMETERS["human.kcal_per_met_hour_per_kg"].value), 3
    )
