"""Conservative classification of explicit conversation-memory requests."""
from __future__ import annotations

import re

_SAVE = re.compile(
    r"(?:请)?记住|记下来|写入记忆|保存(?:下来|为偏好|到记忆)|以后按(?:这个|此|这条)",
    re.IGNORECASE,
)
_FORGET = re.compile(r"清空|删除|重置|忘掉|忘记", re.IGNORECASE)
_NEGATED = re.compile(
    r"(?:不要|别|无需|禁止|不能|不准|不想|不打算|不需要).{0,12}(?:清空|删除|重置|忘掉|忘记)",
    re.IGNORECASE,
)
_TARGETED = re.compile(r"记忆(?:里|中|中的|里的|关于)|(?:这|那|某|一)条|其中|部分|某个", re.IGNORECASE)
_ALL = re.compile(
    r"(?:清空|重置|删除|忘掉|忘记)(?:当前|本群|我的|全部|所有|整个|整份|的)*"
    r"(?:长期)?记忆(?:全部|所有)?|"
    r"(?:清空|重置|删除|忘掉|忘记)(?:全部|所有|整个|整份)(?:长期)?记忆",
    re.IGNORECASE,
)
_PERSONA = re.compile(
    r"(?:记住|保存).{0,20}(?:你以后就是|你以后是|你要扮演|人格|人设)",
    re.IGNORECASE,
)
_PERSONAL_MEMORY = re.compile(
    r"(?<!帮)(?<!替)(?<!给)(?<!为)(?<!告诉)(?<!提醒)我(?![们国方司校])|本人|"
    r"\b(?:my|mine|I)\b", re.IGNORECASE,
)
_DECLINES_SAVE = re.compile(r"(?:不要|不必|不用|别|无需|禁止)(?:再)?(?:帮我)?(?:记住|记下|保存|写入记忆)")
_RECALL_EPISODES = re.compile(
    r"上次|上回|那次|当时|之前|最近.{0,8}(?:进展|经历|做|完成|发生)|"
    r"\b(?:last time|last session|recent progress)\b", re.IGNORECASE,
)


def memory_scope_for_request(text: str, *, is_group: bool) -> str:
    """Select an audience for the authenticated speaker, never an identity."""
    if not is_group:
        return "user"
    # Bind a wipe to the object of the actual request, not a polite "我想…" or
    # a second audience mentioned afterwards (e.g. "清空本群记忆，保留我的记忆").
    wipe = _ALL.search(text)
    if wipe and classify_memory_intent(text) == "clear":
        return "group_member" if "我的" in wipe.group() else "group"
    save = _SAVE.search(text)
    target = text[save.end():].lstrip(" ：:，,") if save else text
    if not target or target.startswith(("这个变化", "这一点", "这件事")):
        target = text
    if not save and re.search(r"(?:本群|群)(?:的|共享|公共|长期)*记忆", target):
        return "group"
    return "group_member" if _PERSONAL_MEMORY.search(target) else "group"


def episode_topic(query: str) -> str | None:
    """Return None for normal retrieval, or the specific topic left after a recap cue."""
    if not _RECALL_EPISODES.search(query):
        return None
    topic = _RECALL_EPISODES.sub(" ", query.casefold())
    topic = re.sub(r"我们|我|本群|大家|做了什么|做过什么|聊了什么|发生了什么|有什么进展|"
                   r"还记得|记得|\b(?:what|did|we|i|do|happen)\b", " ", topic)
    return " ".join(re.findall(r"[\w]+", topic))


def declines_memory_save(text: str) -> bool:
    return bool(_DECLINES_SAVE.search(text))


def classify_memory_intent(text: str) -> str:
    """Return append, clear, targeted_forget, or none; ambiguous wipes stay none."""
    value = (text or "").strip()
    if not value:
        return "none"
    if _FORGET.search(value) and not _NEGATED.search(value):
        if _TARGETED.search(value):
            return "targeted_forget"
        if _ALL.search(value):
            return "clear"
    if _SAVE.search(value) and not _PERSONA.search(value) and not declines_memory_save(value):
        return "append"
    return "none"


__all__ = ["classify_memory_intent"]
