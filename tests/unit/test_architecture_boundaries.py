from __future__ import annotations

import ast
import importlib.util
import sys
from dataclasses import replace
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def checker(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "architecture_checker_test", ROOT / "scripts/check_architecture.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def test_architecture_graph_detects_strongly_connected_components(checker) -> None:
    components = checker._strongly_connected_components(
        {"a": {"b"}, "b": {"c"}, "c": {"a"}, "d": set()}
    )
    assert components == (("a", "b", "c"),)


@pytest.mark.parametrize("source,target", [
    ("gateway", "host"), ("application", "host"), ("agent", "host"),
    ("core", "deployment"), ("gateway", "deployment"),
    ("deployment", "plugins"), ("deployment", "harness"), ("host", "harness"),
])
def test_host_and_deployment_domains_reject_reverse_dependencies(checker, tmp_path, monkeypatch, source, target):
    package = tmp_path / "src/chatcopilot"
    for name in (source, target):
        (package / name).mkdir(parents=True, exist_ok=True)
        (package / name / "__init__.py").write_text("")
    path = package / source / "probe.py"
    path.write_text(f"import chatcopilot.{target}.entry\n")
    (package / target / "entry.py").write_text("")
    monkeypatch.setattr(checker, "ROOT", tmp_path)
    monkeypatch.setattr(checker, "SRC", package)
    assert path.relative_to(tmp_path).as_posix() in checker._graph_checks()["imports_follow_declared_area_dag"]


@pytest.mark.parametrize("name,source", [
    ("control_types", "from .store import HarnessStore\n"),
    ("control_types", "import os\n"),
    ("control_service", "from .worker_runtime import SystemdWorkerControl\n"),
    ("control_service", "def launch():\n    from chatcopilot.harness import worker_runtime\n"),
    ("control_service", "import subprocess\n"),
    ("control_service", "__import__('chatcopilot.harness.worker_runtime')\n"),
    ("__main__", "from .store import HarnessStore\n"),
    ("__main__", "controller.store.maintenance()\n"),
    ("__main__", "from .api import HarnessStore\n"),
    ("__main__", "import chatcopilot.harness.api as controls\ncontrols.HarnessStore()\n"),
])
def test_harness_control_gate_rejects_reverse_and_ui_dependencies(checker, tmp_path, monkeypatch, name, source):
    folder = tmp_path / "src/chatcopilot/harness"
    folder.mkdir(parents=True)
    (folder / "__init__.py").write_text("")
    for module in ("store", "worker_runtime", "api"):
        (folder / (module + ".py")).write_text("")
    (folder / (name + ".py")).write_text(source)
    monkeypatch.setattr(checker, "ROOT", tmp_path)
    monkeypatch.setattr(checker, "SRC", tmp_path / "src/chatcopilot")
    assert checker._harness_control_checks()["harness_control_layer_boundaries"]


def test_harness_control_gate_follows_package_reexports(checker, tmp_path, monkeypatch):
    folder = tmp_path / "src/chatcopilot/harness"
    folder.mkdir(parents=True)
    (folder / "__init__.py").write_text("")
    (folder / "control_service.py").write_text("from .models import HiddenWorker\n")
    (folder / "models.py").write_text("from .worker_runtime import HiddenWorker\n")
    (folder / "worker_runtime.py").write_text("class HiddenWorker: pass\n")
    monkeypatch.setattr(checker, "ROOT", tmp_path)
    monkeypatch.setattr(checker, "SRC", tmp_path / "src/chatcopilot")
    violations = checker._harness_control_checks()["harness_control_layer_boundaries"]
    assert any("through imports" in message for messages in violations.values() for message in messages)


def test_harness_control_gate_allows_ports_and_public_ui(checker, tmp_path, monkeypatch):
    folder = tmp_path / "src/chatcopilot/harness"
    folder.mkdir(parents=True)
    for name, source in {
        "__init__": "", "store": "", "models": "", "api": "",
        "control_types": "from typing import Protocol\n",
        "control_service": "from .control_types import WorkerControlPort\nfrom .store import HarnessStore\n",
        "__main__": "from .api import HarnessController\nfrom .models import HarnessError\ncontroller.reconcile(task)\n",
    }.items():
        (folder / (name + ".py")).write_text(source)
    monkeypatch.setattr(checker, "ROOT", tmp_path)
    monkeypatch.setattr(checker, "SRC", tmp_path / "src/chatcopilot")
    assert checker._harness_control_checks() == {}


@pytest.mark.parametrize("name,source", [
    ("workflow", "from .codex_adapter import CodexCoder\n"),
    ("integrations.roles", "from ..worker_runtime import SystemdWorkerControl\n"),
    ("artifact_repository", "from .integrations.roles import RoleWorkflow\n"),
    ("agent_types", "from .store import HarnessStore\n"),
    ("__init__", "from .codex_adapter import CodexCoder\n"),
    ("unknown_module", ""),
])
def test_harness_complete_layer_gate_rejects_reverse_dependencies_and_hidden_exports(checker, tmp_path, monkeypatch, name, source):
    folder = tmp_path / "src/chatcopilot/harness"
    folder.mkdir(parents=True)
    for module in ("__init__", "codex_adapter", "worker_runtime", "integrations", "integrations.roles", "store"):
        path = folder.joinpath(*module.split(".")).with_suffix(".py")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
    path = folder.joinpath(*name.split(".")).with_suffix(".py")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source)
    monkeypatch.setattr(checker, "ROOT", tmp_path)
    monkeypatch.setattr(checker, "SRC", tmp_path / "src/chatcopilot")
    violations = checker._harness_layer_checks()["harness_layer_boundaries"]
    assert path.relative_to(tmp_path).as_posix() in violations


def test_harness_dependency_direction_and_private_evaluator_imports(checker, tmp_path, monkeypatch):
    assert "harness" not in checker.AREA_DEPENDENCIES["evals"]
    assert "harness" not in checker.AREA_DEPENDENCIES["core"]
    rule = next(rule for rule in checker.RULES if rule.name == "harness_uses_public_adapters")
    folder = tmp_path / "src/chatcopilot/harness"
    folder.mkdir(parents=True)
    (folder / "workflow.py").write_text("from chatcopilot.evals.application.controller import EvaluationApplication\n")
    monkeypatch.setattr(checker, "ROOT", tmp_path)
    monkeypatch.setattr(checker, "SRC", tmp_path / "src/chatcopilot")
    monkeypatch.setattr(checker, "RULES", (replace(rule, root=folder),))
    assert checker.check_rules()["harness_uses_public_adapters"]


def test_architecture_graph_resolves_relative_import_base(checker) -> None:
    record = checker.ModuleFile(
        name="chatcopilot.agent.feature",
        path=ROOT / "src" / "chatcopilot" / "agent" / "feature.py",
        area="agent",
    )
    node = ast.parse("from ..core import config").body[0]
    assert checker._absolute_import_base(record, node) == "chatcopilot.core"


def test_architecture_graph_records_every_imported_submodule(checker, tmp_path: Path) -> None:
    source = tmp_path / "source.py"
    source.write_text("from example.routes import first, second, VALUE\n", encoding="utf-8")
    records = {
        "example.source": checker.ModuleFile("example.source", source, "entrypoints"),
        "example.routes": checker.ModuleFile("example.routes", tmp_path / "routes.py", "entrypoints"),
        "example.routes.first": checker.ModuleFile(
            "example.routes.first", tmp_path / "first.py", "entrypoints"
        ),
        "example.routes.second": checker.ModuleFile(
            "example.routes.second", tmp_path / "second.py", "entrypoints"
        ),
    }

    references = checker._import_references(records["example.source"], records)

    assert tuple(reference.target for reference in references) == (
        "example.routes.first",
        "example.routes.second",
        "example.routes",
    )


def test_architecture_graph_does_not_hide_a_cycle_in_a_later_alias(checker, tmp_path: Path) -> None:
    package = tmp_path / "pkg"
    package.mkdir()
    a_path = package / "a.py"
    b_path = package / "b.py"
    helper_path = package / "helper.py"
    a_path.write_text("from pkg import helper, b\n", encoding="utf-8")
    b_path.write_text("from pkg import a\n", encoding="utf-8")
    helper_path.write_text("VALUE = 1\n", encoding="utf-8")
    records = {
        "pkg": checker.ModuleFile("pkg", package / "__init__.py", "entrypoints", True),
        "pkg.a": checker.ModuleFile("pkg.a", a_path, "entrypoints"),
        "pkg.b": checker.ModuleFile("pkg.b", b_path, "entrypoints"),
        "pkg.helper": checker.ModuleFile("pkg.helper", helper_path, "entrypoints"),
    }
    graph = {
        name: {
            reference.target
            for reference in checker._import_references(record, records)
            if reference.target is not None and reference.target != name
        }
        for name, record in records.items()
        if record.path.exists()
    }

    assert checker._strongly_connected_components(graph) == (("pkg.a", "pkg.b"),)


def test_private_cross_area_import_check_is_not_module_allowlist_based(checker, tmp_path: Path) -> None:
    source = tmp_path / "source.py"
    source.write_text(
        "from ..external_tools.example import _private, public, __all__\n",
        encoding="utf-8",
    )
    records = {
        "chatcopilot.agent.source": checker.ModuleFile(
            "chatcopilot.agent.source", source, "agent"
        ),
        "chatcopilot.external_tools.example": checker.ModuleFile(
            "chatcopilot.external_tools.example",
            tmp_path / "external.py",
            "external_tools",
        ),
    }

    assert checker._private_cross_area_imports(
        records["chatcopilot.agent.source"], records
    ) == ("chatcopilot.external_tools.example:_private",)


def test_private_cross_area_check_covers_direct_imports_private_modules_and_console(
    checker,
    tmp_path: Path,
) -> None:
    source = tmp_path / "console_source.py"
    source.write_text(
        "import chatcopilot.external_tools._private\n"
        "from chatcopilot.external_tools._helpers import public\n",
        encoding="utf-8",
    )
    records = {
        "console.source": checker.ModuleFile("console.source", source, "entrypoints"),
        "chatcopilot.external_tools._private": checker.ModuleFile(
            "chatcopilot.external_tools._private",
            tmp_path / "private.py",
            "external_tools",
        ),
        "chatcopilot.external_tools._helpers": checker.ModuleFile(
            "chatcopilot.external_tools._helpers",
            tmp_path / "helpers.py",
            "external_tools",
        ),
    }

    assert checker._private_cross_area_imports(records["console.source"], records) == (
        "chatcopilot.external_tools._helpers",
        "chatcopilot.external_tools._private",
    )


def test_retired_imports_are_rejected_even_from_compatibility_tests(checker, tmp_path, monkeypatch) -> None:
    source_root = tmp_path / "src/chatcopilot"
    (source_root / "agent").mkdir(parents=True)
    (source_root / "agent/current.py").write_text("from . import config\n", encoding="utf-8")
    tests = tmp_path / "tests/unit"
    tests.mkdir(parents=True)
    (tests / "test_compatibility_exports.py").write_text(
        "from chatcopilot.agent.protocol import AgentTask\n"
        "from chatcopilot.agent.research.models import ResearchRequest\n",
        encoding="utf-8",
    )
    (source_root / "external_tools").mkdir()
    (source_root / "external_tools/current.py").write_text(
        "from chatcopilot.external_tools.shared.tool_spec import ToolDef\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(checker, "ROOT", tmp_path)
    monkeypatch.setattr(checker, "SRC", source_root)

    failures = checker._compatibility_import_checks()["compatibility_surfaces_are_not_internal_dependencies"]

    assert failures["src/chatcopilot/agent/current.py"] == ["chatcopilot.agent.config"]
    assert any(name.startswith("chatcopilot.agent.protocol") for name in failures["tests/unit/test_compatibility_exports.py"])
    assert any(name.startswith("chatcopilot.agent.research") for name in failures["tests/unit/test_compatibility_exports.py"])
    assert any(name.startswith("chatcopilot.external_tools.shared.tool_spec") for name in failures["src/chatcopilot/external_tools/current.py"])


def test_empty_retired_modules_and_replacement_packages_are_rejected(checker, tmp_path, monkeypatch) -> None:
    source_root = tmp_path / "src/chatcopilot"
    for name in ("agent/config.py", "core/workspace/__init__.py", "middleware/runtime/workspace/replacement.py"):
        path = source_root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
    monkeypatch.setattr(checker, "ROOT", tmp_path)
    monkeypatch.setattr(checker, "SRC", source_root)

    rejected = checker._semantic_invariants()["removed_legacy_sources_do_not_return"]["repository"]

    assert "src/chatcopilot/agent/config.py" in rejected
    assert "src/chatcopilot/core/workspace/__init__.py" in rejected
    assert "src/chatcopilot/middleware/runtime/workspace/replacement.py" in rejected


def test_retired_runtime_vocabulary_rejects_backend_name(checker, tmp_path, monkeypatch) -> None:
    source_root = tmp_path / "src/chatcopilot"
    probe = source_root / "agent/session.py"
    probe.parent.mkdir(parents=True)
    probe.write_text('backend_name = "langgraph"\n', encoding="utf-8")
    monkeypatch.setattr(checker, "ROOT", tmp_path)
    monkeypatch.setattr(checker, "SRC", source_root)

    rejected = checker._semantic_invariants()["retired_agent_runtime_vocabulary"]

    assert rejected["src/chatcopilot/agent/session.py"] == ["backend_name"]


@pytest.mark.parametrize("source", [
    "def build_backend(context): pass\n",
    "value = factory.build_backend\n",
    'config = {"build_backend": "legacy"}\n',
])
def test_retired_agent_factory_identifier_stays_rejected(checker, tmp_path, monkeypatch, source):
    source_root = tmp_path / "src/chatcopilot"
    probe = source_root / "agent/session.py"
    probe.parent.mkdir(parents=True)
    probe.write_text(source, encoding="utf-8")
    monkeypatch.setattr(checker, "ROOT", tmp_path)
    monkeypatch.setattr(checker, "SRC", source_root)
    assert checker._semantic_invariants()["retired_agent_runtime_vocabulary"]["src/chatcopilot/agent/session.py"] == ["build_backend"]


@pytest.mark.parametrize("source", [
    "build_backend_executed = False\n",
    'audit = {"upstream_build_backend_executed": False}\n',
    'metadata = {"build-backend": "setuptools.build_meta"}\n',
])
def test_source_build_audit_status_is_distinct_from_retired_agent_factory(checker, tmp_path, monkeypatch, source):
    source_root = tmp_path / "src/chatcopilot"
    probe = source_root / "core/source_audit.py"
    probe.parent.mkdir(parents=True)
    probe.write_text(source, encoding="utf-8")
    monkeypatch.setattr(checker, "ROOT", tmp_path)
    monkeypatch.setattr(checker, "SRC", source_root)
    assert "retired_agent_runtime_vocabulary" not in checker._semantic_invariants()


@pytest.fixture
def runtime_architecture_workspace(tmp_path: Path, monkeypatch, checker):
    original_root = checker.ROOT
    monkeypatch.setattr(checker, "RULES", tuple(
        replace(rule, root=tmp_path / rule.root.relative_to(original_root))
        for rule in checker.RULES
    ))
    monkeypatch.setattr(checker, "ROOT", tmp_path)
    monkeypatch.setattr(checker, "SRC", tmp_path / "src/chatcopilot")
    checker.SRC.mkdir(parents=True)
    return checker


@pytest.mark.parametrize(("source_area", "target", "rule"), (
    ("channels", "gateway.coordinator", "channels_do_not_own_domain_authority"),
    ("channels", "application.actor_runtime", "channels_do_not_own_domain_authority"),
    ("channels", "authorization.policy", "channels_do_not_own_domain_authority"),
    ("application", "channels.qq_onebot.codec", "application_has_no_protocol_or_transport_implementation"),
    ("application", "gateway.coordinator", "application_has_no_protocol_or_transport_implementation"),
    ("application", "protocols.acp.server", "application_has_no_protocol_or_transport_implementation"),
    ("application", "middleware.acp.server", "application_has_no_protocol_or_transport_implementation"),
    ("agent", "application.actor_runtime", "agent_no_upper_layers"),
    ("agent", "gateway.coordinator", "agent_no_upper_layers"),
    ("agent", "channels.qq_onebot.codec", "agent_no_upper_layers"),
    ("agent", "botspec.model", "agent_no_upper_layers"),
    ("agent", "platforms.qq.adapter", "agent_no_upper_layers"),
    ("contracts", "agent.runtime", "contracts_is_pure"),
    ("core", "application.actor_runtime", "core_no_upper_layers"),
))
def test_four_layer_baseline_rejects_reverse_dependencies(
    runtime_architecture_workspace, source_area: str, target: str, rule: str,
) -> None:
    checker = runtime_architecture_workspace
    source = checker.SRC / source_area / "probe.py"
    source.parent.mkdir(parents=True, exist_ok=True)
    imported = "chatcopilot." + target
    source.write_text(f"import {imported}\n", encoding="utf-8")
    target_path = checker.SRC.joinpath(*target.split(".")).with_suffix(".py")
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_text("", encoding="utf-8")
    relative = source.relative_to(checker.ROOT).as_posix()

    assert checker.check_rules()[rule][relative] == [imported]
    assert relative in checker._graph_checks()["imports_follow_declared_area_dag"]


def test_four_layer_baseline_allows_supporting_systems_and_structured_ports(
    runtime_architecture_workspace,
) -> None:
    checker = runtime_architecture_workspace
    sources = {
        "channels/inbound.py": "from chatcopilot.contracts.gateway import CanonicalInboundEvent\n",
        "gateway/coordinator.py": "import chatcopilot.application.actor_runtime\nimport chatcopilot.channels.base\n",
        "application/actor_runtime.py": "import chatcopilot.agent.runtime\nfrom chatcopilot.contracts.resources import ResourceFetcherPort\n",
        # The instance host composes the runtime without becoming a message layer.
        "host/runtime.py": "import chatcopilot.botspec.runtime\nimport chatcopilot.application.agent_runtime\nimport chatcopilot.channels.base\n",
        "protocols/acp/server.py": "import chatcopilot.protocols.gateway_client\n",
        "protocols/gateway_client.py": "import chatcopilot.contracts.gateway_rpc\n",
        "evals/isolated.py": "import chatcopilot.agent.runtime\n",
        "agent/runtime.py": "from chatcopilot.contracts.agent import AgentTask\n",
    }
    for name, body in sources.items():
        path = checker.SRC / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    for name in ("contracts/gateway.py", "contracts/resources.py", "contracts/gateway_rpc.py",
                 "contracts/agent.py", "channels/base.py", "botspec/runtime.py", "application/agent_runtime.py"):
        path = checker.SRC / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
    console = checker.ROOT / "console/control/query.py"
    console.parent.mkdir(parents=True)
    console.write_text("import chatcopilot.gateway.observation_queries\n", encoding="utf-8")
    (checker.SRC / "gateway/observation_queries.py").write_text("", encoding="utf-8")

    assert checker.check_rules() == {}
    assert checker._graph_checks() == {}


def test_console_cannot_import_the_observation_store(runtime_architecture_workspace):
    checker = runtime_architecture_workspace
    source = checker.ROOT / "console/control/query.py"
    source.parent.mkdir(parents=True)
    source.write_text("from chatcopilot.gateway.observation_store import ObservationStore\n")
    assert checker.check_rules()["console_uses_observation_queries"] == {
        "console/control/query.py": ["chatcopilot.gateway.observation_store"]
    }


def test_isolated_agent_evaluation_does_not_require_channel_or_gateway_sources(
    runtime_architecture_workspace,
) -> None:
    checker = runtime_architecture_workspace
    agent = checker.SRC / "agent/runtime.py"
    agent.parent.mkdir()
    agent.write_text("", encoding="utf-8")
    evaluation = checker.SRC / "evals/trial.py"
    evaluation.parent.mkdir()
    evaluation.write_text("import chatcopilot.agent.runtime\n", encoding="utf-8")

    assert checker.check_rules() == {}
    assert checker._graph_checks() == {}
    assert not (checker.SRC / "channels").exists()
    assert not (checker.SRC / "gateway").exists()


@pytest.mark.parametrize("module,source", [
    ("worker_types", "from .controller import EvaluationApplication\n"),
    ("worker_types", "import os\n"),
    ("controller", "from .worker_runtime import LocalEvaluationWorker\n"),
    ("controller", "def spawn():\n    import subprocess\n"),
    ("controller", "import threading\nthreading.Thread(target=lambda: None)\n"),
    ("controller", "from .hidden import LocalEvaluationWorker\n"),
])
def test_evaluation_worker_gate_rejects_concrete_process_dependencies(checker, tmp_path, monkeypatch, module, source):
    folder = tmp_path / "src/chatcopilot/evals/application"
    folder.mkdir(parents=True)
    for name in ("worker_types", "controller", "worker_runtime"):
        (folder / f"{name}.py").write_text("")
    (folder / "hidden.py").write_text("from .worker_runtime import LocalEvaluationWorker\n")
    (folder / f"{module}.py").write_text(source)
    monkeypatch.setattr(checker, "ROOT", tmp_path)
    monkeypatch.setattr(checker, "SRC", tmp_path / "src/chatcopilot")
    assert checker._evaluation_worker_checks()["evaluation_worker_boundaries"]


def test_evaluation_worker_gate_allows_explicit_port_and_service_locks(checker, tmp_path, monkeypatch):
    folder = tmp_path / "src/chatcopilot/evals/application"
    folder.mkdir(parents=True)
    (folder / "worker_types.py").write_text("from typing import Protocol\nclass EvaluationWorkerPort(Protocol): pass\n")
    (folder / "controller.py").write_text("from .worker_types import EvaluationWorkerPort\nimport threading\nlock = threading.RLock()\n")
    monkeypatch.setattr(checker, "ROOT", tmp_path)
    monkeypatch.setattr(checker, "SRC", tmp_path / "src/chatcopilot")
    assert checker._evaluation_worker_checks() == {}


@pytest.mark.parametrize("module,source", [
    ("task_projection", "from .task_storage import write_task_artifact\n"),
    ("task_projection", "import os\n"),
    ("task_forecast", "from .task_storage import load_task_history\n"),
    ("task_storage", "from .tasks import TurnTaskRecorder\n"),
    ("tasks", "import os\n"),
    ("tasks", "from pathlib import Path\nPath('record').write_text('data')\n"),
])
def test_task_record_gate_rejects_reverse_dependencies_and_misplaced_io(checker, tmp_path, monkeypatch, module, source):
    folder = tmp_path / "src/chatcopilot/middleware/runtime"
    folder.mkdir(parents=True)
    for name in ("task_projection", "task_storage", "task_forecast", "tasks"):
        (folder / f"{name}.py").write_text("")
    (folder / f"{module}.py").write_text(source)
    monkeypatch.setattr(checker, "ROOT", tmp_path)
    monkeypatch.setattr(checker, "SRC", tmp_path / "src/chatcopilot")
    assert checker._task_record_checks()["task_record_boundaries"]


def test_task_record_gate_allows_pure_projection_and_storage_dependencies(checker, tmp_path, monkeypatch):
    folder = tmp_path / "src/chatcopilot/middleware/runtime"
    folder.mkdir(parents=True)
    for module, source in {
        "task_projection": "import json\n",
        "task_forecast": "from .task_projection import normalize_usage\n",
        "task_storage": "import os\nfrom . import task_projection\n",
        "tasks": "from . import task_storage, task_projection, task_forecast\n",
    }.items():
        (folder / f"{module}.py").write_text(source)
    monkeypatch.setattr(checker, "ROOT", tmp_path)
    monkeypatch.setattr(checker, "SRC", tmp_path / "src/chatcopilot")
    assert checker._task_record_checks() == {}


@pytest.mark.parametrize("via_helper", [False, True])
def test_repair_core_gate_rejects_direct_and_transitive_project_dependencies(checker, tmp_path, monkeypatch, via_helper):
    base = tmp_path / "src/chatcopilot/harness"
    files = {"__init__.py": "", "engine/__init__.py": "", "integrations/__init__.py": "",
        "integrations/scenarios.py": "class RepairScenario: pass\n",
        "models.py": "from .integrations.scenarios import RepairScenario\n",
        "engine/repair.py": "from ..models import RepairScenario\n" if via_helper else
            "from ..integrations.scenarios import RepairScenario\n"}
    for name, source in files.items():
        path = base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
    monkeypatch.setattr(checker, "ROOT", tmp_path)
    monkeypatch.setattr(checker, "SRC", tmp_path / "src/chatcopilot")
    violations = checker._harness_engine_checks()["harness_engine_boundaries"]
    assert "src/chatcopilot/harness/engine/repair.py" in violations


def test_repair_core_gate_allows_injected_contracts_and_plain_state(checker, tmp_path, monkeypatch):
    base = tmp_path / "src/chatcopilot/harness"
    files = {"__init__.py": "", "engine/__init__.py": "", "engine/contracts.py": "from typing import Protocol\n",
        "engine/repair.py": "from .contracts import Protocol\n"}
    for name, source in files.items():
        path = base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
    monkeypatch.setattr(checker, "ROOT", tmp_path)
    monkeypatch.setattr(checker, "SRC", tmp_path / "src/chatcopilot")
    assert checker._harness_engine_checks() == {}
