from __future__ import annotations

import json

import httpx
import pytest

from app.services import ai_extra
from app.services.docgen import ai

TITLE = "基于 Spring Boot 的预约系统设计与实现"
ANALYSIS = {
    "project_type": "thesis_program",
    "project_type_reason": "包含系统设计与实现",
    "suggested_tech": "Spring Boot + Vue + MySQL",
    "difficulty": "中等",
    "suggested_quality": "green",
    "keywords": ["预约系统", "Spring Boot"],
}


@pytest.mark.parametrize("payload, expected", [
    (json.dumps(ANALYSIS, ensure_ascii=False), ANALYSIS),
    (f"```JSON\r\n{json.dumps(ANALYSIS, ensure_ascii=False)}\r\n```", ANALYSIS),
    ('{"project_type": "thesis"}', {"project_type": "thesis"}),
])
def test_title_analysis_accepts_json_suggestions(admin_client, monkeypatch, payload, expected):
    monkeypatch.setattr(ai_extra, "_chat", lambda *args, **kwargs: payload)

    response = admin_client.post("/api/orders/ai/analyze-title", json={"title": TITLE})

    assert response.status_code == 200, response.text
    assert response.json() == {"analysis": expected}


@pytest.mark.parametrize("payload", [
    "分析失败，请重试",
    "```json",
    '```json\n{"project_type":"program"}',
    "null",
    '[{"project_type":"program"}]',
    "{}",
    '{"project_type":"code"}',
    '{"project_type":["program"]}',
    '{"project_type":"program","score":NaN}',
    '{"project_type":"program","suggested_tech":["Vue"]}',
    '{"project_type":"program","keywords":[1]}',
    json.dumps({"project_type": "program", "suggested_tech": "x" * 101}),
])
def test_title_analysis_rejects_invalid_suggestions(admin_client, monkeypatch, payload):
    monkeypatch.setattr(ai_extra, "_chat", lambda *args, **kwargs: payload)

    response = admin_client.post("/api/orders/ai/analyze-title", json={"title": TITLE})

    assert response.status_code == 502, response.text
    assert "AI 题目分析" in response.json()["detail"]


@pytest.mark.parametrize("body", [
    "upstream error page",
    '{"choices": null}',
    '{"choices":[{"message":{"content":null}}]}',
])
def test_title_analysis_rejects_bad_provider_response(admin_client, monkeypatch, body):
    client_type = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=body))
    monkeypatch.setattr(ai.httpx, "AsyncClient", lambda **kwargs: client_type(transport=transport, **kwargs))
    monkeypatch.setattr(ai, "assert_safe_url", lambda url: None)
    monkeypatch.setattr(ai, "get_ai_config", lambda db: {
        "key": "test-key", "base_url": "https://example.test", "model": "test", "timeout": 1,
    })

    response = admin_client.post("/api/orders/ai/analyze-title", json={"title": TITLE})

    assert response.status_code == 502, response.text
    assert "响应" in response.json()["detail"]
