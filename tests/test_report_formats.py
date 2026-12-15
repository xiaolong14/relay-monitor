# -*- coding: utf-8 -*-
"""日报双格式一致性测试：HTML 与 Markdown 必须由同一份结果渲染。"""

import html
import re
import tempfile
import unittest
import datetime
from pathlib import Path
from unittest.mock import patch

import monitor
from relay_monitor import notify


def _row(name, label, score, status, event, baseline=95.0, latency=1200.0,
         passed=22, total=25):
    return {
        "name": name, "label": label, "score": score,
        "baseline": baseline, "diff": None if score is None or baseline is None
        else round(score - baseline, 1),
        "passed": passed, "total": total, "latency": latency,
        "status": status, "event": event, "error_detail": None,
        "run_count": 1, "runs": [],
    }


def _html_table_rows(text):
    """提取 HTML 日报中数据行的单元格纯文本。"""
    rows = []
    for tr in re.findall(r"<tr>(.*?)</tr>", text, re.S):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
        if not cells:
            continue
        rows.append([html.unescape(re.sub(r"<[^>]+>", "", cell)).strip() for cell in cells])
    return rows


def _markdown_table_rows(text):
    """提取 Markdown 表格的数据行（跳过表头与分隔行）。"""
    rows = []
    for line in text.splitlines():
        if not line.startswith("|"):
            continue
        cells = [cell.strip().replace("\\|", "|") for cell in line.strip().strip("|").split("|")]
        if cells and set(cells[0]) <= {"-"}:
            continue
        if cells and cells[0] == "站点":
            continue
        rows.append(cells)
    return rows


class ReportFormatTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.report_dir = self.root / "reports"
        self.patches = [
            patch.object(monitor, "DATA_DIR", self.root),
            patch.object(monitor, "DB_PATH", self.root / "history.db"),
            patch.object(monitor, "REPORT_DIR", self.report_dir),
        ]
        for item in self.patches:
            item.start()
        self.con = monitor.init_db()
        self.today = "2026-12-15"
        # 注入历史数据，保证两种格式的「近 7 天走势」来自同一查询。
        for day, score in (("2026-12-13", 90.0), ("2026-12-14", 94.0)):
            self.con.execute(
                "INSERT INTO runs(run_id, date, relay, relay_label, model_id, score, "
                "passed, total, latency_ms, error_detail, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (1, day, "relay-a", "A站", "model-a", score, 23, 25, 1100.0, None,
                 day + "T09:00:00"),
            )
        self.con.commit()

    def tearDown(self):
        self.con.close()
        for item in reversed(self.patches):
            item.stop()
        self._temp.cleanup()

    def _write(self, rows, best, note):
        return monitor.write_reports(self.today, rows, best, note, self.con, log=lambda _: None)

    def test_two_formats_share_same_rows_and_recommendation(self):
        rows = [
            _row("relay-a", "A站", 88.0, "正常", "稳定"),
            _row("relay-b", "B站", 61.0, "疑似掺水", "新增掺水嫌疑：今日分数明显低于基线",
                 latency=2100.0, passed=15),
            _row("relay-c", "C站", None, "评测异常", "评测异常：全部题目出错",
                 baseline=None, latency=0.0, passed=0, total=0),
        ]
        best = rows[0]
        paths = self._write(rows, best, "")

        html_text = (self.report_dir / f"{self.today}.html").read_text(encoding="utf-8")
        md_text = (self.report_dir / f"{self.today}.md").read_text(encoding="utf-8")

        # 1) 表格单元格逐行逐列一致（站点、分数、基线、判定、推荐口径都在这张表里）
        self.assertEqual(_html_table_rows(html_text), _markdown_table_rows(md_text))
        # 2) 推荐结论一致
        reco = monitor.recommendation_text(best, "")
        self.assertIn(reco, html_text)
        self.assertIn(reco, md_text)
        # 3) 走势一致
        self.assertIn("近2天分数：90.0 → 94.0", html_text)
        self.assertIn("近2天分数：90.0 → 94.0", md_text)
        # 4) latest 别名与当日文件一致，页面默认入口不会指向旧内容
        self.assertEqual(
            (self.report_dir / "latest.html").read_text(encoding="utf-8"), html_text
        )
        self.assertEqual(
            (self.report_dir / "latest.md").read_text(encoding="utf-8"), md_text
        )
        self.assertEqual(paths["html"], self.report_dir / f"{self.today}.html")
        self.assertEqual(paths["markdown"], self.report_dir / f"{self.today}.md")

    def test_both_formats_update_together(self):
        first = [_row("relay-a", "A站", 72.5, "正常", "稳定")]
        self._write(first, first[0], "")
        second = [_row("relay-a", "A站", 61.5, "疑似掺水", "新增掺水嫌疑：今日分数明显低于基线")]
        self._write(second, None, "（所有站点均疑似掺水，以下为相对最优，建议谨慎使用）")

        for name in (f"{self.today}.html", f"{self.today}.md"):
            text = (self.report_dir / name).read_text(encoding="utf-8")
            self.assertIn("61.5", text, name)
            self.assertNotIn("72.5", text, name)
            self.assertIn("今日无推荐", text, name)

    def test_empty_recommendation_is_consistent(self):
        rows = [_row("relay-c", "C站", None, "评测异常", "评测异常：全部题目出错",
                     baseline=None, latency=0.0, passed=0, total=0)]
        note = "（所有站点评测异常，无可推荐站点）"
        self._write(rows, None, note)
        html_text = (self.report_dir / f"{self.today}.html").read_text(encoding="utf-8")
        md_text = (self.report_dir / f"{self.today}.md").read_text(encoding="utf-8")
        self.assertIn(monitor.recommendation_text(None, note), html_text)
        self.assertIn(monitor.recommendation_text(None, note), md_text)
        self.assertEqual(_html_table_rows(html_text), _markdown_table_rows(md_text))

    def test_run_all_writes_both_formats_and_dispatches_webhook(self):
        """完整评测链路：一次运行同时落盘两种格式，并按阈值切换推送通知。"""
        today = datetime.date.today()
        # 铺垫 3 天高分基线，使今天 50 分触发「新增疑似掺水」
        for offset in (1, 2, 3):
            day = (today - datetime.timedelta(days=offset)).isoformat()
            self.con.execute(
                "INSERT INTO runs(run_id, date, relay, relay_label, model_id, score, "
                "passed, total, latency_ms, error_detail, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (1, day, "relay-a", "A站", "model-a", 95.0, 24, 25, 1000.0, None,
                 day + "T09:00:00"),
            )
        self.con.commit()

        settings = {
            "baseline_days": 7, "min_history_days": 3, "drop_threshold": 8,
            "max_tokens": 32768, "max_input_tokens": 262144,
            "api_timeout_minutes": 15, "reasoning_effort": "low",
            "anthropic_reasoning_effort": "low", "concurrency": 1,
            "station_parallel": 1,
            "webhook_enabled": True, "webhook_url": "https://hook.example/relay",
        }
        relays = [{
            "name": "relay-a", "label": "A站", "protocol": "openai",
            "baseUrl": "https://api.example/v1", "apiKey": "sk-secret",
            "model": "model-a", "enabled": 1,
        }]
        questions = [{"q": "1+1", "answer": "2", "qtype": "math"}]
        pushed = []

        with patch.object(monitor, "run_promptfoo", return_value=(50.0, 15, 25, 1000.0, None)), \
                patch.object(monitor, "GEN_DIR", self.root / "generated"), \
                patch.object(notify, "post_json", lambda url, payload: (pushed.append(payload), (204, None))[1]):
            rows, best, _ = monitor.run_all(
                relays=relays, settings=settings, questions=questions,
                log=lambda _: None, control=monitor.new_control(),
            )

        self.assertEqual(len(rows), 1)
        report_date = today.isoformat()
        for suffix in (".html", ".md"):
            self.assertTrue((self.report_dir / f"{report_date}{suffix}").is_file(), suffix)
        html_text = (self.report_dir / f"{report_date}.html").read_text(encoding="utf-8")
        md_text = (self.report_dir / f"{report_date}.md").read_text(encoding="utf-8")
        self.assertEqual(_html_table_rows(html_text), _markdown_table_rows(md_text))
        self.assertIn("疑似掺水", md_text)

        # 同一次运行内完成推送，且落库可查
        self.assertEqual([item["status"] for item in pushed], ["疑似掺水"])
        records = notify.list_notifications(self.con)
        self.assertEqual(len(records), 1)
        self.assertTrue(records[0]["ok"])
        self.assertNotIn("sk-secret", str(pushed))


if __name__ == "__main__":
    unittest.main()
