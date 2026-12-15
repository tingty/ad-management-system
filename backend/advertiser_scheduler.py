# -*- coding: utf-8 -*-
"""V4.134 · 广告主数据 P2 自动调度 + P1-C 历史回填。

设计依据：docs/广告主数据模块功能开发文档_20261124.html 第四章 / 9.1。
沿用现有表（ApiFetchTask / ApiFetchRun / SystemState），不新增调度框架、不改既有表：

  1. execute_run()  单窗口拉取：游标翻页 → 按 api_field_map 幂等落库 → 运行记录；
  2. backfill()     历史回填：从起始日按 ≤31 天分片，逐片调用 execute_run，
                    结束后全量重算订单净额 / is_void（P1-C 的跨批次缺口）；
  3. run_due()      按 connection.schedule_json 的频率 / 小时 / 回溯窗口调度，
                    SystemState 记录水位与锁，重启后不重复跑、失败不静默；
  4. start/stop     FastAPI startup 后台协程，与 model_health 启停对称。

安全与限流：Token 只在内存解密后放进 Authorization 头，不写库、不写日志、不入运行记录；
CJ 限制 200 次 / 5 分钟，翻页之间留间隔（测试可把间隔置 0）。
"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import or_
from sqlalchemy.orm import Session

import advertiser_api
import advertiser_ingest
from database import SessionLocal
from models import ApiConnection, ApiFetchRun, ApiFetchTask, SystemState
from timeutil import beijing_naive_now  # V4.137：用户配置的调度小时按北京时间解释

WINDOW_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
SLICE_DAYS = 31            # CJ 硬限制：单次日期跨度 ≤31 天
SLICE_STEP_DAYS = 30       # 步长 = 31 - 1 天重叠，保证加重叠后仍不超过硬限制
MAX_PAGES = 100            # 单窗口翻页上限，防止游标异常导致死循环
PAGE_DELAY_SEC = 1.6       # 200 次 / 5 分钟 ≈ 1.5 秒一次，留余量
OVERLAP_DAYS = 1           # 相邻分片重叠一天，边界数据由幂等去重吸收
LOCK_TTL_MINUTES = 15      # 抢占锁过期时间，进程异常退出后自动释放
RETRY_MINUTES = 30         # V4.189：失败后退避重试，成功才推进正常水位
ATTEMPT_KEY_PREFIX = "adv_fetch_attempt_"
SELFCHECK_HOUR = 8         # V4.189：北京时间 08:00 后跑当日自检

_scheduler_task: "asyncio.Task | None" = None
_run_lock = asyncio.Lock()


# ---------------------------------------------------------------------------
# 配置与工具
# ---------------------------------------------------------------------------
def scheduler_enabled() -> bool:
    """全局开关：出问题时置 0 即停调度，已落库数据不受影响。"""
    return os.getenv("ADVERTISER_FETCH_ENABLED", "1").strip().lower() not in (
        "0", "false", "no", "off")


def auto_backfill_enabled() -> bool:
    """首次启用调度时是否自动做历史回填（默认开，与任务配置的首次回填天数一致）。"""
    return os.getenv("ADVERTISER_FETCH_AUTO_BACKFILL", "1").strip().lower() not in (
        "0", "false", "no", "off")


def page_delay() -> float:
    """独立函数便于测试置 0，不改动生产限流值。"""
    return PAGE_DELAY_SEC


def retry_minutes() -> int:
    """V4.189：失败重试间隔，可用环境变量调整；异常值回落 30 分钟。"""
    try:
        return max(1, min(1440, int(os.getenv("ADVERTISER_FETCH_RETRY_MINUTES", "30"))))
    except (TypeError, ValueError):
        return RETRY_MINUTES


def max_window_days(template_code: str) -> Optional[int]:
    """V4.189：单次窗口上限来自模板声明；未声明沿用 CJ 的 31 天。"""
    tpl = advertiser_api.template_by_code(str(template_code or ""))
    value = (tpl or {}).get("max_window_days")
    try:
        n = int(value)
        return max(2, min(365, n))
    except (TypeError, ValueError):
        return None


def _next_retry(now: datetime) -> datetime:
    return now + timedelta(minutes=retry_minutes())


def schedule_of(conn: ApiConnection) -> dict:
    """与 routers._normalize_schedule 同口径的白名单规范化（此处独立避免循环导入）。"""
    raw = conn.schedule_json if isinstance(conn.schedule_json, dict) else {}

    def _integer(key: str, default: int, lo: int, hi: int) -> int:
        try:
            n = int(raw.get(key, default))
        except (TypeError, ValueError):
            n = default
        return max(lo, min(hi, n))

    frequency = raw.get("frequency")
    return {
        "enabled": bool(raw.get("enabled", False)),
        "frequency": frequency if frequency in ("daily", "6h") else "daily",
        "hour": _integer("hour", 2, 0, 23),
        "lookback_days": _integer("lookback_days", 7, 1, 90),
        "backfill_days": _integer("backfill_days", 90, 1, 365),
    }


def _window_text(moment: datetime) -> str:
    return moment.strftime(WINDOW_FORMAT)


def _window_datetime(text: str) -> datetime:
    return datetime.strptime(text, WINDOW_FORMAT)


def _next_run(frequency: str, hour: int, now: datetime) -> datetime:
    if frequency == "6h":
        return now + timedelta(hours=6)
    nxt = now + timedelta(days=1)
    return nxt.replace(hour=hour, minute=0, second=0, microsecond=0)


# ---------------------------------------------------------------------------
# 运行记录读写
# ---------------------------------------------------------------------------
def upsert_task(db: Session, conn: ApiConnection, schedule: Optional[dict] = None) -> ApiFetchTask:
    """把连接上的任务设置同步到 api_fetch_task（一个连接一条默认定期任务）。"""
    sch = schedule or schedule_of(conn)
    task = db.query(ApiFetchTask).filter_by(connection_id=conn.id).first()
    if task is None:
        task = ApiFetchTask(connection_id=conn.id, name="定期拉取")
        db.add(task)
        db.flush()
    task.enabled = bool(sch["enabled"])
    task.frequency = sch["frequency"]
    task.hour = int(sch["hour"])
    task.lookback_days = int(sch["lookback_days"])
    task.backfill_days = int(sch["backfill_days"])
    if task.enabled and task.status == "error":
        task.status = "idle"
    if task.enabled and task.next_run_at is None:
        task.next_run_at = _next_run(task.frequency, task.hour, beijing_naive_now())
    db.flush()
    return task


def _state_value(db: Session, key: str) -> str:
    row = db.query(SystemState).filter_by(key=key).first()
    return (row.value or "") if row else ""


def _set_state(db: Session, key: str, value: str) -> None:
    row = db.query(SystemState).filter_by(key=key).first()
    if row is None:
        row = SystemState(key=key, value="")
        db.add(row)
        db.flush()
    row.value = value
    db.flush()


def _claim(conn_id: int, now: datetime) -> bool:
    """跨进程抢占：仅当锁不存在或已过期时写入新过期时间，返回是否抢到。"""
    db = SessionLocal()
    try:
        key = f"adv_fetch_lock_{conn_id}"
        if db.query(SystemState).filter_by(key=key).first() is None:
            db.add(SystemState(key=key, value=""))
            db.commit()
        lock_until = (now + timedelta(minutes=LOCK_TTL_MINUTES)).isoformat()
        n = (db.query(SystemState)
             .filter(SystemState.key == key,
                     or_(SystemState.value.is_(None), SystemState.value == "",
                         SystemState.value < now.isoformat()))
             .update({"value": lock_until}, synchronize_session=False))
        db.commit()
        return n == 1
    finally:
        db.close()


def _due(db: Session, conn: ApiConnection, sch: dict, now: datetime) -> bool:
    """按频率判断是否到期；配置的小时按北京时间解释，拉取窗口本身仍按 UTC 计算。

    V4.189：失败只写 attempt 水位并退避 30 分钟，不推进成功水位；
    这样上游短暂 502/400 时能在当天补拉，又不会每分钟重复打接口。
    """
    attempt = _state_value(db, f"{ATTEMPT_KEY_PREFIX}{conn.id}")
    if attempt:
        try:
            last_attempt = datetime.fromisoformat(attempt)
            if now - last_attempt < timedelta(minutes=retry_minutes()):
                return False
        except ValueError:
            pass
    raw = _state_value(db, f"adv_fetch_last_{conn.id}")
    if not raw:
        return True if sch["frequency"] == "6h" else now.hour >= sch["hour"]
    try:
        last = datetime.fromisoformat(raw)
    except ValueError:
        return True
    if sch["frequency"] == "6h":
        return (now - last) >= timedelta(hours=6)
    if last.date() == now.date():
        return False
    return now.hour >= sch["hour"]


def _has_success_run(db: Session, conn_id: int) -> bool:
    """V4.161：仅表示「有过成功同步」，不再当作历史覆盖证明（见 coverage）。"""
    return db.query(ApiFetchRun.id).filter_by(
        connection_id=conn_id, status="success").first() is not None


# ---------------------------------------------------------------------------
# V4.161：历史覆盖标记（连接 + 模板 + 映射版本，complete 才推进）
# ---------------------------------------------------------------------------
def _coverage_key(conn_id: int, template_id: str) -> str:
    # SystemState.key 限 64 字符，模板码通常较短，取前 24 位避免超长。
    return f"adv_backfill_v2_{conn_id}_{str(template_id)[:24]}"


def _mapping_version(db: Session, template_id: str) -> int:
    row = db.execute(
        __import__("sqlalchemy").text(
            "SELECT MAX(version) FROM api_field_map WHERE template_id=:t AND enabled=1"),
        {"t": template_id}).first()
    try:
        return int(row[0]) if row and row[0] is not None else 1
    except (TypeError, ValueError):
        return 1


def coverage_of(db: Session, conn_id: int, template_id: str) -> dict:
    """读取该连接+模板的历史覆盖标记；不可证明完整覆盖时 complete=False。"""
    raw = _state_value(db, _coverage_key(conn_id, template_id))
    if not raw:
        return {"complete": False, "covered_since": "", "covered_before": "",
                "template_id": template_id, "mapping_version": 0}
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("not a dict")
    except (ValueError, TypeError):
        return {"complete": False, "covered_since": "", "covered_before": "",
                "template_id": template_id, "mapping_version": 0}
    data.setdefault("complete", False)
    data.setdefault("template_id", template_id)
    return data


def _mark_coverage(db: Session, conn: ApiConnection, template_id: str,
                   *, since: str, before: str, complete: bool) -> dict:
    """写入覆盖标记：完整成功才推进区间；失败/部分不覆盖，保留旧区间。"""
    key = _coverage_key(conn.id, template_id)
    old = coverage_of(db, conn.id, template_id)
    if not complete:
        # V4.161：失败不清空历史有效覆盖，但保留 needs_repair 提示供单连接修复。
        data = dict(old)
        data["complete"] = bool(old.get("complete"))
        data["needs_repair"] = True
        data["last_failed_before"] = before
        _set_state(db, key, json.dumps(data, ensure_ascii=False, sort_keys=True))
        return data
    # 取并集：新回填区间与旧覆盖合并，映射版本变更时以新版本覆盖。
    version = _mapping_version(db, template_id)
    since_val = min([x for x in (old.get("covered_since"), since) if x] or [since])
    before_val = max([x for x in (old.get("covered_before"), before) if x] or [before])
    data = {"complete": True, "covered_since": since_val, "covered_before": before_val,
            "template_id": template_id, "mapping_version": version,
            "connection_id": conn.id, "needs_repair": False}
    _set_state(db, key, json.dumps(data, ensure_ascii=False, sort_keys=True))
    return data


# ---------------------------------------------------------------------------
# V4.160：运行状态统一判定（手动 / 调度 / 回填共用一个事实来源）
# ---------------------------------------------------------------------------
def _validate_template(db: Session, conn: ApiConnection) -> str:
    """校验连接的模板与主键映射；缺失 / 未知 / 无主键映射直接失败，不静默回退 CJ。"""
    code = str(getattr(conn, "template_code", "") or "").strip()
    if not code:
        raise RuntimeError("连接未配置 API 模板，无法拉取（禁止默认回退 CJ）")
    if not advertiser_api.template_by_code(code):
        raise RuntimeError(f"未知 API 模板 {code}，无法拉取（禁止默认回退 CJ）")
    ext_source = advertiser_ingest.semantic_source(
        db, code, "source_record.external_id")
    if not ext_source:
        raise RuntimeError(f"模板 {code} 缺少幂等主键映射，无法安全落库")
    return code


def evaluate_run(stats: dict) -> tuple[bool, str, str]:
    """按统计守恒判定一次拉取的真实状态，返回 (ok, status, reason)。

    processed = inserted + updated + unchanged；守恒要求 fetched == processed + skipped。
    - fetched=0：完整空窗口，成功；
    - fetched>0 且 processed=0（全跳过 / 主键缺失）：失败；
    - skipped>0 或部分页未完整：partial，非零处理但不可视作完整成功；
    - 非守恒 / 主键缺失告警：失败；
    - 其余（含全 unchanged 幂等重跑）：成功。
    """
    fetched = int(stats.get("fetched") or 0)
    inserted = int(stats.get("inserted") or 0)
    updated = int(stats.get("updated") or 0)
    unchanged = int(stats.get("unchanged") or 0)
    skipped = int(stats.get("skipped") or 0)
    warnings = list(stats.get("warnings") or [])
    processed = inserted + updated + unchanged
    if fetched != processed + skipped:
        return False, "failed", (
            f"统计不守恒：fetched={fetched} != processed={processed} + skipped={skipped}")
    dropped = [w for w in warnings if "跳过" in str(w)]
    if fetched > 0 and processed == 0:
        return False, "failed", (dropped[0] if dropped
                                 else f"拉取 {fetched} 条但无一条落库（processed=0）")
    if dropped:
        return False, "failed", dropped[0]
    if not bool(stats.get("payload_complete", True)):
        return False, "partial", "分页未完成（payload_complete=false 或触顶/游标异常）"
    if skipped > 0:
        return False, "partial", f"部分明细被跳过：skipped={skipped}"
    return True, "success", ""


# ---------------------------------------------------------------------------
# 单窗口拉取（游标翻页 + 幂等落库 + 运行记录）
# ---------------------------------------------------------------------------
async def fetch_window(db: Session, conn: ApiConnection, *, since: str, before: str,
                       run: Optional[ApiFetchRun] = None) -> dict:
    """拉一个窗口的全部 PublisherCommission 明细并落库，返回汇总统计。"""
    token = advertiser_api.decrypt_token(conn.token_enc or "")
    if not token:
        raise RuntimeError("Token 解密失败，请重新填写")
    template_id = _validate_template(db, conn)
    stats = {"fetched": 0, "inserted": 0, "updated": 0, "unchanged": 0,
             "skipped": 0, "warnings": [], "pages": 0, "cursor": "",
             "max_commission_id": "", "payload_complete": True,
             "stop_reason": "complete"}
    cursor = ""
    while stats["pages"] < MAX_PAGES:
        result = await advertiser_api.test_connection(
            template_code=template_id, endpoint=conn.endpoint or "",
            token=token, cid=conn.cid or "", since_event_date=since,
            before_event_date=before, since_commission_id=cursor, full_records=True,
            db=db)
        if not result.get("ok"):
            raise RuntimeError(str(result.get("error") or "上游请求失败")[:300])
        stats["pages"] += 1
        batch = advertiser_ingest.ingest_records(
            db, records=result.get("all_records") or [],
            connection_id=conn.id, run_id=run.id if run else None,
            template_id=template_id)
        for key in ("fetched", "inserted", "updated", "unchanged", "skipped"):
            stats[key] += int(batch.get(key) or 0)
        stats["warnings"].extend(batch.get("warnings") or [])
        max_id = str(result.get("max_commission_id") or "")
        complete = bool(result.get("payload_complete"))
        stats["max_commission_id"] = max_id
        stats["payload_complete"] = complete
        if complete:
            stats["stop_reason"] = "complete"
            break
        # V4.160：未完成分页的异常终止都要显式标记，不能当完整成功。
        page_records = result.get("all_records") or []
        if not max_id:
            stats["stop_reason"] = "empty_cursor"
            stats["payload_complete"] = False
            stats["warnings"].append("分页未完成：上游未返回游标")
            break
        if max_id == cursor:
            stats["stop_reason"] = "cursor_repeat"
            stats["payload_complete"] = False
            stats["warnings"].append("分页未完成：游标重复，停止翻页")
            break
        if not page_records:
            stats["stop_reason"] = "empty_page"
            stats["payload_complete"] = False
            stats["warnings"].append("分页未完成：出现空页，停止翻页")
            break
        cursor = max_id
        await asyncio.sleep(page_delay())
    else:
        stats["stop_reason"] = "max_pages"
        stats["payload_complete"] = False
        stats["warnings"].append(f"分页未完成：达到 MAX_PAGES={MAX_PAGES}")
    stats["cursor"] = cursor
    return stats


async def execute_run(db: Session, conn: ApiConnection, *, mode: str,
                      since: str, before: str,
                      task_id: Optional[int] = None) -> dict:
    """执行一个窗口并写 ApiFetchRun；失败不静默，状态与错误摘要都留痕。"""
    run = ApiFetchRun(
        connection_id=conn.id, task_id=task_id, status="running", run_mode=mode,
        window_from=_window_datetime(since), window_to=_window_datetime(before),
        started_at=datetime.utcnow(), cursor_json={"mode": mode, "pages": 0})
    db.add(run)
    conn.last_sync_at = datetime.utcnow()
    db.commit()
    db.refresh(run)
    verdict: dict = {}
    try:
        stats = await fetch_window(db, conn, since=since, before=before, run=run)
        # V4.160：状态不再无条件 success，按共用判定函数决定 success/partial/failed。
        ok, status, reason = evaluate_run(stats)
        verdict = {"ok": ok, "status": status, "reason": reason}
        run.status = status
        run.error = reason[:500] if reason else None
        run.fetched_count = stats["fetched"]
        run.inserted_count = stats["inserted"]
        run.updated_count = stats["updated"]
        run.cursor_json = {
            "mode": mode, "pages": stats["pages"], "cursor": stats["cursor"],
            "max_commission_id": stats["max_commission_id"],
            "payload_complete": stats["payload_complete"],
            "stop_reason": stats.get("stop_reason", ""),
            "warnings": stats["warnings"][:20],
        }
        # V4.160：fetched_count 为权威字段，fetched 暂留兼容别名。
        result = {"run_id": run.id, "ok": ok, "status": status, "reason": reason,
                  "window_since": since, "window_before": before,
                  "fetched_count": stats["fetched"], **stats}
    except Exception as exc:
        # V4.160：先 rollback 清掉失败事务，否则后续写 failed 状态会再次异常而无法留存。
        try:
            db.rollback()
        except Exception:
            pass
        # rollback 会让已 add 的 run 变为过期对象，重新取回再写状态。
        run = db.query(ApiFetchRun).filter_by(
            connection_id=conn.id, run_mode=mode, status="running").order_by(
            ApiFetchRun.id.desc()).first() or run
        run.status = "failed"
        run.error = str(exc)[:500]
        run.cursor_json = {"mode": mode, "pages": 0, "stop_reason": "exception"}
        result = {"run_id": run.id, "ok": False, "status": "failed",
                  "reason": str(exc)[:500], "error": run.error,
                  "window_since": since, "window_before": before, "fetched_count": 0}
    finally:
        run.finished_at = datetime.utcnow()
        db.commit()
    return result


# ---------------------------------------------------------------------------
# P1-C 历史回填
# ---------------------------------------------------------------------------
async def backfill(db: Session, conn: ApiConnection, *, days: Optional[int] = None,
                   task_id: Optional[int] = None, force: bool = False) -> dict:
    """从起始日按 ≤31 天分片回填，最后跨批次重算取消单。重复执行幂等。

    V4.161：force=True 用于单连接修复入口——即使已有覆盖标记也强制重跑完整窗口；
    幂等靠 external_id 去重，不会重复计佣。
    """
    sch = schedule_of(conn)
    try:
        total_days = int(days or sch["backfill_days"])
    except (TypeError, ValueError):
        total_days = 90
    total_days = max(1, min(total_days, 365))
    end = datetime.utcnow()
    template_id = _validate_template(db, conn)
    limit = max_window_days(template_id)
    requested_days = total_days
    days_capped = False
    step = SLICE_STEP_DAYS
    if limit and limit < 31:
        # V4.189：官方明确限制 <31 天的模板（Rakuten Events ≤30 天）必须按
        # 模板声明收窄分片；再留 1 天边界余量，避免"刚好 30 天"被上游拒绝。
        cap = max(1, limit - OVERLAP_DAYS)
        if total_days > cap:
            total_days = cap
            days_capped = True
        step = max(1, min(SLICE_STEP_DAYS, cap - 1))
    start = end - timedelta(days=total_days)

    slices: list[tuple[datetime, datetime]] = []
    cursor = start
    while cursor < end:
        nxt = min(cursor + timedelta(days=step), end)
        piece_start = cursor if not slices else max(start, cursor - timedelta(days=OVERLAP_DAYS))
        slices.append((piece_start, nxt))
        cursor = nxt

    summary = {"connection_id": conn.id, "days": total_days, "requested_days": requested_days,
               "days_capped": days_capped, "window_limit_days": limit,
               "slices": len(slices),
               "ok": True, "fetched": 0, "inserted": 0, "updated": 0,
               "void_recalculated": 0, "runs": [], "errors": []}
    for piece_start, piece_end in slices:
        res = await execute_run(
            db, conn, mode="backfill", task_id=task_id,
            since=_window_text(piece_start), before=_window_text(piece_end))
        summary["runs"].append({"run_id": res["run_id"], "ok": res["ok"],
                                "status": res.get("status", ""),
                                "window_since": res["window_since"],
                                "window_before": res["window_before"]})
        if res["ok"]:
            summary["fetched"] += int(res.get("fetched") or 0)
            summary["inserted"] += int(res.get("inserted") or 0)
            summary["updated"] += int(res.get("updated") or 0)
        else:
            summary["ok"] = False
            summary["errors"].append(
                f"{res.get('window_since', '')}: {res.get('reason') or res.get('error') or '分片拉取失败'}")
    # V4.161：只有所有分片完整成功才推进覆盖水位；失败/部分成功不写完成标记。
    summary["void_recalculated"] = advertiser_ingest.recalc_all_voids(
        db, connection_id=conn.id, template_id=template_id)
    coverage = _mark_coverage(
        db, conn, template_id, since=_window_text(start), before=_window_text(end),
        complete=bool(summary["ok"]))
    summary["coverage"] = coverage
    summary["force"] = bool(force)
    if summary["ok"]:
        # 旧标记仅作兼容展示，不再是覆盖依据（覆盖以 coverage 为准）。
        _set_state(db, f"adv_backfill_{conn.id}", end.isoformat())
    db.commit()
    return summary


# ---------------------------------------------------------------------------
# P2 调度
# ---------------------------------------------------------------------------
async def run_due(reason: str = "scheduler") -> dict:
    """扫描启用定期任务的连接，到期的执行窗口拉取（首次运行先回填历史）。"""
    async with _run_lock:
        db = SessionLocal()
        summary = {"reason": reason, "checked": 0, "ran": 0, "runs": []}
        try:
            now = beijing_naive_now()
            conns = (db.query(ApiConnection)
                     .filter(ApiConnection.status != "disabled")
                     .order_by(ApiConnection.id).all())
            for conn in conns:
                sch = schedule_of(conn)
                # 与「测试通过后才可启用任务」一致：未验证的凭据不自动打上游
                if not sch["enabled"] or not conn.last_test_ok:
                    continue
                summary["checked"] += 1
                if not _due(db, conn, sch, now) or not _claim(conn.id, now):
                    continue
                try:
                    task = upsert_task(db, conn, sch)
                    # V4.161：旧「有过 success」不再代表历史已覆盖；按连接+模板+
                    # 映射版本的 coverage 判断，无法证明覆盖区间时触发完整回填。
                    cov = coverage_of(db, conn.id, str(conn.template_code or ""))
                    need_backfill = (not cov.get("complete")) or bool(cov.get("needs_repair")) \
                        or int(cov.get("mapping_version") or 0) < _mapping_version(
                            db, str(conn.template_code or ""))
                    if auto_backfill_enabled() and need_backfill:
                        bf = await backfill(
                            db, conn, days=sch["backfill_days"], task_id=task.id)
                        summary["runs"].append({"connection_id": conn.id,
                                                "mode": "backfill", **bf})
                    utc_now = datetime.utcnow()
                    res = await execute_run(
                        db, conn, mode="scheduled", task_id=task.id,
                        since=_window_text(utc_now - timedelta(days=sch["lookback_days"])),
                        before=_window_text(utc_now))
                    task.last_run_at = datetime.utcnow()
                    task.status = "idle" if res["ok"] else "error"
                    # V4.189：失败也要留 attempt 水位并退避；成功才推进正常水位。
                    # 之前无论成败都写 adv_fetch_last_，上游短暂故障时当天不再补拉。
                    _set_state(db, f"{ATTEMPT_KEY_PREFIX}{conn.id}", now.isoformat())
                    if res["ok"]:
                        _set_state(db, f"adv_fetch_last_{conn.id}", now.isoformat())
                        task.next_run_at = _next_run(
                            sch["frequency"], sch["hour"], beijing_naive_now())
                    else:
                        task.next_run_at = _next_retry(now)
                    summary["ran"] += 1
                    summary["runs"].append({"connection_id": conn.id,
                                            "mode": "scheduled", **res})
                except Exception as exc:
                    summary["runs"].append({"connection_id": conn.id, "ok": False,
                                            "error": str(exc)[:300]})
                finally:
                    db.commit()
            return summary
        finally:
            db.close()


def scheduler_info() -> dict:
    """给前端 / 运维查看调度状态与任务概况。"""
    import advertiser_selfcheck

    db = SessionLocal()
    try:
        tasks = db.query(ApiFetchTask).order_by(ApiFetchTask.id).all()
        conn_status = {c.id: (c.status or "") for c in db.query(ApiConnection).all()}
        check = advertiser_selfcheck.latest_report()
        return {
            "enabled": scheduler_enabled(),
            "auto_backfill": auto_backfill_enabled(),
            "retry_minutes": retry_minutes(),
            "loop_running": bool(_scheduler_task and not _scheduler_task.done()),
            "selfcheck": {
                "status": check.get("status", "unavailable"),
                "checked_at": check.get("checked_at"),
                "summary": check.get("summary", {}),
            },
            "tasks": [{
                "id": t.id, "connection_id": t.connection_id, "name": t.name or "",
                "connection_status": conn_status.get(t.connection_id, ""),
                "enabled": bool(t.enabled), "frequency": t.frequency or "daily",
                "hour": int(t.hour or 0), "lookback_days": int(t.lookback_days or 0),
                "backfill_days": int(t.backfill_days or 0), "status": t.status or "idle",
                "last_run_at": t.last_run_at.isoformat() if t.last_run_at else None,
                "next_run_at": t.next_run_at.isoformat() if t.next_run_at else None,
            } for t in tasks],
        }
    finally:
        db.close()


async def _loop() -> None:
    await asyncio.sleep(8)   # 等 startup 的建表 / 补列 / 播种完成
    print("[advertiser_fetch] 定期拉取调度已启动")
    while True:
        try:
            if scheduler_enabled():
                result = await run_due()
                if result["ran"]:
                    print(f"[advertiser_fetch] 本轮执行 {result['ran']} 个任务")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[advertiser_fetch] 调度异常（下一轮重试）：{type(exc).__name__}: {exc}")
        await asyncio.sleep(60)


def start_scheduler() -> None:
    global _scheduler_task
    if not scheduler_enabled():
        print("[advertiser_fetch] 定期拉取已关闭（ADVERTISER_FETCH_ENABLED=0）")
        return
    if _scheduler_task is None or _scheduler_task.done():
        _scheduler_task = asyncio.create_task(_loop())


def stop_scheduler() -> None:
    global _scheduler_task
    if _scheduler_task is not None and not _scheduler_task.done():
        _scheduler_task.cancel()
    _scheduler_task = None
