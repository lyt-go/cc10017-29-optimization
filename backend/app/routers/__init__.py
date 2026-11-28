"""业务路由汇总：交付凭据等固定路径路由必须先于通用资源路由注册。"""
from __future__ import annotations

from app.routers import delivery, resource

ROUTERS = [delivery, resource]
