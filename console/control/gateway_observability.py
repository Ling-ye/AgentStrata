"""Instance-bound Console reads of configuration and persistent observations."""
from __future__ import annotations

from pathlib import Path
import time
from typing import Any

from chatcopilot.botspec.inspection import expected_configuration
from chatcopilot.botspec.provisioning import read_private_env_file
from chatcopilot.core.observability_redaction import (
    bound_observability_payload,
    collect_observability_secrets,
)
from chatcopilot.core.inspection import public_configuration
from chatcopilot.gateway.state_store import GatewayStateError
from chatcopilot.gateway.observation_queries import ObservationReader, RunFilter
from console.control.instances import BotInstance
from console.control.yaml_io import load_yaml_mapping_or_empty


def _context(inst: BotInstance) -> tuple[Path | None, dict[str, str]]:
    spec_path = Path(inst.bot_spec)
    config = load_yaml_mapping_or_empty(spec_path)
    gateway = config.get("gateway") or {}
    env_path = Path(inst.env_file) if inst.env_file else spec_path.parent / "local.env"
    try:
        values = read_private_env_file(env_path, allowed_parent=env_path.parent) if env_path.exists() or env_path.is_symlink() else {}
    except ValueError as exc:
        raise GatewayStateError("Instance environment is unavailable or unsafe") from exc
    key = str(gateway.get("state_root_env") or "CHATCOPILOT_GATEWAY_STATE_ROOT")
    value = values.get(key, "")
    if value and not Path(value).is_absolute():
        raise ValueError("Gateway state root must be absolute")
    return Path(value) if value else None, values


def _safe(inst: BotInstance, payload: Any) -> Any:
    if payload is None:
        return None
    result = bound_observability_payload(payload)
    safe = result.value
    if result.truncated and safe.get("state") == "available":
        safe["state"] = "truncated"
    return {**safe, "instance_id": inst.instance_id, "sanitization_truncated": result.truncated}


def state_root(inst: BotInstance) -> Path:
    root, _ = _context(inst)
    if root is None:
        raise ValueError("Gateway state root is not configured")
    return root


def reader(inst: BotInstance) -> ObservationReader:
    return ObservationReader(state_root(inst))


def snapshot(inst: BotInstance, run_id: str | None = None, filters: RunFilter | None = None) -> dict[str, Any] | None:
    if inst.runtime_kind != "gateway":
        raise ValueError("Instance does not use Gateway")
    queries = reader(inst)
    result = queries.detail(run_id) if run_id else queries.history(filters or RunFilter())
    return _safe(inst, result)


def event_page(inst: BotInstance, run_id: str, after: int, limit: int) -> dict[str, Any] | None:
    result = reader(inst).event_page(run_id, after=after, limit=limit)
    if result is None:
        return None
    _, page = result
    return _safe(inst, page)


def body(inst: BotInstance, run_id: str, body_id: str) -> dict[str, Any] | None:
    return _safe(inst, reader(inst).body(run_id, body_id))


def trace_record(inst: BotInstance, run_id: str, *, span_id: str = "", after: int = 0) -> dict[str, Any]:
    return reader(inst).trace_record(run_id, span_id=span_id, after=after)


def metrics(inst: BotInstance, filters: RunFilter) -> dict[str, Any]:
    return _safe(inst, reader(inst).metrics(filters))


def inspection(inst: BotInstance, *, run_id: str | None = None, event_seq: int | None = None) -> dict[str, Any]:
    if event_seq is not None and (not run_id or event_seq < 1):
        raise ValueError("A task and positive event sequence are required")
    root, values = _context(inst)
    errors = []
    try:
        if inst.read_only:
            current = expected_configuration(Path(inst.bot_spec), values, home=Path.home(), deployment_defaults=False)
        else:
            local_env = Path(inst.bot_spec).parent / "local.env"
            saved = read_private_env_file(local_env, allowed_parent=local_env.parent) if local_env.exists() or local_env.is_symlink() else values
            current = expected_configuration(Path(inst.bot_spec), saved, home=Path.home())
    except (ValueError, OSError, RuntimeError) as exc:
        current = None
        errors.append({"source": "current", "code": type(exc).__name__, "message": "实例配置读取或校验失败"})
    loaded = execution = None
    loaded_meta = None
    runtime_stopped = False
    try:
        if root is not None:
            queries = ObservationReader(root)
            if queries.indexed:
                loaded_meta = queries.loaded_metadata()
                runtime_status = queries.runtime_status()
                runtime_stopped = bool(loaded_meta and runtime_status.get("state") == "stopped"
                    and runtime_status.get("generation") == loaded_meta.get("generation")
                    and runtime_status.get("observed_at", 0) >= loaded_meta["observed_at"])
                if loaded_meta:
                    loaded = queries.configuration(loaded_meta["config_id"])
                if run_id:
                    execution = queries.execution_configuration(run_id, event_seq)
    except (OSError, GatewayStateError) as exc:
        loaded = None
        errors.append({"source": "loaded", "code": type(exc).__name__, "message": "运行快照读取失败"})
    stale = runtime_stopped or not loaded_meta or not 0 <= time.time() - loaded_meta["observed_at"] <= 15
    comparison, reason = configuration_comparison(current, loaded, stale=stale)
    return _safe(inst, public_configuration({"current": current, "loaded": loaded, "execution": execution,
        "loaded_meta": loaded_meta, "run_id": run_id, "errors": errors, "generated_at": time.time(),
        "sources": {"current": "botspec", "loaded": "runtime_projection", "execution": "task_record"},
        "pending_changes": comparison == "pending",
        "configuration_status": comparison, "configuration_status_reason": reason,
        "loaded_stale": stale,
    }, secrets=collect_observability_secrets(values)))


def configuration_comparison(current, loaded, *, stale: bool) -> tuple[str, str]:
    if not current or not loaded or stale:
        return "unknown", "运行快照缺失、过期或读取失败"
    source = loaded.get("source_revision", loaded.get("configuration_revision"))
    if not source or not loaded.get("environment_revision"):
        return "unknown", "运行快照没有可比较的配置版本"
    if source != current.get("configuration_revision"):
        return "pending", "BotSpec 或引用文件存在尚未加载的变更"
    if loaded.get("environment_revision_version") != current.get("environment_revision_version"):
        return "unknown", "运行快照的环境解析版本不可比较"
    if loaded["environment_revision"] != current.get("effective_environment_revision"):
        return "pending", "有效环境配置存在尚未加载的变更"
    if loaded.get("reference_revision") is None:
        return "unknown", "运行快照未记录完整的引用文件版本"
    if loaded["reference_revision"] != current.get("reference_revision"):
        return "pending", "上下文配置引用存在尚未加载的变更"
    if loaded.get("model_configuration_revision") != current.get("model_configuration_revision"):
        return "pending", "统一模型方案存在尚未加载的变更，请应用配置或重启"
    return "applied", "当前配置与服务上报配置一致"


def retained_task_images(inst: BotInstance, run_id: str) -> list[bytes]:
    return reader(inst).retained_task_images(run_id, inst.workspace_root)
