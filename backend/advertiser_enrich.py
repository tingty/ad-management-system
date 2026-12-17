# -*- coding: utf-8 -*-
"""V4.198 · 广告主数据：Records 补全层（协议驱动）。

职责（都由模板 protocol 声明，业务代码不写死某一家）：
  enrich_advertiser：官方主接口只给广告主 ID（如 Rakuten Events 的 advertiser_id=MID），
      没有名称。按声明用同一 token 反查详情接口（如 /v2/advertisers/{mid}）补名称，
      写入 record 的 name_field 供 ingest 字段映射读取。
      - 持久缓存：api_advertiser_name(template_id, mid) 唯一键；命中不再请求。
      - 失败降级：401/403/网络/解析失败都保留原 MID，绝不写缓存、绝不中断主链路。
      - 脱敏：每次补查走 CallTrace（Authorization 固定 ***），不落凭据到日志/库。
  flat_item：官方扁平单条流水（sku_number/product_name/quantity 在顶层，无 items[]），
      按声明组装成 items[] 让 item.* 字段映射生效，商品子表与报表商品摘要可见。

边界：
  - 本层只做「拿得到就补、拿不到就退」，不改变幂等键、金额、状态与计佣口径。
  - 只在 test_connection / 调度拉取共用链路中调用一次，trace 自动纳入多接口展示。
"""
from __future__ import annotations

import time
from typing import Any, Optional

import httpx
from sqlalchemy.orm import Session

import advertiser_api
import advertiser_protocol
from advertiser_trace import CallTrace
from models import ApiAdvertiserName


def _dig(obj: Any, path: str) -> Any:
    if not path or not isinstance(obj, dict):
        return None
    cur: Any = obj
    for part in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _valid_name(name: Any, mid: Any) -> str:
    """V4.201：广告主名称有效性唯一判定——非空，且 trim 后不得等于广告主ID。

    用户口径（2026-12-17）：严格字符串相等即判脏，不要求是纯数字。
    Rakuten 上一次补查失败曾把 MID 当名称写回，缓存/上游都可能返回 name==mid，
    统一在这里拦一次，杜绝「广告主名称 == 广告主ID」两列同值。
    返回归一后的名称；无效返回空串（调用方据此留空或计失败）。
    """
    n = str(name or "").strip()
    m = str(mid or "").strip()
    if not n or (m and n == m):
        return ""
    return n


def _cached_names(db: Optional[Session], template_code: str,
                  mids: list[str]) -> dict[str, str]:
    """读持久缓存；无 db 时返回空（测试抽屉未落库路径也能补查，只是不缓存）。

    V4.201：过滤 name==mid 的历史污染条目（视为未命中，交给补查重解）。
    """
    if db is None or not mids:
        return {}
    try:
        rows = db.query(ApiAdvertiserName).filter(
            ApiAdvertiserName.template_id == template_code,
            ApiAdvertiserName.mid.in_(mids)).all()
        out: dict[str, str] = {}
        for r in rows:
            name = _valid_name(r.name, r.mid)
            if name:
                out[str(r.mid)] = name
        return out
    except Exception:
        return {}


def _save_name(db: Optional[Session], template_code: str, mid: str,
               name: str, source: str = "api") -> None:
    # V4.201：拒绝把 MID 当名称写进缓存，避免污染持久层反复命中。
    name = _valid_name(name, mid)
    if db is None or not name:
        return
    try:
        row = db.query(ApiAdvertiserName).filter_by(
            template_id=template_code, mid=mid).first()
        if row is None:
            db.add(ApiAdvertiserName(template_id=template_code, mid=mid,
                                     name=name, source=source))
        else:
            row.name = name
            row.source = source
        db.commit()
    except Exception:
        # 缓存写入失败不影响主链路；回滚避免脏事务污染后续落库。
        try:
            db.rollback()
        except Exception:
            pass


def _flat_items(record: dict) -> list[dict]:
    """从 Rakuten 扁平流水组装单商品 items[]；保留原始 key 供 items[].xxx 映射读取。

    注意：item 子对象必须保留上游原始字段名（sku_number/product_name/sale_amount/
    commissions/quantity），因为字段映射 seed 的 source 是 items[].sku_number 等；
    目标列名（sku/item_name/...）由 ingest 的 item.* 映射负责转换，不在本层重命名。
    """
    keys = ("sku_number", "product_name", "quantity", "sale_amount", "commissions")
    item = {k: record[k] for k in keys if record.get(k) is not None}
    return [item] if item else []


async def resolve_names(mids: list[str], *, template_code: str,
                        effective_token: str, endpoint: str,
                        credential_headers: Optional[dict], trace: Optional[CallTrace],
                        db: Optional[Session], timeout_sec: float) -> tuple[dict[str, str], dict]:
    """按模板协议把一组广告主 ID 解析为名称（带持久缓存），返回 (resolved, stats)。

    - resolved 只含真实补查到的名称，ID→名称一一对应；未解析的 MID 不进 resolved。
    - V4.200：本函数不再把 MID 当名称兜底，未命中即缺名称，由调用方决定展示为空。
    - 供 enrich_records（增量拉取）与补全端点（历史回填）共用，逻辑单一来源。
    """
    tpl = advertiser_api.template_by_code(template_code) or {}
    proto = tpl.get("protocol") or {}
    cfg = proto.get("enrich_advertiser") or {}
    stats = {"advertiser_cached": 0, "advertiser_fetched": 0, "advertiser_failed": 0}

    mid_order: list[str] = []
    for mid in mids:
        mid = str(mid or "").strip()
        if mid and mid not in mid_order:
            mid_order.append(mid)
    if not cfg or not mid_order:
        return {}, stats

    cached = _cached_names(db, template_code, mid_order)
    pending = [m for m in mid_order if m not in cached]
    stats["advertiser_cached"] = len(cached)
    resolved = dict(cached)

    base = (endpoint or "").strip() or (tpl.get("default_endpoint") or "").rstrip("/")
    path_tpl = str(cfg.get("endpoint_path") or "v2/advertisers/{mid}")
    name_path = str(cfg.get("name_path") or "advertiser.name")
    label = str(cfg.get("label") or "广告主名称补查")

    headers = {"Content-Type": "application/json"}
    if effective_token:
        headers["Authorization"] = f"Bearer {effective_token}"
    if credential_headers:
        headers.update(credential_headers)

    for mid in pending:
        url = base.rstrip("/") + "/" + path_tpl.replace("{mid}", mid).lstrip("/")
        started = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=timeout_sec, follow_redirects=False) as c:
                resp = await c.get(url, headers=headers)
            if trace is not None:
                trace.add_response(resp, label=f"{label} / {mid}", kind="enrich",
                                   started=started, method="GET")
            if resp.status_code >= 400:
                stats["advertiser_failed"] += 1
                continue
            body = resp.json()
            name = _dig(body, name_path)
            if name is None and isinstance(body, dict):
                # /v2/advertisers 列表型返回兜底：advertisers[].{id,name}
                for adv in (body.get("advertisers") or []):
                    if isinstance(adv, dict) and str(adv.get("id") or "") == mid:
                        name = adv.get("name")
                        break
            # V4.201：补查返回的 name 若等于 MID（上游 name 字段是数字 / 兜底取到 id），
            # 视为未解析到真实名称，计失败、不写缓存，避免 ID 冒充名称。
            name = _valid_name(name, mid)
            if not name:
                stats["advertiser_failed"] += 1
                continue
            resolved[mid] = name
            stats["advertiser_fetched"] += 1
            _save_name(db, template_code, mid, name)
        except Exception as exc:
            stats["advertiser_failed"] += 1
            if trace is not None:
                trace.add(label=f"{label} / {mid}", kind="enrich", method="GET",
                          url=url, headers=headers, status="failed",
                          error=f"补查失败已留空：{type(exc).__name__}",
                          duration_ms=int((time.monotonic() - started) * 1000))

    if trace is not None:
        trace.add_info("广告主名称补全统计", {
            "去重广告主ID 数": len(mid_order), "缓存命中": stats["advertiser_cached"],
            "接口补查成功": stats["advertiser_fetched"],
            "补查失败留空": stats["advertiser_failed"],
        }, kind="enrich")
    return resolved, stats


async def enrich_records(records: list[dict], *, template_code: str,
                         effective_token: str, endpoint: str,
                         credential_headers: Optional[dict], trace: Optional[CallTrace],
                         db: Optional[Session], timeout_sec: float,
                         secrets: Optional[list[str]] = None) -> dict:
    """按模板协议补全 records，返回 {enriched: list[dict], stats: dict}。

    输入 records 是协议层已解析、已脱敏的记录；本层只增量回写字段，不替换记录对象。
    V4.200：广告主ID 与名称拆列——ID 由字段映射写到 fact.advertiser_id；本层只补
    advertiser_name，补查不到就留空，绝不再把 MID 写进名称列。
    """
    tpl = advertiser_api.template_by_code(template_code) or {}
    proto = tpl.get("protocol") or {}
    cfg = proto.get("enrich_advertiser") or {}
    stats = {"advertiser_cached": 0, "advertiser_fetched": 0,
             "advertiser_failed": 0, "items_assembled": 0}

    # ---- 商品子表组装（flat_item）：幂等，已有 items[] 不覆盖 ----
    if proto.get("flat_item"):
        for r in records:
            if isinstance(r, dict) and not r.get("items"):
                built = _flat_items(r)
                if built:
                    r["items"] = built
                    stats["items_assembled"] += 1

    # ---- 广告主名称补查 ----
    id_field = str(cfg.get("id_field") or "")
    name_field = str(cfg.get("name_field") or "advertiser_name")
    if not cfg or not id_field or not records:
        return {"enriched": records, "stats": stats}

    mid_order = []
    for r in records:
        if not isinstance(r, dict):
            continue
        mid = str(r.get(id_field) or "").strip()
        if mid and mid not in mid_order:
            mid_order.append(mid)
    if not mid_order:
        return {"enriched": records, "stats": stats}

    resolved, name_stats = await resolve_names(
        mid_order, template_code=template_code, effective_token=effective_token,
        endpoint=endpoint, credential_headers=credential_headers,
        trace=trace, db=db, timeout_sec=timeout_sec)
    for key in ("advertiser_cached", "advertiser_fetched", "advertiser_failed"):
        stats[key] = name_stats.get(key, 0)

    # 回写 record：命中名称写 name_field；未命中清空（ID 仍在 id_field，独立落列）
    for r in records:
        if not isinstance(r, dict):
            continue
        mid = str(r.get(id_field) or "").strip()
        if not mid:
            continue
        resolved_name = resolved.get(mid)
        if resolved_name:
            r[name_field] = resolved_name
        else:
            # V4.200：失败不再写 MID 兜底，名称留空，ID/名称彻底拆开。
            r[name_field] = ""

    return {"enriched": records, "stats": stats}
