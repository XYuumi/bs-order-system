"""用虚构文档验证导入、编辑保存与导出的正文、列表、表格顺序。"""
from io import BytesIO

from docx import Document

from app.services.docgen.extract import extract_text
from app.services.docgen.importer import build_from_labels, text_coverage, text_to_doc
from app.services.docgen.parse import parse_upload
from app.services.docgen.renderer import render_docx
from app.services.docgen.template import normalize_doc

TITLE = "校园器材预约系统"


def _sample():
    doc = Document()

    def table(*rows):
        tab = doc.add_table(rows=len(rows), cols=len(rows[0]))
        for cells, values in zip(tab.rows, rows):
            for cell, value in zip(cells.cells, values):
                cell.text = value

    doc.add_paragraph(TITLE + "\n需求书")
    for line in (
        "一、项目目标", "支持器材预约。", "二、建设范围", "申请端和后台。", "三、角色定义",
        "学生", "1. 登记", "2. 查询", "教师", "1. 审核", "四、核心业务场景", "1. 登记后审核。",
        "五、功能需求", "5.1 申请端", "5.1.1 预约", "1. 查看余量", "2. 提交申请",
        "5.2 非功能需求", "1. 可靠性：保留记录。", "2. 性能：秒级响应。",
        "六、业务规则", "1. 禁止重复提交。", "七、数据范围", "1. 器材编号",
        "八、技术架构", "8.1 技术栈",
    ):
        doc.add_paragraph(line)
    table(("层级", "技术选型", "版本 / 说明"), ("后端框架", "Django", "5.0"), ("数据库", "PostgreSQL", "16"))
    doc.add_paragraph("8.2 项目结构")
    doc.add_paragraph("1. api/：预约接口")
    doc.add_paragraph("8.3 功能对应")
    table(("任务", "实现"), ("预约", "登记"))
    table(("端", "用途"), ("网页端", "申请"))
    doc.add_paragraph("保留附表说明。")
    doc.add_paragraph("九、数据库设计（PostgreSQL）")
    doc.add_paragraph("保留两张表。")
    doc.add_paragraph("主键统一使用整数。")
    for i, name in enumerate(("器材", "申请"), 1):
        doc.add_paragraph(f"9.{i} {name}表")
        table(("字段名", "类型", "说明"), ("id", "INTEGER", "主键"))
        doc.add_paragraph(f"{name}表按需维护。")
    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()


def test_docx_round_trip_preserves_paragraphs_cells_and_numbering():
    text, _ = extract_text("source.docx", _sample())
    assert text.startswith(TITLE + "需求书\n一、项目目标")
    result = parse_upload(TITLE, text)
    assert result.parser == "rules"
    saved = normalize_doc(result.document, TITLE)
    assert saved == normalize_doc(saved, TITLE)
    assert text_coverage(text, saved) == (1.0, [])
    ch = saved["chapters"]
    assert ch["goal"]["paragraphs"] == ["支持器材预约。"]
    assert ch["data_scope"]["items"] == ["器材编号"]
    assert [len(t["notes"]) for t in ch["database"]["tables"]] == [1, 1]
    assert ch["functions"]["groups"][1]["modules"][0]["inline"]
    assert ch["tech"]["extra_blocks"][1]["rows"] == [["预约", "登记"]]
    assert ch["tech"]["extra_blocks"][2]["rows"] == [["网页端", "申请"]]
    exported, _ = extract_text("out.docx", render_docx(saved).getvalue())
    assert exported == text
    assert parse_upload(TITLE, exported).document == saved


def test_old_split_cover_is_not_body_but_mentions_in_body_survive():
    text = f"{TITLE}\n\n需求书\n一、项目目标\n导入原需求书。\n需求书\n二、建设范围\n后台。"
    for doc in (text_to_doc(TITLE, text), build_from_labels(TITLE, text, {7: "scope"})):
        assert doc["chapters"]["goal"]["paragraphs"] == ["导入原需求书。", "需求书"]
        assert text_coverage(text, doc) == (1.0, [])
        doc["chapters"]["goal"]["paragraphs"].clear()
        assert text_coverage(text, doc)[0] < 1


def test_ai_labels_preserve_extra_table_and_following_notes():
    text = ("8.1 技术栈\n| 层级 | 技术 |\n| --- | --- |\n| 前端 | Vue |\n"
            "8.3 对照\n| 功能 | 状态 |\n| --- | --- |\n| 借出 | 已完成 |\n"
            "9.1 借出表\n| 字段 | 说明 |\n| --- | --- |\n| id | 主键 |\n唯一索引。")
    labels = {2: "table.stack", 3: "heading", 4: "table.items", 5: "database.table",
              6: "table.db", 7: "database.intro"}
    doc = normalize_doc(build_from_labels(TITLE, text, labels), TITLE)
    assert doc["chapters"]["tech"]["extra_blocks"] == [
        {"label": "8.3 对照"}, {"headers": ["功能", "状态"], "rows": [["借出", "已完成"]]},
    ]
    assert doc["chapters"]["database"]["tables"][0]["notes"] == ["唯一索引。"]
    assert text_coverage(text, doc) == (1.0, [])
