"""原文需求书 → 九章结构化导入（不改写内容）。

用途：「解析原文」把上传的需求书整理成九章结构，用户即可像 AI 生成稿一样逐条编辑、
表格化查看与导出 Word。这里提供两条路径，都只搬位置、不改文字：

- 规则解析 text_to_doc：原文本身就是九章格式（本系统导出的 Word / TXT，或按九章写的文档）时，
  按章标题拆进九章；
- AI 辅助归类 build_from_labels：格式有出入的原文，由 AI 给每一行打「归哪一章」的标签
  （见 services.docgen.parse），这里按标签把原文逐行搬进九章。

两条路径都解析不了时，调用方回落到原文直用（mode=raw）。

- 章节识别：先找出所有「像章标题」的行（带章级序号 + 九章关键词），再按编号风格取
  「序号递增的最长链」，只认链上的行是章标题。正文里恰好带章节关键词的编号条目
  （如「1. 具备普通组员的全部功能」「2. 查看交付要求」）因此不会被误判成章标题；
- 表格识别：extract.py 输出的 Markdown 表格语法（| 分隔 + |---| 行）；
- 内容原样搬运：不做改写、总结、补齐或截断，原文没有的章节留空待用户补充；
- text_coverage：算出原文有多少字保留在了解析结果里，保留率不够就不采用这次解析。
"""
from __future__ import annotations

import re
from bisect import bisect_left
from dataclasses import dataclass, field

from .template import build_empty_doc

# 关键词 → 章节键；命中多个时取最长的那一个（「数据范围」归 data_scope，不被 scope 的「范围」抢走）
CHAPTER_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("goal", ("项目目标", "项目背景", "背景与目标", "概述", "简介", "项目介绍", "建设意义")),
    ("scope", ("建设范围", "范围", "建设内容", "内容", "总体设计", "总体方案")),
    ("roles", ("角色定义", "角色", "用户角色", "用户类型", "身份", "权限设计", "权限")),
    ("scenarios", ("业务场景", "场景", "业务流程", "流程", "用例")),
    ("functions", ("功能需求", "功能", "需求分析", "模块", "功能模块", "需求")),
    ("rules", ("业务规则", "规则", "约束", "要求", "规范", "非功能", "其他说明")),
    ("data_scope", ("数据范围", "实体", "数据描述", "数据需求", "数据项")),
    ("tech", ("技术架构", "技术选型", "架构", "技术", "选型", "运行环境", "开发环境")),
    ("database", ("数据库设计", "数据库", "表设计", "表结构", "数据表", "数据结构")),
]

# 「解析原文」时规则解析的门槛：原文至少含九章中的这么多个章节，且没有九章之外的章
DIRECT_IMPORT_MIN_CHAPTERS = 6

# AI 辅助归类的标签：原文的每一行 / 表格块归到九章的哪个位置（提示词与 build_from_labels 共用）
PARSE_LABELS: frozenset[str] = frozenset({
    "skip",        # 没有信息量的行：文档大标题、页码、目录
    "heading",     # 章标题行本身
    "goal", "scope", "scenarios", "rules", "data_scope",
    "roles.name", "roles.point",
    "functions.group", "functions.module", "functions.point",
    "tech.intro", "tech.structure",
    "database.intro", "database.table",
    "table.stack", "table.db", "table.roles", "table.items",
})

_CN_DIGITS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}

# 章级序号的四种写法（= 四种「编号风格」）：一、/第一章/（一）/1.。
# 正文里的编号条目（「1. 登录系统」）与阿拉伯数字章序号写法相同，靠后面的链式筛选区分。
_SEP = r"\s*[、.．:：]?\s*"
_HEAD_FORMS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("di", re.compile(r"^第\s*([一二三四五六七八九十\d]{1,3})\s*[章节部分]" + _SEP)),
    ("paren", re.compile(r"^[（(]\s*([一二三四五六七八九十\d]{1,3})\s*[)）]" + _SEP)),
    ("cn", re.compile(r"^([一二三四五六七八九十]{1,3})" + _SEP)),
    ("ar", re.compile(r"^(\d{1,2})" + _SEP)),
)
# 同上，但序号后必须紧跟分隔符或空白：用于识别「归不进九章的章标题」，
# 避免「一体化平台」「2024 年」这类以数字开头的正文被当成章标题
_SEP_STRICT = r"(?:\s*[、.．:：]|\s+)\s*"
_HEAD_FORMS_STRICT: dict[str, re.Pattern[str]] = {
    "di": re.compile(r"^第\s*([一二三四五六七八九十\d]{1,3})\s*[章节部分]" + _SEP_STRICT),
    "paren": re.compile(r"^[（(]\s*([一二三四五六七八九十\d]{1,3})\s*[)）]" + _SEP_STRICT),
    "cn": re.compile(r"^([一二三四五六七八九十]{1,3})" + _SEP_STRICT),
    "ar": re.compile(r"^(\d{1,2})" + _SEP_STRICT),
}
# 章标题里不应出现的句内标点：带这些符号的是正文条目
_SENTENCE_PUNCT = re.compile(r"[，；。！？、,;]")
_TAIL_PAREN = re.compile(r"[（(][^（）()]*[)）]\s*$")

# 子级编号：5.1（分组 / 节标题）、5.1.1（模块标题）
_SUB_NUM_3 = re.compile(r"^\d{1,2}\.\d{1,2}\.\d{1,2}\s*[、.．:：]?\s*")
_SUB_NUM = re.compile(r"^\d{1,2}\.\d{1,2}\s*[、.．:：]?\s*")
_MD_SEP = re.compile(r"^\|(\s*:?-{2,}:?\s*\|)+$")
# 条目前缀：• / - / 1. / 2、 / 3) / （4）；「1.5 倍」这类小数开头的不算
_BULLET = re.compile(r"^(?:[•·\-–*]|\d{1,2}(?:[、)）]|[.．](?!\d))|[（(]\d{1,2}[)）])\s*")
_SQL_TYPE = re.compile(
    r"\b(VARCHAR|BIGINT|INT|INTEGER|DATETIME|DATE|TIME|TEXT|DECIMAL|CHAR|TINYINT|SMALLINT|"
    r"FLOAT|DOUBLE|BOOLEAN|BOOL|LONGTEXT|TIMESTAMP|ENUM)\b", re.I
)
# 「名称：说明」：功能章节里没有子标题时，每个条目自成一个模块
_NAME_DEF = re.compile(r"^(.{1,12})\s*[：:]\s*(.+)$")
# 「权限：…」「职责：…」这类属性说明行不是在定义新角色
_ROLE_ATTR = ("权限", "职责", "说明", "功能", "描述", "备注", "要求", "范围", "数据", "操作", "义务", "任务")
# 标题前的括号序号：（一）/ (2)
_PAREN_NUM = re.compile(r"^[（(]\s*[一二三四五六七八九十\d]{1,3}\s*[)）]\s*")
# 项目结构行：目录/文件路径 + 冒号 + 说明；路径可由多个路径用 、 , / 连接
_PATH = r"[A-Za-z0-9_.\-][A-Za-z0-9_./\\\-]*"
_DIR_LINE = re.compile(rf"^(?P<first>{_PATH})(?:\s*[、,，/]\s*{_PATH})*[：:]\s*(?P<desc>.+)$")

_ITEM_CHAPTERS = ("scope", "scenarios", "rules", "data_scope")
# 技术架构里的小节标签（「8.1 技术栈」「8.2 项目结构」）：导出 Word 时由渲染端固定提供标题，不进正文
_TECH_SECTION = re.compile(r"^\d{1,2}\.\d{1,2}\s*(?:技术栈|技术选型|技术架构|技术说明|项目结构|目录结构|目录说明)\s*$")
# 文档里确实没有信息量的行：页码、页眉页脚、目录标题、分隔线
_NOISE_LINE = re.compile(
    r"^(?:第\s*\d+\s*页.*|.*共\s*\d+\s*页|目\s*录|[\d\s]*[-=*~_·.．…]{3,})$"
)
_TOC_LINE = re.compile(r"[.．·…]{4,}\s*\d{0,4}$")  # 目录条目：点线引导 + 页码
_TABLE_PREFIX = re.compile(r"^(?:表名|表)\s*[:：]\s*")


def _looks_like_db_table(rows: list[list[str]]) -> bool:
    """按内容特征判断是否数据库表：任一前3行单元格含 SQL 类型关键字。"""
    flat = " ".join(c for r in rows[:3] for c in r)
    return bool(_SQL_TYPE.search(flat))


def _looks_like_stack_table(rows: list[list[str]]) -> bool:
    """技术选型表特征：表头含 层级/技术/框架/选型/版本 等字样。"""
    head = " ".join(rows[0]) if rows else ""
    return any(k in head for k in ("层级", "技术", "框架", "选型", "版本"))


def _looks_like_dir(token: str) -> bool:
    """像目录或文件路径（含斜杠或扩展名点），而不是「Vue3」「JDK17」这类普通词。"""
    return any(ch in token for ch in "/\\.")


def _cn_number(text: str) -> int | None:
    """中文数字（一 ~ 九十九）或阿拉伯数字转整数；识别不了返回 None。"""
    value = text.strip()
    if value.isdigit():
        return int(value)
    if "十" in value:
        left, _, right = value.partition("十")
        if (left and left not in _CN_DIGITS) or (right and right not in _CN_DIGITS):
            return None
        return (_CN_DIGITS[left] if left else 1) * 10 + (_CN_DIGITS[right] if right else 0)
    return _CN_DIGITS.get(value)


def _chapter_key(rest: str) -> tuple[str | None, int]:
    """章标题文字（已去掉序号）对应的章节键；返回 (章节键, 关键词之外的字数)。

    关键词之外最多允许 6 个字（容得下「核心业务场景」「数据实体设计」「非功能性需求」），
    防止把「具备普通组员的全部功能」这类带关键词的句子当成章标题。
    """
    core = _TAIL_PAREN.sub("", rest).strip(" ：:")
    # 仅识别完整章名，避免把「用户分析功能」或「用户需求分析」划进角色定义。
    if core in {"用户分析", "系统用户分析", "目标用户分析", "用户群体分析"}:
        return "roles", 0
    best_key, best_len = None, 0
    for key, words in CHAPTER_KEYWORDS:
        for word in words:
            if len(word) > best_len and word in core:
                best_key, best_len = key, len(word)
    outside = len(core) - best_len
    if best_key is None or outside > 6:
        return None, outside
    return best_key, outside


def _chapter_candidate(line: str) -> tuple[str, int, str | None, int] | None:
    """判断一行是否具有「章标题」的形态。

    返回 (编号风格, 序号, 章节键, 关键词之外的字数)；章节键为 None 表示像章标题但归不进
    九章（如「十、售后服务」）。不是章标题形态返回 None。
    """
    text = re.sub(r"^#{1,6}\s+", "", line.strip())
    if not text or len(text) > 30:
        return None
    if _SUB_NUM_3.match(text) or _SUB_NUM.match(text):
        return None  # 子级编号（5.1 / 5.1.1）不是章标题
    for style, pattern in _HEAD_FORMS:
        match = pattern.match(text)
        if not match:
            continue
        rest = text[match.end():].strip()
        number = _cn_number(match.group(1))
        if number is None or not rest or len(rest) > 24:
            return None
        if _SENTENCE_PUNCT.search(rest) or rest.endswith(("。", "！", "？", "；", "，", ",", ".")):
            return None
        key, outside = _chapter_key(rest)
        if key is None and not _HEAD_FORMS_STRICT[style].match(text):
            return None  # 归不进九章，又没有明确的序号分隔符：按正文对待
        return style, number, key, outside
    return None


def _longest_chain(cands: list[tuple]) -> list[tuple]:
    """按出现顺序取「序号严格递增」的最长链；等长时取标题合计更短（更像章标题）的那条。

    正文里的编号条目在每个小节里从 1 重新计数，接不上章序号，因此进不了链。
    """
    if not cands:
        return []
    total = len(cands)
    count = [1] * total                    # 以第 i 个候选结尾的链上有几个章标题
    neg_outside = [-c[4] for c in cands]   # 链上关键词之外的总字数取负：越大越好
    prev = [-1] * total
    for i in range(total):
        for j in range(i):
            if cands[j][2] >= cands[i][2]:
                continue
            score = (count[j] + 1, neg_outside[j] - cands[i][4])
            if score > (count[i], neg_outside[i]):
                count[i], neg_outside[i], prev[i] = score[0], score[1], j
    end = max(range(total), key=lambda i: (count[i], neg_outside[i]))
    chain = []
    while end != -1:
        chain.append(cands[end])
        end = prev[end]
    return chain[::-1]


@dataclass
class ChapterScan:
    """章标题预扫描结果。"""
    style: str | None = None
    headings: list[tuple[int, str]] = field(default_factory=list)  # (行号, 章节键)，按出现顺序
    unmapped: list[int] = field(default_factory=list)              # 同一编号风格下归不进九章的章标题行号

    @property
    def keys(self) -> set[str]:
        return {key for _, key in self.headings}

    @property
    def is_nine_chapter(self) -> bool:
        """原文是否已是九章格式的需求书：章节数达到门槛，且没有九章之外的章。"""
        return len(self.keys) >= DIRECT_IMPORT_MIN_CHAPTERS and not self.unmapped


def scan_chapters(lines: list[str]) -> ChapterScan:
    """预扫描全文，确定哪些行是章标题。

    每种编号风格各找一条序号递增的最长链，选出主要风格后补齐明确的缺章。
    """
    cands: list[tuple] = []  # (行号, 编号风格, 序号, 章节键, 关键词之外的字数)
    for idx, line in enumerate(lines):
        cand = _chapter_candidate(line)
        if cand:
            cands.append((idx, *cand))
    scan = ChapterScan()
    chain: list[tuple] = []
    # 等长时优先「第X章」等明确章号，避免集合迭代顺序改变解析结果。
    for style, _ in _HEAD_FORMS:
        best = _longest_chain([c for c in cands if c[1] == style and c[3] is not None])
        if len(best) > len(chain):
            scan.style, chain = style, best
    if scan.style is None:
        return scan
    if scan.style != "di":
        # 例如「二、建设范围 / 第三章 用户分析 / 四、业务场景」。只补相邻标题间
        # 唯一缺失的序号，不能把正文里重新编号的条目当成章标题。
        for cand in cands:
            if cand[1] != "di" or cand[3] is None:
                continue
            pos = bisect_left(chain, cand)
            if 0 < pos < len(chain) and chain[pos - 1][2] + 1 == cand[2] == chain[pos][2] - 1:
                chain.insert(pos, cand)
    scan.headings = [(c[0], c[3]) for c in chain]
    # 同一风格下、序号接在章序列之后的非九章标题：原文带有九章之外的章，不能按九章原样导入
    sequence = [(c[0], c[2]) for c in chain]
    for cand in cands:
        if cand[1] != scan.style or cand[3] is not None:
            continue
        before = [number for idx, number in sequence if idx < cand[0]]
        if before and cand[2] > before[-1]:
            scan.unmapped.append(cand[0])
    return scan


def is_nine_chapter_text(text: str) -> bool:
    """原文是否已是九章格式的需求书（「解析原文」时据此决定能否直接按规则解析）。"""
    return scan_chapters(str(text or "").splitlines()).is_nine_chapter


def _is_sub_heading(line: str) -> str | None:
    """子级标题；返回去序号标题或 None。

    三级编号（5.1.1）→ 模块名；二级编号（5.1）→ 分组名 / 表名；
    带编号的行放宽到 60 字符（数据库表名含英文时较长）。
    """
    text = line.strip()
    if not text:
        return None
    pattern = _SUB_NUM_3 if _SUB_NUM_3.match(text) else _SUB_NUM if _SUB_NUM.match(text) else None
    if pattern is None:
        pass
    elif len(text) > 60:
        return None
    else:
        return pattern.sub("", text).strip(" ：:") or None
    if len(text) > 30:
        return None
    # 短行以冒号结尾 → 子标题
    if len(text) <= 16 and text.endswith(("：", ":")) and not _BULLET.match(text):
        return text.rstrip(" ：:")
    return None


def _is_group_heading(line: str) -> str | None:
    """二级编号（5.1、5.2）在功能章节中是分组标题（如"5.1 管理员端功能"）。"""
    text = line.strip()
    if not text or _SUB_NUM_3.match(text):
        return None
    if _SUB_NUM.match(text) and len(text) <= 60:
        return _SUB_NUM.sub("", text).strip(" ：:") or None
    return None


def _heading_text(line: str) -> str:
    """标题行的文字：去掉编号、列点与结尾冒号（「5.1.1 账户管理」「（一）用户端：」→「账户管理」「用户端」）。"""
    text = _PAREN_NUM.sub("", line.strip())
    for pattern in (_SUB_NUM_3, _SUB_NUM, _BULLET):
        text = pattern.sub("", text)
    return text.strip(" ：:") or line.strip()


def _name_def(line: str) -> tuple[str, str] | None:
    """「名称：说明」行（名称不超过 12 个字）：拆成 (名称, 说明)。"""
    m = _NAME_DEF.match(line)
    if not m or not m.group(2).strip():
        return None
    return m.group(1).strip(), m.group(2).strip()


def _role_def(line: str) -> tuple[str, str] | None:
    """「角色名：职责」定义行；「权限：…」「职责：…」这类属性说明不算。"""
    name_desc = _name_def(line)
    if name_desc and not name_desc[0].endswith(_ROLE_ATTR):
        return name_desc
    return None


def _table_name(line: str) -> str:
    """表标题行里的表名：去掉编号、「表名：」前缀与「…结构如下」尾巴。

    如「9.1 用户表」「表名：user」「用户表结构如下：」→「用户表」「user」「用户表」。
    """
    name = _TABLE_PREFIX.sub("", _heading_text(line))
    return re.sub(r"(?:结构)?(?:如下|所示)$", "", name).strip()


def _is_noise(line: str) -> bool:
    """确实没有信息量的行：页码 / 页眉页脚 / 目录条目 / 分隔线。"""
    text = line.strip()
    return bool(_NOISE_LINE.match(text) or _TOC_LINE.search(text))


def _split_md_row(line: str) -> list[str]:
    """只反转义表格分隔符和反斜杠，避免把路径中的反斜杠吞掉。"""
    body = line.strip()
    if body.startswith("|"):
        body = body[1:]
    if body.endswith("|"):
        body = body[:-1]
    cells, buf, esc = [], [], False
    for ch in body:
        if esc:
            if ch not in ("\\", "|"):
                buf.append("\\")
            buf.append(ch)
            esc = False
        elif ch == "\\":
            esc = True
        elif ch == "|":
            cells.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if esc:
        buf.append("\\")
    cells.append("".join(buf).strip())
    return cells


def _parse_md_table(lines: list[str]) -> list[list[str]] | None:
    """Markdown 表格块 → 数据行列表（首行表头不计）；不合法（缺分隔行）返回 None。"""
    if len(lines) < 2 or not all(l.strip().startswith("|") for l in lines):
        return None
    if not _MD_SEP.match(lines[1].strip()):
        return None
    rows = [_split_md_row(l) for l in lines[2:]]
    return [r for r in rows if any(c for c in r)] or None


# ---------------------------------------------------------------------------
# 九章文档的组装件：规则解析与 AI 辅助归类共用
# ---------------------------------------------------------------------------

def skeleton_doc(title: str, mode: str = "imported") -> dict:
    """空的九章文档 + 导入标记：章节与字段齐全，但不含任何内容（不拿模板内容填充）。"""
    return {**build_empty_doc(title), "mode": mode}  # 结构化导入：与 ai/manual 同渲染路径，可编辑


def _new_module(ch: dict, name: str) -> dict:
    if not ch["functions"]["groups"]:
        ch["functions"]["groups"].append({"name": "功能需求", "modules": []})
    module = {"name": name, "points": []}
    ch["functions"]["groups"][-1]["modules"].append(module)
    return module


def _default_module(ch: dict) -> dict:
    """功能点直接写在分组下（没有模块标题）时，归入一个以分组名命名的模块。"""
    name = ch["functions"]["groups"][-1]["name"] if ch["functions"]["groups"] else "功能需求"
    return _new_module(ch, "功能点" if name == "功能需求" else name)


def _keep_standalone_functions(ch: dict) -> None:
    """没有子项的分组标题以功能点保留，连续的独立条目放在一起。"""
    groups: list[dict] = []
    standalone: list[str] | None = None
    for group in ch["functions"]["groups"]:
        if group["modules"]:
            groups.append(group)
            standalone = None
            continue
        if standalone is None:
            standalone = []
            groups.append({"name": "功能需求", "modules": [{"name": "功能点", "points": standalone}]})
        standalone.append(group["name"])
    ch["functions"]["groups"] = groups


def _inline_function(ch: dict, line: str) -> dict | None:
    """「5.1 查询：按书名检索」自带正文，不能当作空分组丢掉。只拆第一个冒号。"""
    number = _SUB_NUM_3.match(line) or _SUB_NUM.match(line)
    if not number:
        return None
    parts = re.split(r"[：:]", line[number.end():], maxsplit=1)
    if len(parts) != 2 or not all(part.strip() for part in parts):
        return None
    name, description = (part.strip() for part in parts)
    if number.re is _SUB_NUM:
        ch["functions"]["groups"].append({"name": name, "modules": []})
        name = "功能说明"
    module = _new_module(ch, name)
    module["points"].append(description)
    return module


def _cover_lines(lines: list[str]) -> set[int]:
    """只认开头的标题。兼容旧版已保存的两行封面，不跳过正文里的「需求书」。"""
    present = (i for i, line in enumerate(lines) if line.strip())
    first = next(present, None)
    if first is None:
        return set()
    name = lines[first].strip()
    if name.startswith("|") or _chapter_candidate(name):
        return set()
    if name.endswith("需求书") and not re.search(r"[。！？；]", name):
        return {first}
    second = next(present, None)
    if second is not None and lines[second].strip() == "需求书":
        third = next(present, None)
        if third is not None and _chapter_candidate(lines[third]) and not re.search(r"[。！？；]", name):
            return {first, second}
    return set()


def _record_numbering(ch: dict, key: str | None, line: str) -> None:
    if key in ("roles", "functions", "data_scope", "tech") and re.match(r"^\d{1,2}[.．、](?!\d)", line):
        ch[key]["numbered"] = True


def _function_point(ch: dict, module: dict | None, raw: str, item: str) -> dict:
    if module is None:
        if ch["functions"]["groups"] and _BULLET.match(raw):
            # 例如「5.4 非功能需求」下直接列出「1. 安全性：…」，没有 5.4.1。
            module = _default_module(ch)
            module["inline"] = True
        elif parts := _name_def(item):
            module = _new_module(ch, parts[0])
            item = parts[1]
        else:
            module = _default_module(ch)
    module["points"].append(item)
    return module


def _database_line(ch: dict, table_name: str | None, raw: str) -> None:
    tables = ch["database"]["tables"]
    if tables and not table_name:
        tables[-1].setdefault("notes", []).append(raw)
    else:
        _add_intro(ch, "database", raw)


def _tech_section(tech: dict, raw: str) -> bool:
    if re.match(r"^8\.(?:[3-9]|[1-9]\d+)(?!\d)", raw):
        tech.setdefault("extra_blocks", []).append({"label": raw})
    elif tech.get("extra_blocks"):
        tech["extra_blocks"].append({"text": raw})
    elif _TECH_SECTION.match(raw):
        if raw.startswith("8.1"):
            tech["stack_heading"] = raw
    else:
        return False
    return True


def _place_table(ch: dict, cur: str | None, rows: list[list[str]], table_name: str | None = None,
                 *, module: dict | None = None, guess: bool = True, headers: list[str] | None = None) -> str | None:
    """表格块归位；返回用掉的数据库表名（没建成数据库表则为 None）。

    guess=True 时还会按内容猜表格类型（所在章节不明确、或 AI 没给标签的表格）；
    guess=False 时只按 cur 指定的类型归位。
    """
    if cur == "tech":
        tech = ch["tech"]
        if tech["stack_table"] or tech.get("extra_blocks"):
            tech.setdefault("extra_blocks", []).append({"headers": headers or [], "rows": rows})
        else:
            tech["stack_table"] = rows
            if headers:
                tech["stack_headers"] = headers
    elif cur == "database" or (guess and _looks_like_db_table(rows)):
        if not table_name:
            # 没有前置子标题时，只有表头本身像表名才拿来当表名（「字段名」这类通用表头不行）
            first = rows[0][0] if rows[0] else ""
            table_name = first if "表" in first else f"数据表{len(ch['database']['tables']) + 1}"
        ch["database"]["tables"].append({"name": table_name, "columns": rows})
        return table_name
    elif cur == "roles":
        for r in rows:
            if r and r[0]:
                ch["roles"]["roles"].append({"name": r[0], "points": [c for c in r[1:] if c]})
    elif guess and _looks_like_stack_table(rows):
        ch["tech"]["stack_table"] = rows
    elif cur == "functions" and module is not None:
        # 功能清单表：每行拼成一条功能点，留在当前模块
        module["points"].extend("；".join(c for c in r if c) for r in rows)
    else:
        # 其他表格：每行拼成一条，留在当前章节（条目类章节）或数据范围
        target = cur if cur in _ITEM_CHAPTERS else "data_scope"
        ch[target]["items"].extend("；".join(c for c in r if c) for r in rows)
    return None


def _add_intro(ch: dict, key: str, text_line: str) -> None:
    intro = ch[key]["intro"]
    ch[key]["intro"] = f"{intro}\n{text_line}" if intro else text_line


def _append_text(ch: dict, label: str, raw: str) -> None:
    """条目型章节追加一行原文：项目目标保留整行，其余去掉行首的编号 / 列点。"""
    if label == "goal":
        ch["goal"]["paragraphs"].append(raw)
    else:
        ch[label]["items"].append(_BULLET.sub("", raw))


def _tech_line(ch: dict, item: str) -> None:
    """技术架构里的文字行：目录/文件路径行（如 config/：描述）进项目结构，其余进总述；不截断。"""
    m = _DIR_LINE.match(item)
    if m and _looks_like_dir(m.group("first")):
        ch["tech"]["structure"].append({
            "dir": item[: m.start("desc")].rstrip(" ：:"),
            "desc": m.group("desc").strip(),
        })
    else:
        _add_intro(ch, "tech", item)


# ---------------------------------------------------------------------------
# 规则解析：章标题 / 子标题 / 表格 都由规则识别
# ---------------------------------------------------------------------------

def text_to_doc(title: str, text: str) -> dict | None:
    """把需求书原文按规则解析为九章结构文档；识别度不足（<2 章）返回 None。"""
    lines = str(text or "").splitlines()
    scan = scan_chapters(lines)
    chapter_at = dict(scan.headings)
    doc = skeleton_doc(title)
    ch = doc["chapters"]
    cur: str | None = None          # 当前章节键
    cur_module: dict | None = None  # functions 当前模块
    cur_role: dict | None = None    # roles 当前角色
    db_table_name: str | None = None  # database 最近一个子标题（表名）
    cover = _cover_lines(lines)
    i, n = 0, len(lines)

    while i < n:
        line = lines[i].rstrip()
        stripped = line.strip()
        if not stripped:
            i += 1
            continue
        # Markdown 表格块
        if stripped.startswith("|"):
            block = [line]
            j = i + 1
            while j < n and lines[j].strip().startswith("|"):
                block.append(lines[j].rstrip())
                j += 1
            rows = _parse_md_table(block)
            if rows:
                if _place_table(ch, cur, rows, db_table_name, headers=_split_md_row(block[0]),
                                module=(cur_module or _default_module(ch)) if cur == "functions" else None):
                    db_table_name = None  # 表名用掉，下一张表重新取
                i = j
                continue
            # 不是合法表格（缺分隔行）：落到下面按普通文本处理，不整块丢弃

        # 章标题
        key = chapter_at.get(i)
        if key:
            cur = key
            if key == "database" and stripped != ch[key]["heading"]:
                ch[key]["source_heading"] = stripped
            cur_module = None
            cur_role = None
            i += 1
            continue

        if i in cover or (cur == "tech" and _tech_section(ch["tech"], stripped)):
            i += 1
            continue
        _record_numbering(ch, cur, stripped)

        # 说明可能长于标题的字数限制，先按完整行处理。
        if cur == "functions" and (inline := _inline_function(ch, stripped)):
            cur_module = inline
            i += 1
            continue

        # 子级标题 → functions 分组/模块 / roles 角色 / database 表名
        sub = _is_sub_heading(stripped)
        if sub and cur not in (None, "tech"):
            if cur == "functions":
                # 二级编号（5.1）→ 新分组；三级编号（5.1.1）→ 新模块
                group = _is_group_heading(stripped)
                if group:
                    ch["functions"]["groups"].append({"name": group, "modules": []})
                    cur_module = None
                else:
                    cur_module = _new_module(ch, sub)
            elif cur == "roles":
                cur_role = {"name": sub, "points": []}
                ch["roles"]["roles"].append(cur_role)
            elif cur == "database":
                # 记录子标题作为下一个数据库表的名称（如"9.1 用户表（sys_user）"）
                db_table_name = _table_name(stripped)
            elif cur in _ITEM_CHAPTERS:
                ch[cur]["items"].append(sub)  # 子标题保留为条目，不丢内容
            elif cur == "goal":
                ch["goal"]["paragraphs"].append(stripped)
            i += 1
            continue

        item = _BULLET.sub("", stripped)

        if cur in (None, "goal"):
            ch["goal"]["paragraphs"].append(stripped)
        elif cur in _ITEM_CHAPTERS:
            ch[cur]["items"].append(item)
        elif cur == "roles":
            role_def = _role_def(item)
            if role_def and (cur_role is None or role_def[0] != cur_role["name"]):
                cur_role = {"name": role_def[0], "points": [role_def[1]]}  # 「角色名：职责」各成一个角色
                ch["roles"]["roles"].append(cur_role)
            elif role_def:
                cur_role["points"].append(role_def[1])  # 同一角色的又一条定义
            elif len(stripped) <= 8 and not _BULLET.match(stripped) and not _name_def(stripped):
                # 先拆「读者：借书」等短定义，再处理单独成行的角色名。
                ch["roles"]["plain_headings"] = True
                cur_role = {"name": stripped, "points": []}
                ch["roles"]["roles"].append(cur_role)
            elif cur_role is not None:
                cur_role["points"].append(item)
            else:
                cur_role = {"name": item, "points": []}
                ch["roles"]["roles"].append(cur_role)
        elif cur == "functions":
            cur_module = _function_point(ch, cur_module, stripped, item)
        elif cur == "tech":
            _tech_line(ch, item)
        elif cur == "database":
            _database_line(ch, db_table_name, stripped)
        i += 1

    _keep_standalone_functions(ch)
    # 识别度：至少两个明确章节，或一个章节 + 至少一张表
    if len(scan.keys) >= 2 or (len(scan.headings) == 1 and (ch["tech"]["stack_table"] or ch["database"]["tables"])):
        return doc
    return None


# ---------------------------------------------------------------------------
# AI 辅助归类：AI 只回答「第几行归哪里」，文字一律由这里从原文搬运
# ---------------------------------------------------------------------------

@dataclass
class SourceBlock:
    """原文里的一个「块」：一个非空行，或一段连续的 Markdown 表格行。"""
    no: int        # 编号（提示词里用的行号）
    start: int     # lines[start:end]
    end: int
    text: str      # 提示词里展示的内容
    is_table: bool


def iter_blocks(lines: list[str]) -> list[SourceBlock]:
    """把原文切成带编号的块：空行跳过，连续的表格行合成一块（只展示前几行）。"""
    blocks: list[SourceBlock] = []
    i, n = 0, len(lines)
    while i < n:
        stripped = lines[i].strip()
        if not stripped:
            i += 1
            continue
        if stripped.startswith("|"):
            j = i + 1
            while j < n and lines[j].strip().startswith("|"):
                j += 1
            shown = [lines[k].strip() for k in range(i, min(j, i + 4))]
            if j - i > len(shown):
                shown.append(f"……（表格共 {j - i} 行）")
            blocks.append(SourceBlock(len(blocks) + 1, i, j, "【表格】" + " / ".join(shown), True))
            i = j
            continue
        blocks.append(SourceBlock(len(blocks) + 1, i, i + 1, stripped, False))
        i += 1
    return blocks


def _looks_like_heading(line: str) -> bool:
    """AI 只可省略有明确章标题格式的行，普通编号条目仍保留。"""
    candidate = _chapter_candidate(line)
    return bool(candidate and (candidate[0] != "ar" or re.match(r"^#{1,6}\s+", line.strip())))


def ai_skipped_lines(lines: list[str], labels: dict[int, str]) -> set[int]:
    """AI 辅助归类时不进正文的行：规则认出的章标题、AI 标为 heading 且形态确实是章标题的行、
    技术架构的小节标签。章节名与小节标题由九章结构本身表达。"""
    dropped = {idx for idx, _ in scan_chapters(lines).headings}
    for block in iter_blocks(lines):
        if block.is_table or block.start in dropped:
            continue
        line = lines[block.start].strip()
        if (labels.get(block.no) == "heading" and _looks_like_heading(line)) or _TECH_SECTION.match(line):
            dropped.add(block.start)
    return dropped


def build_from_labels(title: str, text: str, labels: dict[int, str]) -> dict:
    """按归类标签把原文逐行搬进九章：文字全部取自原文，标签只决定放在哪里。

    标签是建议而不是闸门，任何一行有内容的原文都不会丢：
    - 漏标的行、不认识的标签：跟着上一条内容走（cur_item）；
    - 标了 skip 的行：只有确实是页码、目录、分隔线这类没有信息量的行才丢弃；
    - 标了 heading 的行：只有确实是章标题形态（带序号的短行）才丢弃；
    - 规则识别出的章标题、技术架构的小节标签：由九章结构本身表达，不进正文。
    """
    lines = str(text or "").splitlines()
    doc = skeleton_doc(title, mode="ai_imported")
    ch = doc["chapters"]
    skipped = ai_skipped_lines(lines, labels)
    cur_role: dict | None = None
    cur_module: dict | None = None
    cur_item = "goal"                # 最近一条内容型标签：漏标的行沿用
    db_table_name: str | None = None
    cover = _cover_lines(lines)

    for block in iter_blocks(lines):
        label = labels.get(block.no)
        if label not in PARSE_LABELS:
            label = None

        if block.is_table:
            rows = _parse_md_table([lines[k].rstrip() for k in range(block.start, block.end)])
            if rows is None:  # 缺分隔行，不是表格：各行按文字保留
                for k in range(block.start, block.end):
                    _append_text(ch, cur_item, lines[k].strip())
                continue
            kind = label.removeprefix("table.") if label and label.startswith("table.") else None
            if kind == "db":
                target = "database"
            elif kind == "stack":
                target = "tech"
            elif kind == "roles":
                target = "roles"
            elif kind in (None, "items"):
                if kind is None and (db_table_name or cur_item == "database.intro" or _looks_like_db_table(rows)):
                    target = "database"  # 没给标签：在数据库章节里，或内容像表结构
                elif cur_item == "tech.intro":
                    target = "tech"
                elif kind is None and cur_item == "roles.point":
                    target = "roles"
                elif cur_item == "functions.point":
                    target = "functions"
                else:
                    target = cur_item if cur_item in _ITEM_CHAPTERS else "goal"
            else:
                target = "data_scope"
            if target == "functions":
                _place_table(ch, "functions", rows, module=cur_module or _default_module(ch), guess=False)
            elif target == "database":
                if _place_table(ch, "database", rows, db_table_name, guess=False):
                    db_table_name = None
            else:
                _place_table(ch, target, rows, guess=False, headers=_split_md_row(lines[block.start]))
            continue

        raw = lines[block.start].strip()
        if block.start in cover:
            continue
        in_tech = cur_item == "tech.intro" and label in (None, "heading", "tech.intro", "tech.structure")
        if _TECH_SECTION.match(raw) or (in_tech and not _chapter_candidate(raw)):
            if _tech_section(ch["tech"], raw):
                cur_item = "tech.intro"
                continue
        if block.start in skipped:
            continue
        if label == "skip" and _is_noise(raw):
            continue
        if label in ("heading", "skip"):
            label = None  # 标了章标题 / skip，但这一行有实际内容：按漏标处理，跟着上一条走
        if label is None:
            label = cur_item

        _record_numbering(ch, label.split(".")[0], raw)
        item = _BULLET.sub("", raw)
        if label in _ITEM_CHAPTERS or label == "goal":
            cur_item = label
            _append_text(ch, label, raw)
        elif label == "roles.name":
            role_def = _role_def(item)
            cur_role = {"name": role_def[0] if role_def else _heading_text(raw),
                        "points": [role_def[1]] if role_def else []}
            ch["roles"]["roles"].append(cur_role)
            cur_item = "roles.point"
        elif label == "roles.point":
            cur_item = label
            role_def = _role_def(item)
            if role_def and (cur_role is None or role_def[0] != cur_role["name"]):
                cur_role = {"name": role_def[0], "points": [role_def[1]]}  # 「角色名：职责」是在定义新角色
                ch["roles"]["roles"].append(cur_role)
            else:
                if cur_role is None:
                    cur_role = {"name": "角色", "points": []}
                    ch["roles"]["roles"].append(cur_role)
                cur_role["points"].append(item)
        elif label in ("functions.group", "functions.module") and (inline := _inline_function(ch, raw)):
            cur_module = inline
            cur_item = "functions.point"
        elif label == "functions.group":
            ch["functions"]["groups"].append({"name": _heading_text(raw), "modules": []})
            cur_module = None
            cur_item = "functions.point"
        elif label == "functions.module":
            name_desc = _name_def(item)
            cur_module = _new_module(ch, name_desc[0] if name_desc else _heading_text(raw))
            if name_desc:
                cur_module["points"].append(name_desc[1])
            cur_item = "functions.point"
        elif label == "functions.point":
            cur_item = label
            cur_module = _function_point(ch, cur_module, raw, item)
        elif label in ("tech.intro", "tech.structure"):
            cur_item = "tech.intro"  # 技术章节里漏标的行：像目录的进项目结构，其余进总述
            _tech_line(ch, _BULLET.sub("", raw))
        elif label == "database.intro":
            cur_item = label
            _database_line(ch, db_table_name, raw)
        elif label == "database.table":
            cur_item = "database.intro"  # 表标题之后漏标的文字行多半是该表的说明
            db_table_name = _table_name(raw)
    _keep_standalone_functions(ch)
    return doc


# ---------------------------------------------------------------------------
# 内容保留率：原文有多少字出现在了解析结果里
# ---------------------------------------------------------------------------

def _doc_strings(obj) -> list[str]:
    if isinstance(obj, dict):
        if isinstance(obj.get("label"), str):
            # 对照表等附加小节保存完整编号，校验短标题时仍按无编号的正文匹配。
            return [_heading_text(obj["label"])]
        return [s for k, v in obj.items()
                if k not in {"heading", "mode", "title", "source_heading", "stack_heading", "headers", "stack_headers"}
                for s in _doc_strings(v)]
    if isinstance(obj, list):
        return [s for v in obj for s in _doc_strings(v)]
    return [obj] if isinstance(obj, str) else []


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", text)


_CLAUSE_SEP = re.compile(r"[，；。！？、,;:.：．（）()「」“”]+")


def _line_kept(item: str, flat: str, clauses: set[str]) -> int:
    """这一行原文有多少字出现在解析结果里。

    整行命中算全部；否则按子句累计，容忍一行被拆进「名称 / 说明」两个键（如目录结构行、
    「角色名：职责」）——没找到的子句才算丢，子句之间的标点不计。
    """
    parts = [part for part in _CLAUSE_SEP.split(item) if part]
    if not parts:
        return len(item) if item in flat else 0
    if any(len(part) > 2 for part in parts) and item in flat:
        return len(item)
    lost = sum(len(part) for part in parts if part not in (clauses if len(part) <= 2 else flat))
    return len(item) - lost


def text_coverage(text: str, doc: dict | None, *, skip_lines: frozenset[int] | set[int] = frozenset()) -> tuple[float, list[str]]:
    """原文内容在解析结果里的保留比例（按字数计），以及没保住的行。

    不计入的内容：文档自身标题、章标题、技术架构的两个小节标签、表格的表头与分隔行、
    页码目录之类的噪音行——它们由九章结构本身表达，或者本来就没有信息量。
    skip_lines：额外不计入的行号（AI 归类时省略的章标题与小节标签，见 ai_skipped_lines）。
    """
    lines = str(text or "").splitlines()
    heading_lines = {idx for idx, _ in scan_chapters(lines).headings} | set(skip_lines)
    values = [_squash(line) for value in _doc_strings(doc) for line in value.splitlines()]
    flat = "\n".join(values)
    clauses = {part for value in values for part in _CLAUSE_SEP.split(value) if part}
    short_cells = {cell for value in values for cell in value.split("；") if 0 < len(cell) <= 2}
    total = covered = 0
    missing: list[str] = []
    cover = _cover_lines(lines)
    i, n = 0, len(lines)
    while i < n:
        stripped = lines[i].strip()
        if not stripped:
            i += 1
            continue
        if stripped.startswith("|"):
            j = i + 1
            while j < n and lines[j].strip().startswith("|"):
                j += 1
            if _parse_md_table([lines[k].rstrip() for k in range(i, j)]):
                for k in range(i + 2, j):  # 首行表头、次行分隔符不计
                    for cell in _split_md_row(lines[k]):
                        cell = _squash(cell)
                        if not cell or re.fullmatch(r"-+", cell):
                            continue
                        total += len(cell)
                        if cell in (short_cells if len(cell) <= 2 else flat):
                            covered += len(cell)
                        else:
                            missing.append(f"表格单元格：{cell}")
                i = j
                continue
        if i not in heading_lines and i not in cover and not _TECH_SECTION.match(stripped) and not _is_noise(stripped):
            # 与解析端一致：去掉行首的列点 / 编号（子标题的编号在解析后由标题文字表达）
            item = _squash(_SUB_NUM.sub("", _SUB_NUM_3.sub("", _BULLET.sub("", stripped))))
            if item:
                hit = _line_kept(item, flat, clauses)
                total += len(item)
                covered += hit
                if hit < len(item):
                    missing.append(stripped)
        i += 1
    return (covered / total if total else 0.0), missing
