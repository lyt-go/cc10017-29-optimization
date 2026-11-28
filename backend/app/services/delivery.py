"""班报交付凭据：面向质量审查的回次级交付、接收、中断恢复与审查会话。

设计要点：
- 回次身份 = 钻孔编号 + 钻进回次，接收与退回都必须精确匹配，
  另一孔的同名回次不能顶替本批回次；
- 接收幂等：同一批次同一回次任意时刻至多一笔生效接收，
  中断重试返回原凭据，不会重复生成接收；
- 每次接收记录实际采用的班报版本与内容哈希，可追踪；
- 更正产生新班报版本后，未结案批次中引用旧版本的接收随即失效
  （旧件不可继续作为本批证据），该回次重新成为未结项；
- 传输中断可恢复：凭据保留已落库接收与全部传输尝试，
  恢复后据此判断还欠哪一笔。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.services.shift_report import ShiftReportLedger, shift_reports
from app.store import store

# 接收传输演练钩子：模拟中断发生在落库前 / 落库后。
SIMULATE_OUTCOMES = {"interrupted_before_commit", "interrupted_after_commit"}


class DeliveryError(Exception):
    """交付领域错误：携带 HTTP 状态码与结构化明细，由路由层转换。"""

    def __init__(self, status_code: int, detail: Any) -> None:
        super().__init__(str(detail))
        self.status_code = status_code
        self.detail = detail


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


@dataclass
class BatchItem:
    """交付批次中的一个回次项，解析时即绑定到具体日志记录。"""

    borehole: str
    round_no: str
    entry_id: int

    def key(self) -> tuple[str, str]:
        return (self.borehole, self.round_no)

    def ref(self) -> dict[str, Any]:
        return {"钻孔编号": self.borehole, "钻进回次": self.round_no}

    def view(self) -> dict[str, Any]:
        return {**self.ref(), "entry_id": self.entry_id}


@dataclass
class Receipt:
    """一笔接收凭据：记录实际采用的班报版本。"""

    receipt_id: str
    borehole: str
    round_no: str
    version: int
    content_hash: str
    received_at: str
    state: str = "effective"  # effective（生效） / superseded（已失效）
    note: str = ""

    def view(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "钻孔编号": self.borehole,
            "钻进回次": self.round_no,
            "adopted_version": self.version,
            "content_hash": self.content_hash,
            "received_at": self.received_at,
            "state": self.state,
            "note": self.note,
        }


@dataclass
class TransferAttempt:
    """一次传输尝试留痕：成功、幂等命中或中断均可追踪。"""

    attempt_id: str
    borehole: str
    round_no: str
    outcome: str  # received / duplicate / interrupted
    version: int | None
    at: str
    detail: str

    def view(self) -> dict[str, Any]:
        return {
            "attempt_id": self.attempt_id,
            "钻孔编号": self.borehole,
            "钻进回次": self.round_no,
            "outcome": self.outcome,
            "version": self.version,
            "at": self.at,
            "detail": self.detail,
        }


@dataclass
class DeliveryBatch:
    """班报交付凭据（批次）。"""

    batch_id: str
    title: str
    items: list[BatchItem]
    created_at: str
    status: str = "open"  # open（交付中） / closed（已结案）
    receipts: list[Receipt] = field(default_factory=list)
    attempts: list[TransferAttempt] = field(default_factory=list)

    def find_item(self, borehole: str, round_no: str) -> BatchItem | None:
        for item in self.items:
            if item.borehole == borehole and item.round_no == round_no:
                return item
        return None

    def effective_receipt(self, item: BatchItem) -> Receipt | None:
        for receipt in self.receipts:
            if (receipt.borehole, receipt.round_no) == item.key() and receipt.state == "effective":
                return receipt
        return None

    def receipts_for(self, item: BatchItem) -> list[Receipt]:
        return [r for r in self.receipts if (r.borehole, r.round_no) == item.key()]


@dataclass
class ReworkRequest:
    """质量审查退回补做记录，依本批真实回次发起。"""

    rework_id: str
    borehole: str
    round_no: str
    reason: str
    at: str

    def view(self) -> dict[str, Any]:
        return {
            "rework_id": self.rework_id,
            "钻孔编号": self.borehole,
            "钻进回次": self.round_no,
            "reason": self.reason,
            "at": self.at,
        }


@dataclass
class ReviewSession:
    """质量审查会话：开始审查时绑定交付凭据，证据引用实时取自生效接收。"""

    session_id: str
    batch_id: str
    reviewer: str
    started_at: str
    status: str = "审查中"  # 审查中 / 已通过
    remark: str = ""
    signed_at: str | None = None
    rework: list[ReworkRequest] = field(default_factory=list)


class DeliveryService:
    """交付凭据领域服务：批次、接收、更正联动与审查会话。"""

    def __init__(self, ledger: ShiftReportLedger) -> None:
        self.ledger = ledger
        self.reset()

    def reset(self) -> None:
        self._batches: dict[str, DeliveryBatch] = {}
        self._sessions: dict[str, ReviewSession] = {}
        self._seq = {"batch": 0, "receipt": 0, "attempt": 0, "session": 0, "rework": 0}

    def _next_id(self, kind: str, prefix: str) -> str:
        self._seq[kind] += 1
        return f"{prefix}-{self._seq[kind]:04d}"

    # ------------------------------------------------------------------
    # 回次解析：钻孔编号 + 钻进回次 精确匹配钻探日志
    # ------------------------------------------------------------------
    @staticmethod
    def resolve_entry(borehole: str, round_no: str) -> dict[str, Any] | None:
        for row in store.rows("drilling_log"):
            if (str(row.get("钻孔编号", "")) == borehole
                    and str(row.get("钻进回次", "")) == round_no):
                return row
        return None

    # ------------------------------------------------------------------
    # 交付批次
    # ------------------------------------------------------------------
    def create_batch(
        self,
        title: str,
        items: list[dict[str, str]],
    ) -> tuple[DeliveryBatch, list[dict[str, str]]]:
        """生成交付凭据。重复回次项去重折叠；不存在的回次整批拒绝。"""
        if not items:
            raise DeliveryError(422, "交付批次至少包含一个回次")
        resolved: list[BatchItem] = []
        missing: list[dict[str, str]] = []
        duplicates: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for raw in items:
            borehole = str(raw.get("钻孔编号", "")).strip()
            round_no = str(raw.get("钻进回次", "")).strip()
            if not borehole or not round_no:
                raise DeliveryError(422, "每个交付项必须同时给出钻孔编号和钻进回次")
            key = (borehole, round_no)
            if key in seen:
                duplicates.append({"钻孔编号": borehole, "钻进回次": round_no})
                continue
            seen.add(key)
            entry = self.resolve_entry(borehole, round_no)
            if entry is None:
                missing.append({"钻孔编号": borehole, "钻进回次": round_no})
                continue
            resolved.append(BatchItem(borehole, round_no, int(entry.get("id", 0))))
        if missing:
            raise DeliveryError(404, {
                "message": "以下回次在钻探日志中不存在，不能生成交付凭据",
                "missing": missing,
            })
        batch = DeliveryBatch(
            batch_id=self._next_id("batch", "DB"),
            title=title or "班报交付批次",
            items=resolved,
            created_at=_now(),
        )
        self._batches[batch.batch_id] = batch
        for item in resolved:
            entry = self.resolve_entry(item.borehole, item.round_no)
            if entry is not None:
                self.ledger.ensure_version(entry)
        return batch, duplicates

    def get_batch(self, batch_id: str) -> DeliveryBatch:
        batch = self._batches.get(batch_id)
        if batch is None:
            raise DeliveryError(404, f"交付批次 {batch_id} 不存在")
        return batch

    def outstanding(self, batch: DeliveryBatch) -> list[dict[str, str]]:
        """本批还欠哪一笔：没有生效接收的回次。"""
        return [item.ref() for item in batch.items if batch.effective_receipt(item) is None]

    # ------------------------------------------------------------------
    # 接收（幂等，可中断恢复）
    # ------------------------------------------------------------------
    def receive(
        self,
        batch_id: str,
        borehole: str,
        round_no: str,
        simulate: str | None = None,
    ) -> tuple[Receipt, bool]:
        """接收一个回次，返回 (接收凭据, 是否幂等命中)。

        - 回次必须属于本批（同孔同号），否则拒绝，防止他孔同号顶替；
        - 已存在生效接收时幂等返回原凭据，不重复生成；
        - 新接收采用该回次当前最新班报版本；
        - simulate 为恢复演练钩子：模拟传输在落库前/后中断。
        """
        batch = self.get_batch(batch_id)
        if batch.status != "open":
            raise DeliveryError(409, f"交付批次 {batch_id} 已结案，不能继续接收")
        if simulate is not None and simulate not in SIMULATE_OUTCOMES:
            raise DeliveryError(422, f"未知演练钩子：{simulate}，可选 {sorted(SIMULATE_OUTCOMES)}")
        item = batch.find_item(borehole, round_no)
        if item is None:
            raise DeliveryError(404, (
                f"批次 {batch_id} 不包含 {borehole} {round_no}；"
                "回次按 钻孔编号+钻进回次 认定，不能用其他孔的同名回次顶替"
            ))
        if simulate == "interrupted_before_commit":
            self._log_attempt(batch, item, "interrupted", None, "传输中断：接收未落库")
            raise DeliveryError(502, {"message": "传输中断，接收未落库，可安全重试", "committed": False})
        existing = batch.effective_receipt(item)
        if existing is not None:
            self._log_attempt(batch, item, "duplicate", existing.version,
                              "已存在生效接收，幂等返回原凭据")
            return existing, True
        version = self.ledger.latest(item.borehole, item.round_no)
        if version is None:
            entry = self.resolve_entry(item.borehole, item.round_no)
            if entry is None:  # 防御：批次生成后日志记录被移除
                raise DeliveryError(404, f"钻探日志中已找不到 {borehole} {round_no}")
            version = self.ledger.ensure_version(entry)
        receipt = Receipt(
            receipt_id=self._next_id("receipt", "RCPT"),
            borehole=item.borehole,
            round_no=item.round_no,
            version=version.version,
            content_hash=version.content_hash,
            received_at=_now(),
            note=f"采用班报 v{version.version}",
        )
        batch.receipts.append(receipt)
        if simulate == "interrupted_after_commit":
            self._log_attempt(batch, item, "interrupted", version.version,
                              "接收已落库，响应传输中断")
            raise DeliveryError(502, {
                "message": "接收已落库但传输中断，恢复后凭交付凭据续传，不要重新生成接收",
                "committed": True,
                "receipt_id": receipt.receipt_id,
            })
        self._log_attempt(batch, item, "received", version.version, "接收成功")
        return receipt, False

    def _log_attempt(
        self,
        batch: DeliveryBatch,
        item: BatchItem,
        outcome: str,
        version: int | None,
        detail: str,
    ) -> None:
        batch.attempts.append(TransferAttempt(
            attempt_id=self._next_id("attempt", "ATT"),
            borehole=item.borehole,
            round_no=item.round_no,
            outcome=outcome,
            version=version,
            at=_now(),
            detail=detail,
        ))

    # ------------------------------------------------------------------
    # 更正：新版本生效后，未结案批次里的旧接收随即失效
    # ------------------------------------------------------------------
    def correct_round(
        self,
        borehole: str,
        round_no: str,
        values: dict[str, Any],
        remark: str = "",
    ) -> tuple[Any, list[dict[str, str]]]:
        """更正回次，返回 (新班报版本, 被置为失效的接收清单)。"""
        entry = self.resolve_entry(borehole, round_no)
        if entry is None:
            raise DeliveryError(404, f"钻探日志中不存在 {borehole} {round_no}，无法更正")
        version = self.ledger.correct(entry, values, remark)
        affected: list[dict[str, str]] = []
        for batch in self._batches.values():
            if batch.status != "open":
                continue
            item = batch.find_item(borehole, round_no)
            if item is None:
                continue
            receipt = batch.effective_receipt(item)
            if receipt is not None:
                receipt.state = "superseded"
                receipt.note = f"班报已更正为 v{version.version}，旧件不可作为本批证据"
                affected.append({"batch_id": batch.batch_id, "receipt_id": receipt.receipt_id})
        return version, affected

    # ------------------------------------------------------------------
    # 凭据视图
    # ------------------------------------------------------------------
    def credential_view(self, batch_id: str) -> dict[str, Any]:
        batch = self.get_batch(batch_id)
        items_view: list[dict[str, Any]] = []
        for item in batch.items:
            latest = self.ledger.latest(item.borehole, item.round_no)
            effective = batch.effective_receipt(item)
            items_view.append({
                **item.view(),
                "latest_version": latest.version if latest else None,
                "state": "received" if effective is not None else "outstanding",
                "effective_receipt": effective.view() if effective else None,
                "receipt_history": [r.view() for r in batch.receipts_for(item)],
            })
        outstanding = self.outstanding(batch)
        return {
            "batch_id": batch.batch_id,
            "title": batch.title,
            "status": batch.status,
            "created_at": batch.created_at,
            "items": items_view,
            "outstanding": outstanding,
            "complete": not outstanding,
            "attempts": [a.view() for a in batch.attempts],
        }

    def list_batches(self) -> list[dict[str, Any]]:
        return [
            {
                "batch_id": batch.batch_id,
                "title": batch.title,
                "status": batch.status,
                "created_at": batch.created_at,
                "item_count": len(batch.items),
                "outstanding_count": len(self.outstanding(batch)),
            }
            for batch in self._batches.values()
        ]

    # ------------------------------------------------------------------
    # 质量审查会话
    # ------------------------------------------------------------------
    def start_review(self, batch_id: str, reviewer: str, remark: str = "") -> ReviewSession:
        """开始审查：凭交付凭据确认本批无未结项，否则指出还欠哪一笔。"""
        batch = self.get_batch(batch_id)
        outstanding = self.outstanding(batch)
        if outstanding:
            raise DeliveryError(409, {
                "message": "本批仍有未结回次，不能开始审查",
                "outstanding": outstanding,
            })
        session = ReviewSession(
            session_id=self._next_id("session", "RS"),
            batch_id=batch.batch_id,
            reviewer=reviewer or "未指定",
            started_at=_now(),
            remark=remark,
        )
        self._sessions[session.session_id] = session
        return session

    def get_session(self, session_id: str) -> ReviewSession:
        session = self._sessions.get(session_id)
        if session is None:
            raise DeliveryError(404, f"审查会话 {session_id} 不存在")
        return session

    def session_view(self, session_id: str) -> dict[str, Any]:
        """审查视图：实际采用的班报版本、生效证据引用与未结项。"""
        session = self.get_session(session_id)
        batch = self.get_batch(session.batch_id)
        evidence: list[dict[str, Any]] = []
        adopted: dict[str, int] = {}
        for item in batch.items:
            effective = batch.effective_receipt(item)
            if effective is not None:
                evidence.append({
                    **item.view(),
                    "receipt_id": effective.receipt_id,
                    "adopted_version": effective.version,
                    "content_hash": effective.content_hash,
                })
                adopted[f"{item.borehole} {item.round_no}"] = effective.version
        return {
            "session_id": session.session_id,
            "batch_id": session.batch_id,
            "reviewer": session.reviewer,
            "status": session.status,
            "started_at": session.started_at,
            "signed_at": session.signed_at,
            "remark": session.remark,
            "evidence": evidence,
            "adopted_versions": adopted,
            "outstanding": self.outstanding(batch),
            "rework": [r.view() for r in session.rework],
        }

    def return_for_rework(
        self,
        session_id: str,
        borehole: str,
        round_no: str,
        reason: str = "",
    ) -> ReworkRequest:
        """依本批真实回次退回补做：生效接收失效，该回次重新成为未结项。"""
        session = self.get_session(session_id)
        if session.status != "审查中":
            raise DeliveryError(409, f"审查会话 {session_id} 已签署，不能退回")
        batch = self.get_batch(session.batch_id)
        item = batch.find_item(borehole, round_no)
        if item is None:
            raise DeliveryError(404, (
                f"会话 {session_id} 的批次不包含 {borehole} {round_no}，"
                "退回补做必须针对本批真实回次"
            ))
        receipt = batch.effective_receipt(item)
        if receipt is None:
            raise DeliveryError(409, f"{borehole} {round_no} 当前没有生效接收，无需退回")
        receipt.state = "superseded"
        receipt.note = f"质量审查退回补做：{reason or '未说明'}"
        rework = ReworkRequest(
            rework_id=self._next_id("rework", "RW"),
            borehole=borehole,
            round_no=round_no,
            reason=reason,
            at=_now(),
        )
        session.rework.append(rework)
        return rework

    def sign_session(self, session_id: str) -> ReviewSession:
        """签署审查意见：仍有未结项时拒绝并列出。"""
        session = self.get_session(session_id)
        if session.status != "审查中":
            raise DeliveryError(409, f"审查会话 {session_id} 已签署")
        batch = self.get_batch(session.batch_id)
        outstanding = self.outstanding(batch)
        if outstanding:
            raise DeliveryError(409, {
                "message": "仍有未结回次，不能签署审查意见",
                "outstanding": outstanding,
            })
        session.status = "已通过"
        session.signed_at = _now()
        batch.status = "closed"
        return session


delivery_service = DeliveryService(shift_reports)
