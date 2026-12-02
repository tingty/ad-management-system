# -*- coding: utf-8 -*-
"""V4.155 · 多模板拉取落库 template_id 修复专项测试。

根因：ingest_records() 默认 template_id=CJ，但「立即拉取明细」路由与调度器
fetch_window 调用它时都没传 template_id，导致 PartnerStack / Awin / Rakuten
等非 CJ 连接拉取的记录被按 CJ 字段映射解析，幂等键 commissionId 不存在 →
整批 skipped，报表 v_api_order_final 永远看不到数据。

本测试验证三处修复：
1. routers.api_advertiser_fetch 按连接的 template_code 落库；
2. advertiser_scheduler.fetch_window 按连接的 template_code 落库；
3. advertiser_scheduler.backfill 的 recalc_all_voids 按连接的 template_code 重算；
4. 端到端：PartnerStack 记录落库后报表 KPI / 明细可见。
全部使用全新隔离 SQLite + 模拟上游响应，不触达真实 API。
"""
import asyncio
import os
import sys
import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import advertiser_api  # noqa: E402
import advertiser_ingest  # noqa: E402
import advertiser_reports  # noqa: E402
import advertiser_scheduler  # noqa: E402
import migrations  # noqa: E402
import routers  # noqa: E402
from database import Base  # noqa: E402
from models import ApiConnection, ApiFieldMap, ApiUnifiedFact  # noqa: E402

PS = "partnerstack"
CJ = "cj_publisher_commissions"


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _ps_reward(key="rwrd_v4155_1"):
    """对齐官方 /v2/rewards 的 Reward 结构（无 CJ 的 commissionId 字段）。"""
    return {
        "key": key,
        "amount": 1250,
        "currency": "usd",
        "reward_status": "approved",
        "payment_status": "pending",
        "created_at": 1793491200000,  # 2026-11-01 UTC
        "updated_at": 1793491200000,
        "company": {"key": "comp_1", "name": "Acme Corp"},
        "customer": {"key": "cust_1", "name": "John Doe"},
        "source": {"key": "txn_v4155_1", "type": "transaction"},
        "transaction": {"amount_usd": 25000, "amount": 25000, "currency": "usd"},
        "description": "V4.155 test reward",
    }


def _ok_response(records):
    return {"ok": True, "http_code": 200, "count": len(records),
            "all_records": records, "payload_complete": True}


class TemplateIngestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mktemp(suffix=".db")
        self.engine = __import__("sqlalchemy").create_engine(
            f"sqlite:///{self.tmp}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.db = self.Session()
        self.db.execute(text(migrations.ORDER_VIEW_SQL))
        self.db.commit()
        # 两套映射都播种，确保连接用哪个模板都能落库
        for seed, tpl in ((migrations.CJ_FIELD_MAP_SEED, CJ),
                          (migrations.PARTNERSTACK_FIELD_MAP_SEED, PS)):
            for source, target, transform, note in seed:
                if not self.db.query(ApiFieldMap).filter_by(
                        template_id=tpl, source_path=source, target_field=target).first():
                    self.db.add(ApiFieldMap(
                        template_id=tpl, source_path=source, target_field=target,
                        transform=transform, version=1, enabled=True, note=note))
        self.conn = ApiConnection(
            owner_id=1, name="PartnerStack 测试", template_code=PS, cid="",
            endpoint="https://api.partnerstack.com/api",
            token_enc=advertiser_api.encrypt_token("test-key"), token_mask="test",
            status="active", last_test_ok=True,
            schedule_json={"enabled": True, "frequency": "daily", "hour": 2,
                           "lookback_days": 7, "backfill_days": 30})
        self.db.add(self.conn)
        self.db.commit()
        self.db.refresh(self.conn)
        self.user = SimpleNamespace(id=1)

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        try:
            os.remove(self.tmp)
        except OSError:
            pass

    def _reset_facts(self):
        self.db.query(ApiUnifiedFact).delete()
        self.db.execute(text("DELETE FROM api_fact_ext"))
        self.db.execute(text("DELETE FROM api_fact_item"))
        self.db.execute(text("DELETE FROM api_source_record"))
        self.db.commit()


class TestFetchRouteUsesConnectionTemplate(TemplateIngestBase):
    def test_fetch_route_ingests_under_partnerstack_template(self):
        """立即拉取明细必须按连接的 template_code 落库，而非默认 CJ。"""
        self._reset_facts()
        fake = _ok_response([_ps_reward()])
        with mock.patch.object(advertiser_api, "test_connection",
                               new=mock.AsyncMock(return_value=fake)):
            out = asyncio.run(routers.api_advertiser_fetch(
                cid=self.conn.id,
                body=routers.ApiTestIn(
                    since_event_date="2026-11-01T00:00:00Z",
                    before_event_date="2026-11-30T23:59:59Z"),
                db=self.db, user=self.user))
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(out.get("inserted"), 1)
        self.assertEqual(out.get("skipped"), 0)
        facts = self.db.query(ApiUnifiedFact).all()
        self.assertEqual(len(facts), 1)
        self.assertEqual(facts[0].template_id, PS)
        self.assertEqual(facts[0].external_id, "rwrd_v4155_1")
        self.assertEqual(facts[0].order_id, "txn_v4155_1")

    def test_report_sees_partnerstack_after_fetch(self):
        """端到端：拉取后广告主报表 KPI / 明细可见。"""
        self._reset_facts()
        fake = _ok_response([_ps_reward()])
        with mock.patch.object(advertiser_api, "test_connection",
                               new=mock.AsyncMock(return_value=fake)):
            asyncio.run(routers.api_advertiser_fetch(
                cid=self.conn.id,
                body=routers.ApiTestIn(
                    since_event_date="2026-11-01T00:00:00Z",
                    before_event_date="2026-11-30T23:59:59Z"),
                db=self.db, user=self.user))
        kpi = advertiser_reports.kpi(
            self.db, 1, connection_id=self.conn.id,
            date_from="2026-11-01", date_to="2026-11-30")
        self.assertEqual(kpi["order_count"], 1)
        self.assertEqual(float(kpi["net_commission_usd"]), 12.5)
        details = advertiser_reports.details(
            self.db, 1, connection_id=self.conn.id, page=1)
        self.assertEqual(details["total"], 1)


class TestSchedulerUsesConnectionTemplate(TemplateIngestBase):
    def test_fetch_window_ingests_under_partnerstack_template(self):
        """定时/回填拉取必须按连接的 template_code 落库。"""
        self._reset_facts()
        fake = _ok_response([_ps_reward("rwrd_v4155_sched")])
        with mock.patch.object(advertiser_api, "test_connection",
                               new=mock.AsyncMock(return_value=fake)):
            result = asyncio.run(advertiser_scheduler.fetch_window(
                self.db, self.conn,
                since="2026-11-01T00:00:00Z", before="2026-11-30T23:59:59Z"))
        self.assertEqual(result.get("inserted"), 1)
        self.assertEqual(result.get("skipped"), 0)
        facts = self.db.query(ApiUnifiedFact).all()
        self.assertEqual(len(facts), 1)
        self.assertEqual(facts[0].template_id, PS)
        self.assertEqual(facts[0].external_id, "rwrd_v4155_sched")

    def test_backfill_recalc_uses_connection_template(self):
        """回填结束的 void 重算必须按连接的 template_code，不误伤其他模板。"""
        self._reset_facts()
        with mock.patch.object(advertiser_ingest, "recalc_all_voids",
                               wraps=advertiser_ingest.recalc_all_voids) as spy:
            # 直接验证 scheduler.backfill 调用 recalc 时传了 template_id
            with mock.patch.object(advertiser_scheduler, "execute_run",
                                   new=mock.AsyncMock(return_value={
                                       "run_id": 1, "ok": True, "fetched": 0,
                                       "inserted": 0, "updated": 0,
                                       "window_since": "2026-11-30T00:00:00Z",
                                       "window_before": "2026-12-02T00:00:00Z"})):
                asyncio.run(advertiser_scheduler.backfill(self.db, self.conn, days=2))
            self.assertTrue(spy.called)
            kwargs = spy.call_args.kwargs
            self.assertEqual(kwargs.get("template_id"), PS)
            self.assertEqual(kwargs.get("connection_id"), self.conn.id)


class TestStaticContract(unittest.TestCase):
    def test_no_ingest_call_relies_on_default_template(self):
        """静态守约：业务入口不得依赖 ingest_records 默认 CJ 模板。

        V4.160：手动 fetch 不再自行调 ingest_records，改为复用 execute_run/fetch_window；
        因此守约改为「fetch 路由必须委托 execute_run」+「调度器按校验后的 template_id 落库」，
        且业务入口不得出现 `or CJ_TEMPLATE_ID` 静默回退。
        """
        routers_src = _read("backend/routers.py")
        sched_src = _read("backend/advertiser_scheduler.py")
        fetch_block = routers_src.split('api_advertiser_fetch')[1].split('@router.get')[0]
        self.assertIn("advertiser_scheduler.execute_run(", fetch_block)
        self.assertIn('mode="manual"', fetch_block)
        self.assertNotIn("ingest_records(", fetch_block)
        # 调度器以 _validate_template 校验后的 template_id 调用落库与重算（不得字面回退 CJ）
        self.assertIn("template_id = _validate_template(db, conn)", sched_src)
        self.assertIn("template_id=template_id)", sched_src)  # fetch_window 落库
        self.assertIn("template_id=_validate_template(db, conn))", sched_src)  # 回填重算
        self.assertNotIn("template_id=conn.template_code or advertiser_ingest.CJ_TEMPLATE_ID", sched_src)
        self.assertNotIn("template_id=r.template_code or advertiser_ingest.CJ_TEMPLATE_ID", routers_src)


if __name__ == "__main__":
    unittest.main()
