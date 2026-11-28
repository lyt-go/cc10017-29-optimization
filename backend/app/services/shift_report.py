"""班报版本台账：为每个钻孔回次维护可追踪的班报版本链。

回次身份 = 钻孔编号 + 钻进回次（缺一不可，杜绝另一孔同号回次顶替）。
回次首次进入交付批次时铸 v1 班报；每次更正追加一个新版本并保留旧版本，
旧接收凭据是否仍可作为证据，凭版本链可判定、可追溯。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app.services.drilling_log import DrillingLogService

# 班报快照字段与钻探日志列表字段一致，普通 CSV 导出列不受影响。
SHIFT_REPORT_FIELDS = DrillingLogService.LIST_FIELDS


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _content_hash(snapshot: dict[str, Any]) -> str:
    payload = json.dumps(snapshot, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


@dataclass
class ShiftReportVersion:
    """某一回次班报的一个不可变版本。"""

    borehole: str
    round_no: str
    version: int
    entry_id: int
    snapshot: dict[str, Any]
    content_hash: str
    issued_at: str
    reason: str

    def view(self) -> dict[str, Any]:
        return {
            "钻孔编号": self.borehole,
            "钻进回次": self.round_no,
            "version": self.version,
            "entry_id": self.entry_id,
            "content_hash": self.content_hash,
            "issued_at": self.issued_at,
            "reason": self.reason,
            "snapshot": dict(self.snapshot),
        }


class ShiftReportLedger:
    """班报版本台账：按 (钻孔编号, 钻进回次) 维护有序版本链。"""

    def __init__(self) -> None:
        self._versions: dict[tuple[str, str], list[ShiftReportVersion]] = {}

    def reset(self) -> None:
        self._versions.clear()

    @staticmethod
    def _key(entry: dict[str, Any]) -> tuple[str, str]:
        return (str(entry.get("钻孔编号", "")), str(entry.get("钻进回次", "")))

    @staticmethod
    def _snapshot(entry: dict[str, Any]) -> dict[str, Any]:
        return {field: entry.get(field, "") for field in SHIFT_REPORT_FIELDS}

    def _mint(self, entry: dict[str, Any], reason: str) -> ShiftReportVersion:
        key = self._key(entry)
        versions = self._versions.setdefault(key, [])
        snapshot = self._snapshot(entry)
        version = ShiftReportVersion(
            borehole=key[0],
            round_no=key[1],
            version=len(versions) + 1,
            entry_id=int(entry.get("id", 0)),
            snapshot=snapshot,
            content_hash=_content_hash(snapshot),
            issued_at=_now(),
            reason=reason,
        )
        versions.append(version)
        return version

    def ensure_version(self, entry: dict[str, Any], reason: str = "首次交付") -> ShiftReportVersion:
        """返回该回次的当前版本；尚无版本时按当前日志内容铸 v1。"""
        versions = self._versions.get(self._key(entry))
        if versions:
            return versions[-1]
        return self._mint(entry, reason)

    def correct(
        self,
        entry: dict[str, Any],
        values: dict[str, Any],
        remark: str = "",
    ) -> ShiftReportVersion:
        """更正回次：把修正值写回日志记录，并追加一个新班报版本。

        若更正前还没有任何版本，先按原始内容补铸 v1，保证版本链完整、
        更正前后都有据可查。
        """
        if not self._versions.get(self._key(entry)):
            self._mint(entry, "更正前原始记录")
        for field_name, value in (values or {}).items():
            if field_name in SHIFT_REPORT_FIELDS:
                entry[field_name] = value
        reason = f"更正：{remark}" if remark else "更正"
        return self._mint(entry, reason)

    def latest(self, borehole: str, round_no: str) -> ShiftReportVersion | None:
        versions = self._versions.get((borehole, round_no))
        return versions[-1] if versions else None

    def history(
        self,
        borehole: str | None = None,
        round_no: str | None = None,
    ) -> list[ShiftReportVersion]:
        result: list[ShiftReportVersion] = []
        for (b, r), versions in sorted(self._versions.items()):
            if borehole and b != borehole:
                continue
            if round_no and r != round_no:
                continue
            result.extend(versions)
        return result


shift_reports = ShiftReportLedger()
