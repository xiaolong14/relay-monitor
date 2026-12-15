# -*- coding: utf-8 -*-
"""
中转站质量监控系统 - Web 服务端

提供：
- REST API：中转站增删改查、题库管理、系统设置、评测触发、历史数据查询
- 内置定时器：按设置的时间每日自动评测（无需 Windows 任务计划）
- 静态页服务：index.html 管理界面

运行：python server.py  （默认 http://127.0.0.1:8787）
依赖：fastapi、uvicorn（pip install fastapi uvicorn）
"""

import datetime
import base64
import concurrent.futures
import hashlib
import json
import re
import shutil
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Literal

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import monitor
from relay_monitor import datasets, eval_tasks, notify, svg_artwork, svg_review
from relay_monitor.app_paths import RESOURCE_DIR
from relay_monitor.request_options import (
    DEFAULT_MAX_INPUT_TOKENS, DEFAULT_MAX_OUTPUT_TOKENS, token_budget,
    DEFAULT_API_TIMEOUT_MINUTES, MAX_API_TIMEOUT_MINUTES, api_timeout_seconds,
    DEFAULT_REASONING_EFFORT, AnthropicReasoningEffort, OpenAIReasoningEffort, ReasoningEffort,
    reasoning_params, reasoning_setting_key, resolve_reasoning_effort,
)

BASE_DIR = RESOURCE_DIR
INDEX_PATH = BASE_DIR / "static" / "index.html"

app = FastAPI(title="中转站质量监控系统")

# 全局运行状态（防止并发评测 + 前端轮询进度）
RUN_STATE = {"running": False, "started_at": None, "log": [], "paused": False, "task_id": None}
# 评测控制字典（与 monitor 共享：stop/paused/proc）
CONTROL = monitor.new_control()
RUN_LOCK = threading.Lock()
# SVG 生成调度：全局最多 6 个执行位；同一渠道的并行上限可在设置页调整。
SVG_WORKER_COUNT = 6
SVG_MAX_ACTIVE = 6
SVG_RELAY_MAX_ACTIVE_DEFAULT = 2
SVG_DEDUPE_SECONDS = 10
# 模型缓存超过该时长视为陈旧，重启时后台预热会主动刷新；新鲜缓存直接复用。
MODEL_CACHE_TTL_SECONDS = 30 * 60
# 动画监控默认时段：08:00-12:00、14:00-21:00，只有落在时段内才会自动调用 API。
SVG_TIME_WINDOW_DEFAULT = (
    {"start": "08:00", "end": "12:00"},
    {"start": "14:00", "end": "21:00"},
)
SVG_TIME_WINDOW_DEFAULT_JSON = json.dumps(list(SVG_TIME_WINDOW_DEFAULT), ensure_ascii=False)


# ---------------- 通用工具 ----------------

def get_con():
    """获取完成基础表、站点和初始题库初始化的数据库连接。"""
    con = monitor.init_db()
    monitor.load_relays(con)
    monitor.load_questions(con)
    return con


def load_settings(con):
    """读取并持久化系统默认设置，确保全新数据库和设置页面字段完整。"""
    con.execute(
        """CREATE TABLE IF NOT EXISTS settings(
               key TEXT PRIMARY KEY,
               value TEXT)"""
    )
    defaults = {
        "schedule_enabled": "1",
        "schedule_time": "09:00",
        "baseline_days": "7",
        "min_history_days": "3",
        "drop_threshold": "8",
        "max_tokens": str(DEFAULT_MAX_OUTPUT_TOKENS),
        "max_input_tokens": str(DEFAULT_MAX_INPUT_TOKENS),
        "api_timeout_minutes": str(DEFAULT_API_TIMEOUT_MINUTES),
        "reasoning_effort": DEFAULT_REASONING_EFFORT,
        "anthropic_reasoning_effort": DEFAULT_REASONING_EFFORT,
        "concurrency": "5",
        "concurrency_fallback": "1",
        "station_parallel": "10",
        "svg_monitor_enabled": "1",
        "svg_interval_minutes": "30",
        "svg_next_run_at": "",
        "svg_time_windows": SVG_TIME_WINDOW_DEFAULT_JSON,
        "svg_relay_max_active": str(SVG_RELAY_MAX_ACTIVE_DEFAULT),
        # 绘制提示词与评分提示词都可从设置页调整，便于对比不同模型的真实差异。
        "svg_drawing_prompt": svg_artwork.USER_PROMPT,
        "svg_review_enabled": "1",
        "svg_review_relay": "",
        "svg_review_fallback_relay": "",
        "svg_review_model": "",
        "svg_review_reasoning_effort": "low",
        "svg_review_retry_count": str(svg_review.DEFAULT_REVIEW_RETRY_COUNT),
        "svg_review_prompt": "",
        # 异常通知：默认关闭，用户填写 Webhook 地址后才推送关键状态变化。
        "webhook_enabled": "0",
        "webhook_url": "",
        # SVG 低分声音告警：新完成记录低于阈值时前端播报，同批只响一次。
        "svg_score_alert_enabled": "1",
        "svg_score_alert_threshold": "70",
    }
    # 首次运行时用 config.json 的 settings 初始化缺省值
    rows = dict(con.execute("SELECT key, value FROM settings").fetchall())
    if not rows and monitor.CONFIG_PATH.exists():
        with open(monitor.CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg_raw = json.load(f).get("settings", {})
        for k in ("baseline_days", "min_history_days", "drop_threshold", "max_tokens", "reasoning_effort",
                  "anthropic_reasoning_effort", "api_timeout_minutes", "max_input_tokens"):
            if k in cfg_raw:
                defaults[k] = str(cfg_raw[k])
    rows = monitor.migrate_token_budget_settings(con)
    saved_review_prompt = (rows.get("svg_review_prompt") or "").strip()
    if saved_review_prompt in svg_review.BUILT_IN_REVIEW_PROMPTS:
        # 已保存的内置提示词恢复为默认标记，后续升级可以自动生效。
        con.execute("UPDATE settings SET value='' WHERE key='svg_review_prompt' AND value=?",
                    (rows["svg_review_prompt"],))
        rows["svg_review_prompt"] = ""
        print("[设置迁移] 已恢复 SVG 默认视觉评分规则")
    merged = {**defaults, **rows}
    for key, value in defaults.items():
        if key not in rows:
            con.execute("INSERT OR IGNORE INTO settings(key, value) VALUES(?,?)", (key, value))
    con.commit()
    return {
        "schedule_enabled": merged["schedule_enabled"] == "1",
        "schedule_time": merged["schedule_time"],
        "baseline_days": int(merged["baseline_days"]),
        "min_history_days": int(merged["min_history_days"]),
        "drop_threshold": float(merged["drop_threshold"]),
        "max_tokens": token_budget(merged["max_tokens"], "输出 Token 预算"),
        "max_input_tokens": token_budget(merged["max_input_tokens"], "输入 Token 预算"),
        "api_timeout_minutes": api_timeout_seconds(merged["api_timeout_minutes"]) // 60,
        "reasoning_effort": merged["reasoning_effort"],
        "anthropic_reasoning_effort": merged["anthropic_reasoning_effort"],
        "concurrency": int(merged["concurrency"]),
        "concurrency_fallback": int(merged["concurrency_fallback"]),
        "station_parallel": min(10, max(1, int(merged["station_parallel"]))),
        "svg_monitor_enabled": merged["svg_monitor_enabled"] == "1",
        "svg_interval_minutes": max(1, min(1440, int(merged["svg_interval_minutes"]))),
        "svg_next_run_at": merged["svg_next_run_at"],
        "svg_time_windows": load_svg_time_windows(merged["svg_time_windows"]),
        "svg_relay_max_active": max(1, min(10, int(merged["svg_relay_max_active"]))),
        "svg_drawing_prompt": merged["svg_drawing_prompt"].strip() or svg_artwork.USER_PROMPT,
        "svg_review_enabled": merged["svg_review_enabled"] == "1",
        "svg_review_relay": merged["svg_review_relay"],
        "svg_review_fallback_relay": merged["svg_review_fallback_relay"],
        "svg_review_model": merged["svg_review_model"],
        "svg_review_reasoning_effort": merged["svg_review_reasoning_effort"],
        "svg_review_retry_count": int(merged["svg_review_retry_count"]),
        "svg_review_prompt": (merged["svg_review_prompt"] or "").strip() or svg_review.DEFAULT_REVIEW_PROMPT,
        "webhook_enabled": merged["webhook_enabled"] == "1",
        "webhook_url": merged["webhook_url"],
        "svg_score_alert_enabled": merged["svg_score_alert_enabled"] == "1",
        "svg_score_alert_threshold": float(merged["svg_score_alert_threshold"]),
        "last_auto_date": merged.get("last_auto_date", ""),
    }


def save_setting(con, key, value):
    """写入或更新单个设置项。"""
    con.execute(
        "INSERT INTO settings(key, value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )
    con.commit()


def normalize_svg_time_windows(items):
    """校验并规范化动画监控时间段，支持跨零点时段；非法输入抛出 ValueError。"""
    if not isinstance(items, (list, tuple)) or not items:
        raise ValueError("请至少添加一个动画监控时间段")
    normalized, seen = [], set()
    for item in items:
        if isinstance(item, dict):
            start = str(item.get("start", "")).strip()
            end = str(item.get("end", "")).strip()
        elif isinstance(item, str) and "-" in item:
            start, end = (part.strip() for part in item.split("-", 1))
        else:
            raise ValueError("时间段格式应为 HH:MM-HH:MM")
        try:
            start_text = datetime.datetime.strptime(start, "%H:%M").strftime("%H:%M")
            end_text = datetime.datetime.strptime(end, "%H:%M").strftime("%H:%M")
        except ValueError:
            raise ValueError("时间段格式应为 HH:MM-HH:MM") from None
        if start_text == end_text:
            raise ValueError("时间段的开始和结束时间不能相同")
        if (start_text, end_text) in seen:
            continue
        seen.add((start_text, end_text))
        normalized.append({"start": start_text, "end": end_text})
    normalized.sort(key=lambda window: window["start"])
    return normalized


def load_svg_time_windows(raw):
    """解析已保存的时间段 JSON；内容异常时回退默认时段，避免自动监控被中断。"""
    try:
        return normalize_svg_time_windows(json.loads(raw) if raw else [])
    except (TypeError, ValueError):
        return [dict(window) for window in SVG_TIME_WINDOW_DEFAULT]


def svg_window_range(now, window):
    """返回指定日期上的时段起止时间点；结束时间早于开始时间视为跨零点。"""
    start = datetime.datetime.combine(now.date(), datetime.time.fromisoformat(window["start"]))
    end = datetime.datetime.combine(now.date(), datetime.time.fromisoformat(window["end"]))
    if end <= start:
        end += datetime.timedelta(days=1)
    return start, end


def in_svg_time_window(now, windows):
    """判断当前时间是否处于任一监控时段内，兼容跨零点时段延续到次日凌晨。"""
    for window in windows:
        for offset in (0, -1):
            start, end = svg_window_range(now + datetime.timedelta(days=offset), window)
            if start <= now < end:
                return True
    return False


def next_svg_window_start(now, windows):
    """返回当前时间之后最近的时段开始时间；无可用时段时返回 None。"""
    candidates = []
    for window in windows:
        for offset in (0, 1):
            start, _ = svg_window_range(now + datetime.timedelta(days=offset), window)
            if start > now:
                candidates.append(start)
    return min(candidates) if candidates else None


def plan_next_svg_run(now, windows, interval_minutes):
    """规划下一次自动生成时间：时段内按间隔推进，落在时段外则顺延到下一个时段开始。"""
    candidate = now + datetime.timedelta(minutes=max(1, int(interval_minutes)))
    if in_svg_time_window(candidate, windows):
        return candidate
    return next_svg_window_start(candidate, windows) or candidate


SVG_STATE = {
    "running": False,
    "started_at": None,
    "trigger": None,
    "current_id": None,
    "total": 0,
    "completed": 0,
    "failed": 0,
}
SVG_LOCK = threading.Lock()
SVG_STATE_LOCK = threading.Lock()
SVG_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=SVG_WORKER_COUNT)


def _svg_state_update(**values):
    """线程安全地更新 SVG 生成状态，供前端实时轮询。"""
    with SVG_STATE_LOCK:
        SVG_STATE.update(values)


def _svg_row_status(con, generation_id, status, **values):
    """更新单条 SVG 记录，并保留每个状态节点的时间。"""
    columns = {row[1] for row in con.execute("PRAGMA table_info(svg_generations)")}
    fields = ["status=?"]
    params = [status]
    for key in ("started_at", "completed_at", "svg_content", "error_detail", "attempts",
                "score", "score_detail", "scored_at", "reasoning_effort",
                "draw_prompt", "generation_params"):
        # 兼容尚未迁移的旧库：缺少新列时跳过，不让状态更新整体失败。
        if key in values and key in columns:
            fields.append(f"{key}=?")
            params.append(values[key])
    params.append(generation_id)
    con.execute(
        f"UPDATE svg_generations SET {', '.join(fields)} WHERE id=?", params
    )
    con.commit()


def _svg_failure_log_path(generation_id):
    """日志路径只由数据库记录 ID 生成，下载接口不接受外部文件路径。"""
    return monitor.DATA_DIR / "svg-failures" / f"{int(generation_id)}.log"


def _svg_render_path(generation_id):
    """评分时送审的成品图按记录 ID 落盘，供人工复核与标注快照复制。"""
    return monitor.DATA_DIR / "svg-renders" / f"{int(generation_id)}.png"


def _svg_sample_root():
    return monitor.DATA_DIR / "svg-samples"


def _save_svg_render(generation_id, image):
    """原子写入评分渲染图；只接受真实 PNG，避免把异常字节当成证据。"""
    if not isinstance(image, (bytes, bytearray)) or not bytes(image).startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    path = _svg_render_path(generation_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.tmp")
    temp.write_bytes(bytes(image))
    temp.replace(path)
    return path


def _table_exists(con, name):
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,),
    ).fetchone() is not None


def _load_json(value):
    """解析数据库中的 JSON 文本；历史脏数据按空对象处理，不影响页面。"""
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}



def _record_svg_worker_failure(generation_id, relay, exc):
    """取证兜底：配置、线程或数据库异常也保留堆栈，不覆盖已有上游证据。"""
    log_path = _svg_failure_log_path(generation_id)
    if log_path.is_file():
        return "生成任务异常；失败日志已保存，可在生成记录中下载"
    return str(svg_artwork.record_failure(
        svg_artwork.SVGGenerationError("生成任务异常，请查看失败日志"),
        log_path=log_path, cause=exc, secrets=(relay.get("apiKey"),),
        metadata={
            "generation_id": generation_id, "relay": relay.get("name"),
            "relay_label": relay.get("label"), "model": relay.get("model"),
            "protocol": relay.get("protocol", "openai"), "stage": "生成任务执行",
            "response_capture_end": "任务在响应接收流程之外失败，没有上游正文可用",
        },
    ))


# 上游临时故障（断流、超时、5xx、模型偶发空输出）值得自动重试一次；
# 鉴权、地址、参数、内容校验类问题重试无意义，直接失败并保留证据。
SVG_RETRYABLE_MARKERS = ("断开", "中断", "超时", "HTTP 5", "内部错误", "未完整生成", "没有可播放动画")
# 用 "HTTP 4" 而不是裸数字，避免断流提示里的“已接收 400 字节”被误判成客户端错误。
SVG_NON_RETRYABLE_MARKERS = ("无法连接渠道 API", "HTTP 4", "内容过大", "格式无效", "画布无法读取")


def _is_retryable_svg_failure(error):
    """判断 SVG 生成失败原因是否属于上游临时故障，只有这类问题才自动重试。"""
    metadata = getattr(error, "response_metadata", {}) or {}
    if isinstance(metadata.get("retryable"), bool):
        return metadata["retryable"]
    text = str(error or "")
    if any(marker in text for marker in SVG_NON_RETRYABLE_MARKERS):
        return False
    return any(marker in text for marker in SVG_RETRYABLE_MARKERS)


def _archive_first_svg_failure_log(generation_id):
    """自动重试会覆盖同一路径的失败日志，先把首次现场归档为 attempt1 便于取证。"""
    log_path = _svg_failure_log_path(generation_id)
    if not log_path.is_file():
        return
    archive = log_path.with_name(f"{generation_id}-attempt1{log_path.suffix}")
    try:
        log_path.replace(archive)
    except OSError as exc:
        print(f"[svg] 记录 #{generation_id} 首次失败日志归档失败：{type(exc).__name__}")


def _review_svg(generation_id, svg, settings):
    """把 SVG 渲染图交给评审模型打分，返回总分与完整明细 JSON。

    未启用或未配置评分渠道时直接跳过；评分失败只写入错误明细，
    不影响已经成功的生成记录。
    """
    if not settings.get("svg_review_enabled"):
        return None, None
    relay_name = (settings.get("svg_review_relay") or "").strip()
    if not relay_name:
        print(f"[svg] 记录 #{generation_id} 未配置评分渠道，跳过 AI 评分")
        return None, None
    con = get_con()
    review_relays = {r["name"]: r for r in monitor.load_relays(con)}
    con.close()
    review_relay = review_relays.get(relay_name)
    fallback_name = (settings.get("svg_review_fallback_relay") or "").strip()
    fallback_relay = review_relays.get(fallback_name)
    if fallback_name and not fallback_relay:
        print(f"[svg] 记录 #{generation_id} 备用评分渠道不存在：{fallback_name}")
    model = (settings.get("svg_review_model") or "").strip() or (review_relay or {}).get("model", "")
    review_effort = settings.get("svg_review_reasoning_effort") or "low"
    meta = {
        "mechanism": "ai-rendered-image-review", "relay": relay_name,
        "relay_label": (review_relay or {}).get("label", ""), "model": model,
        "review_reasoning_effort": review_effort,
        "rubric_version": svg_review.REVIEW_RUBRIC_VERSION,
    }
    if not review_relay:
        print(f"[svg] 记录 #{generation_id} 评分渠道不存在：{relay_name}")
        return None, json.dumps(
            {**meta, "error": "评分渠道不存在，请在设置页重新选择"}, ensure_ascii=False,
        )
    try:
        preview_image = svg_review.render_svg_preview(svg)
    except Exception as exc:
        render_error = str(exc) if isinstance(exc, svg_review.SVGReviewError) else type(exc).__name__
        print(f"[svg] 记录 #{generation_id} 成品图渲染失败，跳过评分：{render_error}")
        return None, json.dumps({
            **meta,
            "review_basis": "render-failed",
            "error": "成品图渲染失败，未进行评分",
            "render_error": render_error,
        }, ensure_ascii=False)

    # 渲染图是人工复核与样本标注的核心证据，评分成功与否都先落盘。
    try:
        _save_svg_render(generation_id, preview_image)
    except OSError as exc:
        print(f"[svg] 记录 #{generation_id} 评分渲染图保存失败：{type(exc).__name__}")

    try:
        result = svg_review.review_svg(
            review_relay, prompt=settings.get("svg_review_prompt"),
            model=model, api_timeout_minutes=settings["api_timeout_minutes"],
            reasoning_effort=settings.get("svg_review_reasoning_effort") or "low",
            retry_count=settings["svg_review_retry_count"],
            fallback_relay=fallback_relay,
            preview_image=preview_image,
        )
        custom_prompt = bool(
            (settings.get("svg_review_prompt") or "").strip()
            and (settings.get("svg_review_prompt") or "").strip() != svg_review.DEFAULT_REVIEW_PROMPT
        )
        result["rubric_version"] = "custom" if custom_prompt else svg_review.REVIEW_RUBRIC_VERSION
        result["review_prompt_type"] = "custom" if custom_prompt else "default"
        result["mechanism"] = "ai-rendered-image-review"
        result["review_reasoning_effort"] = review_effort
        result["reviewed_at"] = datetime.datetime.now().isoformat(timespec="seconds")
        print(f"[svg] 记录 #{generation_id} 成品图评分：模型={model}，"
              f"评分渠道={result.get('relay', relay_name)}，"
              f"规则={result['rubric_version']}，分数={result['score']}，"
              f"尝试次数={result.get('review_attempts', 1)}")
        return result["score"], json.dumps(result, ensure_ascii=False)
    except svg_review.SVGReviewError as exc:
        print(f"[svg] 记录 #{generation_id} AI 评分失败：渠道={exc.relay or relay_name}，"
              f"尝试次数={exc.attempts or 0}，原因={exc}")
        return None, json.dumps({
            **meta, "review_basis": "rendered-image", "error": str(exc)[:300],
            "review_attempts": exc.attempts, "last_relay": exc.relay,
            "protocol": exc.protocol, "http_status": exc.http_status, "request_id": exc.request_id,
        }, ensure_ascii=False)
    except Exception as exc:
        # 评分失败不能回滚生成结果，只保留可诊断原因供表格展示。
        print(f"[svg] 记录 #{generation_id} AI 评分内部异常：{type(exc).__name__}")
        return None, json.dumps({**meta, "error": "评分服务内部异常，请查看服务日志"}, ensure_ascii=False)


def _score_comment(score_detail):
    """从评分明细中提取短评或失败原因，供表格直接展示。"""
    if not score_detail:
        return ""
    try:
        data = json.loads(score_detail)
    except (TypeError, ValueError):
        return ""
    return str(data.get("comment") or data.get("render_error") or data.get("error") or "").strip()[:160]


def _score_metadata(score_detail):
    """提取评分口径，未留版本信息的历史记录按旧口径处理。"""
    try:
        data = json.loads(score_detail or "")
    except (TypeError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    basis = str(data.get("review_basis") or "legacy-source")
    version = str(data.get("rubric_version") or "legacy")
    if basis == "render-failed":
        label = "评分图渲染失败"
    elif basis == "rendered-image" and version == "custom":
        label = "自定义评分"
    elif basis != "rendered-image" or version != svg_review.REVIEW_RUBRIC_VERSION:
        label = "旧评分口径"
    else:
        label = "实际画面评分"
    return {
        "review_basis": basis,
        "rubric_version": version,
        "score_label": label,
        "score_is_legacy": label in ("旧评分口径", "自定义评分"),
        "score_fallback_relay": (data.get("relay_label") or data.get("relay")) if data.get("primary_relay") else None,
    }


SVG_ANNOTATION_NOTE_LIMIT = 200
SVG_ANNOTATION_COLUMNS = (
    "generation_id", "created_at", "updated_at", "annotator", "note",
    "relay", "relay_label", "draw_model", "draw_reasoning_effort", "draw_prompt",
    "generation_params", "protocol", "requested_at", "generated_at", "trigger", "attempts",
    "score", "score_detail", "scored_at", "review_model", "review_relay",
    "review_relay_label", "review_reasoning_effort", "rubric_version", "score_label",
    "svg_content", "svg_sha256", "render_path", "render_sha256",
)


def _normalize_annotation_note(note):
    """备注只留一句，避免把样本库变成自由文本仓库。"""
    return str(note or "").strip()[:SVG_ANNOTATION_NOTE_LIMIT]


def _annotation_summary(row):
    """标注列表只返回索引信息；SVG 和评分明细走证据接口或导出。"""
    detail = _load_json(row["score_detail"])
    render_path = row["render_path"] or ""
    render_file = (monitor.DATA_DIR / render_path) if render_path else None
    return {
        "id": row["id"],
        "generation_id": row["generation_id"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"] or row["created_at"],
        "annotator": row["annotator"],
        "note": row["note"] or "",
        "relay": row["relay"] or "",
        "relay_label": row["relay_label"] or row["relay"] or "",
        "draw_model": row["draw_model"] or "",
        "draw_reasoning_effort": row["draw_reasoning_effort"] or "",
        "review_model": row["review_model"] or "",
        "review_relay": row["review_relay"] or "",
        "review_relay_label": row["review_relay_label"] or row["review_relay"] or "",
        "review_reasoning_effort": row["review_reasoning_effort"] or "",
        "score": row["score"],
        "score_label": row["score_label"] or "",
        "rubric_version": row["rubric_version"] or "",
        "scored_at": row["scored_at"] or detail.get("reviewed_at") or "",
        "score_comment": str(detail.get("comment") or "").strip()[:160],
        "generation_params": _load_json(row["generation_params"]),
        "svg_sha256": row["svg_sha256"] or "",
        "render_sha256": row["render_sha256"] or "",
        "render_available": bool(render_file and render_file.is_file()),
    }


def _annotation_filter(relay="", model="", start="", end=""):
    """构造样本库筛选条件；日期按自然日闭区间处理。"""
    clauses, params = [], []
    relay = (relay or "").strip()
    if relay:
        clauses.append("relay=?")
        params.append(relay)
    model = (model or "").strip()
    if model:
        clauses.append("(draw_model=? OR review_model=?)")
        params.extend([model, model])
    try:
        if start:
            start_date = datetime.date.fromisoformat(start)
            clauses.append("created_at>=?")
            params.append(f"{start_date.isoformat()}T00:00:00")
        if end:
            end_date = datetime.date.fromisoformat(end)
            clauses.append("created_at<?")
            params.append(f"{(end_date + datetime.timedelta(days=1)).isoformat()}T00:00:00")
    except ValueError:
        raise HTTPException(400, "日期格式应为 YYYY-MM-DD") from None
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    return where, params


def _remove_sample_files(render_path):
    """只删除由本服务创建、位于样本目录内的证据文件。"""
    if not render_path:
        return
    root = _svg_sample_root().resolve()
    target = (monitor.DATA_DIR / render_path).resolve()
    if root in target.parents and target.parent.is_dir():
        shutil.rmtree(target.parent, ignore_errors=True)


def create_svg_annotation(generation_id, note=""):
    """一键标注：把当前生成记录的评分证据整体快照到独立样本目录。"""
    con = get_con()
    try:
        con.row_factory = sqlite3.Row
        row = con.execute(
            """SELECT id, relay, relay_label, model_id, status, trigger, svg_content,
                      requested_at, completed_at, score, score_detail, attempts,
                      reasoning_effort, draw_prompt, generation_params, scored_at
               FROM svg_generations WHERE id=?""",
            (generation_id,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "生成记录不存在")
        if row["status"] != "completed" or not row["svg_content"]:
            raise HTTPException(409, "只有生成完成的记录可以标注")
        existing = con.execute(
            "SELECT id FROM svg_annotations WHERE generation_id=?", (generation_id,),
        ).fetchone()
        if existing:
            # 重复点击视为补充/修改备注，已有证据快照保持不变。
            return _save_annotation_note(con, generation_id, note)

        now = datetime.datetime.now().isoformat(timespec="seconds")
        detail = _load_json(row["score_detail"])
        params = _load_json(row["generation_params"])
        metadata = _score_metadata(row["score_detail"])
        svg = row["svg_content"] or ""

        render_bytes = None
        render_path = None
        try:
            source = _svg_render_path(generation_id)
            if source.is_file():
                render_bytes = source.read_bytes()
        except OSError as exc:
            print(f"[svg] 记录 #{generation_id} 读取评分渲染图失败：{type(exc).__name__}")
        if render_bytes:
            token = uuid.uuid4().hex
            render_path = f"svg-samples/{token}/render.png"
            destination = monitor.DATA_DIR / render_path
            try:
                destination.parent.mkdir(parents=True, exist_ok=True)
                temp = destination.with_name(f".{destination.name}.tmp")
                temp.write_bytes(render_bytes)
                temp.replace(destination)
            except OSError as exc:
                print(f"[svg] 记录 #{generation_id} 样本渲染图保存失败：{type(exc).__name__}")
                render_path = None

        values = (
            generation_id, now, now, "手动标注", _normalize_annotation_note(note),
            row["relay"], row["relay_label"], row["model_id"], row["reasoning_effort"] or "",
            row["draw_prompt"] or "", row["generation_params"] or "", params.get("protocol", ""),
            row["requested_at"], row["completed_at"], row["trigger"], row["attempts"],
            row["score"], row["score_detail"] or "", row["scored_at"] or detail.get("reviewed_at") or "",
            detail.get("model") or "", detail.get("relay") or "",
            detail.get("relay_label") or detail.get("relay") or "",
            detail.get("review_reasoning_effort") or "",
            metadata["rubric_version"], metadata["score_label"],
            svg, hashlib.sha256(svg.encode("utf-8")).hexdigest(), render_path,
            hashlib.sha256(render_bytes).hexdigest() if render_bytes else "",
        )
        placeholders = ", ".join("?" for _ in values)
        try:
            con.execute(
                f"INSERT INTO svg_annotations({', '.join(SVG_ANNOTATION_COLUMNS)}) "
                f"VALUES({placeholders})", values,
            )
            con.commit()
        except sqlite3.IntegrityError:
            # 并发点击时另一请求已建立快照，保留先写入的证据。
            con.rollback()
            return _save_annotation_note(con, generation_id, note)
        except Exception:
            con.rollback()
            _remove_sample_files(render_path)
            raise
        saved = con.execute(
            "SELECT * FROM svg_annotations WHERE generation_id=?", (generation_id,),
        ).fetchone()
        return _annotation_summary(saved)
    finally:
        con.close()


def _save_annotation_note(con, generation_id, note):
    """只更新备注与更新时间，评分证据保持创建时的快照。"""
    updated = datetime.datetime.now().isoformat(timespec="seconds")
    con.execute(
        "UPDATE svg_annotations SET note=?, updated_at=? WHERE generation_id=?",
        (_normalize_annotation_note(note), updated, generation_id),
    )
    con.commit()
    row = con.execute(
        "SELECT * FROM svg_annotations WHERE generation_id=?", (generation_id,),
    ).fetchone()
    if not row:
        raise HTTPException(404, "该记录尚未标注")
    return _annotation_summary(row)


def update_svg_annotation(generation_id, note):
    con = get_con()
    try:
        con.row_factory = sqlite3.Row
        return _save_annotation_note(con, generation_id, note)
    finally:
        con.close()


def delete_svg_annotation(generation_id):
    con = get_con()
    try:
        con.row_factory = sqlite3.Row
        row = con.execute(
            "SELECT render_path FROM svg_annotations WHERE generation_id=?", (generation_id,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "该记录尚未标注")
        con.execute("DELETE FROM svg_annotations WHERE generation_id=?", (generation_id,))
        con.commit()
        _remove_sample_files(row["render_path"])
        return {"ok": True}
    finally:
        con.close()


def list_svg_annotations(relay="", model="", start="", end="", limit=200):
    """按渠道、模型与标注时间筛选样本库。"""
    limit = max(1, min(int(limit), 500))
    where, params = _annotation_filter(relay, model, start, end)
    con = sqlite3.connect(monitor.DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    try:
        if not _table_exists(con, "svg_annotations"):
            return {"items": [], "total": 0, "filters": {"relays": [], "models": []}}
        rows = con.execute(
            f"SELECT * FROM svg_annotations{where} ORDER BY id DESC LIMIT ?",
            (*params, limit),
        ).fetchall()
        options = con.execute(
            "SELECT relay, relay_label, draw_model, review_model FROM svg_annotations"
        ).fetchall()
    finally:
        con.close()
    relays = {}
    models = set()
    for option in options:
        if option["relay"]:
            relays.setdefault(option["relay"], option["relay_label"] or option["relay"])
        for name in (option["draw_model"], option["review_model"]):
            if name:
                models.add(name)
    return {
        "items": [_annotation_summary(row) for row in rows],
        "total": len(rows),
        "filters": {
            "relays": [{"value": name, "label": label} for name, label in relays.items()],
            "models": sorted(models),
        },
    }


def export_svg_annotations_jsonl(relay="", model="", start="", end=""):
    """导出样本 JSONL：每行自包含 SVG、评分明细与渲染图 base64。"""
    where, params = _annotation_filter(relay, model, start, end)
    con = sqlite3.connect(monitor.DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    try:
        if not _table_exists(con, "svg_annotations"):
            rows = []
        else:
            rows = con.execute(
                f"SELECT * FROM svg_annotations{where} ORDER BY id", params,
            ).fetchall()
    finally:
        con.close()
    lines = []
    for row in rows:
        detail = _load_json(row["score_detail"])
        render_bytes = None
        if row["render_path"]:
            try:
                path = monitor.DATA_DIR / row["render_path"]
                if path.is_file():
                    render_bytes = path.read_bytes()
            except OSError:
                render_bytes = None
        record = {
            "annotation_id": row["id"],
            "generation_id": row["generation_id"],
            "annotated_at": row["created_at"],
            "updated_at": row["updated_at"] or row["created_at"],
            "annotator": row["annotator"],
            "note": row["note"] or "",
            "relay": row["relay"] or "",
            "relay_label": row["relay_label"] or "",
            "draw_model": row["draw_model"] or "",
            "draw_reasoning_effort": row["draw_reasoning_effort"] or "",
            "draw_prompt": row["draw_prompt"] or "",
            "generation_params": _load_json(row["generation_params"]),
            "protocol": row["protocol"] or "",
            "requested_at": row["requested_at"] or "",
            "generated_at": row["generated_at"] or "",
            "trigger": row["trigger"] or "",
            "attempts": row["attempts"],
            "score": row["score"],
            "review_model": row["review_model"] or "",
            "review_relay": row["review_relay"] or "",
            "review_relay_label": row["review_relay_label"] or "",
            "review_reasoning_effort": row["review_reasoning_effort"] or "",
            "rubric_version": row["rubric_version"] or "",
            "score_label": row["score_label"] or "",
            "scored_at": row["scored_at"] or "",
            "score_detail": detail,
            "score_problems": detail.get("problems") or [],
            "svg": row["svg_content"] or "",
            "svg_sha256": row["svg_sha256"] or "",
            "render_sha256": row["render_sha256"] or "",
            "render_png_base64": (base64.b64encode(render_bytes).decode("ascii")
                                  if render_bytes else None),
        }
        lines.append(json.dumps(record, ensure_ascii=False))
    return "\n".join(lines) + ("\n" if lines else "")


def _annotations_for_generations(con, generation_ids):
    """一次查出当前列表的标注摘要，避免每行单独查询。"""
    if not generation_ids or not _table_exists(con, "svg_annotations"):
        return {}
    placeholders = ",".join("?" for _ in generation_ids)
    rows = con.execute(
        f"""SELECT generation_id, id, note, created_at, updated_at, annotator
            FROM svg_annotations WHERE generation_id IN ({placeholders})""",
        list(generation_ids),
    ).fetchall()
    return {
        row[0]: {
            "id": row[1], "note": row[2] or "", "created_at": row[3],
            "updated_at": row[4] or row[3], "annotator": row[5],
        }
        for row in rows
    }


def _run_one_svg_generation(generation_id, relay):
    """执行一个渠道的 SVG 生成；上游临时断流时自动重试一次，单渠道失败不影响其他渠道。"""
    con = get_con()
    # 调度器已经写入开始时间；直接调用（如测试或恢复）时再补一个当前时间。
    try:
        row = con.execute(
            "SELECT started_at FROM svg_generations WHERE id=?", (generation_id,)
        ).fetchone()
    except sqlite3.OperationalError:
        # 极旧/裁剪过的测试库可能没有 started_at 列，交给后续状态更新兜底。
        row = None
    started = (row[0] if row and row[0] else
               datetime.datetime.now().isoformat(timespec="seconds"))
    _svg_row_status(con, generation_id, "generating", started_at=started, error_detail=None)
    settings = load_settings(con)
    protocol = relay.get("protocol", "openai")
    reasoning_effort = resolve_reasoning_effort(relay, settings[reasoning_setting_key(protocol)])
    api_timeout_minutes = settings["api_timeout_minutes"]
    draw_prompt = settings.get("svg_drawing_prompt") or svg_artwork.USER_PROMPT
    generation_params = {
        "protocol": protocol,
        "max_tokens": settings["max_tokens"],
        "max_input_tokens": settings["max_input_tokens"],
        "api_timeout_minutes": api_timeout_minutes,
        "reasoning_effort": reasoning_effort,
    }
    _svg_row_status(
        con, generation_id, "generating", started_at=started, error_detail=None,
        reasoning_effort=reasoning_effort, draw_prompt=draw_prompt,
        generation_params=json.dumps(generation_params, ensure_ascii=False),
    )
    request_info = con.execute(
        "SELECT trigger, requested_at FROM svg_generations WHERE id=?", (generation_id,),
    ).fetchone()
    con.close()
    print(f"[svg] 渠道 {relay['label']} {protocol} 请求推理等级：{reasoning_effort}")
    print(f"[svg] 渠道 {relay['label']} API 请求超时：{api_timeout_minutes} 分钟")
    print(f"[svg] Token 预算：输出 {settings['max_tokens']}，输入 {settings['max_input_tokens']}（完整发送输入）")

    attempt = 0
    max_attempts = 2
    while True:
        attempt += 1
        if attempt > 1:
            _archive_first_svg_failure_log(generation_id)
            # 重试次数落库，前端据此展示「重试 N 次」徽标与真实总耗时。
            con = get_con()
            _svg_row_status(con, generation_id, "generating", attempts=attempt)
            con.close()
            print(f"[svg] 渠道 {relay['label']} 自动重试第 {attempt} 次")
        try:
            svg = svg_artwork.generate_svg(
                relay, reasoning_effort=reasoning_effort, api_timeout_minutes=api_timeout_minutes,
                max_tokens=settings["max_tokens"], max_input_tokens=settings["max_input_tokens"],
                failure_log_path=_svg_failure_log_path(generation_id),
                prompt=draw_prompt,
                failure_log_metadata={
                    "generation_id": generation_id, "relay": relay["name"],
                    "relay_label": relay["label"], "started_at": started,
                    "trigger": request_info[0], "requested_at": request_info[1],
                    "attempt": attempt,
                },
            )
        except svg_artwork.SVGGenerationError as exc:
            message = str(exc)
            if attempt < max_attempts and _is_retryable_svg_failure(exc):
                print(f"[svg] 渠道 {relay['label']} 第 {attempt} 次尝试失败，准备自动重试：{message}")
                continue
            con = get_con()
            _svg_row_status(
                con, generation_id, "failed",
                completed_at=datetime.datetime.now().isoformat(timespec="seconds"),
                error_detail=message, attempts=attempt,
            )
            con.close()
            print(f"[svg] 渠道 {relay['label']} 生成失败（共尝试 {attempt} 次）：{message}")
            return False
        except Exception as exc:
            # 未知异常不向前端返回原始内容，避免意外泄露请求头、地址或密钥。
            message = _record_svg_worker_failure(generation_id, relay, exc)
            con = get_con()
            _svg_row_status(
                con, generation_id, "failed",
                completed_at=datetime.datetime.now().isoformat(timespec="seconds"),
                error_detail=message,
            )
            con.close()
            print(f"[svg] 渠道 {relay['label']} 发生内部异常：{type(exc).__name__}")
            return False

        # 先落库生成结果，再调用评审模型；评分较慢时记录不会一直停在“生成中”。
        con = get_con()
        _svg_row_status(
            con, generation_id, "completed",
            completed_at=datetime.datetime.now().isoformat(timespec="seconds"),
            svg_content=svg, error_detail=None, attempts=attempt,
        )
        con.close()
        score, score_detail = _review_svg(generation_id, svg, settings)
        if score is not None or score_detail:
            scored_at = None
            if score is not None:
                scored_at = (_load_json(score_detail).get("reviewed_at")
                             or datetime.datetime.now().isoformat(timespec="seconds"))
            con = get_con()
            _svg_row_status(
                con, generation_id, "completed", score=score, score_detail=score_detail,
                scored_at=scored_at,
            )
            con.close()
        suffix = f"（第 {attempt} 次尝试）" if attempt > 1 else ""
        score_text = f"{score:.1f} 分" if score is not None else "未评分"
        print(f"[svg] 渠道 {relay['label']} 生成完成{suffix}：记录 #{generation_id}，AI 评分 {score_text}")
        return True


def _iso_seconds(value):
    """把本地 ISO 时间转成秒级时间戳；格式异常时返回 None，避免误去重。"""
    try:
        return datetime.datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError):
        return None


def _svg_relay_active_limit(con):
    """读取同一渠道的并行上限；缺省或异常时回退到默认值 2。"""
    row = con.execute(
        "SELECT value FROM settings WHERE key='svg_relay_max_active'"
    ).fetchone()
    try:
        return max(1, min(10, int(row[0]))) if row else SVG_RELAY_MAX_ACTIVE_DEFAULT
    except (TypeError, ValueError):
        return SVG_RELAY_MAX_ACTIVE_DEFAULT


def _plan_svg_dispatch(queued_rows, active_by_relay, active_total,
                       relay_limit, global_limit):
    """按 FIFO 计算本轮可以启动的任务；同渠道和全局上限都不会被突破。

    queued_rows: [(generation_id, relay_name), ...]，已按 id 升序。
    返回 [(generation_id, relay_name), ...]；其余任务保持 queued 等待下一轮。
    """
    planned = []
    running_by_relay = dict(active_by_relay)
    running_total = active_total
    for generation_id, relay_name in queued_rows:
        if running_total >= global_limit:
            break
        if running_by_relay.get(relay_name, 0) >= relay_limit:
            continue
        planned.append((generation_id, relay_name))
        running_by_relay[relay_name] = running_by_relay.get(relay_name, 0) + 1
        running_total += 1
    return planned


def _dispatch_svg_queue():
    """从数据库排队记录中挑选任务放入线程池，失败任务不会占住执行位。"""
    submitted = []
    with SVG_LOCK:
        con = get_con()
        try:
            relay_limit = _svg_relay_active_limit(con)
            active_rows = con.execute(
                """SELECT relay, COUNT(*) FROM svg_generations
                   WHERE status='generating' GROUP BY relay"""
            ).fetchall()
            active_by_relay = {row[0]: row[1] for row in active_rows}
            active_total = sum(active_by_relay.values())
            if active_total >= SVG_MAX_ACTIVE:
                return
            queued_rows = con.execute(
                """SELECT id, relay FROM svg_generations
                   WHERE status='queued' ORDER BY id"""
            ).fetchall()
            plan = _plan_svg_dispatch(
                queued_rows, active_by_relay, active_total,
                relay_limit, SVG_MAX_ACTIVE,
            )
            if not plan:
                return
            relays = {r["name"]: r for r in monitor.load_relays(con)}
            now = datetime.datetime.now().isoformat(timespec="seconds")
            for generation_id, relay_name in plan:
                relay = relays.get(relay_name)
                if not relay:
                    con.execute(
                        """UPDATE svg_generations
                           SET status='failed', completed_at=?,
                               error_detail='渠道已删除，无法执行排队任务'
                           WHERE id=?""",
                        (now, generation_id),
                    )
                    continue
                snapshot = con.execute(
                    "SELECT relay_label, model_id FROM svg_generations WHERE id=?",
                    (generation_id,),
                ).fetchone()
                relay = {
                    **relay,
                    "label": (snapshot[0] if snapshot and snapshot[0] else relay.get("label")),
                    "model": (snapshot[1] if snapshot and snapshot[1] else relay.get("model")),
                }
                con.execute(
                    """UPDATE svg_generations
                       SET status='generating', started_at=COALESCE(started_at, ?),
                           error_detail=NULL
                       WHERE id=?""",
                    (now, generation_id),
                )
                submitted.append((generation_id, relay))
            con.commit()
        finally:
            con.close()
    for generation_id, relay in submitted:
        try:
            future = SVG_POOL.submit(_run_one_svg_generation, generation_id, relay)
        except Exception as exc:
            message = _record_svg_worker_failure(generation_id, relay, exc)
            con = get_con()
            _svg_row_status(
                con, generation_id, "failed",
                completed_at=datetime.datetime.now().isoformat(timespec="seconds"),
                error_detail=message,
            )
            con.close()
            print(f"[svg] 记录 #{generation_id} 无法进入执行队列：{type(exc).__name__}")
            continue
        future.add_done_callback(
            lambda done, item=(generation_id, relay): _finish_svg_generation(done, item)
        )


def _finish_svg_generation(future, item):
    """任务结束后更新统计并立刻尝试补位，避免失败或超时把队列卡死。"""
    try:
        succeeded = future.result()
    except Exception as exc:
        succeeded = False
        message = _record_svg_worker_failure(item[0], item[1], exc)
        try:
            con = get_con()
            try:
                _svg_row_status(
                    con, item[0], "failed",
                    completed_at=datetime.datetime.now().isoformat(timespec="seconds"),
                    error_detail=message,
                )
            finally:
                con.close()
        except Exception as db_exc:
            print(f"[svg] 无法保存失败状态：{type(db_exc).__name__}")
        print(f"[svg] 记录 #{item[0]} 生成线程异常：{type(exc).__name__}")
    with SVG_STATE_LOCK:
        SVG_STATE["completed" if succeeded else "failed"] += 1
    # 无论成功、失败还是超时，都重新调度一次，把空出来的执行位交给排队任务。
    _dispatch_svg_queue()


def _insert_svg_generation(con, relay, trigger, requested, dedupe_seconds=SVG_DEDUPE_SECONDS):
    """插入渠道任务；10 秒内对同一渠道的重复提交只保留第一条。

    同一渠道的并行数量由调度器在启动任务时控制，排队任务不会在这里被拒绝。
    """
    latest = con.execute(
        "SELECT requested_at FROM svg_generations WHERE relay=? ORDER BY id DESC LIMIT 1",
        (relay["name"],),
    ).fetchone()
    if latest:
        latest_seconds = _iso_seconds(latest[0])
        requested_seconds = _iso_seconds(requested)
        if (latest_seconds is not None and requested_seconds is not None
                and requested_seconds - latest_seconds < dedupe_seconds):
            return None
    cursor = con.execute(
        """INSERT INTO svg_generations(
               relay, relay_label, model_id, status, trigger, requested_at)
           VALUES(?,?,?,?,?,?)""",
        (relay["name"], relay["label"], relay["model"], "queued", trigger, requested),
    )
    return cursor.lastrowid


def start_svg_generation(trigger="manual", relay_names=None, model_overrides=None):
    """创建一轮 SVG 生成任务；手动与定时入口共享同一门禁和状态机。"""
    with SVG_LOCK:
        con = get_con()
        configured_relays = monitor.load_relays(con)
        enabled_relays = [r for r in configured_relays if r.get("enabled", 1)]
        if relay_names:
            # 明确点选渠道属于手动请求，即使该渠道停用了自动监控也允许立即生成。
            selected_map = {r["name"]: r for r in configured_relays}
            missing = [name for name in relay_names if name not in selected_map]
            if missing:
                con.close()
                return {"ok": False, "code": "missing", "msg": f"渠道不存在：{', '.join(missing)}"}
            selected = [dict(selected_map[name]) for name in dict.fromkeys(relay_names)]
        else:
            selected = [dict(r) for r in enabled_relays]

        # 模型只覆盖本次任务，历史记录保存实际使用的模型，渠道默认配置保持不变。
        for relay in selected:
            override = (model_overrides or {}).get(relay["name"])
            if isinstance(override, str) and override.strip():
                relay["model"] = override.strip()

        if not selected:
            con.close()
            return {"ok": False, "code": "no_relays", "msg": "没有可用的启用渠道，请先在中转站管理中配置"}

        requested = datetime.datetime.now().isoformat(timespec="seconds")
        relay_limit = _svg_relay_active_limit(con)
        items = []
        deduped = 0
        for relay in selected:
            generation_id = _insert_svg_generation(con, relay, trigger, requested)
            if generation_id is None:
                deduped += 1
            else:
                items.append((generation_id, relay))
        con.commit()
        con.close()
        if not items:
            return {
                "ok": True,
                "code": "already_running",
                "msg": f"所选渠道 {deduped} 个任务在 10 秒内重复提交，已忽略",
            }
        with SVG_STATE_LOCK:
            if not SVG_STATE["running"]:
                SVG_STATE.update(started_at=requested, trigger=trigger, current_id=None,
                                 total=0, completed=0, failed=0)
            SVG_STATE["running"] = True
            SVG_STATE["total"] += len(items)
    # 排队与并发上限由调度器控制：新增任务先落库，超出的保持 queued 等下一轮。
    _dispatch_svg_queue()
    print(f"[svg] 已提交{('自动' if trigger == 'scheduled' else '手动')}生成，渠道数：{len(items)}")
    message = f"已提交 {len(items)} 个渠道的生成任务（每渠道最多并行 "
    message += f"{relay_limit} 个、全局最多 {SVG_MAX_ACTIVE} 个，超出自动排队）"
    if deduped:
        message += f"；另有 {deduped} 个渠道在 10 秒内重复提交，已忽略"
    return {"ok": True, "code": "started", "msg": message}


def list_svg_generations(limit=50):
    """返回 SVG 生成记录、实时状态和下一轮自动生成时间。"""
    limit = max(1, min(int(limit), 100))
    # 高频轮询只查询小表，避免每两秒重复加载完整题库。
    con = sqlite3.connect(monitor.DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    columns = {row[1] for row in con.execute("PRAGMA table_info(svg_generations)")}

    def column(name):
        """兼容尚未迁移的旧库，缺失列以 NULL 返回。"""
        return name if name in columns else f"NULL AS {name}"

    rows = con.execute(
        f"""SELECT id, relay, relay_label, model_id, status, trigger, error_detail,
                   requested_at, started_at, completed_at, attempts, score, score_detail,
                   {column('reasoning_effort')}, {column('draw_prompt')},
                   {column('generation_params')}, {column('scored_at')}
            FROM svg_generations ORDER BY id DESC LIMIT ?""", (limit,)
    ).fetchall()
    annotations = _annotations_for_generations(con, [row["id"] for row in rows])
    settings = {row[0]: row[1] for row in con.execute(
        "SELECT key, value FROM settings WHERE key IN "
        "('svg_monitor_enabled','svg_interval_minutes','svg_next_run_at','svg_time_windows',"
        "'svg_review_enabled','svg_review_relay','svg_relay_max_active')"
    ).fetchall()}
    active_rows = con.execute(
        """SELECT id, relay, relay_label, model_id, status, requested_at, started_at
           FROM svg_generations WHERE status IN ('queued','generating') ORDER BY id"""
    ).fetchall()
    con.close()
    queued_ids = [row[0] for row in active_rows if row[4] == "queued"]
    queue_positions = {generation_id: index + 1
                       for index, generation_id in enumerate(queued_ids)}
    review_pending_enabled = (settings.get("svg_review_enabled", "1") == "1"
                              and bool((settings.get("svg_review_relay") or "").strip()))
    items = []
    for row in rows:
        detail = _load_json(row["score_detail"])
        prompt = row["draw_prompt"] or ""
        items.append({
            "id": row["id"], "relay": row["relay"], "relay_label": row["relay_label"] or row["relay"],
            "model_id": row["model_id"] or "未记录", "status": row["status"], "trigger": row["trigger"],
            "error_detail": row["error_detail"], "requested_at": row["requested_at"],
            "started_at": row["started_at"], "completed_at": row["completed_at"],
            "attempts": row["attempts"] or 1,
            "score": row["score"],
            "score_comment": _score_comment(row["score_detail"]),
            "score_model": detail.get("model") or "",
            "score_relay_label": detail.get("relay_label") or detail.get("relay") or "",
            "review_reasoning_effort": detail.get("review_reasoning_effort") or "",
            "score_reviewed_at": row["scored_at"] or detail.get("reviewed_at") or "",
            "score_problems": detail.get("problems") if isinstance(detail.get("problems"), list) else [],
            "draw_reasoning_effort": row["reasoning_effort"] or "",
            "draw_prompt_preview": prompt[:160] + ("…" if len(prompt) > 160 else ""),
            "draw_prompt_length": len(prompt),
            "generation_params": _load_json(row["generation_params"]),
            "annotation": annotations.get(row["id"]),
            "review_pending": (row["status"] == "completed" and row["score_detail"] is None
                              and review_pending_enabled),
            **_score_metadata(row["score_detail"]),
            "queue_position": queue_positions.get(row["id"]),
            "queue_total": len(queued_ids),
            "failure_log_available": row["status"] == "failed" and _svg_failure_log_path(row["id"]).is_file(),
            "render_available": _svg_render_path(row["id"]).is_file(),
        })
    try:
        relay_limit = max(1, min(10, int(settings.get("svg_relay_max_active",
                                                      SVG_RELAY_MAX_ACTIVE_DEFAULT))))
    except (TypeError, ValueError):
        relay_limit = SVG_RELAY_MAX_ACTIVE_DEFAULT
    active_items = [{
        "id": row[0], "relay": row[1], "relay_label": row[2] or row[1],
        "model_id": row[3] or "未记录", "status": row[4],
        "requested_at": row[5], "started_at": row[6],
        "queue_position": queue_positions.get(row[0]),
    } for row in active_rows]
    with SVG_STATE_LOCK:
        state = dict(SVG_STATE)
    windows = load_svg_time_windows(settings.get("svg_time_windows"))
    state.update({
        "running": bool(active_items),
        "current_id": next((item["id"] for item in active_items
                            if item["status"] == "generating"), None),
        "active": active_items,
        "active_count": len(active_items),
        "generating": sum(1 for item in active_items if item["status"] == "generating"),
        "queued": len(queued_ids),
        "relay_max_active": relay_limit,
        "global_max_active": SVG_MAX_ACTIVE,
    })
    state["next_run_at"] = settings.get("svg_next_run_at", "")
    state["enabled"] = settings.get("svg_monitor_enabled", "1") == "1"
    state["interval_minutes"] = max(1, min(1440, int(settings.get("svg_interval_minutes", "30"))))
    state["time_windows"] = windows
    state["in_time_window"] = in_svg_time_window(datetime.datetime.now(), windows)
    return {"items": items, "state": state}


def recover_svg_generations():
    """服务重启时将中断任务标成失败，并恢复尚未开始的排队任务。"""
    con = get_con()
    now = datetime.datetime.now().isoformat(timespec="seconds")
    con.execute(
        """UPDATE svg_generations
           SET status='failed', error_detail='服务重启时生成中断', completed_at=?
           WHERE status='generating'""", (now,)
    )
    # 兼容补全：早期已自动重试但未记录次数的失败记录，依据 attempt1 归档日志还原为 2 次尝试。
    archive_dir = monitor.DATA_DIR / "svg-failures"
    if archive_dir.is_dir():
        repaired = [
            row[0] for row in con.execute(
                "SELECT id FROM svg_generations WHERE attempts=1 AND status IN ('completed','failed')"
            ).fetchall()
            if (archive_dir / f"{row[0]}-attempt1.log").is_file()
        ]
        if repaired:
            con.executemany(
                "UPDATE svg_generations SET attempts=2 WHERE id=?",
                [(generation_id,) for generation_id in repaired],
            )
            print(f"[svg] 数据补全：已为 {len(repaired)} 条历史记录标记自动重试")
    con.commit()
    queued_count = con.execute(
        "SELECT COUNT(*) FROM svg_generations WHERE status='queued'"
    ).fetchone()[0]
    con.close()
    if queued_count:
        _svg_state_update(
            running=True, started_at=now, trigger="恢复排队任务", current_id=None,
            total=queued_count, completed=0, failed=0,
        )
    # 恢复的排队任务交给统一调度器，按同渠道/全局上限逐步启动。
    _dispatch_svg_queue()


def mask_key(key):
    """API Key 脱敏展示：保留前 6 位与后 4 位。"""
    if not key or len(key) <= 12:
        return key
    return f"{key[:6]}****{key[-4:]}"


def evaluate_day(con, relays, date_str, settings):
    """对指定日期计算各站聚合状态行（一天多次评测取平均，含每次明细）。"""
    rows = []
    for relay in relays:
        agg = monitor.aggregate_day(con, relay["name"], date_str)
        if agg is None:
            # 无评测数据的中转站也显示，标注「无数据」
            rows.append({
                "name": relay["name"], "label": relay.get("label", relay["name"]),
                "score": None, "passed": 0, "total": 0, "latency": 0,
                "status": "无数据", "baseline": None, "diff": None,
                "event": "今日未评测", "error_detail": None,
                "run_count": 0, "runs": [], "model_ids": [relay.get("model", "未记录")] or [],
            })
            continue
        score = agg["score"]
        status, baseline, _ = monitor.day_status(con, relay["name"], date_str, settings)
        yesterday = (datetime.date.fromisoformat(date_str)
                     - datetime.timedelta(days=1)).isoformat()
        y_status, _, _ = monitor.day_status(con, relay["name"], yesterday, settings)

        if status == "评测异常":
            event = f"评测异常：{agg['error_detail'] or '全部题目出错'}"
        elif status == "观察期":
            event = "基线积累中"
        elif status == "疑似掺水" and y_status != "疑似掺水":
            event = "新增掺水嫌疑"
        elif status == "正常" and y_status == "疑似掺水":
            event = "已恢复正常"
        elif status == "疑似掺水":
            event = "持续掺水中"
        else:
            event = "稳定"

        # 附加标注：评测次数与错误说明
        notes = []
        if agg["count"] > 1:
            notes.append(f"今日{agg['count']}次评测取平均")
        if agg["error_detail"] and status != "评测异常":
            notes.append(f"{agg['error_detail']}（错误题不计分）")
        if notes:
            event += "（" + "，".join(notes) + "）"

        rows.append({
            "name": relay["name"],
            "label": agg["runs"][-1]["relay_label"] if agg["runs"] else relay["label"],
            "score": score, "passed": agg["passed"], "total": agg["total"],
            "latency": agg["latency"], "status": status, "baseline": baseline,
            "diff": round(score - baseline, 1)
                    if (score is not None and baseline is not None) else None,
            "event": event, "error_detail": agg["error_detail"],
            "run_count": agg["count"], "runs": agg["runs"],
            "model_ids": list(dict.fromkeys(
                run["model_id"] for run in agg["runs"] if run["model_id"]
            )),
        })
    return rows


def recover_eval_tasks(con):
    """启动恢复：把重启前未结束的评测任务标记为已中断，返回处理数量。"""
    recovered = eval_tasks.recover_interrupted(con)
    if recovered["running"] or recovered["queued"]:
        print(f"[评测] 服务重启：{recovered['running']} 个进行中、"
              f"{recovered['queued']} 个排队任务已标记为中断，可在仪表盘重跑")
    return recovered


def _eval_task_conn():
    """任务表使用独立短连接，避免与评测主线程的 SQLite 连接互相阻塞。"""
    con = sqlite3.connect(monitor.DB_PATH, timeout=10)
    eval_tasks.ensure_schema(con)
    return con


def _finish_eval_task(task_id, status, note=None, summary=None):
    """写入任务终态；任务记录失败不能影响评测线程本身。"""
    if task_id is None:
        return
    try:
        con = _eval_task_conn()
        try:
            eval_tasks.finish_task(con, task_id, status, note=note, summary=summary)
        finally:
            con.close()
    except Exception as exc:
        print(f"[评测] 任务 #{task_id} 状态写入失败：{type(exc).__name__}")


def _create_eval_task(trigger, selected=None):
    """创建排队中的评测任务，返回任务 id。"""
    names = [r["name"] for r in selected] if selected else None
    con = _eval_task_conn()
    try:
        return eval_tasks.create_task(con, trigger=trigger, relays=names)
    finally:
        con.close()


def _start_eval_task(selected, trigger="manual", models=None):
    """创建任务并启动后台线程；selected=None 表示全部启用站点。"""
    if selected is not None:
        # 单次评测允许选择刚从上游拉取的模型，不修改渠道默认模型。
        for relay in selected:
            override = (models or {}).get(relay["name"])
            if isinstance(override, str) and override.strip():
                relay["model"] = override.strip()
    task_id = _create_eval_task(trigger, selected)

    def starter():
        """线程包装：捕获异常避免线程静默死亡。"""
        try:
            if not worker(relays=selected, task_id=task_id):
                print(f"[评测] 任务 #{task_id} 未启动：已有评测在进行")
        except Exception as e:
            RUN_STATE["log"].append(f"[{datetime.datetime.now():%H:%M:%S}] 评测线程异常: {e}")
            RUN_STATE["running"] = False

    threading.Thread(target=starter, daemon=True).start()
    return task_id


def worker(log=print, relays=None, task_id=None):
    """后台评测线程体：持有锁运行 run_all，并记录日志到 RUN_STATE。

    task_id 对应的持久化任务会随执行进展更新状态：
    完成 / 失败 / 被用户停止；进程重启则由启动恢复逻辑标记为已中断。
    """
    with RUN_LOCK:
        if RUN_STATE["running"]:
            _finish_eval_task(task_id, "interrupted", note="已有评测任务在进行，本次未启动")
            return False
        RUN_STATE.update(running=True, started_at=time.time(), log=[], paused=False,
                         task_id=task_id)
    CONTROL.update(stop=False, paused=False, procs=[])
    status, task_note, summary = "completed", None, None
    try:
        if task_id is not None:
            con = _eval_task_conn()
            try:
                eval_tasks.mark_running(con, task_id)
            finally:
                con.close()

        def hook(msg):
            """评测日志双写：控制台 + 前端可轮询的列表。"""
            log(msg)
            RUN_STATE["log"].append(f"[{datetime.datetime.now():%H:%M:%S}] {msg}")

        con = get_con()
        if relays is None:
            relays = [r for r in monitor.load_relays(con) if r.get("enabled", 1)]
        settings = load_settings(con)
        con.close()
        rows, best, _ = monitor.run_all(relays=relays, settings=settings, log=hook,
                                        control=CONTROL)
        if CONTROL.get("stop"):
            status = "stopped"
            task_note = "用户强制停止，已完成站点的分数已保留"
        else:
            summary = (f"{len(rows)} 个站点完成" if rows else "没有可用站点") + (
                f"，推荐 {best['label']}" if best else "，无推荐站点")
        return True
    except Exception as exc:
        status, task_note = "failed", f"评测线程异常：{type(exc).__name__}"
        raise
    finally:
        RUN_STATE["running"] = False
        RUN_STATE["paused"] = False
        RUN_STATE["task_id"] = None
        # 确保暂停的进程被恢复后再结束（防止残留挂起进程）
        if CONTROL.get("procs"):
            monitor.suspend_process(CONTROL, suspend=False)
        CONTROL["procs"] = []
        _finish_eval_task(task_id, status, note=task_note, summary=summary)


def scheduler_loop():
    """统一调度每日评测与 SVG 动画监控，每 30 秒检查一次。"""
    while True:
        try:
            con = get_con()
            s = load_settings(con)
            now = datetime.datetime.now()
            if s["schedule_enabled"]:
                if (now.strftime("%H:%M") >= s["schedule_time"]
                        and s["last_auto_date"] != now.date().isoformat()):
                    save_setting(con, "last_auto_date", now.date().isoformat())
                    con.close()
                    # 定时任务同样落库，重启后能区分「已完成」与「被重启打断」。
                    worker(print, task_id=_create_eval_task("scheduled"))
                    continue
            # SVG 监控按间隔运行；只在设定的监控时段内发起请求，时段外顺延到下一个时段开始。
            if s["svg_monitor_enabled"]:
                windows = s["svg_time_windows"]
                next_run = None
                if s["svg_next_run_at"]:
                    try:
                        next_run = datetime.datetime.fromisoformat(s["svg_next_run_at"])
                    except ValueError:
                        next_run = None
                if next_run is None:
                    next_run = plan_next_svg_run(now, windows, s["svg_interval_minutes"])
                    save_setting(con, "svg_next_run_at", next_run.isoformat(timespec="seconds"))
                elif now >= next_run:
                    if in_svg_time_window(now, windows):
                        result = start_svg_generation(trigger="scheduled")
                        if not result.get("ok") and result.get("code") != "running":
                            print(f"[svg] 自动监控未创建任务：{result['msg']}")
                    next_run = plan_next_svg_run(now, windows, s["svg_interval_minutes"])
                    save_setting(con, "svg_next_run_at", next_run.isoformat(timespec="seconds"))
            con.close()
        except Exception as e:  # 定时器守护线程不允许退出
            print(f"[scheduler] {e}")
        time.sleep(30)


# ---------------- 数据模型 ----------------

class RelayIn(BaseModel):
    """中转站新增/编辑请求体。"""
    name: str
    label: str
    protocol: Literal["openai", "openai-responses", "anthropic"] = "openai"
    baseUrl: str
    apiKey: str
    model: str
    enabled: bool = True
    reasoning_effort: ReasoningEffort | None = None


def _models_endpoint(base_url: str, protocol: str = "openai") -> str:
    """根据渠道 Base URL 组装 OpenAI/Anthropic 兼容的模型列表地址。"""
    base = (base_url or "").strip().rstrip("/")
    if not base:
        raise HTTPException(400, "Base URL 不能为空")
    if protocol == "anthropic" and not base.lower().endswith("/v1"):
        base = f"{base}/v1"
    return base if base.lower().endswith("/models") else f"{base}/models"


def fetch_relay_models(relay: dict) -> list[str]:
    """从上游拉取模型 ID；只返回可用于下拉选择的稳定字符串。"""
    protocol = relay.get("protocol", "openai")
    headers = {"Accept": "application/json"}
    api_key = str(relay.get("apiKey") or "").strip()
    if protocol == "anthropic":
        headers.update({"x-api-key": api_key, "anthropic-version": "2023-06-01"})
    else:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(
        _models_endpoint(relay.get("baseUrl", ""), protocol), headers=headers
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read(2 * 1024 * 1024).decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read(1200).decode("utf-8", errors="replace")
        print(f"[模型] 渠道 {relay.get('label', relay.get('name'))} 返回 HTTP {exc.code}")
        raise HTTPException(502, f"上游模型列表请求失败（HTTP {exc.code}）：{detail[:300]}") from exc
    except (urllib.error.URLError, TimeoutError, OSError, UnicodeError, json.JSONDecodeError) as exc:
        print(f"[模型] 渠道 {relay.get('label', relay.get('name'))} 拉取失败：{type(exc).__name__}")
        raise HTTPException(502, f"上游模型列表请求失败：{exc}") from exc

    raw_items = payload.get("data") if isinstance(payload, dict) else None
    if raw_items is None and isinstance(payload, dict):
        raw_items = payload.get("models")
    if not isinstance(raw_items, list):
        raise HTTPException(502, "上游返回格式不包含 data/models 模型列表")
    models = []
    for item in raw_items:
        value = item.get("id") if isinstance(item, dict) else item
        if isinstance(value, str) and value.strip() and value.strip() not in models:
            models.append(value.strip())
    if not models:
        raise HTTPException(502, "上游返回的模型列表为空")
    print(f"[模型] 渠道 {relay.get('label', relay.get('name'))} 已拉取 {len(models)} 个模型")
    return models


def _model_cache_entry(row):
    """把模型缓存行转换为前端可直接使用的结构。"""
    if not row:
        return None
    try:
        models = json.loads(row[1]) if row[1] else []
    except (TypeError, ValueError):
        models = []
    models = [item for item in models if isinstance(item, str) and item.strip()]
    fetched_at = row[2] or ""
    return {
        "models": models,
        "fetched_at": fetched_at,
        "stale": _model_cache_stale(fetched_at),
    }


def _model_cache_stale(fetched_at):
    """判断缓存是否超过后台刷新阈值；时间无法解析时按陈旧处理。"""
    seconds = _iso_seconds(fetched_at)
    if seconds is None:
        return True
    return (time.time() - seconds) > MODEL_CACHE_TTL_SECONDS


def load_relay_model_cache(con, relay_name=None):
    """读取模型缓存；单渠道返回一条，全部返回 name -> entry 字典。"""
    try:
        if relay_name is not None:
            row = con.execute(
                "SELECT relay, models, fetched_at FROM relay_models_cache WHERE relay=?",
                (relay_name,),
            ).fetchone()
            return _model_cache_entry(row)
        entries = {}
        for row in con.execute(
            "SELECT relay, models, fetched_at FROM relay_models_cache"
        ).fetchall():
            entries[row[0]] = _model_cache_entry(row)
        return entries
    except sqlite3.OperationalError:
        # 测试或极旧数据库可能还没有缓存表；按“无缓存”处理，不影响渠道列表读取。
        return None if relay_name is not None else {}


def save_relay_model_cache(con, relay_name, models, fetched_at=None):
    """写入模型清单缓存；只覆盖缓存表，不改动渠道配置和历史数据。"""
    con.execute(
        """CREATE TABLE IF NOT EXISTS relay_models_cache(
               relay TEXT PRIMARY KEY,
               models TEXT NOT NULL,
               fetched_at TEXT NOT NULL)"""
    )
    fetched_at = fetched_at or datetime.datetime.now().isoformat(timespec="seconds")
    payload = json.dumps(list(dict.fromkeys(models or [])), ensure_ascii=False)
    con.execute(
        """INSERT INTO relay_models_cache(relay, models, fetched_at)
           VALUES(?,?,?)
           ON CONFLICT(relay) DO UPDATE SET
               models=excluded.models, fetched_at=excluded.fetched_at""",
        (relay_name, payload, fetched_at),
    )
    con.commit()
    return fetched_at


class SettingsIn(BaseModel):
    """系统设置更新请求体。"""
    schedule_enabled: bool = True
    schedule_time: str = "09:00"
    baseline_days: int = 7
    min_history_days: int = 3
    drop_threshold: float = 8
    max_tokens: int | None = Field(default=None, ge=1, strict=True)
    max_input_tokens: int | None = Field(default=None, ge=1, strict=True)
    api_timeout_minutes: int | None = Field(
        default=None, ge=1, le=MAX_API_TIMEOUT_MINUTES, strict=True,
    )
    reasoning_effort: OpenAIReasoningEffort | None = None
    anthropic_reasoning_effort: AnthropicReasoningEffort | None = None
    concurrency: int = 5
    concurrency_fallback: int = 1
    station_parallel: int = 10
    svg_monitor_enabled: bool | None = None
    svg_interval_minutes: int | None = None
    svg_relay_max_active: int | None = Field(default=None, ge=1, le=10, strict=True)
    # 自动生成时段，如 [{"start": "08:00", "end": "12:00"}]；为空/缺省表示不修改。
    svg_time_windows: list[dict[str, str]] | list[str] | None = None
    # 绘制提示词与 AI 评分配置；缺省表示不修改。
    svg_drawing_prompt: str | None = None
    svg_review_enabled: bool | None = None
    svg_review_relay: str | None = None
    svg_review_fallback_relay: str | None = None
    svg_review_model: str | None = None
    svg_review_reasoning_effort: ReasoningEffort | None = None
    svg_review_retry_count: int | None = Field(default=None, ge=0, strict=True)
    svg_review_prompt: str | None = None
    # 异常通知：缺省表示不修改；地址留空并启用会被拒绝。
    webhook_enabled: bool | None = None
    webhook_url: str | None = None
    # 低分声音告警设置；缺省表示不修改。
    svg_score_alert_enabled: bool | None = None
    svg_score_alert_threshold: float | None = Field(default=None, ge=0, le=100)


class QuestionIn(BaseModel):
    """题库条目请求体。"""
    q: str
    answer: str


class ImportIn(BaseModel):
    """开源数据集导入请求体。"""
    source: str          # gsm8k / livebench-math
    count: int = 30      # 抽样题目数
    replace: bool = True # True=清空现有题库后导入


# ---------------- 中转站管理 API ----------------

def validate_relay_reasoning(body):
    """在写库之前校验协议与推理等级组合，继承默认值用空值表示。"""
    if body.reasoning_effort is not None:
        try:
            reasoning_params(body.protocol, body.reasoning_effort)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

@app.get("/api/relays")
def list_relays():
    """中转站列表（Key 脱敏返回），并附带本地模型清单缓存供页面秒开。"""
    con = get_con()
    relays = monitor.load_relays(con)
    settings = load_settings(con)
    model_cache = load_relay_model_cache(con)
    con.close()
    return [{
        **r, "apiKey": mask_key(r["apiKey"]),
        "enabled": bool(r.get("enabled", 1)),
        "effective_reasoning_effort": resolve_reasoning_effort(
            r, settings[reasoning_setting_key(r.get("protocol", "openai"))]
        ),
        "cached_models": (model_cache.get(r["name"]) or {}).get("models", []),
        "cached_models_fetched_at": (model_cache.get(r["name"]) or {}).get("fetched_at", ""),
        "cached_models_stale": (model_cache.get(r["name"]) or {}).get("stale", True),
    } for r in relays]


@app.get("/api/relays/{name}/models")
def list_relay_models(name: str, refresh: bool = False):
    """读取模型清单：默认只返回本地缓存，refresh=true 时才访问上游。"""
    con = get_con()
    relay = next((r for r in monitor.load_relays(con) if r["name"] == name), None)
    cache = load_relay_model_cache(con, name)
    con.close()
    if not relay:
        raise HTTPException(404, "中转站不存在")
    if not refresh:
        return {
            "ok": True, "relay": name,
            "models": (cache or {}).get("models", []),
            "current_model": relay.get("model", ""),
            "cached": True, "fallback": False,
            "fetched_at": (cache or {}).get("fetched_at", ""),
            "stale": (cache or {}).get("stale", True),
            "warning": None,
        }
    try:
        models = fetch_relay_models(relay)
    except HTTPException as exc:
        if cache and cache.get("models"):
            # 上游失败时回退缓存，前端据此展示缓存时间与警告，不阻断渠道切换/编辑。
            return {
                "ok": True, "relay": name, "models": cache["models"],
                "current_model": relay.get("model", ""),
                "cached": True, "fallback": True,
                "fetched_at": cache.get("fetched_at", ""), "stale": True,
                "warning": str(exc.detail),
            }
        raise
    except Exception as exc:
        # 请求头编码、本地网络栈等非 HTTPException 异常同样回退缓存，避免界面卡住。
        if cache and cache.get("models"):
            return {
                "ok": True, "relay": name, "models": cache["models"],
                "current_model": relay.get("model", ""),
                "cached": True, "fallback": True,
                "fetched_at": cache.get("fetched_at", ""), "stale": True,
                "warning": f"上游模型列表请求失败：{type(exc).__name__}",
            }
        raise HTTPException(502, f"上游模型列表请求失败：{type(exc).__name__}") from exc
    con = get_con()
    fetched_at = save_relay_model_cache(con, name, models)
    con.close()
    return {
        "ok": True, "relay": name, "models": models,
        "current_model": relay.get("model", ""),
        "cached": False, "fallback": False,
        "fetched_at": fetched_at, "stale": False, "warning": None,
    }


@app.post("/api/relays/{name}/models/refresh")
def refresh_relay_models(name: str):
    """手动刷新模型清单；失败时自动回退本地缓存。"""
    return list_relay_models(name, refresh=True)


def warm_relay_model_cache():
    """服务启动后在后台刷新陈旧缓存；并发受限，不阻塞页面与渠道编辑。"""
    con = get_con()
    relays = [dict(r) for r in monitor.load_relays(con)]
    cache = load_relay_model_cache(con)
    con.close()
    targets = [r for r in relays
               if not (cache.get(r["name"]) and not cache[r["name"]]["stale"])]
    if not targets:
        print("[模型] 本地缓存均在有效期内，跳过启动预热")
        return
    print(f"[模型] 启动后后台刷新 {len(targets)} 个渠道的模型清单")

    def refresh(relay):
        label = relay.get("label", relay.get("name"))
        try:
            models = fetch_relay_models(relay)
            con = get_con()
            save_relay_model_cache(con, relay["name"], models)
            con.close()
            print(f"[模型] 渠道 {label} 后台刷新完成：{len(models)} 个")
        except Exception as exc:
            print(f"[模型] 渠道 {label} 后台刷新失败，保留缓存：{type(exc).__name__}")

    # 上游模型接口容易触发限流，预热只开两个并发。
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(refresh, targets))


@app.post("/api/relays")
def add_relay(body: RelayIn):
    """新增中转站。name 已存在时报 409。"""
    validate_relay_reasoning(body)
    con = get_con()
    if con.execute("SELECT 1 FROM relays WHERE name=?", (body.name,)).fetchone():
        con.close()
        raise HTTPException(409, f"标识 {body.name} 已存在")
    con.execute(
        "INSERT INTO relays(name, label, protocol, baseUrl, apiKey, model, enabled, reasoning_effort) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (body.name.strip(), body.label.strip(), body.protocol,
         body.baseUrl.strip(), body.apiKey.strip(), body.model.strip(),
         1 if body.enabled else 0, body.reasoning_effort),
    )
    con.commit()
    con.close()
    print(f"[渠道] 已新增 {body.name}，{body.protocol} 推理等级：{body.reasoning_effort or '继承系统默认'}")
    return {"ok": True}


@app.put("/api/relays/{name}")
def update_relay(name: str, body: RelayIn):
    """编辑中转站。apiKey 传空字符串表示保持原 Key 不变。"""
    validate_relay_reasoning(body)
    con = get_con()
    old = con.execute(
        "SELECT apiKey, protocol, reasoning_effort, baseUrl FROM relays WHERE name=?", (name,)
    ).fetchone()
    if not old:
        con.close()
        raise HTTPException(404, "中转站不存在")
    api_key = body.apiKey.strip()
    if not api_key:  # 空 Key = 沿用旧值
        api_key = old[0]
    fields = getattr(body, "model_fields_set", None) or getattr(body, "__fields_set__", set())
    effort = body.reasoning_effort
    if "reasoning_effort" not in fields and body.protocol == old[1]:
        effort = old[2]
    new_name = body.name.strip()
    con.execute(
        "UPDATE relays SET name=?, label=?, protocol=?, baseUrl=?, apiKey=?, "
        "model=?, enabled=?, reasoning_effort=? WHERE name=?",
        (new_name, body.label.strip(), body.protocol,
         body.baseUrl.strip(), api_key, body.model.strip(),
         1 if body.enabled else 0, effort, name),
    )
    # 端点或协议变化后缓存不再可信；改名则迁移缓存键，避免误用旧渠道清单。
    try:
        if new_name != name:
            con.execute(
                "UPDATE OR REPLACE relay_models_cache SET relay=? WHERE relay=?",
                (new_name, name),
            )
        if body.protocol != old[1] or body.baseUrl.strip() != (old[3] or "").strip():
            con.execute("DELETE FROM relay_models_cache WHERE relay=?", (new_name,))
    except sqlite3.OperationalError:
        # 缓存表由 init_db 负责创建；测试或极旧数据库没有该表时不影响渠道保存。
        pass
    con.commit()
    con.close()
    print(f"[渠道] 已更新 {body.name}，{body.protocol} 推理等级：{effort or '继承系统默认'}")
    return {"ok": True}


@app.delete("/api/relays/{name}")
def delete_relay(name: str):
    """删除中转站（历史运行数据保留，可通过 name 关联查询）。"""
    con = get_con()
    if not con.execute("SELECT 1 FROM relays WHERE name=?", (name,)).fetchone():
        con.close()
        raise HTTPException(404, "中转站不存在")
    con.execute("DELETE FROM relays WHERE name=?", (name,))
    try:
        con.execute("DELETE FROM relay_models_cache WHERE relay=?", (name,))
    except sqlite3.OperationalError:
        pass
    con.commit()
    con.close()
    return {"ok": True}


# ---------------- 题库 API ----------------

@app.get("/api/questions")
def list_questions():
    """返回「活动版本」的题目列表。"""
    con = get_con()
    monitor.ensure_question_versions(con)
    vid = monitor.active_question_version(con)
    items = []
    if vid is not None:
        items = [{"id": i, "q": q, "answer": a, "qtype": qt or "math",
                  "entry_point": ep}
                 for i, q, a, qt, ep in con.execute(
            "SELECT id, q, answer, qtype, entry_point FROM questions "
            "WHERE version_id=? ORDER BY id", (vid,))]
    con.close()
    return items


@app.post("/api/questions")
def add_question(body: QuestionIn):
    """手动新增题目（加入当前活动版本）。"""
    con = get_con()
    monitor.ensure_question_versions(con)
    vid = monitor.active_question_version(con)
    if vid is None:
        con.close()
        raise HTTPException(400, "没有可用版本，请先导入数据集")
    cur = con.execute(
        "INSERT INTO questions(q, answer, version_id) VALUES(?,?,?)",
        (body.q.strip(), body.answer.strip(), vid))
    con.commit()
    qid = cur.lastrowid
    con.close()
    return {"ok": True, "id": qid}


@app.delete("/api/questions/{qid}")
def delete_question(qid: int):
    """删除题目。"""
    con = get_con()
    con.execute("DELETE FROM questions WHERE id=?", (qid,))
    con.commit()
    con.close()
    return {"ok": True}


@app.get("/api/datasets")
def dataset_sources():
    """返回可选的开源数据源列表。"""
    return datasets.list_sources()


@app.get("/api/questions/versions")
def list_question_versions():
    """题库版本列表（含题数与是否活动版本，倒序）。"""
    con = get_con()
    monitor.ensure_question_versions(con)
    active = monitor.active_question_version(con)
    rows = con.execute(
        """SELECT v.id, v.label, v.source, v.created_at, COUNT(q.id) AS count
           FROM question_versions v
           LEFT JOIN questions q ON q.version_id = v.id
           GROUP BY v.id ORDER BY v.id DESC"""
    ).fetchall()
    con.close()
    return [{"id": r[0], "label": r[1], "source": r[2], "created_at": r[3],
             "count": r[4], "active": r[0] == active} for r in rows]


@app.post("/api/questions/versions/{vid}/activate")
def activate_question_version(vid: int):
    """恢复（切换活动）题库版本为指定历史版本。"""
    con = get_con()
    monitor.ensure_question_versions(con)
    if not con.execute("SELECT 1 FROM question_versions WHERE id=?", (vid,)).fetchone():
        con.close()
        raise HTTPException(404, "版本不存在")
    if con.execute("SELECT COUNT(*) FROM questions WHERE version_id=?", (vid,)).fetchone()[0] == 0:
        con.close()
        raise HTTPException(400, "该版本下没有题目")
    save_setting(con, "active_question_version", vid)
    con.close()
    return {"ok": True, "active_version": vid}


@app.delete("/api/questions/versions/{vid}")
def delete_question_version(vid: int):
    """删除非活动的题库版本及其题目。"""
    con = get_con()
    monitor.ensure_question_versions(con)
    active = monitor.active_question_version(con)
    if vid == active:
        con.close()
        raise HTTPException(400, "不能删除当前活动版本")
    if not con.execute("SELECT 1 FROM question_versions WHERE id=?", (vid,)).fetchone():
        con.close()
        raise HTTPException(404, "版本不存在")
    con.execute("DELETE FROM questions WHERE version_id=?", (vid,))
    con.execute("DELETE FROM question_versions WHERE id=?", (vid,))
    con.commit()
    con.close()
    return {"ok": True}


@app.post("/api/questions/import")
def import_questions(body: ImportIn):
    """从开源数据集抽样，创建为「新版本」并设为活动（旧版本保留可恢复）。"""
    if body.count < 1 or body.count > 200:
        raise HTTPException(400, "抽样数量需在 1-200 之间")
    try:
        items = datasets.import_dataset(body.source, body.count)
    except Exception as e:
        raise HTTPException(502, f"数据集下载失败: {e}")
    if not items:
        raise HTTPException(502, "数据集中没有符合条件的题目")
    con = get_con()
    monitor.ensure_question_versions(con)
    now = datetime.datetime.now()
    label = f"{body.source} {len(items)}题 {now:%m-%d %H:%M}"
    cur = con.execute(
        "INSERT INTO question_versions(label, source, created_at) VALUES(?,?,?)",
        (label, body.source, now.isoformat(timespec="seconds")),
    )
    vid = cur.lastrowid
    for it in items:
        # 编程题额外存储判分 payload（test）与入口函数名
        con.execute(
            "INSERT INTO questions(q, answer, version_id, qtype, test, entry_point) "
            "VALUES(?,?,?,?,?,?)",
            (it["q"], it.get("answer", ""), vid, it.get("qtype", "math"),
             it.get("test"), it.get("entry_point")))
    save_setting(con, "active_question_version", vid)
    if not body.replace:
        # 兼容旧参数：追加模式同样落在新版本下（版本模型中无追加语义，等同替换）
        pass
    con.commit()
    con.close()
    return {"ok": True, "imported": len(items), "version_id": vid,
            "version_label": label, "source": body.source}


# ---------------- 设置 / 运行 / 数据 API ----------------

@app.get("/api/settings")
def read_settings():
    """读取系统设置。"""
    con = get_con()
    s = load_settings(con)
    con.close()
    return s


@app.put("/api/settings")
def update_settings(body: SettingsIn):
    """更新系统设置（含定时时间）。"""
    # 校验时间格式 HH:MM
    try:
        datetime.datetime.strptime(body.schedule_time, "%H:%M")
    except ValueError:
        raise HTTPException(400, "定时时间格式应为 HH:MM")
    con = get_con()
    review_relay = body.svg_review_relay.strip() if body.svg_review_relay is not None else None
    fallback_relay = body.svg_review_fallback_relay.strip() if body.svg_review_fallback_relay is not None else None
    if review_relay is not None or fallback_relay is not None:
        # 读取、校验和保存渠道对使用同一个写事务，避免并发设置反向覆盖。
        con.execute("BEGIN IMMEDIATE")
        saved_relays = dict(con.execute("SELECT key, value FROM settings WHERE key IN (?, ?)",
                                      ("svg_review_relay", "svg_review_fallback_relay")))
        for relay_name in (review_relay, fallback_relay):
            if relay_name and not con.execute("SELECT 1 FROM relays WHERE name=?", (relay_name,)).fetchone():
                con.close()
                raise HTTPException(400, f"评分渠道不存在：{relay_name}")
        primary = saved_relays.get("svg_review_relay", "") if review_relay is None else review_relay
        fallback = saved_relays.get("svg_review_fallback_relay", "") if fallback_relay is None else fallback_relay
        if primary and primary == fallback:
            con.close()
            raise HTTPException(400, "主评分渠道和备用评分渠道必须不同")
        con.executemany(
            "INSERT INTO settings(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (("svg_review_relay", primary), ("svg_review_fallback_relay", fallback)),
        )
        con.commit()
    save_setting(con, "schedule_enabled", 1 if body.schedule_enabled else 0)
    save_setting(con, "schedule_time", body.schedule_time)
    save_setting(con, "baseline_days", body.baseline_days)
    save_setting(con, "min_history_days", body.min_history_days)
    save_setting(con, "drop_threshold", body.drop_threshold)
    if body.max_tokens is not None:
        save_setting(con, "max_tokens", body.max_tokens)
        print(f"[设置] 全局最大输出 Token 已更新：{body.max_tokens}")
    if body.max_input_tokens is not None:
        save_setting(con, "max_input_tokens", body.max_input_tokens)
        print(f"[设置] 全局输入 Token 预算已更新：{body.max_input_tokens}（输入完整发送，不本地截断）")
    if body.api_timeout_minutes is not None:
        save_setting(con, "api_timeout_minutes", body.api_timeout_minutes)
        print(f"[设置] 全局 API 请求超时已更新：{body.api_timeout_minutes} 分钟（新请求生效）")
    if body.reasoning_effort is not None:
        save_setting(con, "reasoning_effort", body.reasoning_effort)
        print(f"[设置] OpenAI 默认推理等级已更新：{body.reasoning_effort}")
    if body.anthropic_reasoning_effort is not None:
        save_setting(con, "anthropic_reasoning_effort", body.anthropic_reasoning_effort)
        print(f"[设置] Anthropic 默认推理等级已更新：{body.anthropic_reasoning_effort}")
    save_setting(con, "concurrency", max(1, min(body.concurrency, 20)))
    save_setting(con, "concurrency_fallback", 1)
    save_setting(con, "station_parallel", max(1, min(body.station_parallel, 10)))
    if body.svg_monitor_enabled is not None:
        save_setting(con, "svg_monitor_enabled", 1 if body.svg_monitor_enabled else 0)
    if body.svg_interval_minutes is not None:
        save_setting(con, "svg_interval_minutes", max(1, min(body.svg_interval_minutes, 1440)))
    if body.svg_relay_max_active is not None:
        save_setting(con, "svg_relay_max_active", max(1, min(body.svg_relay_max_active, 10)))
        print(f"[设置] 同一渠道 SVG 并行上限已更新：{body.svg_relay_max_active} 个")
    if body.svg_time_windows is not None:
        try:
            windows = normalize_svg_time_windows(body.svg_time_windows)
        except ValueError as exc:
            con.close()
            raise HTTPException(400, str(exc))
        save_setting(con, "svg_time_windows", json.dumps(windows, ensure_ascii=False))
    if body.svg_drawing_prompt is not None:
        # 留空表示使用内置绘图提示词；保存内置文本，页面刷新后仍能看到完整内容。
        save_setting(
            con, "svg_drawing_prompt",
            body.svg_drawing_prompt.strip() or svg_artwork.USER_PROMPT,
        )
    if body.svg_review_enabled is not None:
        save_setting(con, "svg_review_enabled", 1 if body.svg_review_enabled else 0)
    if body.svg_review_model is not None:
        save_setting(con, "svg_review_model", body.svg_review_model.strip())
    if body.svg_review_reasoning_effort is not None:
        save_setting(con, "svg_review_reasoning_effort", body.svg_review_reasoning_effort)
    if body.svg_review_retry_count is not None:
        save_setting(con, "svg_review_retry_count", body.svg_review_retry_count)
        print(f"[设置] 动画评分失败后立即重试次数已更新：{body.svg_review_retry_count}")
    if body.svg_review_prompt is not None:
        prompt = body.svg_review_prompt.strip()
        if prompt in svg_review.BUILT_IN_REVIEW_PROMPTS:
            prompt = ""
        save_setting(con, "svg_review_prompt", prompt)
    if body.webhook_enabled is not None or body.webhook_url is not None:
        current = load_settings(con)
        enabled = current["webhook_enabled"] if body.webhook_enabled is None else body.webhook_enabled
        url = current["webhook_url"] if body.webhook_url is None else body.webhook_url.strip()
        if url and not url.lower().startswith(("http://", "https://")):
            con.close()
            raise HTTPException(400, "Webhook 地址必须以 http:// 或 https:// 开头")
        if enabled and not url:
            con.close()
            raise HTTPException(400, "启用异常通知前请先填写 Webhook 地址")
        save_setting(con, "webhook_enabled", 1 if enabled else 0)
        save_setting(con, "webhook_url", url)
        print(f"[设置] 异常通知已{'启用' if enabled else '关闭'}")
    if body.svg_score_alert_enabled is not None:
        save_setting(con, "svg_score_alert_enabled", 1 if body.svg_score_alert_enabled else 0)
        print(f"[设置] SVG 低分声音告警已{'开启' if body.svg_score_alert_enabled else '关闭'}")
    if body.svg_score_alert_threshold is not None:
        save_setting(con, "svg_score_alert_threshold", body.svg_score_alert_threshold)
        print(f"[设置] SVG 低分告警阈值已更新：{body.svg_score_alert_threshold:g} 分")
    # 周期或时段变更后，立即按新配置重算下一次自动生成时间。
    if body.svg_interval_minutes is not None or body.svg_time_windows is not None:
        current = load_settings(con)
        next_run = plan_next_svg_run(
            datetime.datetime.now(), current["svg_time_windows"], current["svg_interval_minutes"]
        )
        save_setting(con, "svg_next_run_at", next_run.isoformat(timespec="seconds"))
    # 修改时间后允许当天重新触发（清空防重复标记）
    save_setting(con, "last_auto_date", "")
    con.close()
    return {"ok": True}


@app.get("/api/notifications")
def notification_records(limit: int = 20):
    """最近的关键状态推送记录（含失败原因），供设置页查看。"""
    con = get_con()
    try:
        items = notify.list_notifications(con, limit)
    finally:
        con.close()
    return {"items": items}


class RunIn(BaseModel):
    """触发评测请求体：允许本次任务按渠道临时指定模型。"""
    relays: list[str] | None = None
    models: dict[str, str] | None = None


class SVGGenerateIn(BaseModel):
    """SVG 动画生成请求；缺省时为全部启用渠道。"""
    relays: list[str] | None = None
    models: dict[str, str] | None = None


class SVGAnnotationIn(BaseModel):
    """人工标注只接收一句备注；证据由服务端从生成记录整体快照。"""
    note: str = Field(default="", max_length=SVG_ANNOTATION_NOTE_LIMIT)


@app.get("/api/svg-generations")
def svg_generations(limit: int = 50):
    """返回 SVG 动画生成表格数据和当前轮询状态。"""
    return list_svg_generations(limit)


@app.post("/api/svg-generations/generate")
def generate_svg_animation(body: SVGGenerateIn | None = None):
    """手动生成鹈鹕骑车动画，可在非自动到期时间立即执行。"""
    relay_names = body.relays if body and body.relays else None
    return start_svg_generation(trigger="manual", relay_names=relay_names,
                                model_overrides=body.models if body else None)


@app.get("/api/svg-generations/{generation_id}/preview")
def svg_generation_preview(generation_id: int):
    """返回已完成 SVG；iframe 使用 sandbox，避免模型内容影响管理页面。"""
    con = get_con()
    row = con.execute(
        "SELECT status, svg_content FROM svg_generations WHERE id=?", (generation_id,)
    ).fetchone()
    con.close()
    if not row:
        raise HTTPException(404, "生成记录不存在")
    if row[0] != "completed" or not row[1]:
        raise HTTPException(409, "该记录尚未生成完成")
    return Response(
        content=row[1],
        media_type="image/svg+xml",
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src data:;",
        },
    )


@app.get("/api/svg-generations/{generation_id}/failure-log")
def svg_generation_failure_log(generation_id: int):
    """下载本地失败证据；旧记录没有原始响应时不生成伪造日志。"""
    con = sqlite3.connect(monitor.DB_PATH, timeout=10)
    try:
        row = con.execute(
            "SELECT status FROM svg_generations WHERE id=?", (generation_id,),
        ).fetchone()
    finally:
        con.close()
    if not row:
        raise HTTPException(404, "生成记录不存在")
    if row[0] != "failed":
        raise HTTPException(409, "该记录不是失败状态")
    path = _svg_failure_log_path(generation_id)
    if not path.is_file():
        raise HTTPException(404, "该记录没有保留失败日志，历史响应无法补回")
    return FileResponse(
        path, media_type="text/plain; charset=utf-8",
        filename=f"svg-generation-{generation_id}-failure.log",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


@app.get("/api/svg-generations/{generation_id}/render")
def svg_generation_render(generation_id: int):
    """返回评分时实际送审的渲染图；历史记录或渲染失败时明确提示。"""
    path = _svg_render_path(generation_id)
    if not path.is_file():
        raise HTTPException(404, "该记录没有留存评分渲染图，历史记录无法补回")
    return FileResponse(
        path, media_type="image/png",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


@app.post("/api/svg-generations/{generation_id}/annotation")
def annotate_svg_generation(generation_id: int, body: SVGAnnotationIn | None = None):
    """一键把当前记录标为「这次不对」，同时留存完整评分证据。"""
    return create_svg_annotation(generation_id, body.note if body else "")


@app.patch("/api/svg-generations/{generation_id}/annotation")
def edit_svg_annotation(generation_id: int, body: SVGAnnotationIn):
    """只补充或修改备注，不改动首次标注时留存的可复现证据。"""
    return update_svg_annotation(generation_id, body.note)


@app.delete("/api/svg-generations/{generation_id}/annotation")
def remove_svg_annotation(generation_id: int):
    """取消标注并清理该样本独占的渲染图副本。"""
    return delete_svg_annotation(generation_id)


@app.get("/api/svg-annotations")
def svg_annotations(relay: str = "", model: str = "", start: str = "", end: str = "", limit: int = 200):
    """样本库列表：按渠道、模型与标注时间筛选。"""
    return list_svg_annotations(relay, model, start, end, limit)


@app.get("/api/svg-annotations/export")
def svg_annotations_export(relay: str = "", model: str = "", start: str = "", end: str = ""):
    """导出当前筛选条件内的 JSONL 样本；每行内嵌 SVG 与实际评分渲染图。"""
    content = export_svg_annotations_jsonl(relay, model, start, end)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    return Response(
        content=content,
        media_type="application/x-ndjson",
        headers={
            "Content-Disposition": f'attachment; filename="svg-samples-{stamp}.jsonl"',
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/svg-annotations/{annotation_id}/render")
def svg_annotation_render(annotation_id: int):
    """读取样本创建时复制的渲染图，不受后续重新评分影响。"""
    con = sqlite3.connect(monitor.DB_PATH, timeout=10)
    try:
        row = con.execute(
            "SELECT render_path FROM svg_annotations WHERE id=?", (annotation_id,),
        ).fetchone()
    finally:
        con.close()
    if not row or not row[0]:
        raise HTTPException(404, "该样本没有留存渲染图")
    path = (monitor.DATA_DIR / row[0]).resolve()
    root = _svg_sample_root().resolve()
    if root not in path.parents or not path.is_file():
        raise HTTPException(404, "该样本的渲染图文件不存在")
    return FileResponse(
        path, media_type="image/png",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


@app.get("/api/svg-annotations/{annotation_id}/svg")
def svg_annotation_source(annotation_id: int):
    """读取样本创建时快照的原始 SVG。"""
    con = sqlite3.connect(monitor.DB_PATH, timeout=10)
    try:
        row = con.execute(
            "SELECT svg_content FROM svg_annotations WHERE id=?", (annotation_id,),
        ).fetchone()
    finally:
        con.close()
    if not row or not row[0]:
        raise HTTPException(404, "该样本没有留存原始 SVG")
    return Response(
        content=row[0],
        media_type="image/svg+xml",
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src data:;",
        },
    )


@app.post("/api/run")
def trigger_run(body: RunIn = None):
    """手动触发评测（可指定站点子集；后台执行，前端轮询进度）。"""
    if RUN_STATE["running"]:
        return {"ok": False, "msg": "评测正在进行中"}

    selected = None
    if body and body.relays:
        # 校验指定的站点都存在
        con = get_con()
        all_relays = {r["name"]: r for r in monitor.load_relays(con)}
        con.close()
        missing = [n for n in body.relays if n not in all_relays]
        if missing:
            return {"ok": False, "msg": f"站点不存在: {', '.join(missing)}"}
        selected = [dict(all_relays[n]) for n in body.relays]
        if not selected:
            return {"ok": False, "msg": "没有选中的站点"}

    task_id = _start_eval_task(selected, "manual",
                               models=body.models if body else None)
    names = [r["label"] for r in selected] if selected else "全部启用站点"
    return {"ok": True, "msg": f"已开始评测：{names}", "task_id": task_id}


@app.get("/api/run/tasks")
def list_eval_tasks(limit: int = 20):
    """评测任务记录：区分正常完成、失败、停止与重启中断。"""
    con = _eval_task_conn()
    try:
        items = eval_tasks.list_tasks(con, limit)
    finally:
        con.close()
    return {"items": items}


@app.post("/api/run/tasks/{task_id}/rerun")
def rerun_eval_task(task_id: int):
    """一键重跑：沿用原任务的站点范围，重新创建一个新任务。"""
    if RUN_STATE["running"]:
        return {"ok": False, "msg": "评测正在进行中"}
    con = get_con()
    task = eval_tasks.get_task(con, task_id)
    if not task:
        con.close()
        raise HTTPException(404, "评测任务不存在")
    names = task.get("relays")
    all_relays = {r["name"]: r for r in monitor.load_relays(con)}
    con.close()

    if names:
        missing = [n for n in names if n not in all_relays]
        selected = [dict(all_relays[n]) for n in names if n in all_relays]
        if not selected:
            return {"ok": False, "msg": "原任务涉及的站点已全部删除，无法重跑"}
        if missing:
            print(f"[评测] 重跑任务 #{task_id} 跳过已删除站点：{', '.join(missing)}")
    else:
        selected = None
    new_task_id = _start_eval_task(selected, "rerun")
    return {"ok": True, "msg": f"已重新开始评测（原任务 #{task_id}）",
            "task_id": new_task_id}


@app.post("/api/run/pause")
def pause_run():
    """暂停评测：优先挂起当前 promptfoo 子进程（真暂停），否则站点边界等待。"""
    if not RUN_STATE["running"]:
        return {"ok": False, "msg": "没有进行中的评测"}
    if RUN_STATE["paused"]:
        return {"ok": False, "msg": "已处于暂停状态"}
    RUN_STATE["paused"] = True
    CONTROL["paused"] = True
    hard = monitor.suspend_process(CONTROL, suspend=True)
    mode = f"已挂起 {hard} 个评测进程" if hard else "将在未开始的站点前等待"
    RUN_STATE["log"].append(f"[{datetime.datetime.now():%H:%M:%S}] [暂停] {mode}")
    return {"ok": True, "msg": f"暂停请求已生效（{mode}）"}


@app.post("/api/run/resume")
def resume_run():
    """继续评测：恢复被挂起的子进程并清除暂停标记。"""
    if not RUN_STATE["running"]:
        return {"ok": False, "msg": "没有进行中的评测"}
    if not RUN_STATE["paused"]:
        return {"ok": False, "msg": "当前不在暂停状态"}
    monitor.suspend_process(CONTROL, suspend=False)
    RUN_STATE["paused"] = False
    CONTROL["paused"] = False
    RUN_STATE["log"].append(f"[{datetime.datetime.now():%H:%M:%S}] [继续] 评测恢复运行")
    return {"ok": True, "msg": "已继续评测"}


@app.post("/api/run/stop")
def stop_run():
    """强制停止评测：杀掉全部并行子进程并跳过剩余站点。"""
    if not RUN_STATE["running"]:
        return {"ok": False, "msg": "没有进行中的评测"}
    CONTROL["stop"] = True
    # 若处于挂起状态先恢复再杀，避免杀不掉挂起进程
    if RUN_STATE["paused"]:
        monitor.suspend_process(CONTROL, suspend=False)
        RUN_STATE["paused"] = False
        CONTROL["paused"] = False
    killed = monitor.kill_all_processes(CONTROL)
    RUN_STATE["log"].append(f"[{datetime.datetime.now():%H:%M:%S}] [强制停止] "
                            f"已终止评测（{killed} 个进程）")
    return {"ok": True, "msg": "已请求强制停止"}


@app.get("/api/run/status")
def run_status():
    """查询评测运行状态与日志（含暂停标记）。"""
    return {**RUN_STATE, "can_pause": RUN_STATE["running"]}


@app.get("/api/days")
def list_days():
    """有历史数据的日期列表（倒序，供前端日期选择）。"""
    con = get_con()
    days = [d for (d,) in con.execute(
        "SELECT DISTINCT date FROM runs ORDER BY date DESC")]
    con.close()
    return days


@app.get("/api/day/{date_str}")
def day_detail(date_str: str):
    """某日各站详情 + 近 N 天走势 + 当日推荐。"""
    con = get_con()
    relays = monitor.load_relays(con)
    known = {relay["name"] for relay in relays}
    historical = con.execute(
        "SELECT DISTINCT relay FROM runs ORDER BY relay"
    ).fetchall()
    for (name,) in historical:
        if name in known:
            continue
        # 已删除的站点：仅当该日期有真实评测数据时才显示（保留历史可见性），
        # 没有数据的日期不显示，避免已删站点以「无数据」混入当日表格
        if monitor.aggregate_day(con, name, date_str) is None:
            continue
        snapshot = con.execute(
            "SELECT relay_label, model_id FROM runs WHERE relay=? "
            "ORDER BY id DESC LIMIT 1", (name,),
        ).fetchone()
        relays.append({
            "name": name,
            "label": (snapshot[0] if snapshot and snapshot[0] else name),
            "model": (snapshot[1] if snapshot and snapshot[1] else "未记录"),
            "enabled": 0,
        })
    settings = load_settings(con)
    rows = evaluate_day(con, relays, date_str, settings)
    days = [d for (d,) in con.execute(
        "SELECT DISTINCT date FROM runs ORDER BY date DESC LIMIT 30")]

    # 走势：每站全部历史 (date, 日均分) 序列（一天多次评测聚合为日均分）
    trends = {}
    for r in relays:
        raw = con.execute(
            "SELECT date, score, total FROM runs "
            "WHERE relay=? AND score IS NOT NULL ORDER BY date",
            (r["name"],),
        ).fetchall()
        if raw:
            by_date = {}
            for d, s, t in raw:
                by_date.setdefault(d, []).append((s, t or 0))
            pts = []
            for d in sorted(by_date):
                items = by_date[d]
                w = sum(t for _, t in items)
                pts.append((d, round(sum(s * t for s, t in items) / w, 1) if w > 0
                            else round(sum(s for s, _ in items) / len(items), 1)))
            trends[r["name"]] = {"label": r["label"], "points": pts}

    # 当日推荐（复用 monitor.pick_best 的行结构；可能返回 None=全部异常）
    best, note = None, ""
    if rows:
        fake_rows = [{**r} for r in rows]
        best, note = monitor.pick_best(fake_rows)
        if best is not None:
            best = {"label": best["label"], "name": best["name"],
                    "score": best["score"], "status": best["status"]}
    con.close()
    return {"date": date_str, "rows": rows, "trends": trends,
            "best": best, "note": note, "days": days,
            "reports": {
                "html": (monitor.REPORT_DIR / f"{date_str}.html").exists(),
                "markdown": (monitor.REPORT_DIR / f"{date_str}.md").exists(),
            }}


@app.get("/api/report/{date_str}")
def get_report(date_str: str, format: Literal["html", "markdown"] = "html"):
    """返回某日日报；format=markdown 时以附件形式下载 Markdown 版本。"""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str):
        raise HTTPException(400, "日期格式应为 YYYY-MM-DD")
    if format == "markdown":
        path = monitor.REPORT_DIR / f"{date_str}.md"
        if not path.exists():
            raise HTTPException(404, "该日期只有 HTML 日报（历史日报没有 Markdown 版本）")
        return FileResponse(
            path, media_type="text/markdown; charset=utf-8",
            filename=f"relay-report-{date_str}.md",
        )
    path = monitor.REPORT_DIR / f"{date_str}.html"
    if not path.exists():
        raise HTTPException(404, "该日期没有日报")
    return FileResponse(path, media_type="text/html")


# ---------------- 静态页面 ----------------

# 管理界面的静态资源（背景底图、Logo 等），挂载在 /static 下供 index.html 引用。
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


@app.get("/")
def index():
    """返回管理界面首页。"""
    if not INDEX_PATH.exists():
        return JSONResponse({"error": "static/index.html 不存在"}, status_code=500)
    return FileResponse(INDEX_PATH)


# ---------------- 启动 ----------------

@app.on_event("startup")
def on_startup():
    """服务启动时恢复 SVG 状态并拉起统一定时器线程。"""
    con = get_con()
    settings = load_settings(con)
    if settings["svg_monitor_enabled"] and not settings["svg_next_run_at"]:
        next_run = plan_next_svg_run(
            datetime.datetime.now(), settings["svg_time_windows"], settings["svg_interval_minutes"]
        )
        save_setting(con, "svg_next_run_at", next_run.isoformat(timespec="seconds"))
    # 重启后进程内状态已丢失：把未结束的评测任务标记为已中断，页面可一键重跑。
    recover_eval_tasks(con)
    con.close()
    recover_svg_generations()
    threading.Thread(target=scheduler_loop, daemon=True).start()
    threading.Thread(target=warm_relay_model_cache, daemon=True).start()
    print("内置定时器已启动（每 30 秒检查评测和 SVG 动画到期状态）")


if __name__ == "__main__":
    print("中转站质量监控系统: http://127.0.0.1:8787")
    uvicorn.run(app, host="127.0.0.1", port=8787, log_level="warning")
