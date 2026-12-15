# -*- coding: utf-8 -*-
"""评测任务持久化：服务重启后仍能区分正常完成与被重启打断的任务。

任务状态机：
    queued -> running -> completed
                       -> failed
                       -> stopped
    queued/running --(服务重启)--> interrupted

只持久化任务元数据，不复制评测结果；结果仍以 runs 表为准。
"""

import datetime
import json

SCHEMA = """
CREATE TABLE IF NOT EXISTS eval_tasks(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger TEXT NOT NULL DEFAULT 'manual',
    status TEXT NOT NULL,
    relays TEXT,
    requested_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    note TEXT,
    summary TEXT)
"""

# 允许用户一键重跑的状态：非正常结束或被打断的任务。
RETRYABLE_STATUSES = ("interrupted", "failed", "stopped")


def now_text():
    """统一使用本地时间字符串，与现有运行产物保持一致。"""
    return datetime.datetime.now().isoformat(timespec="seconds")


def ensure_schema(con):
    """建表（幂等），供 init_db 与测试直接调用。"""
    con.execute(SCHEMA)
    con.commit()


def _relay_names(relays):
    """把站点列表收敛为名称数组；None/空表示「全部启用站点」。"""
    if not relays:
        return None
    names = []
    for relay in relays:
        name = relay.get("name") if isinstance(relay, dict) else relay
        if name and name not in names:
            names.append(str(name))
    return names or None


def create_task(con, trigger="manual", relays=None, status="queued"):
    """创建任务并返回 id；relays 为 None 表示全部启用站点。"""
    ensure_schema(con)
    cur = con.execute(
        "INSERT INTO eval_tasks(trigger, status, relays, requested_at) VALUES(?,?,?,?)",
        (trigger, status, json.dumps(_relay_names(relays), ensure_ascii=False), now_text()),
    )
    con.commit()
    return cur.lastrowid


def mark_running(con, task_id):
    """把任务推进到进行中；重复调用不会覆盖首次开始时间。"""
    con.execute(
        "UPDATE eval_tasks SET status='running', started_at=COALESCE(started_at, ?) "
        "WHERE id=?",
        (now_text(), task_id),
    )
    con.commit()


def finish_task(con, task_id, status, note=None, summary=None):
    """写入终态、结束时间与可读说明。"""
    con.execute(
        "UPDATE eval_tasks SET status=?, finished_at=?, note=?, summary=? WHERE id=?",
        (status, now_text(), note, summary, task_id),
    )
    con.commit()


def recover_interrupted(con, now=None):
    """服务启动时调用：把重启前未结束的任务标记为「已中断」。

    返回 {"running": n, "queued": m}，便于启动日志与页面提示。
    重启会丢失进程内状态，强行自动续跑会重复消耗 API 额度，
    因此这里只做标记，重跑由用户显式触发。
    """
    ensure_schema(con)
    stamp = now or now_text()
    running = con.execute(
        "UPDATE eval_tasks SET status='interrupted', finished_at=?, "
        "note='服务重启导致评测中断，可一键重跑' WHERE status='running'",
        (stamp,),
    ).rowcount
    queued = con.execute(
        "UPDATE eval_tasks SET status='interrupted', finished_at=?, "
        "note='服务重启时任务尚未开始，可一键重跑' WHERE status='queued'",
        (stamp,),
    ).rowcount
    con.commit()
    return {"running": running, "queued": queued}


def _row_to_task(row):
    keys = ("id", "trigger", "status", "relays", "requested_at", "started_at",
            "finished_at", "note", "summary")
    task = dict(zip(keys, row))
    raw = task.get("relays")
    try:
        task["relays"] = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        task["relays"] = None
    task["can_rerun"] = task["status"] in RETRYABLE_STATUSES
    return task


def list_tasks(con, limit=20):
    """按创建时间倒序返回任务列表，最新的在最前。"""
    ensure_schema(con)
    limit = max(1, min(int(limit), 100))
    rows = con.execute(
        "SELECT id, trigger, status, relays, requested_at, started_at, finished_at, "
        "note, summary FROM eval_tasks ORDER BY id DESC LIMIT ?", (limit,),
    ).fetchall()
    return [_row_to_task(row) for row in rows]


def get_task(con, task_id):
    """读取单个任务；不存在返回 None。"""
    ensure_schema(con)
    row = con.execute(
        "SELECT id, trigger, status, relays, requested_at, started_at, finished_at, "
        "note, summary FROM eval_tasks WHERE id=?", (int(task_id),),
    ).fetchone()
    return _row_to_task(row) if row else None
