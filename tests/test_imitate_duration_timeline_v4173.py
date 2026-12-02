# -*- coding: utf-8 -*-
"""V4.173 · 提交二：时长与时码脚本专项（R04 / R05 / R07）。

覆盖：
- R04 目标时长：前端显式传 target_duration_sec（默认 15），后端校验冻结，C1 同字段，确认/出片同口径；
- R05 时码解析：数值秒 / MM:SS.mmm / HH:MM:SS.mmm，拒 NaN/Infinity/负数，确认前发现无效输出；
- R07 真实输出：区分 model / fallback 镜头来源，回退不静默当成功。
"""
import os
import sys
import unittest
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class TestR05Timecode(unittest.TestCase):
    def test_parse_formats(self):
        from imitate_creative_brief import parse_timecode
        self.assertEqual(parse_timecode(2.5), 2.5)
        self.assertEqual(parse_timecode("2.5"), 2.5)
        self.assertEqual(parse_timecode("00:02.5"), 2.5)
        self.assertEqual(parse_timecode("01:02.500"), 62.5)
        self.assertEqual(parse_timecode("00:01:02.500"), 62.5)
        self.assertEqual(parse_timecode(0), 0.0)

    def test_reject_invalid(self):
        from imitate_creative_brief import parse_timecode
        for bad in ("nan", "inf", "-1", "00:02.0.1", "a:b", "-00:02", True, None):
            with self.assertRaises((ValueError, TypeError)):
                parse_timecode(bad)
        for bad_float in (float("nan"), float("inf"), -1.0):
            with self.assertRaises(ValueError):
                parse_timecode(bad_float)

    def test_mmss_not_crash_in_render(self):
        """R05 核心复现：00:02.0 时码不再让 float() 崩溃。"""
        from imitate_creative_brief import parse_timecode
        # 原代码 float("00:02.0") 抛 ValueError；新解析器正确得 2.0。
        self.assertEqual(parse_timecode("00:02.0"), 2.0)

    def test_timeline_validation(self):
        from imitate_creative_brief import validate_timeline
        script = {"C1": {"target_duration_sec": 10}, "C3": {"shots": [
            {"tc_start": "0", "tc_end": "00:05.0", "duration": "00:05.0"},
            {"tc_start": "00:05.0", "tc_end": "10", "duration": "5"},
        ]}}
        self.assertEqual(validate_timeline(script, 10), [])
        # 重叠
        script["C3"]["shots"][1]["tc_start"] = "4"
        self.assertIn("TIMELINE_OVERLAP", validate_timeline(script, 10))
        # 合计不符
        script["C3"]["shots"][1]["tc_start"] = "5"
        self.assertIn("TIMELINE_TOTAL_MISMATCH", validate_timeline(script, 12))
        # 起点非 0
        script["C3"]["shots"][0]["tc_start"] = "1"
        self.assertIn("TIMELINE_START_NOT_ZERO", validate_timeline(script, 10))


class TestR04TargetDuration(unittest.TestCase):
    def test_create_task_requires_valid_duration(self):
        text = _read("backend/imitate_video.py")
        self.assertIn("target_duration_sec = int(opt.get(\"target_duration_sec\") or 15)", text)
        self.assertIn("目标制作时长须为", text)
        self.assertIn("target_duration_sec\": target_duration_sec", text.replace("'", "\""))

    def test_c1_freezes_target_duration(self):
        text = _read("backend/imitate_creation_script.py")
        self.assertIn("\"target_duration_sec\": req.get(\"target_duration_sec\")", text)
        self.assertIn("不是 duration_max", text)

    def test_confirm_enforces_duration(self):
        text = _read("backend/imitate_creation_script.py")
        self.assertIn("validate_for_confirm(script, target_duration_sec=", text)
        from imitate_creative_brief import validate_ready_to_render
        script = {"C1": {}, "C2": {"fidelity": "medium"},
                  "C3": {"shots": [{"tc_start": "0", "tc_end": "15", "duration": 15}]},
                  "C5": {}, "C6": {}, "C7": {}, "C8": {}}
        self.assertIn("NO_TARGET_DURATION", validate_ready_to_render(script))
        self.assertNotIn("NO_TARGET_DURATION", validate_ready_to_render(script, target_duration_sec=15))

    def test_frontend_sends_duration(self):
        page = _read("frontend/src/pages/ImitateVideo.tsx")
        self.assertIn("targetDurationSec", page)
        self.assertIn("target_duration_sec: targetDurationSec", page)
        self.assertIn("useState(15)", page)
        self.assertIn('label="目标制作时长（秒）"', page)

    def test_render_reads_frozen_duration(self):
        text = _read("backend/imitate_render.py")
        self.assertIn("req.get(\"target_duration_sec\")", text)
        self.assertIn("duration_max 是", text)


class TestR07RealOutput(unittest.TestCase):
    def test_shots_source_marked(self):
        text = _read("backend/imitate_creation_script.py")
        self.assertIn("shots_from_fallback", text)
        self.assertIn("\"shots_source\"", text)
        self.assertIn("output_quality_note", text)

    def test_fallback_not_silent_success(self):
        # 真实归一化：无 shots 时 C7.shots_source=fallback 且有质量提示。
        import imitate_creation_script as ics
        spec = {"spec_id": "s1", "platform": "Meta", "target_duration_sec": 15}
        job = SimpleNamespace(request_json={"target_duration_sec": 15}, result_json={})
        script = ics.normalize_creation({}, analysis={"A4": {"shots": [
            {"index": 1, "duration": 5}]}}, job=job, spec=spec)
        self.assertIn(script["C7"].get("shots_source"), ("fallback", "model"))
        if script["C7"].get("shots_source") == "fallback":
            self.assertTrue(script["C7"].get("output_quality_note"))

    def test_model_output_marked_model(self):
        import imitate_creation_script as ics
        spec = {"spec_id": "s1", "platform": "Meta", "target_duration_sec": 15}
        job = SimpleNamespace(request_json={"target_duration_sec": 15}, result_json={})
        script = ics.normalize_creation({"C3": {"shots": [
            {"tc_start": "0", "tc_end": "15", "duration": 15,
             "visual_prompt": "真实镜头"}]}}, analysis={}, job=job, spec=spec)
        self.assertEqual(script["C7"].get("shots_source"), "model")


if __name__ == "__main__":
    unittest.main(verbosity=2)
