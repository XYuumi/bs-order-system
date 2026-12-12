"""「解析原文」：把上传的需求书原文整理成九章结构。

顺序：规则解析（原文已是九章格式）→ AI 辅助归类（格式有出入）→ 原文直用（兜底）。
前两步都只搬位置、不改文字，并用内容保留率把关：保留率不够就不采用这次解析的结果，
宁可按原文展示，也不输出一份丢了内容的九章需求书。
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from .extract import is_our_doc
from .template import build_raw_doc, normalize_doc

# 不能用整体百分比掩盖一条短要求的丢失。正文或单元格缺失时继续尝试归类或保留原文。
RULES_NOTE = "原文已是九章格式，已按九章结构解析（内容未改写，可逐条编辑）"
AI_NOTE = "原文格式与九章略有出入，已由 AI 辅助归类为九章结构（文字取自原文、未改写，请核对各条目的章节归属）"


@dataclass
class ParseResult:
    document: dict
    parser: str          # rules / ai / raw
    note: str
    coverage: float = 1.0


def system_document(text: str | None) -> dict | None:
    """预检、建单和两个上传入口按相同的内容判定系统 JSON。"""
    if not text or not text.lstrip().startswith("{"):
        return None
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return data if is_our_doc(data) else None


def import_system_document(title: str, data: dict) -> dict:
    # 沿用原文导入的空章节保护，避免普通 JSON 的空白字段被通用模板补写。
    mode = "ai_imported" if data.get("mode") == "ai_imported" else "imported"
    return normalize_doc({**data, "mode": mode}, title)


def parse_upload(title: str, text: str) -> ParseResult:
    """网页与 API 的直接上传替换始终在本地解析，不会隐式把文件发送给 AI。"""
    data = system_document(text)
    if data is not None:
        return ParseResult(import_system_document(title, data), "json", "已直接导入系统九章 JSON")
    return parse_source_text(title, text)


def parse_source_text(title: str, text: str | None, *, db=None, order_id: str | None = None,
                      user_id: int | None = None) -> ParseResult:
    """解析上传的需求书原文。db 传入时才会使用 AI（未配置 AI 时只走规则）。"""
    text = text or ""
    from .importer import (
        ai_skipped_lines, build_from_labels, is_nine_chapter_text, text_coverage, text_to_doc,
    )
    from .ai import AIGenerationError, ai_available, classify_lines_by_ai

    # 1) 规则：原文本身就是九章格式
    if is_nine_chapter_text(text):
        doc = text_to_doc(title, text)
        ratio, missing = text_coverage(text, doc)
        if doc is not None and ratio == 1 and not missing:
            return ParseResult(doc, "rules", RULES_NOTE, ratio)

    # 2) AI 辅助归类：AI 只给每一行打「归哪一章」的标签，文字由 build_from_labels 原样搬运
    reason = "上传替换仅使用本地规则" if db is None else ("未配置 AI" if not ai_available(db) else "")
    if not reason:
        from ..ai_quota import ensure_ai_quota

        ensure_ai_quota(db, user_id)
        try:
            labels = classify_lines_by_ai(db, text, title=title, order_id=order_id, user_id=user_id)
            doc = build_from_labels(title, text, labels)
            ratio, missing = text_coverage(
                text, doc, skip_lines=ai_skipped_lines(text.splitlines(), labels),
            )
            if ratio == 1 and not missing:
                return ParseResult(doc, "ai", AI_NOTE, ratio)
            reason = f"AI 解析结果的原文保留率为 {ratio:.2%}，有内容未能核对"
        except AIGenerationError as exc:
            reason = f"AI 解析失败（{exc}）"

    # 3) 兜底：原文直用，一字不改
    note = "原文无法解析成九章，已按原文展示"
    if reason:
        note += f"（{reason}）"
    return ParseResult(build_raw_doc(title, text), "raw", note, 1.0)
