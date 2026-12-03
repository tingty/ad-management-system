# -*- coding: utf-8 -*-
"""V4.184 · 出片质量第一批专项（抽帧覆盖 / 识图探针 / 叙事角色 / 镜头规则 /
目标时长以建单配置为准 / 质量报告 / 同原片回归口径）。"""
import copy
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _six_shot_script(target=15):
    return {
        "C1": {"target_duration_sec": target, "platform": "Meta", "target_aspect": "9:16"},
        "C2": {"fidelity": "high", "hook": "动作钩子", "cta": "了解更多",
               "migration_plan": {"keep": "x", "change": "y", "prove": "z", "action": "a"},
               "fidelity_rules": {"shot_policy": "all_shots"}},
        "C3": {"shots": [
            {"index": i, "tc_start": 0, "tc_end": 0, "duration": target / 6,
             "visual_prompt": "产品画面", "camera": "推镜" if i != 4 else "",
             "movement_path": "", "transition": "", "keep": True,
             "structure_role": "逐镜保留"}
            for i in range(1, 7)
        ]},
        "C4": {}, "C5": {"toggles": {}, "items": []}, "C6": {"voiceover_text": ""},
        "C7": {"blocking_issues": [], "product_claim_boundary": "纯结构演绎"},
        "C8": {"estimated_cost": {"amount": 2.78, "currency": "USD"}},
    }


class TestFrameCoverage(unittest.TestCase):
    def test_34_9s_full_coverage_and_last_frame(self):
        import imitate_analysis_script as ias
        self.assertEqual("imitate-analysis/1.3", ias.FRAMEWORK_VERSION)
        self.assertEqual(20, ias.FRAME_BUDGET)
        times = ias.sample_frame_times(34.9, [8.0, 17.0, 26.0], cap=ias.FRAME_BUDGET)
        self.assertLessEqual(len(times), ias.FRAME_BUDGET)
        self.assertEqual(0.0, times[0])
        self.assertEqual(34.9, times[-1])
        self.assertGreater(times[-2], 20.0, "后 56% 时长必须有采样点")
        for scene in (8.0, 17.0, 26.0):
            self.assertIn(scene, times)
        note = _read("backend/imitate_analysis_script.py")
        self.assertIn("均匀锚点（含首/末帧）", note)


class TestVisionProbe(unittest.TestCase):
    def test_probe_image_recognizer(self):
        import llm_catalog
        self.assertTrue(llm_catalog._vision_probe_ok('{"shape":"circle","color":"green"}'))
        self.assertTrue(llm_catalog._vision_probe_ok("圆形，绿色"))
        self.assertFalse(llm_catalog._vision_probe_ok("OK"))
        self.assertFalse(llm_catalog._vision_probe_ok("红色方形"))
        self.assertGreater(len(llm_catalog._vision_probe_image()), 100)

    def test_analysis_usage_requires_probe_and_failure_blocks_ready(self):
        import llm_catalog

        async def _ok_text(req, preset):
            return {"ok": True, "reply": "OK"}

        async def _bad_probe(req, preset):
            return {"ok": False, "error_type": "vision_mismatch", "message": "读图失败"}

        with mock.patch.dict(llm_catalog._TESTERS, {"openai": _ok_text}), \
             mock.patch.object(llm_catalog, "vision_probe", _bad_probe):
            import asyncio
            res = asyncio.run(llm_catalog.test_llm_connection({
                "provider": "custom", "protocol": "openai", "api_key": "k",
                "base_url": "https://x", "model": "qwen-plus", "usage": ["analysis"],
            }))
        self.assertFalse(res["ok"], "analysis 用途文本通过但识图失败，不能算就绪")
        self.assertEqual("vision_mismatch", res["error_type"])
        self.assertIn("vision_probe", res)

    def test_capability_prefers_real_probe(self):
        from providers import vision_capability
        cfg = SimpleNamespace(model="qwen-vl-max", provider="custom", vision_probe_ok=False)
        state, reason = vision_capability(cfg)
        self.assertEqual("no", state)
        self.assertIn("探针", reason)
        cfg.vision_probe_ok = True
        self.assertEqual("yes", vision_capability(cfg)[0])


class TestNarrativeRoles(unittest.TestCase):
    def test_role_sequence(self):
        from imitate_creative_brief import narrative_role_for
        self.assertEqual(
            ["hook", "scene", "proof", "proof", "lifestyle", "cta"],
            [narrative_role_for(i, 6) for i in range(1, 7)])
        self.assertEqual(["hook", "proof", "cta"], [narrative_role_for(i, 3) for i in range(1, 4)])

    def test_normalize_and_render_prompt(self):
        import imitate_creation_script as ics
        job = SimpleNamespace(request_json={"target_duration_sec": 30, "product_brief": {}})
        data = {"C3": {"shots": [{"index": i, "visual_prompt": "画面%d" % i}
                                 for i in range(1, 7)]}}
        out = ics.normalize_creation(data, analysis={"A6": {}}, job=job, spec={})
        roles = [s["narrative_role"] for s in out["C3"]["shots"]]
        self.assertEqual("hook", roles[0])
        self.assertEqual("cta", roles[-1])
        src = _read("backend/imitate_render.py")
        self.assertIn("NARRATIVE_ROLE_LABELS", src)
        self.assertIn("叙事角色", src)


class TestQualityRules(unittest.TestCase):
    def test_static_long_shot_and_missing_motion_warn_without_blocking(self):
        from imitate_script_doctor import preflight_script
        s = _six_shot_script()
        for shot in s["C3"]["shots"]:
            shot["camera"] = ""
            shot["duration"] = 8.0 if shot["index"] == 4 else 2.0
        req = {"target_duration_sec": 15,
               "product_brief": {"selling_points": ["云朵般回弹"]}}
        meta = {"creation_context": {"source": "user_brief", "user_facts": [],
                                     "observed_facts": [], "claims_needing_review": []}}
        r = preflight_script(s, analysis={"A4": {"shots": []}}, req=req,
                             meta=meta, target_duration_sec=15)
        codes = {w["code"] for w in r["quality_warnings"]}
        self.assertIn("STATIC_SHOT_TOO_LONG", codes)
        self.assertIn("SELLING_POINT_NOT_COVERED", codes)
        self.assertNotIn("block", {i["action"] for i in r["issues"]}, r["issues"])

    def test_no_brief_no_selling_point_warning(self):
        from imitate_script_doctor import preflight_script
        s = _six_shot_script()
        r = preflight_script(s, analysis={"A4": {"shots": []}},
                             req={"target_duration_sec": 15}, meta={},
                             target_duration_sec=15)
        codes = {w["code"] for w in r["quality_warnings"]}
        self.assertNotIn("SELLING_POINT_NOT_COVERED", codes)


class TestTargetDurationAuthority(unittest.TestCase):
    def test_30s_and_22s_frozen_values_drive_timeline(self):
        from imitate_creative_brief import normalize_timeline_to_target, parse_timecode
        for target in (30, 22):
            script = _six_shot_script(target=15)
            out, changed = normalize_timeline_to_target(script, target)
            self.assertTrue(changed)
            total = round(sum(parse_timecode(s["duration"]) for s in out["C3"]["shots"]), 2)
            self.assertEqual(float(target), total)
        src = _read("frontend/src/pages/ImitateVideo.tsx")
        self.assertIn("30 秒", src)
        self.assertIn("以这里填写的数值为准", src)


class TestQualityReport(unittest.TestCase):
    def test_report_fail_downgrades_to_draft_and_never_rerenders(self):
        import video_quality_report as vqr
        from creative_tasks import deliverable_grade

        def _frames(path, duration, count=3):
            return [b"fake"], {"status": "ok", "times": [0.5]}

        async def _audit(frame, cfg):
            return {"status": "ok", "checks": {
                "product_presence": {"status": "fail", "detail": "未看到产品"},
                "value_visibility": {"status": "ok", "detail": ""},
                "visual_conflict": {"status": "ok", "detail": ""},
                "ocr": {"status": "ok", "detail": ""},
            }}

        with mock.patch("video_vision_audit.extract_frames", _frames), \
             mock.patch("video_vision_audit.audit_image_quality", _audit):
            import asyncio
            report = asyncio.run(vqr.quality_report("/tmp/fake.mp4", 15, {}))
        self.assertEqual("fail", report["status"])
        self.assertEqual("draft", deliverable_grade(
            {"ok": True}, {"status": "ok"}, {"status": "ok"},
            quality_status=report["status"]))
        self.assertIn("不自动重渲染", report["note"])
        src = _read("backend/creative_tasks.py")
        self.assertIn("_quality_report_of", src)
        self.assertIn('"quality_report": quality', src)


if __name__ == "__main__":
    unittest.main()
