# -*- coding: utf-8 -*-
"""V4.157 · 模仿创作视频：需求1 单选/链接截取 + 需求2 五阶段工作流 + 确认后真实出片桥接。

覆盖：
- 参考来源单选（默认视频链接）、URL 自动截取清洗（前后文字/引号/中文标点/保留 query）；
- 五阶段工作流：服务端 stage/status 唯一推导 workflow_step，前端进度条与折叠面板；
- 出片桥接：只认已确认脚本、复用防线函数、构造与手动出片同构的 prompt/meta；
- 费用红线：confirm 端点不含付费字段，未确认不桥接，render 端点才置 submitting；
- 幂等键复用、成片信息随任务视图下发、列表带脚本文本避免 N+1。

全程替身，无真实付费调用。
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


class TestUiContractV4157(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = _read("frontend/src/pages/ImitateVideo.tsx")
        cls.api = _read("frontend/src/api.ts")
        cls.ui = _read("frontend/src/ui.tsx")
        cls.css = _read("frontend/src/styles.css")

    def test_01_radio_source_default_url(self):
        self.assertIn("UiRadioRow", self.page)
        self.assertIn("name=\"iv-source\"", self.page)
        self.assertIn("{ value: 'url', label: '视频链接' }", self.page)
        self.assertIn("{ value: 'upload', label: '本地上传' }", self.page)
        self.assertIn("useState<Tab>('url')", self.page)
        self.assertIn("export function UiRadioRow", self.ui)

    def test_02_url_auto_extract(self):
        self.assertIn("export function extractVideoUrl", self.api)
        self.assertIn("onUrlChange", self.page)
        self.assertIn("extractVideoUrl(raw)", self.page)
        self.assertIn("https?:\\/\\/", self.api)
        # 非法输入保留原文供用户检查
        self.assertIn("setUrl(cleaned || raw)", self.page)

    def test_03_workflow_five_steps(self):
        self.assertIn("const WORKFLOW_STEPS = ['原视频分析', '结果输出', '新视频脚本', '新视频创作', '创作完成']", self.page)
        for cls in (".ui-workflow", ".ui-workflow-step", ".ui-workflow-dot"):
            self.assertIn(cls, self.css)
        # 五段折叠面板：原片 / 结果输出 / 脚本 / 创作 / 完成
        for label in ("① 原视频分析", "② 结果输出", "③ 新视频脚本", "④ 新视频创作", "⑤ 新视频创作完成"):
            self.assertIn(label, self.page)

    def test_04_polling_covers_render_stages(self):
        for stage in ("submitting", "provider_pending", "downloading", "validating"):
            self.assertIn("'%s'" % stage, self.page)

    def test_05_one_click_confirm_and_render(self):
        self.assertIn("confirmAndRender", self.page)
        self.assertIn("imitateVideoApi.render", self.page)
        self.assertIn("将产生费用", self.page)


class TestWorkflowDerivation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import imitate_video
        cls.iv = imitate_video

    def test_stage_to_step(self):
        cases = [
            ("source_acquiring", {}, 1),
            ("analysis_pending", {}, 1),
            ("analysis_ready", {"analysis_script_id": "a1"}, 2),
            ("creation_pending", {}, 3),
            ("awaiting_confirm", {"creation_script_id": "c1"}, 3),
            ("creation_confirmed", {"creation_script_id": "c1"}, 3),
            ("submitting", {}, 4),
            ("provider_pending", {}, 4),
            ("downloading", {}, 4),
            ("validating", {}, 4),
            ("completed", {"assets": [{"url": "/files/x.mp4"}]}, 5),
        ]
        for stage, res, expected in cases:
            with self.subTest(stage=stage):
                step, label = self.iv._workflow_step(stage, res)
                self.assertEqual(expected, step)
                self.assertEqual(self.iv._WORKFLOW_STEPS[expected - 1], label)

    def test_task_view_exposes_workflow_and_video(self):
        job = SimpleNamespace(
            job_id="imv_1", request_json={"name": "x", "aspect_ratio": "9:16"},
            result_json={"assets": [{"asset_id": "asset_1", "url": "/files/x.mp4"}],
                         "duration_sec": 15, "duration_source": "mvhd",
                         "delivery_status": "compliant", "render_status": "done"},
            status="succeeded", stage="completed", error_message="", error_code="",
            error_action="", created_at=None,
        )
        view = self.iv._task_view(job)
        self.assertEqual(5, view["workflow_step"])
        self.assertEqual("创作完成", view["workflow_label"])
        self.assertEqual("/files/x.mp4", view["final_video_url"])
        self.assertEqual(["asset_1"], view["asset_ids"])
        self.assertEqual("done", view["render_status"])
        self.assertEqual(15, view["final_video_spec"]["duration_sec"])


class TestRenderBridge(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import imitate_render
        cls.mod = imitate_render

    def _confirmed_job(self, *, confirmed=True):
        res = {
            "analysis_script_id": "a1",
            "creation_script_id": "c1",
        }
        return SimpleNamespace(
            job_id="imv_1", owner_id=1,
            result_json=res,
            # V4.166/F11：出片必须读取建单冻结的目标制作时长，不再用 duration_max 兜底。
            request_json={"target_platform": "Meta", "target_aspect_ratio": "9:16",
                          "target_duration_sec": 3},
        )

    def test_unconfirmed_script_blocked(self):
        import imitate_render as ir
        job = self._confirmed_job(confirmed=False)
        row = SimpleNamespace(
            creation_json={"status": "ready", "script_json": {}, "meta_json": {}},
            script_json={},
        )
        db = mock.Mock()
        with mock.patch.object(ir.ics, "_resolve_creation_source", return_value=(row, False)), \
             mock.patch.object(ir.ics, "_analysis_row", return_value=row):
            out = ir.build_render_snapshot(db, job)
        self.assertEqual("blocked", out["status"])
        self.assertIn("确认", out["reason"])

    def test_no_shots_blocked(self):
        import imitate_render as ir
        job = self._confirmed_job()
        row = SimpleNamespace(
            creation_json={
                "status": "confirmed",
                "script_json": {"C7": {}, "C3": {"shots": []}},
                "meta_json": {"status": "confirmed", "idempotency_key": "k1"},
            },
            script_json={},
        )
        db = mock.Mock()
        with mock.patch.object(ir.ics, "_resolve_creation_source", return_value=(row, False)), \
             mock.patch.object(ir.ics, "_analysis_row", return_value=row):
            out = ir.build_render_snapshot(db, job)
        self.assertEqual("blocked", out["status"])
        self.assertIn("镜头", out["reason"])

    def test_ok_snapshot_reuses_defenses(self):
        import imitate_render as ir
        job = self._confirmed_job()
        script = {
            "C1": {"platform": "Meta", "target_aspect": "9:16", "ad_product": "Reels",
                   "duration_max": 15},
            "C2": {"hook": "开场钩子", "cta": "立即下载"},
            "C3": {"shots": [
                {"index": 1, "tc_start": 0, "tc_end": 3, "duration": 3,
                 "visual_prompt": "人物拿起手机",
                 "camera": "推镜", "transition": "硬切", "keep": True},
            ]},
            "C5": {"items": []}, "C6": {"voiceover_text": ""},
            "C7": {"blocking_issues": []},
        }
        row = SimpleNamespace(
            creation_json={
                "status": "confirmed",
                "script_json": script,
                "meta_json": {"status": "confirmed", "idempotency_key": "k1"},
            },
            script_json={"A1": {"product": "TestApp"}},
        )
        db = mock.Mock()
        with mock.patch.object(ir.ics, "_resolve_creation_source", return_value=(row, False)), \
             mock.patch.object(ir.ics, "_analysis_row", return_value=row), \
             mock.patch.object(ir, "repair_video_text",
                               side_effect=lambda p, a, o, l: (p, {"status": "ok", "text_policy": "none"}, 0)), \
             mock.patch.object(ir, "audit_video_plan", return_value={"status": "ok"}):
            out = ir.build_render_snapshot(db, job)
        self.assertEqual("ok", out["status"])
        self.assertEqual("k1", out["idempotency_key"])
        self.assertIn("分镜：", out["prompt"])
        # 品牌词典来自已确认来源（本例 A1.product 未在确认品牌键内，has_brand=False 属正常保守口径）
        self.assertIn("brand_lexicon", out["meta"])
        self.assertIsInstance(out["meta"]["brand_lexicon"], dict)
        self.assertIn("entries", out["meta"]["brand_lexicon"])
        self.assertTrue(out["meta"]["text_overlay"] is not None)
        self.assertTrue(out["meta"]["spec_ref"] is not None)
        self.assertIn("imitate_script_id", out["meta"])
        self.assertIn("imitate_idempotency_key", out["meta"])


class TestEndpointAndFeeSafety(unittest.TestCase):
    def test_confirm_has_no_paid_fields(self):
        src = _read("backend/routers.py")
        start = src.index('@router.post("/imitate-video/jobs/{job_id}/confirm")')
        block = src[start:start + 2800]
        self.assertIn("job.provider_config_id = job.provider_task_id = None", block)
        self.assertIn("job.next_poll_at = None", block)
        self.assertNotIn("submit_job", block)

    def test_render_endpoint_gates(self):
        src = _read("backend/routers.py")
        self.assertIn('@router.post("/imitate-video/jobs/{job_id}/render")', src)
        start = src.index('@router.post("/imitate-video/jobs/{job_id}/render")')
        # V4.182：render 端点新增自动修复块，放宽窗口以覆盖原子占用断言。
        block = src[start:start + 6000]
        self.assertIn("imitate_render.build_render_snapshot", block)
        self.assertIn('"blocked": "model_not_ready"', block)
        self.assertIn('"blocked": "render_blocked"', block)
        # V4.175/R18：状态推进改由条件 UPDATE 原子占用，不再先查后写。
        self.assertIn("claim_render_submission", block)
        self.assertIn("now=ct_now()", block)
        bridge = _read("backend/imitate_render.py")
        self.assertIn('"stage": "submitting"', bridge)

    def test_bridge_module_no_llm_no_submit(self):
        src = _read("backend/imitate_render.py")
        for banned in ("submit_job", "get_video(", "get_llm_with_info", "MockLLM"):
            self.assertNotIn(banned, src)

    def test_list_tasks_includes_scripts(self):
        src = _read("backend/imitate_video.py")
        self.assertIn("analysis_script_json", src)
        self.assertIn("creation_script_json", src)
        self.assertIn("workflow_step", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
