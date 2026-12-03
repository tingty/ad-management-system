# -*- coding: utf-8 -*-
"""V4.164 · 模仿创作视频 P0 阻断修复专项（F01–F03）。

背景：文档《模仿创作视频综合诊断与AI修改实施说明》基线 V4.159 指出三处阻断：
F01 链接来源获取函数未绑定、F02 render 空 body 触发 422、F03 确认后 render 失败无恢复入口。

本测试锁定：
1. 链接来源在提交时串行获取，直接用返回值建任务，不依赖旧 state；
2. 前端 render 按后端 body: dict 契约发送空 JSON 对象；
3. creation_confirmed 保留「继续出片」，错误按真实闸门原因分类且刷新不清除；
4. 用最小 FastAPI 应用验证空 POST 422 / 带 {} 200 的真实请求形态差异。
"""
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class TestP0RecoveryV4164(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = _read("frontend/src/pages/ImitateVideo.tsx")
        cls.api = _read("frontend/src/api.ts")
        cls.router = _read("backend/routers.py")

    def test_01_acquire_url_returns_source(self):
        self.assertIn("const acquireUrl = async (): Promise<ImitateSource | null>", self.page)
        self.assertIn("return s", self.page)
        self.assertIn("return null", self.page)

    def test_02_create_job_is_serial(self):
        for token in ("let jobSource = source", "jobSource = await acquireUrl()",
                      "if (!jobSource) { submitFrozenRef.current = false; return }",
                      "file: jobSource.file_path || jobSource.file || ''",
                      "name: taskName.trim() || jobSource.name || ''"):
            self.assertIn(token, self.page)

    def test_03_submit_enabled_with_link(self):
        self.assertIn("(!source && !(tab === 'url' && !!url.trim()))", self.page)
        # V4.172/U05：主按钮统一「开始创作」（启动分析与策划，非立即付费渲染）。
        self.assertIn("开始创作", self.page)

    def test_04_render_sends_empty_json_body(self):
        self.assertIn("body: JSON.stringify({})", self.api)
        self.assertIn("/render", self.api)
        self.assertIn("async def api_imitate_render(job_id: str, body: dict", self.router)

    def test_05_render_only_retry(self):
        self.assertIn("const renderOnly = async (t: ImitateTask)", self.page)
        self.assertIn("onClick={() => void renderOnly(t)}", self.page)
        self.assertIn("onClick={() => void renderOnly(creationTask)}", self.page)

    def test_06_creation_confirmed_keeps_button(self):
        self.assertIn("t.stage === 'creation_confirmed'", self.page)
        self.assertIn("creationTask.stage === 'creation_confirmed'", self.page)
        self.assertIn("继续出片", self.page)

    def test_07_error_classification(self):
        for token in ("model_not_ready|模型未就绪", "render_blocked|合规闸门",
                      "不可出片|请先完成确认闸门", "renderErrorText(e, true)"):
            self.assertIn(token, self.page)

    def test_08_refresh_keeps_error(self):
        # V4.176/方案A：load 增 silent 第二参，但 preserveMsg 仍是首参，语义未变。
        self.assertIn("const load = useCallback(async (preserveMsg = false, silent = false)", self.page)
        self.assertIn("if (!preserveMsg) setMsg(null)", self.page)
        self.assertIn("await load(true)", self.page)

    def test_09_no_repeat_confirm_on_retry(self):
        # renderOnly 内不得调用 confirmCreation
        start = self.page.index("const renderOnly = async")
        end = self.page.index("const confirmAndRender = async", start)
        self.assertNotIn("confirmCreation", self.page[start:end])

    def test_10_fee_gate_unchanged(self):
        self.assertIn("将产生费用", self.page)
        self.assertIn("imitateVideoApi.confirmCreation(t.job_id, feeAck)", self.page)
        self.assertIn("awaiting_confirm", self.page)


class TestRenderBodyContract(unittest.TestCase):
    """隔离复现后端 body: dict 契约：前端真实请求形态必须带 {}。"""

    def test_11_empty_post_is_422(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        app = FastAPI()

        @app.post("/probe-render")
        async def probe(body: dict):
            return {"ok": True}

        with TestClient(app) as client:
            r = client.post("/probe-render")
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["detail"][0]["loc"][-1], "body")

    def test_12_json_empty_object_is_200(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        app = FastAPI()

        @app.post("/probe-render")
        async def probe(body: dict):
            return {"ok": True, "body": body}

        with TestClient(app) as client:
            r = client.post("/probe-render", json={})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["body"], {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
