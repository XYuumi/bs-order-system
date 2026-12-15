"""从客户资料提取明确选型，供订单回填与参考生成共用。"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .importer import _parse_md_table, _split_md_row, iter_blocks, scan_chapters
from .parse import system_document
from .template import _BACKENDS, _DATABASES, _FRONTENDS, _LANGUAGES, _SPRING_FAMILY, _tech_matches, selection_conflict

_NAMES = {
    "后端": "|".join(_BACKENDS.values()),
    "前端": _FRONTENDS + r"|Element\s*(?:Plus|UI)|HTML|CSS",
    "数据库": _DATABASES,
    "语言": _LANGUAGES + r"|JDK",
}
_CORE_ORDER = ("后端", "前端", "数据库", "语言", "数据处理", "其他")
_EMPTY_CHOICES = {"", "无", "暂无", "待定", "未指定", "待确认", "技术选型", "技术", "-", "—"}
_TECH_HEADING = re.compile(r"^(?:#{1,6}\s+)?(?:技术选型|技术架构|技术栈|技术要求|开发环境)\s*[：:]?$")
_TABLE_LAYER = re.compile(r"^(?:层级|层次|类别|分类|模块|环节|开发环节|技术层级|技术层次|技术组件|技术类别)$")
_TABLE_SELECTION = re.compile(
    r"^(?:技术(?:栈|方案|选型|组件|框架|名称)?|采用技术|选用技术|主要技术|选型(?:方案|技术)?|框架(?:名称)?|组件(?:名称)?)$"
)
_UNSELECTED = re.compile(
    r"不(?:使用|采用|选用|允许|要求)|不要|不得|无需|禁用|禁止|"
    r"可选|可(?:以)?(?:使用|采用|选用)|备选|待定|例如|比如|而非|而不是|或者?|二选一"
)
_CHOICE = re.compile(r"采用|选用|使用|基于|选定|选择|必须|指定|限定|固定|技术(?:栈|选型)\s*(?:为|是|[：:])")
_TECH_CONTEXT = re.compile(r"技术|前端|后端|服务端|框架|数据库|开发语言|编程语言|运行环境|采用|选用|必须|只允许|(?:系统|平台|项目|应用)\s*(?:基于|使用)|基于.+开发")
_CLAUSE = re.compile(r"[，,；;。！？\n]|(?<=\S)\.(?=\s|$)")
_LAYER_PREFIX = re.compile(
    r"^(?:[-*•]|\d+(?:\.\d+)*[.、]?)?\s*"
    r"(?P<layer>前端(?:框架|技术)?|后端(?:框架|技术)?|服务端(?:框架|技术)?|"
    r"数据库(?:选型)?|数据存储|开发语言|编程语言|桌面框架|运行环境)\s*[：:]\s*"
)


def _layer(layer: str) -> str:
    if any(word in layer for word in ("数据库", "数据存储", "持久化数据库")):
        return "数据库"
    if any(word in layer for word in ("后端", "服务端", "桌面框架", "桌面界面框架", "微服务", "服务框架")):
        return "后端"
    if any(word in layer for word in ("前端", "客户端", "页面框架", "小程序")):
        return "前端"
    if any(word in layer for word in ("运行环境", "开发语言", "编程语言", "语言")):
        return "语言"
    if any(word in layer for word in ("采集", "数据处理", "可视化", "展示")):
        return "数据处理"
    return "其他"


def _table_rows(raw) -> list[list[str]]:
    if not isinstance(raw, list):
        return []
    rows = []
    for row in raw:
        if not isinstance(row, (tuple, list)) or len(row) < 2 or not all(isinstance(cell, str) for cell in row):
            continue
        label, technology, *description = [cell.strip() for cell in row]
        if technology not in _EMPTY_CHOICES and not _UNSELECTED.search(technology):
            rows.append([label, technology, " / ".join(description)])
    return rows


def _prose_rows(text: str, *, in_technology_chapter: bool = True) -> list[list[str]]:
    rows = []
    for clause in _CLAUSE.split(text):
        clause = clause.strip()
        explicit = _LAYER_PREFIX.match(clause)
        choice = _CHOICE.search(clause)
        if _UNSELECTED.search(clause) or not (explicit or choice):
            continue
        if not in_technology_chapter and not explicit and not _TECH_CONTEXT.search(clause):
            continue
        value = clause[explicit.end():] if explicit else clause[choice.end():]
        if not value.strip():
            continue
        if explicit:
            label = explicit["layer"]
            layer = _layer(label)
            names = _NAMES[layer] + ("|" + _LANGUAGES if layer in ("后端", "前端") else "")
            matches = _tech_matches(value, names)
            if matches:
                rows.append([label, " + ".join(matches), ""])
            elif re.fullmatch(r"[A-Za-z][A-Za-z0-9.+# /_-]{0,45}", value):
                rows.append([label, value, ""])
        else:
            for label, names in _NAMES.items():
                matches = _tech_matches(value, names)
                if matches:
                    rows.append([label, " + ".join(matches), ""])
    return rows


_ALIASES = {
    "postgres": "postgresql", "jdk": "java", "mssql": "sqlserver",
    "servlet": "jsp", "golang": "go", "springcloudalibaba": "springcloud",
    "tarojs": "taro", "vuejs": "vue", "reactjs": "react", "expressjs": "express",
}
_VERSION = re.compile(r"[ \t]*v?(\d+(?:\.(?:\d+|x))*)$", re.I)
_VERSION_NOTE = re.compile(r"^(?:v\s*|版本\s*)?(\d+(?:\.(?:\d+|x))*)(?![\w.])", re.I)


def _tech_key(value: str) -> str:
    name = re.sub(r"[ ._-]+", "", _VERSION.sub("", value.lower()))
    return _ALIASES.get(name, name)


def _keys(text: str, layer: str) -> set[str]:
    # “Java Web”是平台名，避免把其中的 Java 再当成独立的语言行要求。
    if layer == "语言":
        text = re.sub(_BACKENDS["javaweb"], "", text, flags=re.I)
    keys = {_tech_key(value) for value in _tech_matches(text, _NAMES[layer])}
    if keys & _SPRING_FAMILY:
        keys.update(("spring", "javaweb"))
    if "jsp" in keys:
        keys.add("javaweb")
    if keys & {"微信小程序", "支付宝小程序", "抖音小程序"}:
        keys.add("小程序")
    if keys & {"nestjs", "express", "koa", "koajs", "fastify"}:
        keys.add("nodejs")
    if layer == "前端" and (core := keys - {"elementplus", "elementui", "html", "css"}):
        return core
    return keys


def _row_keys(rows: list, layer: str) -> set[str]:
    if layer == "语言":
        return {key for _, value, *description in rows for key in _keys(" ".join([value, *description]), layer)}
    return {key for label, value, *_ in rows if _layer(label) == layer for key in _keys(value, layer)}


def _versions(text: str, layer: str, description: str = "") -> dict[str, str]:
    matches = _tech_matches(text, _NAMES[layer])
    versions = {}
    for tech in matches:
        if version := _VERSION.search(tech):
            versions[_tech_key(tech)] = version[1]
    if matches and (version := _VERSION_NOTE.match(description)):
        versions.setdefault(_tech_key(matches[0]), version[1])
    return versions


def _row_versions(rows: list, layer: str) -> dict[str, str]:
    versions = {}
    for label, value, *description in rows:
        if _layer(label) == layer:
            versions.update(_versions(value, layer, " ".join(description)))
    return versions


def _version_conflict(expected: dict[str, str], actual: dict[str, str]) -> bool:
    for key in expected.keys() & actual.keys():
        versions = zip(expected[key].lower().split("."), actual[key].lower().split("."))
        if any(left != right and "x" not in (left, right) for left, right in versions):
            return True
    return False


def _selection_table(header: list[str], in_tech: bool) -> bool:
    if len(header) < 2:
        return False
    if _TABLE_SELECTION.fullmatch(header[1]):
        return in_tech or bool(_TABLE_LAYER.fullmatch(header[0]) or "选型" in header[1])
    return in_tech and len(header) > 2 and bool(_TABLE_LAYER.fullmatch(header[0])) and "版本" in header[2]


def _row_identity(label: str) -> str:
    layer = _layer(label)
    return label if layer == "其他" else layer


@dataclass
class SourceTechnology:
    rows: list[list[str]]
    table_rows: list[list[str]]

    @property
    def label(self) -> str | None:
        picks = []
        for layer in _CORE_ORDER:
            candidates = [row[1] for row in self.rows if _layer(row[0]) == layer and row[1] not in picks]
            picks.extend(candidates if layer == "其他" else candidates[:1])
        return " + ".join(picks[:3])[:100] or None

    def conflicts_with(self, preference: str | None) -> bool:
        if not preference:
            return False
        if selection_conflict("", preference, self.rows, ""):
            return True
        for layer in _NAMES:
            expected = _keys(preference, layer)
            actual = _row_keys(self.rows, layer)
            if layer == "数据库":
                expected, actual = expected - {"redis"}, actual - {"redis"}
            if expected and actual and expected.isdisjoint(actual):
                return True
            if _version_conflict(_row_versions(self.rows, layer), _versions(preference, layer)):
                return True
        return False

    def agrees_with_generation(self, rows: list, database_intro: str) -> bool:
        if selection_conflict("", self.label, rows, database_intro):
            return False
        for layer in _NAMES:
            source = _row_keys(self.rows, layer)
            output = _row_keys(rows, layer)
            # 同层至少出现一个已选核心技术，完整的原表由参考生成直接沿用。
            if source and source.isdisjoint(output):
                return False
            required_versions = _row_versions(self.rows, layer)
            if _version_conflict(required_versions, _row_versions(rows, layer)):
                return False
            if layer == "数据库" and _version_conflict(required_versions, _versions(database_intro, layer)):
                return False
        return True

    def merge_generation_rows(self, rows: list[list[str]]) -> list[list[str]]:
        """保留原有选型，只接受客户未选层级的生成补充。"""
        occupied = {_row_identity(row[0]) for row in self.rows}
        return self.rows + [row for row in rows if _row_identity(row[0]) not in occupied]


def fill_source_stack_table(document: dict, parser: str, technology: SourceTechnology) -> bool:
    """规则或归类成功且原文无表时，将明确技术要求整理成选型表。"""
    if parser not in {"rules", "ai"} or not technology.label:
        return False
    tech = document["chapters"]["tech"]
    if not tech.get("stack_table"):
        tech["stack_table"] = technology.rows
        return True
    return False


def source_technology(text: str | None) -> SourceTechnology:
    """优先读取技术选型表，技术栈文字只补充表中没有明确选型的层级。"""
    text = text or ""
    system = system_document(text)
    if system is not None:
        chapters = system["chapters"]
        tech, database = chapters.get("tech"), chapters.get("database")
        table = _table_rows(tech.get("stack_table")) if isinstance(tech, dict) else []
        prose = "\n".join(chapter["intro"] for chapter in (tech, database)
                          if isinstance(chapter, dict) and isinstance(chapter.get("intro"), str))
        primary = _prose_rows(prose)
        extra = []
    else:
        lines = text.splitlines()
        scan = scan_chapters(lines)
        headings = dict(scan.headings)
        headings.update(dict.fromkeys(scan.unmapped))
        table = []
        other_tables = []
        primary = []
        extra = []
        chapter = None
        for block in iter_blocks(lines):
            if block.start in headings:
                chapter = headings[block.start]
            elif block.is_table:
                header = _split_md_row(lines[block.start])
                if _selection_table(header, chapter == "tech"):
                    destination = table if chapter == "tech" else other_tables
                    destination.extend(_table_rows(_parse_md_table(lines[block.start:block.end])))
            elif _TECH_HEADING.match(block.text):
                chapter = "tech"
            else:
                in_chapter = chapter in {"tech", "database"}
                destination = primary if in_chapter else extra
                destination.extend(_prose_rows(block.text, in_technology_chapter=in_chapter))
        table = table or other_tables

    rows = list(table)
    occupied = {_layer(row[0]) for row in rows}
    for row in primary + extra:
        layer = _layer(row[0])
        if layer not in occupied:
            rows.append(row)
            occupied.add(layer)
    return SourceTechnology(rows, table)
