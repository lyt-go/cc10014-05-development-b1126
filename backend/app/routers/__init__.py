"""路由汇总：专用签到/调班路由先注册，随后注册通用资源路由。"""
from __future__ import annotations

from app.routers import attendance, resource

ROUTERS = [attendance, resource]
