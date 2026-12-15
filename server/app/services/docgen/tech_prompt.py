"""建单、起草和修订共用的选型规则。专项说明按上下文附加，避免无关选型干扰。"""
from __future__ import annotations

import re

TECH_GUIDANCE = """技术选型原则（只选适用于本题的一套方案，不把下列清单抄进正文）：
- 客户、学校和课程明确指定的技术、版本及禁用项优先。按题目确定平台与语言，订单偏好补充未限定的层级。区分硬性要求、示例和备选，不擅自升级或改栈。题目中的业务词“平台”“商城”本身不代表微服务或小程序。
- 普通 Java 管理、预约、交易类 Web 系统优先 Java 17 + Spring Boot 3.x + Spring MVC + Maven，数据访问优先 MyBatis-Plus，按需使用 Bean Validation 和 Spring Security。已有 MyBatis、JPA、Gradle 等要求则沿用，不叠加同类方案。未指定技术的常规管理系统可采用此方案。
- 传统 SSM 指 Spring + Spring MVC + MyBatis，按要求使用 Maven、Tomcat 和 JSP 或独立前端，不自动换成 Spring Boot。只指定 Spring MVC 时保留 MVC，不能仅凭 MVC 推断必须用 Boot 或 SSM。Java Web 仅指定语言和形态时按课程约束选型，明确 JSP/Servlet 时沿用。核对 JDK、框架、容器和 javax/jakarta 命名空间的一致性。
- 明确要求 Spring Cloud、微服务或独立部署时才拆分，按业务划分服务与数据归属。按需选择 Spring Cloud Gateway、Nacos、OpenFeign 等，说明调用失败处理。普通毕设优先分层单体。
- Python Web API 优先 FastAPI + Uvicorn，按需用 Pydantic、SQLAlchemy；I/O 密集接口可用异步驱动，耗时训练和批处理与请求处理分离。需要内置管理后台可用 Django，已有 Flask 项目沿用 Flask。纯爬虫、离线分析、模型训练不强加 Web 服务。
- Node.js 优先 TypeScript，分层业务可用 NestJS，轻量接口选 Express 或 Fastify。PHP 优先 Laravel + Eloquent，指定 ThinkPHP 时沿用。C# Web 优先 ASP.NET Core Web API + EF Core。Go 服务优先 Gin + GORM。尊重既有语言和框架，不为简单模块另起一种后端。
- Web 管理端优先 Vue 3 + Vite + Element Plus，React 项目可配 Ant Design，Angular 可配 Angular Material。移动网页按需选 Vant 或 Ant Design Mobile。按需求选择路由、状态管理与 ECharts；无需前后端分离时可沿用服务端模板。
- 微信、支付宝、抖音等平台小程序优先 Taro.js + TypeScript，按生态选 React 或 Vue 3，优先内置组件，复杂表单按需选适配目标端的组件库。指定原生或 uni-app 则沿用。区分小程序用户端与 Web 管理端，不把桌面组件库用于小程序。
- 多用户关系数据按需选 MySQL 8 或 PostgreSQL，单机轻量存储可用 SQLite。已有数据库以指定类型为准。缓存、队列、搜索、对象存储等仅在有对应业务需求时引入，并说明用途。"""

# 仅提供相关分支，组合题目可同时命中，例如“安卓端 + 图像识别”。
_SPECIALTIES = (
    (r"Android|安卓|iOS|苹果手机|鸿蒙|HarmonyOS|移动应用|手机端|跨端|Flutter|React Native|移动端|(?<![a-z])App(?![a-z])",
     "移动应用：Android 原生优先 Kotlin + Jetpack Compose，iOS 优先 Swift + SwiftUI，鸿蒙原生优先 ArkTS + ArkUI。跨端可选 Flutter + Dart 或 React Native，明确目标端、权限、离线数据与同步边界。已有 Java/XML、UIKit 要求继续使用。"),
    (r"桌面|单机|客户端软件|Swing|JavaFX|PyQt|PySide|Tkinter|WPF|WinForms|Electron|Tauri|(?<![a-z])Qt(?![a-z])",
     "桌面应用：Java 用 JavaFX 或指定的 Swing，Python 可用 PySide6，C# 可用 WPF 或 WinForms，C++ 可用 Qt，Web 技术跨平台桌面可选 Electron 或 Tauri。明确本地文件、持久化与打包目标，单机应用不增设远端管理后台。"),
    (r"爬虫|爬取|数据采集|数据分析|可视化|大数据|数仓|Spark|Hadoop|Flink|舆情|数据挖掘",
     "数据工程：按需选 Requests 或 Scrapy、pandas、NumPy、ECharts，写清来源、清洗、去重、统计口径和结果复现。明确要求分布式批处理、流处理或数仓时再选 Spark、Flink、Hive 等，勿为小样本叠加集群。"),
    (r"机器学习|深度学习|人工智能|神经网络|图像|视觉|识别|目标检测|预测|推荐系统|自然语言|大模型|知识库问答|LLM|YOLO|PyTorch|TensorFlow|(?<![a-z])RAG(?![a-z])",
     "算法与 AI：传统建模可用 scikit-learn，深度学习可用 PyTorch，视觉预处理可用 OpenCV。区分训练、推理、外部模型调用；训练类说明数据划分、基线和评价指标，检索问答说明知识来源、引用与无答案处理。不虚构数据集、精度、算力或付费接口。"),
    (r"物联网|嵌入式|单片机|传感器|STM32|ESP32|Arduino|MQTT|IoT|FPGA|树莓派",
     "物联网和嵌入式：以指定硬件为准，按实际区分设备固件、网关和平台。说明采样、数据单位、通信协议、异常与断线处理，按需使用 MQTT 或 HTTP。仅仿真时明确仿真边界，不假设已有实物或云平台。"),
    (r"地理信息|地图|空间分析|路径规划|(?<![a-z])GIS(?![a-z])|PostGIS",
     "地图与 GIS：按场景选 Leaflet、OpenLayers 或指定地图 SDK，空间查询按需用 PostGIS。说明坐标系、数据来源与地图服务依赖，避免默认已有商业授权。"),
    (r"游戏|Unity|Godot|Unreal|虚拟现实|三维仿真|数字孪生|Three\.js",
     "游戏和三维交互：优先沿用指定引擎，按目标端选 Unity、Godot 或 Three.js 等。围绕交互、场景、资源、状态和存档设计功能，单机项目不强加账号、联网或审批流程。"),
)


def tech_guidance(*inputs: str | None) -> str:
    context = "\n".join(value for value in inputs if value)
    extra = [text for pattern, text in _SPECIALTIES if re.search(pattern, context, re.I)]
    return "\n- ".join([TECH_GUIDANCE, *extra])
