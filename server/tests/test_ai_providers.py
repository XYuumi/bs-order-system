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
