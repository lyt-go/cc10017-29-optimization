"""班报交付凭据测试：中断恢复、回次去重、版本追踪与质量审查衔接。

验收场景（test_zk_a1_round4_round5_delivery_recovery）：
  选 ZK-A1 第4、第5回次生成交付凭据 → 先验第4回次 → 第5回次接收传输中断
  → 更正第4回次 → 恢复后尝试继续审查 → 查实际采用版本与未结项。

兼容性：普通 CSV 导出保持原列与原筛选，旧读者按原接口下载。
"""
from __future__ import annotations

import copy

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services.delivery import delivery_service
from app.services.shift_report import shift_reports
from app.store import store

client = TestClient(app)


@pytest.fixture(autouse=True)
def reset_delivery_state():
    """每个测试前后重置交付凭据与班报台账，并恢复钻探日志种子数据。"""
    original = copy.deepcopy(store.rows("drilling_log"))
    delivery_service.reset()
    shift_reports.reset()
    yield
    store.rows("drilling_log")[:] = original
    delivery_service.reset()
    shift_reports.reset()


def create_batch(items, title="测试交付批次"):
    resp = client.post("/api/drilling_log/delivery-batches",
                       json={"title": title, "items": items})
    assert resp.status_code == 201, resp.text
    return resp.json()


def receive(batch_id, borehole, round_no, simulate=None):
    payload = {"钻孔编号": borehole, "钻进回次": round_no}
    if simulate:
        payload["simulate"] = simulate
    return client.post(f"/api/drilling_log/delivery-batches/{batch_id}/receive",
                       json=payload)


def credential(batch_id):
    resp = client.get(f"/api/drilling_log/delivery-batches/{batch_id}")
    assert resp.status_code == 200, resp.text
    return resp.json()


def item_of(view, round_no):
    return next(i for i in view["items"] if i["钻进回次"] == round_no)


class TestAcceptanceScenario:
    """任务验收场景：ZK-A1 第4、第5回次的交付、中断、更正与恢复审查。"""

    def test_zk_a1_round4_round5_delivery_recovery(self):
        # 1) 选 ZK-A1 第4、第5回次生成交付凭据
        view = create_batch([
            {"钻孔编号": "ZK-A1", "钻进回次": "第4回次"},
            {"钻孔编号": "ZK-A1", "钻进回次": "第5回次"},
        ], title="ZK-A1 第4-5回次班报交付")
        batch_id = view["batch_id"]
        assert {i["钻进回次"] for i in view["items"]} == {"第4回次", "第5回次"}
        assert len(view["outstanding"]) == 2  # 初始两笔均未结

        # 2) 先验第4回次 → 接收凭据带实际采用的班报版本 v1
        resp = receive(batch_id, "ZK-A1", "第4回次")
        assert resp.status_code == 200, resp.text
        r4_v1 = resp.json()["receipt"]
        assert r4_v1["adopted_version"] == 1
        assert r4_v1["state"] == "effective"
        assert r4_v1["content_hash"]

        # 3) 第5回次传输中断（接收已落库、响应丢失的部分失败）
        resp = receive(batch_id, "ZK-A1", "第5回次",
                       simulate="interrupted_after_commit")
        assert resp.status_code == 502
        assert resp.json()["detail"]["committed"] is True

        # 4) 第4回次收到更正 → 铸班报 v2，旧生效接收随即失效
        resp = client.post("/api/drilling_log/shift-reports/corrections", json={
            "钻孔编号": "ZK-A1", "钻进回次": "第4回次",
            "values": {"岩芯采取率(%)": "62", "备注说明": "复核岩芯后更正采取率"},
            "remark": "复核岩芯后更正采取率",
        })
        assert resp.status_code == 201, resp.text
        correction = resp.json()
        assert correction["version"]["version"] == 2
        assert correction["affected_receipts"] == [
            {"batch_id": batch_id, "receipt_id": r4_v1["receipt_id"]}]

        # 5) 恢复后重新领取：凭据明确旧件不可继续作为本批证据
        view = credential(batch_id)
        r4_item = item_of(view, "第4回次")
        assert r4_item["state"] == "outstanding"
        assert r4_item["latest_version"] == 2
        old = r4_item["receipt_history"][0]
        assert old["state"] == "superseded"
        assert "不可作为本批证据" in old["note"]
        # 第5回次中断前已落库，恢复后凭据可见、仍生效
        r5_item = item_of(view, "第5回次")
        assert r5_item["state"] == "received"
        assert r5_item["effective_receipt"]["adopted_version"] == 1
        # 传输尝试全程留痕
        outcomes = [a["outcome"] for a in view["attempts"]]
        assert outcomes == ["received", "interrupted"]
        # 本批还欠第4回次
        assert [o["钻进回次"] for o in view["outstanding"]] == ["第4回次"]

        # 6) 恢复后尝试继续审查：开始审查被未结项阻塞，并指出还欠哪一笔
        resp = client.post("/api/quality_check/review-sessions",
                           json={"batch_id": batch_id, "reviewer": "王审查"})
        assert resp.status_code == 409
        owed = resp.json()["detail"]["outstanding"]
        assert owed == [{"钻孔编号": "ZK-A1", "钻进回次": "第4回次"}]

        # 7) 中断后重试第5回次：凭据已见其已收，幂等返回原凭据，不重复生成
        resp = receive(batch_id, "ZK-A1", "第5回次")
        assert resp.status_code == 200
        assert resp.json()["deduplicated"] is True
        r5_item = item_of(credential(batch_id), "第5回次")
        assert len(r5_item["receipt_history"]) == 1  # 仍只有中断前落库的那一笔

        # 8) 重新接收第4回次 → 采用更正后的 v2
        resp = receive(batch_id, "ZK-A1", "第4回次")
        assert resp.status_code == 200
        r4_v2 = resp.json()["receipt"]
        assert r4_v2["adopted_version"] == 2
        assert r4_v2["receipt_id"] != r4_v1["receipt_id"]
        # 同一审查批内第4回次只有一笔生效引用
        r4_item = item_of(credential(batch_id), "第4回次")
        effective = [r for r in r4_item["receipt_history"] if r["state"] == "effective"]
        assert len(effective) == 1 and effective[0]["adopted_version"] == 2

        # 9) 继续审查：开始审查成功，每个回次只有一笔生效证据引用
        resp = client.post("/api/quality_check/review-sessions",
                           json={"batch_id": batch_id, "reviewer": "王审查"})
        assert resp.status_code == 201, resp.text
        session = resp.json()
        assert session["outstanding"] == []
        assert len(session["evidence"]) == 2
        assert len({e["receipt_id"] for e in session["evidence"]}) == 2

        # 10) 查这次实际采用的版本和未结项
        session_id = session["session_id"]
        view = client.get(f"/api/quality_check/review-sessions/{session_id}").json()
        assert view["adopted_versions"] == {"ZK-A1 第4回次": 2, "ZK-A1 第5回次": 1}
        assert view["outstanding"] == []

        # 11) 依真实回次退回补做：第5回次退回后重新成为未结项，签署被阻塞
        resp = client.post(
            f"/api/quality_check/review-sessions/{session_id}/returns",
            json={"钻孔编号": "ZK-A1", "钻进回次": "第5回次",
                  "reason": "班报与岩芯鉴定记录不一致"})
        assert resp.status_code == 200, resp.text
        view = client.get(f"/api/quality_check/review-sessions/{session_id}").json()
        assert [o["钻进回次"] for o in view["outstanding"]] == ["第5回次"]
        assert view["rework"][0]["reason"] == "班报与岩芯鉴定记录不一致"
        resp = client.post(f"/api/quality_check/review-sessions/{session_id}/sign")
        assert resp.status_code == 409
        assert [o["钻进回次"] for o in resp.json()["detail"]["outstanding"]] == ["第5回次"]

        # 12) 补做：更正第5回次 → v2，重新接收后签署通过
        resp = client.post("/api/drilling_log/shift-reports/corrections", json={
            "钻孔编号": "ZK-A1", "钻进回次": "第5回次",
            "values": {"备注说明": "补充岩芯鉴定核对说明"},
            "remark": "按审查意见补充说明",
        })
        assert resp.status_code == 201
        resp = receive(batch_id, "ZK-A1", "第5回次")
        assert resp.json()["receipt"]["adopted_version"] == 2
        view = client.get(f"/api/quality_check/review-sessions/{session_id}").json()
        assert view["outstanding"] == []
        assert view["adopted_versions"]["ZK-A1 第5回次"] == 2
        resp = client.post(f"/api/quality_check/review-sessions/{session_id}/sign")
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "已通过"


class TestRoundIdentity:
    """回次身份 = 钻孔编号 + 钻进回次：同号回次不得被他孔顶替。"""

    def test_same_round_no_from_other_borehole_rejected(self):
        view = create_batch([{"钻孔编号": "ZK-A1", "钻进回次": "第5回次"}])
        batch_id = view["batch_id"]
        # 批次项解析到 ZK-A1 自己的记录（id=6），不是 ZK-B1 的同号回次（id=7）
        assert view["items"][0]["entry_id"] == 6
        # 用 ZK-B1 的第5回次顶替 → 拒绝
        resp = receive(batch_id, "ZK-B1", "第5回次")
        assert resp.status_code == 404
        assert "顶替" in resp.json()["detail"]
        # 接收 ZK-A1 第5回次，采用的班报版本快照必须属于 ZK-A1
        resp = receive(batch_id, "ZK-A1", "第5回次")
        assert resp.status_code == 200
        receipt = resp.json()["receipt"]
        history = client.get("/api/drilling_log/shift-reports",
                             params={"钻孔编号": "ZK-A1", "钻进回次": "第5回次"}).json()
        adopted = next(v for v in history["items"]
                       if v["version"] == receipt["adopted_version"])
        assert adopted["snapshot"]["钻孔编号"] == "ZK-A1"
        assert adopted["entry_id"] == 6

    def test_unknown_round_rejected_at_batch_creation(self):
        resp = client.post("/api/drilling_log/delivery-batches", json={
            "items": [{"钻孔编号": "ZK-A1", "钻进回次": "第9回次"}]})
        assert resp.status_code == 404
        assert resp.json()["detail"]["missing"] == [
            {"钻孔编号": "ZK-A1", "钻进回次": "第9回次"}]


class TestIdempotentRecovery:
    """中断恢复与回次去重。"""

    def test_duplicate_receive_returns_same_receipt(self):
        view = create_batch([{"钻孔编号": "ZK-A1", "钻进回次": "第4回次"}])
        batch_id = view["batch_id"]
        first = receive(batch_id, "ZK-A1", "第4回次").json()["receipt"]
        second = receive(batch_id, "ZK-A1", "第4回次").json()
        assert second["deduplicated"] is True
        assert second["receipt"]["receipt_id"] == first["receipt_id"]
        view = credential(batch_id)
        assert len(view["items"][0]["receipt_history"]) == 1

    def test_interrupted_before_commit_leaves_no_receipt(self):
        view = create_batch([{"钻孔编号": "ZK-A1", "钻进回次": "第5回次"}])
        batch_id = view["batch_id"]
        resp = receive(batch_id, "ZK-A1", "第5回次",
                       simulate="interrupted_before_commit")
        assert resp.status_code == 502
        assert resp.json()["detail"]["committed"] is False
        view = credential(batch_id)
        assert view["items"][0]["state"] == "outstanding"
        assert view["attempts"][0]["outcome"] == "interrupted"
        # 重试成功且只生成一笔接收
        resp = receive(batch_id, "ZK-A1", "第5回次")
        assert resp.status_code == 200
        assert resp.json()["deduplicated"] is False
        view = credential(batch_id)
        assert len(view["items"][0]["receipt_history"]) == 1

    def test_batch_creation_collapses_duplicate_rounds(self):
        view = create_batch([
            {"钻孔编号": "ZK-A1", "钻进回次": "第4回次"},
            {"钻孔编号": "ZK-A1", "钻进回次": "第4回次"},
        ])
        assert len(view["items"]) == 1
        assert view["duplicates_collapsed"] == [
            {"钻孔编号": "ZK-A1", "钻进回次": "第4回次"}]


class TestVersionTracking:
    """班报版本追踪：每个接收带实际采用版本，更正留完整版本链。"""

    def test_correction_before_any_delivery_keeps_full_history(self):
        resp = client.post("/api/drilling_log/shift-reports/corrections", json={
            "钻孔编号": "ZK-A1", "钻进回次": "第5回次",
            "values": {"岩芯采取率(%)": "90"}, "remark": "交付前自查更正"})
        assert resp.status_code == 201
        assert resp.json()["version"]["version"] == 2
        history = client.get("/api/drilling_log/shift-reports",
                             params={"钻孔编号": "ZK-A1", "钻进回次": "第5回次"}).json()
        assert [v["version"] for v in history["items"]] == [1, 2]
        assert history["items"][1]["snapshot"]["岩芯采取率(%)"] == "90"

    def test_only_one_effective_reference_after_correction(self):
        view = create_batch([{"钻孔编号": "ZK-A1", "钻进回次": "第4回次"}])
        batch_id = view["batch_id"]
        receive(batch_id, "ZK-A1", "第4回次")
        client.post("/api/drilling_log/shift-reports/corrections", json={
            "钻孔编号": "ZK-A1", "钻进回次": "第4回次",
            "values": {"岩芯采取率(%)": "63"}, "remark": "更正采取率"})
        receive(batch_id, "ZK-A1", "第4回次")
        history = item_of(credential(batch_id), "第4回次")["receipt_history"]
        effective = [r for r in history if r["state"] == "effective"]
        assert len(effective) == 1
        assert effective[0]["adopted_version"] == 2
        assert {r["state"] for r in history} == {"effective", "superseded"}


class TestReviewSessionGuards:
    """质量审查与交付凭据的衔接约束。"""

    def test_return_for_rework_requires_real_batch_round(self):
        view = create_batch([{"钻孔编号": "ZK-A1", "钻进回次": "第4回次"}])
        batch_id = view["batch_id"]
        receive(batch_id, "ZK-A1", "第4回次")
        session = client.post("/api/quality_check/review-sessions",
                              json={"batch_id": batch_id}).json()
        resp = client.post(
            f"/api/quality_check/review-sessions/{session['session_id']}/returns",
            json={"钻孔编号": "ZK-A1", "钻进回次": "第5回次", "reason": "不在本批"})
        assert resp.status_code == 404
        assert "真实回次" in resp.json()["detail"]

    def test_unknown_batch_and_session_404(self):
        assert client.get("/api/drilling_log/delivery-batches/DB-9999").status_code == 404
        assert client.get("/api/quality_check/review-sessions/RS-9999").status_code == 404


class TestLegacyCsvExport:
    """普通 CSV 导出保持原列与原筛选，旧读者按原接口下载。"""

    def test_export_columns_unchanged(self):
        resp = client.get("/api/drilling_log/export")
        assert resp.status_code == 200
        lines = resp.text.lstrip("﻿").splitlines()
        assert lines[0] == ("id,钻孔编号,钻进回次,进尺深度(m),岩芯采取率(%),"
                            "钻进异常,记录人,记录时间,备注说明,status")
        assert "version" not in lines[0]  # 不引入班报版本列

    def test_export_filters_unchanged(self):
        resp = client.get("/api/drilling_log/export", params={"钻孔编号": "ZK-A1"})
        rows = resp.text.lstrip("﻿").splitlines()[1:]
        assert rows
        assert all(row.split(",")[1] == "ZK-A1" for row in rows)

    def test_export_unaffected_by_delivery_activity(self):
        """交付、接收、更正之后，普通导出仍是原接口原格式。"""
        view = create_batch([{"钻孔编号": "ZK-A1", "钻进回次": "第4回次"}])
        batch_id = view["batch_id"]
        receive(batch_id, "ZK-A1", "第4回次")
        client.post("/api/drilling_log/shift-reports/corrections", json={
            "钻孔编号": "ZK-A1", "钻进回次": "第4回次",
            "values": {"岩芯采取率(%)": "62"}, "remark": "更正"})
        resp = client.get("/api/drilling_log/export")
        lines = resp.text.lstrip("﻿").splitlines()
        assert lines[0].count(",") == 9  # 仍是 id + 8 个原字段 + status 共 10 列
        r4_row = next(row for row in lines[1:] if row.startswith("5,"))
        assert "62" in r4_row  # 更正写回日志记录，导出反映最新值
