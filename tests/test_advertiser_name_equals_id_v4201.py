# -*- coding: utf-8 -*-
"""V4.201 · 广告主名称==广告主ID 两列同值根治专项测试。

根因：V4.198 补查失败把 MID 写进 advertiser_name；V4.200 拆列但未清存量，
且补查层不校验「返回的名称恰好等于 MID」。本轮堵三处缺口：
  1. _valid_name 统一判定：非空且 trim 后 != mid；
  2. 缓存/补查/回写均过滤 name==mid，杜绝 ID 冒充名称再次写入；
  3. 迁移 V4.200.2 清空事实表存量脏值 + 删除污染缓存；
  4. 补全端点补不到真名时清空名称列（显示 —）。

严格字符串相等口径（用户 2026-12-17 确认）：不要求名称是纯数字。
不触达真实上游，不写任何凭据。
"""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import advertiser_backfill  # noqa: E402
import advertiser_enrich  # noqa: E402
import migrations  # noqa: E402
from database import Base  # noqa: E402
from models import ApiAdvertiserName, ApiConnection, ApiUnifiedFact  # noqa: E402

RAKUTEN = "rakuten_advertising"


def _read(rel: str) -> str:
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class _DB(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mktemp(suffix=".db")
        self.engine = create_engine(
            f"sqlite:///{self.tmp}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.db = self.Session()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        if os.path.exists(self.tmp):
            os.unlink(self.tmp)

    def _fact(self, ext, mid, name):
        f = ApiUnifiedFact(external_id=ext, connection_id=1, template_id=RAKUTEN,
                           advertiser_id=mid, advertiser_name=name)
        self.db.add(f)
        self.db.commit()
        return f


class TestValidName(unittest.TestCase):
    """_valid_name 单一判定：严格字符串相等（trim 后），不要求纯数字。"""

    def test_name_equals_mid_invalid(self):
        self.assertEqual(advertiser_enrich._valid_name("53552", "53552"), "")
        self.assertEqual(advertiser_enrich._valid_name(" 53552 ", "53552"), "")

    def test_non_numeric_same_value_invalid(self):
        # 严格字符串相等：非纯数字但同值也判脏（用户 Q2 口径）
        self.assertEqual(advertiser_enrich._valid_name("Nike", "Nike"), "")

    def test_real_name_valid(self):
        self.assertEqual(advertiser_enrich._valid_name("Advertiser 53552", "53552"),
                         "Advertiser 53552")
        self.assertEqual(advertiser_enrich._valid_name("  Nike  ", "53552"), "Nike")

    def test_empty_invalid(self):
        self.assertEqual(advertiser_enrich._valid_name("", "53552"), "")
        self.assertEqual(advertiser_enrich._valid_name(None, "53552"), "")

    def test_name_valid_when_mid_empty(self):
        # mid 为空时不做相等比较，名称保留
        self.assertEqual(advertiser_enrich._valid_name("Nike", ""), "Nike")


class TestCachedNamesFilter(_DB):
    """缓存表里的 name==mid 污染条目被视为未命中。"""

    def test_polluted_cache_entry_ignored(self):
        self.db.add(ApiAdvertiserName(template_id=RAKUTEN, mid="53552", name="53552"))
        self.db.add(ApiAdvertiserName(template_id=RAKUTEN, mid="88888", name="Real Brand"))
        self.db.commit()
        cached = advertiser_enrich._cached_names(self.db, RAKUTEN, ["53552", "88888"])
        self.assertNotIn("53552", cached)
        self.assertEqual(cached["88888"], "Real Brand")


class TestResolveNamesRejectsSameValue(_DB):
    """补查接口返回 name==mid 时计失败、不写缓存。"""

    class _Resp:
        def __init__(self, payload, status=200):
            self.status_code = status
            self._payload = payload
            self.text = json.dumps(payload)

        def json(self):
            return self._payload

    class _Client:
        calls = []

        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None):
            mid = url.rstrip("/").split("/")[-1]
            TestResolveNamesRejectsSameValue._Client.calls.append(mid)
            if mid == "53552":
                # 上游把 name 也填成了 MID —— 旧逻辑会把它当名称写入
                return TestResolveNamesRejectsSameValue._Resp(
                    {"advertiser": {"id": 53552, "name": "53552"}})
            return TestResolveNamesRejectsSameValue._Resp(
                {"advertiser": {"id": 77777, "name": "True Name"}})

    def test_same_value_from_api_not_resolved(self):
        TestResolveNamesRejectsSameValue._Client.calls = []
        with mock.patch("httpx.AsyncClient", TestResolveNamesRejectsSameValue._Client):
            resolved, stats = asyncio.run(advertiser_enrich.resolve_names(
                ["53552", "77777"], template_code=RAKUTEN,
                effective_token="t", endpoint="https://api.linksynergy.com",
                credential_headers=None, trace=None, db=self.db, timeout_sec=1))
        self.assertNotIn("53552", resolved)
        self.assertEqual(resolved["77777"], "True Name")
        self.assertEqual(stats["advertiser_failed"], 1)
        # 污染 name 不得写入缓存
        names = {r.mid: r.name for r in self.db.query(ApiAdvertiserName).all()}
        self.assertNotIn("53552", names)
        self.assertEqual(names["77777"], "True Name")


class TestMigrationV4200_2(_DB):
    """迁移清空事实表存量 name==id 脏值 + 删除污染缓存。"""

    def test_cleanup_facts_and_cache(self):
        self.db.add(ApiConnection(id=1, owner_id=1, name="C",
                                  template_code=RAKUTEN, status="active"))
        self.db.commit()
        f1 = self._fact("f1", "53552", "53552")     # 脏：名称==ID
        f2 = self._fact("f2", "77777", "True Name")  # 正常：真名
        f3 = self._fact("f3", "88888", " 88888 ")    # 脏：trim 后相等
        self.db.add(ApiAdvertiserName(template_id=RAKUTEN, mid="53552", name="53552"))
        self.db.add(ApiAdvertiserName(template_id=RAKUTEN, mid="77777", name="True Name"))
        self.db.commit()

        with self.engine.begin() as conn:
            note = migrations._migrate_v4200_2(conn)
        self.assertIn("事实表清空 2 行", note)
        self.assertIn("缓存污染删除 1 行", note)

        self.db.expire_all()
        self.assertIsNone(self.db.query(ApiUnifiedFact).filter_by(id=f1.id).one().advertiser_name)
        self.assertIsNone(self.db.query(ApiUnifiedFact).filter_by(id=f3.id).one().advertiser_name)
        self.assertEqual(
            self.db.query(ApiUnifiedFact).filter_by(id=f2.id).one().advertiser_name, "True Name")
        cache = {r.mid: r.name for r in self.db.query(ApiAdvertiserName).all()}
        self.assertNotIn("53552", cache)
        self.assertEqual(cache["77777"], "True Name")

    def test_migration_is_idempotent(self):
        self.db.add(ApiConnection(id=1, owner_id=1, name="C",
                                  template_code=RAKUTEN, status="active"))
        self.db.commit()
        self._fact("f1", "53552", "53552")
        with self.engine.begin() as conn:
            first = migrations._migrate_v4200_2(conn)
        with self.engine.begin() as conn:
            second = migrations._migrate_v4200_2(conn)
        self.assertIn("清空 1 行", first)
        self.assertIn("清空 0 行", second)


class TestBackfillClearsStaleName(_DB):
    """补全端点：补到真名写入；补不到且名称==ID 时清空。"""

    def _seed_conn(self):
        self.db.add(ApiConnection(id=1, owner_id=1, name="C",
                                  template_code=RAKUTEN, status="active",
                                  token_enc="enc-token"))
        self.db.commit()

    def test_clears_when_no_real_name(self):
        self._seed_conn()
        f = self._fact("f1", "53552", "53552")
        self.db.add(ApiAdvertiserName(template_id=RAKUTEN, mid="53552", name="53552"))
        self.db.commit()

        # 直接模拟：resolve 返回空（补查无真名），端点应清空名称列
        async def _fake_resolve(*a, **kw):
            return {}, {"advertiser_cached": 0, "advertiser_failed": 1}
        async def _fake_credential(*a, **kw):
            return "tok", [], "", None

        with mock.patch.object(advertiser_backfill.advertiser_api, "decrypt_token",
                               return_value="tok"), \
             mock.patch.object(advertiser_backfill.advertiser_api, "resolve_credential",
                               new=_fake_credential), \
             mock.patch.object(advertiser_backfill.advertiser_enrich, "resolve_names",
                               new=_fake_resolve):
            stats = asyncio.run(advertiser_backfill.backfill_advertiser_names(
                self.db, 1, limit=100))

        self.assertEqual(stats["cleared"], 1)
        self.assertEqual(stats["resolved"], 0)
        self.assertIsNone(self.db.query(ApiUnifiedFact).filter_by(id=f.id).one().advertiser_name)

    def test_writes_real_name_when_resolved(self):
        self._seed_conn()
        f = self._fact("f1", "53552", "53552")

        async def _fake_resolve(*a, **kw):
            return {"53552": "Advertiser 53552"}, {"advertiser_fetched": 1}
        async def _fake_credential(*a, **kw):
            return "tok", [], "", None

        with mock.patch.object(advertiser_backfill.advertiser_api, "decrypt_token",
                               return_value="tok"), \
             mock.patch.object(advertiser_backfill.advertiser_api, "resolve_credential",
                               new=_fake_credential), \
             mock.patch.object(advertiser_backfill.advertiser_enrich, "resolve_names",
                               new=_fake_resolve):
            stats = asyncio.run(advertiser_backfill.backfill_advertiser_names(
                self.db, 1, limit=100))

        self.assertEqual(stats["resolved"], 1)
        self.assertEqual(stats["cleared"], 0)
        self.assertEqual(self.db.query(ApiUnifiedFact).filter_by(id=f.id).one().advertiser_name,
                         "Advertiser 53552")

    def test_no_change_to_real_name_row(self):
        # 名称已是真名的行不进入待补全集合（_pending_facts 口径）
        self._seed_conn()
        f = self._fact("f1", "53552", "Advertiser 53552")
        pending = advertiser_backfill._pending_facts(self.db, [1], 100)
        self.assertEqual(pending, [])


if __name__ == "__main__":
    unittest.main()
