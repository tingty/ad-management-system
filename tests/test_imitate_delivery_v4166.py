# -*- coding: utf-8 -*-
"""V4.166 · 模仿创作视频统一编译与交付体验专项（F08–F12）。

覆盖：
- F08 阶段③直达持久化编辑器，分析草稿明确不作为出片依据；
- F09 单流程区 + 按 job_id 记忆的轻量任务选择器；
- F10 成片鉴权下载端点与前端入口；
- F11 目标时长冻结、逐镜时间轴校验、C4 风格与语言进入提示词；
- F12 出片文案如实说明整片生成。
"""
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


def _job(target_duration_sec=3):
    return SimpleNamespace(
        job_id="imv_1", owner_id=1,
        result_json={"analysis_script_id": "a1", "creation_script_id": "c1"},
        request_json={"target_platform": "Meta", "target_aspect_ratio": "9:16",
                      "target_duration_sec": target_duration_sec,
                      "language": "zh"},
    )


def _row(shots, *, style=None):
    script = {
        "C1": {"platform": "Meta", "target_aspect": "9:16", "ad_product": "Reels",
               "duration_max": 15},
        "C2": {"hook": "钩子", "cta": "立即下载"},
        "C3": {"shots": shots},
        "C4": style or {},
        "C5": {"items": []}, "C6": {"voiceover_text": ""},
        "C7": {"blocking_issues": []},
    }
    return SimpleNamespace(
        creation_json={"status": "confirmed", "script_json": script,
                       "meta_json": {"status": "confirmed", "idempotency_key": "k1"}},
        script_json={"A1": {"product": "TestApp"}},
    )


class TestDeliveryContractV4166(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = _read("frontend/src/pages/ImitateVideo.tsx")
        cls.api = _read("frontend/src/api.ts")
        cls.router = _read("backend/routers.py")
        cls.bridge = _read("backend/imitate_render.py")

    def test_01_creation_editor_entry(self):
        self.assertIn("编辑并保存脚本", self.page)
        self.assertIn("onClick={() => void openCreation(t)}", self.page)
        self.assertIn("分析草稿仅在本页供核对，不作为出片依据", self.page)

    def test_02_save_disables_confirm(self):
        # V4.174/R10：保存中同样锁住确认，且保存按钮自身也禁用，避免旧 revision 覆盖新版本。
        self.assertIn("disabled={!feeAck || !!confirmingId || creationEditing || savingCreation}", self.page)
        self.assertIn("disabled={savingCreation}", self.page)

    def test_03_single_flow_task_selector(self):
        self.assertIn("visibleTask ? [visibleTask].map(t => (", self.page)
        self.assertIn("localStorage.getItem('imv_selected_job')", self.page)
        self.assertIn("localStorage.setItem('imv_selected_job', jobId)", self.page)
        self.assertIn('<option value="">最新任务</option>', self.page)

    def test_04_download_endpoint(self):
        self.assertIn('@router.get("/imitate-video/jobs/{job_id}/download")', self.router)
        self.assertIn('"该任务尚无成片资产"', self.router)
        self.assertIn("os.path.basename(str(assets[0].get(\"url\") or \"\").split(\"?\")[0])",
                      self.router)

    def test_05_download_button(self):
        self.assertIn("下载成片", self.page)
        self.assertIn("downloadFile", self.page)
        # V4.175/R15：点击走带状态机的 downloadVideo，失败可重试。
        self.assertIn("downloadVideo(t)", self.page)
        self.assertIn("/download`)", self.page)

    def test_06_target_duration_not_max(self):
        self.assertNotIn('c1.get("duration_max") or req.get("target_duration") or 15', self.bridge)
        self.assertIn('req.get("target_duration_sec")', self.bridge)
        self.assertIn("脚本未冻结目标制作时长，不能让模型自行填充", self.bridge)

    def test_07_timeline_checks(self):
        for token in ("逐镜合计", "时间轴重叠", "之间存在空隙", "时间轴倒挂"):
            self.assertIn(token, self.bridge)

    def test_08_style_and_language_compiled(self):
        for token in ('c4 = script.get("C4") or {}', "风格约束：", "语言要求：",
                      '"style_constraints": style_bits', '"language": language'):
            self.assertIn(token, self.bridge)

    def test_09_honest_copy_and_capability(self):
        self.assertNotIn("逐镜生成，无需人工操作", self.page)
        self.assertIn("整片生成", self.page)
        self.assertIn("未实现逐镜拼接", self.bridge)


class TestRenderCompilationV4166(unittest.TestCase):
    def _snapshot(self, job, row):
        import imitate_render as ir
        db = mock.Mock()
        with mock.patch.object(ir.ics, "_resolve_creation_source", return_value=(row, False)), \
             mock.patch.object(ir.ics, "_analysis_row", return_value=row), \
             mock.patch.object(ir, "repair_video_text",
                               side_effect=lambda p, a, o, l: (p, {"status": "ok", "text_policy": "none"}, 0)), \
             mock.patch.object(ir, "audit_video_plan", return_value={"status": "ok"}):
            return ir.build_render_snapshot(db, job)

    def test_10_target_duration_wins_over_max(self):
        shots = [{"index": 1, "tc_start": 0, "tc_end": 3, "duration": 3,
                  "visual_prompt": "镜头一", "keep": True}]
        out = self._snapshot(_job(3), _row(shots))
        self.assertEqual("ok", out["status"])
        self.assertEqual(3, out["duration"])
        self.assertIn("时长：3 秒", out["prompt"])

    def test_11_duration_mismatch_normalized(self):
        # V4.178：逐镜合计与目标不一致时按冻结目标重排时间轴，不再把已确认脚本拦在出片前。
        # 只改时间分配，画面提示词与镜头数不变；无有效目标时长仍由 test_12 保证拦截。
        shots = [{"index": 1, "tc_start": 0, "tc_end": 3, "duration": 3,
                  "visual_prompt": "三秒镜头", "keep": True}]
        out = self._snapshot(_job(30), _row(shots))
        self.assertEqual("ok", out["status"], out.get("reason"))
        self.assertEqual(30, out["plan"]["duration_sec"])
        self.assertEqual(1, len(out["plan"]["shots"]))
        self.assertEqual("三秒镜头", out["plan"]["shots"][0]["visual"])
        self.assertEqual(30, out["meta"]["target_duration_sec"])

    def test_12_missing_target_duration_blocked(self):
        job = _job()
        job.request_json.pop("target_duration_sec")
        out = self._snapshot(job, _row([{"index": 1, "duration": 3, "visual_prompt": "x", "keep": True}]))
        self.assertEqual("blocked", out["status"])
        self.assertIn("目标制作时长", out["reason"])

    def test_13_style_and_language_in_prompt(self):
        shots = [{"index": 1, "tc_start": 0, "tc_end": 3, "duration": 3,
                  "visual_prompt": "镜头一", "keep": True}]
        row = _row(shots, style={"visual_style": "纪实", "lighting": "自然光"})
        out = self._snapshot(_job(3), row)
        self.assertEqual("ok", out["status"])
        self.assertIn("语言要求：zh", out["prompt"])
        self.assertIn("风格约束：", out["prompt"])
        self.assertIn("纪实", out["prompt"])
        self.assertEqual("zh", out["meta"]["language"])
        self.assertEqual(3, out["meta"]["target_duration_sec"])
        self.assertEqual(1, len(out["meta"]["shot_timeline"]))
        self.assertIn("未实现逐镜拼接", out["meta"]["capability_notes"])

    def test_14_explicit_timeline_gap_blocked(self):
        shots = [
            {"index": 1, "tc_start": 0, "tc_end": 3, "duration": 3, "visual_prompt": "甲", "keep": True},
            {"index": 2, "tc_start": 5, "tc_end": 8, "duration": 3, "visual_prompt": "乙", "keep": True},
        ]
        out = self._snapshot(_job(6), _row(shots))
        self.assertEqual("blocked", out["status"])
        self.assertIn("空隙", out["reason"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
