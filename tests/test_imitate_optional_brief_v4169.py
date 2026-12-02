# -*- coding: utf-8 -*-
"""V4.169 · 模仿创作视频：产品简报改为完全可选专项。

覆盖：
- 建任务不再因空简报抛 422，上传视频即可「提交并自动分析」；
- 空简报不写 PRODUCT_BRIEF_INCOMPLETE，纯结构模仿如实标注；
- 已填简报仍校验事实边界（不把原片商业信息原样搬进新片）；
- 出片闸门区分「填了但不足」与「纯结构模仿」，后者放行；
- 前端简报区标选填、提交校验不再依赖简报。
"""
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import _bootstrap  # noqa: E402
import migrations  # noqa: E402
from models import GenerationJob  # noqa: E402


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _brief():
    return {"product_url": "https://shop.example.com/mug",
            "selling_points": ["折叠收纳", "无需外接电源"],
            "audience": "商务出差人群", "conversion_goal": "加购"}


def _job(request_json=None):
    req = {"target_platform": "Meta", "target_spec_id": "sp-test",
           "structure_fidelity": "high", "product_brief": _brief()}
    req.update(request_json or {})
    return SimpleNamespace(job_id="imv_v169", owner_id=7, owner_name="tester",
                           request_json=req, result_json={})


def _analysis():
    return {
        "A4": {"shots": [{"index": 1, "tc_start": "0", "tc_end": "2", "duration": 2},
                         {"index": 2, "tc_start": "2", "tc_end": "4", "duration": 2}]},
        "A7": {"occurrences": [{"type": "sales", "text": "原片销量第一"}]},
        "A10": {"hypotheses": [{"claim": "先展示问题", "evidence_tc": "0.0",
                                "confidence": "high", "transferable": True}]},
    }


class TestCreateTaskOptional(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        os.unlink(self.tmp.name)
        self.engine = create_engine("sqlite:///" + self.tmp.name)
        self.Session = sessionmaker(bind=self.engine, autoflush=False)
        self._p1 = mock.patch.object(migrations, "engine", self.engine)
        self._p2 = mock.patch.object(migrations, "SessionLocal", self.Session)
        self._p1.start(); self._p2.start()
        migrations.ensure_schema()
        self.user = SimpleNamespace(id=7, username="tester")
        self.snap = {"file": "/tmp/ref.mp4", "source": "upload",
                     "name": "ref.mp4", "duration_sec": 4, "width": 1080,
                     "height": 1920, "aspect_ratio": "9:16", "fps": 30,
                     "has_audio": False, "bytes": 1024, "source_url": ""}

    def tearDown(self):
        self._p2.stop(); self._p1.stop()
        self.engine.dispose()
        if os.path.exists(self.tmp.name):
            os.unlink(self.tmp.name)

    def test_01_empty_brief_creates_task(self):
        import imitate_video as iv
        db = self.Session()
        r = iv.create_task(db, self.user, source_snapshot=self.snap,
                           options={"target_platform": "Meta", "product_brief": {}},
                           rights_ack=True)
        job = db.query(GenerationJob).filter_by(job_id=r["job_id"]).first()
        self.assertIsNotNone(job)
        self.assertEqual(db.query(GenerationJob).count(), 1)
        self.assertEqual(job.request_json["product_brief"]["status"], "needs_input")
        db.close()

    def test_02_no_brief_key_also_creates_task(self):
        import imitate_video as iv
        db = self.Session()
        r = iv.create_task(db, self.user, source_snapshot=self.snap,
                           options={"target_platform": "Meta"}, rights_ack=True)
        job = db.query(GenerationJob).filter_by(job_id=r["job_id"]).first()
        self.assertEqual(job.request_json["product_brief"]["status"], "needs_input")
        db.close()

    def test_03_filled_brief_is_frozen(self):
        import imitate_video as iv
        db = self.Session()
        r = iv.create_task(db, self.user, source_snapshot=self.snap,
                           options={"target_platform": "Meta", "product_brief": _brief()},
                           rights_ack=True)
        job = db.query(GenerationJob).filter_by(job_id=r["job_id"]).first()
        self.assertEqual(job.request_json["product_brief"]["status"], "ready")
        self.assertEqual(len(job.request_json["product_brief"]["selling_points"]), 2)
        db.close()


class TestScriptAndGate(unittest.TestCase):
    def test_04_empty_brief_no_blocking_issue(self):
        import imitate_creation_script as ics
        job = _job({"product_brief": {}})
        out = ics.normalize_creation({}, analysis=_analysis(), job=job,
                                     spec={"spec_id": "sp-test", "verification": "A"})
        self.assertNotIn("PRODUCT_BRIEF_INCOMPLETE", out["C7"]["blocking_issues"])
        self.assertEqual(out["C7"]["product_brief_declared"], "none")
        self.assertIn("纯结构模仿", out["C2"]["migration_plan"]["prove"])

    def test_05_user_provided_flag_set(self):
        import imitate_creation_script as ics
        out = ics.normalize_creation({}, analysis=_analysis(), job=_job(),
                                     spec={"spec_id": "sp-test", "verification": "A"})
        self.assertEqual(out["C7"]["product_brief_declared"], "user_provided")
        self.assertEqual(out["C7"]["product_brief_status"], "ready")

    def test_06_empty_brief_still_blocks_copied_claim(self):
        import imitate_creative_brief as cb
        script = {"C5": {"items": [{"type": "sales", "original": "原片销量第一",
                                    "rewritten": "原片销量第一", "retain": True}]}}
        issues = cb.product_claim_issues(script, cb.normalize_product_brief({}))
        self.assertIn("PRODUCT_CLAIM_UNVERIFIED", issues)

    def test_07_filled_brief_allows_boundary_claim(self):
        import imitate_creative_brief as cb
        brief = cb.normalize_product_brief({"product_analysis": "折叠收纳；无需外接电源"})
        script = {"C5": {"items": [{"type": "sales", "original": "折叠收纳",
                                    "rewritten": "折叠收纳设计", "retain": True}]}}
        self.assertNotIn("PRODUCT_CLAIM_UNVERIFIED", cb.product_claim_issues(script, brief))

    def test_08_render_gate_allows_pure_structure(self):
        import imitate_render as ir
        # V4.172/R06：产品简报（含"填了但不足"）不再是出片硬门，纯结构模仿可继续。
        src = _read("backend/imitate_render.py")
        self.assertNotIn('brief_declared == "user_provided"', src)
        self.assertNotIn('"product_brief_status" in c7 and str(c7.get("product_brief_status")', src)


class TestFrontendOptional(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = _read("frontend/src/pages/ImitateVideo.tsx")

    def test_09_summary_marked_optional(self):
        # V4.172/界面简化：产品信息独立可见且始终标「可选」。
        self.assertIn('aria-label="产品信息"', self.page)
        self.assertIn("可选", self.page)
        self.assertNotIn("主推卖点必填", self.page)

    def test_10_create_job_no_missing_block(self):
        self.assertIn("const { brief } = buildBrief()", self.page)
        self.assertNotIn("目标产品信息不足，已停在待补充状态", self.page)
        self.assertNotIn("if (missing.length)", self.page)

    def test_11_build_brief_no_missing(self):
        self.assertIn("return { brief }", self.page)
        self.assertNotIn("missing.push('主推卖点')", self.page)

    def test_12_submit_not_gated_by_brief(self):
        # V4.172：产品始终可选，不填使用原片产品，文案见右栏说明。
        self.assertIn("不填则根据原视频中的产品创作", self.page)


if __name__ == "__main__":
    unittest.main(verbosity=2)
