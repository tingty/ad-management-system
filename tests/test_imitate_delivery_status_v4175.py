# -*- coding: utf-8 -*-
"""V4.175 · 提交四：交付与状态专项（R13–R19）。

覆盖：
- R13 真实能力说明不扩大；
- R14 原片预览带鉴权 Blob，错误分类提示；
- R15 下载状态、失败原因与重试；
- R16 五阶段终态枚举、原因/动作/可否下载由服务端下发；
- R17 provider_submitted_at 落库，渲染等待不再用创建时间；
- R18 多连接并发只有一次条件 UPDATE 能推进出片；
- R19 交付等级统一，文件生成成功不等于广告可投放。
"""
import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import _bootstrap  # noqa: E402
import migrations  # noqa: E402
from models import GenerationJob  # noqa: E402


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class TestCapabilityAndMediaContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = _read("frontend/src/pages/ImitateVideo.tsx")
        cls.api = _read("frontend/src/api.ts")
        cls.router = _read("backend/routers.py")
        cls.bridge = _read("backend/imitate_render.py")
        cls.video = _read("backend/imitate_video.py")
        cls.tasks = _read("backend/creative_tasks.py")
        cls.models = _read("backend/models.py")
        cls.migrations = _read("backend/migrations.py")

    def test_01_real_capability_notice(self):
        # R13：确认区如实说明整片 prompt，且不把产品图参考暗示为视觉约束。
        self.assertIn("CAPABILITY_NOTICE", self.page)
        self.assertIn("未实现逐镜拼接、首帧图生视频与配音", self.page)
        self.assertIn("产品图仅保存为参考，未参与视觉约束", self.page)
        self.assertIn("产品图（可选，已保存参考但未参与视觉约束）", self.page)
        self.assertIn("整片 prompt 提交", self.bridge)

    def test_02_source_preview_uses_auth_blob(self):
        # R14：<video> 不再直接吃未带 Bearer 的 URL；切换/卸载 revoke。
        self.assertIn("fetchAuthBlob", self.api)
        self.assertIn("Authorization: `Bearer ${token}`", self.api)
        self.assertIn("fetchAuthBlob(", self.page)
        self.assertIn("URL.revokeObjectURL(objectUrl)", self.page)
        for token in ("无权限预览原片", "原片授权已过期", "原片文件缺失"):
            self.assertIn(token, self.page)
        self.assertNotIn("imitateVideoApi.sourceUrl(t.job_id)", self.page)

    def test_03_download_error_closed_loop(self):
        # R15：下载有状态、失败有原因、按钮可重试。
        for token in ("downloadingId", "downloadFailedId", "重试下载", "下载中…", "downloadVideo(t)"):
            self.assertIn(token, self.page)
        self.assertIn("已下载，请核对时长、编码与比例后再投放", self.page)

    def test_04_terminal_enum_and_frozen_material(self):
        # R16：canceled/cancelled 归一，停态不轮询，原因/动作/可否下载来自服务端。
        self.assertIn('"cancelled" if str(status or "") == "canceled"', self.video)
        self.assertIn("def _can_poll(", self.video)
        self.assertIn('"can_poll": _can_poll(', self.video)
        for token in ('"reason":', '"retry_action":', '"can_download":', '"phase":'):
            self.assertIn(token, self.video)
        self.assertIn("冻结资料与版本（本任务，不含顶部未提交表单）", self.page)
        self.assertIn("can_poll", self.page)
        self.assertIn("GRADE_LABEL", self.page)

    def test_05_provider_submitted_at_wiring(self):
        # R17：受理时刻落库 + 迁移不回填创建时间 + 任务视图双计时。
        self.assertIn("provider_submitted_at = Column(DateTime", self.models)
        self.assertIn('("V4.175.1", "provider_submitted_at", _migrate_v4175_1)', self.migrations)
        self.assertIn("旧任务不回填创建时间", self.migrations)
        self.assertIn("job.provider_submitted_at = _submitted_at", self.tasks)
        self.assertIn("_n(job.provider_submitted_at)", self.tasks)
        self.assertIn('"render_wait_sec"', self.video)
        self.assertIn('"total_elapsed_sec"', self.video)

    def test_06_atomic_claim_contract(self):
        # R18：出片状态推进是条件 UPDATE，不再先查后写。
        self.assertIn("def claim_render_submission(", self.bridge)
        self.assertIn("GenerationJob.stage == \"creation_confirmed\"", self.bridge)
        self.assertIn("claim_render_submission(", self.router)
        self.assertIn("render_claim_conflict", self.router)

    def test_07_deliverable_grade_contract(self):
        # R19：资产等级与任务终态同源，unavailable 不冒充通过。
        self.assertIn("def deliverable_grade(", self.tasks)
        self.assertIn('"deliverable_grade": grade', self.tasks)
        self.assertIn('v.get("deliverable_grade") or deliverable_grade(', self.tasks)
        self.assertIn('"evidence_gate": evidence_status', self.tasks)
        self.assertIn('"evidence_gate": str(v.get("evidence_status") or "")', self.tasks)
        self.assertIn("视觉复核异常", self.tasks)


class TestDeliverableGrade(unittest.TestCase):
    def test_08_grade_matrix(self):
        from creative_tasks import deliverable_grade
        verdict = {"ok": True, "delivery_status": "compliant"}
        self.assertEqual("ok", deliverable_grade(verdict, {}, {"status": "ok"}))
        self.assertEqual("draft", deliverable_grade(verdict, {}, {"status": "unavailable"}))
        self.assertEqual("draft", deliverable_grade(verdict, {}, {"status": "ok"},
                                                    evidence_status="needs_input"))
        self.assertEqual("noncompliant", deliverable_grade(
            verdict, {"status": "hard_fail"}, {"status": "ok"}))
        self.assertEqual("noncompliant", deliverable_grade(
            {**verdict, "ok": False}, {}, {"status": "ok"}))
        self.assertEqual("noncompliant", deliverable_grade(
            verdict, {}, {"status": "violation"}))


class TestStatusView(unittest.TestCase):
    def test_09_cancelled_is_normalized_and_not_polled(self):
        import imitate_video as iv
        job = SimpleNamespace(
            job_id="imv_cancel", request_json={"name": "x"}, result_json={},
            status="canceled", stage="creation_pending", error_message="用户停止",
            error_code="MANUAL_STOP", error_action="重新创建任务",
            created_at=datetime.utcnow(), cancel_requested=True, provider_submitted_at=None)
        view = iv._task_view(job)
        self.assertEqual("cancelled", view["status"])
        self.assertEqual("creation", view["phase"])
        self.assertEqual(3, view["workflow_step"])
        self.assertFalse(view["can_poll"])
        self.assertEqual("用户停止", view["reason"])
        self.assertEqual("重新创建任务", view["retry_action"])

    def test_10_succeeded_exposes_grade_and_timers(self):
        import imitate_video as iv
        submitted = datetime.utcnow()
        job = SimpleNamespace(
            job_id="imv_ok", request_json={"name": "x", "target_duration_sec": 15},
            result_json={"assets": [{"asset_id": "a1", "url": "/files/x.mp4"}],
                         "deliverable_grade": "draft", "evidence_gate": "needs_input",
                         "duration_sec": 15, "render_status": "done"},
            status="succeeded", stage="completed", error_message="", error_code="",
            error_action="", created_at=submitted, cancel_requested=False,
            provider_submitted_at=submitted)
        view = iv._task_view(job)
        self.assertEqual(5, view["workflow_step"])
        self.assertTrue(view["can_download"])
        self.assertFalse(view["can_poll"])
        self.assertEqual("draft", view["deliverable_grade"])
        self.assertEqual("needs_input", view["evidence_gate"])
        self.assertIsNotNone(view["render_wait_sec"])
        self.assertEqual(15, view["frozen_material"]["target_duration_sec"])


class TestAtomicRenderClaim(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.engine = create_engine(
            "sqlite:///" + self.tmp.name,
            connect_args={"check_same_thread": False, "timeout": 30}, future=True)
        self.Session = sessionmaker(bind=self.engine, autoflush=False,
                                    autocommit=False, future=True)
        self._p1 = mock.patch.object(migrations, "engine", self.engine)
        self._p2 = mock.patch.object(migrations, "SessionLocal", self.Session)
        self._p1.start()
        self._p2.start()
        migrations.ensure_schema()
        db = self.Session()
        db.add(GenerationJob(
            job_id="imv_race", kind="imitate_video", owner_id=1,
            status="queued", stage="creation_confirmed", request_json={},
            result_json={"creation_script_id": "ics_1"}, provider_config_id=None))
        db.commit()
        db.close()
        with self.engine.begin() as conn:
            conn.execute(text("PRAGMA journal_mode=WAL"))

    def tearDown(self):
        self._p2.stop()
        self._p1.stop()
        self.engine.dispose()
        if os.path.exists(self.tmp.name):
            os.unlink(self.tmp.name)

    def test_11_two_connections_claim_only_once(self):
        import imitate_render as ir
        now = datetime.utcnow()
        key = "u1:v:idem_v4175"
        barrier = threading.Barrier(2)
        results: list[bool] = []

        def claim():
            s = self.Session()
            try:
                barrier.wait(timeout=15)
                results.append(ir.claim_render_submission(
                    s, SimpleNamespace(job_id="imv_race"), idem_key=key,
                    request_json={"prompt": "p"}, result_json={"render_status": "submitting"},
                    provider_config_id=9, provider_model="m", now=now))
            finally:
                s.close()

        threads = [threading.Thread(target=claim) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(2, len(results))
        self.assertEqual(1, sum(1 for x in results if x))
        self.assertEqual(1, sum(1 for x in results if not x))

        db = self.Session()
        row = db.query(GenerationJob).filter_by(job_id="imv_race").first()
        self.assertEqual("submitting", row.stage)
        self.assertEqual(key, row.idempotency_key)
        self.assertEqual(9, row.provider_config_id)
        db.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
