# -*- coding: utf-8 -*-
"""V4.189 · 广告主数据长期稳定：模板窗口限制 / 失败重试 / 每日自查专项测试。

全部使用隔离 SQLite 与模拟上游响应，不触达真实 API，不修改线上配置。
"""
import asyncio
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import advertiser_api  # noqa: E402
import advertiser_ingest  # noqa: E402
import advertiser_selfcheck  # noqa: E402
import advertiser_scheduler  # noqa: E402
from database import Base  # noqa: E402
from migrations import (CJ_FIELD_MAP_SEED, CJ_TEMPLATE_ID,  # noqa: E402
                        RAKUTEN_FIELD_MAP_SEED, RAKUTEN_TEMPLATE_ID)
from models import (ApiConnection, ApiFetchRun, ApiFieldMap,  # noqa: E402
                    ApiUnifiedFact, SystemState)


def _response(records=None, *, complete=True, ok=True, error=""):
    records = records or []
    return {"ok": ok, "error": error, "http_code": 200 if ok else 500,
            "count": len(records), "all_records": records,
            "payload_complete": complete, "max_commission_id": "",
            "record_count": len(records)}


def _rakuten_record(ext_id="RK-1"):
    return {
        "etransaction_id": ext_id, "advertiser_id": 53552, "sid": 4752032,
        "order_id": "#ORDER-1", "transaction_date": "Mon Dec 07 2026 23:29:59 GMT+0000 (UTC)",
        "process_date": "Mon Dec 07 2026 23:32:04 GMT+0000 (UTC)",
        "transaction_type": "realtime", "sale_amount": 100.0, "commissions": 2.0,
        "currency": "USD", "is_event": "N", "sku_number": "SKU-1",
        "quantity": 1, "product_name": "Test Product",
    }


class StabilityBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mktemp(suffix=".db")
        self.engine = create_engine(
            f"sqlite:///{self.tmp}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.db = self.Session()
        for template, seeds in ((CJ_TEMPLATE_ID, CJ_FIELD_MAP_SEED),
                                (RAKUTEN_TEMPLATE_ID, RAKUTEN_FIELD_MAP_SEED)):
            for source, target, transform, note in seeds:
                self.db.add(ApiFieldMap(
                    template_id=template, source_path=source, target_field=target,
                    transform=transform, version=1, enabled=True, note=note))
        self.cj = ApiConnection(
            owner_id=1, name="CJ", template_code=CJ_TEMPLATE_ID, cid="CID-1",
            endpoint="https://commissions.api.cj.com/query",
            token_enc=advertiser_api.encrypt_token("token"), token_mask="tok***",
            status="active", last_test_ok=True,
            schedule_json={"enabled": True, "frequency": "6h", "hour": 2,
                           "lookback_days": 7, "backfill_days": 90},
            config_updated_at=datetime.utcnow())
        self.rak = ApiConnection(
            owner_id=1, name="Rakuten", template_code=RAKUTEN_TEMPLATE_ID, cid="",
            endpoint="https://api.linksynergy.com",
            token_enc=advertiser_api.encrypt_token("oauthcc:a|b|4752032"),
            token_mask="oaut***", status="draft", last_test_ok=True,
            schedule_json={"enabled": True, "frequency": "daily", "hour": 2,
                           "lookback_days": 7, "backfill_days": 90},
            config_updated_at=datetime.utcnow())
        self.db.add_all([self.cj, self.rak])
        self.db.commit()
        self.db.refresh(self.cj)
        self.db.refresh(self.rak)
        for module in (advertiser_scheduler, advertiser_selfcheck):
            patcher = mock.patch.object(module, "SessionLocal", self.Session)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(advertiser_scheduler, "page_delay", return_value=0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        try:
            os.remove(self.tmp)
        except OSError:
            pass

    def _state(self, key, value):
        row = self.db.query(SystemState).filter_by(key=key).first()
        if row is None:
            row = SystemState(key=key, value="")
            self.db.add(row)
        row.value = value
        self.db.commit()

    def _success_run(self, conn, fetched=1):
        run = ApiFetchRun(
            connection_id=conn.id, status="success", run_mode="scheduled",
            window_from=datetime.utcnow() - timedelta(days=1),
            window_to=datetime.utcnow(), started_at=datetime.utcnow() - timedelta(minutes=1),
            finished_at=datetime.utcnow(), fetched_count=fetched,
            inserted_count=fetched, updated_count=0, cursor_json={})
        self.db.add(run)
        self.db.commit()


class TestTemplateWindowLimit(StabilityBase):
    def test_rakuten_backfill_respects_30_day_api_limit(self):
        calls = []

        async def fake(**kwargs):
            calls.append(kwargs)
            return _response()

        with mock.patch.object(advertiser_api, "test_connection", side_effect=fake):
            result = asyncio.run(advertiser_scheduler.backfill(
                self.db, self.rak, days=90))

        self.assertTrue(result["ok"])
        self.assertTrue(result["days_capped"])
        self.assertLessEqual(result["days"], 29)
        self.assertEqual(result["window_limit_days"], 30)
        for call in calls:
            since = datetime.strptime(call["since_event_date"], "%Y-%m-%dT%H:%M:%SZ")
            before = datetime.strptime(call["before_event_date"], "%Y-%m-%dT%H:%M:%SZ")
            self.assertLessEqual((before - since).days, 29)

    def test_cj_backfill_keeps_legacy_31_day_slices(self):
        calls = []

        async def fake(**kwargs):
            calls.append(kwargs)
            return _response()

        with mock.patch.object(advertiser_api, "test_connection", side_effect=fake):
            result = asyncio.run(advertiser_scheduler.backfill(
                self.db, self.cj, days=90))
        self.assertTrue(result["ok"])
        self.assertEqual(result["slices"], 3)
        self.assertFalse(result["days_capped"])
        for call in calls:
            since = datetime.strptime(call["since_event_date"], "%Y-%m-%dT%H:%M:%SZ")
            before = datetime.strptime(call["before_event_date"], "%Y-%m-%dT%H:%M:%SZ")
            self.assertLessEqual((before - since).days, 31)


class TestFailureRetry(StabilityBase):
    def setUp(self):
        super().setUp()
        self.rak.schedule_json = {**self.rak.schedule_json, "enabled": False}
        self.db.commit()

    def test_failed_run_keeps_success_watermark_and_retries_after_backoff(self):
        async def fake(**kwargs):
            return _response(ok=False, error="502 Bad Gateway")

        with mock.patch.object(advertiser_api, "test_connection", side_effect=fake):
            first = asyncio.run(advertiser_scheduler.run_due())
            self.assertEqual(first["ran"], 1)
            self.assertEqual(
                self.db.query(SystemState).filter_by(
                    key="adv_fetch_last_%d" % self.cj.id).count(), 0)
            self.assertEqual(
                self.db.query(SystemState).filter_by(
                    key="adv_fetch_attempt_%d" % self.cj.id).count(), 1)

            # 锁本身 15 分钟才过期，这里先手动过期锁，单独验证失败退避水位。
            self._state("adv_fetch_lock_%d" % self.cj.id, "2000-01-01T00:00:00")
            second = asyncio.run(advertiser_scheduler.run_due())
            self.assertEqual(second["ran"], 0)

            self._state("adv_fetch_attempt_%d" % self.cj.id,
                        (datetime.now() - timedelta(minutes=40)).isoformat())
            third = asyncio.run(advertiser_scheduler.run_due())
            self.assertEqual(third["ran"], 1)

    def test_success_advances_watermark(self):
        async def fake(**kwargs):
            return _response()

        with mock.patch.object(advertiser_api, "test_connection", side_effect=fake):
            asyncio.run(advertiser_scheduler.run_due())
        self.assertEqual(
            self.db.query(SystemState).filter_by(
                key="adv_fetch_last_%d" % self.cj.id).count(), 1)
        task = self.db.query(ApiFetchRun).filter_by(run_mode="scheduled").first()
        self.assertEqual(task.status, "success")


class TestDailySelfcheck(StabilityBase):
    def test_selfcheck_ok_when_api_db_report_consistent(self):
        advertiser_ingest.ingest_records(
            self.db, records=[_rakuten_record()], connection_id=self.rak.id,
            template_id=RAKUTEN_TEMPLATE_ID)
        self._success_run(self.rak, fetched=1)
        self.cj.schedule_json = {**self.cj.schedule_json, "enabled": False}
        self.db.commit()

        async def fake(**kwargs):
            return _response([_rakuten_record()])

        with mock.patch.object(advertiser_api, "test_connection", side_effect=fake):
            result = asyncio.run(advertiser_selfcheck.run_selfcheck(trigger="manual"))

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["summary"]["connections"], 1)
        item = result["templates"][0]["connections"][0]
        self.assertTrue(item["api_ok"])
        self.assertTrue(item["db_ok"])
        self.assertTrue(item["report_ok"])
        self.assertEqual(item["db_count"], 1)
        self.assertEqual(item["report_total"], 1)
        # 草稿连接仍调度但如实提示，不静默放行状态口径
        self.assertTrue(any("草稿" in n for n in item["notes"]))

    def test_selfcheck_failed_when_api_call_fails(self):
        self.cj.schedule_json = {**self.cj.schedule_json, "enabled": False}
        self.db.commit()

        async def fake(**kwargs):
            return _response(ok=False, error="认证失败（HTTP 401）")

        with mock.patch.object(advertiser_api, "test_connection", side_effect=fake):
            result = asyncio.run(advertiser_selfcheck.run_selfcheck(trigger="manual"))
        self.assertEqual(result["status"], "failed")
        item = result["templates"][0]["connections"][0]
        self.assertFalse(item["api_ok"])
        self.assertTrue(any("401" in n for n in item["notes"]))

    def test_scheduler_info_exposes_selfcheck_summary(self):
        self.cj.schedule_json = {**self.cj.schedule_json, "enabled": False}
        self.db.commit()
        self._success_run(self.rak, fetched=0)

        async def fake(**kwargs):
            return _response([])

        with mock.patch.object(advertiser_api, "test_connection", side_effect=fake):
            asyncio.run(advertiser_selfcheck.run_selfcheck(trigger="manual"))
        advertiser_scheduler.upsert_task(self.db, self.cj)
        advertiser_scheduler.upsert_task(self.db, self.rak)
        self.db.commit()
        info = advertiser_scheduler.scheduler_info()
        self.assertIn("selfcheck", info)
        self.assertIn("retry_minutes", info)
        self.assertEqual(info["selfcheck"]["status"], "ok")
        self.assertEqual(info["tasks"][1]["connection_status"], "draft")


if __name__ == "__main__":
    unittest.main()
