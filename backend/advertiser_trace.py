# -*- coding: utf-8 -*-
"""V4.195 · 广告主 API 测试链路快照。

只服务于「测试连接」抽屉：在内存中记录每一次真实 HTTP 调用的脱敏 URL / 参数 /
请求体 / 响应 / 状态码，不写库、不落日志、不保存凭据。调度与正式拉取链路不消费
本模块，性能与既有行为零影响。
"""
from __future__ import annotations

import json
import time
from typing import Any, Optional
from urllib.parse import parse_qsl, urlsplit


class CallTrace:
    MAX_CHARS = 20000

    def __init__(self, secrets: Optional[list[str]] = None, max_chars: int = MAX_CHARS):
        self.calls: list[dict] = []
        self.secrets = [x for x in (secrets or []) if x]
        self.max_chars = int(max_chars)

    def add_secrets(self, secrets: Optional[list[str]]) -> None:
        for value in secrets or []:
            if value and value not in self.secrets:
                self.secrets.append(value)

    def _plain(self, value: Any) -> Any:
        """把 mock / httpx 对象归一为可 JSON 序列化的普通容器。"""
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        if isinstance(value, dict):
            return {str(k): self._plain(v) for k, v in value.items()}
        if isinstance(value, (list, tuple, set)):
            return [self._plain(v) for v in value]
        if isinstance(value, bytes):
            return value.decode("utf-8", "replace")
        return str(value)

    def _redact(self, value: Any) -> Any:
        from advertiser_api import _redact_record
        return _redact_record(self._plain(value), "", self.secrets)

    def _text(self, value: Any) -> str:
        from advertiser_api import _redact_text
        return _redact_text(str(value or ""), "", self.secrets)

    def _limit(self, value: Any) -> Any:
        """大响应只留摘要，避免测试抽屉卡死；原始数据不被篡改，只做展示截断。"""
        try:
            text = json.dumps(value, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = str(value)
        if len(text) <= self.max_chars:
            return value
        return {
            "truncated": True,
            "total_chars": len(text),
            "preview": text[:self.max_chars],
        }

    def add(self, *, label: str, kind: str = "", method: str = "GET",
            url: str = "", params: Optional[dict] = None,
            headers: Optional[dict] = None, request_body: Any = None,
            http_code: int = 0, status: str = "", duration_ms: int = 0,
            record_count: int = 0, response: Any = None,
            response_text: str = "", error: str = "") -> None:
        safe_headers: dict = {}
        for key, value in dict(headers or {}).items():
            name = str(key)
            if name.lower() in ("authorization", "cookie", "set-cookie", "x-api-key"):
                safe_headers[name] = "***"
            else:
                safe_headers[name] = self._redact(value)
        self.calls.append({
            "step": len(self.calls) + 1,
            "label": self._text(label),
            "kind": kind,
            "method": str(method or "GET").upper(),
            "url": self._text(url),
            "params": self._redact(dict(params or {})),
            "headers": safe_headers,
            "request_body": self._limit(self._redact(request_body)) if request_body is not None else None,
            "http_code": int(http_code or 0),
            "status": status,
            "duration_ms": int(duration_ms or 0),
            "record_count": int(record_count or 0),
            "response": self._limit(self._redact(response)) if response is not None else None,
            "response_text": self._text(response_text)[:self.max_chars],
            "error": self._text(error),
        })

    def add_response(self, response: Any, *, label: str, kind: str = "",
                     started: float = 0.0, record_count: int = 0,
                     status: str = "success", error: str = "", method: str = "",
                     request_body: Any = None) -> None:
        """从 httpx.Response 直接取请求/响应快照；body 优先 JSON，失败保留原文。"""
        request = getattr(response, "request", None)
        method = str(method or "").strip().upper() or str(
            self._plain(getattr(request, "method", "GET") or "GET")).upper()
        raw_url = str(self._plain(getattr(request, "url", "") or ""))
        parts = urlsplit(raw_url)
        params = dict(parse_qsl(parts.query, keep_blank_values=True))
        url = raw_url.split("?", 1)[0]
        raw_headers = getattr(request, "headers", {}) or {}
        headers = ({str(k): v for k, v in raw_headers.items()}
                   if hasattr(raw_headers, "items") else {})
        body: Any = None
        try:
            content = getattr(request, "content", b"") or b""
            if isinstance(content, (bytes, bytearray)) and content:
                try:
                    body = json.loads(content)
                except Exception:
                    body = bytes(content).decode("utf-8", "replace")
        except Exception:
            body = None
        try:
            parsed = response.json()
        except Exception:
            parsed = None
        self.add(
            label=label, kind=kind, method=method, url=url, params=params,
            headers=headers, request_body=request_body if request_body is not None else body,
            http_code=int(getattr(response, "status_code", 0) or 0),
            status=status or ("success" if getattr(response, "status_code", 0) < 400 else "failed"),
            duration_ms=max(0, int((time.monotonic() - started) * 1000)) if started else 0,
            record_count=record_count, response=parsed if parsed is not None else None,
            response_text=getattr(response, "text", "") or "", error=error,
        )

    def add_info(self, label: str, detail: Any, *, kind: str = "info") -> None:
        self.add(label=label, kind=kind, status="info", response=detail,
                 response_text=json.dumps(detail, ensure_ascii=False, default=str)
                 if not isinstance(detail, str) else detail)

    def resanitize(self) -> None:
        """凭据交换成功后补脱敏：access token 等新密钥也回刷到已记录调用。"""
        from advertiser_api import _redact_text
        for index, call in enumerate(self.calls):
            raw = json.dumps(call, ensure_ascii=False, default=str)
            cleaned = _redact_text(raw, "", self.secrets)
            try:
                self.calls[index] = json.loads(cleaned)
            except Exception:
                self.calls[index] = call

    def to_list(self) -> list[dict]:
        return list(self.calls)


def elapsed_ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))
