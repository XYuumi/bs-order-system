from __future__ import annotations

import json

import pytest
from docx import Document

from app.services.docgen.importer import text_to_doc
from app.services.docgen.renderer import render_docx
from app.services.docgen.template import build_raw_doc, build_template_doc, normalize_doc


@pytest.mark.parametrize(
    ("title", "preference", "expected", "unexpected"),
    [
        ("基于FastAPI的仓储管理系统", "Django + PostgreSQL", ("FastAPI", "PostgreSQL"), ("Django", "SpringBoot")),
        ("图书管理系统", "Flask 3.1 + SQLite", ("Flask 3.1", "SQLite"), ("Django", "SpringBoot")),
        ("基于Python的数据分析系统", "FastAPI 0.115", ("FastAPI 0.115", "Python"), ("Django", "Flask", "SpringBoot")),
        ("后台管理系统", "Vue3+Node.js+Express", ("Node.js + Express", "Vue3"), ("SpringBoot", "Django")),
        ("档案管理系统", "Flutter + Dart", ("Flutter", "Dart"), ("Django", "SpringBoot")),
        ("基于Swing的图书查询工具", None, ("Swing",), ("SpringBoot", "Django")),
        ("基于SpringBoot的可视化系统", "React + PostgreSQL 16", ("SpringBoot 3.x", "React"), ("Vue", "MySQL")),
        ("基于Django的图书系统", None, ("Django 5.2", "Django ORM"), ("SpringBoot", "Flask")),
        ("基于JSP的图书系统", None, ("JSP + Servlet", "Tomcat 9"), ("SpringBoot", "Django")),
        ("Python数据分析系统", None, ("Requests + Scrapy", "pandas + NumPy"), ("SpringBoot", "Django")),
    ],
)
def test_template_respects_explicit_stack(title, preference, expected, unexpected):
    doc = build_template_doc(title, preference)
    tech = doc["chapters"]["tech"]
    selections = [row[1] for row in tech["stack_table"]]
    assert set(expected).issubset(selections)
    serialized = json.dumps(tech, ensure_ascii=False)
    assert not any(value in serialized for value in unexpected)


@pytest.mark.parametrize(
    ("database", "required_types", "wrong_types"),
    [
        ("PostgreSQL 16", {"BIGINT", "SMALLINT", "TIMESTAMP"}, {"TINYINT", "DATETIME"}),
        ("SQLite", {"INTEGER", "TEXT"}, {"BIGINT", "TINYINT", "DATETIME", "VARCHAR(50)"}),
    ],
)
def test_template_uses_correct_database_types(database, required_types, wrong_types):
    doc = build_template_doc("管理系统", f"SpringBoot + {database}")
    chapters = doc["chapters"]
    schema = chapters["database"]
    assert schema["heading"] == "九、数据库设计"
    assert database in schema["intro"]
    assert database in [row[1] for row in chapters["tech"]["stack_table"] if row[0] == "数据库"]
    types = {column[1] for table in schema["tables"] for column in table["columns"]}
    assert required_types <= types and types.isdisjoint(wrong_types)
    assert "MySQL" not in json.dumps(doc) and "InnoDB" not in json.dumps(doc)


def test_template_does_not_propose_sql_tables_for_mongodb():
    chapters = build_template_doc("系统", "SpringBoot + MongoDB")["chapters"]
    assert "MongoDB" in chapters["database"]["intro"]
    assert chapters["database"]["tables"] == []
    assert not any(row["dir"] == "sql/" for row in chapters["tech"]["structure"])


def test_normalize_uses_database_already_in_document_to_complete_missing_sections():
    title = "订单系统"
    raw = {"chapters": {"tech": {"stack_table": [["后端框架", "FastAPI"], ["数据库", "PostgreSQL 16"]]}}}
    doc = normalize_doc(raw, title, "SpringBoot + MySQL")
    assert "MySQL" not in json.dumps(doc) and "SpringBoot" not in json.dumps(doc)
    assert "PostgreSQL 16" in doc["chapters"]["database"]["intro"]
    assert normalize_doc(doc, title, "SpringBoot + MySQL") == doc


def test_normalize_uses_database_intro_when_technology_chapter_is_missing():
    raw = {"chapters": {"database": {"intro": "采用 PostgreSQL。"}}}
    doc = normalize_doc(raw, "订单系统", "SpringBoot + MySQL")
    assert "MySQL" not in json.dumps(doc)
    assert doc["chapters"]["database"]["intro"] == "采用 PostgreSQL。"


def test_import_preserves_explicit_database_heading_but_legacy_export_is_neutral():
    title = "档案管理系统"
    raw = (
        f"{title}需求书\n八、技术架构\n系统使用 FastAPI。\n"
        "九、数据库设计（PostgreSQL）\n数据库采用 PostgreSQL。\n"
    )
    doc = text_to_doc(title, raw)
    assert doc is not None
    assert doc["chapters"]["database"]["heading"] == "九、数据库设计"
    normalized = normalize_doc(doc, title, "SpringBoot + MySQL")
    assert normalized == doc

    assert "九、数据库设计（PostgreSQL）" in [p.text for p in Document(render_docx(normalized)).paragraphs]
    del doc["chapters"]["database"]["source_heading"]  # 旧文档没有原始标题
    for heading in (None, "九、数据库设计（MySQL 8.0）"):
        doc["chapters"]["database"]["heading"] = heading
        word_paragraphs = [paragraph.text for paragraph in Document(render_docx(doc)).paragraphs]
        assert "九、数据库设计" in word_paragraphs
        assert "数据库采用 PostgreSQL。" in word_paragraphs
        assert not any("MySQL" in text for text in word_paragraphs)

    raw_word = Document(render_docx(build_raw_doc(title, raw)))
    assert "九、数据库设计（PostgreSQL）" in [paragraph.text for paragraph in raw_word.paragraphs]
