"""订单审查回归，沿用测试库及临时文件夹，不依赖外部服务。"""
from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from helpers import ADMIN_PASSWORD

from app.constants import SOURCE_REQUIREMENT_MAX_CHARS
from app.models import Order, User
from app.routers.users import _validate_parent
from app.services.order_no import CUSTOM_SEQ_HIGH_MIN
from app.services.order_svc import user_allowed_project_types


def test_nonstandard_numbers_keep_counting_down(order_factory, db):
    ids = [order_factory(order_no=f"review-old-{n}")["id"] for n in range(4)]
    seqs = [db.get(Order, oid).seq for oid in ids]
    assert seqs == list(range(seqs[0], seqs[0] - 4, -1))
    assert min(seqs) >= CUSTOM_SEQ_HIGH_MIN
    db.rollback()
    auto = order_factory()
    assert db.get(Order, auto["id"]).seq < CUSTOM_SEQ_HIGH_MIN


def test_legacy_agent_scope_applies_to_api_files_and_orders(admin_client, agent_client, order_factory, db):
    program = order_factory("旧工种程序", agent_username="agent1", category="design")
    thesis = order_factory("旧工种论文", agent_username="agent1", category="thesis")
    upload = admin_client.post(
        f"/api/orders/{thesis['id']}/files", data={"category": "doc"},
        files={"file": ("note.txt", b"note", "text/plain")},
    )
    assert upload.status_code == 200, upload.text
    file_id = upload.json()["file"]["id"]
    headers = {"X-API-Key": agent_client.get("/api/me/api-key").json()["api_key"]}
    agent = db.query(User).filter_by(username="agent1").one()
    original = agent.api_categories
    try:
        agent.api_categories = "code, design"
        db.commit()
        assert agent_client.get(f"/api/v1/orders/{program['id']}", headers=headers).status_code == 200
        assert agent_client.get(f"/api/v1/orders/{thesis['id']}", headers=headers).status_code == 404
        assert agent_client.get(f"/api/v1/files/{file_id}/download", headers=headers).status_code == 404
        listed = agent_client.get("/api/v1/orders", params={"project_type": "thesis"}, headers=headers)
        assert listed.json()["total"] == 0
        assert agent_client.get(f"/api/files/{file_id}/download").status_code == 200
        invalid = admin_client.patch(f"/api/users/{agent.id}", json={"api_categories": ["unknown"]})
        assert invalid.status_code == 400
        db.rollback()
        db.refresh(agent)
        assert user_allowed_project_types(agent) == ["program"]
    finally:
        agent.api_categories = original
        db.commit()
    assert user_allowed_project_types(User(api_categories="unknown")) == []
    assert user_allowed_project_types(User(api_categories=None)) is None


def test_parent_validation_detects_long_cycles():
    chain = {n: User(id=n, parent_id=n + 1, role="agent", is_active=True) for n in range(1, 15)}
    chain[14].parent_id = 1
    db = SimpleNamespace(get=lambda model, key: chain[key])
    with pytest.raises(HTTPException, match="循环"):
        _validate_parent(db, chain[14], 1)


def test_preparse_rejects_overlong_input_without_truncating(admin_client):
    def parse(text):
        return admin_client.post(
            "/api/orders/parse-requirement-file",
            files={"file": ("需求.txt", text.encode(), "text/plain")},
        )

    text = "需" * SOURCE_REQUIREMENT_MAX_CHARS
    accepted = parse(text)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["text"] == text
    assert accepted.json()["truncated"] is False
    rejected = parse(text + "尾")
    assert rejected.status_code == 400
    assert "过长" in rejected.json()["detail"]


def test_preparse_rejects_invalid_word_document(admin_client):
    invalid = admin_client.post(
        "/api/orders/parse-requirement-file",
        files={"file": ("无效.docx", b"not a Word file", "application/octet-stream")},
    )
    assert invalid.status_code == 400


def test_override_price_rounds_consistently_and_keeps_agent_exception(admin_client, agent_client):
    created = agent_client.post("/api/orders", json={
        "title": "代理自填成交价", "quality_code": "white", "owner_price": 12.345,
    })
    assert created.status_code == 200, created.text
    order = created.json()["order"]
    url = f"/api/orders/{order['id']}"
    headers = {"X-Confirm-Password": ADMIN_PASSWORD}
    try:
        assert order["owner_price"] == 12.35
        assert "agent_price" not in order
        assert agent_client.patch(url, json={"owner_price": 99}).status_code == 403
        changed = admin_client.patch(url, json={"owner_price": 300.005}, headers=headers)
        assert changed.status_code == 200, changed.text
        assert changed.json()["order"]["owner_price"] == 300.01
        detail = admin_client.get(url).json()["order"]
        log = next(log for log in detail["logs"] if log["action"] == "order_update")
        assert log["detail"]["after"]["owner_price"] == 300.01
    finally:
        admin_client.delete(url, headers=headers)


def test_agent_can_edit_remark_without_overwriting_internal_materials(admin_client, agent_client, order_factory):
    order = order_factory(
        "保留内部需求", agent_username="agent1", source_requirement="内部原始资料",
        source_apply_mode="direct", requirement_notes="内部要点",
    )
    url = f"/api/orders/{order['id']}"
    for field in ("source_requirement", "source_apply_mode", "requirement_notes"):
        assert agent_client.patch(url, json={field: None}).status_code == 403
    assert agent_client.patch(url, json={"remark": "客户已确认"}).status_code == 200
    headers = {"X-API-Key": agent_client.get("/api/me/api-key").json()["api_key"]}
    for prefix, auth in (("/api", {}), ("/api/v1", headers)):
        uploaded = agent_client.post(
            f"{prefix}/orders/{order['id']}/requirement/upload", headers=auth,
            files={"file": ("需求.txt", "对外需求书".encode(), "text/plain")},
        )
        assert uploaded.status_code == 200, uploaded.text
    saved = admin_client.get(url).json()["order"]
    assert saved["remark"] == "客户已确认"
    for field in ("source_requirement", "source_apply_mode", "requirement_notes"):
        assert saved[field] == order[field]


def test_cancelled_order_keeps_history_but_leaves_performance(admin_client, order_factory):
    oid = order_factory("完成后取消")["id"]
    before = admin_client.get("/api/stats/overview").json()
    perf_before = admin_client.get("/api/stats/writer-perf").json()["totals"]
    url = f"/api/orders/{oid}"
    assert admin_client.patch(url, json={"assignee_username": "staff1"}).status_code == 200
    for status in ("completed", "cancelled"):
        assert admin_client.post(f"{url}/status", json={"status": status}).status_code == 200
    assert admin_client.get(url).json()["order"]["completed_at"] is not None
    assert admin_client.patch(url, json={"deadline": None}).status_code == 400
    after = admin_client.get("/api/stats/overview").json()
    assert after["kpis"]["week_completed"] == before["kpis"]["week_completed"]
    assert after["activity_daily"] == before["activity_daily"]
    assert after["cycle_dist"] == before["cycle_dist"]
    assert admin_client.get("/api/stats/writer-perf").json()["totals"] == perf_before


def test_settlement_includes_inactive_agent_but_excludes_direct_orders(admin_client, order_factory, db):
    params = {"month": date.today().strftime("%Y-%m")}
    before = admin_client.get("/api/stats/settlement", params=params).json()["totals"]
    direct = order_factory("自接结单")
    sourced = order_factory("代理售后", agent_username="agent2")
    for order, status in ((direct, "closed"), (sourced, "after_sale")):
        resp = admin_client.post(f"/api/orders/{order['id']}/status", json={"status": status})
        assert resp.status_code == 200, resp.text
    agent = db.query(User).filter_by(username="agent2").one()
    active = agent.is_active
    try:
        agent.is_active = False
        db.commit()
        data = admin_client.get("/api/stats/settlement", params=params).json()
        totals = data["totals"]
        assert totals["count"] == before["count"] + 1
        assert totals["own_total"] == pytest.approx(before["own_total"] + sourced["owner_price"])
        for field in ("own_total", "net", "paid", "received"):
            assert totals[field] == pytest.approx(sum(row[field] for row in data["agents"]))
    finally:
        agent.is_active = active
        db.commit()
