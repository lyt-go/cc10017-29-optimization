"""质量审查领域服务"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.delivery import delivery_service


class QualityCheckService(BaseModuleService):
    MODULE = "quality_check"
    ENTITY = "审查记录"
    LIST_FIELDS = ["审查对象", "审查类型", "审查标准", "审查结论", "不符合项", "审查人", "审查日期", "备注说明"]
    REQUIRED_FIELDS = ["审查对象", "审查类型", "审查标准"]
    STATUS_ORDER = ["待审查", "审查中", "已通过", "需整改"]
    ACTION_RULES = {"开始审查": "审查中", "签署意见": "已通过", "退回整改": "需整改"}
    NEGATIVE_ACTIONS = []

    # ------------------------------------------------------------------
    # 班报交付凭据驱动的审查会话
    # ------------------------------------------------------------------
    def start_review(self, batch_id: str, reviewer: str, remark: str = "") -> dict[str, Any]:
        """开始审查：凭班报交付凭据确定本批还欠哪一笔，无未结项才能立案。"""
        session = delivery_service.start_review(batch_id, reviewer, remark)
        return delivery_service.session_view(session.session_id)

    def review_session_view(self, session_id: str) -> dict[str, Any]:
        """审查进度：实际采用的班报版本、生效证据引用与未结项。"""
        return delivery_service.session_view(session_id)

    def return_for_rework(
        self,
        session_id: str,
        borehole: str,
        round_no: str,
        reason: str = "",
    ) -> dict[str, Any]:
        """依本批真实回次退回补做。"""
        rework = delivery_service.return_for_rework(session_id, borehole, round_no, reason)
        return rework.view()

    def sign_review(self, session_id: str) -> dict[str, Any]:
        """签署审查意见：仍有未结项时拒绝。"""
        session = delivery_service.sign_session(session_id)
        return delivery_service.session_view(session.session_id)
