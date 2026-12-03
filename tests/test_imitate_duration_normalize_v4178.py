# -*- coding: utf-8 -*-
"""V4.178 · 模仿创作视频：目标时长自动归一化专项。

线上实测根因：
- 已确认脚本 imv_700c858e... 的 C1.target_duration_sec=15，但 C3 六镜照抄原片
  时码合计 34.9s（第 6 镜独占 19.83s），出片闸门报「逐镜合计与目标不一致」。
- 前端没有时码编辑入口，报错文案「请修改脚本后重新确认」用户无法执行。
- 确认闸门故意跳过合计校验（strict_total=False），render 才校验，导致
  「确认通过 → 继续出片被拒」的流程断裂。

修复：共享纯函数 normalize_timeline_to_target 按比例重排时间轴，接入生成/确认/出片
三个环节；确认闸门改为严格口径，与出片一致。只改时间分配，不改画面、文案、结构角色、
合规结论，绝不绕过任何红线。
"""
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _online_script(target=15):
    """线上真实脚本形态：6 镜 4 段时码，逐镜合计 34.9s。"""
    data = [
        ("00:00:00:00", "00:00:02:29", 2.29),
        ("00:00:02:29", "00:00:05:67", 3.38),
        ("00:00:05:67", "00:00:09:77", 4.10),
        ("00:00:09:77", "00:00:13:50", 3.73),
        ("00:00:13:50", "00:00:15:07", 1.57),
        ("00:00:15:07", "00:00:34:90", 19.83),
    ]
    return {
        "C1": {"target_duration_sec": target, "platform": "Meta",
               "target_aspect": "9:16", "ad_product": "Reels"},
        "C2": {"fidelity": "high", "hook": "开场钩子", "cta": "立即下载",
               "shots": [{"index": i, "duration": d, "structure_role": "逐镜保留"}
                         for i, (_, _, d) in enumerate(data, 1)]},
        "C3": {"shots": [
            {"index": i, "tc_start": a, "tc_end": b, "duration": d, "keep": True,
             "visual_prompt": "镜头%d画面" % i, "camera": "推镜",
             "structure_role": "逐镜保留", "transition": "硬切"}
            for i, (a, b, d) in enumerate(data, 1)
        ]},
        "C5": {"items": []}, "C6": {"voiceover_text": ""},
        "C7": {"blocking_issues": []},
        "C8": {"estimated_cost": {"amount": 12.0, "currency": "USD"}},
    }


class TestNormalizePure(unittest.TestCase):
    def test_online_34_9_to_15(self):
        from imitate_creative_brief import normalize_timeline_to_target, parse_timecode
        script = _online_script()
        out, changed = normalize_timeline_to_target(script, 15)
        self.assertTrue(changed)
        shots = out["C3"]["shots"]
        total = round(sum(parse_timecode(s["duration"]) for s in shots), 2)
        self.assertEqual(15.0, total)
        self.assertTrue(all(parse_timecode(s["duration"]) > 0 for s in shots))
        # 连续无重叠/空隙，末镜终点精确等于目标
        self.assertEqual(0.0, parse_timecode(shots[0]["tc_start"]))
        for prev, cur in zip(shots, shots[1:]):
            self.assertAlmostEqual(parse_timecode(prev["tc_end"]),
                                   parse_timecode(cur["tc_start"]), places=2)
        self.assertAlmostEqual(15.0, parse_timecode(shots[-1]["tc_end"]), places=2)
        # C2 摘要同步，避免成本/展示读旧时长
        self.assertEqual([s["duration"] for s in shots],
                         [s["duration"] for s in out["C2"]["shots"]])
        # 创意内容原样保留
        self.assertEqual([s["visual_prompt"] for s in script["C3"]["shots"]],
                         [s["visual_prompt"] for s in shots])
        self.assertEqual([s["structure_role"] for s in script["C3"]["shots"]],
                         [s["structure_role"] for s in shots])
        self.assertEqual(script["C7"], out["C7"])
        # 入参未被修改
        self.assertEqual(19.83, script["C3"]["shots"][5]["duration"])

    def test_format_timecode_roundtrip(self):
        from imitate_creative_brief import format_timecode, parse_timecode
        for sec in (0, 0.98, 2.29, 15.0, 62.5, 3599.99):
            self.assertAlmostEqual(sec, parse_timecode(format_timecode(sec)), places=2)
        self.assertTrue(format_timecode(15).startswith("00:00:15:"))

    def test_noop_when_aligned_or_invalid(self):
        from imitate_creative_brief import normalize_timeline_to_target
        script = _online_script()
        aligned = _online_script(34.9)
        out, changed = normalize_timeline_to_target(aligned, 34.9)
        self.assertFalse(changed)
        self.assertIs(out, aligned)
        for bad in (0, -5, None, "abc"):
            out, changed = normalize_timeline_to_target(script, bad)
            self.assertFalse(changed)
            self.assertIs(out, script)

    def test_invalid_timecode_never_silently_fixed(self):
        from imitate_creative_brief import normalize_timeline_to_target
        script = _online_script()
        script["C3"]["shots"][1]["tc_start"] = "not-a-timecode"
        # 清空 duration 强制走时码解析，确保非法段不会被"有 duration 就跳过"绕过
        script["C3"]["shots"][1]["duration"] = ""
        out, changed = normalize_timeline_to_target(script, 15)
        self.assertFalse(changed)
        self.assertIs(out, script)

    def test_keep_false_shots_ignored(self):
        from imitate_creative_brief import normalize_timeline_to_target, parse_timecode
        script = _online_script()
        script["C3"]["shots"][5]["keep"] = False
        out, changed = normalize_timeline_to_target(script, 10)
        self.assertTrue(changed)
        live = [s for s in out["C3"]["shots"] if s.get("keep") is not False]
        self.assertEqual(10.0, round(sum(parse_timecode(s["duration"]) for s in live), 2))
        self.assertEqual(19.83, out["C3"]["shots"][5]["duration"])


class TestGateAlignment(unittest.TestCase):
    def test_normalized_script_passes_strict_confirm_gate(self):
        from imitate_creative_brief import normalize_timeline_to_target
        from imitate_creation_script import validate_for_confirm
        out, changed = normalize_timeline_to_target(_online_script(), 15)
        self.assertTrue(changed)
        issues = validate_for_confirm(out, target_duration_sec=15)
        self.assertEqual([], issues)

    def test_un_normalized_script_is_rejected_by_confirm_gate(self):
        """确认闸门现必须与出片同口径：合计不一致不能放行。"""
        from imitate_creation_script import validate_for_confirm
        issues = validate_for_confirm(_online_script(), target_duration_sec=15)
        self.assertIn("TIMELINE_TOTAL_MISMATCH", issues)

    def test_source_uses_strict_total_and_wires_all_three_stages(self):
        creation = _read("backend/imitate_creation_script.py")
        render = _read("backend/imitate_render.py")
        self.assertIn("strict_total=True", creation)
        # V4.181：确认入口的时长归一化改由 script doctor 统一前移执行，
        # doctor 内部仍调用 normalize_timeline_to_target，口径不变、覆盖面更大。
        doctor = _read("backend/imitate_script_doctor.py")
        self.assertIn("preflight_script(script, analysis=_analysis", creation)
        self.assertIn("normalize_timeline_to_target(script, duration)", render)
        self.assertIn("normalize_timeline_to_target(\n        out,", creation)
        self.assertIn("normalized, changed = normalize_timeline_to_target(out, target)", doctor)


class TestRenderBridge(unittest.TestCase):
    def test_existing_confirmed_script_no_longer_blocked(self):
        """存量已确认 34.9s 脚本直接点「继续出片」不应再被时长闸门拦下。"""
        import imitate_render as ir
        import imitate_creative_brief as icb
        job = SimpleNamespace(
            job_id="imv_700c858e3f5a483e8e53", owner_id=1,
            result_json={"analysis_script_id": "a1", "creation_script_id": "c1"},
            request_json={"target_platform": "Meta", "target_aspect_ratio": "9:16",
                          "target_duration_sec": 15},
        )
        row = SimpleNamespace(
            creation_json={"status": "confirmed", "script_json": _online_script(),
                           "meta_json": {"status": "confirmed", "idempotency_key": "k1"}},
            script_json={"A1": {}},
        )
        db = mock.Mock()
        with mock.patch.object(ir.ics, "_resolve_creation_source", return_value=(row, False)), \
             mock.patch.object(ir.ics, "_analysis_row", return_value=row), \
             mock.patch.object(ir, "repair_video_text",
                               side_effect=lambda p, a, o, l: (p, {"status": "ok", "text_policy": "none"}, 0)), \
             mock.patch.object(ir, "audit_video_plan", return_value={"status": "ok"}):
            out = ir.build_render_snapshot(db, job)
        self.assertEqual("ok", out["status"], out.get("reason"))
        self.assertNotIn("不一致", str(out.get("reason") or ""))
        plan = out["plan"]
        self.assertEqual(15, plan["duration_sec"])
        self.assertEqual(6, len(plan["shots"]))
        self.assertEqual("00:00:00:00", plan["shots"][0]["t"])
        # 归一化后的末镜起点已前移到 15 秒内，而不是原片的 15.07s 之后
        self.assertLess(icb.parse_timecode(plan["shots"][-1]["t"]), 15)


class TestReleaseContract(unittest.TestCase):
    def test_changelog_has_v4178(self):
        self.assertIn("## V4.178", _read("CHANGELOG.md"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
