"""技术选型提示及显式项目约束，不请求真实模型。"""
import json

import pytest

from app.services import ai_extra
from app.services.docgen import ai, build_template_doc
from app.services.docgen.source_tech import source_technology
from app.services.docgen.tech_prompt import tech_guidance
from app.services.docgen.template import selection_conflict


@pytest.mark.parametrize("title,terms", [
    ("基于 Java 的校内预约系统", ["Spring Boot 3.x", "Java 17", "MyBatis-Plus", "Spring Security"]),
    ("SSM 图书系统", ["Spring + Spring MVC + MyBatis", "Tomcat", "不自动换成 Spring Boot"]),
    ("微服务电商", ["Spring Cloud Gateway", "Nacos", "OpenFeign"]),
    ("Python 数据分析", ["FastAPI", "pandas", "统计口径"]),
    ("基于 Android 的图像识别", ["Jetpack Compose", "OpenCV", "训练"]),
    ("JavaFX 桌面工具", ["JavaFX", "单机应用"]),
    ("ESP32 温湿度采集", ["MQTT", "仿真边界"]),
    ("GIS 路径规划", ["PostGIS", "坐标系"]),
    ("Unity 三维游戏", ["Unity", "存档"]),
])
def test_guidance_profiles(title, terms):
    text = tech_guidance(title)
    assert all(term in text for term in terms)


@pytest.mark.parametrize("required,actual,conflict", [
    ("SSM", "Spring Boot + MyBatis-Plus", True),
    ("SSM", "Spring + Spring MVC + MyBatis", False),
    ("Spring MVC", "Spring Boot + Spring MVC", False),
    ("Spring MVC", "Spring Boot", True),
    ("Spring Boot", "Spring MVC", True),
    ("Spring", "Spring Boot", False),
    ("Spring Cloud", "Spring Boot", True),
    ("Spring Cloud", "Spring Boot + Spring Cloud Alibaba", False),
    ("Spring Boot", "Spring Boot + Spring Cloud", False),
    ("Java Web", "JSP + Servlet", False),
    ("ASP.NET Core", "Spring Boot", True),
    ("ThinkPHP", "Laravel", True),
    ("Go + Gin", "Django", True),
    ("Node.js", "NestJS", False),
])
def test_framework_constraints(required, actual, conflict):
    rows = [["后端框架", actual, ""]]
    assert selection_conflict(f"基于{required}的系统", None, rows, "") is conflict
    source = source_technology("后端：" + required)
    assert source.label
    assert source.agrees_with_generation(rows, "") is not conflict


def test_ssm_split_rows_and_combined_frameworks():
    mvc = ["后端框架", "Spring MVC", ""]
    core = ["后端框架", "Spring", ""]
    orm = ["持久层", "MyBatis", ""]
    boot = ["服务端", "Spring Boot", ""]
    assert not selection_conflict("", "SSM", [core, mvc, orm], "")
    assert selection_conflict("", "SSM", [boot, mvc, orm], "")
    assert not selection_conflict("", "Spring MVC", [boot, mvc], "")
    assert selection_conflict("", "Spring Cloud", [boot, mvc], "")


def test_prompt_context_is_selected_per_task(monkeypatch):
    seen = []
    monkeypatch.setattr(ai_extra, "get_skill", lambda *args: {})

    def analyze(db, system, user, **kw):
        seen.append(user)
        return '{"project_type":"program"}'

    def complete(db, payload, **kw):
        seen.append(payload["messages"][1]["content"])
        return {"chapters": {}}

    monkeypatch.setattr(ai_extra, "_chat", analyze)
    monkeypatch.setattr(ai, "_complete", complete)
    ai_extra.analyze_title(None, "校园预约平台")
    ai.generate_by_ai(None, "校园预约平台", "Spring Boot", source_text="还需提供安卓端", notes="加入地图")
    ai.revise_by_ai(None, build_template_doc("校园预约平台"), "增加机器学习预测", "校园预约平台", None)
    title, draft, revision = seen
    assert "Jetpack Compose" not in title and "PostGIS" not in title
    assert "Jetpack Compose" in draft and "PostGIS" in draft
    assert "不虚构 SQL 表" in draft and "scikit-learn" in revision
    assert "未要求换栈时" in revision
    assert all("SSM" in message and "FastAPI" in message and "Taro.js" in message for message in seen)


def test_generation_rejects_replaced_java_stack():
    doc = build_template_doc("校内预约", "Spring Boot")
    with pytest.raises(ai.AIGenerationError):
        ai._validated_generation(doc, "基于 SSM 的校内预约", None)
    # 不依赖生成模板必须有同名的 SSM 预设。
    doc["chapters"]["tech"]["stack_table"] = [["后端框架", "Spring MVC + MyBatis", ""]]
    result = ai._validated_generation(doc, "基于 SSM 的校内预约", None)
    assert "Spring MVC" in json.dumps(result["chapters"]["tech"]["stack_table"])


def test_source_selection_overrides_only_its_own_layer():
    postgres = source_technology("数据库：PostgreSQL")
    wrong_backend = build_template_doc("预约系统", "Spring Boot + PostgreSQL")
    with pytest.raises(ai.AIGenerationError):
        ai._validated_generation(wrong_backend, "基于 SSM 的预约系统", None, postgres)
    boot = source_technology("后端：Spring Boot")
    wrong_database = build_template_doc("预约系统", "Spring Boot + MySQL")
    with pytest.raises(ai.AIGenerationError):
        ai._validated_generation(wrong_database, "基于 PostgreSQL 的预约系统", None, boot)
