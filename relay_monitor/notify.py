# -*- coding: utf-8 -*-
"""站点关键状态变化的 Webhook 推送。

设计约束（对应产品要求）：
1. 只在「新增疑似掺水 / 已恢复正常」这两个状态切换点推送，持续状态不刷屏。
2. 同一站点、同一状态、同一天最多推送一次：先占位再发送，
   数据库唯一索引是最终防线，进程重启后也不会重复。
3. 推送失败只记录原因，绝不影响评测主流程，也不会抛出异常。
4. 推送记录保存在本地数据库，设置页可直接查看最近记录。
"""

import datetime
import json
import urllib.error
import urllib.request

SCHEMA = """
CREATE TABLE IF NOT EXISTS notifications(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    date TEXT NOT NULL,
    relay TEXT NOT NULL,
    relay_label TEXT,
    status TEXT NOT NULL,
    event TEXT,
    ok INTEGER NOT NULL DEFAULT 0,
    http_status INTEGER,
    error TEXT,
    created_at TEXT NOT NULL)
"""

UNIQUE_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS ux_notifications_relay_status_date
    ON notifications(relay, status, date)
"""

# 关键状态切换：事件文本前缀 -> 归一化状态名（用于去重键）
KEY_EVENTS = (
    ("新增掺水嫌疑", "疑似掺水"),
    ("已恢复正常", "正常"),
)

DEFAULT_TIMEOUT_SECONDS = 10


def ensure_schema(con):
    """建表与唯一索引（幂等）。"""
    con.execute(SCHEMA)
    con.execute(UNIQUE_INDEX)
    con.commit()


def now_text():
    return datetime.datetime.now().isoformat(timespec="seconds")


def mask_url(url):
    """日志与错误信息中隐藏 Webhook 地址里的凭据。"""
    text = str(url or "")
    if len(text) <= 24:
        return text
    return text[:12] + "****" + text[-6:]


def collect_changes(rows):
    """从当日结果行中挑出需要推送的状态切换，返回 [(行, 归一化状态)]。"""
    changes = []
    for row in rows or []:
        event = str(row.get("event") or "")
        for prefix, status in KEY_EVENTS:
            if event.startswith(prefix):
                changes.append((row, status))
                break
    return changes


def build_payload(row, status, day):
    """构造推送正文；只包含站点展示信息，不含 Base URL、API Key 等配置。"""
    return {
        "source": "relay-monitor",
        "type": "relay_status_change",
        "date": day,
        "relay": row.get("name") or row.get("label"),
        "relay_label": row.get("label"),
        "status": status,
        "event": row.get("event"),
        "score": row.get("score"),
        "baseline": row.get("baseline"),
        "diff": row.get("diff"),
        "sent_at": now_text(),
    }


def post_json(url, payload, timeout=DEFAULT_TIMEOUT_SECONDS):
    """发送 JSON；返回 (HTTP 状态码或 None, 失败原因或 None)。"""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json", "User-Agent": "relay-monitor/1.0"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, None
    except urllib.error.HTTPError as exc:
        return exc.code, f"HTTP {exc.code}"
    except urllib.error.URLError as exc:
        return None, f"连接失败：{exc.reason}"
    except (TimeoutError, OSError) as exc:
        return None, f"{type(exc).__name__}：{exc}"


def _claim(con, day, row, status):
    """抢占当日去重名额；已存在返回 False。"""
    cur = con.execute(
        "INSERT OR IGNORE INTO notifications(date, relay, relay_label, status, event, "
        "ok, created_at) VALUES(?,?,?,?,?,0,?)",
        (day, row.get("name") or row.get("label"), row.get("label"), status,
         row.get("event"), now_text()),
    )
    con.commit()
    return cur.rowcount > 0


def _record_result(con, day, row, status, ok, http_status, error):
    """回写推送结果；失败原因截断，避免超长上游响应撑爆表格。"""
    con.execute(
        "UPDATE notifications SET ok=?, http_status=?, error=? "
        "WHERE date=? AND relay=? AND status=?",
        (1 if ok else 0, http_status, (error or "")[:300] or None, day,
         row.get("name") or row.get("label"), status),
    )
    con.commit()


def dispatch(con, day, rows, settings, sender=None, log=print):
    """按设置推送状态切换，返回每条变更的处理结果。

    sender(url, payload) 可注入，测试用它替代真实网络请求。
    任何异常都会被吞掉，仅记录日志，保证不影响评测与日报。
    """
    results = []
    if not settings.get("webhook_enabled"):
        return results
    url = str(settings.get("webhook_url") or "").strip()
    if not url:
        log("[通知] 已启用 Webhook 但未填写地址，跳过推送")
        return results
    if not url.lower().startswith(("http://", "https://")):
        log("[通知] Webhook 地址必须以 http:// 或 https:// 开头，跳过推送")
        return results

    ensure_schema(con)
    sender = sender or post_json
    for row, status in collect_changes(rows):
        payload = build_payload(row, status, day)
        try:
            claimed = _claim(con, day, row, status)
        except Exception as exc:  # 去重表异常同样不能影响主流程
            log(f"[通知] 去重记录写入失败：{type(exc).__name__}")
            continue
        if not claimed:
            results.append({"relay": row.get("name"), "status": status, "skipped": True})
            continue
        try:
            http_status, error = sender(url, payload)
        except Exception as exc:
            http_status, error = None, f"{type(exc).__name__}：{exc}"
        ok = error is None and (http_status is None or 200 <= int(http_status) < 300)
        if error is None and http_status is not None and not ok:
            error = f"HTTP {http_status}"
        error = str(error).replace(url, mask_url(url)) if error else None
        try:
            _record_result(con, day, row, status, ok, http_status, error)
        except Exception as exc:
            log(f"[通知] 推送结果回写失败：{type(exc).__name__}")
        label = row.get("label") or row.get("name")
        if ok:
            log(f"[通知] 已推送 {label} 状态变化：{status}")
        else:
            log(f"[通知] 推送失败 {label}（{status}）：{error}")
        results.append({"relay": row.get("name"), "status": status, "sent": ok,
                        "skipped": False, "error": error})
    return results


def list_notifications(con, limit=20):
    """返回最近推送记录，最新在最前。"""
    ensure_schema(con)
    limit = max(1, min(int(limit), 100))
    rows = con.execute(
        "SELECT id, date, relay, relay_label, status, event, ok, http_status, error, "
        "created_at FROM notifications ORDER BY id DESC LIMIT ?", (limit,),
    ).fetchall()
    keys = ("id", "date", "relay", "relay_label", "status", "event", "ok",
            "http_status", "error", "created_at")
    return [dict(zip(keys, row)) | {"ok": bool(row[6])} for row in rows]
