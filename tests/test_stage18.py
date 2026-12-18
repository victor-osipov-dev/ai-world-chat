"""Stage 18 tests: task standard, scientific process registry, AND/OR
dependency graph, recursive decomposition and verified ledger execution.
"""
import asyncio
import math
import os

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.atomic_actions import (
    ACTIONS, ACTION_CATEGORIES, expand_action, get_action, validate_operation,
)
from app.core.parameters import get as param
from app.core.process_registry import (
    DEFAULT_REGISTRY, Flow, OperationTemplate, ProcessDefinition, ProcessRegistry,
)
from app.core.task_spec import TaskSpec, TaskSpecError, validate_goal_request
from app.models.models import (
    Account, Agent, Base, Human, LedgerTransaction, ProductionGoal, ResourceDeposit,
)
from app.services.ledger_service import LedgerService
from app.services.production_service import ProductionError, ProductionService
from app.services.world_service import WorldService
from app.services.cooperation_service import CooperationService


def run(coro):
    return asyncio.run(coro)


async def _setup(tmp_path, name="production.db"):
    db = os.path.join(tmp_path, name)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    s = Session()
    s.add(Agent(id=1, name="Controller One", topic="Anthropology", knowledge="k", memory=[]))
    await s.commit()
    await WorldService(s).seed_world()
    return engine, s


AXE_REQUIREMENTS = {
    "handle_length_m": 0.45,
    "handle_tolerance_m": 0.02,
    "edge": "sharp",
    "binding": "secure",
}
AXE_VERIFICATION = [
    "edge_sharp", "binding_secure", "handle_length_within_tolerance",
    "mass_balance_ok",
]


def test_task_spec_standard_and_atomic_action_vocabulary():
    missing = validate_goal_request("", 0, "", {}, [])
    assert "output_resource" in missing
    assert "quantity (> 0)" in missing
    assert "unit" in missing
    assert "result_requirements (quality/dimensions/tolerances)" in missing
    assert "verification criteria" in missing

    try:
        TaskSpec.from_goal_request("", "stone_axe", 1, "piece", {}, [])
        assert False, "incomplete goal request must be rejected"
    except TaskSpecError as exc:
        assert exc.missing

    incomplete = TaskSpec(goal="Get some iron")
    missing_sections = incomplete.missing_sections()
    assert "result_requirements" in missing_sections
    assert "inputs" in missing_sections
    assert "operations" in missing_sections
    assert "verification" in missing_sections
    assert incomplete.is_executable() is False

    full = TaskSpec(
        goal="Produce one verified axe",
        result_requirements={"output_resource": "stone_axe", "quantity": 1,
                             "unit": "piece", "edge": "sharp"},
        inputs=[{"resource": "obsidian", "quantity": 0.55, "unit": "kg"}],
        preconditions=["materials available"],
        operations=[{"seq": 1, "action": "knap_stone"}],
        actors=[{"role": "maker", "skill": "toolmaking", "min": 0.3}],
        physical_constraints={"temperature_c": "ambient"},
        outputs=[{"resource": "stone_axe", "quantity": 1, "unit": "piece"}],
        verification=[{"criterion": "mass_balance_ok", "method": "weigh"}],
    )
    assert full.is_executable()

    # Vocabulary covers every required category and exposes hybrid depth.
    assert set(ACTION_CATEGORIES) == {
        "transport", "extraction", "processing", "separation",
        "transformation", "forming", "joining", "measurement", "control",
        "maintenance", "biological", "information", "communication",
        "exchange", "organization",
    }
    represented = {a.category for a in ACTIONS.values()}
    assert represented == set(ACTION_CATEGORIES)
    for action in ACTIONS.values():
        assert action.preconditions and action.verification
        assert action.detail_levels == ("coarse", "fine")

    coarse = expand_action("knap_stone", "coarse", {"inputs": [], "output": "blade"})
    fine = expand_action("knap_stone", "fine", {"inputs": [], "output": "blade"})
    assert len(coarse) == 1 and coarse[0]["detail_level"] == "coarse"
    assert len(fine) == len(get_action("knap_stone").fine_steps) >= 4
    assert all(s["step"] and s["action"] == "knap_stone" for s in fine)
    assert "deposit_id" in get_action("extract_from_deposit").required_params
    assert validate_operation("extract_from_deposit", {"resource": "obsidian"})


def test_scientific_process_registry_is_complete_and_mass_balanced():
    validation = DEFAULT_REGISTRY.validate_all()
    assert validation["valid"] is True, validation
    assert validation["count"] >= 8
    for process in DEFAULT_REGISTRY.all():
        assert process.sources and process.controls and process.limits
        assert process.applicability and process.constraints
        assert process.confidence in ("high", "medium", "low")
        assert process.verified is True
        assert process.mass_balance_ok(), process.id
        assert process.input_mass_kg() == process.output_mass_kg()
        kinds = {op.kind for op in process.operations}
        assert "verify" in kinds
        if process.source_deposit is not None:
            assert "extract" in kinds
        else:
            assert "transform" in kinds

    # OR alternatives are explicitly represented in the registry.
    shaft = DEFAULT_REGISTRY.get("shape_wood_shaft")
    slot = next(s for s in shaft.equipment if s.slot == "cutting_edge")
    assert {o.resource for o in slot.options} == {"obsidian_flake", "quartz_flake"}


def test_plan_builds_shared_and_or_graph_with_complete_atomic_instructions(tmp_path):
    async def scenario():
        engine, s = await _setup(tmp_path)
        try:
            svc = ProductionService(s)
            goal = await svc.plan_goal(
                1, "stone_axe", 1, "piece", AXE_REQUIREMENTS, AXE_VERIFICATION,
                title="Hafted obsidian axe",
            )
            assert goal["status"] == "planned"
            report = goal["report"]
            assert report["design_complete"] is True
            assert report["feasible"] is True
            assert report["ready_to_execute"] is True
            assert report["blockers"] == []
            assert report["product_produced"] is False
            assert report["product_verified"] is False

            nodes_by_key = {n["key"]: n for n in goal["nodes"]}
            for key in (
                "product:stone_axe", "process:assemble_stone_axe",
                "process:knap_obsidian_blade", "process:knap_obsidian_flake",
                "process:shape_wood_shaft", "process:twist_cordage",
                "process:gather_obsidian", "process:gather_timber",
                "process:gather_plant_fiber", "process:gather_cobble",
            ):
                assert key in nodes_by_key, key

            # Shared production systems: one obsidian node feeds blade + flake,
            # one hammerstone (cobble) process serves both knapping processes.
            processes = [n for n in goal["nodes"] if n["kind"] == "process"]
            assert len([n for n in processes if n["key"] == "process:gather_cobble"]) == 1
            assert len([n for n in goal["nodes"] if n["key"] == "product:cobble"]) == 1
            assert math.isclose(nodes_by_key["product:cobble"]["required_quantity"], 1.5)
            assert math.isclose(
                nodes_by_key["product:obsidian"]["required_quantity"], 0.55, abs_tol=1e-6
            )
            assert len(nodes_by_key["product:obsidian"]["extra_data"].get("blockers", [])) == 0

            # All rejected OR alternative and selected edges are visible.
            nodes_by_id = {n["id"]: n for n in goal["nodes"]}
            quartz = nodes_by_key["product:quartz_flake"]
            assert quartz["status"] == "rejected"
            cutting_edges = [
                e for e in goal["edges"]
                if e["requirement_group"] == "equipment:cutting_edge"
                and nodes_by_id[e["source_node_id"]]["key"] == "process:shape_wood_shaft"
            ]
            by_target = {
                nodes_by_id[e["target_node_id"]]["key"]: e for e in cutting_edges
            }
            assert by_target["product:obsidian_flake"]["selected"] is True
            assert by_target["product:quartz_flake"]["selected"] is False
            assert all(e["group_logic"] == "any" for e in cutting_edges)

            # Every process node has an executable nine-section task spec and
            # concrete atomic operations with defined parameters + verification.
            assert goal["specification"]["goal"]
            assert not TaskSpec.from_dict(goal["specification"]).missing_sections()
            for pnode in processes:
                spec = TaskSpec.from_dict(pnode["specification"]["task_spec"])
                assert not spec.missing_sections(), (pnode["key"], spec.missing_sections())
            ops = goal["operations"]
            assert len(ops) >= 14
            for op in ops:
                assert op["parameters"]
                assert op["preconditions"]
                assert op["verification"].get("criteria")
                assert validate_operation(op["action"], op["parameters"]) == []
                assert op["duration_minutes"] > 0
            actions = {op["action"] for op in ops}
            assert {"extract_from_deposit", "knap_stone", "shape_wood",
                    "twist_fiber", "assemble_parts", "measure_verify"} <= actions
            # Relations use the typed graph vocabulary.
            relations = {e["relation"] for e in goal["edges"]}
            assert {"produces", "requires", "uses"} <= relations
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_goal_request_rejects_undefined_parameters_and_unreachable_demand_blocks(tmp_path):
    async def scenario():
        engine, s = await _setup(tmp_path, "validation.db")
        try:
            svc = ProductionService(s)
            try:
                await svc.plan_goal(1, "stone_axe", 1, "piece", {}, [])
                assert False, "undefined requirements/verification must be rejected"
            except TaskSpecError as exc:
                assert "result_requirements" in " ".join(exc.missing)
                assert "verification" in " ".join(exc.missing)

            try:
                await svc.plan_goal(1, "stone_axe", 1, "kg", AXE_REQUIREMENTS,
                                    AXE_VERIFICATION)
                assert False, "unit mismatch must be rejected"
            except ProductionError as exc:
                assert "Unit mismatch" in str(exc)

            blocked = await svc.plan_goal(
                1, "stone_axe", 1_000_000_000, "piece", AXE_REQUIREMENTS,
                AXE_VERIFICATION,
            )
            assert blocked["status"] == "blocked"
            assert blocked["report"]["feasible"] is False
            assert blocked["report"]["ready_to_execute"] is False
            assert any(
                "insufficient" in b or "has" in b and "needs" in b
                for b in blocked["report"]["blockers"]
            ), blocked["report"]["blockers"]
            assert blocked["report"]["checks"]["dependency_closure"]["ok"] is False
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_execute_goal_consumes_inputs_produces_and_verifies_through_ledger(tmp_path):
    async def scenario():
        engine, s = await _setup(tmp_path, "execute.db")
        try:
            svc = ProductionService(s)
            ledger = LedgerService(s)
            humans = list((await s.execute(
                select(Human).where(Human.alive == True)  # noqa: E712
            )).scalars().all())
            assert len(humans) == 12
            before_energy = {h.id: h.energy for h in humans}
            before_hunger = {h.id: h.hunger for h in humans}

            async def deposit_balance(name: str, resource: str) -> tuple[int, float]:
                dep = (await s.execute(
                    select(ResourceDeposit).where(ResourceDeposit.name == name)
                )).scalar_one()
                acc = await ledger.find_account("deposit", dep.id, resource)
                return dep.id, float(acc.balance or 0.0)

            _, obs_before = await deposit_balance("East African Rift obsidian", "obsidian")
            _, timber_before = await deposit_balance("Omo Riverine woodland wood", "timber")
            _, fiber_before = await deposit_balance("Omo Riverbank reed and palm fiber", "plant_fiber")
            _, cobble_before = await deposit_balance("Omo River bed cobbles", "cobble")
            genesis_before = (await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "genesis")
            )).scalar_one()

            goal = await svc.plan_goal(
                1, "stone_axe", 1, "piece", AXE_REQUIREMENTS, AXE_VERIFICATION,
                title="Executable axe goal",
            )
            assert goal["report"]["ready_to_execute"] is True
            result = await svc.execute_goal(goal["id"])

            assert result["status"] == "verified"
            rep = result["report"]
            assert rep["stages"]["product_produced"] is True
            assert rep["stages"]["product_verified"] is True
            assert rep["product_produced"] is True
            assert rep["product_verified"] is True
            assert rep["feasible"] is True
            assert result["result"]["produced_quantity"] == 1.0
            assert result["result"]["verification_passed"] is True
            assert result["result"]["simulated_minutes"] > 300
            assert result["result"]["operations_count"] == len(result["operations"])
            assert all(op["status"] == "done" for op in result["operations"])
            actors = {op["actor_human_id"] for op in result["operations"]}
            assert actors and actors <= {h.id for h in humans}
            assert any(
                op["result"].get("passed") and op["result"].get("is_root")
                for op in result["operations"] if op["action"] == "measure_verify"
            )

            stocks = await svc._stock_map([h.id for h in humans])
            assert math.isclose(stocks.get("stone_axe", 0.0), 1.0, abs_tol=1e-4)
            assert math.isclose(stocks.get("stone_debitage", 0.0), 0.44, abs_tol=1e-4)
            assert stocks.get("wood_waste", 0.0) > 0
            assert stocks.get("wood_trim_waste", 0.0) > 0
            assert stocks.get("plant_fiber_waste", 0.0) > 0

            _, obs_after = await deposit_balance("East African Rift obsidian", "obsidian")
            _, timber_after = await deposit_balance("Omo Riverine woodland wood", "timber")
            _, fiber_after = await deposit_balance("Omo Riverbank reed and palm fiber", "plant_fiber")
            _, cobble_after = await deposit_balance("Omo River bed cobbles", "cobble")
            assert math.isclose(obs_before - obs_after, 0.55, abs_tol=1e-5)
            shaft_vol = math.pi * (param("production.shaft_diameter_m") / 2) ** 2 * \
                param("production.shaft_length_m")
            expected_timber = shaft_vol / (1 - param("production.shaft_wood_waste_fraction"))
            assert math.isclose(timber_before - timber_after, expected_timber, abs_tol=1e-6)
            assert math.isclose(fiber_before - fiber_after, 0.06, abs_tol=1e-6)
            assert math.isclose(cobble_before - cobble_after, 1.5, abs_tol=1e-6)

            genesis_after = (await s.execute(
                select(func.count(LedgerTransaction.id))
                .where(LedgerTransaction.kind == "genesis")
            )).scalar_one()
            assert genesis_after == genesis_before
            audit = await ledger.audit()
            assert audit["balanced"] is True
            assert audit["negative_accounts"] == []
            assert audit["unproven_production"] == []
            assert audit["production_transactions"] > 0
            prod_txs = (await s.execute(
                select(LedgerTransaction).where(LedgerTransaction.kind == "production")
            )).scalars().all()
            assert all((tx.meta or {}).get("process_id") and
                       (tx.meta or {}).get("input_transaction_ids") for tx in prod_txs)

            # Physical effort consumed human energy and increased hunger.
            assert any(h.energy < before_energy[h.id] for h in humans)
            assert any(h.hunger > before_hunger[h.id] for h in humans)
            assert all(h.alive for h in humans)

            # A verified goal cannot be executed (or minted) a second time.
            try:
                await svc.execute_goal(goal["id"])
                assert False, "verified goal must not re-execute"
            except ProductionError:
                pass
            stocks_again = await svc._stock_map([h.id for h in humans])
            assert math.isclose(stocks_again.get("stone_axe", 0.0), 1.0, abs_tol=1e-6)
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def _test_process(pid, output_resource, inputs=(), research=(), verified=True):
    return ProcessDefinition(
        id=pid, name=f"Process {pid}", purpose=f"Produce {output_resource}",
        outputs=(Flow(output_resource, 1.0, "piece", mass_kg=1.0, role="output"),),
        inputs=tuple(Flow(r, 1.0, "kg", mass_kg=1.0) for r in inputs),
        equipment=(),
        operations=(
            OperationTemplate(
                seq=1, action="assemble_parts", name="Assemble", activity="crafting",
                minutes_per_batch=10.0, kind="transform",
                verification={"criteria": ["fits_spec"], "method": "check"},
                preconditions=("inputs present",),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Verify", activity="social",
                minutes_per_batch=10.0, kind="verify",
                verification={"criteria": ["dimension_ok"], "method": "check"},
                preconditions=("output exists",),
            ),
        ),
        constraints={"temperature_c": "ambient"},
        applicability="test world", limits=("test limit",),
        controls=("dimension check",), sources=("unit test",),
        confidence="high", tech_level=1, verified=verified,
        research_requirements=tuple(research),
    )


def _gather_iron_process():
    return ProcessDefinition(
        id="gather_iron", name="Collect iron", purpose="Collect iron from deposit",
        outputs=(Flow("iron", 1.0, "kg", mass_kg=1.0, role="output"),),
        source_deposit={"resource": "iron", "unit": "kg", "mass_kg_per_unit": 1.0},
        operations=(
            OperationTemplate(
                seq=1, action="extract_from_deposit", name="Extract iron",
                activity="foraging", minutes_per_batch=60.0, kind="extract",
                verification={"criteria": ["quantity_matches"], "method": "ledger"},
                preconditions=("deposit stock >= quantity",),
            ),
            OperationTemplate(
                seq=2, action="measure_verify", name="Verify iron",
                activity="social", minutes_per_batch=10.0, kind="verify",
                verification={"criteria": ["amount_recorded"], "method": "ledger"},
                preconditions=("extraction transaction exists",),
            ),
        ),
        constraints={"temperature_c": "ambient"},
        applicability="test world", limits=("deposit limited",),
        controls=("ledger receipt",), sources=("unit test",),
        confidence="high", tech_level=0, verified=True,
    )


def test_produce_marker_plans_goal_and_rejects_incomplete_spec(tmp_path):
    async def scenario():
        engine, s = await _setup(tmp_path, "marker.db")
        try:
            agent = await s.get(Agent, 1)
            text = (
                "I will commission a tool for the community.\n"
                "[[PRODUCE: Stone axe for the group | output=stone_axe; quantity=1; "
                "unit=piece; requirements=handle_length_m=0.45, edge=sharp, "
                "binding=secure; verify=edge_sharp, binding_secure, "
                "handle_length_within_tolerance]]\n"
                "[[PRODUCE: Broken request | output=stone_axe; quantity=1; unit=piece]]"
            )
            result = await CooperationService(s).execute_directives(agent, text)
            assert result["errors"] == []
            assert len(result["directives"]["produces"]) == 2
            actions = result["actions"]["production_actions"]
            assert len(actions) == 2
            assert actions[0]["ok"] is True
            assert actions[0]["status"] == "planned"
            assert actions[0]["feasible"] is True
            assert actions[0]["ready_to_execute"] is True
            assert actions[1]["ok"] is False
            assert "expected title" in actions[1]["error"]
            goals = list((await s.execute(select(ProductionGoal))).scalars().all())
            assert len(goals) == 1
            assert goals[0].title == "Stone axe for the group"
            assert goals[0].output_resource == "stone_axe"
            assert any("production goal #" in m.get("content", "")
                       for m in result["memory"])
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())


def test_research_task_cycle_and_hypothesis_are_not_executable(tmp_path):
    async def scenario():
        engine, s = await _setup(tmp_path, "special.db")
        try:
            # 1. Cyclic process graph: A needs B, B needs A -> no infinite recursion.
            cyclic = ProcessRegistry([
                _test_process("make_a", "gizmo_a", inputs=("gizmo_b",)),
                _test_process("make_b", "gizmo_b", inputs=("gizmo_a",)),
            ])
            svc_cycle = ProductionService(s, registry=cyclic)
            goal = await svc_cycle.plan_goal(
                1, "gizmo_a", 1, "piece", {"spec": "test"}, ["verified"]
            )
            assert goal["status"] == "blocked"
            assert goal["report"]["design_complete"] is False
            assert any("cycle" in b or "acyclic" in b
                       for b in goal["report"]["blockers"]), goal["report"]["blockers"]
            assert goal["report"]["ready_to_execute"] is False

            # 2. Unverified hypothesis is never selected as an executable process.
            hypothesis = ProcessRegistry([
                _test_process("myth_process", "mythical_tool", verified=False),
            ])
            svc_hyp = ProductionService(s, registry=hypothesis)
            try:
                await svc_hyp.plan_goal(
                    1, "mythical_tool", 1, "piece", {"spec": "test"}, ["verified"]
                )
                assert False, "unverified process must not be planned"
            except ProductionError as exc:
                assert "unverified hypothesis" in str(exc)

            # 3. Unknown ore grade becomes an explicit research task; a distant
            # deposit becomes an explicit pending logistics task, not a guess.
            research = ({
                "key": "iron_grade",
                "description": "Assay the Pilbara iron deposit grade",
                "method": "field_sampling_and_assay",
                "parameters_to_measure": ["fe_percent", "gangue_percent"],
            },)
            registry = ProcessRegistry([
                _gather_iron_process(),
                _test_process("widget_from_ore", "widget", inputs=("iron",),
                              research=research),
            ])
            svc = ProductionService(s, registry=registry)
            goal = await svc.plan_goal(
                1, "widget", 1, "piece", {"spec": "test"}, ["verified"]
            )
            assert goal["status"] == "planned"
            assert goal["report"]["feasible"] is False
            assert goal["report"]["ready_to_execute"] is False
            assert goal["report"]["checks"]["research_resolved"]["ok"] is False
            # Distant logistics is now an executable transport task; the
            # research key has no physical assay model, so it stays unresolved.
            assert goal["report"]["checks"]["logistics_ready"]["ok"] is True
            blockers = " ".join(goal["report"]["blockers"])
            assert "research" in blockers
            assert "logistics" not in blockers
            research_nodes = [n for n in goal["nodes"] if n["kind"] == "research"]
            logistics_nodes = [n for n in goal["nodes"] if n["kind"] == "logistics"]
            assert len(research_nodes) == 1
            assert research_nodes[0]["status"] == "needed"
            assert logistics_nodes and logistics_nodes[0]["status"] == "planned"
            assert logistics_nodes[0]["specification"]["distance_km"] > 1000
            logistics_ops = [
                op for op in goal["operations"]
                if op["action"] == "transport_material"
            ]
            assert logistics_ops and all(
                op["parameters"].get("deposit_id") for op in logistics_ops
            )
            # Research task itself follows the nine-section standard.
            rts = TaskSpec.from_dict(research_nodes[0]["specification"]["task_spec"])
            assert not rts.missing_sections()
            assert rts.operations[0]["action"] == "research_assay"

            try:
                await svc.execute_goal(goal["id"])
                assert False, "goal with pending research/logistics must not execute"
            except ProductionError as exc:
                assert "not ready" in str(exc).lower()

            # Registry validation itself passes for the custom definitions.
            assert registry.validate_all()["valid"] is True
            assert cyclic.validate_all()["valid"] is True
        finally:
            await s.close()
            await engine.dispose()
    run(scenario())
