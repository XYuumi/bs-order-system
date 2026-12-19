"""供应商配置、协议转换和降级，所有上游请求均由内存传输处理。"""
import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from app.models import AiUsage, OperationLog, Setting
from app.services import ai_providers, ai_timeout
from app.services.ai_protocol import anthropic_payload
from app.services.docgen import ai, build_template_doc
from app.services.docgen.source_tech import source_technology
from app.services.settings_svc import get_settings_map

FIRST = dict(id="a", name="首选", protocol="openai", base_url="https://a.example/v1",
             key="private-1", model="custom/one", timeout=750, max_tokens=24576)
LAST = dict(id="b", name="备用", protocol="anthropic", base_url="https://b.example",
            key="private-2", model="model-b")
PATH = "/api/settings/ai-providers/"


@pytest.fixture(autouse=True)
def isolate(db, monkeypatch):
    monkeypatch.setattr(ai_providers, "assert_safe_url", lambda url: None)
    monkeypatch.setattr(ai, "assert_safe_url", lambda url: None)
    yield
    db.rollback()
    db.query(Setting).filter_by(key="ai_providers").delete()
    db.commit()


def transport(monkeypatch, handler):
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handler), **kw))


def save(client, rows):
    response = client.put("/api/settings", json={"ai_providers": rows})
    assert response.status_code == 200, response.text
    assert "private-" not in response.text
    return response.json()["settings"]["ai_providers"]


def test_admin_only_and_masking(admin_client, staff_client, agent_client, db):
    for client in (staff_client, agent_client):
        assert client.put("/api/settings", json={"ai_providers": [FIRST]}).status_code == 403
        for action in ("models", "test"):
            assert client.post(PATH + action, json=FIRST).status_code == 403
    a, b = save(admin_client, [FIRST, LAST])
    assert b["timeout"] == 600 and b["max_tokens"] == 16384
    assert a["key_set"] and "key" not in a
    assert "private-" not in admin_client.get("/api/settings").text
    assert "ai_providers" not in get_settings_map(db)
    assert not db.query(OperationLog).filter(OperationLog.detail.contains("private-")).count()
    save(admin_client, [b, dict(a, enabled=False)])
    db.rollback()
    assert ai.get_ai_config(db)["model"] == "model-b"
    assert ai.get_ai_config(db)["fallbacks"] == []
    assert [p["key"] for p in ai_providers.providers(db)] == ["private-2", "private-1"]
    for invalid in ([], [a, a], [dict(a, enabled=False)], [dict(a, timeout=0)],
                    [dict(a, max_tokens=-1)], [dict(a, base_url="https://new.example")],
                    [dict(a, protocol="anthropic")], [dict(a, key="") | {"id": "other"}]):
        assert admin_client.put("/api/settings", json={"ai_providers": invalid}).status_code == 400
    assert admin_client.post(PATH + "test", json=dict(b, base_url="https://new.example")).status_code == 400


def test_legacy_key_migration(db, admin_client):
    db.get(Setting, "deepseek_api_key").value = "private-old"
    db.commit()
    try:
        legacy, = admin_client.get("/api/settings").json()["settings"]["ai_providers"]
        assert legacy["protocol"] == "openai" and legacy["key_set"]
        save(admin_client, [LAST, legacy])
        db.rollback()
        assert ai.get_ai_config(db)["fallbacks"][0]["key"] == "private-old"
        assert not db.get(Setting, "deepseek_api_key").value
    finally:
        db.get(Setting, "deepseek_api_key").value = ""
        db.commit()


@pytest.mark.parametrize("failure", ["timeout", "rate_limit", "truncated", "missing", "invalid", "conflict"])
def test_document_fallback(monkeypatch, admin_client, order_factory, db, failure):
    save(admin_client, [FIRST, dict(FIRST, id="skip", enabled=False), LAST])
    title = "校园预约系统"
    oid = order_factory(title, tech_stack="FastAPI", requirement_notes="限制重复预约")["id"]
    calls = []
    good = build_template_doc(title, "FastAPI")

    def handle(req):
        calls.append(str(req.url))
        body = json.loads(req.content)
        if req.url.host == "a.example":
            assert req.headers["Authorization"] == "Bearer private-1"
            assert req.extensions["timeout"]["read"] == 750
            assert body["max_tokens"] == 24576 and body["model"] == "custom/one"
            if failure == "timeout":
                raise httpx.ReadTimeout("timeout")
            if failure == "rate_limit":
                return httpx.Response(429, text="private-1")
            content = {"missing": "{}", "invalid": "not json",
                       "conflict": json.dumps(build_template_doc(title, "Django"))}.get(failure, json.dumps(good))
            reason = "length" if failure == "truncated" else "stop"
            return httpx.Response(200, json={"choices": [{"message": {"content": content}, "finish_reason": reason}]})
        assert req.url.host == "b.example"
        assert req.headers["x-api-key"] == "private-2" and req.headers["anthropic-version"]
        assert "authorization" not in req.headers
        assert body["max_tokens"] == 16384 and body["model"] == "model-b"
        assert body["system"] == ai.SYSTEM_PROMPT and "response_format" not in body
        prompt = body["messages"][0]["content"][0]["text"]
        assert all(word in prompt for word in ["限制重复预约", "Taro.js", "FastAPI", "Element Plus", "纯爬虫"])
        return httpx.Response(200, json={"content": [{"type": "text", "text": json.dumps(good)}],
                                         "usage": {"input_tokens": 30, "output_tokens": 40}})
    transport(monkeypatch, handle)
    res = admin_client.post(f"/api/orders/{oid}/requirement/generate", json={"mode": "ai"})
    assert res.status_code == 200 and res.json()["source"] == "ai", res.text
    assert calls == ["https://a.example/v1/chat/completions", "https://b.example/v1/messages"]
    assert db.query(AiUsage).filter_by(model="model-b", order_id=oid).one().total_tokens == 70


def test_test_connection_has_no_fallback_and_generation_keeps_draft(admin_client, monkeypatch, order_factory):
    a, b = save(admin_client, [FIRST, LAST])
    oid = order_factory("原稿")["id"]
    path = f"/api/orders/{oid}/requirement"
    assert admin_client.post(path + "/generate", json={"mode": "template"}).status_code == 200
    before = admin_client.get(path).json()
    calls = []

    def handle(req):
        calls.append(req.url.host)
        return httpx.Response(503, text="private-1 private-2")
    transport(monkeypatch, handle)
    result = admin_client.post(PATH + "test", json=a)
    assert result.status_code == 502 and "private-" not in result.text and calls == ["a.example"]
    result = admin_client.post(path + "/generate", json={"mode": "ai"})
    assert result.status_code == 502 and "private-" not in result.text
    assert calls == ["a.example", "a.example", "b.example"]
    assert admin_client.get(path).json() == before


def test_models_and_test_before_saving(monkeypatch, admin_client):
    def handle(req):
        if req.method == "POST":
            assert req.url.path == "/v1/messages"
            return httpx.Response(200, json={"content": [{"type": "text", "text": "OK"}]})
        assert req.url.path == "/v1/models"
        if req.url.host == "a.example":
            assert req.headers["Authorization"] == "Bearer private-1"
            return httpx.Response(200, json={"data": [{"id": "manual-id"}]})
        assert req.headers["x-api-key"] == "private-2"
        if "after_id" in req.url.params:
            assert req.url.params["after_id"] == "first"
            return httpx.Response(200, json={"data": [{"id": "second"}]})
        return httpx.Response(200, json={"data": [{"id": "first"}], "has_more": True, "last_id": "first"})
    transport(monkeypatch, handle)
    for row, expected in [(FIRST, ["manual-id"]), (LAST, ["first", "second"])]:
        assert admin_client.post(PATH + "models", json=dict(row, model="")).json()["models"] == expected
    assert admin_client.post(PATH + "test", json=LAST).json()["ok"]
    assert admin_client.get("/api/settings").json()["settings"]["ai_providers"] == []


def test_anthropic_tool_roundtrip():
    fn = {"name": "lookup", "parameters": {"type": "object"}}
    data = {"model": "m", "max_tokens": 512, "tools": [{"function": fn}], "messages": [
        {"role": "user", "content": "查询"},
        {"role": "assistant", "tool_calls": [{"id": "t", "function": dict(fn, arguments="{}")}]},
        {"role": "tool", "tool_call_id": "t", "content": "完成"},
    ]}
    body = anthropic_payload(data)
    assert body["messages"][1]["content"][0]["type"] == "tool_use"
    assert body["messages"][2]["content"][0]["tool_use_id"] == "t"
    assert body["tools"][0]["input_schema"] == fn["parameters"]


def test_taro_alias():
    source = source_technology("前端：Taro.js")
    assert source.label and source.agrees_with_generation([["前端", "Taro", ""]], "")
    assert source.conflicts_with("uni-app")


def test_env_key_stays_out_of_database(db, admin_client, monkeypatch):
    monkeypatch.setattr(ai_providers.config, "DEEPSEEK_API_KEY", "private-env")
    legacy, = admin_client.get("/api/settings").json()["settings"]["ai_providers"]
    save(admin_client, [legacy, LAST])
    assert "private-env" not in db.get(Setting, "ai_providers").value
    monkeypatch.setattr(ai_providers.config, "DEEPSEEK_API_KEY", "private-rotated")
    assert ai.get_ai_config(db)["key"] == "private-rotated"
    monkeypatch.setattr(ai_providers.config, "DEEPSEEK_API_KEY", "")
    assert ai.get_ai_config(db)["key"] == "private-2"


@pytest.mark.parametrize("task", ["title", "revise", "parse"])
def test_content_validation_tries_backup(admin_client, db, monkeypatch, task):
    from app.services.ai_extra import analyze_title
    save(admin_client, [FIRST, LAST])
    contacted = []

    def handle(req):
        contacted.append(req.url.host)
        if req.url.host == "a.example":
            return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})
        prompt = json.loads(req.content)["messages"][0]["content"][0]["text"]
        if task != "parse":
            assert "Taro.js" in prompt and "FastAPI" in prompt
        answer = {"title": {"project_type": "program", "suggested_tech": "Taro.js + FastAPI"},
                  "revise": {"chapters": {"goal": {"paragraphs": ["修订后的目标"]}}},
                  "parse": {"labels": {"1": "goal"}}}[task]
        return httpx.Response(200, json={"content": [{"type": "text", "text": json.dumps(answer)}]})
    transport(monkeypatch, handle)
    if task == "title":
        assert analyze_title(db, "Python 小程序")["suggested_tech"] == "Taro.js + FastAPI"
    elif task == "revise":
        result = ai.revise_by_ai(db, build_template_doc("题目"), "修改目标", "题目", None)
        assert result["chapters"]["goal"]["paragraphs"] == ["修订后的目标"]
    else:
        assert ai.classify_lines_by_ai(db, "请实现借阅登记") == {1: "goal"}
    assert contacted == ["a.example", "b.example"]


def test_prompt_schema_is_valid_json():
    prompt = ai.SCHEMA_PROMPT.format(title="题目", tech="技术", tech_rule="", tech_guidance="", context_blocks="")
    schema = json.loads(prompt[prompt.index("{"):prompt.index("硬性要求")])
    assert set(schema["chapters"]) == set(ai.CHAPTER_ORDER)


def test_deadline_cancels_slow_generation_and_preserves_draft(admin_client, monkeypatch, order_factory):
    save(admin_client, [FIRST, LAST])
    path = f"/api/orders/{order_factory('保留原稿')['id']}/requirement"
    assert admin_client.post(path + "/generate", json={"mode": "template"}).status_code == 200
    before = admin_client.get(path).json()
    calls = []

    async def slow(req):
        calls.append(req.url.host)
        try:
            for _ in range(100):
                await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            calls.append("cancelled")
            raise
        return httpx.Response(500)

    transport(monkeypatch, slow)
    monkeypatch.setattr(ai_timeout, "AI_BUDGET_SECONDS", 0.5)
    result = admin_client.post(path + "/generate", json={"mode": "ai"})
    assert result.status_code == 502 and "总时限" in result.text
    assert calls == ["a.example", "cancelled"]
    assert admin_client.get(path).json() == before


def test_fallback_only_uses_remaining_time(admin_client, monkeypatch, order_factory):
    save(admin_client, [FIRST, LAST])
    oid = order_factory("时间测试")["id"]
    now, limits = [0], []
    monkeypatch.setattr(ai_timeout, "time", SimpleNamespace(monotonic=lambda: now[0]))

    def respond(req):
        limits.append(req.extensions["timeout"]["read"])
        now[0] += 500
        return httpx.Response(429)

    transport(monkeypatch, respond)
    monkeypatch.setattr(ai_timeout, "AI_BUDGET_SECONDS", 800)
    result = admin_client.post(f"/api/orders/{oid}/requirement/generate", json={"mode": "ai"})
    assert result.status_code == 502 and "总时限" in result.text
    assert limits == [750, 300]
    assert ai_timeout.check_budget() == 800


def test_compatibility_retries_share_provider_timeout(monkeypatch):
    calls = []

    async def respond(req):
        calls.append(req.url.host)
        if len(calls) == 1:
            return httpx.Response(400, text="temperature")
        await asyncio.sleep(3)
        return httpx.Response(200)

    transport(monkeypatch, respond)
    with ai_timeout.request_budget(), pytest.raises(httpx.TimeoutException):
        ai_timeout.run_upstream(0.2, ai._send_completion, "https://a.example", {}, {"temperature": 1}, False)
    assert calls == ["a.example", "a.example"]


@pytest.mark.parametrize("notes", ["", "小程序端预约实验设备，审批时再次校验时段冲突，支持领取归还。"])
def test_last_provider_repairs_missing_chapters_once(admin_client, db, monkeypatch, order_factory, notes):
    save(admin_client, [FIRST])
    title = "微信小程序实验室预约" if notes else "网络文本分析与用户画像研究"
    oid = order_factory(title, requirement_notes=notes)["id"]
    draft = build_template_doc(title)
    tech = draft["chapters"].pop("tech")
    draft["chapters"]["goal"]["paragraphs"] = ["原目标"]
    draft["chapters"]["database"]["tables"][0]["columns"] = []
    correction = build_template_doc(title)["chapters"]
    correction["tech"] = tech
    correction["goal"]["paragraphs"] = ["无关改写"]
    calls = []

    def handle(req):
        prompt = json.loads(req.content)["messages"][-1]["content"]
        assert title in prompt and (notes in prompt if notes else "由你按题目选型" in prompt)
        calls.append(prompt)
        content = draft if len(calls) == 1 else {"chapters": correction}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(content)}}]})

    transport(monkeypatch, handle)
    path = f"/api/orders/{oid}/requirement"
    res = admin_client.post(path + "/generate", json={"mode": "ai"})
    assert res.status_code == 200, res.text
    assert len(calls) == 2 and "本轮只补全以下章节：tech、database" in calls[1]
    assert "tables.1.columns" in calls[1]
    doc = res.json()["document"]
    assert set(doc["chapters"]) == set(ai.CHAPTER_ORDER)
    assert doc["chapters"]["goal"]["paragraphs"] == ["原目标"]
    assert doc["chapters"]["database"]["tables"][0]["columns"]
    assert db.query(AiUsage).filter_by(order_id=oid, scene="docgen_retry").count() == 1


def test_failed_repair_keeps_original_and_reports_safe_path(admin_client, monkeypatch, order_factory):
    save(admin_client, [FIRST])
    oid = order_factory("已有原稿")["id"]
    path = f"/api/orders/{oid}/requirement"
    assert admin_client.post(path + "/generate", json={"mode": "template"}).status_code == 200
    before = admin_client.get(path).json()
    draft = build_template_doc("已有原稿")
    draft["chapters"]["tech"]["stack_table"] = [["后端", {"private-1": 1}, ""]]
    calls = []

    def handle(req):
        calls.append(req.url.host)
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(draft)}}]})

    transport(monkeypatch, handle)
    result = admin_client.post(path + "/generate", json={"mode": "ai"})
    assert result.status_code == 502 and "八、技术架构" in result.text
    assert "stack_table.1.2" in result.text and "private-1" not in result.text
    assert calls == ["a.example", "a.example"]
    assert admin_client.get(path).json() == before


def test_equivalent_chapter_shapes_without_template_fill():
    parts = build_template_doc("设备预约")["chapters"]
    parts["goal"] = {"paragraphs": "核验归还设备"}
    parts["roles"] = [{"name": "教师", "points": ["领取设备"]}]
    parts["tech"]["stack_table"] = [["客户端", "小程序"], ["后端", "FastAPI", None], ["语言", "Python", 3]]
    parts["tech"]["structure"] = [["app", "预约模块"]]
    parts["database"]["tables"][0]["columns"] = [["device_id", "BIGINT"]]
    result = ai._validated_generation(parts, "设备预约", None)["chapters"]
    assert result["goal"]["paragraphs"] == ["核验归还设备"]
    assert result["roles"]["roles"] == parts["roles"]
    assert result["tech"]["structure"] == [{"dir": "app", "desc": "预约模块"}]
    assert result["tech"]["stack_table"] == [["客户端", "小程序", ""], ["后端", "FastAPI", ""], ["语言", "Python", "3"]]
    assert result["database"]["tables"][0]["columns"] == [["device_id", "BIGINT", ""]]


def test_repaired_tech_still_checked_against_order(monkeypatch):
    draft = build_template_doc("选型冲突")
    draft["chapters"].pop("tech")
    tech = build_template_doc("选型冲突")["chapters"]["tech"]
    tech["stack_table"] = [["后端", "Django", ""]]
    replies = iter([draft, {"chapters": {"tech": tech}}])
    monkeypatch.setattr(ai, "get_ai_config", lambda db: {"key": "test"})
    monkeypatch.setattr(ai, "_request", lambda *args, **kw: {"content": json.dumps(next(replies))})
    with pytest.raises(ai.AIGenerationError, match="冲突"):
        ai.generate_by_ai(None, "选型冲突", "FastAPI")


@pytest.mark.parametrize("finish", ["length", "max_tokens", "model_context_window_exceeded", "stop"])
def test_length_recovers_only_complete_chapters(admin_client, order_factory, monkeypatch, db, finish):
    save(admin_client, [FIRST])
    oid = order_factory("设备预约与借用", requirement_notes="审批时复查预约冲突")["id"]
    draft = build_template_doc("设备预约与借用")
    draft["chapters"]["goal"]["paragraphs"] = ['保留目标，包含括号 } 和 "database"']
    draft["chapters"]["tech"]["stack_table"] = [["后端", "FastAPI", ""]]
    database = draft["chapters"].pop("database")
    # 使用序列化后的完整前八章，再模拟字段说明在字符串中间断开。
    prefix = json.dumps({"chapters": draft["chapters"]}, ensure_ascii=False)[:-2]
    partial = prefix + ', "database":{"intro":"不要保留半章","tables":[{"name":"记录","columns":[["id","INT","未完成'
    calls = []

    def handle(req):
        body = json.loads(req.content)
        calls.append(body["messages"][-1]["content"])
        assert body["max_tokens"] == FIRST["max_tokens"]
        if len(calls) == 1:
            msg = partial
            if finish == "stop":
                msg = prefix + ', "database":{"intro":"不完整"'
        else:
            msg = json.dumps({"chapters": {"database": database, "goal": {"paragraphs": ["不得覆盖"]}}})
        return httpx.Response(200, json={"choices": [{"message": {"content": msg},
                                                     "finish_reason": finish if len(calls) == 1 else "stop"}]})

    transport(monkeypatch, handle)
    res = admin_client.post(f"/api/orders/{oid}/requirement/generate", json={"mode": "ai"})
    assert res.status_code == 200, res.text
    assert len(calls) == 2 and "本轮只补全以下章节：database。" in calls[1]
    assert "审批时复查预约冲突" in calls[1] and "不要保留半章" not in calls[1]
    chapters = res.json()["document"]["chapters"]
    assert chapters["goal"]["paragraphs"] == draft["chapters"]["goal"]["paragraphs"]
    assert chapters["database"]["tables"] == database["tables"]
    assert db.query(AiUsage).filter_by(order_id=oid).count() == 2


def test_length_with_no_usable_content_retries_only_once(monkeypatch, admin_client, order_factory):
    save(admin_client, [FIRST])
    oid = order_factory("保护原稿")["id"]
    path = f"/api/orders/{oid}/requirement"
    assert admin_client.post(path + "/generate", json={"mode": "template"}).status_code == 200
    before = admin_client.get(path).json()
    calls = []

    def handle(req):
        calls.append(json.loads(req.content)["messages"][-1]["content"])
        return httpx.Response(200, json={"choices": [{"message": {"content": None}, "finish_reason": "length"}]})

    transport(monkeypatch, handle)
    result = admin_client.post(path + "/generate", json={"mode": "ai"})
    assert result.status_code == 502 and "长度限制" in result.text
    assert len(calls) == 2 and "、".join(ai.CHAPTER_ORDER) in calls[1]
    assert admin_client.get(path).json() == before


def test_truncated_prefix_requires_both_closing_delimiter_and_valid_structure():
    partial = '{"chapters":{"roles":[],"scope":{"items":["保留"]},"goal":{"paragraphs":["半句'
    repair = ai._truncated_chapters(partial)
    assert repair.kept == {"scope": {"items": ["保留"]}}
    assert set(repair.invalid) == set(ai.CHAPTER_ORDER) - {"scope"}
