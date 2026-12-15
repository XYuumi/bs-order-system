"""管理员维护有序供应商列表。密钥只能按 ID、协议和原地址复用。"""
from __future__ import annotations

import json
from typing import Literal
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .. import config
from ..urlguard import assert_safe_url
from .settings_svc import get_setting, set_setting

STORE = "ai_providers"
DEFAULT_TIMEOUT = 600
DEFAULT_TOKENS = 16384


class Provider(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, strict=True)
    id: str = Field(default_factory=lambda: uuid4().hex, pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    name: str = Field(min_length=1, max_length=80)
    protocol: Literal["openai", "anthropic"]
    base_url: str = Field(min_length=1, max_length=500)
    model: str = Field(default="", max_length=256)
    key: str = Field(default="", max_length=2048, repr=False)
    timeout: int = Field(default=DEFAULT_TIMEOUT, ge=1, le=86400)
    max_tokens: int = Field(default=DEFAULT_TOKENS, ge=1, le=2147483647)
    enabled: bool = True


def providers(db) -> list[dict]:
    stored = get_setting(db, STORE)
    if stored:
        rows = json.loads(stored)
        for row in rows:
            if row.get("env_key"):
                row["key"] = config.DEEPSEEK_API_KEY
        return rows
    # 旧站点无须手动迁移。只有显式保存新列表后才切换配置来源。
    local_key = get_setting(db, "deepseek_api_key")
    key = local_key or config.DEEPSEEK_API_KEY
    if not key:
        return []
    try:
        timeout = int(get_setting(db, "deepseek_timeout") or config.DEEPSEEK_TIMEOUT)
    except ValueError:
        timeout = DEFAULT_TIMEOUT
    return [dict(id="legacy", name="DeepSeek", key=key, env_key=not local_key, protocol="openai", enabled=True,
                 base_url=(get_setting(db, "deepseek_base_url") or config.DEEPSEEK_BASE_URL).rstrip("/"),
                 model=get_setting(db, "deepseek_model") or config.DEEPSEEK_MODEL,
                 timeout=max(5, min(timeout, 86400)), max_tokens=DEFAULT_TOKENS)]


def public_providers(db) -> list[dict]:
    return [{k: v for k, v in row.items() if k not in ("key", "env_key")} | {"key_set": bool(row["key"])}
            for row in providers(db)]


def resolve_provider(data, saved: dict, *, listing=False) -> dict:
    try:
        p = Provider.model_validate(data)
    except ValidationError as exc:
        raise ValueError("请检查供应商名称、协议、地址、超时和输出上限") from exc
    p.base_url = p.base_url.rstrip("/")
    if not listing and not p.model:
        raise ValueError("请填写模型 ID")
    try:
        url = urlsplit(p.base_url)
        if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
                or url.password is not None or url.query or url.fragment or "\\" in p.base_url
                or any(c.isspace() for c in p.base_url)):
            raise ValueError
        _ = url.port
    except ValueError as exc:
        raise ValueError("请填写不含账号、查询参数或片段的 HTTP(S) 基础地址") from exc
    old = saved.get(p.id)
    unchanged = old and (old["protocol"], old["base_url"]) == (p.protocol, p.base_url)
    keep_env = not p.key and unchanged and old.get("env_key")
    if not p.key and unchanged:
        p.key = old["key"]
    if not p.key or not p.key.isascii() or not p.key.isprintable():
        raise ValueError("请填写有效的 API Key，更改地址或协议时需重新输入")
    if not unchanged:
        assert_safe_url(p.base_url)
    row = p.model_dump()
    if keep_env:
        row["env_key"] = True
    return row


def save_providers(db, data) -> None:
    if not isinstance(data, list):
        raise ValueError("供应商配置应为有序列表")
    saved = {p["id"]: p for p in providers(db)}
    rows = [resolve_provider(p, saved) for p in data]
    if len({p["id"] for p in rows}) != len(rows):
        raise ValueError("供应商 ID 重复")
    if not any(p["enabled"] for p in rows):
        raise ValueError("请至少启用一家供应商作为兜底")
    # 环境变量方式只保存引用，后续密钥轮换仍从运行环境读取。
    for row in rows:
        if row.get("env_key"):
            row.pop("key")
    value = json.dumps(rows, ensure_ascii=False)
    if len(value.encode()) > 65535:
        raise ValueError("供应商配置超过数据库单字段容量")
    set_setting(db, STORE, value)
    # 避免被替换的数据库旧密钥继续留在历史配置中。
    if get_setting(db, "deepseek_api_key"):
        set_setting(db, "deepseek_api_key", "")
