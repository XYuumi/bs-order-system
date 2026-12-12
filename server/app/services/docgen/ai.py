"""DeepSeek 需求书生成：题目 → 九章结构 JSON（与模板同 Schema）。"""
from __future__ import annotations

import json

import httpx
import re
import time
from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints, ValidationError
from sqlalchemy.orm import Session

from ...config import DEEPSEEK_API_KEY, DEEPSEEK_BASE_URL, DEEPSEEK_MODEL, DEEPSEEK_TIMEOUT
from ...urlguard import assert_safe_url
from ..settings_svc import get_setting
from .source_tech import SourceTechnology, source_technology
from .template import CHAPTER_ORDER, build_template_doc, normalize_doc, selection_conflict

SYSTEM_PROMPT = (
    "你是一名资深的计算机专业毕业设计需求分析师，擅长为本科毕设定制开发需求书。"
    "你写的需求书结构规范、用词书面、要点动词开头、贴合题目业务域，功能粒度适合本科毕业设计工作量。"
    "你必须只输出一个 JSON 对象，不要输出任何解释性文字或 Markdown 代码块。"
)

SCHEMA_PROMPT = """请为题目「{title}」编写完整的开发需求书，技术栈偏好：{tech}。输出严格符合以下 JSON 结构（所有字段为必填，全部使用中文书面语）：
{{
  "title": "《题目》需求书",
  "chapters": {{
    "goal": {{"paragraphs": ["3~4 段项目目标文字，每段 80~150 字，覆盖：业务背景与痛点、业务闭环与技术组合、毕业设计定位"]}},
    "scope": {{"items": ["3~5 条建设范围，按 前台用户端/后台管理端/后端服务/数据存储 逐条划分"]}},
    "roles": {{"roles": [{{"name": "角色名", "points": ["4~9 条以动词开头的职责要点"]}}]}},
    "scenarios": {{"items": ["恰好 10 条端到端核心业务场景，覆盖 建档→流转→审核→统计 故事线"]}},
    "functions": {{"groups": [
        {{"name": "前台用户端功能", "modules": [{{"name": "模块名", "points": ["3~6 条『支持…』开头的功能点"], "note": "可选，范围划界说明"}}]}},
        {{"name": "后台管理端功能", "modules": [同上]}}
    ]}},
    "rules": {{"items": ["10~16 条全局业务规则，覆盖密码加密、权限隔离、状态流转（待审核—已通过—已驳回）、唯一性校验、统计口径等"]}},
    "data_scope": {{"items": ["每个数据实体一行，格式『实体名：字段1、字段2、…』，8~10 行"]}},
    "tech": {{
      "intro": "一段技术架构说明",
      "stack_table": [["层级", "技术选型", "版本说明"]，客户提供选型表时沿用行数、顺序和选型，否则按实际技术组合列出],
      "structure": [{{"dir": "目录名", "desc": "该目录职责说明"}} x 5~8 项，覆盖 backend/frontend 或 src/webapp、sql、docs、部署脚本]
    }},
    "database": {{
      "intro": "数据库总体约定（与第八章数据库选型一致，说明版本、主键和审计字段，禁止混用其他数据库的专属语法）",
      "tables": [{{"name": "中文名（英文表名）", "columns": [["字段名", "类型", "说明"] x 6~12 行]}} x 8~10 张表，必须贴合题目业务域命名]
    }}
  }}
}}

硬性要求：
1. 功能模块必须贴合题目业务域（前台 6~8 个、后台 6~8 个模块），禁止出现与题目无关的通用凑数模块；
2. 数据库表必须为该题目定制（如题目是宠物医院则出 pet/owner/appointment 等表），禁止用 biz_info 这类泛型表名；
3. 技术选型必须符合以下要求。{tech_rule}
4. 要点句式统一：功能点以「支持/查看/提供」开头，角色职责以动词开头；
5. 全文不出现价格、工期、交付物、公司署名等商务信息。{context_blocks}"""


def _tech_rules(tech_stack: str | None, has_context: bool, source: SourceTechnology) -> tuple[str, str]:
    """返回技术栈展示值，以及生成时必须遵守的选型要求。"""
    tech = (tech_stack or "").strip()
    if source.label:
        selected = json.dumps(source.rows, ensure_ascii=False)
        return source.label, (
            f"客户资料已明确选型（各行为层级、技术、版本说明）：{selected}。"
            "沿用这些选型和明确版本，第八章、数据库设计、项目目录及全文描述保持一致。"
            "只为原始资料未指定的层级选择必要技术，题目中的选择不得替换原始资料的明确要求。"
            + (f"订单另有兼容的技术偏好「{tech}」，原始资料未指定的层级可据此补充。" if tech else "")
        )
    if tech:
        return tech, f"给定技术栈偏好为「{tech}」，若与题目指明的语言/平台冲突，必须以题目为准并采用与题目一致的技术组合。"
    if has_context:
        return "未指定", (
            "先阅读客户资料，沿用其中明确的技术选型、版本和非表格中的技术要求。"
            "资料确实未指定时，结合题目和应用场景选择必要的技术。"
        )
    return "未指定（由你按题目选型）", \
        "技术栈未指定：请根据题目选择最合适的技术组合，题目指明语言/框架/平台时必须以其为核心（如题目含 Python 则用 Python 系技术栈）。"


class AIGenerationError(Exception):
    pass


def _post_json(client: httpx.Client, url: str, *, headers: dict, payload: dict):
    """POST 并对 DeepSeek 网关的瞬时性 400（Model Not Exist）自动重试一次。

    该错误在密钥/模型名均正确时也会偶发（实测同参数重试即成功），
    属供应商侧抖动；只重试一次、只认这一种错误文本，其余原样返回。
    """
    resp = client.post(url, json=payload, headers=headers)
    if resp.status_code == 400 and "model not exist" in resp.text.lower():
        time.sleep(2)
        resp = client.post(url, json=payload, headers=headers)
    return resp


def log_ai_usage(db, scene: str, model: str, resp_json: dict, duration_ms: int,
                 user_id: int | None = None, order_id: str | None = None) -> None:
    """DeepSeek 响应记账（usage 字段），失败静默（不阻塞业务）。调用方负责 commit。"""
    if db is None:
        return
    try:
        usage = (resp_json or {}).get("usage") or {}
        from ...models import AiUsage

        db.add(AiUsage(
            scene=scene[:30], model=model[:60],
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
            total_tokens=int(usage.get("total_tokens") or 0),
            duration_ms=int(duration_ms), user_id=user_id, order_id=order_id,
        ))
    except Exception:  # noqa: BLE001
        pass


def deepseek_chat(db: Session, system: str, user_content: str, *, max_tokens: int = 2048, temperature: float = 0.7, scene: str = "chat", order_id: str | None = None, user_id: int | None = None, json_mode: bool = False) -> str:
    """通用 DeepSeek 对话：返回纯文本 content（需求书生成之外的场景使用，如经营周报）。"""
    cfg = get_ai_config(db)
    if not cfg["key"]:
        raise AIGenerationError("未配置 DeepSeek API Key（可在系统设置页填写）")

    url = cfg["base_url"] + "/chat/completions"
    try:
        assert_safe_url(url)
    except ValueError as exc:
        raise AIGenerationError(f"DeepSeek 接口地址不安全: {exc}") from exc

    payload = {
        "model": cfg["model"],
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user_content},
        ],
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    headers = {"Authorization": f"Bearer {cfg['key']}", "Content-Type": "application/json"}

    try:
        with httpx.Client(timeout=cfg["timeout"]) as client:
            t0 = time.monotonic()
            resp = _post_json(client, url, headers=headers, payload=payload)
            cost_ms = int((time.monotonic() - t0) * 1000)
    except httpx.HTTPError as exc:
        raise AIGenerationError(f"调用 DeepSeek 失败: {exc}") from exc

    if resp.status_code != 200:
        raise AIGenerationError(f"DeepSeek 返回 {resp.status_code}: {resp.text[:300]}")

    try:
        body = resp.json()
        log_ai_usage(db, scene, cfg["model"], body, cost_ms, order_id=order_id, user_id=user_id)
        content = body["choices"][0]["message"]["content"]
        if not isinstance(content, str) or not content.strip():
            raise AIGenerationError("DeepSeek 未返回有效文本")
        return content
    except (KeyError, IndexError, ValueError, TypeError) as exc:
        raise AIGenerationError("DeepSeek 响应解析失败") from exc


def deepseek_raw(db: Session, messages: list[dict], *, tools: list[dict] | None = None,
                 max_tokens: int = 2048, temperature: float = 0.7, scene: str = "chat", user_id: int | None = None) -> dict:
    """原生对话：完整 messages（可含 tool 结果），可携带 tools 做函数调用，返回 message 对象。"""
    cfg = get_ai_config(db)
    if not cfg["key"]:
        raise AIGenerationError("未配置 DeepSeek API Key（可在系统设置页填写）")

    url = cfg["base_url"] + "/chat/completions"
    try:
        assert_safe_url(url)
    except ValueError as exc:
        raise AIGenerationError(f"DeepSeek 接口地址不安全: {exc}") from exc

    payload = {
        "model": cfg["model"],
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    headers = {"Authorization": f"Bearer {cfg['key']}", "Content-Type": "application/json"}

    try:
        with httpx.Client(timeout=cfg["timeout"]) as client:
            t0 = time.monotonic()
            resp = _post_json(client, url, headers=headers, payload=payload)
            cost_ms = int((time.monotonic() - t0) * 1000)
    except httpx.HTTPError as exc:
        raise AIGenerationError(f"调用 DeepSeek 失败: {exc}") from exc

    if resp.status_code != 200:
        raise AIGenerationError(f"DeepSeek 返回 {resp.status_code}: {resp.text[:300]}")

    try:
        body = resp.json()
        log_ai_usage(db, scene, cfg["model"], body, cost_ms, user_id=user_id)
        message = body["choices"][0]["message"]
        if not isinstance(message, dict):
            raise AIGenerationError("DeepSeek 未返回有效消息")
        return message
    except (KeyError, IndexError, ValueError, TypeError) as exc:
        raise AIGenerationError("DeepSeek 响应解析失败") from exc


def get_ai_config(db: Session) -> dict:
    key = get_setting(db, "deepseek_api_key") or DEEPSEEK_API_KEY
    base_url = get_setting(db, "deepseek_base_url") or DEEPSEEK_BASE_URL
    model = get_setting(db, "deepseek_model") or DEEPSEEK_MODEL
    try:
        timeout = int(get_setting(db, "deepseek_timeout") or DEEPSEEK_TIMEOUT)
    except (TypeError, ValueError):
        timeout = DEEPSEEK_TIMEOUT
    # 防御历史脏配置：0/负数/超大值都会让 AI 调用立即失败或长期挂起。
    timeout = min(max(timeout, 5), 600)
    return {"key": key, "base_url": base_url.rstrip("/"), "model": model, "timeout": timeout}


def ai_available(db: Session) -> bool:
    return bool(get_ai_config(db)["key"])


def _loads_repair(text: str):
    """宽松 JSON 解析：先标准解析；失败则修复模型输出常见问题后重试。

    覆盖：markdown 代码栅栏、max_tokens 截断（字符串/括号未闭合）、
    字符串内裸换行/制表符、尾逗号。返回 (obj|None, 策略名)。
    """
    if not isinstance(text, str):
        raise AIGenerationError("DeepSeek 未返回有效文本")
    s = text.strip()
    if s.startswith("```"):
        s = s.split("\n", 1)[1] if "\n" in s else s
        s = s.rsplit("```", 1)[0].strip()
    try:
        return json.loads(s), "direct"
    except json.JSONDecodeError:
        pass

    # 1) 截断修复：单遍扫描括号栈与字符串状态，闭合未完成的结构
    stack = []
    in_str = False
    esc = False
    for ch in s:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch in "{[":
                stack.append(ch)
            elif ch in "}]":
                if stack:
                    stack.pop()
    repaired = s
    if in_str:  # 字符串被截断：去掉结尾悬空反斜杠/替换符后补引号
        if repaired.endswith("\\"):
            repaired = repaired[:-1]
        repaired = repaired.rstrip("\ufffd")
        repaired += '"'
    if repaired.rstrip().endswith(","):
        repaired = repaired.rstrip()[:-1]
    repaired = repaired.rstrip()
    for opener in reversed(stack):
        repaired += "}" if opener == "{" else "]"
    try:
        return json.loads(repaired), "truncation-repair"
    except json.JSONDecodeError:
        pass

    # 2) 字符串内裸控制字符：把 "..." 内部的换行/制表/引号替换为转义形式
    def _escape_raw(m):
        inner = m.group(1)
        inner = inner.replace("\\", "\\\\").replace('"', '\\"')
        inner = inner.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
        return '"' + inner + '"'

    escaped = re.sub(r'"((?:[^"\\]|\\.)*)"', _escape_raw, repaired, flags=re.S)
    try:
        return json.loads(escaped), "escape-repair"
    except json.JSONDecodeError:
        return None, "failed"


# 生成必须完整。只对模型输出来做强校验，允许用户手工编辑、导入不完整的原文。
_Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
_Lines = Annotated[list[_Text], Field(min_length=1)]
_Table = Annotated[list[tuple[_Text, _Text, str]], Field(min_length=1)]


class _Goal(BaseModel):
    paragraphs: _Lines


class _Items(BaseModel):
    items: _Lines


class _NamedPoints(BaseModel):
    name: _Text
    points: _Lines


class _Roles(BaseModel):
    roles: list[_NamedPoints] = Field(min_length=1)


class _Module(_NamedPoints):
    note: str | None = None


class _Group(BaseModel):
    name: _Text
    modules: list[_Module] = Field(min_length=1)


class _Functions(BaseModel):
    groups: list[_Group] = Field(min_length=1)


class _Directory(BaseModel):
    dir: _Text
    desc: str


class _Tech(BaseModel):
    intro: _Text
    stack_table: _Table
    structure: list[_Directory] = Field(min_length=1)


class _DatabaseTable(BaseModel):
    name: _Text
    columns: _Table


class _Database(BaseModel):
    intro: _Text
    tables: list[_DatabaseTable] = Field(min_length=1)


class _GeneratedChapters(BaseModel):
    goal: _Goal
    scope: _Items
    roles: _Roles
    scenarios: _Items
    functions: _Functions
    rules: _Items
    data_scope: _Items
    tech: _Tech
    database: _Database


def _validated_generation(raw, title: str, tech_stack: str | None, source: SourceTechnology | None = None) -> dict:
    try:
        chapters = _GeneratedChapters.model_validate(raw.get("chapters") if isinstance(raw, dict) else None)
    except ValidationError as exc:
        raise AIGenerationError("AI 返回的九章或技术选型不完整，请重试") from exc
    source_selected = source is not None and source.label
    if selection_conflict("" if source_selected else title, tech_stack, chapters.tech.stack_table, chapters.database.intro):
        raise AIGenerationError("AI 返回的框架或数据库选型与指定要求或章节内容冲突，请核对后重试")
    if source_selected and not source.agrees_with_generation(chapters.tech.stack_table, chapters.database.intro):
        raise AIGenerationError("AI 返回的技术选型缺少客户资料中指定的核心技术或与其冲突，请核对后重试")
    # 仅保留经过校验的九章，不允许模型自行指定 raw/imported 模式。
    document = {"chapters": chapters.model_dump(mode="json", exclude_none=True)}
    if source_selected:
        tech = document["chapters"]["tech"]
        tech["stack_table"] = source.merge_generation_rows(tech["stack_table"])
    if isinstance(raw.get("title"), str) and raw["title"].strip():
        document["title"] = raw["title"]
    return normalize_doc(document, title, tech_stack)


def generate_by_ai(db: Session, title: str, tech_stack: str | None, *, order_id: str | None = None,
                   user_id: int | None = None, source_text: str | None = None,
                   notes: str | None = None) -> dict:
    source = source_technology(source_text)
    if not source.label:
        source = source_technology(notes)
    if source.conflicts_with(tech_stack):
        raise AIGenerationError("客户资料的技术选型与订单已填写的技术栈冲突，请核对后重试")
    cfg = get_ai_config(db)
    if not cfg["key"]:
        raise AIGenerationError("未配置 DeepSeek API Key（可在系统设置页填写）")

    url = cfg["base_url"] + "/chat/completions"
    try:
        assert_safe_url(url)
    except ValueError as exc:
        raise AIGenerationError(f"DeepSeek 接口地址不安全: {exc}") from exc

    # 原始需求资料（上传文档全文 / 口头需求要点）：有则作为生成基准，题目只作辅助
    blocks = ""
    src = (source_text or "").strip()
    if src:
        blocks += (
            "\n\n客户原始需求文档内容（需求书必须完整覆盖其中的功能、角色与数据要求，"
            "客户没提到但毕设必需的基础能力（登录、权限、日志等）可自行补齐）：\n" + src
        )
    nts = (notes or "").strip()
    if nts:
        blocks += "\n\n客户需求要点（口头描述总结，必须逐条体现）：\n" + nts
    if blocks:
        blocks += "\n\n以客户需求为准，题目仅用于把握业务域与措辞；不要照抄原文口语，统一转为规范书面语。"

    tech, tech_rule = _tech_rules(tech_stack, has_context=bool(blocks), source=source)
    payload = {
        "model": cfg["model"],
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": SCHEMA_PROMPT.format(
                title=title, tech=tech, tech_rule=tech_rule, context_blocks=blocks,
            )},
        ],
        "response_format": {"type": "json_object"},
        "temperature": 1.0,
        "max_tokens": 8192,
    }
    headers = {"Authorization": f"Bearer {cfg['key']}", "Content-Type": "application/json"}

    try:
        with httpx.Client(timeout=cfg["timeout"]) as client:
            t0 = time.monotonic()
            resp = _post_json(client, url, headers=headers, payload=payload)
            cost_ms = int((time.monotonic() - t0) * 1000)
    except httpx.HTTPError as exc:
        raise AIGenerationError(f"调用 DeepSeek 失败: {exc}") from exc

    if resp.status_code != 200:
        raise AIGenerationError(f"DeepSeek 返回 {resp.status_code}: {resp.text[:300]}")

    try:
        data = resp.json()
        log_ai_usage(db, "docgen", cfg["model"], data, cost_ms, user_id=user_id, order_id=order_id)
        if data["choices"][0].get("finish_reason") == "length":
            raise AIGenerationError("AI 返回内容被截断，请精简要求后重试")
        content = data["choices"][0]["message"]["content"]
        raw, strategy = _loads_repair(content)
        if raw is None:
            # 修复失败：带加强转义指令重试一次（模型偶发在长文本里输出裸引号/换行）
            retry_payload = dict(payload)
            retry_payload["messages"] = [
                {"role": "system", "content": SYSTEM_PROMPT + ' 所有字符串内的引号必须转义为 \\"，禁止裸换行。'},
                payload["messages"][1],
            ]
            try:
                with httpx.Client(timeout=cfg["timeout"]) as client:
                    resp2 = client.post(url, json=retry_payload, headers=headers)
            except httpx.HTTPError as exc:
                raise AIGenerationError(f"DeepSeek 重试失败: {exc}") from exc
            if resp2.status_code == 200:
                data2 = resp2.json()
                log_ai_usage(db, "docgen_retry", cfg["model"], data2, 0, user_id=user_id, order_id=order_id)
                if data2["choices"][0].get("finish_reason") == "length":
                    raise AIGenerationError("AI 返回内容被截断，请精简要求后重试")
                raw, strategy = _loads_repair(data2["choices"][0]["message"]["content"])
                if raw is not None:
                    strategy += "+retry"
        if raw is None:
            raise AIGenerationError(
                f"DeepSeek 响应解析失败（已尝试修复与重试，内容长度 {len(content)}，"
                f"疑似超出 max_tokens 截断）")
    except AIGenerationError:
        raise
    except (KeyError, IndexError, ValueError, TypeError, AttributeError) as exc:
        raise AIGenerationError("DeepSeek 响应解析失败") from exc

    if strategy.startswith("truncation-repair"):
        raise AIGenerationError("AI 返回内容不完整，请重试")
    return _validated_generation(raw, title, tech_stack, source)


REVISE_SYSTEM_PROMPT = (
    "你是一名资深的计算机专业毕业设计需求分析师。用户会给你一份开发需求书的 JSON 文档和一条修改要求，"
    "你需要严格按照修改要求做最小化修改：修改要求未涉及的内容必须逐字保留，禁止顺手润色或重写。"
    "你必须只输出修改后的完整 JSON 对象（结构与输入完全一致），不要输出任何解释性文字或 Markdown 代码块。"
)

REVISE_USER_PROMPT = """请按下面的修改要求修订需求书。

系统题目：{title}
技术栈偏好：{tech}

修改要求：
{instruction}

当前需求书 JSON：
{document}

硬性要求：
1. 输出修改后的完整文档 JSON，结构与输入完全一致（title + 九个章节键不得增删改键名）；
2. 只改动修改要求涉及的部分，其余章节与条目必须原样保留；
3. 新增内容遵守原有句式规范：功能点以「支持/查看/提供」开头，角色职责以动词开头，全部使用中文书面语；
4. 不出现价格、工期、交付物、公司署名等商务信息。"""


def revise_by_ai(db: Session, document: dict, instruction: str, title: str, tech_stack: str | None,
                 *, order_id: str | None = None, user_id: int | None = None) -> dict:
    """按用户修改建议让 AI 修订现有需求书，返回修订后的文档（不落库，由调用方决定保存时机）。"""
    cfg = get_ai_config(db)
    if not cfg["key"]:
        raise AIGenerationError("未配置 DeepSeek API Key（可在系统设置页填写）")

    base = normalize_doc(document, title, tech_stack)
    if base.get("mode") == "raw":
        raise AIGenerationError("原文模式没有可修订的章节，请先整理为九章结构")
    url = cfg["base_url"] + "/chat/completions"
    try:
        assert_safe_url(url)
    except ValueError as exc:
        raise AIGenerationError(f"DeepSeek 接口地址不安全: {exc}") from exc

    tech = (tech_stack or "").strip() or "未指定"
    payload = {
        "model": cfg["model"],
        "messages": [
            {"role": "system", "content": REVISE_SYSTEM_PROMPT},
            {"role": "user", "content": REVISE_USER_PROMPT.format(
                title=title, tech=tech, instruction=instruction.strip(),
                document=json.dumps(base, ensure_ascii=False),
            )},
        ],
        "response_format": {"type": "json_object"},
        # 修订任务要的是精准最小改动而非创作，低温度更稳
        "temperature": 0.2,
        "max_tokens": 8192,
    }
    headers = {"Authorization": f"Bearer {cfg['key']}", "Content-Type": "application/json"}

    try:
        with httpx.Client(timeout=cfg["timeout"]) as client:
            t0 = time.monotonic()
            resp = _post_json(client, url, headers=headers, payload=payload)
            cost_ms = int((time.monotonic() - t0) * 1000)
    except httpx.HTTPError as exc:
        raise AIGenerationError(f"调用 DeepSeek 失败: {exc}") from exc

    if resp.status_code != 200:
        raise AIGenerationError(f"DeepSeek 返回 {resp.status_code}: {resp.text[:300]}")

    try:
        data = resp.json()
        log_ai_usage(db, "docrevise", cfg["model"], data, cost_ms, order_id=order_id, user_id=user_id)
        content = data["choices"][0]["message"]["content"]
        raw, _strategy = _loads_repair(content)
    except (KeyError, IndexError, ValueError, TypeError) as exc:
        raise AIGenerationError("DeepSeek 响应解析失败") from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("chapters"), dict):
        raise AIGenerationError("AI 修订结果结构异常，已放弃应用（原文档未受影响）")

    # 防截断/丢章：AI 未返回的章节回退用原文档章节（而非通用模板），
    # 归一化后若某章被模板兜底替换而原文档并非模板内容，也回退为原文档该章。
    raw_chapters = raw["chapters"]
    merged = {"title": raw.get("title") or base.get("title"), "chapters": {}}
    if "mode" in base:
        merged["mode"] = base["mode"]
    for key in CHAPTER_ORDER:
        src = raw_chapters.get(key)
        original = base["chapters"][key]
        merged["chapters"][key] = {**original, **src} if isinstance(src, dict) else original
    result = normalize_doc(merged, title, tech_stack)
    fallback = build_template_doc(title, tech_stack)
    for key in CHAPTER_ORDER:
        if (result["chapters"][key] == fallback["chapters"][key]
                and base["chapters"].get(key) != fallback["chapters"][key]):
            result["chapters"][key] = base["chapters"][key]
    return result


# ---------------------------------------------------------------------------
# 需求书原文归类（「解析原文」的 AI 辅助）
# AI 只回答「第几行归九章的哪一处」，不抄写、不改写任何文字；
# 文字由 importer.build_from_labels 从原文原样搬运，所以不存在 AI 改写、漏抄、截断的问题。
# ---------------------------------------------------------------------------

PARSE_SYSTEM_PROMPT = (
    "你是一名细心的文档整理助手。用户给你一份需求书原文（每行前面有行号）和一套归类标签，"
    "你要判断每一行（或表格块）属于九章需求书的哪个位置，只输出标签。"
    "禁止改写、翻译、总结或省略任何内容。你必须只输出一个 JSON 对象，不要输出任何解释性文字或 Markdown 代码块。"
)

PARSE_LABEL_PROMPT = """需求书题目：{title}

把下面需求书原文的每一行归到九章需求书的对应位置。可用的标签（只能从里面选，原样输出）：

- heading：章标题行本身（如「一、项目目标」「第三章 系统设计」「4 系统测试」）：只起分隔作用的大标题
- skip：文档大标题（如「XX系统需求书」）、页眉页脚页码、目录条目、空白占位、纯装饰行
- goal：第一章 项目目标 / 研究背景 / 项目简介（成段的背景与目标文字）
- scope：建设范围 / 建设内容 / 总体设计——说明系统包含哪几个端、各自提供什么（如「学生端：…」「管理端：…」「后端：…」这样按端罗列的范围条目），以及不包含什么
- roles.name：第三章 角色定义里的角色名所在行（如「管理员」「普通用户」，通常是短行、编号行；「角色名：职责说明」这种写法也算）
- roles.point：某个角色的职责 / 权限说明条目
- scenarios：第四章 业务场景 / 业务流程 / 用例描述
- functions.group：第五章 功能需求里的分组标题（如「5.1 前台功能」「（一）用户端功能」）
- functions.module：功能需求里的模块标题（如「5.1.1 用户管理」「用户管理模块」）
- functions.point：功能需求里的具体功能点条目
- rules：第六章 业务规则 / 非功能性需求 / 性能、安全、界面要求；原文里九章之外的章节（如「售后服务」「验收标准」「进度安排」「参考文献」）的标题和内容也归这里
- data_scope：第七章 数据范围 / 数据实体 / 数据项说明
- tech.intro：第八章 技术架构 / 技术选型的说明文字
- tech.structure：第八章里的项目目录 / 文件结构行（如「config/：配置文件」「src/main/java：后端源码」）
- database.intro：第九章 数据库设计的总体说明
- database.table：数据库章节里的表名标题行（如「9.1 用户表（sys_user）」「表名：book」）
- table.stack：表格——技术选型 / 技术栈表（层级、技术、版本之类）
- table.db：表格——数据库表结构（字段名、类型、长度、说明之类）
- table.roles：表格——角色及其权限的列表
- table.items：其他表格（建设范围、功能清单、业务规则、数据项等）

判断规则：
1. 每一行、每个表格块都要给出标签，一个都不能漏；每行只给一个标签。
2. 先看它处在哪一章：章标题之后、下一章标题之前的内容，原则上都归这一章对应的标签。不要被条目里出现的词带偏（「功能」一词出现在规则章节里，仍然是 rules）。
3. 章标题行本身标 heading；章标题下面的内容才归 goal / scope / roles.point 等标签。
4. 没有章标题时，按内容判断：背景、意义、目标的成段文字归 goal；按端罗列「提供什么功能」的条目归 scope；功能点、角色名、表名这类有内容的行不能归 skip 或 heading。
5. 拿不准的行，归它所在章节的主标签（goal / scope / scenarios / rules / data_scope / tech.intro / database.intro / functions.point / roles.point），不要用 skip 或 heading。
6. skip 只用于文档大标题、页眉页脚页码、目录条目这类确实没有任何信息量的行；heading 只用于章标题行（以及「8.1 技术栈」这类小节标签行）。

原文如下（格式为「行号| 内容」；【表格】代表一段表格，只显示了前几行）：

{lines}

输出格式：{{"labels": {{"行号": "标签", ...}}}}"""

PARSE_CHUNK_BLOCKS = 120    # 每次请求最多归类的块数（一个块 = 一行或一段表格）
PARSE_CONTEXT_BLOCKS = 6   # 分块时带上前面几行作为上下文，只展示、不要求输出


def classify_lines_by_ai(db: Session, text: str, *, title: str = "", order_id: str | None = None,
                         user_id: int | None = None) -> dict[int, str]:
    """需求书原文逐行归类：返回 {块编号: 标签}（块编号见 importer.iter_blocks）。

    原文较长时分块请求。AI 给出的标签只决定文字放在哪一章；漏标、错标、乱标的行由
    importer.build_from_labels 兜底（跟着上一条内容走），不会丢内容。
    """
    from .importer import PARSE_LABELS, iter_blocks

    blocks = iter_blocks(str(text or "").splitlines())
    labels: dict[int, str] = {}
    for start in range(0, len(blocks), PARSE_CHUNK_BLOCKS):
        chunk = blocks[start:start + PARSE_CHUNK_BLOCKS]
        shown = blocks[max(0, start - PARSE_CONTEXT_BLOCKS):start] + chunk
        content = deepseek_chat(
            db, PARSE_SYSTEM_PROMPT,
            PARSE_LABEL_PROMPT.format(title=title or "（未提供）", lines="\n".join(f"{b.no}| {b.text}" for b in shown)),
            max_tokens=min(8192, 40 * len(chunk) + 400),
            temperature=0.1, scene="docparse", order_id=order_id, user_id=user_id, json_mode=True,
        )
        raw, _strategy = _loads_repair(content)
        got = raw.get("labels") if isinstance(raw, dict) else None
        if not isinstance(got, dict):
            raise AIGenerationError("AI 归类结果不是要求的 JSON 对象")
        wanted = {b.no for b in chunk}
        picked: dict[int, str] = {}
        for no, label in got.items():
            try:
                no = int(no)
            except (TypeError, ValueError):
                continue
            if no in wanted and isinstance(label, str) and label in PARSE_LABELS:
                picked[no] = label
        if len(picked) < len(wanted) * 0.5:
            raise AIGenerationError(f"AI 归类结果不完整（{len(picked)}/{len(wanted)} 行），已放弃本次解析")
        labels.update(picked)
    return labels
