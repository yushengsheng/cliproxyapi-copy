"""Resolve Claude Desktop routes while keeping portable model names unchanged."""
from __future__ import annotations

import re


MODEL_ID_FIELD = "claude_model_id"
# CLIProxyAPI's verified catalog encoding and its inverse live in
# internal/client/claude/models/models.go. Other prefix spellings are not guessed.
_CATALOG_PREFIX = "claude-fable-5-dd-"
_FAMILIES = ("sonnet", "opus", "haiku", "fable", "mythos")
_FAMILY_ALIAS = re.compile(r"^(?:sonnet|opus|haiku|fable|mythos)(?:-[0-9.]+)?$")
# Verified in Claude Desktop 6.28899.6 and 7.37095.0 gateway model checks.
_OTHER_MODEL = re.compile(
    r"ark-code|astron|command-r|deepseek|doubao|gemini|gemma|glm|gpt|grok|hermes|hy3|kimi|lfm|"
    r"\bling\b|llama|longcat|mimo|minimax|mistral|mixtral|moonshot|nemotron|openai|phi-|qianfan|"
    r"qwen|tc-code|\bunic\b|yi-|stepfun|step-3|seed-|bytedance|hunyuan|granite|amazon\.nova|"
    r"nova-|devstral|ministral|ernie|codex|arcee|trinity|abab|phi[0-9]|\bk2\.|\bm2\.|jamba|"
    r"arctic|solar|mercury|zamba|kat-coder|\bds-|dpsk", re.ASCII)
_INVALID_METADATA = "Claude 桌面模型路由元数据格式不正确。"
_MISMATCHED_METADATA = "Claude 桌面模型路由与真实模型不匹配，请从后台重新获取模型。"


def _valid_id(value: object) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= 1024
            and not any(c.isspace() or ord(c) < 32 or ord(c) == 127
                        or 0xD800 <= ord(c) <= 0xDFFF for c in value))


def accepts_model_id(value: object) -> bool:
    """Whether the verified desktop gateway name check accepts this route."""
    if not _valid_id(value):
        return False
    name = value.lower()
    if _FAMILY_ALIAS.fullmatch(name):
        return True
    return (not _OTHER_MODEL.search(name)
            and any(part in name for part in ("claude", "anthropic", *_FAMILIES)))


def _encoded_id(native_id: str) -> str:
    return native_id if native_id.startswith("claude-") else _CATALOG_PREFIX + native_id[::-1]


def _catalog_native_id(route: str) -> str:
    if route.startswith(_CATALOG_PREFIX):
        native = route[len(_CATALOG_PREFIX):][::-1]
        return native if _valid_id(native) and _encoded_id(native) == route else ""
    return route


def catalog_mapping(native_ids, anthropic_rows) -> dict[str, str]:
    """Match actual server catalog routes by identity or verified reversible ID.

    Unrelated rows are ignored. Malformed or ambiguous catalogs raise ValueError
    with a fixed message suitable for a UI; inputs and native names are untouched.
    """
    if isinstance(native_ids, (str, bytes)):
        raise ValueError("真实模型目录格式不正确。")
    try:
        names = tuple(native_ids)
    except TypeError:
        raise ValueError("真实模型目录格式不正确。") from None
    if (len(names) > 2048 or any(not _valid_id(name) for name in names)
            or len(set(names)) != len(names)):
        raise ValueError("真实模型目录包含无效或重复的名称。")
    if not isinstance(anthropic_rows, (list, tuple)) or len(anthropic_rows) > 2048:
        raise ValueError("Claude 模型目录格式不正确。")
    known, seen, mapped = set(names), set(), {}
    for row in anthropic_rows:
        route = row.get("id") if isinstance(row, dict) else None
        if not _valid_id(route):
            raise ValueError("Claude 模型目录包含无效名称。")
        if route in seen:
            raise ValueError("Claude 模型目录包含重复或冲突的路由。")
        seen.add(route)
        native = _catalog_native_id(route)
        if native not in known or not accepts_model_id(route):
            continue
        if route in known and route != native:
            raise ValueError("Claude 模型目录包含重复或冲突的路由。")
        if native in mapped and mapped[native] != route:
            raise ValueError("Claude 模型目录包含重复或冲突的路由。")
        mapped[native] = route
    return mapped


def metadata_error(row: dict) -> str:
    """Validate an optional route against the row's unchanged native slug."""
    if not isinstance(row, dict):
        return _INVALID_METADATA
    if MODEL_ID_FIELD not in row:
        return ""
    native, route = row.get("slug"), row[MODEL_ID_FIELD]
    if not _valid_id(native) or not accepts_model_id(route):
        return _INVALID_METADATA
    if route != native and _catalog_native_id(route) != native:
        return _MISMATCHED_METADATA
    return ""


def resolve_model(row: dict) -> str:
    """Return the shared route for desktop config/probing, or empty if unusable."""
    if metadata_error(row):
        return ""
    if MODEL_ID_FIELD in row:
        return row[MODEL_ID_FIELD]
    native = row.get("slug")
    return native if accepts_model_id(native) else ""


def model_entry(row: dict) -> dict:
    """Build one desktop model entry, labeling compatibility routes truthfully."""
    route = resolve_model(row)
    if not route:
        raise ValueError("没有可用的 Claude 桌面模型路由。")
    context = row.get("context_window", 0)
    entry = {"name": route, "supports1m": type(context) is int and context >= 1000000}
    if entry["supports1m"]:
        entry["prefer1m"] = True
    if route != row["slug"]:
        entry["labelOverride"] = row["slug"]
    return entry
