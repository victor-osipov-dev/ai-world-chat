"""Stage 32 tests: emergent professions/culture, social learning and
inheritance, in-world observations/rumors/libraries/research, migration 7."""
import asyncio
import os

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.routes import (
    world_culture, world_human_culture, world_information,
    world_information_observe, world_information_rumor,
    world_information_research, world_create_library,
    world_library_records, world_archive_library,
    InformationObserveRequest, InformationRumorRequest,
    InformationResearchRequest, CreateLibraryRequest, ArchiveRecordRequest,
)
from app.core.parameters import PARAMETERS, by_group, get as param
from app.core.migrator import run_migrations
from app.models.models import (
    Account, Agent, Base, EventLog, Human, HumanTrait, InformationRecord,
    LedgerTransaction, Library, LibraryEntry, Region, ResourceDeposit,
)
from app.services.culture_service import CultureService
from app.services.information_service import (
    InformationError, InformationService,
)
from app.services.ledger_service import LedgerService
from app.services.world_service import WorldService


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="stage32.db", agents=1):
    db = os.path.join(tmp_path, name)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    s = Session()
    s.add(Agent(id=1, name="Controller One", topic="Anthropology",
                knowledge="k", memory=[]))
    for idx in range(2, agents + 1):
        s.add(Agent(id=idx, name=f"Controller {idx}", topic="Anthropology",
                    knowledge="k", memory=[]))
    await s.commit()
    await WorldService(s).seed_world()
    humans = list((await s.execute(select(Human).order_by(Human.id))).scalars().all())
    return engine, s, humans


async def _geneva_count(s):
    return int((await s.execute(
        select(func.count(LedgerTransaction.id)).where(
            LedgerTransaction.kind == "genesis"
        )
    )).scalar_one())


async def _transfer_deposit_to_human(s, region_id, resource, amount, human_id):
    ledger = LedgerService(s)
    dep = (await s.execute(
        select(ResourceDeposit).where(
            ResourceDeposit.region_id == region_id,
            ResourceDeposit.resource_type == resource,
        ).order_by(ResourceDeposit.id).limit(1)
    )).scalar_one()
    src = await ledger.find_account("deposit", dep.id, resource)
    dst = await ledger.get_or_create_account(
        "human", human_id, resource, dep.unit
    )
    await ledger.transfer(
        src.id, dst.id, amount, kind="extraction",
        description=f"Stage 32 provisioning: {amount} {dep.unit} {resource}",
        sim_minute=360, meta={"test_provision": resource},
    )
    await s.commit()


def test_stage32_parameters_models_and_migration(tmp_path):
    assert len(PARAMETERS) == 502
    groups = by_group()
    assert len(groups["culture"]) == 6
    assert len(groups["information"]) == 6
    for key in (
        "culture.profession_min_practice_hours",
        "culture.social_learning_rate_per_hour",
        "information.rumor_confidence_decay",
        "information.library_timber_m3",
        "information.research_hours",
    ):
        assert key in PARAMETERS
        assert PARAMETERS[key].source and PARAMETERS[key].description
    assert "human_traits" in Base.metadata.tables
    assert "information_records" in Base.metadata.tables
    assert "libraries" in Base.metadata.tables
    assert "library_entries" in Base.metadata.tables

    async def scenario():
        db = os.path.join(tmp_path, "migration7.db")
        engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            result = await run_migrations(engine)
            assert 7 in result["applied"]
            assert result["current"] >= 7
            async with engine.begin() as conn:
                cols = {
                    str(r[1]) for r in (await conn.execute(text(
                        "PRAGMA table_info(humans)"
                    ))).all()
                }
                assert {"profession", "practice"} <= cols
                row = (await conn.execute(text(
                    "SELECT version, name FROM schema_migrations WHERE version=7"
                ))).one()
                assert int(row[0]) == 7
                assert str(row[1]) == "human_culture_profession_columns"
            again = await run_migrations(engine)
            assert again["applied"] == []
            assert 7 in again["skipped"]
        finally:
            await engine.dispose()

    run(scenario())


def test_professions_traits_social_learning_and_inheritance(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "culture.db")
        try:
            culture = CultureService(s)
            h0, h1 = humans[0], humans[1]
            # Seeding gave each person a community language and a skill-derived
            # subsistence disposition.
            initial0 = await culture.human_culture(h0.id)
            initial1 = await culture.human_culture(h1.id)
            assert any(t["category"] == "language" for t in initial0["traits"])
            assert any(t["category"] == "subsistence" for t in initial0["traits"])
            assert any(t["category"] == "subsistence" for t in initial1["traits"])
            assert initial0["profession"] == ""

            # Below the 8 h practice threshold no profession appears.
            first = await culture.record_practice(
                h0.id, "foraging", 6 * 60, 100, region_id=h0.region_id
            )
            assert first["profession"] == ""
            # 9 h total crosses the profession threshold (foraging skill 0.55).
            second = await culture.record_practice(
                h0.id, "foraging", 3 * 60, 200, region_id=h0.region_id
            )
            assert second["profession"] == "forager"
            assert second["new_trait"] is None
            # 12 h total creates the practice-derived trait.
            third = await culture.record_practice(
                h0.id, "foraging", 3 * 60, 300, region_id=h0.region_id
            )
            assert third["new_trait"] is not None
            assert third["new_trait"]["category"] == "subsistence"
            assert third["new_trait"]["name"] == "foraging_rounds"
            h0_culture = await culture.human_culture(h0.id)
            assert h0_culture["profession"] == "forager"
            assert h0_culture["practice_minutes"]["foraging"] == 720.0
            assert abs(h0_culture["practice_hours"]["foraging"] - 12.0) < 1e-6
            logs = list((await s.execute(select(EventLog))).scalars().all())
            types = [log.event_type for log in logs]
            assert "profession_emerged" in types
            assert "culture_trait_emerged" in types

            # Co-present people exchange traits during social time.
            social = await culture.social_learning_group(
                h0.region_id, [h0.id, h1.id],
                {h0.id: 60.0, h1.id: 60.0}, minute=400,
            )
            assert str(h1.id) in social["learned"]
            h1_traits = await culture.list_traits(human_id=h1.id)
            learned = [
                t for t in h1_traits
                if t["category"] == "subsistence"
                and t["name"] == "foraging_rounds"
            ]
            assert learned
            assert learned[0]["source"] == "social_learning"
            assert learned[0]["learned_from_human_id"] == h0.id
            assert learned[0]["strength"] > 0
            logs = list((await s.execute(select(EventLog))).scalars().all())
            assert any(log.event_type == "culture_trait_learned" for log in logs)

            # Vertical transmission: a new child inherits language (always) and
            # traits with the registered probability, never inventing traits.
            child = Human(
                name="Culture Child", controller_agent_id=h0.controller_agent_id,
                region_id=h0.region_id, alive=True, age_years=0.0,
                skills=dict(h0.skills or {}), practice={},
            )
            s.add(child)
            await s.flush()
            inherited = await culture.inherit_traits(
                child.id, [h0.id, h1.id], minute=500
            )
            assert any(
                row["category"] == "language" for row in inherited
            )
            child_traits = await culture.list_traits(human_id=child.id)
            assert child_traits
            assert all(
                t["source"] == "inheritance"
                and t["learned_from_human_id"] in (h0.id, h1.id)
                for t in child_traits
            )
            assert any(
                t["category"] == "language" for t in child_traits
            )
            logs = list((await s.execute(select(EventLog))).scalars().all())
            assert any(
                log.event_type == "culture_trait_inherited" for log in logs
            )
            metrics = await culture.metrics(1)
            assert metrics["professions"].get("forager", 0) >= 1
            assert metrics["learned_traits"] >= 1
            assert metrics["trait_rows"] >= len(child_traits)
            await s.commit()
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())


def test_information_observations_rumors_library_and_research(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "information.db")
        try:
            info = InformationService(s)
            ledger = LedgerService(s)
            h0, h1, h2, h3 = humans[0], humans[1], humans[2], humans[3]
            region_id = h0.region_id

            obs = await info.observe(h0.id, topic="fish_survey",
                                     resource_type="fish", minute=500)
            assert obs["kind"] == "observation"
            assert obs["confidence"] == 1.0
            assert obs["value"]["source"] == "real_simulation_state"
            fish_row = next(
                d for d in obs["value"]["deposits"]
                if d["resource_type"] == "fish"
            )
            deposit = (await s.execute(
                select(ResourceDeposit).where(
                    ResourceDeposit.region_id == region_id,
                    ResourceDeposit.resource_type == "fish",
                ).order_by(ResourceDeposit.id).limit(1)
            )).scalar_one()
            fish_acc = await ledger.find_account(
                "deposit", deposit.id, "fish"
            )
            assert fish_row["deposit_id"] == deposit.id
            assert abs(fish_row["balance"] - float(fish_acc.balance)) < 1e-6
            assert obs["provenance"]["deposit_ids"] == [deposit.id]

            # Hearsay copies the original value, decays confidence and retains
            # a provenance chain instead of inventing new precision.
            rumor1 = await info.relay_rumor(
                obs["id"], h1.id, minute=600, note="told at the river"
            )
            assert rumor1["kind"] == "rumor"
            decay = float(param("information.rumor_confidence_decay"))
            assert abs(rumor1["confidence"] - decay) < 1e-6
            assert rumor1["value"] == obs["value"]
            assert rumor1["provenance"]["origin_record_id"] == obs["id"]
            assert rumor1["provenance"]["hearsay_hops"] == 1
            assert rumor1["provenance"]["chain"] == [obs["id"]]
            rumor2 = await info.relay_rumor(rumor1["id"], h2.id, minute=700)
            assert abs(rumor2["confidence"] - decay * decay) < 1e-6
            assert rumor2["provenance"]["hearsay_hops"] == 2
            assert rumor2["provenance"]["chain"] == [obs["id"], rumor1["id"]]
            assert rumor2["observed_minute"] == obs["observed_minute"]

            # Relaying across regions requires a co-located carrier.
            other_region = (await s.execute(
                select(Region).where(Region.id != region_id).order_by(Region.id)
            )).scalars().first()
            h2.region_id = other_region.id
            h3.region_id = other_region.id
            await s.commit()
            try:
                await info.relay_rumor(rumor2["id"], h2.id, minute=800)
                assert False, "cross-region rumor without carrier must fail"
            except InformationError:
                pass
            carried = await info.relay_rumor(
                rumor2["id"], h2.id, carrier_human_id=h3.id, minute=800
            )
            assert carried["region_id"] == other_region.id
            assert carried["provenance"]["carrier_human_id"] == h3.id
            # restore h2 for local library work
            h2.region_id = region_id
            await s.commit()

            # Founding a library consumes ledgered timber and plant fibre.
            try:
                await info.create_library(1, region_id, "Empty-stock archive")
                assert False, "library must not be founded without materials"
            except InformationError:
                pass
            assert not list((await s.execute(select(Library))).scalars().all())
            await _transfer_deposit_to_human(s, region_id, "timber", 0.01, h0.id)
            await _transfer_deposit_to_human(
                s, region_id, "plant_fiber", 2.0, h0.id
            )
            genesis_before = await _geneva_count(s)
            library = await info.create_library(
                1, region_id, "Omo Memory Archive", curator_human_id=h0.id,
                minute=900,
            )
            assert library["record_count"] == 0
            consumed = library["materials"]["consumed"]
            assert {c["resource"] for c in consumed} == {"timber", "plant_fiber"}
            assert abs(sum(c["amount"] for c in consumed if c["resource"] == "timber")
                       - 0.003) < 1e-9
            assert abs(sum(c["amount"] for c in consumed if c["resource"] == "plant_fiber")
                       - 1.0) < 1e-9
            consume_txs = list((await s.execute(
                select(LedgerTransaction).where(
                    LedgerTransaction.kind == "consumption"
                )
            )).scalars().all())
            assert len(consume_txs) == 2
            assert all(tx.meta.get("purpose") == "library_founding"
                       for tx in consume_txs)
            assert await _geneva_count(s) == genesis_before
            audit = await ledger.audit()
            assert audit["balanced"] is True
            timber_acc = await ledger.find_account("human", h0.id, "timber")
            fiber_acc = await ledger.find_account("human", h0.id, "plant_fiber")
            assert abs(timber_acc.balance - 0.007) < 1e-9
            assert abs(fiber_acc.balance - 1.0) < 1e-9

            # Archiving is local and idempotent.
            archived = await info.archive_local_records(
                library["id"], h0.id, minute=1000
            )
            assert archived["newly_archived"] >= 2  # observation + rumor
            assert any(
                e["record_id"] == obs["id"] for e in archived["entries"]
            )
            again = await info.archive_local_records(
                library["id"], h0.id, minute=1001
            )
            assert again["newly_archived"] == 0
            catalogue = await info.library_records(library["id"])
            assert {row["kind"] for row in catalogue} >= {"observation", "rumor"}
            assert (await info.metrics(1))["library_count"] == 1

            # Research only aggregates accessible records; no fabricated data.
            try:
                await info.research(
                    "unobtanium", h1.id, resource_type="unobtanium",
                    minute=1100,
                )
                assert False, "research without evidence must fail"
            except InformationError:
                pass
            research = await info.research(
                "fish", h1.id, resource_type="fish", minute=1200
            )
            assert research["kind"] == "research"
            value = research["value"]
            assert value["derived_only_from_existing_records"] is True
            assert value["no_new_measurements"] is True
            assert value["sample_count"] >= 2
            assert set(value["kind_counts"]) >= {"observation", "rumor"}
            assert str(deposit.id) in value["deposit_reports"]
            report = value["deposit_reports"][str(deposit.id)]
            assert report["deposit_name"] == deposit.name
            assert report["min_balance"] <= report["mean_balance"] <= report["max_balance"]
            assert report["reading_count"] >= 2
            assert research["provenance"]["source_record_ids"] == value["source_record_ids"]
            assert research["confidence"] < 1.0
            researcher = await CultureService(s).human_culture(h1.id)
            assert researcher["practice_minutes"]["researching"] == 120.0
            # 2 h of synthesis is below the 8 h profession threshold.
            assert researcher["profession"] == ""
            await CultureService(s).record_practice(
                h1.id, "researching", 6 * 60, 1210
            )
            researcher = await CultureService(s).human_culture(h1.id)
            assert researcher["practice_minutes"]["researching"] == 480.0
            assert researcher["profession"] == "researcher"

            # Automatic observations are periodic and quote real state.
            auto_first = await info.auto_observe(minute=5000)
            assert auto_first
            auto_second = await info.auto_observe(minute=5100)
            assert auto_second == []
            auto_next = await info.auto_observe(minute=5000 + 1440)
            assert auto_next
            await s.commit()
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())


def test_stage32_routine_integration_api_and_prompt(tmp_path):
    async def scenario():
        engine, s, humans = await _setup(tmp_path, "integration.db")
        try:
            ws = WorldService(s)
            genesis_before = await _geneva_count(s)
            res = await ws.advance_clock(3 * 1440)
            routine = res["routine"]
            assert routine["culture"]["practice_records"] > 0
            assert routine["culture"]["learned"]
            assert "foraging" in next(iter(routine["activity_minutes"].values()))
            assert res["information_observed"]
            assert await _geneva_count(s) == genesis_before
            audit = await LedgerService(s).audit()
            assert audit["balanced"] is True

            live = list((await s.execute(
                select(Human).where(Human.alive == True).order_by(Human.id)
            )).scalars().all())
            assert any(h.profession for h in live)
            assert any("foraging" in (h.practice or {}) for h in live)
            obs_count = int((await s.execute(
                select(func.count(InformationRecord.id)).where(
                    InformationRecord.kind == "observation"
                )
            )).scalar_one())
            assert obs_count >= 1

            # API read endpoints and OpenAPI registration.
            culture_api = await world_culture(
                controller_agent_id=1, category=None, session=s
            )
            assert culture_api["metrics"]["humans"] >= 12
            assert culture_api["traits"]
            human_api = await world_human_culture(live[0].id, session=s)
            assert human_api["human_id"] == live[0].id
            info_api = await world_information(
                controller_agent_id=1, kind="observation", region_id=None,
                topic=None, library_id=None, limit=20, session=s,
            )
            assert info_api["records"]
            assert info_api["metrics"]["record_counts"]["observation"] >= 1
            from app.main import app
            paths = app.openapi()["paths"]
            for path in (
                "/api/world/culture", "/api/world/culture/humans/{human_id}",
                "/api/world/information", "/api/world/information/observe",
                "/api/world/information/rumor", "/api/world/information/research",
                "/api/world/libraries", "/api/world/libraries/{library_id}/records",
                "/api/world/libraries/{library_id}/archive",
            ):
                assert path in paths, path

            # Agent prompt block includes culture/professions and in-world data.
            from app.services.agent_service import AgentService
            block = await AgentService(s)._culture_information_block(1)
            assert "EMERGENT CULTURE AND IN-WORLD KNOWLEDGE" in block
            assert "Professions among your people" in block
            assert "Recent in-world records" in block
            assert "never invents measurements" in block
            await s.commit()
        finally:
            await s.close()
            await engine.dispose()

    run(scenario())
