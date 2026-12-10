"""上传需求书「解析原文 / 参考生成」两种应用方式的回归测试。

「解析原文」（source_apply_mode=direct）：把上传的原文整理成九章结构，文字不改写——
标准九章文档按规则解析；格式有出入的由 AI 辅助归类；都不行时按原文展示。
"""
from __future__ import annotations

import json

from helpers import ADMIN_PASSWORD
from test_requirement_import import LOOSE_LABELS, LOOSE_TEXT

PLAIN_TEXT = """养老院管理系统需求书

一、项目目标
建设一套养老院管理系统，实现老人档案、入住登记、护理排班、费用结算的线上管理。

二、功能需求
1. 老人档案管理：登记基本信息、健康状况、联系人。
2. 入住管理：办理入住、退住，记录床位。
3. 护理排班：按周排班，自动提醒。
"""


def _make_order(admin_client, **extra):
    resp = admin_client.post("/api/orders", json={
        "title": "需求书应用方式测试", "quality_code": "white", "project_type": "thesis_program",
        **extra,
    })
    assert resp.status_code == 200, resp.text
    return resp.json()["order"]


def _patch_ai(monkeypatch, *, available, classify=None):
    """测试里不调用真实的 DeepSeek：按需伪装「AI 是否可用」与「逐行归类」的结果。

    路由模块按名导入了 ai_available，所以要连同路由模块里的引用一起替换。
    """
    from app.routers import orders as orders_router
    from app.services.docgen import ai

    monkeypatch.setattr(ai, "ai_available", lambda db: available)
    monkeypatch.setattr(orders_router, "ai_available", lambda db: available)
    if classify is not None:
        monkeypatch.setattr(ai, "classify_lines_by_ai", classify)


class TestParseSource:
    def test_parse_plain_text_without_ai_keeps_raw_text(self, admin_client, monkeypatch):
        """不是九章格式的普通文本 + 没配置 AI：解析不成九章，按原文展示，一字不改。"""
        _patch_ai(monkeypatch, available=False)
        order = _make_order(admin_client, source_requirement=PLAIN_TEXT, source_apply_mode="direct")
        assert order["source_apply_mode"] == "direct"

        resp = admin_client.post(f"/api/orders/{order['id']}/requirement/generate", json={"mode": "auto"})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["source"] == "manual"
        assert "无法解析成九章" in (data["note"] or "") and "未配置 AI" in data["note"]
        doc = data["document"]
        assert doc["mode"] == "raw"
        # 建单入参会 strip 首尾空白（既有行为），除此之外逐字保留
        assert doc["raw_text"] == PLAIN_TEXT.strip()
        assert "chapters" not in doc                   # 没有被结构化改写

        # 下载 Word 正常（原文渲染分支）
        dl = admin_client.get(f"/api/orders/{order['id']}/requirement/docx")
        assert dl.status_code == 200
        assert dl.content[:2] == b"PK"  # docx 是 zip 包

        admin_client.delete(f"/api/orders/{order['id']}", headers={"X-Confirm-Password": ADMIN_PASSWORD})

    def test_parse_loose_text_with_ai_assist(self, admin_client, monkeypatch, db):
        """格式与九章有出入的原文 + 已配置 AI：AI 只给每行打归类标签，结果整理成九章，文字不改写。"""
        from app.models import OperationLog

        calls = []

        def fake_classify(db_, text, *, title="", order_id=None, user_id=None):
            calls.append((title, order_id))
            return dict(LOOSE_LABELS)

        _patch_ai(monkeypatch, available=True, classify=fake_classify)
        order = _make_order(admin_client, source_requirement=LOOSE_TEXT, source_apply_mode="direct")

        resp = admin_client.post(f"/api/orders/{order['id']}/requirement/generate", json={"mode": "auto"})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["source"] == "manual" and data["parser"] == "ai"
        assert "AI 辅助归类" in (data["note"] or "")
        assert calls == [("需求书应用方式测试", order["id"])]  # 归类的是上传的原文，带上订单号记账
        doc = data["document"]
        assert doc["mode"] == "ai_imported" and "raw_text" not in doc
        assert list(doc["chapters"]) == [
            "goal", "scope", "roles", "scenarios", "functions", "rules", "data_scope", "tech", "database",
        ]
        assert [(r["name"], r["points"]) for r in doc["chapters"]["roles"]["roles"]] == [
            ("学生", ["浏览活动并报名参加。"]),
            ("社团负责人", ["发布活动、审核报名、组织签到。"]),
            ("团委教师", ["审核场地申请，查看全校活动统计。"]),
        ]
        assert doc["chapters"]["rules"]["items"] == ["系统响应时间不超过 2 秒。", "支持同时 200 人在线。"]
        assert doc["chapters"]["tech"]["stack_table"] == [["后端", "Spring Boot", "3.2"], ["前端", "Vue", "3.4"]]
        assert doc["chapters"]["database"]["tables"] == []  # 原文没有的内容不编造

        # 页面读到的与生成时一致；下载 Word 走九章渲染分支
        got = admin_client.get(f"/api/orders/{order['id']}/requirement")
        assert got.status_code == 200 and got.json()["document"] == doc
        dl = admin_client.get(f"/api/orders/{order['id']}/requirement/docx")
        assert dl.status_code == 200 and dl.content[:2] == b"PK"

        # 操作日志记下这次用的是哪种解析方式，便于事后排查
        db.expire_all()
        entry = (db.query(OperationLog)
                 .filter(OperationLog.entity_type == "order", OperationLog.entity_id == order["id"],
                         OperationLog.action == "requirement_generate")
                 .order_by(OperationLog.id.desc()).first())
        detail = json.loads(entry.detail)
        assert detail["source"] == "manual" and detail["parser"] == "ai"

        admin_client.delete(f"/api/orders/{order['id']}", headers={"X-Confirm-Password": ADMIN_PASSWORD})

    def test_parse_ai_failure_keeps_raw_text(self, admin_client, monkeypatch):
        """AI 调用失败：不影响拿到需求书——按原文展示，并在说明里写明原因。"""
        from app.services.docgen.ai import AIGenerationError

        def broken(db, text, **kwargs):
            raise AIGenerationError("DeepSeek 返回 500")

        _patch_ai(monkeypatch, available=True, classify=broken)
        order = _make_order(admin_client, source_requirement=LOOSE_TEXT, source_apply_mode="direct")

        resp = admin_client.post(f"/api/orders/{order['id']}/requirement/generate", json={"mode": "auto"})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["source"] == "manual" and data["parser"] == "raw"
        assert "AI 解析失败" in (data["note"] or "")
        doc = data["document"]
        assert doc["mode"] == "raw" and doc["raw_text"] == LOOSE_TEXT.strip()  # 建单入参 strip 首尾空白

        admin_client.delete(f"/api/orders/{order['id']}", headers={"X-Confirm-Password": ADMIN_PASSWORD})

    def test_parse_nine_chapter_doc_uses_rules_without_ai(self, admin_client, monkeypatch):
        """原文本身就是九章格式（Word 提取文本）：按规则解析，不调 AI。"""
        from test_requirement_import import NINE_CHAPTER_TEXT

        def must_not_call(db, text, **kwargs):
            raise AssertionError("标准九章文档应由规则解析，不应调用 AI")

        _patch_ai(monkeypatch, available=True, classify=must_not_call)
        order = _make_order(admin_client, source_requirement=NINE_CHAPTER_TEXT, source_apply_mode="direct")
        resp = admin_client.post(f"/api/orders/{order['id']}/requirement/generate", json={"mode": "auto"})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["source"] == "manual" and data["parser"] == "rules"
        assert "九章结构解析" in (data["note"] or "")
        doc = data["document"]
        assert doc["mode"] == "imported" and "raw_text" not in doc
        assert list(doc["chapters"]) == [
            "goal", "scope", "roles", "scenarios", "functions", "rules", "data_scope", "tech", "database",
        ]
        assert doc["chapters"]["roles"]["roles"][1]["name"] == "图书管理员"
        assert doc["chapters"]["database"]["tables"][0]["name"] == "图书表（book）"

        admin_client.delete(f"/api/orders/{order['id']}", headers={"X-Confirm-Password": ADMIN_PASSWORD})

    def test_parse_our_json_still_structured(self, admin_client, monkeypatch):
        """本系统九章 JSON：按结构化导入，内容不变。"""
        from app.services.docgen import build_template_doc

        def must_not_call(db, text, **kwargs):
            raise AssertionError("本系统格式不应调用 AI")

        _patch_ai(monkeypatch, available=True, classify=must_not_call)
        ours = build_template_doc("基于SpringBoot的图书管理系统", "SpringBoot+Vue3")
        order = _make_order(
            admin_client,
            source_requirement=json.dumps(ours, ensure_ascii=False),
            source_apply_mode="direct",
        )
        resp = admin_client.post(f"/api/orders/{order['id']}/requirement/generate", json={"mode": "auto"})
        assert resp.status_code == 200, resp.text
        doc = resp.json()["document"]
        assert doc.get("mode") != "raw"
        assert "chapters" in doc
        assert doc["chapters"]["goal"]["paragraphs"] == ours["chapters"]["goal"]["paragraphs"]

        admin_client.delete(f"/api/orders/{order['id']}", headers={"X-Confirm-Password": ADMIN_PASSWORD})

    def test_imported_doc_survives_edit_save(self, admin_client):
        """按九章解析的需求书在编辑器里保存：技术选型、项目结构、数据库表原样保留。"""
        from test_requirement_import import NINE_CHAPTER_TEXT

        order = _make_order(
            admin_client, source_requirement=NINE_CHAPTER_TEXT, source_apply_mode="direct",
        )
        doc = admin_client.post(
            f"/api/orders/{order['id']}/requirement/generate", json={"mode": "auto"},
        ).json()["document"]
        resp = admin_client.put(f"/api/orders/{order['id']}/requirement", json={"document": doc})
        assert resp.status_code == 200, resp.text
        saved = resp.json()["document"]
        for key in ("tech", "database"):
            for field in ("intro", "stack_table", "structure", "tables"):
                assert saved["chapters"][key].get(field) == doc["chapters"][key].get(field)

        admin_client.delete(f"/api/orders/{order['id']}", headers={"X-Confirm-Password": ADMIN_PASSWORD})

    def test_parse_file_flags_nine_chapter_doc_as_importable(self, admin_client, monkeypatch):
        """建单前解析：九章格式的 Word/TXT 标记为「格式匹配，可直接导入」；其他文档看 AI 是否可用。"""
        from test_requirement_import import NINE_CHAPTER_TEXT

        resp = admin_client.post(
            "/api/orders/parse-requirement-file",
            files={"file": ("需求书.txt", NINE_CHAPTER_TEXT.encode("utf-8"), "text/plain")},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["format_matched"] is True and resp.json()["ai_ready"] is False
        assert "九章" in resp.json()["message"]

        plain = admin_client.post(
            "/api/orders/parse-requirement-file",
            files={"file": ("需求.txt", PLAIN_TEXT.encode("utf-8"), "text/plain")},
        )
        assert plain.json()["format_matched"] is False and plain.json()["ai_ready"] is False
        assert "按原文展示" in plain.json()["message"]  # 测试环境未配置 AI
        _patch_ai(monkeypatch, available=True)
        again = admin_client.post(
            "/api/orders/parse-requirement-file",
            files={"file": ("需求.txt", PLAIN_TEXT.encode("utf-8"), "text/plain")},
        )
        assert again.json()["ai_ready"] is True and "AI 辅助整理成九章" in again.json()["message"]


class TestApplyMode:
    def test_reference_mode_keeps_old_behavior(self, admin_client):
        """参考模式（默认）：AI 未配置时走模板生成，不会把原文直接当需求书。"""
        order = _make_order(admin_client, source_requirement=PLAIN_TEXT)  # 不传 mode = reference
        assert order["source_apply_mode"] == "reference"
        resp = admin_client.post(f"/api/orders/{order['id']}/requirement/generate", json={"mode": "auto"})
        assert resp.status_code == 200, resp.text
        doc = resp.json()["document"]
        assert doc.get("mode") != "raw"
        assert "chapters" in doc

        admin_client.delete(f"/api/orders/{order['id']}", headers={"X-Confirm-Password": ADMIN_PASSWORD})

    def test_direct_mode_explicit_template_still_template(self, admin_client):
        """解析原文模式下显式点「纯模板生成」：尊重用户显式选择，生成模板。"""
        order = _make_order(
            admin_client, source_requirement=PLAIN_TEXT, source_apply_mode="direct",
        )
        resp = admin_client.post(f"/api/orders/{order['id']}/requirement/generate", json={"mode": "template"})
        assert resp.status_code == 200, resp.text
        doc = resp.json()["document"]
        assert doc.get("mode") != "raw"
        assert "chapters" in doc

        admin_client.delete(f"/api/orders/{order['id']}", headers={"X-Confirm-Password": ADMIN_PASSWORD})

    def test_update_apply_mode(self, admin_client):
        """编辑订单可切换应用方式（参考 ↔ 解析原文）。"""
        order = _make_order(admin_client, source_requirement=PLAIN_TEXT)
        resp = admin_client.patch(
            f"/api/orders/{order['id']}", json={"source_apply_mode": "direct"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["order"]["source_apply_mode"] == "direct"

        admin_client.delete(f"/api/orders/{order['id']}", headers={"X-Confirm-Password": ADMIN_PASSWORD})

    def test_raw_doc_edit_preserves_content(self, admin_client):
        """按原文展示的需求书编辑保存：normalize 不补模板不改写，原文保持。"""
        order = _make_order(
            admin_client, source_requirement=PLAIN_TEXT, source_apply_mode="direct",
        )
        admin_client.post(f"/api/orders/{order['id']}/requirement/generate", json={"mode": "auto"})

        edited = {"title": "手工改标题的需求书", "mode": "raw", "raw_text": PLAIN_TEXT + "\n附则：解释权归平台。"}
        resp = admin_client.put(f"/api/orders/{order['id']}/requirement", json={"document": edited})
        assert resp.status_code == 200, resp.text
        doc = resp.json()["document"]
        assert doc["mode"] == "raw"
        assert doc["raw_text"].endswith("解释权归平台。")
        assert "chapters" not in doc

        admin_client.delete(f"/api/orders/{order['id']}", headers={"X-Confirm-Password": ADMIN_PASSWORD})

    def test_raw_doc_diff(self, admin_client):
        """原文模式的历史版本对比：给出全文差异，而不是误报“完全一致”。"""
        from app.services.docgen import build_raw_doc
        from app.services.reqdiff import diff_documents

        old_doc = build_raw_doc("题目", "第一版原文\n功能A")
        new_doc = build_raw_doc("题目", "第一版原文\n功能B")
        diffs = diff_documents(old_doc, new_doc)
        assert len(diffs) == 1
        assert diffs[0]["kind"] == "changed"
        assert "功能A" in diffs[0]["old"]
        assert "功能B" in diffs[0]["new"]
        # 相同原文 → 无差异
        assert diff_documents(old_doc, build_raw_doc("题目", "第一版原文\n功能A")) == []
