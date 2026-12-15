# -*- coding: utf-8 -*-
"""Webhook 推送：关键状态触发、失败留痕、同状态每日去重测试。"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import monitor
from relay_monitor import notify

SETTINGS_ON = {"webhook_enabled": True, "webhook_url": "https://example.com/hook"}
SETTINGS_OFF = {"webhook_enabled": False, "webhook_url": "https://example.com/hook"}


def _row(name, label, status, event):
    return {"name": name, "label": label, "score": 61.0, "baseline": 90.0,
            "diff": -29.0, "status": status, "event": event}


class NotifyTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.patches = [
            patch.object(monitor, "DATA_DIR", self.root),
            patch.object(monitor, "DB_PATH", self.root / "history.db"),
            patch.object(monitor, "REPORT_DIR", self.root / "reports"),
        ]
        for item in self.patches:
            item.start()
        self.con = monitor.init_db()
        self.calls = []

    def tearDown(self):
        self.con.close()
        for item in reversed(self.patches):
            item.stop()
        self._temp.cleanup()

    def _sender(self, url, payload):
        self.calls.append((url, payload))
        return 200, None

    def test_only_key_transitions_trigger_notification(self):
        rows = [
            _row("relay-a", "A站", "疑似掺水", "新增掺水嫌疑：今日分数明显低于基线"),
            _row("relay-b", "B站", "正常", "已恢复正常"),
            _row("relay-c", "C站", "疑似掺水", "持续掺水中"),
            _row("relay-d", "D站", "正常", "稳定"),
        ]
        results = notify.dispatch(self.con, "2026-12-15", rows, SETTINGS_ON,
                                  sender=self._sender, log=lambda _: None)

        self.assertEqual([call[1]["relay"] for call in self.calls], ["relay-a", "relay-b"])
        self.assertEqual([call[1]["status"] for call in self.calls], ["疑似掺水", "正常"])
        self.assertEqual(len(results), 2)
        self.assertTrue(all(item["sent"] for item in results))

    def test_same_relay_same_status_pushed_at_most_once_per_day(self):
        rows = [_row("relay-a", "A站", "疑似掺水", "新增掺水嫌疑：今日分数明显低于基线")]
        notify.dispatch(self.con, "2026-12-15", rows, SETTINGS_ON,
                        sender=self._sender, log=lambda _: None)
        # 同一天再次评测仍处于该状态：必须去重，不再请求
        second = notify.dispatch(self.con, "2026-12-15", rows, SETTINGS_ON,
                                 sender=self._sender, log=lambda _: None)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(second), 1)
        self.assertTrue(second[0]["skipped"])

        # 次日同状态再次切换（重新变为疑似掺水）允许再次推送
        notify.dispatch(self.con, "2026-12-16", rows, SETTINGS_ON,
                        sender=self._sender, log=lambda _: None)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(
            self.con.execute("SELECT COUNT(*) FROM notifications").fetchone()[0], 2
        )

    def test_failure_is_recorded_and_does_not_raise(self):
        def failing_sender(url, payload):
            return 500, "HTTP 500"

        rows = [_row("relay-a", "A站", "正常", "已恢复正常")]
        results = notify.dispatch(self.con, "2026-12-15", rows, SETTINGS_ON,
                                  sender=failing_sender, log=lambda _: None)
        self.assertFalse(results[0]["sent"])

        record = notify.list_notifications(self.con)[0]
        self.assertFalse(record["ok"])
        self.assertEqual(record["http_status"], 500)
        self.assertEqual(record["error"], "HTTP 500")

        # 失败同样计入当日去重，避免评测重跑反复刷失败请求
        calls = []

        def counting_sender(url, payload):
            calls.append(payload)
            return 200, None

        second = notify.dispatch(self.con, "2026-12-15", rows, SETTINGS_ON,
                                 sender=counting_sender, log=lambda _: None)
        self.assertEqual(calls, [])
        self.assertTrue(second[0]["skipped"])

    def test_sender_exception_is_contained(self):
        def broken_sender(url, payload):
            raise RuntimeError("network down")

        rows = [_row("relay-a", "A站", "疑似掺水", "新增掺水嫌疑")]
        results = notify.dispatch(self.con, "2026-12-15", rows, SETTINGS_ON,
                                  sender=broken_sender, log=lambda _: None)
        self.assertFalse(results[0]["sent"])
        record = notify.list_notifications(self.con)[0]
        self.assertIn("RuntimeError", record["error"])

    def test_disabled_or_unconfigured_does_not_send(self):
        rows = [_row("relay-a", "A站", "疑似掺水", "新增掺水嫌疑")]
        notify.dispatch(self.con, "2026-12-15", rows, SETTINGS_OFF,
                        sender=self._sender, log=lambda _: None)
        notify.dispatch(self.con, "2026-12-15", rows,
                        {"webhook_enabled": True, "webhook_url": ""},
                        sender=self._sender, log=lambda _: None)
        self.assertEqual(self.calls, [])
        self.assertEqual(
            self.con.execute("SELECT COUNT(*) FROM notifications").fetchone()[0], 0
        )

    def test_payload_does_not_contain_credentials(self):
        rows = [_row("relay-a", "A站", "疑似掺水", "新增掺水嫌疑")]
        notify.dispatch(self.con, "2026-12-15", rows, SETTINGS_ON,
                        sender=self._sender, log=lambda _: None)
        payload = self.calls[0][1]
        self.assertEqual(payload["relay"], "relay-a")
        self.assertEqual(payload["status"], "疑似掺水")
        self.assertNotIn("apiKey", payload)
        self.assertNotIn("baseUrl", payload)


if __name__ == "__main__":
    unittest.main()
