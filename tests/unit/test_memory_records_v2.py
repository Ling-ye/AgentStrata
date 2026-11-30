from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from chatcopilot.agent.memory.curator import MemoryCurator, eligible_for_auto_memory
from chatcopilot.agent.tools.builtin import memory_tools
from chatcopilot.agent.tools.executor import ToolExecutor
from chatcopilot.contracts import Role
from chatcopilot.contracts.agent import ToolFinished
from chatcopilot.contracts.workspace import WORKSPACE_SCOPE_GROUP_SHARED
from chatcopilot.core.memory_intent import classify_memory_intent
from chatcopilot.core.persistent_state import (
    FilesystemPersistentConversationState,
    PersistentStateSecurityError,
)
from chatcopilot.core.workspace_runtime import MiddlewareWorkspaceService, Workspace
from chatcopilot.middleware.acp.memory_receipt import classify_memory_receipt_requirement
from chatcopilot.middleware.acp.tool_permissions import build_permission_filter


def _state(root: Path, *, user: str = "u1", group: str = ""):
    workspace = (
        Workspace(
            root=root / f"group_{group}" / "shared",
            chat_kind="group", chat_id=group, user_id=user,
            scope=WORKSPACE_SCOPE_GROUP_SHARED,
        )
        if group else
        Workspace(root=root / f"p2p_{user}", chat_kind="p2p", chat_id=None, user_id=user)
    ).ensure()
    state = FilesystemPersistentConversationState(
        workspace_root=root, workspace=workspace, platform="qq"
    )
    return state, workspace


def _executor(root: Path, *, role: Role, user: str = "u1", group: str = ""):
    state, workspace = _state(root, user=user, group=group)
    service = MiddlewareWorkspaceService(
        workspace=workspace, workspace_root=root, platform_type="qq",
        persistent_state=state,
    )
    return ToolExecutor(
        tools=list(memory_tools.TOOLS),
        workspace_service=service,
        caller_role_hint=role.value,
        permission_filter=build_permission_filter(role, workspace),
    )


def test_explicit_intent_never_upgrades_negation_or_one_item_to_full_clear():
    assert classify_memory_intent("请记住天文是我的偏好，不要删除记忆") == "append"
    assert classify_memory_intent("忘掉记忆里关于园艺的那条") == "targeted_forget"
    assert classify_memory_intent("不要清空记忆") == "none"
    assert classify_memory_intent("清空全部长期记忆") == "clear"


def test_receipt_requires_operation_scope_and_request_binding():
    required = classify_memory_receipt_requirement(
        "请记住我偏好天文", caller_role="user"
    )
    assert required is not None
    good = {
        "action": "append", "scope": "user", "item_id": "abc",
        "version": 1, "content_sha256": "a" * 64, "request_bound": True,
    }
    assert required.matches(ToolFinished("append_memory", True, "", data={"data": good}))
    assert not required.matches(ToolFinished("append_memory", True, "", data={"data": {**good, "request_bound": False}}))
    assert not required.matches(ToolFinished("append_memory", True, "", data={"data": {**good, "scope": "group"}}))
    assert not required.matches(ToolFinished("clear_memory", True, "", data={"data": good}))


def test_records_are_scoped_searchable_and_versioned(tmp_path: Path):
    first, _ = _state(tmp_path, user="first")
    other, _ = _state(tmp_path, user="second")
    created = first.memory_append(text="我偏好的演示资料主题是天文", section="facts", source_turn="turn-1")
    assert created.created and len(created.content_sha256) == 64
    assert first.memory_search("天文")[0].item_id == created.item_id
    assert not other.memory_search("天文")
    assert "天文" in first.memory_context("演示资料主题")
    record = first.memory_update(created.item_id, text="我偏好的演示资料主题是园艺", expected_version=1)
    assert record.version == 2
    assert not first.memory_search("天文")
    assert first.memory_search("园艺")[0].item_id == created.item_id
    with pytest.raises(ValueError):
        first.memory_update(created.item_id, text="过期版本", expected_version=1)
    assert first.memory_delete(created.item_id, expected_version=2)
    assert not first.memory_search("园艺")
    assert first.memory_read(created.item_id).text == ""


def test_concurrent_first_write_and_unsafe_database_fail_closed(tmp_path: Path):
    state, _ = _state(tmp_path)
    with ThreadPoolExecutor(max_workers=5) as pool:
        list(pool.map(
            lambda number: state.memory_append(text=f"默认项目代号 {number}", section="decisions"),
            range(5),
        ))
    assert len(state.memory_search("项目代号", limit=10)) == 5
    path = next(tmp_path.glob(".conversation-state/persistent/memory/user/*/memory.db"))
    path.chmod(0o644)
    with pytest.raises(PersistentStateSecurityError):
        state.memory_search("项目代号")
    path.chmod(0o600)
    os.link(path, tmp_path / "other-hardlink")
    with pytest.raises(PersistentStateSecurityError):
        state.memory_search("项目代号")


class _Model:
    def __init__(self, items, *, fail=False):
        self.items = items
        self.fail = fail
        self.calls = 0

    def chat(self, **_kwargs):
        self.calls += 1
        if self.fail:
            raise TimeoutError("synthetic timeout")
        import json
        return SimpleNamespace(content=json.dumps({"items": self.items}, ensure_ascii=False))


def test_auto_memory_uses_exact_user_span_and_can_supersede(tmp_path: Path):
    state, _ = _state(tmp_path, group="g1")
    text = "本群默认项目代号是青杉"
    model = _Model([{"quote": text, "section": "decisions", "supersedes_id": ""}])
    curator = MemoryCurator(model)
    assert curator.process(state=state, user_text=text, source_turn="turn-1") == 1
    assert curator.process(state=state, user_text=text, source_turn="turn-1") == 0
    old = state.memory_search("青杉")[0]
    changed = "本群更正项目代号，改为溪石"
    model.items = [{"quote": changed, "section": "decisions", "supersedes_id": old.item_id}]
    assert curator.process(state=state, user_text=changed, source_turn="turn-2") == 1
    assert not state.memory_search("青杉")
    assert state.memory_read(old.item_id).status == "superseded"
    assert state.memory_search("溪石")


def test_auto_memory_rejects_inference_personal_group_and_model_failure(tmp_path: Path):
    state, _ = _state(tmp_path, group="g1")
    personal = "我偏好的项目代号是青杉"
    assert not eligible_for_auto_memory(personal, scope="group")
    model = _Model([{"quote": "本群默认密钥是 secret", "section": "decisions"}])
    curator = MemoryCurator(model)
    assert curator.process(
        state=state, user_text="本群默认先给结论", source_turn="turn-1"
    ) == 0
    assert curator.process(
        state=state, user_text="本群默认密码是 example-secret", source_turn="turn-2"
    ) == 0
    assert not state.memory_search("密钥")
    failing = MemoryCurator(_Model([], fail=True))
    assert failing.process(
        state=state, user_text="本群默认先给结论", source_turn="turn-3"
    ) == 0


def test_member_cannot_delete_owner_can_delete_unique_target(tmp_path: Path):
    owner = _executor(tmp_path, role=Role.OWNER, group="g1")
    member = _executor(tmp_path, role=Role.USER, user="u2", group="g1")
    saved = owner.execute(
        "append_memory", {"text": "本群项目代号是青杉"},
        request_text="请记住本群项目代号是青杉",
    )
    assert saved.ok
    item = saved.data["item_id"]
    args = {
        "action": "delete", "item_id": item, "query": "青杉", "expected_version": 1,
    }
    denied = member.execute(
        "manage_memory", args, request_text="忘掉记忆里关于青杉的那条"
    )
    assert not denied.ok
    deleted = owner.execute(
        "manage_memory", args, request_text="忘掉记忆里关于青杉的那条"
    )
    assert deleted.ok and deleted.data["request_bound"] is True
    assert len(deleted.data["content_sha256"]) == 64
    assert not owner.execute("read_memory", {"query": "青杉"}).data["has_memory"]


def test_explicit_write_rejects_unrelated_request_text(tmp_path: Path):
    executor = _executor(tmp_path, role=Role.USER)
    result = executor.execute(
        "append_memory", {"text": "额外的无关事实"},
        request_text="请记住我偏好天文。额外的无关事实",
    )
    assert not result.ok
    assert result.error_code == "memory_request_content_mismatch"
    assert not executor.execute("read_memory", {"query": "无关"}).data["has_memory"]


def test_legacy_archive_is_hash_verified_and_never_recalled(tmp_path: Path):
    from scripts.archive_legacy_memory import archive_legacy

    state, _ = _state(tmp_path)
    state.memory_append(text="新库事实", section="facts")
    db = next(tmp_path.glob(".conversation-state/persistent/memory/user/*/memory.db"))
    old = db.with_name("MEMORY.md")
    old.write_text("# Memory\n\n## facts\n- 2026-01-01 00:00 旧记忆\n", encoding="utf-8")
    old.chmod(0o600)
    preview = archive_legacy(tmp_path, apply=False)
    assert len(preview) == 1 and old.exists()
    applied = archive_legacy(tmp_path, apply=True)
    archived = old.with_name("MEMORY.md.archived")
    assert applied == preview
    assert archived.exists() and not old.exists()
    assert "旧记忆" in archived.read_text(encoding="utf-8")
    assert "旧记忆" not in state.memory_snapshot()
    assert "新库事实" in state.memory_snapshot()


def test_targeted_forget_returns_candidates_when_query_is_ambiguous(tmp_path: Path):
    owner = _executor(tmp_path, role=Role.OWNER, group="g1")
    first = owner.execute("append_memory", {"text": "本群项目代号是青杉"})
    owner.execute("append_memory", {"text": "本群青杉项目默认中文"})
    result = owner.execute(
        "manage_memory",
        {
            "action": "delete", "item_id": first.data["item_id"],
            "query": "青杉", "expected_version": 1,
        },
        request_text="忘掉记忆里关于青杉的那条",
    )
    assert not result.ok
    assert result.error_code == "memory_target_ambiguous"
    assert len(result.data["candidates"]) == 2
    assert owner.execute("read_memory", {"query": "青杉"}).data["has_memory"]


def test_whole_clear_removes_superseded_text_as_well(tmp_path: Path):
    state, _ = _state(tmp_path)
    old = state.memory_append(text="旧偏好是园艺", section="facts")
    state.memory_append(
        text="偏好改为天文", section="facts", origin="automatic",
        source_turn="turn-2", supersedes_id=old.item_id,
    )
    assert state.memory_read(old.item_id).text == "旧偏好是园艺"
    state.memory_clear()
    assert state.memory_snapshot() == ""
    assert state.memory_read(old.item_id).text == ""


def test_corrupt_memory_database_fails_without_exposing_path(tmp_path: Path):
    state, _ = _state(tmp_path)
    state.memory_append(text="稳定事实", section="facts")
    db = next(tmp_path.glob(".conversation-state/persistent/memory/user/*/memory.db"))
    db.write_bytes(b"not a SQLite database")
    with pytest.raises(RuntimeError, match="记忆存储不可用") as captured:
        state.memory_search("事实")
    assert str(db) not in str(captured.value)


def test_prompt_memory_projection_is_bounded(tmp_path: Path):
    state, _ = _state(tmp_path)
    for index in range(4):
        state.memory_append(text=f"固定决定{index}：" + "甲" * 2000, section="decisions")
    for index in range(5):
        state.memory_append(text=f"检索主题{index}：" + "乙" * 2000, section="facts")
    # Stable decisions and recall candidates are disjoint, so the fixture
    # exceeds the documented prompt budget regardless of UUID/time ordering.
    projected = state.memory_context("检索主题")
    assert len(projected) <= 12_000
    assert len(projected.splitlines()) == 5
    assert all(f"固定决定{index}：" in projected for index in range(4))
    assert "检索主题" in projected
    assert len(state.memory_snapshot()) > 12_000
    assert len(state.memory_search("", limit=100)) == 9


def test_owner_destructive_tools_require_current_trusted_request(tmp_path: Path):
    owner = _executor(tmp_path, role=Role.OWNER)
    saved = owner.execute("append_memory", {"text": "默认语言是中文"})
    assert saved.ok
    assert not owner.execute("clear_memory", {"confirm": True}).ok
    assert not owner.execute(
        "manage_memory",
        {
            "action": "delete", "item_id": saved.data["item_id"],
            "query": "中文", "expected_version": 1,
        },
    ).ok
    assert owner.execute("read_memory", {"query": "中文"}).data["has_memory"]


def test_rejected_secret_request_cannot_write_another_fragment(tmp_path: Path):
    executor = _executor(tmp_path, role=Role.USER)
    result = executor.execute(
        "append_memory",
        {"text": "我偏好中文"},
        request_text="记住 access_token=example-value 和我偏好中文",
    )
    assert not result.ok and result.error_code == "memory_content_rejected"
    assert not executor.execute("read_memory", {"query": "中文"}).data["has_memory"]


def test_memory_beyond_1000_entries_is_searchable_and_paginated_after_reopen(tmp_path):
    state, _ = _state(tmp_path)
    state.memory_append(text="初始化事实", section="facts")
    store = state._memory_store()
    with store._connection(write=True) as connection:
        for index in range(1000):
            connection.execute("INSERT INTO memory_items VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (f"seed-{index:04d}", f"星图目录条目{index:04d}", "facts", "u1", "seed", "explicit",
                 "2026-09-30T00:00:00+00:00", "2026-09-30T00:00:00+00:00", 1, "active", ""))
    text = "星图新增事实" + "甲" * 3000
    created = state.memory_append(text=text, section="facts")
    reopened, _ = _state(tmp_path)
    assert reopened.memory_read(created.item_id).text == text
    assert reopened.memory_search("星图新增事实")[0].item_id == created.item_id
    pages = [reopened.memory_search("目录条目", limit=100, offset=offset) for offset in range(0, 1000, 100)]
    identities = [item.item_id for page in pages for item in page]
    assert len(identities) == len(set(identities)) == 1000
    assert not reopened.memory_search("目录条目", offset=1000)
    with pytest.raises(ValueError):
        reopened.memory_append(text="甲" * 4001, section="facts")
    assert reopened.memory_snapshot(limit=5, offset=5) != reopened.memory_snapshot(limit=5)


def test_memory_context_uses_wider_bounded_projection(tmp_path):
    state, _ = _state(tmp_path)
    for index in range(8):
        state.memory_append(text=f"默认决定{index}：" + "甲" * 1800, section="decisions")
    projected = state.memory_context("默认决定")
    assert 4000 < len(projected) <= 12_000
    executor = _executor(tmp_path, role=Role.USER)
    first = executor.execute("read_memory", {"limit": 3})
    second = executor.execute("read_memory", {"limit": 3, "offset": first.data["next_offset"]})
    assert first.ok and second.ok
    assert {item["item_id"] for item in first.data["items"]}.isdisjoint(item["item_id"] for item in second.data["items"])


def test_member_memory_is_bound_to_both_group_and_speaker(tmp_path):
    alice = _executor(tmp_path, role=Role.USER, user="alice", group="reading")
    bob = _executor(tmp_path, role=Role.USER, user="bob", group="reading")
    shared = "本群默认周日讨论"
    assert alice.execute("append_memory", {"text": shared}, request_text=f"帮我记住{shared}").data["scope"] == "group"
    for executor, preference in ((alice, "我偏好短评"), (bob, "我偏好长评")):
        receipt = executor.execute("append_memory", {"text": preference}, request_text=f"请记住，{preference}")
        assert receipt.ok and receipt.data["scope"] == "group_member"
        required = classify_memory_receipt_requirement(f"请记住，{preference}", caller_role="user", is_group=True)
        assert required.matches(ToolFinished("append_memory", True, "", data={"data": receipt.data}))
    mine = alice.execute("read_memory", {}, request_text="我的记忆有哪些？").data["items"]
    assert [r["text"] for r in mine] == ["我偏好短评"]
    assert not bob.execute("read_memory", {"item_id": mine[0]["item_id"]}, request_text="我的记忆").ok
    for user, group, present, absent in (
        ("alice", "reading", ("短评", shared), ("长评",)), ("bob", "reading", ("长评", shared), ("短评",)),
        ("alice", "coding", (), ("短评", shared)), ("alice", "", (), ("短评", shared)),
    ):
        state, _ = _state(tmp_path, user=user, group=group)
        context = state.memory_context("偏好")
        assert all(value in context for value in present)
        assert all(value not in context for value in absent)


@pytest.mark.parametrize("group", ["", "reading"])
def test_grounded_episode_can_be_recalled_after_reopening(tmp_path, group):
    state, _ = _state(tmp_path, group=group)
    milestone = "我昨天完成了星图校准，最后采用双星定位"
    curator = MemoryCurator(_Model([{"section": "episodes", "quote": milestone}]))
    assert curator.process(state=state, user_text=milestone, source_turn="one") == 1
    assert curator.process(state=state, user_text=milestone, source_turn="one") == 0
    reopened, _ = _state(tmp_path, group=group)
    assert milestone not in reopened.memory_context("咖啡豆")
    assert milestone not in reopened.memory_context("我上次讨论咖啡豆了吗？")
    for query in ("星图最后用了什么方案？", "我上次做了什么？"):
        recalled = reopened.memory_context(query)
        assert milestone in recalled and "情景 · 记录于 " in recalled
    assert milestone not in _state(tmp_path, user="another", group=group)[0].memory_context("上次")
    # A fabricated quote, a question, or an explicit opt-out must not become an event.
    assert not curator.process(state=state, user_text="我参加了另外一场活动", source_turn="two")
    assert not curator.process(state=state, user_text=milestone + "吗？", source_turn="three")
    assert not curator.process(state=state, user_text="别记住，" + milestone, source_turn="four")
    newer = "我刚完成了星图发布"
    curator = MemoryCurator(_Model([{"section": "episodes", "quote": newer}]))
    assert curator.process(state=state, user_text=newer + "。接下来呢？", source_turn="five") == 1


def test_member_scope_enforces_public_content_policy_and_owner_clear_binding(tmp_path):
    owner = _executor(tmp_path, role=Role.OWNER, group="reading")
    personal = "我昨天完成了松树观测"
    args = {"text": personal, "section": "episodes"}
    assert owner.execute("append_memory", args, request_text=f"记住{personal}").ok
    assert not owner.execute("append_memory", args, request_text=f"不要记住{personal}").ok
    sensitive = "我的家庭住址只告诉你"
    assert not owner.execute("append_memory", {"text": sensitive}, request_text=f"记住{sensitive}").ok
    assert owner.execute("append_memory", {"text": "本群默认中文"}, request_text="记住本群默认中文").ok
    assert "本群默认中文" in owner.execute("read_memory", {}, request_text="我想查看本群记忆").summary
    assert not owner.execute("clear_memory", {"confirm": True}, request_text="我不想清空我的记忆").ok
    cleared = owner.execute("clear_memory", {"confirm": True}, request_text="我想清空本群记忆，保留我的记忆")
    assert cleared.ok and cleared.data["scope"] == "group"
    assert not owner.execute("read_memory", {}, request_text="本群记忆").data["has_memory"]
    assert personal in owner.execute("read_memory", {}, request_text="我的记忆").summary
    assert owner.execute("clear_memory", {"confirm": True}, request_text="清空我的记忆").data["scope"] == "group_member"
    assert not owner.execute("read_memory", {}, request_text="我的记忆").data["has_memory"]
