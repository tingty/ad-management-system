# -*- coding: utf-8 -*-
"""V4.160 · 广告主同步状态真实性 / 完整翻页 / 字段契约专项测试。

文档《PartnerStack 广告主报表无数据排查与 AI 修复说明》第一批要求：
1. 共用运行状态判定：processed=inserted+updated+unchanged，核对 fetched=processed+skipped；
   fetched>0 且 processed=0 或存在跳过告警 → failed；分页未完成 → partial；
   fetched=0 空窗口与全 unchanged 幂等重跑 → success。
2. 手动 fetch 复用 execute_run/fetch_window 完整翻页，三入口一致，has_more=true 不提前成功。
3. 模板缺失 / 未知 / 无主键映射直接失败，不静默回退 CJ。
4. 异常落库先 rollback，failed 状态可留存。
5. fetched_count 统一，前端显示跳过数与首个原因。
全部使用全新隔离 SQLite + mock 上游，不触达真实 API。
"""
import asyncio
import os
import sys
import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import advertiser_api  # noqa: E402
import advertiser_ingest  # noqa: E402
import advertiser_scheduler as sched  # noqa: E402
import migrations  # noqa: E402
import routers  # noqa: E402
from database import Base  # noqa: E402
from models import ApiConnection, ApiFetchRun, ApiFieldMap, ApiUnifiedFact  # noqa: E402

CJ = "cj_publisher_commissions"
PS = "partnerstack"


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _cj_record(cid="C-1"):
    return {"commissionId": cid, "advertiserName": "A", "orderId": "O-" + cid,
            "eventDate": "2026-11-20T10:00:00Z", "saleAmountUsd": "100.00",
            "pubCommissionAmountUsd": "10.00", "original": True}


def _resp(records, complete=True, max_id=""):
    return {"ok": True, "http_code": 200, "count": len(records),
            "all_records": records, "payload_complete": complete,
            "max_commission_id": max_id}


class RunTruthBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mktemp(suffix=".db")
        self.engine = create_engine(
            f"sqlite:///{self.tmp}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.db = self.Session()
        for seed, tpl in ((migrations.CJ_FIELD_MAP_SEED, CJ),
                          (migrations.PARTNERSTACK_FIELD_MAP_SEED, PS)):
            for src, target, transform, note in seed:
                self.db.add(ApiFieldMap(template_id=tpl, source_path=src,
                                        target_field=target, transform=transform,
                                        version=1, enabled=True, note=note))
        self.conn = ApiConnection(
            owner_id=1, name="CJ 测试", template_code=CJ, cid="CID-1",
            endpoint="https://commissions.api.cj.com/query",
            token_enc=advertiser_api.encrypt_token("token"), token_mask="t****n",
            status="active", last_test_ok=True,
            schedule_json={"enabled": True, "frequency": "daily", "hour": 2,
                           "lookback_days": 7, "backfill_days": 30})
        self.db.add(self.conn)
        self.db.commit()
        self.db.refresh(self.conn)
        self.user = SimpleNamespace(id=1)
        p = mock.patch.object(sched, "SessionLocal", self.Session)
        p.start(); self.addCleanup(p.stop)
        d = mock.patch.object(sched, "page_delay", return_value=0)
        d.start(); self.addCleanup(d.stop)

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        try:
            os.remove(self.tmp)
        except OSError:
            pass

    def _fake(self, handler):
        return mock.patch.object(advertiser_api, "test_connection", side_effect=handler)


class TestEvaluateRun(unittest.TestCase):
    """共用判定函数的纯逻辑用例。"""

    def test_all_skipped_fails(self):
        ok, status, reason = sched.evaluate_run({
            "fetched": 1, "inserted": 0, "updated": 0, "unchanged": 0, "skipped": 1,
            "warnings": ["缺少 key 的明细已跳过"], "payload_complete": True})
        self.assertFalse(ok)
        self.assertEqual(status, "failed")
        self.assertIn("跳过", reason)

    def test_empty_window_succeeds(self):
        ok, status, _ = sched.evaluate_run({
            "fetched": 0, "inserted": 0, "updated": 0, "unchanged": 0, "skipped": 0,
            "warnings": [], "payload_complete": True})
        self.assertTrue(ok)
        self.assertEqual(status, "success")

    def test_all_unchanged_idempotent_succeeds(self):
        ok, status, _ = sched.evaluate_run({
            "fetched": 3, "inserted": 0, "updated": 0, "unchanged": 3, "skipped": 0,
            "warnings": [], "payload_complete": True})
        self.assertTrue(ok)
        self.assertEqual(status, "success")

    def test_partial_pagination_is_partial(self):
        ok, status, reason = sched.evaluate_run({
            "fetched": 1, "inserted": 1, "updated": 0, "unchanged": 0, "skipped": 0,
            "warnings": [], "payload_complete": False})
        self.assertFalse(ok)
        self.assertEqual(status, "partial")
        self.assertIn("分页未完成", reason)

    def test_non_conservation_fails(self):
        ok, status, reason = sched.evaluate_run({
            "fetched": 5, "inserted": 1, "updated": 0, "unchanged": 0, "skipped": 1,
            "warnings": [], "payload_complete": True})
        self.assertFalse(ok)
        self.assertEqual(status, "failed")
        self.assertIn("不守恒", reason)


class TestTemplateGuard(RunTruthBase):
    def test_missing_template_fails_without_cj_fallback(self):
        self.conn.template_code = ""
        with self.assertRaisesRegex(RuntimeError, "禁止默认回退 CJ"):
            asyncio.run(sched.fetch_window(
                self.db, self.conn, since="2026-11-01T00:00:00Z",
                before="2026-11-02T00:00:00Z"))

    def test_unknown_template_fails(self):
        self.conn.template_code = "does_not_exist"
        with self.assertRaisesRegex(RuntimeError, "未知 API 模板"):
            asyncio.run(sched.fetch_window(
                self.db, self.conn, since="2026-11-01T00:00:00Z",
                before="2026-11-02T00:00:00Z"))

    def test_missing_primary_key_mapping_fails(self):
        self.conn.template_code = PS
        with mock.patch.object(advertiser_ingest, "semantic_source", return_value=""):
            with self.assertRaisesRegex(RuntimeError, "缺少幂等主键映射"):
                asyncio.run(sched.fetch_window(
                    self.db, self.conn, since="2026-11-01T00:00:00Z",
                    before="2026-11-02T00:00:00Z"))


class TestFetchTruth(RunTruthBase):
    def test_manual_route_uses_full_pagination(self):
        """手动拉取必须复用 fetch_window 的多页翻页，不能只拉一页。"""
        calls = []

        async def fake(**kwargs):
            cursor = kwargs.get("since_commission_id") or ""
            calls.append(cursor)
            if not cursor:
                return _resp([_cj_record("C-1")], complete=False, max_id="C-1")
            return _resp([_cj_record("C-2")], complete=True, max_id="C-2")

        with self._fake(fake):
            out = asyncio.run(routers.api_advertiser_fetch(
                cid=self.conn.id, body=routers.ApiTestIn(
                    since_event_date="2026-11-01T00:00:00Z",
                    before_event_date="2026-11-30T00:00:00Z"),
                db=self.db, user=self.user))
        self.assertEqual(calls, ["", "C-1"])
        self.assertTrue(out["ok"])
        self.assertEqual(out["fetched"], 2)
        self.assertEqual(out["fetched_count"], 2)
        self.assertEqual(self.db.query(ApiUnifiedFact).count(), 2)

    def test_all_skipped_marks_failed(self):
        async def fake(**kwargs):
            return _resp([{"no_primary_key": 1}], complete=True)
        with self._fake(fake):
            out = asyncio.run(sched.execute_run(
                self.db, self.conn, mode="manual",
                since="2026-11-01T00:00:00Z", before="2026-11-02T00:00:00Z"))
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], "failed")
        run = self.db.query(ApiFetchRun).filter_by(id=out["run_id"]).first()
        self.assertEqual(run.status, "failed")
        self.assertIn("跳过", run.error or "")

    def test_partial_pagination_marks_partial(self):
        async def fake(**kwargs):
            # 首页 has_more，第二页仍 has_more 但游标重复 → 异常终止
            return _resp([_cj_record("C-1")], complete=False, max_id="C-1")
        with self._fake(fake):
            out = asyncio.run(sched.execute_run(
                self.db, self.conn, mode="manual",
                since="2026-11-01T00:00:00Z", before="2026-11-02T00:00:00Z"))
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], "partial")
        run = self.db.query(ApiFetchRun).filter_by(id=out["run_id"]).first()
        self.assertEqual(run.cursor_json["stop_reason"], "cursor_repeat")

    def test_empty_window_succeeds(self):
        async def fake(**kwargs):
            return _resp([], complete=True)
        with self._fake(fake):
            out = asyncio.run(sched.execute_run(
                self.db, self.conn, mode="manual",
                since="2026-11-01T00:00:00Z", before="2026-11-02T00:00:00Z"))
        self.assertTrue(out["ok"])
        self.assertEqual(out["status"], "success")
        self.assertEqual(out["fetched_count"], 0)

    def test_exception_rollback_keeps_failed_status(self):
        async def fake(**kwargs):
            raise RuntimeError("上游超时模拟")
        with self._fake(fake):
            out = asyncio.run(sched.execute_run(
                self.db, self.conn, mode="manual",
                since="2026-11-01T00:00:00Z", before="2026-11-02T00:00:00Z"))
        self.assertFalse(out["ok"])
        run = self.db.query(ApiFetchRun).filter_by(id=out["run_id"]).first()
        self.assertEqual(run.status, "failed")
        self.assertIn("上游超时模拟", run.error or "")

    def test_run_log_exposes_full_stats(self):
        async def fake(**kwargs):
            return _resp([_cj_record("C-9")], complete=True)
        with self._fake(fake):
            out = asyncio.run(sched.execute_run(
                self.db, self.conn, mode="manual",
                since="2026-11-01T00:00:00Z", before="2026-11-02T00:00:00Z"))
        rows = asyncio.run(routers.api_advertiser_fetch_runs(
            connection_id=self.conn.id, limit=5, db=self.db, _=self.user))
        self.assertTrue(rows)
        self.assertEqual(rows[0]["fetched_count"], 1)
        self.assertIn("stop_reason", rows[0]["cursor_json"])


class TestFrontendContract(unittest.TestCase):
    def test_fetched_count_is_authoritative(self):
        api = _read("frontend/src/api.ts")
        page = _read("frontend/src/pages/AdvertiserApi.tsx")
        self.assertIn("fetched_count?: number", api)
        self.assertIn("fetched?: number", api)
        self.assertIn("status?: 'success' | 'partial' | 'failed'", api)
        fetch_block = page.split("async function fetchNow")[1].split("async function backfillNow")[0]
        self.assertIn("r.fetched_count ?? (r as any).fetched ?? 0", fetch_block)
        self.assertIn("r.skipped", fetch_block)
        self.assertIn("r.warnings?.[0]", fetch_block)
        self.assertIn("r.reason", fetch_block)


if __name__ == "__main__":
    unittest.main()
