# -*- coding: utf-8 -*-
"""V4.165 · 模仿创作视频数据正确性与溯源专项（F04–F07）。

覆盖：
- F04 建单时服务端按登记规格校验并冻结快照，规格冲突可解释；
- F05 缓存命中与非缓存两路共用分析完成推进函数，缓存键纳入模型版本；
- F06 任务列表按 view/key 独立取脚本并加 owner 过滤；
- F07 生成过程合并写 result_json，保留脚本 ID / 确认键 / 渲染终态。
"""
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import imitate_creation_script as ics  # noqa: E402
import imitate_video  # noqa: E402


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class TestDataSnapshotV4165(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.video = _read("backend/imitate_video.py")
        cls.router = _read("backend/routers.py")
        cls.worker = _read("backend/creative_tasks.py")
        cls.analysis = _read("backend/imitate_analysis_script.py")
        cls.creation = _read("backend/imitate_creation_script.py")

    def test_01_spec_validated_at_create(self):
        self.assertIn("from media_spec_library import entry_for_spec_id", self.video)
        self.assertIn('raise ValueError(f"目标投放规格未在视频规格库登记：{spec_id}")', self.video)
        self.assertIn('raise ValueError("请选择目标投放平台与版位规格")', self.video)

    def test_02_spec_snapshot_fields(self):
        for key in ("target_spec_id", "target_platform", "target_ad_product",
                    "target_aspect_ratio", "target_duration_min", "target_duration_max",
                    "spec_verification", "spec_version", "target_duration_sec"):
            self.assertIn(f'"{key}"', self.video)

    def test_03_create_endpoint_maps_spec_error(self):
        # V4.167/E01：路由按异常标记区分 spec_invalid 与 brief_incomplete。
        self.assertIn('getattr(e, "blocked", "spec_invalid")', self.router)

    def test_04_spec_conflict_is_explained(self):
        self.assertIn('"blocked": "spec_conflict"', self.router)
        self.assertIn("目标规格与建单时冻结的规格不一致", self.router)

    def test_05_shared_advance_function(self):
        self.assertIn("def advance_after_analysis(db, job) -> dict:", self.creation)
        self.assertIn("ics.advance_after_analysis(db, job)", self.worker)
        self.assertIn("ics.advance_after_analysis(db, job)", self.router)

    def test_06_cache_key_includes_model(self):
        self.assertIn("def current_analysis_model(db) -> str:", self.analysis)
        # V4.167/E03：缓存键同时纳入模型与证据版本，旧分析不被新证据口径复用。
        self.assertIn("evidence_version=ias.FRAMEWORK_VERSION", self.router)

    def test_07_list_scripts_read_independently(self):
        # V4.174/R09：分析脚本仍从共享分析行读，创作脚本改从任务专属行按 job_id 读。
        self.assertIn('if key == "analysis_script_json":', self.video)
        self.assertIn('creation_by_job.get(view.get("job_id") or "")', self.video)
        self.assertNotIn('row.creation_json if "creation_script_json" in targets[0][1]', self.video)

    def test_08_list_scripts_owner_isolated(self):
        self.assertIn("ImitateAnalysisScript.owner_id == user.id", self.video)

    def test_09_result_json_merged(self):
        self.assertGreaterEqual(self.worker.count('**(job.result_json or {})'), 4)

    def test_10_render_terminal_state(self):
        self.assertIn('"render_status": ("done" if job.status == "succeeded" else "needs_attention")',
                      self.worker)
        self.assertIn('"render_status": res.get("render_status") or ""', self.worker)

    def test_11_asset_keeps_provenance(self):
        for token in ('"analysis_script_id": res.get("analysis_script_id") or ""',
                      '"creation_script_id": res.get("creation_script_id") or ""',
                      '"creation_idempotency_key": res.get("creation_idempotency_key") or ""'):
            self.assertIn(token, self.worker)


class TestBehaviorV4165(unittest.TestCase):
    def test_12_unknown_spec_raises_value_error(self):
        db = mock.Mock()
        user = SimpleNamespace(id=1, username="u")
        with self.assertRaises(ValueError):
            imitate_video.create_task(
                db, user, source_snapshot={"file": "x.mp4"},
                options={"target_spec_id": "sp-not-registered", "auto_pipeline": True},
                rights_ack=True)

    def test_13_known_spec_is_frozen(self):
        specs = ics.video_spec_options()
        self.assertTrue(specs)
        captured = {}
        db = mock.Mock()
        db.add.side_effect = lambda j: captured.setdefault("job", j)
        user = SimpleNamespace(id=1, username="u")
        out = imitate_video.create_task(
            db, user, source_snapshot={"file": "x.mp4"},
            options={"target_spec_id": specs[0]["spec_id"], "auto_pipeline": True,
                     "product_brief": {"product_url": "https://example.com/p",
                                       "selling_points": ["真实卖点"]}},
            rights_ack=True)
        req = captured["job"].request_json
        self.assertEqual(req["target_spec_id"], specs[0]["spec_id"])
        self.assertEqual(req["target_platform"], specs[0]["platform"])
        self.assertEqual(req["spec_version"], "video/v1")
        self.assertTrue(out["job_id"])

    def test_14_advance_after_analysis_shared(self):
        job = SimpleNamespace(
            request_json={"auto_pipeline": True, "target_platform": "Meta"},
            result_json={"analysis_script_id": "ias_1"},
            stage="analysis_ready", status="queued", progress=30,
            next_poll_at=None, updated_at=None,
            error_code=None, error_stage=None, error_message=None, error_action=None)
        db = mock.Mock()
        db.query.return_value.filter.return_value.first.return_value = None
        with mock.patch.object(ics, "creation_model_gate", return_value=[]):
            out = ics.advance_after_analysis(db, job)
        self.assertTrue(out["ok"])
        self.assertEqual(job.stage, "creation_pending")
        self.assertEqual(job.result_json["creation_status"], "pending")

    def test_15_gate_failure_is_explained(self):
        job = SimpleNamespace(
            request_json={"auto_pipeline": True, "target_platform": "Meta"},
            result_json={"analysis_script_id": "ias_1"},
            stage="analysis_ready", status="queued", progress=30,
            next_poll_at=None, updated_at=None,
            error_code=None, error_stage=None, error_message=None, error_action=None)
        db = mock.Mock()
        db.query.return_value.filter.return_value.first.return_value = None
        with mock.patch.object(ics, "creation_model_gate", return_value=[{"usage": "copy"}]):
            out = ics.advance_after_analysis(db, job)
        self.assertFalse(out["ok"])
        self.assertEqual(job.stage, "creation_unavailable")
        self.assertIn("文案模型未就绪", job.error_message)


if __name__ == "__main__":
    unittest.main(verbosity=2)
