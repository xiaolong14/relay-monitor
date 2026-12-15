# -*- coding: utf-8 -*-
"""
中转站质量每日监控（promptfoo 封装脚本）

整体流程：
1. 读取 config.json（中转站列表 + 固定题库 + 阈值设置）
2. 为每个中转站生成单 provider 的 promptfoo 配置，调用 promptfoo eval 跑固定题库
3. 解析评分结果，写入本地 SQLite（data/history.db）
4. 将今日分数与近 N 天滑动基线对比，判断「正常 / 疑似掺水 / 恢复」
5. 生成 HTML + Markdown 双格式日报（reports/日期.html / 日期.md），并推荐当前最优中转站
6. 关键状态切换（新增疑似掺水 / 已恢复）按设置推送 Webhook

依赖：Node.js 20.18.1+ 与本地 promptfoo、Python 3.10+（安装 requirements.txt）
"""

import collections
import datetime
import html
import json
import os
import re
import shutil
import sqlite3
import statistics
import subprocess
import sys
import time
from concurrent import futures
from pathlib import Path

from relay_monitor import eval_tasks, notify
from relay_monitor.app_paths import RESOURCE_DIR, USER_DATA_DIR
from relay_monitor.request_options import (
    DEFAULT_MAX_INPUT_TOKENS, DEFAULT_MAX_OUTPUT_TOKENS, token_budget,
    DEFAULT_API_TIMEOUT_MINUTES, api_timeout_seconds,
    DEFAULT_REASONING_EFFORT, reasoning_setting_key, resolve_reasoning_effort,
    openai_chat_params, anthropic_message_params, responses_params, normalize_base_url,
)

# ---------------- 目录与文件路径常量 ----------------
BASE_DIR = RESOURCE_DIR
CONFIG_PATH = BASE_DIR / "config.json"
DEFAULT_QUESTIONS_PATH = BASE_DIR / "resources" / "default_aime_30.json"
PROVIDERS_DIR = BASE_DIR / "providers"
GEN_DIR = USER_DATA_DIR / "generated"      # promptfoo 生成的配置与结果
DATA_DIR = USER_DATA_DIR / "data"          # SQLite 历史库目录
REPORT_DIR = USER_DATA_DIR / "reports"     # HTML 日报输出目录
DB_PATH = DATA_DIR / "history.db"


def load_config():
    """读取并校验 config.json，缺少文件或关键配置时给出明确提示后退出。"""
    if not CONFIG_PATH.exists():
        sys.exit("缺少 config.json，请在 relay-monitor 目录下创建并填写中转站信息")
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    if not cfg.get("relays"):
        sys.exit("config.json 中没有配置任何中转站（relays 为空）")
    if not cfg.get("questions"):
        sys.exit("config.json 中没有题库（questions 为空）")
    return cfg


def yaml_str(value):
    """把任意值序列化为 YAML 安全的双引号字符串（JSON 双引号串是合法 YAML）。"""
    return json.dumps(str(value), ensure_ascii=False)


def gen_provider_yaml(relay, questions, max_tokens=DEFAULT_MAX_OUTPUT_TOKENS,
                      reasoning_effort=DEFAULT_REASONING_EFFORT,
                      api_timeout_minutes=DEFAULT_API_TIMEOUT_MINUTES):
    """为单个中转站生成 promptfoo 的 YAML 配置内容（单 provider + 固定测试题）。

    协议字段按模型能力下发：推理模型才带 reasoning 参数，非推理模型才带 temperature；
    max_tokens 与 max_completion_tokens 只发送其中一个，避免上游判为非法字段组合。
    Anthropic 使用 SDK 基础地址（去掉 /v1），由 SDK 自行拼接 /v1/messages。
    """
    protocol = relay.get("protocol", "openai")
    reasoning_effort = resolve_reasoning_effort(relay, reasoning_effort)
    max_tokens = token_budget(max_tokens, "输出 Token 预算")
    timeout_ms = api_timeout_seconds(api_timeout_minutes) * 1000
    if protocol == "anthropic":
        # 原生 Anthropic provider 未暴露 SDK 超时设置，通过适配器保留其请求和判分行为。
        provider_id = str(PROVIDERS_DIR / "anthropic_provider.cjs")
        params = anthropic_message_params(relay["model"], reasoning_effort)
    elif protocol == "openai-responses":
        # 项目内适配器负责解析 Responses SSE，并统一请求超时和错误格式。
        provider_id = str(PROVIDERS_DIR / "openai_responses_provider.cjs")
        params = responses_params(relay["model"], reasoning_effort)
    else:
        # 项目内适配器严格按配置字段构造请求体，不再依赖 promptfoo 按模型名猜测。
        provider_id = str(PROVIDERS_DIR / "openai_chat_provider.cjs")
        params = openai_chat_params(relay["model"], reasoning_effort)

    lines = [
        "description: " + yaml_str(f"每日监控-{relay['label']}"),
        "prompts:",
        "  - " + yaml_str("{{question}}"),
        "providers:",
        "  - id: " + yaml_str(provider_id),
        "    label: " + yaml_str(relay["label"]),
        "    config:",
        "      apiBaseUrl: " + yaml_str(normalize_base_url(protocol, relay["baseUrl"])),
        "      apiKey: " + yaml_str(relay["apiKey"]),
        "      model: " + yaml_str(relay["model"]),
    ]
    if protocol == "openai-responses":
        lines.append("      max_output_tokens: " + str(max_tokens))
        lines.append("      requestTimeoutMs: " + str(timeout_ms))
        lines.append("      stream: true")
        if params:
            lines.append("      reasoning_effort: " + yaml_str(params["reasoning"]["effort"]))
    elif protocol == "anthropic":
        lines.append("      max_tokens: " + str(max_tokens))
        lines.append("      requestTimeoutMs: " + str(timeout_ms))
        lines.append("      showThinking: false")
        if params["thinking"]:
            lines.append("      thinking: " + json.dumps(params["thinking"]))
        if params["output_config"]:
            lines.append("      extra_body: " + json.dumps({"output_config": params["output_config"]}))
    else:
        lines.append("      max_tokens_field: " + yaml_str(params["max_tokens_field"]))
        lines.append("      max_tokens: " + str(max_tokens))
        lines.append("      requestTimeoutMs: " + str(timeout_ms))
        lines.append("      stream: true")
        if params["reasoning_effort"]:
            lines.append("      reasoning_effort: " + yaml_str(params["reasoning_effort"]))
        if params["temperature"] is not None:
            lines.append("      temperature: " + str(params["temperature"]))
    lines.append("tests:")
    for item in questions:
        ans = str(item.get("answer") or "").strip()
        # 编程题：判分在本地真实执行代码完成（codegrade），promptfoo 断言恒真，
        # 其 success 仅反映 API 是否正常返回，最终分数由本地判分覆盖
        if item.get("qtype") == "code":
            assert_lines = [
                "      - type: javascript",
                "        value: " + yaml_str("\nreturn true;"),
            ]
            lines += [
                "  - vars:",
                "      question: " + yaml_str(item["q"]),
                "    assert:",
            ] + assert_lines
            continue
        # 纯数字答案用数值精确匹配（防止答案 72 误匹配 172）；其他答案用 contains
        # 注意：promptfoo 的 javascript 断言要求代码以 return 开头（函数体形式）
        if re.fullmatch(r"-?\d+(\.\d+)?", ans):
            # 注意：promptfoo 仅当代码包含换行时才按"函数体"解析，
            # 单行会被包成 return (表达式) 导致语法错误，因此前置一个换行
            js_code = (
                "\nreturn ((output||'').match(/-?\\d+(?:\\.\\d+)?/g) || [])"
                f".map(Number).includes(Number('{ans}'));"
            )
            assert_lines = [
                "      - type: javascript",
                "        value: " + yaml_str(js_code),
            ]
        else:
            assert_lines = [
                "      - type: contains",
                "        value: " + yaml_str(ans),
            ]
        lines += [
            "  - vars:",
            "      question: " + yaml_str(item["q"]),
            "    assert:",
        ] + assert_lines
    return "\n".join(lines) + "\n"


def _result_rows(data):
    """返回 promptfoo 结果对象中的逐题结果列表。"""
    rows = data.get("results") or []
    if isinstance(rows, dict):
        rows = rows.get("results", [])
    return rows if isinstance(rows, list) else []


def _rate_limited_questions(out_json):
    """返回真正因 429 且未获得模型输出的失败题目文本。"""
    try:
        with open(out_json, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return []
    questions = []
    for r in _result_rows(data):
        err = str(r.get("error") or "")
        output = (r.get("response") or {}).get("output")
        is_rate_limit = "429" in err or "rate limit" in err.lower() or "too many requests" in err.lower()
        if is_rate_limit and (output is None or not str(output).strip()):
            question = ((r.get("vars") or {}).get("question") or
                        ((r.get("testCase") or {}).get("vars") or {}).get("question"))
            if question:
                questions.append(question)
    return list(dict.fromkeys(questions))


def _merge_retry_results(original_path, retry_path, retry_questions):
    """用并发 1 的重测结果替换原结果中对应的 429 失败题。"""
    with open(original_path, "r", encoding="utf-8") as f:
        original = json.load(f)
    with open(retry_path, "r", encoding="utf-8") as f:
        retry = json.load(f)
    replacement = {}
    for row in _result_rows(retry):
        question = ((row.get("vars") or {}).get("question") or
                    ((row.get("testCase") or {}).get("vars") or {}).get("question"))
        if question:
            replacement[question] = row
    rows = _result_rows(original)
    for index, row in enumerate(rows):
        question = ((row.get("vars") or {}).get("question") or
                    ((row.get("testCase") or {}).get("vars") or {}).get("question"))
        if question in retry_questions and question in replacement:
            rows[index] = replacement[question]
    with open(original_path, "w", encoding="utf-8") as f:
        json.dump(original, f, ensure_ascii=False)


def grade_code_questions(out_json, questions, log=print):
    """对结果文件中的编程题执行本地真实代码判分（EvalPlus diff-testing）。

    promptfoo 对编程题只负责调 API 拿输出（断言恒真）；本函数把每道编程题的
    模型输出提取代码、与参考实现在强化输入上对比执行，通过则 1 分否则 0 分，
    并回写结果 JSON。真错误题（无输出）保持原状不参与计分。
    判分并行执行（模型代码沙箱子进程，超时 30 秒）。
    """
    payload_by_q = {}
    for item in questions or []:
        if item.get("qtype") == "code" and item.get("test"):
            try:
                payload_by_q[item["q"]] = json.loads(item["test"])
            except Exception:
                continue
    if not payload_by_q:
        return  # 本轮无编程题
    try:
        with open(out_json, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return
    rows = _result_rows(data)
    targets = []  # (行索引, payload, 模型输出)
    for i, r in enumerate(rows):
        question = ((r.get("vars") or {}).get("question") or
                    ((r.get("testCase") or {}).get("vars") or {}).get("question"))
        payload = payload_by_q.get(question)
        if payload is None:
            continue
        output = (r.get("response") or {}).get("output")
        if output is None or not str(output).strip():
            continue  # 真错误（超时/限流等未作答）：不计分逻辑保持不变
        targets.append((i, payload, str(output)))
    if not targets:
        return

    from relay_monitor import codegrade
    results = {}
    with futures.ThreadPoolExecutor(max_workers=6) as pool:
        future_map = {
            pool.submit(codegrade.grade, output, payload): i
            for i, payload, output in targets
        }
        for fut in futures.as_completed(future_map):
            i = future_map[fut]
            try:
                results[i] = bool(fut.result())
            except Exception:
                results[i] = False

    passed = 0
    for i, ok in results.items():
        row = rows[i]
        row["score"] = 1.0 if ok else 0.0
        row["success"] = ok
        # 兼容 promptfoo 的嵌套 gradingResult 结构（若有）
        gr = row.get("gradingResult")
        if isinstance(gr, dict):
            gr["pass"] = ok
            gr["score"] = 1.0 if ok else 0.0
            if not ok:
                gr["reason"] = "本地代码执行判分未通过"
        passed += 1 if ok else 0
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    log(f"编程题本地判分完成：{passed}/{len(results)} 通过（沙箱执行强化测试）")


def new_control():
    """创建一个评测控制字典（线程间共享）。

    键说明：stop=请求停止；paused=请求暂停；procs=当前全部 promptfoo 子进程列表
    （并行评测时多个站点各一个进程，暂停/停止作用于全部）。
    """
    return {"stop": False, "paused": False, "procs": []}


def suspend_process(control, suspend=True):
    """挂起/恢复当前全部 promptfoo 子进程（真·进程级暂停，依赖 psutil）。

    返回成功操作的进程数；无子进程/无 psutil 时返回 0
    （此时暂停退化为「站点边界协作式暂停」）。
    """
    procs = (control or {}).get("procs") or []
    if not procs:
        return 0
    try:
        import psutil
    except ImportError:
        return 0
    ok = 0
    for proc in list(procs):
        try:
            p = psutil.Process(proc.pid)
            if p.status() == psutil.STATUS_ZOMBIE:
                continue
            if suspend:
                p.suspend()
            else:
                p.resume()
            ok += 1
        except Exception:
            continue
    return ok


def kill_all_processes(control):
    """杀掉控制字典中登记的全部子进程（强制停止用）。"""
    procs = (control or {}).get("procs") or []
    killed = 0
    for proc in list(procs):
        try:
            proc.kill()
            killed += 1
        except Exception:
            continue
    return killed


def _run_streaming(cmd, log=print, control=None, pf_config_dir=None,
                   api_timeout_minutes=DEFAULT_API_TIMEOUT_MINUTES):
    """流式执行 promptfoo 命令：逐行读取输出，解析逐题进度并按批回报。

    进度来源：LOG_LEVEL=debug 时 promptfoo 逐题打印
    「Eval #N complete (M of T)」。每完成 5 题打一条进度，结束时打最终进度。
    control 非空时：把子进程登记到 control["procs"]（支持并行多进程），
    读行循环中检测 control["stop"] 即 kill 子进程实现强制停止。
    pf_config_dir 指定 promptfoo 独立配置目录（并行时隔离各自的 SQLite DB）。
    返回 (returncode, 输出末尾文本)；输出仅保留最近 60 行用于错误诊断。
    """
    timeout_seconds = api_timeout_seconds(api_timeout_minutes)
    env = {**os.environ, "LOG_LEVEL": "debug", "PROMPTFOO_LOG_LEVEL": "debug",
           "REQUEST_TIMEOUT_MS": str(timeout_seconds * 1000)}
    if pf_config_dir:
        Path(pf_config_dir).mkdir(parents=True, exist_ok=True)
        env["PROMPTFOO_CONFIG_DIR"] = str(pf_config_dir)
    popen_options = {}
    if sys.platform == "win32" and getattr(sys, "frozen", False):
        popen_options["creationflags"] = subprocess.CREATE_NO_WINDOW
    proc = subprocess.Popen(
        cmd + ["--no-progress-bar"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="ignore",
        cwd=str(GEN_DIR),
        env=env,
        **popen_options,
    )
    if control is not None:
        control["procs"].append(proc)
    progress_re = re.compile(r"Eval #\d+ complete \((\d+) of (\d+)\)")
    tail = collections.deque(maxlen=60)  # 保留最近 60 行用于报错
    done = last_reported = 0
    total = None
    retry_count = 0   # 瞬时失败但已自动重试的次数（非题目失败）
    fatal_count = 0   # 重试耗尽、题目彻底失败的次数

    # Anthropic SDK 默认最多重试两次且期间可能无日志，预留三次请求及退避余量。
    # 看门狗只兜底进程挂起；单次 API 超时由请求层负责，暂停时间不计入无输出时间。
    watchdog_seconds = max(300, timeout_seconds * 3 + 180)
    state = {"last_activity": time.monotonic(), "killed": False}
    def _watchdog():
        """每 15 秒检查一次输出活跃时间，超时则杀进程。"""
        while True:
            time.sleep(15)
            if proc.poll() is not None:
                return
            if control is not None and control.get("paused"):
                state["last_activity"] = time.monotonic()
                continue
            if time.monotonic() - state["last_activity"] > watchdog_seconds:
                proc.kill()
                state["killed"] = True
                return
    import threading as _th
    wd = _th.Thread(target=_watchdog, daemon=True)
    wd.start()

    try:
        for line in proc.stdout:
            line = line.rstrip()
            tail.append(line)
            state["last_activity"] = time.monotonic()
            # 强制停止：杀掉子进程并退出读取循环
            if control is not None and control.get("stop"):
                proc.kill()
                break
            # 区分瞬时重试与彻底失败：
            # - promptfoo 自动重试（默认4次）打 "Request ... failed (attempt #N), retrying"
            #   和 "Rate limited on URL ... waiting before retry" —— 大多能重试成功
            # - 重试耗尽才打 "Request failed after N retries" —— 这才是题目失败
            low = line.lower()
            if "failed (attempt #" in low or "rate limited on url" in low \
                    or "rate limited, waiting" in low:
                retry_count += 1
            elif "request failed after" in low and "retries" in low:
                fatal_count += 1
            m = progress_re.search(line)
            if m:
                done, total = int(m.group(1)), int(m.group(2))
                # 每完成 5 题汇报一次；最后一题必汇报
                if done % 5 == 0 or done == total:
                    if done != last_reported:
                        parts = []
                        if retry_count:
                            parts.append(f"自动重试 {retry_count} 次")
                        if fatal_count:
                            parts.append(f"{fatal_count} 题请求失败")
                        extra = f"（{'，'.join(parts)}）" if parts else ""
                        log(f"进度 {done}/{total}{extra}")
                        last_reported = done
    finally:
        proc.wait()
        if state.get("killed"):
            message = (f"评测进程连续 {watchdog_seconds // 60} 分钟无输出，已终止"
                       f"（单次 API 请求超时 {timeout_seconds // 60} 分钟）")
            log(message)
            tail.append(message)
        if control is not None and proc in control["procs"]:
            control["procs"].remove(proc)
    return proc.returncode, "\n".join(tail)


def run_promptfoo(yaml_path, concurrency=5, fallback_concurrency=1, log=print,
                  control=None, tag=None, relay=None, questions=None,
                  max_tokens=DEFAULT_MAX_OUTPUT_TOKENS,
                  reasoning_effort=DEFAULT_REASONING_EFFORT,
                  api_timeout_minutes=DEFAULT_API_TIMEOUT_MINUTES):
    """调用 promptfoo eval 执行测试并解析结果。

    返回 (score, passed, total, latency_ms, error_info)。
    - tag 为站点标识：并行评测时用独立的输出文件（results_{tag}.json）与
      promptfoo 配置目录（pfhome_{tag}，隔离各自的 SQLite DB，避免锁冲突）
    - 通过 node 直接运行本地 promptfoo 入口（规避含空格路径下 cmd /c 的解析问题）
    - 实时进度：流式读取输出，每完成 5 题通过 log 回调打一条进度
    - 并发控制：先用 concurrency（默认 5）执行；若有题目因 429 未获得输出，
      立即将这些失败题以并发 1 增量重测，成功题和普通答错题不会重复请求
    - 退出码约定：0=全部通过，100=完成但有失败题（正常计分），其余视为执行错误
    - 优先带 --no-cache 保证真实调用 API；旧版本不识别时自动去掉该参数重试
    - control["stop"] 被置位时：杀掉子进程并以 SystemExit("已停止") 终止
    """
    bundled_node = BASE_DIR / "node_runtime" / ("node.exe" if sys.platform == "win32" else "bin/node")
    node_exe = str(bundled_node) if bundled_node.exists() else shutil.which("node")
    main_js = BASE_DIR / "node_modules" / "promptfoo" / "dist" / "src" / "main.js"
    if node_exe and main_js.exists():
        launcher = [node_exe, str(main_js)]
    else:
        exe = shutil.which("promptfoo")
        if not exe:
            sys.exit("未找到 promptfoo，请在项目目录执行: npm install promptfoo（需要 Node.js 18+）")
        launcher = [exe]

    # 并行隔离：每站独立的结果文件与 promptfoo 配置目录
    if tag:
        out_json = GEN_DIR / f"results_{tag}.json"
        pf_dir = GEN_DIR / f"pfhome_{tag}"
    else:
        out_json = GEN_DIR / "results.json"
        pf_dir = None
    base_cmd = launcher + ["eval", "-c", str(yaml_path), "-o", str(out_json),
                           "-j", str(concurrency)]

    # 首轮：流式执行（实时进度）；--no-cache 不被识别时去掉该参数重试
    rc, out_tail = 1, ""
    for extra in (["--no-cache"], []):
        rc, out_tail = _run_streaming(base_cmd + extra, log=log, control=control,
                                      pf_config_dir=pf_dir, api_timeout_minutes=api_timeout_minutes)
        # 用户请求停止：不再重试/降级，直接终止
        if control is not None and control.get("stop"):
            sys.exit("已停止")
        if rc in (0, 100):
            if not extra:
                print("警告：当前 promptfoo 不支持 --no-cache，若每日结果完全相同请升级")
            break
    if rc not in (0, 100):
        print("[promptfoo]", out_tail[-1500:])
        sys.exit(f"promptfoo eval 执行失败（{yaml_path.name}），请检查 baseUrl/key/模型名是否正确")

    rate_questions = _rate_limited_questions(out_json)
    if rate_questions and relay and questions:
        retry_items = [item for item in questions if item.get("q") in set(rate_questions)]
        retry_yaml = GEN_DIR / f"retry_429_{tag or 'single'}.yaml"
        retry_json = GEN_DIR / f"retry_429_{tag or 'single'}.json"
        retry_yaml.write_text(
            gen_provider_yaml(relay, retry_items, max_tokens, reasoning_effort, api_timeout_minutes),
            encoding="utf-8"
        )
        log(f"检测到 {len(retry_items)} 题遭遇 429，立即降为并发 1，仅重新评测失败题")
        fallback_cmd = launcher + ["eval", "-c", str(retry_yaml), "-o", str(retry_json),
                                   "-j", "1", "--no-cache"]
        rc, out_tail = _run_streaming(fallback_cmd, log=log, control=control,
                                      pf_config_dir=pf_dir, api_timeout_minutes=api_timeout_minutes)
        if control is not None and control.get("stop"):
            sys.exit("已停止")
        if rc not in (0, 100):
            print("[promptfoo]", out_tail[-1500:])
            sys.exit(f"promptfoo eval 执行失败（{yaml_path.name}），请检查 baseUrl/key/模型名是否正确")
        _merge_retry_results(out_json, retry_json, set(rate_questions))
        remaining = len(_rate_limited_questions(out_json))
        log(f"429 失败题增量重测完成，恢复 {len(retry_items) - remaining} 题，仍失败 {remaining} 题")

    # 编程题：本地沙箱真实执行判分（在 429 合并后、汇总前覆盖分数）
    grade_code_questions(out_json, questions, log=log)

    return parse_results(out_json)


def classify_error(err_text):
    """把 promptfoo 的错误文本归类为简短的中文说明（用于日志/标注）。"""
    t = (err_text or "").lower()
    if "timeout" in t or "timed out" in t or "etimedout" in t:
        return "请求超时"
    if "429" in t or "rate limit" in t or "too many requests" in t:
        return "限流(429)"
    if "401" in t or "unauthorized" in t or "api key" in t or "invalid_api_key" in t:
        return "认证失败(Key无效)"
    if "404" in t or "not found" in t or "model" in t and ("not" in t and "exist" in t):
        return "模型或路径不存在"
    if "econnrefused" in t or "enotfound" in t or "network" in t or "fetch failed" in t or "econnreset" in t:
        return "网络连接失败"
    if "abort" in t or "cancelled" in t or "canceled" in t:
        return "请求被中断"
    return "API错误"


def parse_results(path):
    """解析 promptfoo 输出的 JSON，汇总为分数、通过数、延迟与错误统计。

    返回 (score, passed, total, latency, error_info)：
    - 真错误题（超时/限流/网络失败等模型未作答：output 为空）不计入分母
    - 注意：promptfoo 会把「断言失败（答错）」也写入 error 字段——这类题
      模型有正常输出，必须按 0 分计入分母（否则分数虚高）
    - error_info 为 None（无真错误）或 dict{count, detail, ratio}
    """
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)

    rows = data.get("results") or []
    # 兼容不同版本输出结构：results 可能是列表，也可能嵌套在 results.results
    if isinstance(rows, dict):
        rows = rows.get("results", [])
    if not rows:
        sys.exit("promptfoo 结果为空，请检查题库与中转站配置")

    scores, latencies = [], []
    passed = 0
    errors = []  # [(错误类型, 原始文本前80字符)] — 仅真错误（模型未作答）
    for r in rows:
        err = r.get("error")
        output = (r.get("response") or {}).get("output")
        has_output = output is not None and str(output).strip() != ""
        if err and not has_output:
            # 真错误（无模型输出）：不参与计分
            err_text = err if isinstance(err, str) else json.dumps(err, ensure_ascii=False)
            errors.append((classify_error(err_text), err_text[:80]))
            continue
        # 正常作答（含答错）：计入分母
        s = r.get("score")
        if s is None:
            s = 1 if r.get("success") else 0
        scores.append(float(s))
        if r.get("success"):
            passed += 1
        if r.get("latencyMs"):
            latencies.append(float(r["latencyMs"]))

    valid = len(scores)
    if valid == 0:
        # 全部出错：无有效作答，分数置 None 由上层标注
        score = None
    else:
        score = round(sum(scores) / valid * 100, 1)
    latency = round(sum(latencies) / len(latencies)) if latencies else 0

    error_info = None
    if errors:
        # 汇总错误类型计数，如 "请求超时×3"
        counter = collections.Counter(et for et, _ in errors)
        detail = "、".join(f"{et}×{n}" for et, n in counter.most_common())
        error_info = {
            "count": len(errors),
            "detail": detail,
            "ratio": round(len(errors) / len(rows), 3),
        }
    return score, passed, valid, latency, error_info


def init_relay_schema(con):
    """统一初始化和迁移渠道配置，旧渠道以空值继承系统默认推理等级。"""
    con.execute(
        """CREATE TABLE IF NOT EXISTS relays(
               name TEXT PRIMARY KEY,
               label TEXT NOT NULL,
               protocol TEXT NOT NULL DEFAULT 'openai',
               baseUrl TEXT NOT NULL,
               apiKey TEXT NOT NULL,
               model TEXT NOT NULL,
               enabled INTEGER NOT NULL DEFAULT 1,
               reasoning_effort TEXT)"""
    )
    columns = {row[1] for row in con.execute("PRAGMA table_info(relays)")}
    if "reasoning_effort" not in columns:
        con.execute("ALTER TABLE relays ADD COLUMN reasoning_effort TEXT")
        con.commit()
        print("[渠道] 已迁移推理等级字段，现有渠道继承系统默认值")


def migrate_token_budget_settings(con):
    """一次性升级旧版默认输出预算；保留用户单独设定的数值和后续修改。"""
    rows = dict(con.execute("SELECT key, value FROM settings").fetchall())
    if rows.get("token_budget_defaults_version") == "1":
        return rows
    if rows.get("max_tokens") == "512":
        rows["max_tokens"] = str(DEFAULT_MAX_OUTPUT_TOKENS)
        con.execute("UPDATE settings SET value=? WHERE key='max_tokens'", (rows["max_tokens"],))
        print(f"[设置迁移] 旧版默认输出额度 512 已升级为 {DEFAULT_MAX_OUTPUT_TOKENS} Token")
    con.execute(
        "INSERT OR REPLACE INTO settings(key, value) VALUES('token_budget_defaults_version', '1')"
    )
    con.commit()
    rows["token_budget_defaults_version"] = "1"
    return rows


def init_db():
    """初始化全部 SQLite 基础表，并兼容历史运行表结构迁移。"""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.execute(
        "CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)"
    )
    # 渠道可用模型清单缓存：重启后先用缓存渲染，后台再刷新，避免每次启动都撞上游限流。
    con.execute(
        """CREATE TABLE IF NOT EXISTS relay_models_cache(
               relay TEXT PRIMARY KEY,
               models TEXT NOT NULL,
               fetched_at TEXT NOT NULL)"""
    )
    init_relay_schema(con)
    con.execute(
        """CREATE TABLE IF NOT EXISTS questions(
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               q TEXT NOT NULL,
               answer TEXT NOT NULL,
               version_id INTEGER,
               qtype TEXT NOT NULL DEFAULT 'math',
               test TEXT,
               entry_point TEXT)"""
    )
    # 旧表迁移：补充编程题判分所需列（math 为默认题型，旧数据不受影响）
    q_cols = [r[1] for r in con.execute("PRAGMA table_info(questions)")]
    if q_cols and "qtype" not in q_cols:
        con.execute("ALTER TABLE questions ADD COLUMN qtype TEXT NOT NULL DEFAULT 'math'")
        con.execute("ALTER TABLE questions ADD COLUMN test TEXT")
        con.execute("ALTER TABLE questions ADD COLUMN entry_point TEXT")
    con.execute(
        """CREATE TABLE IF NOT EXISTS question_versions(
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               label TEXT NOT NULL,
               source TEXT DEFAULT '',
               created_at TEXT NOT NULL)"""
    )
    con.execute(
        """CREATE TABLE IF NOT EXISTS runs(
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               run_id INTEGER NOT NULL,
               date TEXT NOT NULL,
               relay TEXT NOT NULL,
               relay_label TEXT,
               model_id TEXT,
               score REAL,
               passed INTEGER,
               total INTEGER,
               latency_ms REAL,
               error_detail TEXT,
               created_at TEXT NOT NULL)"""
    )
    # AI SVG 动画生成记录：保留渠道快照和完整状态，支持重启后继续查看历史。
    con.execute(
        """CREATE TABLE IF NOT EXISTS svg_generations(
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               relay TEXT NOT NULL,
               relay_label TEXT,
               model_id TEXT,
               status TEXT NOT NULL,
               trigger TEXT NOT NULL DEFAULT 'manual',
               svg_content TEXT,
               error_detail TEXT,
               requested_at TEXT NOT NULL,
               started_at TEXT,
               completed_at TEXT,
               score REAL,
               score_detail TEXT,
               reasoning_effort TEXT,
               draw_prompt TEXT,
               generation_params TEXT,
               scored_at TEXT,
               attempts INTEGER NOT NULL DEFAULT 1)"""
    )
    # 旧表迁移：补充自动重试次数列，历史记录统一按 1 次尝试计。
    svg_cols = [r[1] for r in con.execute("PRAGMA table_info(svg_generations)")]
    if "attempts" not in svg_cols:
        con.execute("ALTER TABLE svg_generations ADD COLUMN attempts INTEGER NOT NULL DEFAULT 1")
        print("[svg] 数据迁移：已为生成记录补充 attempts 列")
    # 旧表迁移：补充本地规范判分总分与分项明细，历史记录保持 NULL。
    for column, ddl in (
        ("score", "ALTER TABLE svg_generations ADD COLUMN score REAL"),
        ("score_detail", "ALTER TABLE svg_generations ADD COLUMN score_detail TEXT"),
        ("reasoning_effort", "ALTER TABLE svg_generations ADD COLUMN reasoning_effort TEXT"),
        ("draw_prompt", "ALTER TABLE svg_generations ADD COLUMN draw_prompt TEXT"),
        ("generation_params", "ALTER TABLE svg_generations ADD COLUMN generation_params TEXT"),
        ("scored_at", "ALTER TABLE svg_generations ADD COLUMN scored_at TEXT"),
    ):
        if column not in svg_cols:
            con.execute(ddl)
            print(f"[svg] 数据迁移：已为生成记录补充 {column} 列")
    # 人工标注样本：创建时把评估时看到的成品图、SVG 与评分元数据整体快照，
    # 后续重新评分只更新生成记录，不会回写这里的证据。
    con.execute(
        """CREATE TABLE IF NOT EXISTS svg_annotations(
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               generation_id INTEGER NOT NULL UNIQUE,
               created_at TEXT NOT NULL,
               updated_at TEXT,
               annotator TEXT NOT NULL,
               note TEXT NOT NULL DEFAULT '',
               relay TEXT,
               relay_label TEXT,
               draw_model TEXT,
               draw_reasoning_effort TEXT,
               draw_prompt TEXT,
               generation_params TEXT,
               protocol TEXT,
               requested_at TEXT,
               generated_at TEXT,
               trigger TEXT,
               attempts INTEGER,
               score REAL,
               score_detail TEXT,
               scored_at TEXT,
               review_model TEXT,
               review_relay TEXT,
               review_relay_label TEXT,
               review_reasoning_effort TEXT,
               rubric_version TEXT,
               score_label TEXT,
               svg_content TEXT,
               svg_sha256 TEXT,
               render_path TEXT,
               render_sha256 TEXT)"""
    )
    con.execute(
        "CREATE INDEX IF NOT EXISTS ix_svg_annotations_created "
        "ON svg_annotations(created_at)"
    )
    # 同一渠道现在允许并行多个任务，旧的“每渠道只能有一个活动任务”唯一索引必须移除；
    # 排队与并发上限由服务端调度器控制，迁移过程不改写任何历史记录。
    old_index = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name='ux_svg_generations_active_relay'"
    ).fetchone()
    if old_index:
        con.execute("DROP INDEX ux_svg_generations_active_relay")
        print("[svg] 数据迁移：已移除单渠道唯一活动任务索引，改由调度器控制并发与排队")
    con.execute(
        """CREATE INDEX IF NOT EXISTS ix_svg_generations_relay_status
           ON svg_generations(relay, status)"""
    )
    # 旧表迁移：无 run_id 列（旧主键 date+relay，一天只存一次）→ 重建为多次记录表
    cols = [r[1] for r in con.execute("PRAGMA table_info(runs)")]
    if cols and "run_id" not in cols:
        con.execute("ALTER TABLE runs RENAME TO runs_old")
        con.execute(
            """CREATE TABLE runs(
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   run_id INTEGER NOT NULL,
                   date TEXT NOT NULL,
                   relay TEXT NOT NULL,
                   relay_label TEXT,
                   model_id TEXT,
                   score REAL,
                   passed INTEGER,
                   total INTEGER,
                   latency_ms REAL,
                   error_detail TEXT,
                   created_at TEXT NOT NULL)"""
        )
        # 旧数据每行视为独立一次评测；error_detail 列不存在时补 NULL
        has_err = "error_detail" in cols
        err_col = "error_detail" if has_err else "NULL"
        con.execute(
            f"""INSERT INTO runs(run_id, date, relay, score, passed, total,
                                latency_ms, error_detail, created_at)
                SELECT rowid, date, relay, score, passed, total,
                       latency_ms, {err_col}, date || ' 00:00:00'
                FROM runs_old"""
        )
        con.execute("DROP TABLE runs_old")
    # 旧表迁移：补充 relay_label 与 model_id，历史记录保持空值。
    cols = [r[1] for r in con.execute("PRAGMA table_info(runs)")]
    if "relay_label" not in cols:
        con.execute("ALTER TABLE runs ADD COLUMN relay_label TEXT")
    if "model_id" not in cols:
        con.execute("ALTER TABLE runs ADD COLUMN model_id TEXT")
    # 评测任务记录与 Webhook 推送记录：重启恢复、去重与失败留痕依赖这两张表。
    eval_tasks.ensure_schema(con)
    notify.ensure_schema(con)
    con.commit()
    return con


def aggregate_day(con, relay_name, date_str):
    """聚合某站某天的全部评测记录。

    返回 dict：score=加权平均分（按有效题数加权），passed/total=求和，
    latency=平均延迟，error_detail=去重合并的错误说明，count=评测次数，
    runs=每次评测明细列表；无记录返回 None。
    """
    rows = con.execute(
        "SELECT run_id, score, passed, total, latency_ms, error_detail, created_at, "
        "relay_label, model_id "
        "FROM runs WHERE relay=? AND date=? ORDER BY id",
        (relay_name, date_str),
    ).fetchall()
    if not rows:
        return None

    valid = [r for r in rows if r[1] is not None]
    if valid:
        # 加权平均：题目多的那次评测权重更大
        weights = [(r[3] or 0) for r in valid]
        if sum(weights) > 0:
            score = round(sum(r[1] * (r[3] or 0) for r in valid) / sum(weights), 1)
        else:
            score = round(sum(r[1] for r in valid) / len(valid), 1)
    else:
        score = None  # 全部出错，无有效分数

    passed_sum = sum(r[2] or 0 for r in rows)
    total_sum = sum(r[3] or 0 for r in rows)
    lats = [r[4] for r in rows if r[4]]
    latency = round(sum(lats) / len(lats)) if lats else 0
    errors = [r[5] for r in rows if r[5]]
    error_detail = "；".join(dict.fromkeys(errors)) if errors else None

    runs = [{
        "run_id": r[0], "score": r[1], "passed": r[2], "total": r[3],
        "latency": r[4], "error": r[5], "time": (r[6] or "")[11:16],
        "relay_label": r[7] or relay_name, "model_id": r[8] or "未记录",
    } for r in rows]
    return {
        "score": score, "passed": passed_sum, "total": total_sum,
        "latency": latency, "error_detail": error_detail,
        "count": len(rows), "runs": runs,
    }


def ensure_question_versions(con):
    """迁移题库表以支持多版本：建 question_versions 表、questions 增加
    version_id 列，并把存量题目打包为一个「初始题库」版本（只执行一次）。"""
    con.execute(
        """CREATE TABLE IF NOT EXISTS question_versions(
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               label TEXT NOT NULL,
               source TEXT DEFAULT '',
               created_at TEXT NOT NULL)"""
    )
    cols = [r[1] for r in con.execute("PRAGMA table_info(questions)")]
    if cols and "version_id" not in cols:
        con.execute("ALTER TABLE questions ADD COLUMN version_id INTEGER")
        now = datetime.datetime.now().isoformat(timespec="seconds")
        cur = con.execute(
            "INSERT INTO question_versions(label, source, created_at) VALUES(?,?,?)",
            ("初始题库", "config", now),
        )
        con.execute("UPDATE questions SET version_id=?", (cur.lastrowid,))
    con.commit()


def active_question_version(con):
    """返回当前活动的题库版本 id（settings 里未指定时取最新版本）。"""
    row = con.execute(
        "SELECT value FROM settings WHERE key='active_question_version'"
    ).fetchone()
    if row and row[0]:
        return int(row[0])
    row = con.execute("SELECT MAX(id) FROM question_versions").fetchone()
    return row[0] if row and row[0] else None


def load_questions(con):
    """读取活动题库；全新数据库默认导入固定的 AIME 30 题版本。"""
    con.execute(
        "CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)"
    )
    ensure_question_versions(con)
    vid = active_question_version(con)
    if vid is not None:
        rows = con.execute(
            "SELECT q, answer, qtype, test, entry_point FROM questions "
            "WHERE version_id=? ORDER BY id", (vid,)
        ).fetchall()
        if rows:
            return [{"q": q, "answer": a, "qtype": qt or "math",
                     "test": t, "entry_point": ep}
                    for q, a, qt, t, ep in rows]
    if DEFAULT_QUESTIONS_PATH.exists():
        with open(DEFAULT_QUESTIONS_PATH, "r", encoding="utf-8") as f:
            items = json.load(f)
        label = "aime 30题 默认题库"
        source = "aime"
    else:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            items = json.load(f).get("questions", [])
        label = "config 初始题库"
        source = "config"
    if not items:
        return []
    now = datetime.datetime.now().isoformat(timespec="seconds")
    cur = con.execute(
        "INSERT INTO question_versions(label, source, created_at) VALUES(?,?,?)",
        (label, source, now),
    )
    vid = cur.lastrowid
    for it in items:
        con.execute("INSERT INTO questions(q, answer, version_id) VALUES(?,?,?)",
                    (it["q"], it["answer"], vid))
    con.execute(
        "INSERT OR REPLACE INTO settings(key, value) VALUES('active_question_version',?)",
        (str(vid),),
    )
    con.commit()
    return items


def load_relays(con):
    """优先从数据库读中转站列表；库为空时用 config.json 初始化并返回。"""
    init_relay_schema(con)
    rows = con.execute(
        "SELECT name, label, protocol, baseUrl, apiKey, model, enabled, reasoning_effort "
        "FROM relays ORDER BY rowid"
    ).fetchall()
    if rows:
        return [dict(zip(("name", "label", "protocol", "baseUrl", "apiKey",
                          "model", "enabled", "reasoning_effort"), r)) for r in rows]
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    for r in cfg.get("relays", []):
        con.execute(
            "INSERT INTO relays(name, label, protocol, baseUrl, apiKey, model, enabled, reasoning_effort) "
            "VALUES(?,?,?,?,?,?,1,?)",
            (r["name"], r["label"], r.get("protocol", "openai"),
             r["baseUrl"], r["apiKey"], r["model"], r.get("reasoning_effort")),
        )
    con.commit()
    return cfg.get("relays", [])


def scores_before(con, relay_name, date_str, limit):
    """取某日期之前（不含当天）最近 N 天的 (date, 日均分) 记录，按日期倒序。

    一天多次评测时按当日加权平均聚合为单日分数。
    """
    rows = con.execute(
        "SELECT date, score, total FROM runs "
        "WHERE relay=? AND date<? AND score IS NOT NULL ORDER BY date DESC",
        (relay_name, date_str),
    ).fetchall()
    # 按日期聚合加权平均分
    by_date = {}
    for d, s, t in rows:
        by_date.setdefault(d, []).append((s, t or 0))
    daily = []
    for d, items in by_date.items():
        w = sum(t for _, t in items)
        if w > 0:
            daily.append((d, round(sum(s * t for s, t in items) / w, 1)))
        else:
            daily.append((d, round(sum(s for s, _ in items) / len(items), 1)))
    daily.sort(key=lambda x: x[0], reverse=True)
    return daily[:limit]


def day_status(con, relay_name, date_str, settings):
    """计算某站点某一天的状态（基于当天全部评测的聚合分）。

    返回 (状态, 基线, 当日聚合分)。状态取值：无数据 / 观察期 / 正常 / 疑似掺水 / 评测异常。
    基线 = 该日之前 baseline_days 天的日均分均值；历史不足 min_history_days 天记为观察期。
    全天错误（无有效分数）时返回「评测异常」，不参与掺水判定。
    """
    agg = aggregate_day(con, relay_name, date_str)
    if agg is None:
        return ("无数据", None, None)

    day_score = agg["score"]
    if day_score is None:  # 全部题目出错，无有效作答
        return ("评测异常", None, None)

    hist = scores_before(con, relay_name, date_str, settings["baseline_days"])
    if len(hist) < settings["min_history_days"]:
        return ("观察期", None, day_score)

    baseline = statistics.mean(s for _, s in hist)
    if day_score < baseline - settings["drop_threshold"]:
        return ("疑似掺水", round(baseline, 1), day_score)
    return ("正常", round(baseline, 1), day_score)


def evaluate(con, relay, today, score, passed, total, latency, settings,
             error_info=None, run_id=None):
    """插入一次评测记录（同一天多次评测各自保留），返回当日聚合行。

    error_info 非 None 时（存在错误题）：error_detail 存入 runs 表；
    score 为 None（全部出错）时不写分数（NULL 表示无有效数据）。
    run_id 标识同一轮评测（并行时多个站点共享）；缺省按时间戳生成。
    """
    if run_id is None:
        run_id = int(time.time())
    error_detail = error_info["detail"] if error_info else None
    created = datetime.datetime.now().isoformat(timespec="seconds")
    con.execute(
        "INSERT INTO runs(run_id, date, relay, relay_label, model_id, score, passed, "
        "total, latency_ms, error_detail, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (run_id, today, relay["name"], relay["label"], relay["model"], score,
         passed, total, latency, error_detail, created),
    )
    con.commit()

    # 状态基于当天全部评测的聚合结果
    agg = aggregate_day(con, relay["name"], today)
    status, baseline, _ = day_status(con, relay["name"], today, settings)

    # 计算昨日状态，用于识别「状态切换」事件（新发掺水 / 恢复）
    yesterday = (datetime.date.fromisoformat(today) - datetime.timedelta(days=1)).isoformat()
    y_status, _, _ = day_status(con, relay["name"], yesterday, settings)

    if status == "评测异常":
        event = f"评测异常：{agg['error_detail'] or '全部题目出错'}"
    elif status == "观察期":
        event = "基线积累中"
    elif status == "疑似掺水" and y_status != "疑似掺水":
        event = "新增掺水嫌疑：今日分数明显低于基线"
    elif status == "正常" and y_status == "疑似掺水":
        event = "已恢复正常"
    elif status == "疑似掺水":
        event = "持续掺水中"
    else:
        event = "稳定"

    # 附加说明：多次评测与错误剔除
    notes = []
    if agg["count"] > 1:
        notes.append(f"今日{agg['count']}次评测取平均")
    if error_info and status != "评测异常":
        notes.append(f"本次{error_info['count']}题出错已剔除")
    if notes:
        event += "（" + "，".join(notes) + "）"

    agg_score = agg["score"]
    diff = round(agg_score - baseline, 1) if (agg_score is not None and baseline is not None) else None
    return {
        "label": relay["label"],
        "name": relay["name"],
        "score": agg_score,
        "baseline": baseline,
        "diff": diff,
        "passed": agg["passed"],
        "total": agg["total"],
        "latency": agg["latency"],
        "status": status,
        "event": event,
        "error_detail": agg["error_detail"],
        "run_count": agg["count"],
        "runs": agg["runs"],
    }


def pick_best(rows):
    """挑选当日推荐站点：优先「正常」中分数最高者，其次观察期，全部掺水则选相对最优。

    「评测异常」的站点不参与推荐（无有效分数）。返回 (最佳站点行, 备注说明)。
    """
    # 有效行：有分数且不是评测异常
    valid = [r for r in rows if r.get("score") is not None and r["status"] != "评测异常"]
    if not valid:
        return None, "（所有站点评测异常，无可推荐站点）"
    rank = lambda r: (r["score"], -r["latency"])
    normal = [r for r in valid if r["status"] == "正常"]
    if normal:
        return max(normal, key=rank), ""
    observing = [r for r in valid if r["status"] == "观察期"]
    if observing:
        return max(observing, key=rank), "（当前无完全正常站点，从观察期站点中选出）"
    return max(valid, key=rank), "（所有站点均疑似掺水，以下为相对最优，建议谨慎使用）"


def history_rows(con, relay_name, today, days=7):
    """取某站最近 N 天（含当天）的日均分序列（多次评测聚合），用于日报走势。"""
    rows = con.execute(
        "SELECT date, score, total FROM runs "
        "WHERE relay=? AND date<=? AND score IS NOT NULL ORDER BY date DESC",
        (relay_name, today),
    ).fetchall()
    by_date = {}
    for d, s, t in rows:
        by_date.setdefault(d, []).append((s, t or 0))
    daily = []
    for d, items in by_date.items():
        w = sum(t for _, t in items)
        if w > 0:
            daily.append((d, round(sum(s * t for s, t in items) / w, 1)))
        else:
            daily.append((d, round(sum(s for s, _ in items) / len(items), 1)))
    daily.sort(key=lambda x: x[0], reverse=True)
    return daily[:days]


REPORT_COLUMNS = ("站点", "今日分数", "基线", "差值", "通过题数", "平均延迟", "状态", "事件")


def report_cells(row):
    """把结果行转换成日报表格的 8 个单元格文本。

    HTML 与 Markdown 共用这一份转换，保证两种格式的站点、分数、判定完全一致。
    """
    diff = "—" if row["diff"] is None else f"{row['diff']:+.1f}"
    base = "—" if row["baseline"] is None else str(row["baseline"])
    score = "未计分" if row["score"] is None else str(row["score"])
    return [
        str(row["label"]), score, base, diff,
        f"{row['passed']}/{row['total']}", f"{row['latency']:.0f} ms",
        str(row["status"]), str(row["event"]),
    ]


def report_trends(rows, con, today):
    """近 N 天分数序列：[(站点名, 天数, 分数文本列表)]，两种格式共用。"""
    trends = []
    for row in rows:
        pts = history_rows(con, row["name"], today)
        trends.append((row["label"], len(pts), [str(s) for _, s in reversed(pts)]))
    return trends


def recommendation_text(best, note):
    """推荐卡片/引用块的纯文本，HTML 与 Markdown 必须完全一致。"""
    if best is None:
        return f"今日无推荐：{note}"
    return (f"今日推荐：{best['label']}（今日分数 {best['score']}，"
            f"状态 {best['status']}）{note}")


def render_html(today, rows, best, note, con):
    """拼接当日 HTML 日报字符串（含总表、推荐卡片、近 7 天走势，Lucide 图标）。"""
    esc = html.escape
    css = (
        "body{font-family:'Microsoft YaHei',sans-serif;max-width:960px;margin:24px auto;"
        "padding:0 16px;color:#222}"
        "h1{font-size:20px}"
        "table{border-collapse:collapse;width:100%;margin:12px 0}"
        "th,td{border:1px solid #ddd;padding:8px;text-align:center;font-size:14px}"
        "th{background:#f5f5f5}"
        ".ok{color:#1a7f37;font-weight:bold}.bad{color:#d1242f;font-weight:bold}"
        ".warn{color:#9a6700;font-weight:bold}"
        ".card{border:1px solid #d0d7de;border-radius:8px;padding:14px 18px;"
        "margin:14px 0;background:#f6f8fa}"
        ".rec{border-color:#1a7f37;background:#dafbe1;font-size:15px}"
        ".muted{color:#666;font-size:12px}"
        ".lucide{width:14px;height:14px;vertical-align:-2px;margin-right:2px}"
    )
    ICON_CDN = ("https://cdn.jsdelivr.net/npm/lucide@0.462.0/dist/umd/lucide.min.js")

    def status_class(status):
        """根据状态返回对应的 CSS 颜色类名。"""
        if status == "疑似掺水":
            return "bad"
        if status == "正常":
            return "ok"
        if status == "评测异常":
            return "bad"
        return "warn"

    def status_icon(status):
        """根据状态返回 Lucide 图标名。"""
        if status == "疑似掺水":
            return "circle-x"
        if status == "正常":
            return "circle-check"
        if status == "评测异常":
            return "circle-alert"
        return "eye"

    def event_icon(event):
        """根据事件文本返回 Lucide 图标名。"""
        if "异常" in event:
            return "octagon-alert"
        if "新增" in event:
            return "triangle-alert"
        if "恢复" in event:
            return "trending-up"
        if "持续" in event:
            return "trending-down"
        if "稳定" in event:
            return "circle-check"
        return "clock"

    trs = []
    for r in rows:
        cells = report_cells(r)
        cls = status_class(r["status"])
        trs.append(
            f"<tr><td>{esc(cells[0])}</td><td>{esc(cells[1])}</td><td>{esc(cells[2])}</td>"
            f"<td>{esc(cells[3])}</td><td>{esc(cells[4])}</td>"
            f"<td>{esc(cells[5])}</td>"
            f"<td class='{cls}'><i data-lucide='{status_icon(r['status'])}'></i>"
            f"{esc(cells[6])}</td>"
            f"<td class='{cls}'><i data-lucide='{event_icon(r['event'])}'></i>"
            f"{esc(cells[7])}</td></tr>"
        )

    hist_parts = [
        f"<p><b>{esc(label)}</b> 近{days}天分数：{' → '.join(seq)}</p>"
        for label, days, seq in report_trends(rows, con, today)
    ]

    reco_text = recommendation_text(best, note)
    if best is not None:
        reco_html = (
            f"<div class='card rec'><i data-lucide='award'></i>"
            f"<b>{esc(reco_text)}</b></div>"
        )
    else:
        reco_html = (
            f"<div class='card' style='border-color:#d1242f'>"
            f"<i data-lucide='octagon-alert'></i><b>{esc(reco_text)}</b></div>"
        )

    return (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        f"<title>中转站质量日报 {today}</title>"
        f"<script src='{ICON_CDN}'></script>"
        f"<style>{css}</style></head><body>"
        f"<h1>中转站质量日报 · {today}</h1>"
        + reco_html
        + "<table><tr>" + "".join(f"<th>{esc(c)}</th>" for c in REPORT_COLUMNS) + "</tr>"
        + "".join(trs)
        + "</table>"
        + "<div class='card'><b>近 7 天走势</b>" + "".join(hist_parts) + "</div>"
        + "<p class='muted'>判定规则：今日分数低于滑动基线超过阈值记为「疑似掺水」；"
        "历史数据不足记为「观察期」；全部题目出错记为「评测异常」不参与判定。</p>"
        + "<script>lucide.createIcons()</script>"
        + "</body></html>"
    )


def _md_cell(value):
    """Markdown 表格单元格转义：竖线会破坏表格结构，换行统一压平。"""
    return str(value).replace("|", "\\|").replace("\n", " ")


def render_markdown(today, rows, best, note, con):
    """生成与 HTML 日报内容一致的 Markdown 版本。"""
    lines = [
        f"# 中转站质量日报 · {today}",
        "",
        f"> **{recommendation_text(best, note)}**",
        "",
        "| " + " | ".join(REPORT_COLUMNS) + " |",
        "| " + " | ".join("---" for _ in REPORT_COLUMNS) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(_md_cell(c) for c in report_cells(row)) + " |")
    lines += ["", "## 近 7 天走势", ""]
    for label, days, seq in report_trends(rows, con, today):
        lines.append(f"- **{label}** 近{days}天分数：{' → '.join(seq)}")
    lines += [
        "",
        "---",
        "",
        "判定规则：今日分数低于滑动基线超过阈值记为「疑似掺水」；"
        "历史数据不足记为「观察期」；全部题目出错记为「评测异常」不参与判定。",
        "",
    ]
    return "\n".join(lines)


def write_reports(today, rows, best, note, con, log=print):
    """一次性写出 HTML 与 Markdown 两种格式，返回文件路径。

    先渲染两份文本再统一落盘，避免只更新其中一种；
    latest.html / latest.md 同步覆盖，页面默认入口始终指向最新内容。
    """
    html_text = render_html(today, rows, best, note, con)
    markdown_text = render_markdown(today, rows, best, note, con)
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    targets = {
        "html": REPORT_DIR / f"{today}.html",
        "markdown": REPORT_DIR / f"{today}.md",
        "latest_html": REPORT_DIR / "latest.html",
        "latest_markdown": REPORT_DIR / "latest.md",
    }
    for name, path in targets.items():
        text = markdown_text if name.endswith("markdown") else html_text
        # 先写临时文件再替换，避免进程中断留下半截日报。
        temp = path.with_name(path.name + ".tmp")
        temp.write_text(text, encoding="utf-8")
        temp.replace(path)
    log(f"日报已生成（HTML + Markdown）：{targets['html'].name} / {targets['markdown'].name}")
    return targets


def run_all(relays=None, settings=None, questions=None, log=print, control=None):
    """执行一轮完整评测（可被 CLI 与 Web 服务共用）。

    参数 relays/settings/questions 缺省时从 DB（首次回落 config.json）读取。
    control 为共享控制字典（见 new_control）：支持强制停止与协作式暂停。
    返回 (结果行列表, 最优站点, 备注)。每个中转站评测失败时记 0 分并继续。
    """
    con = init_db()
    if relays is None:
        relays = [r for r in load_relays(con) if r.get("enabled", 1)]
    if questions is None:
        questions = load_questions(con)
    if settings is None:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f).get("settings", {})
        settings = {
            "baseline_days": raw.get("baseline_days", 7),
            "min_history_days": raw.get("min_history_days", 3),
            "drop_threshold": raw.get("drop_threshold", 8),
            "max_tokens": raw.get("max_tokens", DEFAULT_MAX_OUTPUT_TOKENS),
            "max_input_tokens": raw.get("max_input_tokens", DEFAULT_MAX_INPUT_TOKENS),
            "api_timeout_minutes": raw.get("api_timeout_minutes", DEFAULT_API_TIMEOUT_MINUTES),
            "reasoning_effort": raw.get("reasoning_effort", DEFAULT_REASONING_EFFORT),
            "anthropic_reasoning_effort": raw.get("anthropic_reasoning_effort", DEFAULT_REASONING_EFFORT),
            # 异常通知默认关闭，仅在设置页显式开启并填写地址后推送。
            "webhook_enabled": False,
            "webhook_url": "",
        }
        # 命令行评测同样使用界面保存的 API 参数，避免两个入口产生不同请求。
        stored = migrate_token_budget_settings(con)
        for key in ("reasoning_effort", "anthropic_reasoning_effort", "api_timeout_minutes",
                    "max_tokens", "max_input_tokens"):
            if key in stored:
                settings[key] = stored[key]
        if "webhook_enabled" in stored:
            settings["webhook_enabled"] = stored["webhook_enabled"] == "1"
        if "webhook_url" in stored:
            settings["webhook_url"] = stored["webhook_url"]
    max_tokens = token_budget(settings.get("max_tokens", DEFAULT_MAX_OUTPUT_TOKENS), "输出 Token 预算")
    max_input_tokens = token_budget(
        settings.get("max_input_tokens", DEFAULT_MAX_INPUT_TOKENS), "输入 Token 预算"
    )
    api_timeout_minutes = api_timeout_seconds(
        settings.get("api_timeout_minutes", DEFAULT_API_TIMEOUT_MINUTES)
    ) // 60
    concurrency = int(settings.get("concurrency", 5))
    fallback_cc = 1
    station_parallel = int(settings.get("station_parallel", 10))  # 站级并行上限

    GEN_DIR.mkdir(exist_ok=True)
    REPORT_DIR.mkdir(exist_ok=True)
    today = datetime.date.today().isoformat()
    run_id = int(time.time())  # 本轮共享 run_id（同轮多站并行）

    def eval_relay(relay):
        """并行 worker：执行单站评测（独立输出文件/配置目录），返回原始结果。

        不做任何 DB 写入（SQLite 连接仅主线程使用）。
        返回 (relay, (score,passed,total,latency,error_info) 或 None, 失败原因或 None)。
        """
        if control is not None and control.get("stop"):
            return relay, None, "stopped"
        # 协作式暂停：未开始的站点等待恢复（进行中的由进程挂起处理）
        while control is not None and control.get("paused") and not control.get("stop"):
            time.sleep(0.5)
        if control is not None and control.get("stop"):
            return relay, None, "stopped"
        label = relay["label"]
        protocol = relay.get("protocol", "openai")
        reasoning_effort = resolve_reasoning_effort(
            relay, settings.get(reasoning_setting_key(protocol), DEFAULT_REASONING_EFFORT)
        )
        log(f"[{label}] 开始评测（{len(questions)} 题，站内并发 {concurrency}）")
        log(f"[{label}] 单次 API 请求超时：{api_timeout_minutes} 分钟")
        log(f"[{label}] Token 预算：输出 {max_tokens}，输入 {max_input_tokens}（完整发送输入）")
        log(f"[{label}] {protocol} 请求推理等级：{reasoning_effort}"
            f"（{'继承系统默认' if relay.get('reasoning_effort') is None else '渠道单独配置'}）")
        try:
            yaml_path = GEN_DIR / f"config_{relay['name']}.yaml"
            yaml_path.write_text(
                gen_provider_yaml(relay, questions, max_tokens, reasoning_effort, api_timeout_minutes),
                encoding="utf-8"
            )
            result = run_promptfoo(
                yaml_path, concurrency=concurrency,
                fallback_concurrency=fallback_cc,
                log=lambda m, lbl=label: log(f"[{lbl}] {m}"),
                control=control, tag=relay["name"], relay=relay,
                questions=questions, max_tokens=max_tokens, reasoning_effort=reasoning_effort,
                api_timeout_minutes=api_timeout_minutes,
            )
            return relay, result, None
        except SystemExit as e:
            if control is not None and control.get("stop"):
                return relay, None, "stopped"
            return relay, None, str(e)

    log(f"开始评测（{len(relays)} 个站点并行，站内并发 {concurrency}）")
    rows = []
    max_workers = max(1, min(station_parallel, len(relays))) if relays else 1
    with futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [pool.submit(eval_relay, r) for r in relays]
        for fut in futures.as_completed(futs):
            relay, result, err = fut.result()
            label = relay["label"]
            if err == "stopped":
                log(f"[{label}] 已被用户停止")
                continue
            if err is not None:
                # 单站整体失败（如 Key 无效/站点不可达）：记评测异常，不写分数
                log(f"[{label}] 评测失败: {err}")
                score, passed, total, latency, error_info = (
                    None, 0, 0, 0,
                    {"count": len(questions), "detail": err, "ratio": 1.0},
                )
            else:
                score, passed, total, latency, error_info = result
            # 有错误题时：打印错误统计（不计入分数）
            if error_info:
                log(f"[{label}] [错误] {error_info['count']} 题出错："
                    f"{error_info['detail']}（错误题不计入分数）")
            if score is None:
                log(f"[{label}] 全部题目出错，本次不记分（评测异常）")
            else:
                log(f"[{label}] 本次分数: {score}（{passed}/{total}）"
                    f"  平均延迟: {latency:.0f}ms")
            # 主线程写库与判定（聚合当天全部评测）
            row = evaluate(con, relay, today, score, passed, total, latency,
                           settings, error_info=error_info, run_id=run_id)
            if row:
                log(f"[{label}] 今日聚合: {row['score']}（{row['passed']}/{row['total']}，"
                    f"今日第 {row['run_count']} 次评测）")
            rows.append(row)

    best, note = (None, "")
    stopped = control is not None and control.get("stop")
    if rows:
        best, note = pick_best(rows)
        # 两种格式由同一份结果渲染并一起落盘，避免只更新其中一种。
        write_reports(today, rows, best, note, con, log=log)
        # 关键状态变化推送失败只记录原因，不影响评测与日报。
        notify.dispatch(con, today, rows, settings, log=log)
        if best is not None:
            log(f"今日推荐: {best['label']}（{best['score']}）{note}")
        else:
            log(f"今日无可推荐站点{note}")
    elif stopped:
        log("本轮已被停止，未产生有效结果")
    else:
        log("没有可用的中转站（列表为空或全部停用）")
    con.close()
    return rows, best, note


def main():
    """命令行入口：读取配置后执行一轮评测并打印结论。"""
    rows, best, note = run_all()
    if best:
        print(f"今日推荐站点: {best['label']}（今日分数 {best['score']}）{note}")


if __name__ == "__main__":
    main()
