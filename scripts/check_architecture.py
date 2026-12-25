#!/usr/bin/env python3
"""Validate AgentStrata's declared dependency DAG and module import graph."""

from __future__ import annotations

import argparse
import ast
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "chatcopilot"


@dataclass(frozen=True)
class Rule:
    name: str
    root: Path
    forbidden: tuple[str, ...]
    allowed: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ModuleFile:
    name: str
    path: Path
    area: str
    is_package: bool = False


@dataclass(frozen=True)
class ImportReference:
    source: str
    imported: str
    target: str | None


RULES = (
    Rule(
        name="contracts_is_pure",
        root=SRC / "contracts",
        forbidden=(
            "chatcopilot.agent",
            "chatcopilot.application",
            "chatcopilot.authorization",
            "chatcopilot.botspec",
            "chatcopilot.channels",
            "chatcopilot.external_tools",
            "chatcopilot.gateway",
            "chatcopilot.middleware",
            "chatcopilot.platforms",
            "chatcopilot.protocols",
        ),
    ),
    Rule(
        name="core_no_upper_layers",
        root=SRC / "core",
        forbidden=(
            "chatcopilot.agent",
            "chatcopilot.application",
            "chatcopilot.authorization",
            "chatcopilot.botspec",
            "chatcopilot.channels",
            "chatcopilot.external_tools",
            "chatcopilot.gateway",
            "chatcopilot.middleware",
            "chatcopilot.platforms",
            "chatcopilot.protocols",
        ),
    ),
    Rule(
        name="agent_no_upper_layers",
        root=SRC / "agent",
        forbidden=(
            "chatcopilot.application",
            "chatcopilot.authorization",
            "chatcopilot.botspec",
            "chatcopilot.channels",
            "chatcopilot.gateway",
            "chatcopilot.middleware",
            "chatcopilot.platforms",
            "chatcopilot.protocols",
        ),
    ),
    Rule(
        name="platforms_no_agent_or_middleware",
        root=SRC / "platforms",
        forbidden=("chatcopilot.agent", "chatcopilot.middleware"),
    ),
    Rule(
        name="botspec_no_agent",
        root=SRC / "botspec",
        forbidden=("chatcopilot.agent",),
    ),
    Rule(
        name="external_tools_no_upper_layers",
        root=SRC / "external_tools",
        forbidden=(
            "chatcopilot.agent",
            "chatcopilot.botspec",
            "chatcopilot.middleware",
            "chatcopilot.platforms",
        ),
    ),
    Rule(
        name="middleware_no_concrete_platform_modules",
        root=SRC / "middleware",
        forbidden=("chatcopilot.platforms.feishu", "chatcopilot.platforms.qq"),
    ),
    Rule(
        name="authorization_no_runtime_or_protocol_layers",
        root=SRC / "authorization",
        forbidden=(
            "chatcopilot.agent",
            "chatcopilot.application",
            "chatcopilot.botspec",
            "chatcopilot.channels",
            "chatcopilot.external_tools",
            "chatcopilot.gateway",
            "chatcopilot.middleware",
            "chatcopilot.platforms",
            "chatcopilot.protocols",
        ),
    ),
    Rule(
        name="channels_do_not_own_domain_authority",
        root=SRC / "channels",
        forbidden=(
            "chatcopilot.agent",
            "chatcopilot.application",
            "chatcopilot.authorization",
            "chatcopilot.botspec",
            "chatcopilot.external_tools",
            "chatcopilot.gateway",
            "chatcopilot.middleware",
            "chatcopilot.platforms",
            "chatcopilot.protocols",
        ),
    ),
    Rule(
        name="application_has_no_protocol_or_transport_implementation",
        root=SRC / "application",
        forbidden=(
            "chatcopilot.channels",
            "chatcopilot.gateway",
            "chatcopilot.middleware",
            "chatcopilot.platforms",
            "chatcopilot.protocols",
        ),
    ),
    Rule(
        name="gateway_composes_application_not_legacy_runtime",
        root=SRC / "gateway",
        forbidden=(
            "chatcopilot.agent",
            "chatcopilot.external_tools",
            "chatcopilot.middleware",
            "chatcopilot.platforms",
            "chatcopilot.protocols",
        ),
    ),
    Rule(
        name="acp_protocol_is_only_a_gateway_edge",
        root=SRC / "protocols" / "acp",
        forbidden=(
            "chatcopilot.agent",
            "chatcopilot.application",
            "chatcopilot.authorization",
            "chatcopilot.botspec",
            "chatcopilot.channels",
            "chatcopilot.external_tools",
            "chatcopilot.middleware",
            "chatcopilot.platforms",
        ),
    ),
    Rule(
        name="console_no_agent_or_botspec_internals",
        root=ROOT / "console",
        forbidden=("chatcopilot.agent.subagents", "chatcopilot.botspec.registry"),
    ),
    Rule(
        name="console_uses_observation_queries",
        root=ROOT / "console",
        forbidden=("chatcopilot.gateway.observation_store",),
    ),
    Rule(
        name="harness_uses_public_adapters",
        root=SRC / "harness",
        forbidden=("chatcopilot.evals", "chatcopilot.agent", "chatcopilot.external_tools", "chatcopilot.gateway"),
        allowed=tuple(("src/chatcopilot/harness/" + file, module) for file, modules in (
            ("evaluation_adapter.py", ("chatcopilot.evals.service",)),
            ("repair_session.py", ("chatcopilot.external_tools.codex_cli",)),
            ("gateway_adapter.py", ("chatcopilot.gateway.observation_queries", "chatcopilot.gateway.observation_store")),
            ("codex_adapter.py", ("chatcopilot.agent.runtimes.codex_permissions", "chatcopilot.agent.context.prompt_plan",
                                  "chatcopilot.external_tools.codex_cli", "chatcopilot.external_tools.codex_cli.process_runner")),
        ) for module in modules),
    ),
)


# Same-area imports are always allowed. Cross-area imports must be listed here;
# this declaration is itself checked for cycles before source edges are checked.
AREA_DEPENDENCIES: Mapping[str, frozenset[str]] = {
    "harness": frozenset({"core", "contracts", "evals", "agent", "external_tools", "gateway", "plugins", "deployment"}),
    "host": frozenset({"gateway", "application", "authorization", "botspec", "channels", "contracts", "core", "project", "schedules"}),
    "deployment": frozenset({"contracts", "core", "gateway", "project"}),
    "schedules": frozenset({"core"}),
    "contracts": frozenset(),
    "project": frozenset(),
    "core": frozenset({"contracts", "project"}),
    "authorization": frozenset({"contracts", "core", "project"}),
    "channels": frozenset({"contracts", "core", "project"}),
    "tool_packs": frozenset({"contracts"}),
    "component_catalog": frozenset({"contracts", "core", "tool_packs"}),
    "plugins": frozenset({"core", "contracts", "project", "deployment"}),
    "external_tools": frozenset({"contracts", "core", "project"}),
    "platforms": frozenset({"contracts", "core", "project"}),
    "agent": frozenset(
        {
            "contracts",
            "core",
            "component_catalog",
            "external_tools",
            "project",
            "tool_packs",
        }
    ),
    "botspec": frozenset(
        {
            "component_catalog",
            "contracts",
            "core",
            "external_tools",
            "platforms",
            "project",
            "tool_packs",
        }
    ),
    "application": frozenset(
        {
            "agent",
            "authorization",
            "botspec",
            "contracts",
            "core",
            "tool_packs",
        }
    ),
    "gateway": frozenset(
        {
            "schedules",
            "application",
            "authorization",
            "botspec",
            "channels",
            "contracts",
            "core",
            "project",
        }
    ),
    "protocols": frozenset({"contracts", "core", "gateway", "project"}),
    "middleware": frozenset(
        {
            "agent",
            "application",
            "authorization",
            "botspec",
            "component_catalog",
            "contracts",
            "core",
            "external_tools",
            "platforms",
            "project",
            "protocols",
            "tool_packs",
        }
    ),
    "evals": frozenset(
        {
            "agent",
            "application",
            "authorization",
            "botspec",
            "channels",
            "component_catalog",
            "contracts",
            "core",
            "external_tools",
            "gateway",
            "host",
            "middleware",
            "platforms",
            "project",
            "protocols",
            "tool_packs",
        }
    ),
    "entrypoints": frozenset(
        {
            "deployment",
            "host",
            "plugins",
            "schedules",
            "harness",
            "agent",
            "application",
            "authorization",
            "botspec",
            "channels",
            "component_catalog",
            "contracts",
            "core",
            "evals",
            "external_tools",
            "gateway",
            "middleware",
            "platforms",
            "project",
            "protocols",
            "tool_packs",
        }
    ),
}

AREA_IMPORT_EXCEPTIONS = frozenset(
    {("src/chatcopilot/agent/search/probe.py", "chatcopilot.search_probe")}
)

REMOVED_IMPORTS = (
    "chatcopilot.agent.config",
    "chatcopilot.agent.concurrency",
    "chatcopilot.agent.llm_client",
    "chatcopilot.agent.protocol",
    "chatcopilot.botspec.mcp_catalog",
    "chatcopilot.core.workspace",
    "chatcopilot.agent.subagents.presets",
    "chatcopilot.agent.tools.builtin.mcp_tools",
    "chatcopilot.middleware.runtime.workspace",
    "chatcopilot.authorization.approvals",
    "chatcopilot.botspec.runtime_cutover",
    "chatcopilot.contracts.interactions",
    "chatcopilot.gateway.approvals",
    "chatcopilot.gateway.interaction_schema",
    "chatcopilot.gateway.interactions",
    "chatcopilot.gateway.runtime_cutover",
    "chatcopilot.runtime_cutover",
    "chatcopilot.agent.research",
    "chatcopilot.external_tools.shared.tool_spec",
    "chatcopilot.middleware.access_control",
    "chatcopilot.agent.tools.workspace_context",
)


def _python_files(root: Path) -> Iterable[Path]:
    if not root.exists():
        return ()
    return sorted(path for path in root.rglob("*.py") if "__pycache__" not in path.parts)


def _matches(module: str, prefixes: Sequence[str]) -> bool:
    return any(module == prefix or module.startswith(prefix + ".") for prefix in prefixes)


def _module_name(path: Path, source_root: Path, prefix: str) -> tuple[str, bool]:
    relative = path.relative_to(source_root).with_suffix("")
    parts = list(relative.parts)
    is_package = parts[-1] == "__init__"
    if is_package:
        parts.pop()
    suffix = ".".join(parts)
    return prefix + ("." + suffix if suffix else ""), is_package


def _module_area(module: str) -> str:
    if module == "chatcopilot.project":
        return "project"
    if module.startswith("console"):
        return "entrypoints"
    if not module.startswith("chatcopilot."):
        return "entrypoints"
    top = module.split(".", 2)[1]
    if top in AREA_DEPENDENCIES and top != "entrypoints":
        return top
    return "entrypoints"


def _production_modules() -> dict[str, ModuleFile]:
    modules: dict[str, ModuleFile] = {}
    for source_root, prefix in ((SRC, "chatcopilot"), (ROOT / "console", "console")):
        for path in _python_files(source_root):
            name, is_package = _module_name(path, source_root, prefix)
            modules[name] = ModuleFile(
                name=name,
                path=path,
                area=_module_area(name),
                is_package=is_package,
            )
    return modules


def _absolute_import_base(record: ModuleFile, node: ast.ImportFrom) -> str:
    if node.level == 0:
        return node.module or ""
    package = record.name if record.is_package else record.name.rpartition(".")[0]
    parts = package.split(".") if package else []
    keep = len(parts) - node.level + 1
    if keep < 0:
        return ""
    anchor = ".".join(parts[:keep])
    if node.module:
        return anchor + ("." if anchor else "") + node.module
    return anchor


def _resolve_internal_module(candidate: str, modules: Mapping[str, ModuleFile]) -> str | None:
    current = candidate
    while current:
        if current in modules:
            return current
        current = current.rpartition(".")[0]
    return None


def _import_references(
    record: ModuleFile,
    modules: Mapping[str, ModuleFile],
) -> tuple[ImportReference, ...]:
    tree = ast.parse(record.path.read_text(encoding="utf-8-sig"), filename=str(record.path))
    references: list[ImportReference] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                references.append(
                    ImportReference(
                        source=record.name,
                        imported=alias.name,
                        target=_resolve_internal_module(alias.name, modules),
                    )
                )
        elif isinstance(node, ast.ImportFrom):
            base = _absolute_import_base(record, node)
            if not base:
                continue
            base_target = _resolve_internal_module(base, modules)
            for alias in node.names:
                candidate = base + "." + alias.name if alias.name != "*" else base
                target = candidate if candidate in modules else base_target
                references.append(
                    ImportReference(
                        source=record.name,
                        imported=candidate if candidate in modules or _matches(candidate, REMOVED_IMPORTS) else base,
                        target=target,
                    )
                )
    return tuple(references)


def _private_cross_area_imports(
    record: ModuleFile,
    modules: Mapping[str, ModuleFile],
) -> tuple[str, ...]:
    def is_private_segment(value: str) -> bool:
        return value.startswith("_") and not (
            value.startswith("__") and value.endswith("__")
        )

    def crosses_area(candidate: str) -> bool:
        target = _resolve_internal_module(candidate, modules)
        return target is not None and modules[target].area != record.area

    tree = ast.parse(record.path.read_text(encoding="utf-8-sig"), filename=str(record.path))
    bad: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if crosses_area(alias.name) and any(
                    is_private_segment(part) for part in alias.name.split(".")
                ):
                    bad.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            base = _absolute_import_base(record, node)
            if not base or not crosses_area(base):
                continue
            if any(is_private_segment(part) for part in base.split(".")):
                bad.append(base)
            bad.extend(
                f"{base}:{alias.name}"
                for alias in node.names
                if is_private_segment(alias.name)
            )
    return tuple(sorted(set(bad)))


def _imports(
    path: Path,
    modules: Mapping[str, ModuleFile] | None = None,
) -> list[str]:
    if path.is_relative_to(SRC):
        name, is_package = _module_name(path, SRC, "chatcopilot")
    else:
        name, is_package = _module_name(path, ROOT / "console", "console")
    record = ModuleFile(name=name, path=path, area=_module_area(name), is_package=is_package)
    production_modules = modules if modules is not None else _production_modules()
    return [item.imported for item in _import_references(record, production_modules)]


def _merge(
    destination: dict[str, dict[str, list[str]]],
    source: Mapping[str, Mapping[str, Sequence[str]]],
) -> None:
    for rule, files in source.items():
        target_files = destination.setdefault(rule, {})
        for path, details in files.items():
            target_files.setdefault(path, []).extend(str(item) for item in details)
            target_files[path] = sorted(set(target_files[path]))


def check_rules() -> dict[str, dict[str, list[str]]]:
    violations: dict[str, dict[str, list[str]]] = {}
    modules = _production_modules()
    for rule in RULES:
        allowed = set(rule.allowed)
        rule_violations: dict[str, list[str]] = {}
        for path in _python_files(rule.root):
            rel = path.relative_to(ROOT).as_posix()
            bad = [
                module
                for module in _imports(path, modules)
                if _matches(module, rule.forbidden) and (rel, module) not in allowed
            ]
            if bad:
                rule_violations[rel] = sorted(set(bad))
        if rule_violations:
            violations[rule.name] = rule_violations
    return violations


def _strongly_connected_components(
    graph: Mapping[str, Iterable[str]],
) -> tuple[tuple[str, ...], ...]:
    index = 0
    indices: dict[str, int] = {}
    lowlinks: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    components: list[tuple[str, ...]] = []

    def visit(node: str) -> None:
        nonlocal index
        indices[node] = index
        lowlinks[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)
        for target in sorted(graph.get(node, ())):
            if target not in indices:
                visit(target)
                lowlinks[node] = min(lowlinks[node], lowlinks[target])
            elif target in on_stack:
                lowlinks[node] = min(lowlinks[node], indices[target])
        if lowlinks[node] != indices[node]:
            return
        component: list[str] = []
        while True:
            current = stack.pop()
            on_stack.remove(current)
            component.append(current)
            if current == node:
                break
        if len(component) > 1:
            components.append(tuple(sorted(component)))

    for node in sorted(graph):
        if node not in indices:
            visit(node)
    return tuple(sorted(components, key=lambda item: (-len(item), item)))


def _graph_checks() -> dict[str, dict[str, list[str]]]:
    violations: dict[str, dict[str, list[str]]] = {}
    policy_cycles = _strongly_connected_components(AREA_DEPENDENCIES)
    if policy_cycles:
        violations["declared_area_policy_is_a_dag"] = {
            f"cycle-{index}": list(component)
            for index, component in enumerate(policy_cycles, start=1)
        }

    modules = _production_modules()
    graph: dict[str, set[str]] = {name: set() for name in modules}
    area_violations: dict[str, list[str]] = {}
    for source, record in modules.items():
        rel = record.path.relative_to(ROOT).as_posix()
        for reference in _import_references(record, modules):
            if reference.target is None or reference.target == source:
                continue
            graph[source].add(reference.target)
            target_area = modules[reference.target].area
            if target_area == record.area or target_area in AREA_DEPENDENCIES[record.area]:
                continue
            if (rel, reference.imported) in AREA_IMPORT_EXCEPTIONS:
                continue
            area_violations.setdefault(rel, []).append(
                f"{record.area}->{target_area}: {reference.imported}"
            )
    if area_violations:
        violations["imports_follow_declared_area_dag"] = {
            path: sorted(set(details)) for path, details in area_violations.items()
        }

    cycles = _strongly_connected_components(graph)
    if cycles:
        violations["production_module_graph_is_acyclic"] = {
            f"cycle-{index}": list(component) for index, component in enumerate(cycles, start=1)
        }
    return violations


def _compatibility_import_checks() -> dict[str, dict[str, list[str]]]:
    violations: dict[str, list[str]] = {}
    modules = _production_modules()
    files = (
        tuple(_python_files(SRC))
        + tuple(_python_files(ROOT / "console"))
        + tuple(_python_files(ROOT / "tests"))
    )
    for path in files:
        if path.is_relative_to(SRC):
            name, is_package = _module_name(path, SRC, "chatcopilot")
        elif path.is_relative_to(ROOT / "console"):
            name, is_package = _module_name(path, ROOT / "console", "console")
        else:
            relative = path.relative_to(ROOT).with_suffix("")
            name = ".".join(relative.parts)
            is_package = path.name == "__init__.py"
        record = ModuleFile(name=name, path=path, area=_module_area(name), is_package=is_package)
        relative_path = path.relative_to(ROOT).as_posix()
        for reference in _import_references(record, modules):
            if _matches(reference.imported, REMOVED_IMPORTS):
                violations.setdefault(relative_path, []).append(reference.imported)
    if not violations:
        return {}
    return {
        "compatibility_surfaces_are_not_internal_dependencies": {
            path: sorted(set(imports)) for path, imports in violations.items()
        }
    }


def _retired_runtime_token_present(source: str, token: str) -> bool:
    if token == "build_backend":
        # Retire the Agent factory symbol, while keeping distinct PEP 517 audit
        # identifiers such as upstream_build_backend_executed meaningful.
        return re.search(r"(?<![A-Za-z0-9_])build_backend(?![A-Za-z0-9_])", source) is not None
    return token in source


def _semantic_invariants() -> dict[str, dict[str, list[str]]]:
    violations: dict[str, dict[str, list[str]]] = {}

    retired_runtime_vocabulary = (
        "agent_backend",
        "AGENT_BACKEND_IDS",
        "build_backend",
        "AgentBackend",
        "BackendOpenRequest",
        "BackendSessionRef",
        "BackendAgentSession",
        "CodeModelSelection",
        "code_model_selection",
        "backend_name",
        "GatewayInteractionService",
        "GatewayApprovalService",
        "InteractionSnapshot",
        "interactions_enabled",
        "interaction_handler",
        "interaction_factory",
    )
    vocabulary_violations: dict[str, list[str]] = {}
    for path in SRC.rglob("*.py"):
        source = path.read_text(encoding="utf-8-sig")
        found = [token for token in retired_runtime_vocabulary if _retired_runtime_token_present(source, token)]
        if found:
            vocabulary_violations[path.relative_to(ROOT).as_posix()] = found
    if vocabulary_violations:
        violations["retired_agent_runtime_vocabulary"] = vocabulary_violations

    retired_runtime_paths = (
        SRC / "agent" / "backends",
        SRC / "contracts" / "agent_backend.py",
        SRC / "botspec" / "backend_state.py",
        SRC / "runtime_migration.py",
        SRC / "gateway" / "state_migration.py",
    )
    present_runtime_paths = [
        path.relative_to(ROOT).as_posix() for path in retired_runtime_paths if path.exists()
    ]
    if present_runtime_paths:
        violations["retired_agent_runtime_paths"] = {
            "repository": present_runtime_paths
        }

    turn_path = SRC / "agent" / "turn.py"
    if turn_path.exists() and "chatcopilot.agent.session" in _imports(turn_path):
        violations["session_turn_no_private_cycle"] = {
            turn_path.relative_to(ROOT).as_posix(): ["chatcopilot.agent.session"]
        }

    server_path = SRC / "middleware" / "acp" / "server.py"
    if server_path.exists():
        source = server_path.read_text(encoding="utf-8-sig")
        forbidden = tuple(
            name
            for name in ("route_orchestrator", "run_code_route", "TurnRouteDetector")
            if name in source
        )
        if forbidden:
            violations["acp_no_cross_backend_routing"] = {
                server_path.relative_to(ROOT).as_posix(): list(forbidden)
            }
        if "already_completed" in source:
            violations["acp_pipeline_has_no_noop_completion_flag"] = {
                server_path.relative_to(ROOT).as_posix(): ["already_completed"]
            }

    gateway_path = SRC / "middleware" / "mcp" / "session_gateway.py"
    if gateway_path.exists() and "discover_tools" in gateway_path.read_text(encoding="utf-8-sig"):
        violations["codex_gateway_uses_exact_session_tools"] = {
            gateway_path.relative_to(ROOT).as_posix(): ["discover_tools"]
        }

    operations_path = ROOT / "console" / "control" / "operations.py"
    if operations_path.exists():
        tree = ast.parse(operations_path.read_text(encoding="utf-8-sig"))
        defined = {
            node.name
            for node in tree.body
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        }
        duplicate = sorted(defined & {"follow_log", "follow_console_log"})
        if duplicate:
            violations["console_operations_has_no_observability_implementation"] = {
                operations_path.relative_to(ROOT).as_posix(): duplicate
            }

    for path in (
        SRC / "external_tools" / "codebase" / "changes.py",
        SRC / "external_tools" / "repository_tasks" / "service.py",
    ):
        if not path.exists():
            continue
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        forbidden_git_calls: list[str] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            function_name = getattr(node.func, "id", "") or getattr(node.func, "attr", "")
            if function_name not in {"_git", "run_git"}:
                continue
            literals = {
                arg.value
                for arg in node.args
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
            }
            forbidden_git_calls.extend(sorted(literals & {"commit", "push"}))
        if forbidden_git_calls:
            violations.setdefault("repository_tasks_no_git_commit_or_push", {})[
                path.relative_to(ROOT).as_posix()
            ] = sorted(set(forbidden_git_calls))

    removed_sources = (
        SRC / "middleware" / "acp" / "code_route.py",
        SRC / "middleware" / "acp" / "route_orchestrator.py",
    )
    present = [path.relative_to(ROOT).as_posix() for path in removed_sources if path.exists()]
    for module in REMOVED_IMPORTS:
        stem = SRC.joinpath(*module.split(".")[1:])
        candidates = [stem.with_suffix(".py"), stem.with_suffix(".pyi")]
        if stem.is_dir():
            candidates.extend(path for path in stem.rglob("*") if path.suffix in {".py", ".pyi"})
        present.extend(path.relative_to(ROOT).as_posix() for path in candidates if path.exists())
    if present:
        violations["removed_legacy_sources_do_not_return"] = {"repository": sorted(present)}

    private_violations: dict[str, list[str]] = {}
    modules = _production_modules()
    for record in modules.values():
        bad = list(_private_cross_area_imports(record, modules))
        if bad:
            private_violations[record.path.relative_to(ROOT).as_posix()] = bad
    if private_violations:
        violations["no_private_cross_domain_imports"] = private_violations
    return violations


def _evaluation_worker_checks() -> dict[str, dict[str, list[str]]]:
    """Enforce the migrated Evaluation service/worker boundary."""
    modules = _production_modules()
    prefix = "chatcopilot.evals.application."
    types, service, implementation = (prefix + name for name in ("worker_types", "controller", "worker_runtime"))
    violations: dict[str, list[str]] = {}
    for name in {types, service} & modules.keys():
        record = modules[name]
        errors: list[str] = []
        references = _import_references(record, modules)
        for reference in references:
            target = reference.target or reference.imported
            if name == types and target.split(".")[0] not in {"__future__", "collections", "dataclasses", "pathlib", "types", "typing"}:
                errors.append("Worker Types must be pure: " + target)
            if name == service and (target == implementation or target.split(".")[0] in {"subprocess", "signal", "multiprocessing"}):
                errors.append("Evaluation service requires a worker port: " + target)
        if name == service:
            pending = [r.target for r in references if r.target in modules]
            visited: set[str] = set()
            while pending:
                dependency = pending.pop()
                if dependency is None or dependency in visited:
                    continue
                visited.add(dependency)
                if dependency == implementation:
                    errors.append("Evaluation service reaches worker implementation through imports")
                    continue
                pending.extend(r.target for r in _import_references(modules[dependency], modules) if r.target in modules)
            tree = ast.parse(record.path.read_text(encoding="utf-8-sig"))
            if any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "Thread" for node in ast.walk(tree)):
                errors.append("Evaluation worker owns process monitor threads")
        if errors:
            violations[record.path.relative_to(ROOT).as_posix()] = sorted(set(errors))
    return {"evaluation_worker_boundaries": violations} if violations else {}


def _task_record_checks() -> dict[str, dict[str, list[str]]]:
    """Check the migrated task record service, storage and pure calculations."""
    modules = _production_modules()
    prefix = "chatcopilot.middleware.runtime."
    allowed = {
        "task_projection": set(),
        "task_forecast": {"task_projection"},
        "task_storage": {"task_projection"},
        "tasks": {"task_projection", "task_forecast", "task_storage"},
    }
    violations: dict[str, list[str]] = {}
    for leaf, dependencies in allowed.items():
        name = prefix + leaf
        if name not in modules:
            continue
        record = modules[name]
        errors: list[str] = []
        for reference in _import_references(record, modules):
            target = reference.target or reference.imported
            if target.startswith(prefix) and target.removeprefix(prefix) in allowed and target.removeprefix(prefix) not in dependencies:
                errors.append(leaf + " cannot depend on " + target)
            if leaf != "task_storage" and target.split(".")[0] in {"os", "io", "subprocess", "shutil"}:
                errors.append("Task storage owns filesystem mechanisms: " + target)
        if leaf != "task_storage":
            tree = ast.parse(record.path.read_text(encoding="utf-8-sig"))
            if any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and
                   node.func.attr in {"read_text", "read_bytes", "write_text", "write_bytes", "mkdir", "unlink", "lstat", "open"}
                   for node in ast.walk(tree)):
                errors.append("File operations belong to task_storage")
        if errors:
            violations[record.path.relative_to(ROOT).as_posix()] = sorted(set(errors))
    return {"task_record_boundaries": violations} if violations else {}


def _harness_control_checks() -> dict[str, dict[str, list[str]]]:
    """Only the migrated control slice is covered, not all existing Harness code."""
    modules = _production_modules()
    prefix = "chatcopilot.harness."
    types = prefix + "control_types"
    service = prefix + "control_service"
    ui = {prefix + "__main__", "console.backend.routes.harness"}
    service_dependencies = {types, prefix + "models", prefix + "store"}
    public_modules = {prefix + "api", prefix + "models", prefix + "governance_types", prefix + "improvement_types", types}
    implementations = {prefix + name for name in (
        "worker_runtime", "worker", "assembly", "api", "delivery_runtime", "delivery",
        "codex_adapter", "evaluation_adapter", "local_verifier", "github_delivery")}
    public_symbols = {
        prefix + "api": {"HarnessController"},
        prefix + "governance_types": {"GovernanceOptions", "GovernanceSchedule", "ScheduledGovernanceOptions"},
        prefix + "improvement_types": {"ImprovementRequest"},
        prefix + "models": {"HarnessError", "RepairOptions", "RepairFeedback", "RepairRequest"},
    }
    violations: dict[str, list[str]] = {}

    def reject(record: ModuleFile, detail: str) -> None:
        violations.setdefault(record.path.relative_to(ROOT).as_posix(), []).append(detail)

    for name in ({types, service} | ui) & modules.keys():
        record = modules[name]
        references = _import_references(record, modules)
        tree = ast.parse(record.path.read_text(encoding="utf-8-sig"))
        for reference in references:
            target = reference.target or reference.imported
            if name == types and target.split(".")[0] not in {"__future__", "dataclasses", "enum", "typing", "collections"}:
                reject(record, "Types must be pure: " + target)
            if name == service:
                if target.startswith("chatcopilot") and target not in service_dependencies:
                    reject(record, "Service requires a Types port, not " + target)
                if target.split(".")[0] in {"subprocess", "os", "sys", "fcntl", "signal", "multiprocessing"}:
                    reject(record, "Service cannot own processes: " + target)
            if name in ui and target.startswith("chatcopilot.harness") and target not in public_modules:
                reject(record, "UI must use the public Harness control surface: " + target)
        for node in ast.walk(tree):
            if name in {types, service} and isinstance(node, ast.Call):
                function = node.func
                if ((isinstance(function, ast.Name) and function.id in {"__import__", "eval", "exec"})
                        or (isinstance(function, ast.Attribute) and function.attr == "import_module")):
                    reject(record, "Dynamic imports cannot bypass the control boundary")
            if name in ui and isinstance(node, ast.Attribute) and node.attr in {
                "store", "database", "HarnessStore", "SystemdWorkerControl", "HarnessLifecycle"}:
                reject(record, "UI bypasses public controls: " + node.attr)
            if name in ui and isinstance(node, ast.ImportFrom):
                base = _absolute_import_base(record, node)
                if base in public_symbols:
                    for alias in node.names:
                        if alias.name not in public_symbols[base]:
                            reject(record, "UI imports a non-public control symbol: " + alias.name)

        # An allowed foundational module must not re-export a runtime adapter
        # and thereby hide a reverse dependency from the Service.
        if name == service:
            visited: set[str] = set()
            pending = [r.target for r in references if r.target in modules]
            while pending:
                target = pending.pop()
                if target is None or target in visited:
                    continue
                visited.add(target)
                if target in implementations:
                    reject(record, "Service reaches a concrete implementation through imports: " + target)
                    continue
                dependency = modules[target]
                if dependency.path.exists():
                    pending.extend(r.target for r in _import_references(dependency, modules) if r.target in modules)
    return {"harness_control_layer_boundaries": violations} if violations else {}


# Classify the actual Harness modules; adding a module requires choosing its responsibility.
HARNESS_LAYERS = {
    "types": {"__init__", "models", "agent_types", "repair_types", "control_types", "governance_types", "improvement_types", "preparation", "evidence_context", "engine", "engine.state", "engine.contracts", "integrations"},
    "config": {"config", "role_prompts"},
    "repo": {"store", "artifact_repository", "flow_records", "flow_receipts", "flow", "progress", "command_logs", "verification_policy", "patches", "governance_repository", "schedule_repository", "governance_run_repository", "skill_context", "agent_session_state", "graph_repository", "history_repository", "operation_repository"},
    "service": {"workflow", "integrations.roles", "integrations.briefs", "integrations.scenarios", "control_service", "governance_run_service", "task_budget",
                "graph_service", "engine.context", "engine.nodes", "engine.repair", "engine.acceptance",
                "engine.failure", "engine.evaluation", "engine.repair_graph", "engine.acceptance_graph", "batch_graph", "delivery_graph"},
    "runtime": {"api", "assembly", "agent_execution", "codex_adapter", "codex_environment", "cutover_runtime", "delivery", "delivery_archive",
                "delivery_candidate", "delivery_checks", "delivery_runtime", "delivery_validation", "evaluation_adapter",
                "gateway_adapter", "github_delivery", "local_commit", "local_verifier", "pytest_runner", "quality",
                "repair_repository", "repair_runtime", "repair_session", "repository_checks", "sources", "task_environment",
                "verification", "verification_retry_runtime", "governance_verification", "improvement_repository", "improvement_runtime", "improvement_verification", "activation_runtime", "workbench", "schedule_runtime", "governance_runtime", "verification_ledger", "worker", "worker_runtime", "workspace"},
    "ui": {"__main__"},
}


def _harness_layer_checks() -> dict[str, dict[str, list[str]]]:
    modules = _production_modules()
    prefix = "chatcopilot.harness."
    layers = {(prefix + name if name != "__init__" else prefix[:-1]): layer for layer, names in HARNESS_LAYERS.items() for name in names}
    allowed = {"types": {"types"}, "config": {"types", "config"}, "repo": {"types", "config", "repo"},
               "service": {"types", "config", "repo", "service"},
               "runtime": {"types", "config", "repo", "service", "runtime"}, "ui": {"types", "ui"}}
    violations = {}
    for name, record in modules.items():
        if name != prefix[:-1] and not name.startswith(prefix):
            continue
        errors = []
        layer = layers.get(name)
        if layer is None:
            errors.append("Harness module has no responsibility classification")
        else:
            for reference in _import_references(record, modules):
                target = reference.target or reference.imported
                if target in layers and layers[target] not in allowed[layer]:
                    if layer == "ui" and target == prefix + "api":
                        continue
                    errors.append(f"{layer} cannot depend on {layers[target]}: {target}")
            if layer in {"types", "service"}:
                tree = ast.parse(record.path.read_text(encoding="utf-8-sig"))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"__import__", "eval", "exec"}:
                        errors.append("Dynamic execution cannot bypass Harness role boundaries")
        if errors:
            violations[record.path.relative_to(ROOT).as_posix()] = sorted(set(errors))
    return {"harness_layer_boundaries": violations} if violations else {}


def _harness_engine_checks() -> dict[str, dict[str, list[str]]]:
    """Core dependencies cannot reach a concrete runtime, even via a helper."""
    modules = _production_modules()
    prefix = "chatcopilot.harness."
    roots = {name for name in modules if name.startswith(prefix + "engine.")} | {prefix + "workflow"}
    forbidden = (prefix + "integrations", "chatcopilot.agent", "chatcopilot.gateway",
        "chatcopilot.application", "chatcopilot.evals", "chatcopilot.external_tools")
    concrete = {prefix + name for name in HARNESS_LAYERS["runtime"]}
    violations = {}
    for name in roots & modules.keys():
        seen, pending, errors = set(), [name], set()
        for reference in _import_references(modules[name], modules):
            target = reference.target or reference.imported
            if target.split(".")[0] in {"os", "sys", "subprocess", "multiprocessing", "signal", "fcntl"}:
                errors.add("Repair nodes require an injected execution port: " + target)
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            for reference in _import_references(modules[current], modules):
                target = reference.target or reference.imported
                if _matches(target, forbidden) or target in concrete:
                    errors.add("Repair core reaches project/runtime implementation: " + target)
                elif target in modules:
                    pending.append(target)
        tree = ast.parse(modules[name].path.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "import_module":
                errors.add("Dynamic imports cannot bypass the repair core boundary")
        if errors:
            violations[modules[name].path.relative_to(ROOT).as_posix()] = sorted(errors)
    return {"harness_engine_boundaries": violations} if violations else {}


def check_architecture() -> dict[str, dict[str, list[str]]]:
    violations: dict[str, dict[str, list[str]]] = {}
    _merge(violations, check_rules())
    _merge(violations, _graph_checks())
    _merge(violations, _compatibility_import_checks())
    _merge(violations, _semantic_invariants())
    _merge(violations, _harness_control_checks())
    _merge(violations, _evaluation_worker_checks())
    _merge(violations, _task_record_checks())
    _merge(violations, _harness_layer_checks())
    _merge(violations, _harness_engine_checks())
    return violations


def main() -> int:
    global ROOT, SRC, RULES
    from dataclasses import replace
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--json", action="store_true", help="emit structured violations")
    args = parser.parse_args()
    target = args.root.resolve()
    RULES = tuple(replace(rule, root=target / rule.root.relative_to(ROOT)) for rule in RULES)
    ROOT, SRC = target, target / "src/chatcopilot"
    violations = check_architecture()
    if args.json:
        print(json.dumps({"violations": violations}, ensure_ascii=False, sort_keys=True))
        return 1 if violations else 0
    if not violations:
        modules = _production_modules()
        edges = {
            (record.name, reference.target)
            for record in modules.values()
            for reference in _import_references(record, modules)
            if reference.target is not None and reference.target != record.name
        }
        print(
            f"OK: architecture boundaries ({len(modules)} modules, "
            f"{len(edges)} static edges, 0 cycles)"
        )
        return 0
    for rule, files in violations.items():
        print(f"{rule}:")
        for file, imports in files.items():
            print(f"  {file}: {', '.join(imports)}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
