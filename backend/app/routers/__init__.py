"""业务路由汇总：所有模块共用一套资源路由，外加仪表盘路由。"""
from __future__ import annotations

from app.routers import resource
from app.routers import dashboard
from app.routers import review

ROUTERS = [dashboard, review, resource]

# Export resource router for backward compatibility
router = resource.router