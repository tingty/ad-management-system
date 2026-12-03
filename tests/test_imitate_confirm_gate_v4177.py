# -*- coding: utf-8 -*-
"""V4.177 · 模仿创作视频：确认生成闸门修复专项。

两个线上实测根因：
1. 分析脚本 A4 / 创作脚本 C3 稳定输出 4 段时码 HH:MM:SS:CC（末段百分秒，
   实测 00:00:02:29 + duration 2.29 完全吻合），但 V4.173 的 parse_timecode
   只支持最多 3 段 → 确认闸门 TIMELINE_UNPARSABLE:1..6 全量误拦。
2. 4 段时码兼容后，validate_timeline 应能对真实脚本给出一致时长且不误报。

红线：闸门仍必须拒绝真正的违规（逐镜复制@low / 非法时码 / 非正时长），
不因兼容新格式而放行不合格脚本。
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class TestFourPartTimecode(unittest.TestCase):
    def test_smpte_hundredths_parsed(self):
        from imitate_creative_brief import parse_timecode
        # 线上真实脚本样本：末段是百分秒，与 duration 字段完全一致。
        self.assertAlmostEqual(parse_timecode("00:00:02:29"), 2.29, places=6)
        self.assertAlmostEqual(parse_timecode("00:00:05:67"), 5.67, places=6)
        self.assertAlmostEqual(parse_timecode("00:00:34:90"), 34.90, places=6)
        self.assertAlmostEqual(parse_timecode("00:01:02:50"), 62.50, places=6)
        self.assertAlmostEqual(parse_timecode("01:00:00:00"), 3600.0, places=6)

    def test_backward_compatible_formats(self):
        from imitate_creative_brief import parse_timecode
        self.assertEqual(parse_timecode(2.5), 2.5)
        self.assertEqual(parse_timecode("2.5"), 2.5)
        self.assertEqual(parse_timecode("00:02.5"), 2.5)
        self.assertEqual(parse_timecode("01:02.500"), 62.5)
        self.assertEqual(parse_timecode("00:01:02.500"), 62.5)

    def test_invalid_four_part_rejected(self):
        from imitate_creative_brief import parse_timecode
        # 末段必须 0<=x<100；越界、非法字符、5 段仍拒绝。
        for bad in ("00:00:02:100", "00:00:02:-1", "00:00:02:ab",
                    "00:00:02:29:1", "00:00:02.0.1"):
            with self.assertRaises((ValueError, TypeError)):
                parse_timecode(bad)

    def test_real_script_timeline_passes(self):
        """线上真实 C3 时码序列全量可解析，时长一致、无 TIMELINE_UNPARSABLE。"""
        from imitate_creative_brief import validate_timeline
        script = {"C1": {"target_duration_sec": 35}, "C3": {"shots": [
            {"tc_start": "00:00:00:00", "tc_end": "00:00:02:29", "duration": 2.29},
            {"tc_start": "00:00:02:29", "tc_end": "00:00:05:67", "duration": 3.38},
            {"tc_start": "00:00:05:67", "tc_end": "00:00:09:77", "duration": 4.10},
            {"tc_start": "00:00:09:77", "tc_end": "00:00:13:50", "duration": 3.73},
            {"tc_start": "00:00:13:50", "tc_end": "00:00:15:07", "duration": 1.57},
            {"tc_start": "00:00:15:07", "tc_end": "00:00:34:90", "duration": 19.83},
        ]}}
        issues = validate_timeline(script, 35)
        self.assertNotIn("TIMELINE_UNPARSABLE", issues)
        self.assertFalse([x for x in issues if str(x).startswith("TIMELINE_UNPARSABLE:")], issues)


class TestGateStillStrict(unittest.TestCase):
    def test_low_fidelity_copying_still_blocked(self):
        """兼容时码不得放行 low 档位逐镜复制——产品红线仍在。"""
        from imitate_creative_brief import validate_migration
        script = {"C2": {"fidelity": "low", "fidelity_rules": {
            "shot_policy": "mechanism_only", "structure_role": "叙事骨架"}},
            "C3": {"shots": [
                {"structure_role": "逐镜保留", "keep": True},
                {"structure_role": "逐镜保留", "keep": True},
            ]}}
        issues = validate_migration(script, "low")
        self.assertIn("FIDELITY_LOW_STILL_COPYING_SHOTS", issues)

    def test_negative_timecode_still_blocked(self):
        from imitate_creative_brief import validate_timeline
        script = {"C1": {"target_duration_sec": 10}, "C3": {"shots": [
            {"tc_start": "0", "tc_end": "00:00:05:00", "duration": 5},
            {"tc_start": "00:00:05:00", "tc_end": "-1", "duration": 5},
        ]}}
        issues = validate_timeline(script, 10)
        self.assertTrue(any(str(x).startswith(("TIMELINE_UNPARSABLE", "TIMELINE_NONPOSITIVE"))
                            for x in issues), issues)


class TestSourceContract(unittest.TestCase):
    def test_parser_declares_four_part(self):
        text = _read("backend/imitate_creative_brief.py")
        self.assertIn("HH:MM:SS:FF", text)
        self.assertIn("hundredths / 100.0", text)

    def test_release_changelog_has_v4177(self):
        self.assertIn("## V4.177", _read("CHANGELOG.md"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
