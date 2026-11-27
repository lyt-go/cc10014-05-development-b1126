"""请求/调用级运行时上下文。

通用动作路由只有一个 action 字段，但批量签到回执、幂等键等附加参数需要传给领域层。
使用 ContextVar 避免把可变参数挂在单例 service 上造成并发串单。
"""
from __future__ import annotations

from contextvars import ContextVar
from typing import Any

action_context: ContextVar[dict[str, Any]] = ContextVar("action_context", default={})
