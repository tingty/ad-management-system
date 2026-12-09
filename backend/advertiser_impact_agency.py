# -*- coding: utf-8 -*-
"""V4.192 · Impact Agency Report Export 异步报表引擎（单一模板自动适配）。

官方链路（Agency v3 / Partner v3 同构）：
  1. GET /{Agencies|Mediapartners}/{SID}/ReportExport/{ReportId} → QUEUED + QueuedUri；
  2. GET /{...}/Jobs/{JobId} 轮询至 COMPLETED；
  3. GET /{...}/Jobs/{JobId}/Download?Mode=Stream 拿 CSV/JSON 结果；
  4. 统计完成后幂等落库（由 advertiser_ingest / advertiser_scheduler 承接）。

真实账号适配（用户确认的口径）：
  - 优先 Agency 路径（agency_action_listing）；403 / Status=ERROR 时自动切 Partner
    路径（mp_action_listing_fast）。只保留 impact_agency 一个模板，不保留旧 impact。
  - 若 ReportExport 已排队但 Jobs 端点无权限（403），如实记录原因并回退同步
    /Reports/{ReportId}（带 Page/PageSize 分页），不伪造成功、不漏数据。
  - 所有 Account SID / Auth Token 只用于 HTTP Basic 与 URL path，响应和滑窗
    展示前统一脱敏；本模块不写库、不落日志、不保存凭据。

契约：fetch_window() 返回与 advertiser_api.test_connection 完全相同的 envelope，
调度层 fetch_window() 无需改动即可复用分页/落库/运行记录链路。
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
from typing import Any, Optional

import httpx

import advertiser_api
import advertiser_protocol

TEMPLATE_CODE = "impact_agency"
ACCOUNT_PATHS = ("Agencies", "Mediapartners")
REPORT_IDS = {
    "Agencies": "agency_action_listing",
    "Mediapartners": "mp_action_listing_fast",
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
            # Impact 账号可排队导出但 API Token 未开通 Jobs 读权限时会命中这里。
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


async def fetch_window(*, template_code: str, endpoint: str, token: str,
                       since_event_date: str, before_event_date: str,
                       timeout_sec: float = 20.0, full_records: bool = False,
                       poll_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC,
                       max_polls: int = DEFAULT_MAX_POLLS,
                       max_pages: int = DEFAULT_MAX_PAGES) -> dict:
    """完整拉取一个窗口：异步优先 → 同步回退；返回 test_connection 同款 envelope。"""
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
    result: Optional[dict] = None
    try:
        async with httpx.AsyncClient(
                timeout=timeout_sec, follow_redirects=False,
                auth=(sid, secret)) as client:
            for account in ACCOUNT_PATHS:
                report_id = REPORT_IDS[account]
                result = await _async_export(
                    client, base=base, sid=sid, account=account, report_id=report_id,
                    date_params=date_params, notes=notes,
                    poll_interval=poll_interval_sec, max_polls=max_polls)
                if result:
                    break
            if not result:
                for account in ACCOUNT_PATHS:
                    result = await _sync_report(
                        client, base=base, sid=sid, account=account,
                        report_id=REPORT_IDS[account], date_params=date_params,
                        notes=notes, max_pages=max_pages)
                    if result:
                        break
    except httpx.HTTPError as exc:
        return _env(ok=False, error="网络请求失败：" + advertiser_api._safe_error(str(exc)),
                    count=0, http_code=0, url=base)

    if not result:
        detail = "；".join(notes[-4:]) or "未知错误"
        return _env(ok=False, error="Impact 异步导出与同步报表均不可用：" + detail[:300],
                    count=0, http_code=0, url=base,
                    response_text=advertiser_api._redact_text(json.dumps(notes), "", secrets),
                    hint="请确认 SID/Auth Token 属于该账号，且已开通 Reports / Jobs 接口权限。")

    records = result["records"]
    redacted = [advertiser_api._redact_record(r, "", secrets) for r in records]
    display_url = advertiser_api._redact_text(
        result["request_url"] + "?" + "&".join(f"{k}={v}" for k, v in date_params.items()),
        "", secrets)
    note_text = "；".join(notes[:6])
    if result["mode"] == "async_export":
        mode_note = (f"ReportExport 异步导出成功（{result['account']} / "
                     f"{result['report_id']} / Job {result['job_id'][:8]}）")
    else:
        mode_note = (f"Jobs 不可用，已回退同步报表（{result['account']} / "
                     f"{result['report_id']}），共 {result.get('response_sample', {}).get('Pages', 1)} 页")
    out = _env(
        ok=True, error="", count=len(records), http_code=200,
        url=display_url, payload={}, record_count=len(redacted),
        sample_records=redacted[:10], payload_complete=True, max_commission_id="",
        response_text=advertiser_api._redact_text(
            json.dumps(result.get("response_sample") or {}, ensure_ascii=False)[:2000],
            "", secrets),
        response=advertiser_api._redact_record(result.get("response_sample") or {}, "", secrets),
        hint=(f"{mode_note}。{note_text}" if note_text else mode_note),
        mode=result["mode"], account_type=result["account"],
        report_id=result["report_id"], job_id=result["job_id"],
        notes=[advertiser_api._redact_text(x, "", secrets) for x in notes[:8]],
        credential_note="HTTP Basic：SID 作用户名、Auth Token 作密码；优先 Agency，403 自动切 Partner",
    )
    if full_records:
        out["all_records"] = redacted
    return out
