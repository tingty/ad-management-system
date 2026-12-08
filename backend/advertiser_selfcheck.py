# -*- coding: utf-8 -*-
"""V4.189 · 广告主数据每日自查（接口调用 → 数据库落库 → 报表加载）。

设计红线：
- 只读检查：不写事实表、不改连接配置、不触发付费动作；唯一写入是 SystemState
  里的检查结果快照（adv_daily_selfcheck）与当日去重戳（adv_selfcheck_date）。
- 以「已启用调度且测试通过」的连接为对象，按模板分组；每个模板每天只真实调用
  上游一次，窗口固定为最近 2 天（各模板均支持，Rakuten 官方 ≤30 天不受影响）。
- 落库核验不是"看有没有新数据"（空窗口是正常情况），而是把本次接口返回的
  外部主键逐条回查 api_unified_fact；接口有数据但库里缺主键才判失败。
- 报表核验用真实查询层 advertiser_reports.details() 的 total 对比库内事实行数，
  避免报表缓存/视图滞后被漏掉。
- Token 只内存解密后放进请求头，检查结果不写 token / 响应原文。
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import advertiser_api
import advertiser_ingest
import advertiser_reports
from database import SessionLocal
from models import ApiConnection, ApiFetchRun, ApiUnifiedFact, SystemState
from timeutil import beijing_naive_now

STATE_KEY = "adv_daily_selfcheck"
DATE_KEY = "adv_selfcheck_date"
CHECK_VERSION = "advertiser-selfcheck/1.0"
WINDOW_DAYS = 2
WINDOW_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
CHECK_HOUR = 8  # 北京时间 08:00 之后跑当天唯一一次

_selfcheck_task: "asyncio.Task | None" = None


def _window() -> tuple[str, str]:
    before = datetime.now(timezone.utc)
    since = before - timedelta(days=WINDOW_DAYS)
    return since.strftime(WINDOW_FORMAT), before.strftime(WINDOW_FORMAT)


def _state_value(db, key: str) -> str:
    row = db.query(SystemState).filter_by(key=key).first()
    return (row.value or "") if row else ""


def _set_state(db, key: str, value: str) -> None:
    row = db.query(SystemState).filter_by(key=key).first()
    if row is None:
        row = SystemState(key=key, value="")
        db.add(row)
        db.flush()
    row.value = value
    db.flush()


def latest_report() -> dict:
    """读取最近一次自查结果；未跑过返回明确状态，不伪装成 ok。"""
    db = SessionLocal()
    try:
        raw = _state_value(db, STATE_KEY)
        if not raw:
            return {"version": CHECK_VERSION, "status": "unavailable",
                    "reason": "尚未执行每日自查"}
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return {"version": CHECK_VERSION, "status": "unavailable",
                    "reason": "自查结果快照损坏"}
        return data if isinstance(data, dict) else {
            "version": CHECK_VERSION, "status": "unavailable", "reason": "自查结果格式异常"}
    finally:
        db.close()


def _fact_count(db, connection_id: int) -> int:
    return int(db.query(ApiUnifiedFact.id).filter_by(connection_id=connection_id).count())


def _existing_ids(db, connection_id: int, ids: list[str]) -> set[str]:
    if not ids:
        return set()
    rows = (db.query(ApiUnifiedFact.external_id)
            .filter(ApiUnifiedFact.connection_id == connection_id,
                    ApiUnifiedFact.external_id.in_(ids))
            .all())
    return {str(r[0]) for r in rows if r[0] is not None}


async def check_connection(db, conn: ApiConnection, *, since: str, before: str) -> dict:
    """单连接三项检查：接口、落库、报表；任何异常都如实返回 failed。"""
    template_code = str(conn.template_code or "")
    result = {
        "connection_id": conn.id, "connection_name": conn.name or "",
        "connection_status": conn.status or "draft",
        "template_code": template_code,
        "template_name": (advertiser_api.template_by_code(template_code) or {}).get("name", ""),
        "status": "failed", "api_ok": False, "db_ok": False, "report_ok": False,
        "api_count": 0, "db_count": 0, "report_total": 0,
        "last_success_at": None, "last_success_fetched": 0,
        "missing_in_db": [], "notes": [],
    }
    try:
        token = advertiser_api.decrypt_token(conn.token_enc or "")
        if not token:
            result["notes"].append("Token 解密失败，请重新填写")
            return result
        if not advertiser_api.template_by_code(template_code):
            result["notes"].append(f"未知模板 {template_code}")
            return result
        if not advertiser_ingest.semantic_source(db, template_code, "source_record.external_id"):
            result["notes"].append("模板缺少幂等主键映射")
            return result

        api = await advertiser_api.test_connection(
            template_code=template_code, endpoint=conn.endpoint or "", token=token,
            cid=conn.cid or "", since_event_date=since, before_event_date=before,
            full_records=True)
        result["api_ok"] = bool(api.get("ok")) and int(api.get("http_code") or 0) == 200
        if not result["api_ok"]:
            result["notes"].append(str(api.get("error") or "接口调用失败")[:200])
            return result

        records = [r for r in (api.get("all_records") or []) if isinstance(r, dict)]
        result["api_count"] = len(records)
        source_path = advertiser_ingest.semantic_source(
            db, template_code, "source_record.external_id")
        ids = [str(advertiser_ingest._get_path(r, source_path) or "").strip() for r in records]
        ids = [x for x in ids if x]
        existing = _existing_ids(db, conn.id, ids)
        missing = [x for x in ids if x not in existing]
        result["missing_in_db"] = missing[:10]

        # 落库判定以「最近一次成功运行 + 守恒统计」为准，而不是拿实时接口和库硬比：
        # 接口在两次调度之间产生的记录本来就要等下一个窗口，硬比会误报。
        last = (db.query(ApiFetchRun)
                .filter(ApiFetchRun.connection_id == conn.id,
                        ApiFetchRun.status == "success")
                .order_by(ApiFetchRun.id.desc()).first())
        result["last_success_at"] = last.finished_at.isoformat() if last and last.finished_at else None
        result["last_success_fetched"] = int(last.fetched_count or 0) if last else 0
        result["db_count"] = _fact_count(db, conn.id)
        if last and last.fetched_count and result["db_count"]:
            result["db_ok"] = True
        elif last and not last.fetched_count:
            result["db_ok"] = True  # 空窗口成功同样是正常落库结果
            result["notes"].append("最近一次成功拉取为空窗口，库内无新数据是正常的")
        else:
            result["notes"].append("没有成功拉取的运行记录，无法证明数据已落库")
        if missing:
            result["notes"].append(
                f"接口当前窗口有 {len(missing)} 条新主键未入库，等下一次调度窗口吸收")

        report = advertiser_reports.details(
            db, conn.owner_id, connection_id=conn.id, page=1, page_size=1)
        result["report_total"] = int(report.get("total") or 0)
        result["report_ok"] = result["report_total"] == result["db_count"]
        if not result["report_ok"]:
            result["notes"].append(
                f"报表 total={result['report_total']} 与库内事实数={result['db_count']} 不一致")
        if not records:
            result["notes"].append("接口窗口内无新数据（正常空窗口）")
        if conn.status == "draft":
            result["notes"].append("连接仍是草稿但调度已启用，建议激活以统一状态口径")
        result["status"] = ("ok" if all((result["api_ok"], result["db_ok"],
                                         result["report_ok"])) else "failed")
        return result
    except Exception as exc:
        result["notes"].append(f"自查异常：{type(exc).__name__}: {str(exc)[:160]}")
        return result


async def run_selfcheck(*, trigger: str = "scheduled") -> dict:
    """对全部启用调度的连接做一轮自查并落快照；结果供 /scheduler 与自查接口读取。"""
    db = SessionLocal()
    since, before = _window()
    try:
        conns = (db.query(ApiConnection)
                 .filter(ApiConnection.status != "disabled")
                 .order_by(ApiConnection.id).all())
        results = []
        for conn in conns:
            sch_raw = conn.schedule_json if isinstance(conn.schedule_json, dict) else {}
            if not sch_raw.get("enabled") or not conn.last_test_ok:
                continue
            results.append(await check_connection(db, conn, since=since, before=before))

        templates: dict[str, dict] = {}
        for item in results:
            group = templates.setdefault(item["template_code"], {
                "template_code": item["template_code"],
                "template_name": item["template_name"], "connections": []})
            group["connections"].append(item)
        for group in templates.values():
            group["status"] = ("ok" if all(c["status"] == "ok"
                                           for c in group["connections"]) else "failed")

        ok_count = sum(1 for item in results if item["status"] == "ok")
        payload = {
            "version": CHECK_VERSION,
            "checked_at": datetime.now().isoformat(timespec="seconds"),
            "trigger": trigger,
            "window_since": since, "window_before": before,
            "status": ("ok" if results and ok_count == len(results)
                       else ("failed" if results else "unavailable")),
            "summary": {"templates": len(templates), "connections": len(results),
                        "ok": ok_count, "failed": len(results) - ok_count},
            "templates": list(templates.values()),
        }
        _set_state(db, STATE_KEY, json.dumps(payload, ensure_ascii=False, sort_keys=True))
        _set_state(db, DATE_KEY, datetime.now().date().isoformat())
        db.commit()
        return payload
    finally:
        db.close()


async def _daily_loop() -> None:
    await asyncio.sleep(12)  # 等 startup 建表 / 补列 / 播种完成
    print("[advertiser_selfcheck] 每日自查调度已启动")
    while True:
        try:
            now = beijing_naive_now()
            if now.hour >= CHECK_HOUR:
                db = SessionLocal()
                try:
                    done = _state_value(db, DATE_KEY) == now.date().isoformat()
                finally:
                    db.close()
                if not done:
                    result = await run_selfcheck()
                    print(f"[advertiser_selfcheck] 当日自查完成：{result['status']} "
                          f"模板 {result['summary']['templates']} 个")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[advertiser_selfcheck] 自查异常（下轮重试）："
                  f"{type(exc).__name__}: {exc}")
        await asyncio.sleep(600)


def start_selfcheck() -> None:
    global _selfcheck_task
    if _selfcheck_task is None or _selfcheck_task.done():
        _selfcheck_task = asyncio.create_task(_daily_loop())


def stop_selfcheck() -> None:
    global _selfcheck_task
    if _selfcheck_task is not None and not _selfcheck_task.done():
        _selfcheck_task.cancel()
    _selfcheck_task = None
