"""「解析原文」的 AI 辅助归类（docgen/ai.classify_lines_by_ai）：不调用真实 DeepSeek。

AI 只回答「第几行归哪一章」；这里验证分块、提示词、结果解析与失败处理。
"""
from __future__ import annotations

import json

import pytest

from app.services.docgen import ai as ai_module
from app.services.docgen.importer import PARSE_LABELS, iter_blocks


def _text(n: int) -> str:
    return "\n".join(f"第{i}行：系统的需求描述文字" for i in range(1, n + 1))


def _fake_chat(monkeypatch, answer):
    """替换 deepseek_chat：answer(user_content) 返回模型输出的文本；返回收到的调用记录。"""
    calls = []

    def fake(db, system, user_content, **kwargs):
        calls.append((system, user_content, kwargs))
        return answer(user_content)

    monkeypatch.setattr(ai_module, "deepseek_chat", fake)
    return calls


def _shown_numbers(user_content: str) -> list[int]:
    return [int(line.split("|", 1)[0]) for line in user_content.splitlines()
            if "|" in line and line.split("|", 1)[0].isdigit()]


def test_iter_blocks_numbers_lines_and_collapses_tables():
    lines = ["标题", "", "| a | b |", "| --- | --- |", "| 1 | 2 |", "| 3 | 4 |", "正文"]
    blocks = iter_blocks(lines)
    assert [(b.no, b.start, b.end, b.is_table) for b in blocks] == [(1, 0, 1, False), (2, 2, 6, True), (3, 6, 7, False)]
    assert blocks[1].text.startswith("【表格】| a | b | / | --- | --- |")
    # 超过 4 行的表格只展示前 4 行，并注明总行数
    long_table = ["| 表头 |"] + ["| --- |"] + ["| 行 |"] * 6
    block = iter_blocks(long_table)[0]
    assert block.text.startswith("【表格】| 表头 | / | --- | / | 行 | / | 行 | / ……（表格共 8 行）")


def test_prompt_lists_every_label():
    """提示词必须解释每一个可用标签，否则 AI 不知道该把它们归到哪一类。"""
    for label in PARSE_LABELS:
        assert f"\n- {label}：" in ai_module.PARSE_LABEL_PROMPT
    assert "{lines}" in ai_module.PARSE_LABEL_PROMPT and "{title}" in ai_module.PARSE_LABEL_PROMPT


def test_classify_chunks_long_text_and_keeps_context(monkeypatch):
    calls = _fake_chat(monkeypatch, lambda content: json.dumps(
        {"labels": {**{str(no): "rules" for no in _shown_numbers(content)}, "abc": "rules", "9999": "rules"}}))
    monkeypatch.setattr(ai_module, "PARSE_CHUNK_BLOCKS", 120)

    labels = ai_module.classify_lines_by_ai(
        object(), _text(125), title="测试系统", order_id="260101-001", user_id=7)

    assert labels == {no: "rules" for no in range(1, 126)}  # 乱给的行号被忽略，行号统一成整数
    assert len(calls) == 2
    first, second = calls[0][1], calls[1][1]
    assert _shown_numbers(first) == list(range(1, 121))
    assert _shown_numbers(second) == list(range(115, 126))  # 第二块带上前面 6 行作上下文
    assert "测试系统" in first and "行号| 内容" in first

    kw_first, kw_second = calls[0][2], calls[1][2]
    assert kw_first["scene"] == "docparse" and kw_first["json_mode"] is True and kw_first["temperature"] == 0.1
    assert (kw_first["order_id"], kw_first["user_id"]) == ("260101-001", 7)
    assert (kw_first["max_tokens"], kw_second["max_tokens"]) == (40 * 120 + 400, 40 * 5 + 400)


def test_classify_ignores_unknown_labels(monkeypatch):
    _fake_chat(monkeypatch, lambda content: json.dumps(
        {"labels": {"1": "goal", "2": "不认识的标签", "3": 123, "4": "rules"}}))
    assert ai_module.classify_lines_by_ai(object(), _text(4)) == {1: "goal", 4: "rules"}


@pytest.mark.parametrize("answer, message", [
    ("抱歉，我无法完成这个请求。", "不是要求的 JSON 对象"),
    (json.dumps({"result": {"1": "goal"}}), "不是要求的 JSON 对象"),
    (json.dumps({"labels": {"1": "goal"}}), "不完整"),  # 10 行只给了 1 行
])
def test_classify_rejects_unusable_answers(monkeypatch, answer, message):
    _fake_chat(monkeypatch, lambda content: answer)
    with pytest.raises(ai_module.AIGenerationError, match=message):
        ai_module.classify_lines_by_ai(object(), _text(10))
