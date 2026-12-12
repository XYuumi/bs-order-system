"""九章解析器（docgen/importer）的回归测试：原文已是九章格式时，内容不丢、不放错章节。

样例文档用虚构的「图书借阅管理系统」，排版与线上真实的九章需求书一致：
中文章序号、角色名单独成行、5.1 / 5.1.1 子标题、编号条目、Markdown 表格。
"""
from __future__ import annotations

import json
import re

from app.services.docgen.importer import (
    _BULLET,
    ai_skipped_lines,
    build_from_labels,
    is_nine_chapter_text,
    scan_chapters,
    text_coverage,
    text_to_doc,
)
from app.services.docgen.template import CHAPTER_ORDER, build_raw_doc, build_template_doc, normalize_doc

LONG_NOTE = (
    "本地运行：先启动 MySQL，再启动后端服务；前端修改代码后需要重新构建；"
    "这套说明很长，用来确认解析时不会把过长的文字截断掉，后半句也必须完整保留下来才算通过；"
    "再补一句凑长度的话，确保总长度超过旧实现的一百字截断线。"
)
LONG_DESC = (
    "后端工程，包含控制器、服务与数据访问层；这里再补一段很长的说明，"
    "用来确认项目结构的说明文字不会被截断，超过一百个字符以后的部分也要完整保留下来；"
    "另外，分层之间通过接口解耦，便于单元测试与后期扩展，目录里同时存放配置文件与单元测试用例。"
)

NINE_CHAPTER_TEXT = """图书借阅管理系统需求书
一、项目目标
面向校园读者的图书借阅管理场景，建设一套包含书目检索、借还办理、逾期提醒与馆藏统计的 Web 系统。
二、建设范围
读者端：提供书目检索、在线借阅、续借与个人借阅记录查询。
管理员端：提供图书入库、读者管理、借还处理与统计报表。
三、角色定义
读者
1. 检索书目并查看馆藏状态
2. 办理借阅、续借与归还
3. 查看个人借阅历史与逾期提醒
图书管理员
1. 具备读者的全部功能
2. 维护书目信息与馆藏副本
3. 办理借还手续，处理逾期与遗失登记
四、核心业务场景
1. 读者按书名或作者检索书目，查看可借副本数量。
2. 读者在线提交借阅申请，管理员核对馆藏后办理借出。
3. 读者归还图书，系统登记归还并计算是否逾期。
五、功能需求
5.1 读者端功能
5.1.1 书目检索
1. 按书名、作者、ISBN 关键词检索
2. 查看图书详情与馆藏副本状态
3. 按分类浏览书目，支持分页
5.1.2 借阅管理
1. 在线提交借阅申请
2. 查看当前借阅与历史记录
5.2 管理端功能
5.2.1 图书管理
1. 新增、编辑、下架图书
2. 维护分类信息
5.2.2 借还处理
1. 查看借阅申请的历史版本及文件内容
2. 登记归还并核对书名是否规范
3. 统计逾期册数并导出报表
六、业务规则
1. 每位读者同时借阅不超过 5 册。
2. 借期 30 天，可续借一次。
七、数据范围
1. 图书：书号、书名、作者、分类、馆藏数。
2. 读者：读者号、姓名、类型、状态。
八、技术架构
8.1 技术栈
| 层级 | 技术选型 | 版本 / 说明 |
| --- | --- | --- |
| 开发语言 | Java | 17 |
| 后端框架 | Spring Boot | 3.2 |
| 数据库 | MySQL | 8.0 |
8.2 项目结构
1. backend/：""" + LONG_DESC + """
2. docs/、sql/：项目文档与数据库初始化脚本。
""" + LONG_NOTE + """
九、数据库设计（MySQL 8.0）
数据库采用 MySQL 8.0，字符集 utf8mb4。
9.1 图书表（book）
| 字段名 | 类型 | 说明 |
| --- | --- | --- |
| id | BIGINT | 主键 |
| isbn | VARCHAR(20) | 国际标准书号 |
| title | VARCHAR(200) | 书名 |
9.2 读者表（reader）
| 字段名 | 类型 | 说明 |
| --- | --- | --- |
| id | BIGINT | 主键 |
| name | VARCHAR(50) | 姓名 |
"""

# 章标题 / 文档标题 / 表格表头与分隔行 / 技术架构的两个小节标签：不进正文，由结构本身表达
_SKIP_LINE = re.compile(r"^(?:[一二三四五六七八九十]{1,3}、|8\.[12] |\|)")


def _flat(doc: dict) -> str:
    return json.dumps(doc, ensure_ascii=False)


def test_scan_finds_all_nine_chapters():
    scan = scan_chapters(NINE_CHAPTER_TEXT.splitlines())
    assert [key for _, key in scan.headings] == CHAPTER_ORDER
    assert scan.unmapped == []
    assert scan.is_nine_chapter
    assert is_nine_chapter_text(NINE_CHAPTER_TEXT)


def test_user_analysis_heading_in_upload_and_rule_parser(admin_client, order_factory):
    from app.services.docgen.parse import parse_source_text

    text = re.sub(r"^([一二三四五六七八九])、", r"第\1章 ", NINE_CHAPTER_TEXT, flags=re.M)
    text = text.replace("第三章 角色定义\n读者", "第三章 用户分析\n读者：借书")
    parsed = parse_source_text("图书借阅管理系统", text)
    assert parsed.parser == "rules"
    assert parsed.coverage == 1.0
    order = order_factory("用户分析测试")
    upload = admin_client.post(
        f"/api/orders/{order['id']}/requirement/upload",
        files={"file": ("roles.txt", text.encode(), "text/plain")},
    )
    assert upload.status_code == 200, upload.text
    for doc in (parsed.document, upload.json()["document"]):
        ch = doc["chapters"]
        assert len(ch["scope"]["items"]) == 2
        assert [role["name"] for role in ch["roles"]["roles"]] == ["读者", "图书管理员"]
        assert ch["roles"]["roles"][0]["points"][0] == "借书"
        assert len(ch["scenarios"]["items"]) == 3


def test_role_heading_alias_does_not_swallow_feature_titles():
    mixed = NINE_CHAPTER_TEXT.replace("三、角色定义", "第三章 用户分析")
    assert [key for _, key in scan_chapters(mixed.splitlines()).headings] == CHAPTER_ORDER
    for label in ("用户分析功能", "用户需求分析"):
        lines = ["## 第一章 项目目标", "## 第二章 用户分析", "管理员：管理用户", "## 第三章 " + label]
        assert [key for _, key in scan_chapters(lines).headings] == ["goal", "roles", "functions"]


def test_numbered_function_descriptions_survive_import_and_word_export():
    from docx import Document
    from app.services.docgen import render_docx
    from app.services.docgen.parse import parse_source_text

    long_description = "模块设计参考：" + LONG_DESC
    functions = (
        "5.1 图书查询：按书名查询\n"
        "5.2 借阅: 在线申请\n"
        "1. 显示到期日\n"
        "5.3 管理端功能：\n"
        "5.3.1 借还登记：记录时间 10:30\n"
        "5.3.2 入库\n"
        "1. 扫描条码\n"
        f"5.4 项目结构说明：{long_description}\n"
    )
    text = re.sub(r"(?s)(?<=五、功能需求\n).*?(?=六、业务规则)", functions, NINE_CHAPTER_TEXT)
    parsed = parse_source_text("图书借阅管理系统", text)
    assert parsed.parser == "rules" and parsed.coverage == 1.0
    doc = normalize_doc(parsed.document, "图书借阅管理系统")
    assert text_coverage(text, doc) == (1.0, [])
    groups = doc["chapters"]["functions"]["groups"]
    assert [g["name"] for g in groups] == ["图书查询", "借阅", "管理端功能", "项目结构说明"]
    assert groups[0]["modules"][0]["points"] == ["按书名查询"]
    assert groups[1]["modules"][0]["points"] == ["在线申请", "显示到期日"]
    assert [(m["name"], m["points"]) for m in groups[2]["modules"]] == [
        ("借还登记", ["记录时间 10:30"]), ("入库", ["扫描条码"]),
    ]
    assert groups[3]["modules"][0]["points"] == [long_description]
    word = "\n".join(p.text for p in Document(render_docx(doc)).paragraphs)
    for content in ("图书查询", "按书名查询", "在线申请", "记录时间 10:30", "扫描条码", long_description):
        assert word.count(content) == 1


def test_numbered_descriptions_survive_function_labels():
    text = "5.1 图书查询：按书名查询\n5.2 借阅: 在线申请\n5.2.1 续借：延长借期"
    labels = {1: "functions.group", 2: "functions.group", 3: "functions.module"}
    doc = build_from_labels("图书借阅管理系统", text, labels)
    assert text_coverage(text, doc) == (1.0, [])
    assert [g["name"] for g in doc["chapters"]["functions"]["groups"]] == ["图书查询", "借阅"]


STANDALONE_FUNCTIONS = "5.1 读者必须免押金\n5.2 管理端功能\n5.2.1 审核\n1. 核对记录\n5.3 提醒\n"


def _assert_standalone_functions_kept(text: str, doc: dict) -> None:
    from docx import Document
    from app.services.docgen import render_docx

    saved = normalize_doc(doc, "图书借阅管理系统")
    assert text_coverage(text, saved) == (1.0, [])
    groups = saved["chapters"]["functions"]["groups"]
    assert groups[0]["modules"][0]["points"] == ["读者必须免押金"]
    assert groups[1] == {"name": "管理端功能", "modules": [{"name": "审核", "points": ["核对记录"]}]}
    assert groups[2]["modules"][0]["points"] == ["提醒"]
    paragraphs = [p.text for p in Document(render_docx(saved)).paragraphs]
    for point in ("读者必须免押金", "核对记录", "提醒"):
        assert paragraphs.count(f"1. {point}") == 1


def test_rule_import_keeps_numbered_functions_without_children():
    from app.services.docgen.parse import parse_source_text

    text = re.sub(r"(?s)(?<=五、功能需求\n).*?(?=六、业务规则)", STANDALONE_FUNCTIONS, NINE_CHAPTER_TEXT)
    result = parse_source_text("图书借阅管理系统", text)
    assert (result.parser, result.coverage) == ("rules", 1.0)
    _assert_standalone_functions_kept(text, result.document)


def test_ai_import_keeps_numbered_functions_without_children():
    labels = {1: "functions.group", 2: "functions.group", 3: "functions.module", 4: "functions.point", 5: "functions.group"}
    doc = build_from_labels("图书借阅管理系统", STANDALONE_FUNCTIONS, labels)
    _assert_standalone_functions_kept(STANDALONE_FUNCTIONS, doc)


def test_import_places_content_in_the_right_chapter():
    doc = text_to_doc("图书借阅管理系统", NINE_CHAPTER_TEXT)
    assert doc is not None
    assert doc["mode"] == "imported"
    assert doc["title"] == "图书借阅管理系统需求书"
    ch = doc["chapters"]

    # 「1. 具备读者的全部功能」带「功能」二字，但不能被当成章标题「五、功能需求」
    assert [(r["name"], len(r["points"])) for r in ch["roles"]["roles"]] == [("读者", 3), ("图书管理员", 3)]
    assert ch["roles"]["roles"][1]["points"][0] == "具备读者的全部功能"

    # 「文件内容」「是否规范」带章节关键词，但只是功能点，不能把后文带到「建设范围」「业务规则」
    assert [g["name"] for g in ch["functions"]["groups"]] == ["读者端功能", "管理端功能"]
    assert [[m["name"] for m in g["modules"]] for g in ch["functions"]["groups"]] == [
        ["书目检索", "借阅管理"], ["图书管理", "借还处理"],
    ]
    assert ch["functions"]["groups"][1]["modules"][1]["points"] == [
        "查看借阅申请的历史版本及文件内容", "登记归还并核对书名是否规范", "统计逾期册数并导出报表",
    ]
    assert ch["scope"]["items"] == [
        "读者端：提供书目检索、在线借阅、续借与个人借阅记录查询。",
        "管理员端：提供图书入库、读者管理、借还处理与统计报表。",
    ]
    assert ch["rules"]["items"] == ["每位读者同时借阅不超过 5 册。", "借期 30 天，可续借一次。"]
    assert len(ch["scenarios"]["items"]) == 3 and len(ch["data_scope"]["items"]) == 2


def test_import_tables_structure_and_long_text():
    ch = text_to_doc("图书借阅管理系统", NINE_CHAPTER_TEXT)["chapters"]
    tech = ch["tech"]
    assert tech["stack_table"] == [["开发语言", "Java", "17"], ["后端框架", "Spring Boot", "3.2"], ["数据库", "MySQL", "8.0"]]
    # 项目结构进结构表（不拼进总述），说明文字再长也不截断
    assert tech["structure"] == [
        {"dir": "backend/", "desc": LONG_DESC},
        {"dir": "docs/、sql/", "desc": "项目文档与数据库初始化脚本。"},
    ]
    assert tech["intro"] == LONG_NOTE
    assert len(tech["intro"]) > 100 and len(LONG_DESC) > 100

    database = ch["database"]
    assert database["intro"] == "数据库采用 MySQL 8.0，字符集 utf8mb4。"
    assert [(t["name"], t["columns"]) for t in database["tables"]] == [
        ("图书表（book）", [["id", "BIGINT", "主键"], ["isbn", "VARCHAR(20)", "国际标准书号"], ["title", "VARCHAR(200)", "书名"]]),
        ("读者表（reader）", [["id", "BIGINT", "主键"], ["name", "VARCHAR(50)", "姓名"]]),
    ]


def test_no_line_is_lost():
    doc = text_to_doc("图书借阅管理系统", NINE_CHAPTER_TEXT)
    flat = _flat(doc)
    for raw in NINE_CHAPTER_TEXT.splitlines():
        line = raw.strip()
        if not line or line == "图书借阅管理系统需求书" or _SKIP_LINE.match(line):
            continue
        item = _BULLET.sub("", line).strip()
        sub_heading = re.sub(r"^\d{1,2}(?:\.\d{1,2}){1,2}\s*", "", item)  # 9.1 图书表（book）
        name, _, desc = item.partition("：")
        split = name in flat and desc in flat  # 「名称：说明」「路径：说明」被拆成两个键
        assert item in flat or sub_heading in flat or split, f"原文这一行在解析结果里找不到：{line}"


def test_arabic_chapter_numbers_with_numbered_items():
    text = (
        "测试系统说明\n1 项目目标\n建设一个测试系统。\n2 角色定义\n管理员\n1. 管理用户角色\n2. 分配权限\n"
        "普通用户\n1. 查看内容\n3 建设范围\n仅包含后台管理功能。\n"
    )
    scan = scan_chapters(text.splitlines())
    assert [key for _, key in scan.headings] == ["goal", "roles", "scope"]
    roles = text_to_doc("测试系统", text)["chapters"]["roles"]["roles"]
    assert [(r["name"], r["points"]) for r in roles] == [("管理员", ["管理用户角色", "分配权限"]), ("普通用户", ["查看内容"])]


def test_extra_chapter_is_not_imported_as_nine_chapter():
    """带九章之外的章（售后服务）：不算标准九章文档，「解析原文」时交给 AI 归类，而不是按规则硬拆。"""
    text = NINE_CHAPTER_TEXT + "\n十、售后服务\n交付后提供一年免费维护。\n"
    assert not is_nine_chapter_text(text)
    # 「上传替换」入口仍然宽松导入，且多出来的那段话不会丢
    doc = text_to_doc("图书借阅管理系统", text)
    assert doc is not None and "交付后提供一年免费维护。" in _flat(doc)


def test_loose_text_is_not_nine_chapter():
    text = "养老系统需求书\n一、项目目标\n建设一套养老系统。\n二、功能需求\n1. 老人档案管理：登记基本信息。\n"
    assert not is_nine_chapter_text(text)
    doc = text_to_doc("养老系统", text)
    assert doc is not None
    # 没有子标题时，「名称：说明」条目各成一个模块
    module = doc["chapters"]["functions"]["groups"][0]["modules"][0]
    assert (module["name"], module["points"]) == ("老人档案管理", ["登记基本信息。"])


def test_invalid_table_block_is_kept_as_text():
    """以 | 开头但缺分隔行的不是表格：按文字保留，不整块丢弃。"""
    text = NINE_CHAPTER_TEXT.replace("七、数据范围\n", "七、数据范围\n| 字段 | 说明 |\n| 名称 | 图书名称 |\n")
    items = text_to_doc("图书借阅管理系统", text)["chapters"]["data_scope"]["items"]
    assert "| 字段 | 说明 |" in items and "| 名称 | 图书名称 |" in items


def test_title_already_ends_with_requirement_suffix():
    title = "基于协同过滤的图书推荐系统需求书"
    assert text_to_doc(title, NINE_CHAPTER_TEXT)["title"] == title
    assert build_raw_doc(title, "原文")["title"] == title
    assert build_template_doc(title)["title"] == title


def test_normalize_keeps_imported_content_after_edit_save():
    """导入稿在编辑器里保存（过 normalize）：结构表、数据库表原样保留，留空的总述不被模板话术覆盖。"""
    doc = text_to_doc("图书借阅管理系统", NINE_CHAPTER_TEXT)
    before = json.loads(_flat(doc))
    saved = normalize_doc(doc, "图书借阅管理系统", None)
    for key in ("tech", "database"):
        for field in ("intro", "stack_table", "structure", "tables"):
            assert saved["chapters"][key].get(field) == before["chapters"][key].get(field)

    doc["chapters"]["tech"]["intro"] = ""
    assert normalize_doc(doc, "图书借阅管理系统", None)["chapters"]["tech"]["intro"] == ""
    # 文档里没有 intro 这个键：解析导入稿仍然留空；换成 AI 输出（没有导入标记）才用模板句兜底
    del doc["chapters"]["tech"]["intro"]
    assert normalize_doc(doc, "图书借阅管理系统", None)["chapters"]["tech"]["intro"] == ""
    del doc["mode"]
    assert normalize_doc(doc, "图书借阅管理系统", None)["chapters"]["tech"]["intro"]


def test_imported_doc_keeps_empty_chapters_across_saves():
    """原文里没有的章节保持留空：编辑保存时不被模板内容补上，保存几次都一样。"""
    doc = text_to_doc("养老系统", "养老系统需求书\n一、项目目标\n建设一套养老系统。\n二、建设范围\n仅含后台管理。\n")
    assert doc["chapters"]["rules"]["items"] == []
    saved = normalize_doc(doc, "养老系统", "SpringBoot+Vue3")
    assert saved["mode"] == "imported"
    assert saved["chapters"]["rules"]["items"] == [] and saved["chapters"]["database"]["tables"] == []
    assert saved["chapters"]["tech"]["stack_table"] == [] and saved["chapters"]["tech"]["intro"] == ""
    assert saved["chapters"]["roles"]["roles"] == [] and saved["chapters"]["functions"]["groups"] == []
    assert normalize_doc(saved, "养老系统", "SpringBoot+Vue3") == saved
    # 不是解析导入的文档（AI 生成 / 人工新建）仍然按老规矩用模板补齐
    plain = {k: v for k, v in saved.items() if k != "mode"}
    assert normalize_doc(plain, "养老系统", "SpringBoot+Vue3")["chapters"]["rules"]["items"]


def test_text_coverage_detects_lost_content():
    doc = text_to_doc("图书借阅管理系统", NINE_CHAPTER_TEXT)
    assert text_coverage(NINE_CHAPTER_TEXT, doc) == (1.0, [])
    # 内容丢了就能查出来：保留率下降，并报出丢失的那一行
    doc["chapters"]["functions"]["groups"][0]["modules"][0]["points"].pop(0)
    ratio, missing = text_coverage(NINE_CHAPTER_TEXT, doc)
    assert ratio < 1.0 and missing == ["1. 按书名、作者、ISBN 关键词检索"]
    assert text_coverage("一句原文", None) == (0.0, ["一句原文"])


def test_text_coverage_detects_missing_short_constraints():
    text = "禁止转借\n禁。\n免票。\n限制：无\n0\n"
    labels = {1: "rules", 2: "skip", 3: "skip", 4: "rules", 5: "skip"}
    doc = build_from_labels("图书借阅管理系统", text, labels)
    items = doc["chapters"]["rules"]["items"]
    assert items == ["禁止转借", "禁。", "免票。", "限制：无", "0"]
    assert text_coverage(text, doc) == (1.0, [])

    items[:] = ["禁止转借", "本月免票。", "限制："]
    ratio, missing = text_coverage(text, doc)
    assert ratio < 1.0 and missing == ["禁。", "免票。", "限制：无", "0"]


def test_text_coverage_detects_missing_short_table_cells():
    text = "| 条件 | 额度 |\n| --- | --- |\n| 新用户 | 0 |\n| 其他用户 | 100 |\n"
    doc = build_from_labels("图书借阅管理系统", text, {1: "table.items"})
    assert text_coverage(text, doc) == (1.0, [])

    doc["chapters"]["data_scope"]["items"][0] = "新用户"
    ratio, missing = text_coverage(text, doc)
    assert ratio < 1.0 and missing == ["表格单元格：0"]


# ---------------------------------------------------------------------------
# AI 辅助归类：格式有出入的原文，按标签搬运
# ---------------------------------------------------------------------------

LOOSE_TEXT = """高校社团活动管理系统需求书
第一章 项目概述
本系统用于高校社团的活动发布、报名与签到管理，面向学生、社团负责人和团委教师。
1.1 建设内容
包括活动管理、成员管理、场地申请与数据统计四个部分。
第二章 用户角色
学生：浏览活动并报名参加。
社团负责人：发布活动、审核报名、组织签到。
团委教师：审核场地申请，查看全校活动统计。
第三章 功能模块
3.1 活动管理模块
发布活动、修改活动信息、取消活动。
3.2 报名管理模块
学生在线报名，负责人审核报名名单。
第四章 其他要求
系统响应时间不超过 2 秒。
支持同时 200 人在线。
| 层级 | 技术 | 版本 |
| --- | --- | --- |
| 后端 | Spring Boot | 3.2 |
| 前端 | Vue | 3.4 |
"""

# 模拟 AI 给出的标签：块编号见 iter_blocks（空行不计，一段表格算一块）。
# 故意包含漏标（第 6、14 行）、错标（第 2 行的章标题被标成功能点）、把有内容的行标成 skip（第 17 行）。
LOOSE_LABELS = {
    1: "skip", 2: "functions.point", 3: "goal", 4: "scope", 5: "scope", 7: "roles.name", 8: "roles.point",
    9: "roles.point", 11: "functions.module", 12: "functions.point", 13: "functions.module", 16: "rules",
    17: "skip", 18: "table.stack",
}

# 章名不在九章关键词里（「绪论」「系统分析」「系统设计」）：规则认不出章标题，只能靠 AI 的 heading 标签
ODD_HEADING_TEXT = (
    "档案系统需求书\n第一章 绪论\n建设一套档案管理系统。\n第二章 系统分析\n1. 档案录入\n"
    "第三章 系统设计\n系统采用 B/S 架构。\n"
)
ODD_HEADING_LABELS = {2: "heading", 3: "goal", 4: "heading", 5: "functions.point", 6: "heading", 7: "tech.intro"}


def test_build_from_labels_moves_text_verbatim():
    assert not is_nine_chapter_text(LOOSE_TEXT)  # 格式有出入：规则解析不认，需要 AI 归类
    doc = build_from_labels("高校社团活动管理系统", LOOSE_TEXT, LOOSE_LABELS)
    assert doc["mode"] == "ai_imported" and doc["title"] == "高校社团活动管理系统需求书"
    ch = doc["chapters"]
    assert ch["goal"]["paragraphs"] == ["本系统用于高校社团的活动发布、报名与签到管理，面向学生、社团负责人和团委教师。"]
    assert ch["scope"]["items"] == ["1.1 建设内容", "包括活动管理、成员管理、场地申请与数据统计四个部分。"]
    assert [(r["name"], r["points"]) for r in ch["roles"]["roles"]] == [
        ("学生", ["浏览活动并报名参加。"]),
        ("社团负责人", ["发布活动、审核报名、组织签到。"]),
        ("团委教师", ["审核场地申请，查看全校活动统计。"]),
    ]
    # 没有分组标题：模块都归在默认分组下；漏标的第 14 行跟着上一条走，进了「报名管理模块」
    assert [(g["name"], [(m["name"], m["points"]) for m in g["modules"]]) for g in ch["functions"]["groups"]] == [
        ("功能需求", [
            ("活动管理模块", ["发布活动、修改活动信息、取消活动。"]),
            ("报名管理模块", ["学生在线报名，负责人审核报名名单。"]),
        ]),
    ]
    # 被 AI 标成 skip 的第 17 行有实际内容：不能丢，仍然进了业务规则
    assert ch["rules"]["items"] == ["系统响应时间不超过 2 秒。", "支持同时 200 人在线。"]
    assert ch["tech"]["stack_table"] == [["后端", "Spring Boot", "3.2"], ["前端", "Vue", "3.4"]]
    assert ch["database"]["tables"] == [] and ch["scenarios"]["items"] == []  # 原文没有的章节留空
    assert text_coverage(LOOSE_TEXT, doc) == (1.0, [])


def test_build_from_labels_without_any_labels_keeps_everything():
    """AI 一个标签都没给对（全部漏标）：所有文字跟着走，内容一行不丢。"""
    doc = build_from_labels("高校社团活动管理系统", LOOSE_TEXT, {})
    ratio, missing = text_coverage(LOOSE_TEXT, doc)
    assert ratio == 1.0 and missing == []
    assert "支持同时 200 人在线。" in _flat(doc)


def test_build_from_labels_drops_ai_marked_headings():
    """章名不在九章关键词里的文档：AI 标 heading 的章标题行不进正文（章节名由九章结构提供）。"""
    assert scan_chapters(ODD_HEADING_TEXT.splitlines()).headings == []
    doc = build_from_labels("档案系统", ODD_HEADING_TEXT, ODD_HEADING_LABELS)
    ch = doc["chapters"]
    assert ch["goal"]["paragraphs"] == ["建设一套档案管理系统。"]
    assert ch["functions"]["groups"][0]["modules"][0]["points"] == ["档案录入"]
    assert ch["tech"]["intro"] == "系统采用 B/S 架构。"
    skipped = ai_skipped_lines(ODD_HEADING_TEXT.splitlines(), ODD_HEADING_LABELS)
    assert skipped == {1, 3, 5} and text_coverage(ODD_HEADING_TEXT, doc, skip_lines=skipped) == (1.0, [])

    # AI 把有内容的句子标成 heading：它们不是章标题的形态，照常保留（跟着上一条内容走），内容不丢
    wrong = {**ODD_HEADING_LABELS, 3: "heading", 7: "heading"}
    doc = build_from_labels("档案系统", ODD_HEADING_TEXT, wrong)
    assert doc["chapters"]["goal"]["paragraphs"] == ["建设一套档案管理系统。"]
    assert doc["chapters"]["functions"]["groups"][0]["modules"][0]["points"] == ["档案录入", "系统采用 B/S 架构。"]
    assert ai_skipped_lines(ODD_HEADING_TEXT.splitlines(), wrong) == {1, 3, 5}

    # 「8.1 技术栈」「8.2 项目结构」这类小节标签：导出时由渲染端固定提供标题，不进正文；
    # 但它们表明后面是技术架构的内容——紧跟其后的表格、目录行各归各位
    tech_text = ("系统需求书\n技术说明如下。\n8.1 技术栈\n| 层级 | 技术 |\n| --- | --- |\n| 后端 | Django |\n"
                 "8.2 项目结构\nbackend/：后端代码\n")
    tech_labels = {2: "tech.intro", 3: "heading", 4: "table.stack", 5: "tech.structure", 6: "tech.structure"}
    doc = build_from_labels("系统", tech_text, tech_labels)
    tech = doc["chapters"]["tech"]
    assert tech["intro"] == "技术说明如下。" and tech["stack_table"] == [["后端", "Django"]]
    assert tech["structure"] == [{"dir": "backend/", "desc": "后端代码"}]
    skipped = ai_skipped_lines(tech_text.splitlines(), tech_labels)
    assert skipped == {2, 6}
    assert text_coverage(tech_text, doc, skip_lines=skipped) == (1.0, [])


def test_build_from_labels_keeps_numbered_content_mislabeled_as_headings():
    text = "前台服务\n5.1 读者必须免押金\n1. 免票\n"
    labels = {1: "functions.group", 2: "heading", 3: "heading"}
    doc = build_from_labels("图书借阅管理系统", text, labels)
    assert not ai_skipped_lines(text.splitlines(), labels)
    assert doc["chapters"]["functions"]["groups"][0]["modules"][0]["points"] == ["5.1 读者必须免押金", "免票"]
    assert text_coverage(text, doc) == (1.0, [])


def test_build_from_labels_tables_and_noise():
    """页码、目录这类噪音行才允许 skip；角色表、数据库表各归各位，表名取自表标题行。"""
    text = (
        "社团系统需求书\n目  录\n一、项目目标 ........ 1\n第 1 页 共 8 页\n"
        "本项目面向高校社团，提供活动发布与报名管理。\n系统角色如下：\n"
        "| 角色 | 权限 |\n| --- | --- |\n| 管理员 | 全部权限 |\n"
        "数据库表设计\n用户表（user）\n"
        "| 字段名 | 类型 | 说明 |\n| --- | --- | --- |\n| id | BIGINT | 主键 |\n"
    )
    labels = {1: "skip", 2: "skip", 3: "skip", 4: "skip", 5: "goal", 6: "skip", 7: "table.roles",
              8: "database.intro", 9: "database.table", 10: "table.db"}
    doc = build_from_labels("社团系统", text, labels)
    ch = doc["chapters"]
    # 第 6 行被 AI 标成 skip，但它有内容：跟着上一条走，没有丢
    assert ch["goal"]["paragraphs"] == ["本项目面向高校社团，提供活动发布与报名管理。", "系统角色如下："]
    assert [(r["name"], r["points"]) for r in ch["roles"]["roles"]] == [("管理员", ["全部权限"])]
    assert ch["database"]["intro"] == "数据库表设计"
    assert [(t["name"], t["columns"]) for t in ch["database"]["tables"]] == [
        ("用户表（user）", [["id", "BIGINT", "主键"]]),
    ]
    ratio, missing = text_coverage(text, doc)
    assert ratio == 1.0 and missing == []


def test_parse_rules_first_then_ai_then_raw(monkeypatch):
    """「解析原文」的顺序：规则 → AI 归类 → 原文直用。"""
    from app.services import ai_quota
    from app.services.docgen import ai as ai_module
    from app.services.docgen import parse

    calls = []

    def fake_classify(db, text, *, title="", order_id=None, user_id=None):
        calls.append((title, order_id, user_id))
        return dict(LOOSE_LABELS)

    monkeypatch.setattr(ai_module, "ai_available", lambda db: True)
    monkeypatch.setattr(ai_module, "classify_lines_by_ai", fake_classify)
    monkeypatch.setattr(ai_quota, "ensure_ai_quota", lambda db, user_id: None)

    # 1) 标准九章文档：规则解析，不调 AI
    result = parse.parse_source_text("图书借阅管理系统", NINE_CHAPTER_TEXT, db=object())
    assert (result.parser, result.coverage) == ("rules", 1.0)
    assert result.document["mode"] == "imported" and "九章结构解析" in result.note
    assert calls == []

    # 2) 格式有出入的文档：AI 归类，标签决定文字放哪一章
    result = parse.parse_source_text("高校社团活动管理系统", LOOSE_TEXT, db=object(), order_id="260101-001", user_id=1)
    assert (result.parser, result.coverage) == ("ai", 1.0)
    assert result.document["mode"] == "ai_imported" and "AI 辅助归类" in result.note
    assert calls == [("高校社团活动管理系统", "260101-001", 1)]
    assert result.document["chapters"]["rules"]["items"] == ["系统响应时间不超过 2 秒。", "支持同时 200 人在线。"]

    # 3) AI 失败：原文直用，一字不改，说明原因
    def broken(db, text, **kwargs):
        raise ai_module.AIGenerationError("DeepSeek 返回 500")

    monkeypatch.setattr(ai_module, "classify_lines_by_ai", broken)
    result = parse.parse_source_text("高校社团活动管理系统", LOOSE_TEXT, db=object())
    assert result.parser == "raw" and result.document["mode"] == "raw"
    assert result.document["raw_text"] == LOOSE_TEXT and "AI 解析失败" in result.note


def test_parse_without_ai_keeps_raw_text(monkeypatch):
    from app.services.docgen import ai as ai_module
    from app.services.docgen import parse

    # 没传 db：不使用 AI
    result = parse.parse_source_text("高校社团活动管理系统", LOOSE_TEXT)
    assert result.parser == "raw" and result.document["raw_text"] == LOOSE_TEXT
    assert "无法解析成九章" in result.note and "仅使用本地规则" in result.note
    # 传了 db 但 AI 没配置：同上
    monkeypatch.setattr(ai_module, "ai_available", lambda db: False)
    result = parse.parse_source_text("高校社团活动管理系统", LOOSE_TEXT, db=object())
    assert result.parser == "raw" and "未配置 AI" in result.note


def test_parse_rejects_low_coverage(monkeypatch):
    """解析结果的原文保留率不够：不采用，按原文展示并说明。"""
    from app.services.docgen import ai as ai_module
    from app.services.docgen import importer, parse

    monkeypatch.setattr(ai_module, "ai_available", lambda db: True)
    monkeypatch.setattr(ai_module, "classify_lines_by_ai", lambda db, text, **kw: dict(LOOSE_LABELS))
    monkeypatch.setattr(importer, "text_coverage", lambda text, doc, **kwargs: (0.5, ["丢了一行"]))
    result = parse.parse_source_text("高校社团活动管理系统", LOOSE_TEXT, db=object())
    assert result.parser == "raw" and result.document["raw_text"] == LOOSE_TEXT
    assert "保留率为 50.00%" in result.note
    # 规则解析保留率不够时同样不采用（转而尝试 AI）
    result = parse.parse_source_text("图书借阅管理系统", NINE_CHAPTER_TEXT, db=object())
    assert result.parser == "raw"

    # 即使整体保留比例接近 100%，短约束缺失也会回退到原文。
    monkeypatch.setattr(importer, "text_coverage", lambda text, doc, **kwargs: (0.999, ["禁"]))
    result = parse.parse_source_text("图书借阅管理系统", NINE_CHAPTER_TEXT, db=object())
    assert result.parser == "raw" and result.document["raw_text"] == NINE_CHAPTER_TEXT
