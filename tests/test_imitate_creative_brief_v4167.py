# -*- coding: utf-8 -*-
"""V4.167 · 模仿创作视频创意与产品准确度增强专项（E01–E03）。

覆盖：
- E01 产品简报归一化 / 缺事实阻断 / 产品事实边界进入脚本与出片；
- E02 模仿档位变成可验证规则，不满足时确认闸门退回；
- E03 场景加密抽帧、证据时码 / 可信度 / 可迁移性、音频未知、创意假设标注。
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
from models import GenerationJob, ImitateAnalysisScript  # noqa: E402


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _brief():
    return {"product_url": "https://shop.example.com/mug",
            "selling_points": ["折叠收纳", "无需外接电源"],
            "audience": "商务出差人群", "conversion_goal": "加购"}


def _job(request_json=None):
    req = {"target_platform": "Meta", "target_spec_id": "sp-test",
           "structure_fidelity": "high", "product_brief": _brief(),
           "creative_direction": "减少夸张运镜"}
    req.update(request_json or {})
    return SimpleNamespace(job_id="imv_v167", owner_id=7, owner_name="tester",
                           request_json=req, result_json={})


def _analysis():
    return {
        "A4": {"shots": [{"index": 1, "tc_start": "0", "tc_end": "2", "duration": 2},
                         {"index": 2, "tc_start": "2", "tc_end": "4", "duration": 2}]},
        "A7": {"occurrences": [{"type": "sales", "text": "原片销量第一"}]},
        "A10": {"why_effective": ["先展示问题"],
                "hypotheses": [{"claim": "先展示问题", "evidence_tc": "0.0",
                                "confidence": "high", "transferable": True}]},
    }


class TestBriefAndRules(unittest.TestCase):
    def test_01_normalize_brief_requires_identity_and_selling_point(self):
        import imitate_creative_brief as cb
        ready = cb.normalize_product_brief(_brief())
        self.assertEqual(ready["status"], "ready")
        self.assertEqual(ready["missing"], [])
        self.assertEqual(len(ready["selling_points"]), 2)
        bad = cb.normalize_product_brief({"audience": "出差人群"})
        self.assertEqual(bad["status"], "needs_input")
        self.assertIn("请填写产品链接或已有产品分析", bad["missing"])
        self.assertIn("请填写至少一个主推卖点", bad["missing"])

    def test_02_require_brief_raises_blocked_error(self):
        import imitate_creative_brief as cb
        with self.assertRaises(cb.BriefIncomplete) as ctx:
            cb.require_brief({"product_url": "https://x.example"})
        self.assertEqual(ctx.exception.blocked, "brief_incomplete")

    def test_03_fidelity_rules_are_actionable(self):
        import imitate_creative_brief as cb
        high = cb.fidelity_rules("high")
        middle = cb.fidelity_rules("medium")
        low = cb.fidelity_rules("low")
        self.assertEqual(high["shot_policy"], "all_shots")
        self.assertFalse(high["allow_reorder"])
        self.assertEqual(middle["shot_policy"], "hook_proof_cta")
        self.assertTrue(middle["allow_reorder"])
        self.assertEqual(low["shot_policy"], "mechanism_only")
        for rules in (high, middle, low):
            self.assertTrue(rules["keep"] and rules["change"] and rules["verify"])

    def test_04_migration_plan_and_product_boundary(self):
        import imitate_creative_brief as cb
        plan = cb.migration_plan("medium", cb.require_brief(_brief()), _analysis())
        for key in ("keep", "change", "prove", "action", "verify", "source_boundary"):
            self.assertTrue(plan.get(key), key)
        self.assertIn("折叠收纳", plan["prove"])
        self.assertIn("加购", plan["action"])

    def test_05_validate_migration_rejects_label_only_change(self):
        import imitate_creative_brief as cb
        script = {"C2": {"fidelity": "high", "fidelity_rules": cb.fidelity_rules("high"),
                         "migration_plan": cb.migration_plan("high", cb.require_brief(_brief()))},
                  "C3": {"shots": [{"structure_role": "叙事骨架"},
                                   {"structure_role": "叙事骨架"}]}}
        self.assertTrue(any("FIDELITY_HIGH" in x for x in cb.validate_migration(script, "high")))
        script["C3"]["shots"] = [{"structure_role": "逐镜保留"},
                                 {"structure_role": "逐镜保留"}]
        self.assertEqual(cb.validate_migration(script, "high"), [])
        # 老脚本没有规则字段时保持兼容，不被新闸门误伤
        self.assertEqual(cb.validate_migration({"C2": {}, "C3": {"shots": []}}, "high"), [])

    def test_06_evidence_entries_require_real_timecode(self):
        import imitate_analysis_script as ias
        rows = ias._evidence_entries([
            {"claim": "开场对比", "evidence_tc": "0.0", "confidence": "HIGH",
             "transferable": True},
            {"claim": "看不到的声音", "evidence_tc": "99", "transferable": True},
        ], [0.0, 1.0, 2.0])
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["evidence_tc"], "0.0")
        self.assertEqual(rows[0]["confidence"], "high")
        self.assertTrue(rows[0]["is_hypothesis"])
        self.assertEqual(rows[1]["evidence_tc"], "unverified")
        self.assertFalse(rows[1]["transferable"])

    def test_07_sample_frames_dense_opening_and_budget(self):
        import imitate_analysis_script as ias
        times = ias.sample_frame_times(30.0, [7.5, 15.0], cap=ias.FRAME_BUDGET)
        self.assertLessEqual(len(times), ias.FRAME_BUDGET)
        self.assertEqual(times[0], 0.0)
        self.assertIn(7.5, times)
        self.assertIn(15.0, times)
        self.assertTrue(any(0 < t < 0.6 for t in times))
        # V4.184：均匀锚点先占额，末帧必须在采样内；34.9s 不再只盖前 43%。
        self.assertEqual(times[-1], 30.0)
        full = ias.sample_frame_times(34.9, [8.0, 17.0, 26.0], cap=ias.FRAME_BUDGET)
        self.assertEqual(full[-1], 34.9)
        self.assertGreater(full[-2], 20.0)
        plain = ias.sample_frame_times(18.0, None, cap=6)
        self.assertLessEqual(len(plain), 6)
        self.assertEqual(plain[-1], 18.0)


class TestTaskAndScriptContract(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.engine = create_engine("sqlite:///" + self.tmp.name,
                                    connect_args={"check_same_thread": False, "timeout": 30},
                                    future=True)
        self.Session = sessionmaker(bind=self.engine, autoflush=False, future=True)
        self._p1 = mock.patch.object(migrations, "engine", self.engine)
        self._p2 = mock.patch.object(migrations, "SessionLocal", self.Session)
        self._p1.start(); self._p2.start()
        migrations.ensure_schema()
        self.user = SimpleNamespace(id=7, username="tester")
        self.snap = {"name": "参考片", "file": "/files/a.mp4", "source": "url",
                     "file_hash": "hash_v167", "duration_sec": 18.0, "aspect_ratio": "9:16"}

    def tearDown(self):
        self._p2.stop(); self._p1.stop()
        self.engine.dispose()
        os.unlink(self.tmp.name)

    def test_08_create_task_freezes_brief_and_direction(self):
        import imitate_video as iv
        db = self.Session()
        r = iv.create_task(db, self.user, source_snapshot=self.snap,
                           options={"target_platform": "Meta", "product_brief": _brief(),
                                    "creative_direction": "真实使用优先"},
                           rights_ack=True)
        job = db.query(GenerationJob).filter_by(job_id=r["job_id"]).first()
        self.assertEqual(job.request_json["product_brief"]["status"], "ready")
        self.assertEqual(job.request_json["creative_direction"], "真实使用优先")
        self.assertEqual(job.request_json["reference_analysis"]["scope"],
                         "creative_mechanism_only")
        self.assertIsNone(job.next_poll_at)
        db.close()

    def test_09_create_task_rejects_incomplete_brief(self):
        # V4.169：产品简报改为完全可选，空简报也能建单（原 V4.167 断言「拒绝建单」已过时）。
        # 产品准确度的防线保留在创作脚本事实边界与出片闸门，不再前置到建任务阶段。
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

    def test_10_normalize_creation_freezes_rules_and_plan(self):
        import imitate_creation_script as ics
        job = _job()
        out = ics.normalize_creation({}, analysis=_analysis(), job=job,
                                     spec={"spec_id": "sp-test", "verification": "A"})
        self.assertEqual(out["C2"]["fidelity"], "high")
        self.assertEqual(out["C2"]["fidelity_rules"]["shot_policy"], "all_shots")
        self.assertTrue(out["C2"]["migration_plan"]["prove"])
        self.assertEqual(out["C7"]["product_brief_status"], "ready")
        self.assertNotIn("PRODUCT_BRIEF_INCOMPLETE", out["C7"]["blocking_issues"])

    def test_11_confirm_blocks_when_fidelity_not_met(self):
        import imitate_creation_script as ics
        db = self.Session()
        row = ImitateAnalysisScript(script_id="ias_v167", owner_id=7, file_hash="h",
                                    status="analyzed", script_json=_analysis())
        job = _job()
        job.result_json = {"analysis_script_id": "ias_v167"}
        db.add(row)
        db.commit()
        script = ics.normalize_creation({}, analysis=_analysis(), job=job,
                                        spec={"spec_id": "sp-test", "verification": "A"})
        script["C3"]["shots"] = [{"structure_role": "叙事骨架", "duration": 1,
                                  "tc_start": "0", "tc_end": "1"},
                                 {"structure_role": "叙事骨架", "duration": 1,
                                  "tc_start": "1", "tc_end": "2"}]
        self.assertTrue(any("FIDELITY" in x for x in ics.validate_for_confirm(script)))
        script["C3"]["shots"] = [{"structure_role": "逐镜保留", "duration": 1,
                                  "tc_start": "0", "tc_end": "1"},
                                 {"structure_role": "逐镜保留", "duration": 1,
                                  "tc_start": "1", "tc_end": "2"}]
        self.assertFalse(any("FIDELITY" in x for x in ics.validate_for_confirm(script)))
        db.close()

    def test_12_render_meta_carries_brief_and_migration(self):
        import imitate_render as ir
        db = self.Session()
        job = _job({"target_duration_sec": 4, "language": "zh"})
        script = {
            "C1": {"platform": "Meta", "target_aspect": "9:16", "ad_product": "Reels"},
            "C2": {"fidelity": "high", "hook": "钩子",
                   "fidelity_rules": __import__("imitate_creative_brief").fidelity_rules("high"),
                   "migration_plan": __import__("imitate_creative_brief").migration_plan(
                       "high", __import__("imitate_creative_brief").require_brief(_brief()))},
            "C3": {"shots": [{"tc_start": "0", "tc_end": "2", "duration": 2,
                              "visual_prompt": "收纳动作",
                              "structure_role": "逐镜保留"},
                             {"tc_start": "2", "tc_end": "4", "duration": 2,
                              "visual_prompt": "取出使用",
                              "structure_role": "逐镜保留"}]},
            "C4": {}, "C5": {"items": []}, "C6": {},
            "C7": {"blocking_issues": [], "product_brief_status": "ready",
                   "product_claim_boundary": "产品事实只取自简报"},
        }
        row = ImitateAnalysisScript(script_id="ias_v167", owner_id=7, file_hash="h",
                                    status="analyzed", script_json=_analysis(),
                                    creation_json={"status": "confirmed",
                                                   "script_json": script,
                                                   "meta_json": {"status": "confirmed",
                                                                 "idempotency_key": "k1"}})
        db.add(row)
        db.commit()
        job.result_json = {"analysis_script_id": "ias_v167",
                           "creation_script_id": "ias_v167"}
        out = ir.build_render_snapshot(db, job)
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["meta"]["product_brief_status"], "ready")
        self.assertEqual(out["meta"]["fidelity"], "high")
        self.assertIn("创意迁移计划", out["prompt"])
        self.assertIn("产品事实边界", out["prompt"])
        db.close()


class TestSourceContractV4167(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = _read("frontend/src/pages/ImitateVideo.tsx")
        cls.api = _read("frontend/src/api.ts")
        cls.analysis = _read("backend/imitate_analysis_script.py")
        cls.creation = _read("backend/imitate_creation_script.py")

    def test_13_frontend_product_brief_inputs(self):
        for token in ("iv-product-url", "iv-product-analysis", "iv-product-selling",
                      "iv-product-audience", "iv-product-goal", "iv-direction",
                      "analyzeProduct()", "landingAnalysis", "buildBrief()",
                      "product_brief: brief", "creative_direction: creativeDirection.trim()"):
            self.assertIn(token, self.page)

    def test_14_no_stale_free_claim(self):
        self.assertNotIn("本步不产生费用", self.page)
        self.assertIn("尚未提交视频渲染费用", self.page)

    def test_15_analysis_marks_hypothesis_and_unknown_audio(self):
        self.assertIn("hypothesis_notice", self.analysis)
        self.assertIn("evidence_map", self.analysis)
        self.assertIn("audio_analysis_status", self.analysis)
        self.assertIn("scene_change_times", self.analysis)
        self.assertIn("migration_plan", self.creation)
        self.assertIn("fidelity_rules", self.creation)


if __name__ == "__main__":
    unittest.main(verbosity=2)
