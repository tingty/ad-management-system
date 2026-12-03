# -*- coding: utf-8 -*-
"""V4.176 · 归因修复 + 模型预检 + 任务列表加载态专项。

覆盖：
- 归因：finalize_invocation 对不可解析响应写 error_type=invalid_response；
  landing_failure 从 source 兜底归类、未知错误附异常类型；
- 预检：四类用途（text/vision/copy/video）就绪快照真实计算，
  vision 与 text 同源标注、video 过模态校验、不阻断建任务；
- 加载态：方案 A 静默刷新 + 新任务自动选中 + 失败保留旧列表。
"""
import os
import sys
import unittest
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import _bootstrap  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from models import Base, ModelConfig  # noqa: E402
from providers import finalize_invocation  # noqa: E402
from services import landing_failure  # noqa: E402


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class TestAttributionV4176(unittest.TestCase):
    def test_01_finalize_marks_invalid_response(self):
        info = {"provider": "千问大模型", "model": "qwen-plus", "role": "analysis",
                "config_id": 1, "request_id": "abc123", "error_type": "",
                "fallback": False, "source": "llm"}
        out = finalize_invocation(info, SimpleNamespace(
            used_fallback=False, retries=0, exception_type=""), parsed_ok=False)
        self.assertEqual("invalid_response", out["source"])
        self.assertEqual("invalid_response", out["error_type"])

    def test_02_finalize_keeps_parseable_as_llm(self):
        info = {"provider": "x", "error_type": "", "source": "llm"}
        out = finalize_invocation(info, SimpleNamespace(
            used_fallback=False, retries=0, exception_type=""), parsed_ok=True)
        self.assertEqual("llm", out["source"])
        self.assertEqual("", out["error_type"])

    def test_03_finalize_fallback_keeps_error_type(self):
        info = {"provider": "x", "error_type": "", "source": "llm"}
        out = finalize_invocation(info, SimpleNamespace(
            used_fallback=True, error_type="auth", retries=1,
            exception_type="HTTPError"), parsed_ok=False)
        self.assertEqual("mock", out["source"])
        self.assertEqual("auth", out["error_type"])

    def test_04_landing_failure_falls_back_from_source(self):
        out = {"source": "invalid_response", "gate_status": "ok",
               "model_info": {"provider": "x", "config_id": 7,
                              "request_id": "req", "error_type": ""}}
        f = landing_failure(out)
        self.assertEqual("invalid_response", f["error_type"])
        self.assertIn("JSON", f["reason"])
        self.assertEqual(7, f["config_id"])
        self.assertEqual("req", f["request_id"])

    def test_05_landing_failure_unknown_has_exception_type(self):
        out = {"source": "local", "gate_status": "ok",
               "model_info": {"provider": "x", "error_type": "",
                              "exception_type": "ValueError"}}
        f = landing_failure(out)
        self.assertEqual("upstream", f["error_type"])
        self.assertIn("ValueError", f["reason"])


class TestReadinessV4176(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import imitate_model_readiness as imr
        cls.imr = imr
        cls.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(cls.engine)
        cls.Session = sessionmaker(bind=cls.engine)

    def setUp(self):
        self.db = self.Session()
        self.db.query(ModelConfig).delete()
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def _cfg(self, **kw):
        c = ModelConfig(
            name=kw.get("name", "cfg"), provider=kw.get("provider", "千问"),
            model=kw.get("model", "qwen-plus"), api_key=kw.get("api_key", "k"),
            base_url=kw.get("base_url", "https://x"),
            usages=kw.get("usages", "analysis"), is_active=kw.get("is_active", True),
            last_test_ok=kw.get("last_test_ok", True))
        self.db.add(c)
        self.db.commit()
        return c

    def test_06_all_missing_when_empty(self):
        out = self.imr.model_readiness(self.db)
        self.assertEqual(4, len(out["items"]))
        self.assertFalse(out["ready"])
        self.assertEqual(3, len(out["required_missing"]))  # vision/copy/video 必选
        self.assertEqual("text", out["items"][0]["usage"])
        self.assertFalse(out["items"][0]["required"])
        self.assertTrue(all(i["required"] for i in out["items"][1:]))

    def test_07_text_and_vision_share_same_config(self):
        c = self._cfg()
        out = self.imr.model_readiness(self.db)
        text, vision = out["items"][0], out["items"][1]
        self.assertEqual(c.id, text["config_id"])
        self.assertEqual(text["config_id"], vision["config_id"])
        # V4.183：note 改为强调「图片输入能力」，并把视觉能力纳入 vision 的 ready 判定。
        self.assertIn("图片输入能力", vision["note"])
        self.assertTrue(text["ready"])
        self.assertTrue(vision["ready"], "qwen-plus 是视觉模型，应判就绪")

    def test_08_failed_test_marks_not_ready(self):
        self._cfg(last_test_ok=False, last_test_error="Invalid API-key")
        out = self.imr.model_readiness(self.db)
        text = out["items"][0]
        self.assertFalse(text["ready"])
        self.assertIn("连通测试", text["reason"])

    def test_09_video_needs_video_capability(self):
        self._cfg(usages="video", model="qwen-plus", provider="千问")
        out = self.imr.model_readiness(self.db)
        video = out["items"][3]
        self.assertFalse(video["ready"])
        self.assertIn("视频模型", video["reason"])

    def test_10_video_ready_with_capable_model(self):
        self._cfg(usages="video", model="kling-v1", provider="keling")
        out = self.imr.model_readiness(self.db)
        video = out["items"][3]
        self.assertTrue(video["ready"])

    def test_11_copy_reuses_analysis_when_absent(self):
        self._cfg(usages="analysis")
        out = self.imr.model_readiness(self.db)
        copy = out["items"][2]
        self.assertTrue(copy["ready"])
        self.assertIn("复用", copy["note"])

    def test_12_readonly_no_model_call(self):
        src = _read("backend/imitate_model_readiness.py")
        self.assertNotIn("await", src)
        self.assertIn("只读", src)


class TestLoadingStateV4176(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = _read("frontend/src/pages/ImitateVideo.tsx")
        cls.api = _read("frontend/src/api.ts")
        cls.router = _read("backend/routers.py")

    def test_13_split_loading_and_refreshing(self):
        self.assertIn("const [refreshing, setRefreshing]", self.page)
        self.assertIn("const background = silent || hasTasks", self.page)
        self.assertIn("if (background) setRefreshing(true)", self.page)

    def test_14_task_list_not_hidden_on_refresh(self):
        # 任务卡片不再被 !loading / !refreshing 隐藏
        self.assertIn("{items.length > 0 && (\n          <div className=\"ui-task-list\">", self.page)
        self.assertNotIn("{!loading && items.length > 0 && (", self.page)
        self.assertIn("disabled={loading || refreshing}", self.page)

    def test_15_failure_keeps_list(self):
        self.assertIn("已保留上次结果", self.page)

    def test_16_select_new_task_after_create(self):
        self.assertIn("selectTask(r.job_id)", self.page)
        self.assertIn("await load(false, true)", self.page)

    def test_17_poll_uses_silent_refresh(self):
        self.assertIn("void load(true, true)", self.page)

    def test_18_readiness_endpoint_and_ui(self):
        self.assertIn('@router.get("/imitate-video/model-readiness")', self.router)
        self.assertIn("modelReadiness: () => req<ImitateModelReadiness>", self.api)
        self.assertIn("refreshReadiness()", self.page)
        self.assertIn("required_missing.length", self.page)


if __name__ == "__main__":
    unittest.main(verbosity=2)
