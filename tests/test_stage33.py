"""Stage 33 tests: registry-calibrated personal-goal weights and diagnostics."""
import asyncio
import os

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.routes import world_personal_goal_weights
from app.core.parameters import PARAMETERS, by_group, get as param
from app.models.models import Agent, Base, Human
from app.services.personal_goal_service import (
    REALISM_WEIGHT_KEYS, SURVIVAL_WEIGHT_KEYS, PersonalGoalService,
    calibrate_goal_weights, realism_weights, saturate_evidence,
    survival_weights,
)
from app.services.world_service import WorldService


def run(coro):
    return asyncio.run(coro)


def test_goal_weights_registered_and_calibrated():
    assert len(PARAMETERS) == 507
    goals = by_group()["goals"]
    assert len(goals) == 9
    for row in goals:
        assert row["unit"] and row["source"] and row["description"]
    surv = survival_weights()
    real = realism_weights()
    assert set(surv) == set(SURVIVAL_WEIGHT_KEYS)
    assert set(real) == set(REALISM_WEIGHT_KEYS)
    assert abs(sum(surv.values()) - 1.0) < 1e-9
    assert abs(sum(real.values()) - 1.0) < 1e-9
    # Registered defaults preserve the documented normative weights.
    assert surv == {
        "alive_ratio": 0.35, "health_norm": 0.20, "fed_ratio": 0.20,
        "water_ratio": 0.15, "low_hunger_ratio": 0.10,
    }
    assert real == {
        "program_effects": 0.35, "settled_cooperation": 0.40,
        "verified_production": 0.25,
    }
    for key, param_key in SURVIVAL_WEIGHT_KEYS.items():
        assert float(param(param_key)) == surv[key]
        assert PARAMETERS[param_key].unit == "weight"
    for key, param_key in REALISM_WEIGHT_KEYS.items():
        assert float(param(param_key)) == real[key]
        assert PARAMETERS[param_key].unit == "weight"
    report = calibrate_goal_weights()
    assert report["valid"] is True
    assert report["sums"] == {"survival": 1.0, "realism": 1.0}
    assert report["survival_full_state_score"] == 1.0
    assert report["realism_zero_consequence_score"] == 0.0
    assert report["checks"]["realism_only_grounded_components"] is True
    assert report["checks"]["realism_zero_consequences_scores_zero"] is True
    assert report["half_saturation_items"] == 2.0
    assert report["saturation_curve"]["0"] == 0.0
    assert report["saturation_curve"]["2"] == 0.5
    assert report["saturation_curve"]["4"] == 0.75
    assert report["checks"]["saturation_monotonic"] is True
    assert report["checks"]["half_saturation_two_items"] is True
    # Backwards-compatible module constants equal the registry defaults.
    from app.services.personal_goal_service import (
        REALISM_WEIGHTS, SURVIVAL_WEIGHTS,
    )
    assert SURVIVAL_WEIGHTS == surv and REALISM_WEIGHTS == real


def test_goal_evaluation_reports_registry_weights_and_api(tmp_path):
    async def scenario():
        db = os.path.join(tmp_path, "goals33.db")
        engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        s = Session()
        try:
            s.add(Agent(id=1, name="Controller One", topic="Anthropology",
                        knowledge="k", memory=[]))
            await s.commit()
            await WorldService(s).seed_world()
            humans = list((await s.execute(select(Human).order_by(Human.id))).scalars().all())
            assert humans
            svc = PersonalGoalService(s)
            goals = await svc.evaluate_agent(1, commit=True)
            by_kind = {g["kind"]: g for g in goals}
            survival = by_kind["survival"]
            realism = by_kind["realism"]
            assert survival["progress"] == 1.0
            assert survival["weights"] == survival_weights()
            assert realism["weights"] == realism_weights()
            assert survival["weights_source"] == "parameter_registry"
            assert realism["weights_source"] == "parameter_registry"
            assert survival["evaluation"]["weights"] == survival_weights()
            await svc.set_focus(
                1, "realism", "Calibrate cooperation evidence", commit=True
            )
            focused = {
                g["kind"]: g for g in await svc.evaluate_agent(1, commit=True)
            }
            assert focused["realism"]["progress"] == 0.0
            assert "focus" not in focused["realism"]["components"]
            assert focused["realism"]["counts"] == {
                "programs_with_effects": 0,
                "settled_agreements": 0,
                "verified_production": 0,
            }
            api_report = await world_personal_goal_weights()
            assert api_report["valid"] is True
            assert api_report["parameter_keys"]["survival"] == SURVIVAL_WEIGHT_KEYS
            assert saturate_evidence(2) == 0.5
            from app.main import app
            assert "/api/world/personal-goals/weights" in app.openapi()["paths"]
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())
