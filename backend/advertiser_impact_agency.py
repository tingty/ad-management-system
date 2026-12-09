# -*- coding: utf-8 -*-
"""V4.193 · Impact Agency 单一模板双报表引擎（自动适配）。

官方链路：
  1. GET /{Agencies|Mediapartners}/{SID}/ReportExport/{ReportId} → QUEUED + QueuedUri；
  2. GET /{...}/Jobs/{JobId} 轮询至 COMPLETED；
  3. GET /{...}/Jobs/{JobId}/Download?Mode=Stream 拿 CSV/JSON 结果；
  4. Jobs 无权限时回退同步 /Reports/{ReportId}（Page/PageSize）。

V4.193 改造（用户确认口径）：
  - 订单级报表 Advanced Action Listing（Partner: mp_action_listing_sku）提供
    Action_Id / Campaign / Action_Date / Status / Sale_Amount / Payout /
    SubId1..3 / SharedId / Oid，作为「归因到本账号的推广转化」证据；
  - 商品级报表 Action SKU Listing（Partner: mp_action_sku_listing）提供
    ActionId / SKU / ItemName / Category / Quantity / SaleAmount / Earnings，
    按 ActionId 关联到订单级记录；一条 Action 一行，商品进 items 子表；
  - Oid 为空时以 ActionId 作为订单号，原始 Oid 保留到 ext，绝不伪造品牌订单号；
  - Actions/Items 接口实测 403，本模块不依赖它；如未来开通权限可另行接入。

契约：fetch_window() 返回与 advertiser_api.test_connection 完全相同的 envelope，
调度层无需改动。所有 Account SID / Auth Token 只用于 HTTP Basic 与 URL path，
响应和滑窗展示前统一脱敏；本模块不写库、不落日志、不保存凭据。
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

import httpx

import advertiser_api
import advertiser_protocol

TEMPLATE_CODE = "impact_agency"
ACCOUNT_PATHS = ("Agencies", "Mediapartners")
# 订单级报表：Agency 沿用既有报表；Partner 切到含 SubId/SharedId 的 Advanced Action Listing。
REPORT_IDS = {
    "Agencies": "agency_action_listing",
    "Mediapartners": "mp_action_listing_sku",
}
# 商品级报表：Partner 官方 API 实测可访问；Agency 同名报表不可用时如实跳过，不伪装有商品数据。
SKU_REPORT_IDS = {
    "Agencies": "agency_action_sku_listing",
    "Mediapartners": "mp_action_sku_listing",
}
JOB_TERMINAL_OK = {"COMPLETED"}
JOB_TERMINAL_BAD = {"FAILED", "ERROR", "CANCELLED", "CANCELED", "ABANDONED"}
CSV_FORMAT = "CSV"
DEFAULT_PAGE_SIZE = 20000
DEFAULT_MAX_POLLS = 30
DEFAULT_POLL_INTERVAL_SEC = 2.0
DEFAULT_MAX_PAGES = 100


def _credential(token: str) -> tuple[str, str]:
    """拆出 HTTP Basic 用户名/密码；兼容未带前缀的历史 basic: 组合串。"""
    raw = (token or "").strip()
    if raw.startswith("basic:"):
        raw = raw[len("basic:"):]
    pieces = raw.split("|", 1) if "|" in raw else raw.split(":", 1)
    if len(pieces) != 2:
        raise ValueError("Impact 凭据格式应为 basic:SID|Auth Token")
    sid, secret = pieces[0].strip(), pieces[1].strip()
    if not sid or not secret:
        raise ValueError("Impact 凭据含空字段：SID / Auth Token")
    return sid, secret


def _date_params(since: str, before: str) -> dict:
    """Revenue 报表日期为包含两端的北京自然日，before 是 exclusive 边界需减一天。"""
    return {
        "START_DATE": advertiser_protocol._date_value(
            since, "date_only", exclusive=False),
        "END_DATE": advertiser_protocol._date_value(
            before, "date_only", exclusive=True),
    }


def _parse_csv(text: str) -> list[dict]:
    """解析 ReportExport 下载文件；支持 BOM 与列名前后空格，空行跳过。"""
    if not text or not text.strip():
        return []
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    records: list[dict] = []
    for row in reader:
        if not isinstance(row, dict):
            continue
        clean = {
            str(k).strip(): ("" if v is None else v)
            for k, v in row.items() if k is not None
        }
        if not any(str(v).strip() for v in clean.values()):
            continue
        records.append(clean)
    return records


def _parse_json_records(body: Any) -> tuple[list[dict], int, int]:
    """解析同步 /Reports 响应：Records 数组 + @total/@numpages 元数据。"""
    if isinstance(body, list):
        rows = [r for r in body if isinstance(r, dict)]
        return rows, len(rows), 1
    if not isinstance(body, dict):
        return [], 0, 1
    rows = [r for r in (body.get("Records") or []) if isinstance(r, dict)]
    try:
        total = int(body.get("@total") or len(rows))
    except (TypeError, ValueError):
        total = len(rows)
    try:
        pages = int(body.get("@numpages") or 1)
    except (TypeError, ValueError):
        pages = 1
    return rows, total, max(1, pages)


def _job_id(queued_uri: str) -> str:
    return str(queued_uri or "").rstrip("/").split("/")[-1].strip()


def _as_json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except Exception:
        return None


def _first(row: dict, *keys: str) -> str:
    """不同报表列名（mp_action_listing_fast / Advanced / SKU）归一到同一取值。"""
    for key in keys:
        value = row.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _utc_datetime(value: str) -> str:
    """把带时区的 Action_Date 归一成 naive UTC，供 event_at_utc 精确排序。"""
    if not value:
        return ""
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return ""
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.isoformat()


def _dec(value: str) -> Decimal:
    try:
        return Decimal(str(value or "0"))
    except (InvalidOperation, ValueError):
        return Decimal(0)


def _order_record(row: dict) -> dict:
    """订单级报表行 → 统一字段映射契约（只输出已登记字段，避免覆盖告警）。"""
    action_id = _first(row, "action_id", "Action_Id", "ActionId", "Id")
    raw_oid = _first(row, "OID", "Oid", "oid")
    value = {
        "action_id": action_id,
        "Campaign": _first(row, "Campaign", "campaign"),
        "action_date": _first(row, "action_date", "Action_Date", "EventDate"),
        "Status": _first(row, "Status", "ActionStatus", "state"),
        "action_tracker": _first(row, "action_tracker", "Event_Type", "ActionTracker"),
        "sale_amount": _first(row, "sale_amount", "Sale_Amount", "Amount"),
        "Payout": _first(row, "Payout", "Earnings"),
        "OID": raw_oid or action_id,
        "raw_oid": raw_oid,
        "Tax": _first(row, "Tax", "VAT"),
        "promo_code": _first(row, "promo_code", "Promo_Code"),
        "Subid1": _first(row, "Subid1", "SubId1"),
        "Subid2": _first(row, "Subid2", "SubId2"),
        "Subid3": _first(row, "Subid3", "SubId3"),
        "Sharedid": _first(row, "Sharedid", "SharedId"),
        "status_detail": _first(row, "status_detail", "Notes"),
        "Referral_Date": _first(row, "Referral_Date", "ReferralDate"),
        "Locking_Date": _first(row, "Locking_Date", "LockingDate"),
        "event_at_utc": _utc_datetime(_first(row, "action_date", "Action_Date", "EventDate")),
    }
    return value


def _sku_item(row: dict) -> dict:
    return {
        "ActionId": _first(row, "ActionId", "Action_Id", "action_id"),
        "Sku": _first(row, "SKU", "Sku"),
        "ItemName": _first(row, "ItemName", "Item_Name"),
        "Category": _first(row, "Category", "CategoryList"),
        "Quantity": _first(row, "Quantity"),
        "SaleAmount": _first(row, "SaleAmount", "Sale_Amount"),
        "Earnings": _first(row, "Earnings", "Payout"),
        "OriginalSaleAmount": _first(row, "OriginalSaleAmount"),
        "PayableStatus": _first(row, "PayableStatus"),
        "PromoCode": _first(row, "PromoCode", "Promo_Code"),
    }


def _merge_reports(order_rows: list[dict], sku_rows: list[dict]) -> tuple[list[dict], dict]:
    """按 ActionId 合并订单与商品；一条 Action 输出一条记录，不重复计费/计数。"""
    merged: dict[str, dict] = {}
    for row in order_rows:
        record = _order_record(row)
        if record["action_id"]:
            merged.setdefault(record["action_id"], record)
    unmatched = 0
    for row in sku_rows:
        item = _sku_item(row)
        record = merged.get(item["ActionId"])
        if not record:
            unmatched += 1
            continue
        record.setdefault("items", []).append(item)
    sku_count = 0
    covered_actions = 0
    for record in merged.values():
        items = record.get("items") or []
        if not items:
            continue
        covered_actions += 1
        sku_count += len(items)
        record["product_names"] = "；".join(
            dict.fromkeys(i["ItemName"] for i in items if i["ItemName"]))[:1000]
        record["sku_summary"] = "、".join(
            dict.fromkeys(i["Sku"] for i in items if i["Sku"]))[:500]
        record["item_count"] = len(items)
        record["item_sale_amount"] = str(sum((_dec(i["SaleAmount"]) for i in items), Decimal(0)))
        record["item_commission"] = str(sum((_dec(i["Earnings"]) for i in items), Decimal(0)))
        record["order_completion_time"] = record["action_date"]
        evidence = [x for x in (record["Campaign"], record["Subid1"],
                                record["Sharedid"]) if x]
        record["promotion_evidence"] = " | ".join(evidence)[:1000]
    return list(merged.values()), {
        "order_count": len(merged), "sku_row_count": len(sku_rows),
        "matched_sku_rows": sku_count, "unmatched_sku_rows": unmatched,
        "covered_actions": covered_actions,
        "product_coverage": round(covered_actions / len(merged), 4) if merged else 0.0,
    }


async def _async_export(
    client: httpx.AsyncClient, *, base: str, sid: str, account: str,
    report_id: str, date_params: dict, notes: list[str],
    poll_interval: float, max_polls: int,
) -> Optional[dict]:
    """尝试一条路径的异步导出；不可用返回 None（原因写入 notes），不抛异常。"""
    export_url = f"{base}/{account}/{sid}/ReportExport/{report_id}"
    params = {"ResultFormat": CSV_FORMAT, **date_params}
    try:
        r = await client.get(export_url, params=params,
                             headers={"Accept": "application/json"})
    except httpx.HTTPError as exc:
        notes.append(f"{account} ReportExport 网络失败：{type(exc).__name__}")
        return None
    if r.status_code in (401, 403):
        notes.append(f"{account} ReportExport 无权限（HTTP {r.status_code}）")
        return None
    if r.status_code >= 400:
        notes.append(f"{account} ReportExport HTTP {r.status_code}")
        return None
    handle = _as_json(r)
    if not isinstance(handle, dict):
        notes.append(f"{account} ReportExport 返回不是 JSON")
        return None
    status = str(handle.get("Status") or "").upper()
    if status == "ERROR" or not handle.get("QueuedUri"):
        notes.append(f"{account} ReportExport 拒绝："
                     f"{str(handle.get('Message') or '无 QueuedUri')[:160]}")
        return None

    job_id = _job_id(handle.get("QueuedUri"))
    if not job_id:
        notes.append(f"{account} ReportExport 未返回有效 JobId")
        return None
    job_url = f"{base}/{account}/{sid}/Jobs/{job_id}"
    for _ in range(max(1, max_polls)):
        try:
            jr = await client.get(job_url, headers={"Accept": "application/json"})
        except httpx.HTTPError as exc:
            notes.append(f"{account} Jobs 轮询网络失败：{type(exc).__name__}")
            return None
        if jr.status_code in (401, 403):
            notes.append(f"{account} Jobs 无权限（HTTP {jr.status_code}），"
                         "导出任务已排队但无法轮询/下载，回退同步报表")
            return None
        if jr.status_code >= 400:
            notes.append(f"{account} Jobs HTTP {jr.status_code}")
            return None
        job = _as_json(jr)
        state = str((job or {}).get("Status") or "").upper()
        if state in JOB_TERMINAL_BAD:
            notes.append(f"{account} Job {job_id} 终态 {state}："
                         f"{str((job or {}).get('StatusMessage') or '')[:160]}")
            return None
        if state in JOB_TERMINAL_OK:
            try:
                dr = await client.get(
                    f"{job_url}/Download", params={"Mode": "Stream"},
                    headers={"Accept": "*/*"})
            except httpx.HTTPError as exc:
                notes.append(f"{account} Job 下载网络失败：{type(exc).__name__}")
                return None
            if dr.status_code >= 400:
                notes.append(f"{account} Job 下载 HTTP {dr.status_code}")
                return None
            downloaded = _as_json(dr)
            if isinstance(downloaded, dict) and "Status" in downloaded:
                notes.append(f"{account} Job 尚未产出文件："
                             f"{str(downloaded.get('Status'))[:40]}")
                return None
            records = _parse_csv(dr.text)
            return {
                "records": records, "mode": "async_export", "account": account,
                "report_id": report_id, "job_id": job_id,
                "request_url": export_url, "response_sample": handle,
            }
        await asyncio.sleep(max(0.0, poll_interval))
    notes.append(f"{account} Job {job_id} 轮询超时（{max_polls} 次）")
    return None


async def _sync_report(
    client: httpx.AsyncClient, *, base: str, sid: str, account: str,
    report_id: str, date_params: dict, notes: list[str], max_pages: int,
) -> Optional[dict]:
    """异步链路不可用时的同步回退：按 Page/PageSize 拉完整 Records。"""
    url = f"{base}/{account}/{sid}/Reports/{report_id}"
    records: list[dict] = []
    seen_pages = 0
    for page in range(1, max(1, max_pages) + 1):
        params = {**date_params, "PageSize": DEFAULT_PAGE_SIZE, "Page": page}
        try:
            r = await client.get(url, params=params,
                                 headers={"Accept": "application/json"})
        except httpx.HTTPError as exc:
            notes.append(f"{account} 同步报表网络失败：{type(exc).__name__}")
            return None
        if r.status_code in (401, 403):
            notes.append(f"{account} 同步报表无权限（HTTP {r.status_code}）")
            return None
        if r.status_code >= 400:
            notes.append(f"{account} 同步报表 HTTP {r.status_code}")
            return None
        body = _as_json(r)
        rows, _, num_pages = _parse_json_records(body)
        records.extend(rows)
        seen_pages = page
        if page >= num_pages or not rows:
            break
    if not records and seen_pages == 0:
        return None
    return {
        "records": records, "mode": "sync_report", "account": account,
        "report_id": report_id, "job_id": "",
        "request_url": url, "response_sample": {"@total": len(records), "Pages": seen_pages},
    }


async def _fetch_report(client, *, base: str, sid: str, report_ids: dict,
                        date_params: dict, notes: list[str], label: str,
                        poll_interval: float, max_polls: int,
                        max_pages: int) -> Optional[dict]:
    """一条报表（订单级或商品级）：Agency 优先、Partner 回退，异步优先、同步兜底。"""
    for account in ACCOUNT_PATHS:
        result = await _async_export(
            client, base=base, sid=sid, account=account,
            report_id=report_ids[account], date_params=date_params, notes=notes,
            poll_interval=poll_interval, max_polls=max_polls)
        if result:
            return result
    for account in ACCOUNT_PATHS:
        result = await _sync_report(
            client, base=base, sid=sid, account=account,
            report_id=report_ids[account], date_params=date_params,
            notes=notes, max_pages=max_pages)
        if result:
            return result
    notes.append(f"{label} 在 Agency / Partner 路径均不可用")
    return None


async def fetch_window(*, template_code: str, endpoint: str, token: str,
                       since_event_date: str, before_event_date: str,
                       timeout_sec: float = 20.0, full_records: bool = False,
                       poll_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC,
                       max_polls: int = DEFAULT_MAX_POLLS,
                       max_pages: int = DEFAULT_MAX_PAGES) -> dict:
    """完整拉取一个窗口：订单级 + 商品级双报表，按 ActionId 合并后返回统一 envelope。"""
    tpl = advertiser_api.template_by_code(template_code) or {}
    base = (endpoint or "").strip() or str(tpl.get("default_endpoint") or "").rstrip("/")

    def _env(**kwargs) -> dict:
        kwargs.setdefault("window_since", since_event_date)
        kwargs.setdefault("window_before", before_event_date)
        kwargs.setdefault("record_object", tpl.get("record_object") or "Action")
        kwargs.setdefault("request_method", "GET")
        return advertiser_api._test_envelope(**kwargs)

    if not base.startswith("https://"):
        return _env(ok=False, error="Endpoint 必须是 HTTPS 地址", count=0, http_code=0,
                    url=base)
    try:
        sid, secret = _credential(token)
    except ValueError as exc:
        return _env(ok=False, error=str(exc), count=0, http_code=0, url=base)

    secrets = [x for x in (token, sid, secret) if x]
    notes: list[str] = []
    date_params = _date_params(since_event_date, before_event_date)
    try:
        async with httpx.AsyncClient(
                timeout=timeout_sec, follow_redirects=False,
                auth=(sid, secret)) as client:
            primary = await _fetch_report(
                client, base=base, sid=sid, report_ids=REPORT_IDS,
                date_params=date_params, notes=notes, label="订单级报表",
                poll_interval=poll_interval_sec, max_polls=max_polls, max_pages=max_pages)
            sku = None
            if primary:
                sku = await _fetch_report(
                    client, base=base, sid=sid, report_ids=SKU_REPORT_IDS,
                    date_params=date_params, notes=notes, label="商品级报表",
                    poll_interval=poll_interval_sec, max_polls=max_polls,
                    max_pages=max_pages)
    except httpx.HTTPError as exc:
        return _env(ok=False, error="网络请求失败：" + advertiser_api._safe_error(str(exc)),
                    count=0, http_code=0, url=base)

    if not primary:
        detail = "；".join(notes[-4:]) or "未知错误"
        return _env(ok=False, error="Impact 异步导出与同步报表均不可用：" + detail[:300],
                    count=0, http_code=0, url=base,
                    response_text=advertiser_api._redact_text(json.dumps(notes), "", secrets),
                    hint="请确认 SID/Auth Token 属于该账号，且已开通 Reports / Jobs 接口权限。")

    records, merge_stats = _merge_reports(
        primary["records"], sku["records"] if sku else [])
    redacted = [advertiser_api._redact_record(r, "", secrets) for r in records]
    display_url = advertiser_api._redact_text(
        primary["request_url"] + "?" + "&".join(f"{k}={v}" for k, v in date_params.items()),
        "", secrets)
    note_text = "；".join(notes[:6])
    if primary["mode"] == "async_export":
        mode_note = (f"ReportExport 异步导出成功（{primary['account']} / "
                     f"{primary['report_id']} / Job {primary['job_id'][:8]}）")
    else:
        mode_note = (f"Jobs 不可用，已回退同步报表（{primary['account']} / "
                     f"{primary['report_id']}），共 "
                     f"{primary.get('response_sample', {}).get('Pages', 1)} 页")
    if sku:
        mode_note += (f"；商品级报表 {sku['report_id']} 关联 "
                      f"{merge_stats['matched_sku_rows']} 行")
    else:
        mode_note += "；商品级报表不可用，产品名称/SKU 为空（不伪造）"
    out = _env(
        ok=True, error="", count=len(records), http_code=200,
        url=display_url, payload={}, record_count=len(redacted),
        sample_records=redacted[:10], payload_complete=True, max_commission_id="",
        response_text=advertiser_api._redact_text(
            json.dumps({"primary": primary.get("response_sample") or {},
                        "sku": (sku or {}).get("response_sample") or {},
                        "merge": merge_stats}, ensure_ascii=False)[:2000], "", secrets),
        response=advertiser_api._redact_record(
            {"primary": primary.get("response_sample") or {},
             "sku": (sku or {}).get("response_sample") or {},
             "merge": merge_stats}, "", secrets),
        hint=(f"{mode_note}。{note_text}" if note_text else mode_note),
        mode=primary["mode"], account_type=primary["account"],
        report_id=primary["report_id"], job_id=primary["job_id"],
        notes=[advertiser_api._redact_text(x, "", secrets) for x in notes[:8]],
        credential_note="HTTP Basic：SID 作用户名、Auth Token 作密码；优先 Agency，403 自动切 Partner",
        merge_stats=merge_stats,
        sku_report_id=(sku or {}).get("report_id", ""),
        product_coverage=merge_stats["product_coverage"],
    )
    if full_records:
        out["all_records"] = redacted
    return out
