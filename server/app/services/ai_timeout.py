"""单次 API 中的所有 AI 调用共享截止时间，给数据库提交和代理响应保留两分钟。"""
from __future__ import annotations

import asyncio
import time
from contextlib import contextmanager
from contextvars import ContextVar

import httpx

AI_BUDGET_SECONDS = 2280
_deadline: ContextVar[float | None] = ContextVar("ai_deadline", default=None)


class AIGenerationError(Exception):
    pass


class BudgetExpired(AIGenerationError):
    """整个请求已耗尽时间，不再尝试后续供应商。"""


@contextmanager
def request_budget():
    token = _deadline.set(time.monotonic() + AI_BUDGET_SECONDS)
    try:
        yield
    finally:
        _deadline.reset(token)


def check_budget() -> float:
    deadline = _deadline.get()
    remaining = AI_BUDGET_SECONDS if deadline is None else deadline - time.monotonic()
    if remaining <= 0:
        raise BudgetExpired("本次 AI 请求已达到总时限，请精简输入或调整供应商优先级后重试")
    return remaining


def run_upstream(timeout: int, operation, *args):
    """由同步路由的工作线程调用。只让网络 I/O 进入事件循环，数据库会话留在原线程。"""
    async def send():
        remaining = check_budget()
        limit = min(timeout, remaining)
        try:
            # HTTPX 分阶段超时不能约束持续慢速返回、兼容重试和模型列表分页的总耗时。
            async with asyncio.timeout(limit):
                async with httpx.AsyncClient(timeout=limit) as client:
                    result = await operation(client, *args)
        except (TimeoutError, httpx.TimeoutException) as exc:
            check_budget()
            raise httpx.TimeoutException("供应商响应超时") from exc
        check_budget()
        return result

    return asyncio.run(send())
