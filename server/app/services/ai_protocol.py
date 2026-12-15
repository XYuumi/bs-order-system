"""将内部 Chat Completions 消息与 Anthropic Messages 请求、响应相互转换。"""
from __future__ import annotations

import json
from urllib.parse import urlsplit


def endpoint(p: dict, *, models=False) -> tuple[str, dict]:
    base = p["base_url"].rstrip("/")
    anthropic = p.get("protocol") == "anthropic"
    path = "/messages" if anthropic else "/chat/completions"
    if base.endswith(path):
        base = base[:-len(path)]
    elif not urlsplit(base).path and (anthropic or urlsplit(base).hostname == "api.openai.com"):
        base += "/v1"
    headers = {"Content-Type": "application/json"}
    if anthropic:
        headers.update({"x-api-key": p["key"], "anthropic-version": "2023-06-01"})
    else:
        headers["Authorization"] = "Bearer " + p["key"]
    return base + ("/models" if models else path), headers


def anthropic_payload(payload: dict) -> dict:
    system, messages = [], []
    for m in payload["messages"]:
        role, text = m["role"], m.get("content") or ""
        if role == "system":
            system.append(text)
            continue
        if role == "tool":
            role = "user"
            blocks = [{"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": text}]
        else:
            blocks = [{"type": "text", "text": text}] if text else []
            for call in m.get("tool_calls") or []:
                fn = call["function"]
                blocks.append({"type": "tool_use", "id": call["id"], "name": fn["name"],
                               "input": json.loads(fn["arguments"] or "{}")})
        if messages and messages[-1]["role"] == role:
            messages[-1]["content"].extend(blocks)
        else:
            messages.append({"role": role, "content": blocks})
    body = dict(model=payload["model"], messages=messages, max_tokens=payload["max_tokens"])
    if system:
        body["system"] = "\n\n".join(system)
    if payload.get("tools"):
        body["tools"] = [dict(name=fn["name"], description=fn.get("description", ""),
                              input_schema=fn["parameters"])
                         for fn in (t["function"] for t in payload["tools"])]
    return body


def anthropic_response(body: dict) -> dict:
    usage = body.get("usage") or {}
    prompt, completion = int(usage.get("input_tokens", 0)), int(usage.get("output_tokens", 0))
    parts, calls = [], []
    for block in body["content"]:
        if block["type"] == "text":
            parts.append(block["text"])
        elif block["type"] == "tool_use":
            fn = dict(name=block["name"], arguments=json.dumps(block["input"], ensure_ascii=False))
            calls.append(dict(id=block["id"], type="function", function=fn))
    message = {"role": "assistant", "content": "".join(parts)}
    if calls:
        message["tool_calls"] = calls
    return {"usage": dict(prompt_tokens=prompt, completion_tokens=completion, total_tokens=prompt + completion),
            "choices": [dict(message=message, finish_reason=body.get("stop_reason"))]}
