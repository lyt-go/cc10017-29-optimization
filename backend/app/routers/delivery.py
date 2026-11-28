"""班报交付凭据与质量审查会话接口。

本路由必须先于通用资源路由注册（见 app.routers.ROUTERS 顺序），
固定路径才不会被 /api/{module}/{entry_id} 动态匹配抢占。
原有 GET /api/drilling_log/export 普通 CSV 导出保持原列与原筛选，旧读者不受影响。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.services import service_for
from app.services.delivery import DeliveryError, delivery_service
from app.services.shift_report import shift_reports

router = APIRouter(prefix="/api", tags=["班报交付凭据"])


def _raise(exc: DeliveryError) -> None:
    raise HTTPException(status_code=exc.status_code, detail=exc.detail)


def _quality_service():
    service = service_for("quality_check")
    if service is None:  # 防御：模块被摘除
        raise HTTPException(status_code=404, detail="质量审查模块不可用")
    return service


class DeliveryItemPayload(BaseModel):
    钻孔编号: str
    钻进回次: str


class CreateBatchPayload(BaseModel):
    title: str = ""
    items: list[DeliveryItemPayload] = Field(min_length=1)


class ReceivePayload(BaseModel):
    钻孔编号: str
    钻进回次: str
    # 恢复演练钩子：interrupted_before_commit / interrupted_after_commit
    simulate: str | None = None


class CorrectionPayload(BaseModel):
    钻孔编号: str
    钻进回次: str
    values: dict[str, Any] = Field(default_factory=dict)
    remark: str = ""


class StartReviewPayload(BaseModel):
    batch_id: str
    reviewer: str = ""
    remark: str = ""


class ReturnPayload(BaseModel):
    钻孔编号: str
    钻进回次: str
    reason: str = ""


# ---------------------------------------------------------------------------
# 班报版本台账
# ---------------------------------------------------------------------------
@router.get("/drilling_log/shift-reports")
def shift_report_history(
    borehole: str | None = Query(default=None, alias="钻孔编号"),
    round_no: str | None = Query(default=None, alias="钻进回次"),
) -> dict[str, Any]:
    """班报版本链查询：按钻孔+回次追溯每次交付/更正采用的版本。"""
    versions = shift_reports.history(borehole, round_no)
    return {"items": [v.view() for v in versions], "total": len(versions)}


@router.post("/drilling_log/shift-reports/corrections", status_code=201)
def correct_shift_report(payload: CorrectionPayload) -> dict[str, Any]:
    """更正回次：写回日志记录并铸新班报版本；未结案批次中的旧接收随即失效。"""
    try:
        version, affected = delivery_service.correct_round(
            payload.钻孔编号, payload.钻进回次, payload.values, payload.remark)
    except DeliveryError as exc:
        _raise(exc)
    return {
        "ok": True,
        "message": f"{payload.钻孔编号} {payload.钻进回次} 已更正为班报 v{version.version}",
        "version": version.view(),
        "affected_receipts": affected,
    }


# ---------------------------------------------------------------------------
# 交付凭据（批次）
# ---------------------------------------------------------------------------
@router.post("/drilling_log/delivery-batches", status_code=201)
def create_delivery_batch(payload: CreateBatchPayload) -> dict[str, Any]:
    """生成交付凭据：回次按 钻孔编号+钻进回次 解析，重复项去重折叠。"""
    try:
        batch, duplicates = delivery_service.create_batch(
            payload.title, [item.model_dump() for item in payload.items])
    except DeliveryError as exc:
        _raise(exc)
    view = delivery_service.credential_view(batch.batch_id)
    if duplicates:
        view["duplicates_collapsed"] = duplicates
    return view


@router.get("/drilling_log/delivery-batches")
def list_delivery_batches() -> dict[str, Any]:
    """交付凭据列表。"""
    return {"items": delivery_service.list_batches()}


@router.get("/drilling_log/delivery-batches/{batch_id}")
def get_delivery_credential(batch_id: str) -> dict[str, Any]:
    """交付凭据视图：每个回次的生效接收、版本链、未结项与传输尝试。"""
    try:
        return delivery_service.credential_view(batch_id)
    except DeliveryError as exc:
        _raise(exc)


@router.post("/drilling_log/delivery-batches/{batch_id}/receive")
def receive_round(batch_id: str, payload: ReceivePayload) -> dict[str, Any]:
    """接收一个回次（幂等）：已收则返回原凭据，不在本批则拒绝顶替。"""
    try:
        receipt, deduplicated = delivery_service.receive(
            batch_id, payload.钻孔编号, payload.钻进回次, simulate=payload.simulate)
    except DeliveryError as exc:
        _raise(exc)
    return {
        "ok": True,
        "deduplicated": deduplicated,
        "message": "已存在生效接收，幂等返回原凭据" if deduplicated else "接收成功",
        "receipt": receipt.view(),
    }


# ---------------------------------------------------------------------------
# 质量审查会话
# ---------------------------------------------------------------------------
@router.post("/quality_check/review-sessions", status_code=201)
def start_review_session(payload: StartReviewPayload) -> dict[str, Any]:
    """开始审查：凭交付凭据确定本批还欠哪一笔，无未结项才能立案。"""
    service = _quality_service()
    try:
        return service.start_review(payload.batch_id, payload.reviewer, payload.remark)
    except DeliveryError as exc:
        _raise(exc)


@router.get("/quality_check/review-sessions/{session_id}")
def get_review_session(session_id: str) -> dict[str, Any]:
    """审查进度：实际采用的班报版本、生效证据引用与未结项。"""
    service = _quality_service()
    try:
        return service.review_session_view(session_id)
    except DeliveryError as exc:
        _raise(exc)


@router.post("/quality_check/review-sessions/{session_id}/returns")
def return_for_rework(session_id: str, payload: ReturnPayload) -> dict[str, Any]:
    """依本批真实回次退回补做：生效接收失效，该回次重新成为未结项。"""
    service = _quality_service()
    try:
        rework = service.return_for_rework(
            session_id, payload.钻孔编号, payload.钻进回次, payload.reason)
    except DeliveryError as exc:
        _raise(exc)
    return {"ok": True, "message": f"{payload.钻孔编号} {payload.钻进回次} 已退回补做", "rework": rework}


@router.post("/quality_check/review-sessions/{session_id}/sign")
def sign_review_session(session_id: str) -> dict[str, Any]:
    """签署审查意见：仍有未结项时拒绝并列出。"""
    service = _quality_service()
    try:
        return service.sign_review(session_id)
    except DeliveryError as exc:
        _raise(exc)
