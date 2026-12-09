# -*- coding: utf-8 -*-
"""V4.191 · 无 CID 模板（Impact/PartnerStack/Rakuten）编辑保存空 cid 报 400 修复专项。

根因：PATCH 更新连接曾硬编码要求 cid 非空，而创建链路按模板 requires_cid() 判断，
两处口径不一致。Impact 模板未声明 cid，创建成功但编辑保存（前端提交空 cid）即报 400。

覆盖：
1. 各模板 requires_cid 声明（CJ/Awin 必填，Impact/PartnerStack/Rakuten 不必填）；
2. PATCH 路由真实行为：无 CID 模板提交空 cid 放行且落空串、需 CID 模板仍强制；
3. 前端 saveEdit 按模板声明决定是否提交 cid 字段；
4. 前端 cidRequired 校验仍只覆盖需 CID 模板。
"""
import asyncio
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class _IsolatedDB(unittest.TestCase):
    def setUp(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        import migrations
        import models  # noqa: F401

        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        os.unlink(self.tmp.name)
        self.engine = create_engine(
            "sqlite:///" + self.tmp.name,
            connect_args={"check_same_thread": False}, future=True)
        self.Session = sessionmaker(bind=self.engine, future=True)
        models.Base.metadata.create_all(bind=self.engine)
        with self.engine.begin() as conn:
            from migrations import MIGRATIONS
            for version, _, fn in MIGRATIONS:
                fn(conn)

    def tearDown(self):
        self.engine.dispose()
        if os.path.exists(self.tmp.name):
            os.unlink(self.tmp.name)

    def _make_connection(self, template_code, cid=""):
        from models import ApiConnection
        from datetime import datetime
        with self.Session() as db:
            r = ApiConnection(
                owner_id=1, name="t", template_code=template_code,
                cid=cid, endpoint="", token_enc="x", token_mask="x",
                status="draft", created_at=datetime.utcnow(),
                updated_at=datetime.utcnow(), config_updated_at=datetime.utcnow())
            db.add(r); db.commit(); db.refresh(r)
            return r.id


class TestRequiresCidContract(unittest.TestCase):
    def test_template_cid_declaration(self):
        import advertiser_api as a
        self.assertTrue(a.requires_cid("cj_publisher_commissions"))
        self.assertTrue(a.requires_cid("awin_publisher_transactions"))
        self.assertFalse(a.requires_cid("impact_agency"))
        self.assertFalse(a.requires_cid("partnerstack"))
        self.assertFalse(a.requires_cid("rakuten_advertising"))


class TestPatchConnectionCid(_IsolatedDB):
    def setUp(self):
        super().setUp()
        import routers
        self.routers = routers
        from fastapi import HTTPException
        self.HTTPException = HTTPException
        from schemas import ApiConnectionUpdate
        self.ApiConnectionUpdate = ApiConnectionUpdate

        class U:
            id = 1
        self.user = U()

    def _patch(self, cid_row_id, payload):
        with self.Session() as db:
            return asyncio.run(self.routers.api_advertiser_connection_update(
                cid=cid_row_id, body=payload, db=db, user=self.user))

    def test_impact_empty_cid_allowed(self):
        rid = self._make_connection("impact_agency", cid="")
        out = self._patch(rid, self.ApiConnectionUpdate(cid=""))
        self.assertEqual(out["cid"], "")

    def test_partnerstack_empty_cid_allowed(self):
        rid = self._make_connection("partnerstack", cid="")
        out = self._patch(rid, self.ApiConnectionUpdate(cid=""))
        self.assertEqual(out["cid"], "")

    def test_rakuten_empty_cid_allowed(self):
        rid = self._make_connection("rakuten_advertising", cid="")
        out = self._patch(rid, self.ApiConnectionUpdate(cid=""))
        self.assertEqual(out["cid"], "")

    def test_impact_nonempty_cid_still_stored(self):
        rid = self._make_connection("impact_agency", cid="")
        out = self._patch(rid, self.ApiConnectionUpdate(cid=" SomeID "))
        self.assertEqual(out["cid"], "SomeID")

    def test_cj_empty_cid_still_rejected(self):
        rid = self._make_connection("cj_publisher_commissions", cid="123")
        with self.assertRaises(self.HTTPException) as ctx:
            self._patch(rid, self.ApiConnectionUpdate(cid=""))
        self.assertEqual(ctx.exception.status_code, 400)

    def test_cj_nonempty_cid_stored(self):
        rid = self._make_connection("cj_publisher_commissions", cid="123")
        out = self._patch(rid, self.ApiConnectionUpdate(cid="456"))
        self.assertEqual(out["cid"], "456")

    def test_omitted_cid_does_not_clear(self):
        rid = self._make_connection("cj_publisher_commissions", cid="123")
        out = self._patch(rid, self.ApiConnectionUpdate(name="renamed"))
        self.assertEqual(out["cid"], "123")
        self.assertEqual(out["name"], "renamed")


class TestFrontendContract(unittest.TestCase):
    def test_backend_uses_requires_cid(self):
        src = _read("backend/routers.py")
        self.assertIn("elif advertiser_api.requires_cid(r.template_code):", src)
        # 不应再有无条件拒绝空 cid 的旧逻辑
        self.assertNotIn(
            'if not v:\n            raise HTTPException(400, "CID 不能为空")', src)

    def test_frontend_save_edit_condition(self):
        src = _read("frontend/src/pages/AdvertiserApi.tsx")
        self.assertIn("if (cidRequired(editingTemplate)) payload.cid = editForm.cid.trim()", src)
        # payload 初始化不得再无条件塞 cid
        self.assertNotIn(
            "name: editForm.name.trim(), cid: editForm.cid.trim(), endpoint: editForm.endpoint.trim(),",
            src)

    def test_frontend_cid_required_uses_template_field(self):
        src = _read("frontend/src/pages/AdvertiserApi.tsx")
        self.assertIn(
            "const cidRequired = (code: string) => hasField(code, 'cid') && cidField(code)?.required !== false",
            src)


if __name__ == "__main__":
    unittest.main()
