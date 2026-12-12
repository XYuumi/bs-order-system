import json
from types import SimpleNamespace

import pytest

from app.routers.orders import apply_requirement_tech, finish_import_tech
from app.services.docgen.ai import AIGenerationError, _tech_rules, _validated_generation
from app.services.docgen.source_tech import source_technology
from app.services.docgen.template import build_empty_doc, build_template_doc


TABLE = """校内场馆预约系统需求书
七、数据范围
使用 Python 脚本导入已有场馆信息。
八、技术架构
8.1 技术选型
| 层级 | 技术选型 | 版本说明 |
| --- | --- | --- |
| 开发语言 | Java | 17 |
| 后端框架 | Spring Boot + Spring MVC | 3.x / Java 17 |
| 前端框架 | Vue 3 + Element Plus | 响应式页面 |
| 开发工具 | Gradle | 构建 |
| 数据库 | MySQL | 8.0 / InnoDB |
九、数据库设计
数据库使用 MySQL 8.0。
"""


def test_source_table_sets_core_label_without_replacing_preference():
    source = source_technology(TABLE)
    assert source.label == "Spring Boot + Spring MVC + Vue 3 + Element Plus + MySQL"
    assert source.table_rows[1] == ["后端框架", "Spring Boot + Spring MVC", "3.x / Java 17"]
    assert source.table_rows[-1] == ["数据库", "MySQL", "8.0 / InnoDB"]

    order = SimpleNamespace(tech_stack=None)
    assert apply_requirement_tech(order, source) is None
    assert order.tech_stack == source.label

    order.tech_stack = "SpringBoot + React + MySQL"
    assert "冲突" in apply_requirement_tech(order, source)
    assert order.tech_stack == "SpringBoot + React + MySQL"
    assert source.conflicts_with("Spring Boot + Vue 2 + MySQL")
    assert source.conflicts_with("Spring Boot + Vue 3 + MySQL 5.7")
    assert not source.conflicts_with("Spring Boot 3.2 + Vue 3.5 + MySQL 8.0.40")


def test_technology_prose_and_explicit_requirements_outside_chapter():
    source = source_technology(
        "八、技术架构\n前端：Svelte 5\n后端采用 FastAPI，数据库使用 PostgreSQL 16。\n"
        "数据库也可以使用 MySQL。\n九、数据库设计"
    )
    assert source.label == "FastAPI + Svelte 5 + PostgreSQL 16"
    assert not source.conflicts_with("FastAPI + Svelte + Postgres")
    assert source.conflicts_with("FastAPI + Svelte + SQLite")

    requirements = source_technology("技术要求：系统必须使用 Django、Vue 3 和 PostgreSQL 16 开发。")
    assert requirements.label == "Django + Vue 3 + PostgreSQL 16"
    assert source_technology("使用 Python 脚本导入已有数据。\n可选用 Flask 或 Django。").label is None


def test_project_constraints_keep_explicit_languages_and_ignore_forbidden_choices():
    assert source_technology("项目基于 Django + React + PostgreSQL 开发。").label == "Django + React + PostgreSQL"
    assert source_technology("后端：Java 17 + Spring MVC").label == "Java 17 + Spring MVC"
    assert source_technology("数据库不得使用 PostgreSQL，只允许使用 MySQL。").label == "MySQL"


def test_imported_json_uses_its_choices_and_empty_json_stays_empty():
    document = build_empty_doc("借阅预约")
    document["chapters"]["tech"]["stack_table"] = [["后端框架", "Flask", "3.1"], ["数据库", "SQLite", "3"]]
    assert source_technology(json.dumps(document)).label == "Flask + SQLite"
    document["chapters"]["tech"]["stack_table"] = []
    assert source_technology(json.dumps(document)).label is None


@pytest.mark.parametrize("parser, adds_table", [("rules", True), ("ai", True), ("json", False), ("raw", False)])
def test_missing_chapter_table_can_be_filled_from_explicit_prose(parser, adds_table):
    document = build_empty_doc("值班预约")
    source = source_technology("八、技术架构\n后端使用 Laravel，数据库使用 PostgreSQL。")
    order = SimpleNamespace(tech_stack=None)
    note, warning = finish_import_tech(order, document, source, "已导入", parser)
    assert bool(document["chapters"]["tech"]["stack_table"]) is adds_table
    assert ("明确的技术要求" in note) is adds_table
    assert order.tech_stack == "Laravel + PostgreSQL"
    assert warning is None


def test_unrelated_appendix_table_does_not_become_the_stack():
    text = (
        "八、技术架构\n| 路径 | 技术说明 | 版本 |\n| --- | --- | --- |\n"
        "| app/ | 业务代码 | 1 |\n数据库采用 SQLite。"
    )
    source = source_technology(text)
    assert source.label == "SQLite"
    assert not source.table_rows


def test_ai_respects_source_table_instead_of_title():
    source = source_technology(TABLE)
    doc = build_template_doc("基于 Django 的场馆预约系统", "Vue 3 + MySQL")
    tech = doc["chapters"]["tech"]
    tech["stack_table"] = [
        ["后端框架", "Spring Boot", "3.x"],
        ["前端框架", "Vue 3", ""],
        ["开发语言", "Java 17", ""],
        ["数据库", "MySQL", "8.0"],
    ]
    result = _validated_generation(doc, "基于 Django 的场馆预约系统", None, source)
    assert result["chapters"]["tech"]["stack_table"] == source.table_rows
    _, rule = _tech_rules(None, True, source)
    assert all(item in rule for item in ("Spring MVC", "Gradle", "8.0 / InnoDB"))

    tech["stack_table"][1][1] = "React"
    with pytest.raises(AIGenerationError, match="客户资料"):
        _validated_generation(doc, "基于 Django 的场馆预约系统", None, source)

    tech["stack_table"][1][1] = "Vue 3"
    doc["chapters"]["database"]["intro"] = "数据库使用 MySQL 5.7。"
    with pytest.raises(AIGenerationError, match="客户资料"):
        _validated_generation(doc, "基于 Django 的场馆预约系统", None, source)


def test_ai_preserves_supplemental_choices_for_unspecified_layers():
    table = """八、技术选型
| 层级 | 技术选型 | 版本说明 |
| --- | --- | --- |
| 后端框架 | FastAPI | 0.115 |
"""
    source = source_technology(table)
    doc = build_template_doc("教室预约", "FastAPI + PostgreSQL")
    doc["chapters"]["tech"]["stack_table"] = [
        ["后端框架", "FastAPI", ""], ["前端框架", "Vue 3", ""], ["数据库", "PostgreSQL", ""],
    ]
    result = _validated_generation(doc, "教室预约", None, source)
    assert result["chapters"]["tech"]["stack_table"] == [
        ["后端框架", "FastAPI", "0.115"], ["前端框架", "Vue 3", ""], ["数据库", "PostgreSQL", ""],
    ]
