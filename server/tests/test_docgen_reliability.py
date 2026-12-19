"""v1.25.4 生成与导入回归。AI 响应由内存桩提供。"""
import json
import time
from threading import Event
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from app.database import SessionLocal
from app.models import Order, RequirementVersion
from app.routers import orders
from app.services import ai_quota, docgen
from app.services.docgen import ai
from test_requirement_import import NINE_CHAPTER_TEXT


def _model(monkeypatch, content, *, status=200, finish="stop"):
    monkeypatch.setattr(orders, "ai_available", lambda db: True)
    monkeypatch.setattr(ai, "get_ai_config", lambda db: dict(
        key="test", base_url="https://example.invalid", model="test", timeout=5))
    monkeypatch.setattr(ai, "assert_safe_url", lambda url: None)
    response = Mock(status_code=status, text="unavailable")
    response.json.return_value = {"choices": [{"message": {"content": content}, "finish_reason": finish}]}
    from unittest.mock import AsyncMock
    monkeypatch.setattr(ai, "_post_json", AsyncMock(return_value=response))


def _prevent_real_post(*args, **kwargs):
    raise AssertionError("禁止发出真实请求")


def _generate(client, oid, mode="auto"):
    return client.post(f"/api/orders/{oid}/requirement/generate", json={"mode": mode})


@pytest.mark.parametrize("case", ["503", "partial", "empty_stack", "length", "truncated"])
def test_invalid_ai_never_replaces_existing_order(case, admin_client, db, order_factory, monkeypatch):
    order = order_factory("保留客户已确认的原稿")
    oid = order["id"]
    assert _generate(admin_client, oid, "template").status_code == 200
    url = f"/api/orders/{oid}/requirement"
    original = admin_client.get(url).json()
    data = docgen.build_template_doc(order["title"], None)
    if case == "partial":
        del data["chapters"]["tech"]
    if case == "empty_stack":
        data["chapters"]["tech"]["stack_table"] = [["后端", "  ", ""]]
    text = json.dumps(data)
    _model(monkeypatch, text[:-1] if case == "truncated" else text,
           status=503 if case == "503" else 200, finish="length" if case == "length" else "stop")
    res = _generate(admin_client, oid)
    assert res.status_code == 502, res.text
    assert admin_client.get(url).json() == original
    assert db.get(Order, oid).tech_stack is None
    assert db.query(RequirementVersion).filter_by(order_id=oid).count() == 0


def test_complete_ai_result_can_fill_empty_stack(monkeypatch, admin_client, order_factory):
    order = order_factory("完整响应")
    data = docgen.build_template_doc(order["title"], None)
    data["chapters"]["tech"]["stack_table"] = [["后端框架", "FastAPI", ""]]
    _model(monkeypatch, json.dumps(data))
    res = _generate(admin_client, order["id"])
    assert res.status_code == 200, res.text
    assert res.json()["source"] == "ai"
    assert admin_client.get(f"/api/orders/{order['id']}").json()["order"]["tech_stack"] == "FastAPI"


def test_ai_cannot_overwrite_concurrent_change(monkeypatch, admin_client, order_factory):
    oid = order_factory("并发编辑测试")["id"]

    def edit_while_generating(*args, **kwargs):
        with SessionLocal() as other:
            other.get(Order, oid).tech_stack = "客户指定"
            other.commit()
        return docgen.build_template_doc("并发编辑测试", None)

    monkeypatch.setattr(orders, "ai_available", lambda db: True)
    monkeypatch.setattr(orders, "generate_by_ai", edit_while_generating)
    assert _generate(admin_client, oid).status_code == 409
    saved = admin_client.get(f"/api/orders/{oid}").json()["order"]
    assert saved["tech_stack"] == "客户指定" and not saved["has_requirement"]


def test_quota_only_applies_to_real_ai_paths(monkeypatch, admin_client, order_factory):
    def exhausted(*args):
        raise HTTPException(status_code=429, detail="额度耗尽")

    monkeypatch.setattr(ai_quota, "ensure_ai_quota", exhausted)
    monkeypatch.setattr(orders, "ai_available", lambda db: True)
    monkeypatch.setattr(ai, "ai_available", lambda db: True)
    record = order_factory("模板")
    assert _generate(admin_client, record["id"], "template").status_code == 200
    assert _generate(admin_client, record["id"]).status_code == 429
    original = order_factory("标准九章", source_requirement=NINE_CHAPTER_TEXT, source_apply_mode="direct")
    assert _generate(admin_client, original["id"]).json()["parser"] == "rules"
    loose = order_factory("非标", source_requirement="散文", source_apply_mode="direct")
    assert _generate(admin_client, loose["id"]).status_code == 429

    data = docgen.build_template_doc("系统九章", None)
    data["chapters"]["tech"]["stack_table"] = []
    text = json.dumps(data, ensure_ascii=False)
    pre = admin_client.post("/api/orders/parse-requirement-file",
                            files={"file": ("doc.txt", text.encode(), "text/plain")})
    assert pre.json()["is_system_json"] is True
    ours = order_factory("系统九章", source_requirement=text)
    imported = _generate(admin_client, ours["id"])
    assert imported.json()["document"]["chapters"]["tech"]["stack_table"] == []


def test_existing_draft_survives_unavailable_ai_or_failed_parse(admin_client, order_factory):
    for mode in ("reference", "direct"):
        oid = order_factory("保留旧稿", source_requirement="零散描述", source_apply_mode=mode)["id"]
        assert _generate(admin_client, oid, "template").status_code == 200
        assert _generate(admin_client, oid).status_code == 409
        assert admin_client.get(f"/api/orders/{oid}/requirement").json()["source"] == "template"


def test_uploads_share_local_import_and_preserve_short_requirements(admin_client, order_factory, monkeypatch):
    oid = order_factory("上传替换一致性")["id"]
    monkeypatch.setattr(ai, "ai_available", lambda db: True)
    monkeypatch.setattr(ai, "classify_lines_by_ai", _prevent_real_post)
    header = {"X-API-Key": admin_client.get("/api/me/api-key").json()["api_key"]}
    text = "一、项目目标\n实现校内借阅\n五、功能需求\n5.1 读者免押金\n5.2 借阅管理\n5.2.1 借书\n1. 提交申请"
    for prefix, auth, key in (("/api", {}, "document"), ("/api/v1", header, "requirement")):
        result = admin_client.post(f"{prefix}/orders/{oid}/requirement/upload", headers=auth,
                                   files={"file": ("doc.txt", text.encode(), "text/plain")})
        assert result.status_code == 200, result.text
        assert result.json()["parser"] == "raw"
        assert result.json()[key]["raw_text"] == text


@pytest.mark.parametrize("stack, backend, database", [
    ("FastAPI", "Django 5.2", "MySQL"),
    ("", "FastAPI", "PostgreSQL 16"),
    ("Flask + SQLite", "Flask", "MySQL"),
])
def test_explicit_stack_or_database_conflict_is_rejected(stack, backend, database):
    data = docgen.build_template_doc("预约管理", "SpringBoot + MySQL")
    data["chapters"]["tech"]["stack_table"] = [["后端框架", backend, ""], ["数据库", database, ""]]
    with pytest.raises(ai.AIGenerationError, match="冲突"):
        ai._validated_generation(data, "预约管理", stack)


def test_postgresql_aliases_agree():
    data = docgen.build_template_doc("预约管理", "FastAPI + PostgreSQL 16")
    assert ai._validated_generation(data, "预约管理", "FastAPI + Postgres")["chapters"]["tech"]


def _wait_result(client, url):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        result = client.get(url + "/generation").json()
        if result["state"] != "running":
            return result
        time.sleep(.05)
    pytest.fail("后台任务未结束")


def test_background_job_dedup_and_logs(monkeypatch, admin_client, agent_client, order_factory):
    oid = order_factory("测试异步任务", requirement_notes="不要写入日志的客户资料")["id"]
    url = f"/api/orders/{oid}/requirement"
    started, release = Event(), Event()
    calls = []

    def slow(db, *args, **kwargs):
        calls.append(1)
        started.set()
        assert release.wait(8)
        db.info["docgen_retry"] = "length"
        return docgen.build_template_doc("测试异步任务")

    monkeypatch.setattr(orders, "generate_by_ai", slow)
    monkeypatch.setattr(orders, "ai_available", lambda db: True)

    def trigger():
        return admin_client.post(url + "/generate?background=true", json={"mode": "ai"}).json()

    try:
        job = trigger()
        assert job["state"] == "running" and started.wait(4)
        assert admin_client.get(f"/api/orders/{oid}").json()["order"]["generation"]["job"] == job["job"]
        assert agent_client.get(url + "/generation").status_code == 403
        assert trigger()["job"] == job["job"]
        assert _generate(admin_client, oid, "ai").status_code == 409
    finally:
        release.set()
    assert _wait_result(admin_client, url)["state"] == "succeeded"
    assert len(calls) == 1 and admin_client.get(url).status_code == 200
    events = admin_client.get("/api/logs", params={"entity_id": oid}).json()["items"]
    events = [e for e in events if e["action"].startswith("requirement_generate")]
    assert [e["action"] for e in events] == ["requirement_generate", "requirement_generate_start"]
    assert all(e["detail"]["job"] == job["job"] and e["username"] == "admin" for e in events)
    assert events[0]["detail"]["seconds"] >= 0 and events[0]["detail"]["retry"] == "length"
    assert "不要写入日志" not in json.dumps(events, ensure_ascii=False)


@pytest.mark.parametrize("failure", ["length", "changed", "internal"])
def test_background_failure_does_not_overwrite_or_leak(monkeypatch, admin_client, order_factory, failure):
    oid = order_factory("任务失败保护")["id"]
    url = f"/api/orders/{oid}/requirement"
    assert _generate(admin_client, oid, "template").status_code == 200
    original = admin_client.get(url).json()

    def failed(db, *args, **kwargs):
        if failure == "length":
            raise ai.TruncatedGeneration("private-key")
        if failure == "internal":
            raise ValueError("private-key")
        with SessionLocal() as other:
            other.get(Order, oid).tech_stack = "人工更新"
            other.commit()
        return docgen.build_template_doc("不应保存")

    monkeypatch.setattr(orders, "generate_by_ai", failed)
    monkeypatch.setattr(orders, "ai_available", lambda db: True)
    job = admin_client.post(url + "/generate?background=true", json={"mode": "ai"}).json()
    state = _wait_result(admin_client, url)
    assert state["state"] == "failed" and job["job"] == state["job"]
    assert "private-key" not in state["error"]
    if failure == "changed":
        assert "变化" in state["error"]
    assert admin_client.get(url).json() == original
    item = admin_client.get(f"/api/orders/{oid}").json()["order"]
    assert item["logs"][0]["action"] == "requirement_generate_failed"
    assert "private-key" not in json.dumps(item["logs"])
    if failure == "changed":
        assert item["tech_stack"] == "人工更新"
