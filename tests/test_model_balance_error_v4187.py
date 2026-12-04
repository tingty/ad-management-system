"""V4.187：模型 402 / 余额不足单独归类，报错可直接执行。

线上证据：DeepSeek analysis 配置余额不足（HTTP 402 insufficient_balance_error），
但 _classify_error 把它归为笼统 upstream，用户只看到「模型服务返回错误」，
无法一键定位到充值。本版独立归类 insufficient_balance 并给可执行建议。
"""
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import _bootstrap  # noqa: E402
from _bootstrap import BACKEND  # noqa: E402
sys.path.insert(0, str(BACKEND))

import providers  # noqa: E402


class TestBalanceClassificationV4187(unittest.TestCase):
    def test_01_http_402_classified_as_insufficient_balance(self):
        exc = Exception("HTTP Code: 402 insufficient_balance_error Insufficient Balance")
        self.assertEqual(providers._classify_error(exc), "insufficient_balance")

    def test_02_insufficient_balance_keywords(self):
        for msg in ("insufficient_balance", "Insufficient Balance", "余额不足",
                    "billing hard limit", "quota exceeded"):
            self.assertEqual(providers._classify_error(Exception(msg)),
                             "insufficient_balance", msg)

    def test_03_existing_categories_unchanged(self):
        self.assertEqual(providers._classify_error(Exception("401 unauthorized")), "auth")
        self.assertEqual(providers._classify_error(Exception("403 forbidden")), "auth")
        self.assertEqual(providers._classify_error(Exception("429 rate limit")), "rate_limit")
        self.assertEqual(providers._classify_error(Exception("timed out")), "timeout")
        class NetworkError(Exception):
            pass
        self.assertEqual(providers._classify_error(NetworkError("boom")), "network")
        self.assertEqual(providers._classify_error(Exception("some upstream 500")), "upstream")

    def test_04_error_text_is_actionable(self):
        reason, advice = providers.llm_error_text("insufficient_balance")
        self.assertIn("余额不足", reason)
        self.assertIn("充值", advice)

    def test_05_real_deepseek_error_shape(self):
        # 线上 last_test_error 的真实片段，确保能命中新分类
        real = ('HTTP Code: 402\n错误类型: unknown\n服务器返回的错误信息: '
                '{"error":{"message":"Insufficient Balance (request_id: xxx)",'
                '"type":"insufficient_balance_error","code":"insufficient_balance_error"}}')
        self.assertEqual(providers._classify_error(Exception(real)), "insufficient_balance")


if __name__ == "__main__":
    unittest.main(verbosity=2)
