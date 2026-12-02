# -*- coding: utf-8 -*-
"""V4.161 · 历史回填覆盖标记专项测试。

文档第二批要求：
1. 不再用「存在任意 success」代表历史已覆盖；
2. 按连接+模板+映射版本记录 covered_since/covered_before/complete；
3. 只有完整回填成功且无丢记录才写覆盖标记；失败/部分不推进；
4. 旧 success 无法证明覆盖区间时不得当作已回填（自动回填应触发）；
5. backfill 的 summary.ok=false 不写旧的 adv_backfill 标记；
6. 单连接幂等修复入口 owner 隔离、force 重跑。
全部隔离 SQLite + mock 上游，不触达真实 API。
"""
import asyncio
import os
import sys
import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import advertiser_api  # noqa: E402
import advertiser_scheduler as sched  # noqa: E402
import migrations  # noqa: E402
import routers  # noqa: E402
from database import Base  # noqa: E402
from models import ApiConnection, ApiFetchRun, ApiFieldMap, SystemState  # noqa: E402

CJ = "cj_publisher_commissions"


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _record(cid="C-1"):
    return {"commissionId": cid, "advertiserName": "A", "orderId": "O-" + cid,
            "eventDate": "2026-11-20T10:00:00Z", "saleAmountUsd": "100.00",
            "pubCommissionAmountUsd": "10.00", "original": True}


def _resp(records, complete=True, max_id=""):
    return {"ok": True, "http_code": 200, "count": len(records),
            "all_records": records, "payload_complete": complete,
            "max_commission_id": max_id}


class CoverageBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mktemp(suffix=".db")
        self.engine = create_engine(
            f"sqlite:///{self.tmp}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.db = self.Session()
        for src, target, transform, note in migrations.CJ_FIELD_MAP_SEED:
            self.db.add(ApiFieldMap(template_id=CJ, source_path=src,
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

    def _old_success(self):
        self.db.add(ApiFetchRun(connection_id=self.conn.id, status="success",
                                run_mode="manual", fetched_count=0))
        self.db.commit()


class TestCoverageMarking(CoverageBase):
    def test_success_marks_complete_coverage(self):
        async def fake(**kwargs):
            return _resp([_record()], complete=True)
        with self._fake(fake):
            out = asyncio.run(sched.backfill(self.db, self.conn, days=30))
        self.assertTrue(out["ok"])
        cov = out["coverage"]
        self.assertTrue(cov["complete"])
        self.assertEqual(cov["template_id"], CJ)
        self.assertEqual(cov["mapping_version"], 1)
        self.assertTrue(cov["covered_since"])
        self.assertTrue(cov["covered_before"])
        stored = sched.coverage_of(self.db, self.conn.id, CJ)
        self.assertTrue(stored["complete"])

    def test_failed_slice_does_not_mark_coverage(self):
        calls = {"n": 0}

        async def fake(**kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return _resp([_record()], complete=True)
            return {"ok": False, "error": "上游失败", "http_code": 500, "all_records": []}

        with self._fake(fake):
            out = asyncio.run(sched.backfill(self.db, self.conn, days=62))
        self.assertFalse(out["ok"])
        self.assertTrue(out["coverage"]["needs_repair"])
        self.assertFalse(out["coverage"]["complete"])
        self.assertIsNone(self.db.query(SystemState).filter_by(
            key=f"adv_backfill_{self.conn.id}").first())

    def test_all_skipped_slice_does_not_mark_coverage(self):
        async def fake(**kwargs):
            return _resp([{"no_primary_key": 1}], complete=True)
        with self._fake(fake):
            out = asyncio.run(sched.backfill(self.db, self.conn, days=30))
        self.assertFalse(out["ok"])
        self.assertFalse(out["coverage"]["complete"])
        self.assertTrue(any("跳过" in e for e in out["errors"]))

    def test_mapping_version_bump_invalidates_coverage(self):
        async def fake(**kwargs):
            return _resp([_record()], complete=True)
        with self._fake(fake):
            asyncio.run(sched.backfill(self.db, self.conn, days=30))
        self.assertTrue(sched.coverage_of(self.db, self.conn.id, CJ)["complete"])
        self.db.query(ApiFieldMap).filter_by(template_id=CJ).update({"version": 2})
        self.db.commit()
        cov = sched.coverage_of(self.db, self.conn.id, CJ)
        self.assertEqual(cov["mapping_version"], 1)  # 旧标记仍是 v1
        self.assertLess(cov["mapping_version"], sched._mapping_version(self.db, CJ))

    def test_repeat_backfill_is_idempotent_and_keeps_coverage(self):
        async def fake(**kwargs):
            return _resp([_record()], complete=True)
        with self._fake(fake):
            first = asyncio.run(sched.backfill(self.db, self.conn, days=30))
            second = asyncio.run(sched.backfill(self.db, self.conn, days=30))
        self.assertTrue(first["ok"])
        self.assertTrue(second["ok"])
        self.assertEqual(first["inserted"], 1)
        self.assertEqual(second["inserted"], 0)
        self.assertTrue(sched.coverage_of(self.db, self.conn.id, CJ)["complete"])


class TestAutoBackfillTrigger(CoverageBase):
    def test_old_success_without_coverage_triggers_backfill(self):
        self._old_success()
        self.assertTrue(sched._has_success_run(self.db, self.conn.id))  # 旧判定为真
        self.assertFalse(sched.coverage_of(self.db, self.conn.id, CJ)["complete"])
        # 新的自动回填判定：无 coverage 仍需回填
        cov = sched.coverage_of(self.db, self.conn.id, CJ)
        need = (not cov.get("complete")) or bool(cov.get("needs_repair")) \
            or int(cov.get("mapping_version") or 0) < sched._mapping_version(self.db, CJ)
        self.assertTrue(need)

    def test_complete_coverage_skips_auto_backfill(self):
        async def fake(**kwargs):
            return _resp([], complete=True)
        with self._fake(fake):
            asyncio.run(sched.backfill(self.db, self.conn, days=30))
        cov = sched.coverage_of(self.db, self.conn.id, CJ)
        need = (not cov.get("complete")) or bool(cov.get("needs_repair")) \
            or int(cov.get("mapping_version") or 0) < sched._mapping_version(self.db, CJ)
        self.assertFalse(need)


class TestRepairEndpoint(CoverageBase):
    def test_repair_force_reruns_and_owner_isolated(self):
        async def fake(**kwargs):
            return _resp([_record()], complete=True)
        with self._fake(fake):
            out = asyncio.run(routers.api_advertiser_backfill_repair(
                connection_id=self.conn.id, db=self.db, _=self.user))
        self.assertTrue(out["ok"])
        self.assertTrue(out["force"])
        with self.assertRaises(HTTPException):
            asyncio.run(routers.api_advertiser_backfill_repair(
                connection_id=self.conn.id, db=self.db, _=SimpleNamespace(id=999)))
        with self.assertRaises(HTTPException):
            asyncio.run(routers.api_advertiser_backfill_coverage(
                connection_id=self.conn.id, db=self.db, _=SimpleNamespace(id=999)))

    def test_coverage_endpoint_returns_current_state(self):
        async def fake(**kwargs):
            return _resp([], complete=True)
        with self._fake(fake):
            asyncio.run(sched.backfill(self.db, self.conn, days=30))
        cov = asyncio.run(routers.api_advertiser_backfill_coverage(
            connection_id=self.conn.id, db=self.db, _=self.user))
        self.assertTrue(cov["complete"])
        self.assertEqual(cov["template_id"], CJ)


class TestFrontendContract(unittest.TestCase):
    def test_frontend_exposes_coverage_and_repair(self):
        api = _read("frontend/src/api.ts")
        page = _read("frontend/src/pages/AdvertiserApi.tsx")
        self.assertIn("backfillCoverage:", api)
        self.assertIn("repairBackfill:", api)
        self.assertIn("export interface ApiBackfillCoverage", api)
        self.assertIn("coverage.complete", page)
        self.assertIn("repairBackfillNow", page)
        self.assertIn("旧的成功同步不代表历史区间已覆盖", page)


if __name__ == "__main__":
    unittest.main()
