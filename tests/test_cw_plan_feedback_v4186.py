"""V4.186：对话式策划「导演没识别微调」根因修复。

线上证据：analysis 模型上游失败（source=mock, error_type=upstream）后静默兜底，
导演回复硬编码「告诉我你想强调的卖点」，用户微调被完全忽略且伪装成已处理。

验证：
1. 规划提示词 JSON 示例合法（不再含中文括号注释导致模型照抄非法 JSON）；
2. 微调硬要求 + prompt_hint 显式进提示词；
3. 降级时如实标注 planning_degraded / 原因、禁出片，不再用假装正常的文案；
4. 降级时保留上一版方案，不重置成通用四镜；
5. 正常微调时 conversation 与 prompt_hint 确实进入模型 payload。
"""
import sys
import json
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import _bootstrap  # noqa: E402
from _bootstrap import BACKEND  # noqa: E402
sys.path.insert(0, str(BACKEND))

from fastapi.testclient import TestClient  # noqa: E402
import routers  # noqa: E402
from models import User  # noqa: E402
from database import SessionLocal  # noqa: E402
from migrations import ensure_schema  # noqa: E402
from auth import hash_password  # noqa: E402
from main import app  # noqa: E402

ADMIN_EMAIL = "cwplanfb4186@recomob.com"
ADMIN_USER = "cwplanfb4186"
ADMIN_PWD = "TestPwd123"

CAPTURED = {}


class FakeLLM:
    def __init__(self, resp, *, fallback=False, error_type="", source="llm"):
        self._resp = resp
        self.used_fallback = fallback
        self.error_type = error_type
        self.retries = 0
        self.exception_type = ""
        self._source = source

    async def chat(self, system, user, **kw):
        CAPTURED.clear()
        CAPTURED["system"] = system
        CAPTURED["user"] = user
        return self._resp


def _info(*, fallback=False, error_type="", source="llm"):
    return {
        "provider": "deepseek", "model": "deepseek-flash", "role": "analysis",
        "config_id": 13, "request_id": "test-req", "source": source,
        "fallback": fallback, "error_type": error_type, "retries": 0,
    }


def _good_plan_resp():
    return json.dumps({
        "reply": "已按你的要求加入前后对比与家人互动镜头。",
        "plan": {
            "mode": "text_to_video", "duration_sec": 15, "aspect": "9:16",
            "hook": "前后对比", "cta": "了解详情",
            "shots": [
                {"idx": 1, "t": "0-3s", "visual": "装修前后对比", "text": "", "vo": "",
                 "camera": "推近", "motion": "转场"},
                {"idx": 2, "t": "3-8s", "visual": "家人互动欢笑", "text": "", "vo": "",
                 "camera": "跟随", "motion": "入画"},
            ],
        },
    }, ensure_ascii=False)


def _auth_headers(client):
    r = client.post("/api/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PWD})
    return {"Authorization": f"Bearer {r.json()['token']}"}


class TestPromptWiringV4186(unittest.TestCase):
    def test_01_json_example_is_valid(self):
        sys_prompt = routers._CW_VIDEO_PLAN_SYS
        # V4.185 曾把示例改成含中文括号的非法 JSON，模型照抄后 parse_json 失败 → 静默兜底。
        self.assertIn('"duration_sec": 15,', sys_prompt)
        self.assertNotIn("占位示例", sys_prompt)
        self.assertNotIn("0-Xs", sys_prompt)

    def test_02_fine_tune_requirements_in_prompt(self):
        sys_prompt = routers._CW_VIDEO_PLAN_SYS
        for token in ("V4.186 微调硬要求", "payload.conversation", "payload.prompt_hint",
                      "增量修订", "reply 里逐条说明改了什么"):
            self.assertIn(token, sys_prompt)

    def test_03_result_schema_has_degraded_fields(self):
        from schemas import CWVideoPlanResult
        fields = CWVideoPlanResult.model_fields
        self.assertIn("planning_degraded", fields)
        self.assertIn("planning_degraded_reason", fields)


class TestPlanApiV4186(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ensure_schema()
        db = SessionLocal()
        try:
            if not db.query(User).filter_by(username=ADMIN_USER).first():
                h, s = hash_password(ADMIN_PWD)
                db.add(User(username=ADMIN_USER, email=ADMIN_EMAIL, display_name="PlanFB",
                            role="admin", password_hash=h, salt=s, active=True))
                db.commit()
        finally:
            db.close()
        cls.client = TestClient(app)
        cls.auth = _auth_headers(cls.client)

    def _post(self, **extra):
        body = {
            "analysis": {"title": "装修服务", "analysis": {"product": "装修服务",
                                                       "facts": ["全屋整装"]}},
            "platform": "Meta",
            "messages": [{"role": "user", "content": "想强调装修前后对比，加入家人互动欢笑"}],
            "options": {"duration": 15, "aspect": "9:16", "lang": "zh",
                        "prompt_hint": "需要前后装修对比，光线明亮，家具布置合理"},
        }
        body.update(extra)
        return self.client.post("/api/cw-video/plan", headers=self.auth, json=body)

    @patch("routers.get_llm_with_info")
    def test_04_upstream_failure_marked_degraded(self, mock_get):
        mock_get.return_value = (FakeLLM("(mock) 上游失败", fallback=True,
                                         error_type="upstream", source="mock"),
                                 _info(fallback=True, error_type="upstream", source="mock"))
        r = self._post()
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertTrue(d.get("planning_degraded"), "上游失败必须标记降级")
        self.assertEqual(d.get("planning_degraded_reason"), "upstream")
        self.assertTrue(d.get("generation_blocked"), "降级草案不得直接出片")
        self.assertIn("未能处理本次微调", d.get("reply", ""))
        self.assertNotIn("告诉我你想强调的卖点", d.get("reply", ""))
        self.assertTrue(d.get("plan", {}).get("planning_degraded"))

    @patch("routers.get_llm_with_info")
    def test_05_degraded_keeps_previous_plan(self, mock_get):
        mock_get.return_value = (FakeLLM("(mock) 上游失败", fallback=True,
                                         error_type="upstream", source="mock"),
                                 _info(fallback=True, error_type="upstream", source="mock"))
        prev = {"duration_sec": 15, "aspect": "9:16", "shots": [
            {"idx": 1, "t": "0-4s", "visual": "用户上一版精心微调的镜头"}]}
        r = self._post(current_plan=prev)
        d = r.json()
        self.assertTrue(d.get("planning_degraded"))
        self.assertIn("保留上一版方案", d.get("reply", ""))
        self.assertEqual(d["plan"]["shots"][0]["visual"], "用户上一版精心微调的镜头")

    @patch("routers.get_llm_with_info")
    def test_06_normal_fine_tune_reaches_model(self, mock_get):
        mock_get.return_value = (FakeLLM(_good_plan_resp()), _info())
        r = self._post()
        d = r.json()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(d.get("planning_degraded"), "正常返回不得误标降级")
        self.assertIn("前后对比", d.get("reply", ""))
        payload = json.loads(CAPTURED["user"])
        self.assertIn("想强调装修前后对比", payload["conversation"])
        self.assertIn("光线明亮", payload["prompt_hint"])
        self.assertIn("V4.186 微调硬要求", CAPTURED["system"])

    @patch("routers.get_llm_with_info")
    def test_07_invalid_response_marked_degraded(self, mock_get):
        mock_get.return_value = (FakeLLM("模型返回了一段无法解析的文本"), _info())
        r = self._post()
        d = r.json()
        self.assertTrue(d.get("planning_degraded"))
        self.assertEqual(d.get("planning_degraded_reason"), "invalid_response")


if __name__ == "__main__":
    unittest.main(verbosity=2)
