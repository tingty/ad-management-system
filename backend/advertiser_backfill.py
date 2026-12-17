# -*- coding: utf-8 -*-
"""V4.200 · 广告主数据：历史「有广告主ID、无广告主名称」补全（只读 + 受控回写）。

背景：V4.198 之前 Rakuten 主接口只给 advertiser_id(MID)，补查失败时 MID 被写进
advertiser_name；V4.200 把 ID / 名称拆成两列，历史行名称可能为空或干脆是 MID 本身。
本模块按连接里已加密存储的凭据（不接收、不落日志、不回显 token）反查名称接口，
把真实名称回填到 advertiser_name，并复用 advertiser_enrich 的持久缓存。

边界：
  - 只补 advertiser_name；不动 advertiser_id / 金额 / 状态 / 幂等键；
  - 只处理 owner 名下的连接，owner 隔离；
  - 补查不到就保留原值，绝不把 MID 再写进名称列；
  - 每个连接独立 try，单连接失败不影响其他连接；
  - 凭据只在内存中使用，trace / 返回值 / 日志均不含 token。
"""
from __future__ import annotations

from typing import Optional

from sqlalchemy import text
from sqlalchemy.orm import Session

import advertiser_api
import advertiser_enrich
from advertiser_trace import CallTrace
from models import ApiConnection, ApiUnifiedFact


def owned_connection_ids(db: Session, owner_id: int) -> list[int]:
    return list(db.execute(
        text("SELECT id FROM api_connection WHERE owner_id=:o"), {"o": owner_id}
    ).scalars().all())


def preview(db: Session, owner_id: int, *, limit: int = 2000) -> dict:
    """只读预览待补全行，按模板分组（不触发任何上游请求）。"""
    facts = _pending_facts(db, owned_connection_ids(db, owner_id), limit)
    by_tpl: dict[str, int] = {}
    for f in facts:
        by_tpl[f["template_id"]] = by_tpl.get(f["template_id"], 0) + 1
    return {"pending": len(facts), "by_template": by_tpl, "capped_at": limit}


def _pending_facts(db: Session, owner_ids: list[int], limit: int) -> list[dict]:
    """按 (模板, 连接) 维度取待补全事实行：有 ID 且名称为空，或名称恰为 MID（历史降级）。

    只选参与名称补查的模板（protocol.enrich_advertiser）；其余模板名称来自主接口，无需补。
    """
    if not owner_ids:
        return []
    rows = db.execute(
        text("""SELECT f.id, f.connection_id, f.template_id, f.advertiser_id, f.advertiser_name,
                       c.token_enc, c.endpoint
                FROM api_unified_fact f
                JOIN api_connection c ON c.id=f.connection_id
                WHERE c.owner_id IN :ids
                  AND f.advertiser_id IS NOT NULL AND f.advertiser_id <> ''
                  AND (f.advertiser_name IS NULL OR f.advertiser_name=''
                       OR f.advertiser_name=f.advertiser_id)
                ORDER BY f.id LIMIT :lim""").bindparams(
            __import__("sqlalchemy").bindparam("ids", expanding=True)),
        {"ids": owner_ids, "lim": limit},
    ).mappings().all()
    out = []
    for r in rows:
        tpl = advertiser_api.template_by_code(r["template_id"] or "") or {}
        proto = tpl.get("protocol") or {}
        if not proto.get("enrich_advertiser"):
            continue  # 无名称补查能力的模板不臆造名称
        out.append({
            "id": r["id"], "connection_id": r["connection_id"],
            "template_id": r["template_id"], "mid": str(r["advertiser_id"]),
            "token_enc": r["token_enc"] or "", "endpoint": r["endpoint"] or "",
        })
    return out


async def backfill_advertiser_names(db: Session, owner_id: int, *,
                                    limit: int = 500,
                                    timeout_sec: float = 15.0) -> dict:
    """对 owner 名下历史「有ID无名称」行按连接凭据反查补名，返回脱敏统计。

    limit 限制单次处理行数，防止一次拉起过多补查请求；可重复执行，已补的行不再命中。
    """
    limit = max(1, min(int(limit or 500), 2000))
    facts = _pending_facts(db, owned_connection_ids(db, owner_id), limit)
    stats = {"scanned": len(facts), "connections": 0, "resolved": 0,
             "cleared": 0, "already_cached": 0, "failed": 0,
             "no_credential": 0, "errors": []}

    if not facts:
        return stats

    # 按 connection 分组，分组内去重 MID：一次凭据交换 + 批量反查 + 一次写回。
    by_conn: dict[int, dict] = {}
    for f in facts:
        g = by_conn.setdefault(f["connection_id"], {
            "template_id": f["template_id"], "token_enc": f["token_enc"],
            "endpoint": f["endpoint"], "mids": [], "fact_ids": [],
        })
        if f["mid"] not in g["mids"]:
            g["mids"].append(f["mid"])
        g["fact_ids"].append(f["id"])
    stats["connections"] = len(by_conn)

    for conn_id, group in by_conn.items():
        template_code = group["template_id"]
        try:
            token = advertiser_api.decrypt_token(group["token_enc"])
            if not token:
                stats["no_credential"] += 1
                continue
            trace = CallTrace([token])
            effective_token, secrets, _note, cred_headers = await advertiser_api.resolve_credential(
                template_code, token, timeout_sec=timeout_sec, trace=trace)
            trace.add_secrets(secrets)
            resolved, rstats = await advertiser_enrich.resolve_names(
                group["mids"], template_code=template_code,
                effective_token=effective_token, endpoint=group["endpoint"],
                credential_headers=cred_headers, trace=trace, db=db,
                timeout_sec=timeout_sec)
            stats["already_cached"] += int(rstats.get("advertiser_cached", 0))
            stats["failed"] += int(rstats.get("advertiser_failed", 0))
            # V4.201：扫描到的都是「名称为空 / 名称==ID」的存量行。
            # 补到真名 → 写入；补不到（含接口返回同名被 resolve_names 拦下）
            # → 若当前名称恰为 MID，清空为 None，让报表显示 —，彻底消除两列同值。
            touched = False
            for fid in group["fact_ids"]:
                fact = db.query(ApiUnifiedFact).filter_by(id=fid).first()
                if not fact:
                    continue
                mid = str(fact.advertiser_id or "").strip()
                name = advertiser_enrich._valid_name(resolved.get(mid), mid)
                current = str(fact.advertiser_name or "").strip()
                if name:
                    if name != current:
                        fact.advertiser_name = name
                        stats["resolved"] += 1
                        touched = True
                elif current and mid and current == mid:
                    fact.advertiser_name = None
                    stats["cleared"] += 1
                    touched = True
            if touched:
                db.commit()
        except Exception as exc:
            stats["failed"] += 1
            stats["errors"].append(f"连接 {conn_id}：{type(exc).__name__}")
            try:
                db.rollback()
            except Exception:
                pass
    return stats
