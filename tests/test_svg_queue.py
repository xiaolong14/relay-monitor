# -*- coding: utf-8 -*-
"""SVG 排队、同渠道并发上限与重复提交去重测试。"""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import monitor
import server


class SVGDedupeTests(unittest.TestCase):
    def _connection(self):
        con = sqlite3.connect(":memory:")
        con.execute(
            """CREATE TABLE svg_generations(
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   relay TEXT NOT NULL, relay_label TEXT, model_id TEXT,
                   status TEXT NOT NULL, trigger TEXT NOT NULL,
                   requested_at TEXT NOT NULL)"""
        )
        return con

    def test_same_relay_within_ten_seconds_is_deduped(self):
        con = self._connection()
        relay = {"name": "relay-a", "label": "渠道 A", "model": "model-a"}

        first_id = server._insert_svg_generation(con, relay, "manual", "2026-10-22T10:00:00")
        duplicate_id = server._insert_svg_generation(con, relay, "manual", "2026-10-22T10:00:09")
        later_id = server._insert_svg_generation(con, relay, "manual", "2026-10-22T10:00:11")

        self.assertEqual(first_id, 1)
        self.assertIsNone(duplicate_id)
        self.assertEqual(later_id, 2)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM svg_generations").fetchone()[0], 2)
        con.close()

    def test_different_relays_are_not_deduped(self):
        con = self._connection()
        first = server._insert_svg_generation(
            con, {"name": "relay-a", "label": "A", "model": "m"}, "manual", "2026-10-22T10:00:00",
        )
        second = server._insert_svg_generation(
            con, {"name": "relay-b", "label": "B", "model": "m"}, "manual", "2026-10-22T10:00:00",
        )
        self.assertEqual((first, second), (1, 2))
        con.close()


class SVGDispatchPlanTests(unittest.TestCase):
    def test_per_relay_limit_keeps_extra_tasks_queued(self):
        queued = [
            (1, "a"), (2, "a"), (3, "a"),
            (4, "b"), (5, "b"), (6, "b"),
            (7, "c"), (8, "c"),
        ]
        plan = server._plan_svg_dispatch(queued, {}, 0, relay_limit=2, global_limit=6)
        self.assertEqual([item[0] for item in plan], [1, 2, 4, 5, 7, 8])

    def test_busy_relay_is_skipped_but_other_relays_get_slots(self):
        plan = server._plan_svg_dispatch(
            [(1, "a"), (2, "b")], {"a": 2}, 2, relay_limit=2, global_limit=6,
        )
        self.assertEqual([item[0] for item in plan], [2])

    def test_global_limit_stops_scheduling(self):
        plan = server._plan_svg_dispatch(
            [(1, "a"), (2, "b")], {"x": 6}, 6, relay_limit=2, global_limit=6,
        )
        self.assertEqual(plan, [])


class _FakeFuture:
    def __init__(self, exception=None):
        self._exception = exception

    def result(self):
        if self._exception:
            raise self._exception
        return True

    def add_done_callback(self, _callback):
        self.callback = _callback


class _FakePool:
    def __init__(self):
        self.submitted = []

    def submit(self, fn, *args):
        self.submitted.append((fn, args))
        return _FakeFuture()


class SVGDispatchDatabaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "history.db"
        for name, value in (("DATA_DIR", self.root), ("DB_PATH", self.db)):
            target = patch.object(monitor, name, value)
            target.start()
            self.addCleanup(target.stop)
        con = monitor.init_db()
        con.execute(
            "INSERT OR REPLACE INTO settings(key, value) VALUES('svg_relay_max_active', '2')"
        )
        con.commit()
        con.close()

    def _add_relay(self, name):
        con = monitor.init_db()
        con.execute(
            """INSERT OR IGNORE INTO relays(
                   name, label, protocol, baseUrl, apiKey, model, enabled)
               VALUES(?,?, 'openai', 'https://example.test/v1', 'secret', 'model-a', 1)""",
            (name, name.upper()),
        )
        con.commit()
        con.close()

    def _queue(self, relay_name, requested_at, count=1):
        con = monitor.init_db()
        ids = []
        for _ in range(count):
            ids.append(con.execute(
                """INSERT INTO svg_generations(
                       relay, relay_label, model_id, status, trigger, requested_at)
                   VALUES(?,?, 'model-a', 'queued', 'manual', ?)""",
                (relay_name, relay_name.upper(), requested_at),
            ).lastrowid)
        con.commit()
        con.close()
        return ids

    def _status_counts(self):
        con = sqlite3.connect(self.db)
        try:
            return dict(con.execute(
                "SELECT status, COUNT(*) FROM svg_generations GROUP BY status"
            ).fetchall())
        finally:
            con.close()

    def test_same_relay_runs_two_and_queues_the_rest_then_releases_on_failure(self):
        self._add_relay("relay-a")
        self._queue("relay-a", "2026-10-22T10:00:00", count=3)
        pool = _FakePool()
        with patch.object(server, "SVG_POOL", pool):
            server._dispatch_svg_queue()

        self.assertEqual(self._status_counts(), {"generating": 2, "queued": 1})
        self.assertEqual(len(pool.submitted), 2)

        # 模拟一个任务失败，执行位应立即让给排队任务。
        con = sqlite3.connect(self.db)
        con.execute(
            """UPDATE svg_generations SET status='failed'
               WHERE id=(SELECT MIN(id) FROM svg_generations WHERE status='generating')"""
        )
        con.commit()
        con.close()
        with patch.object(server, "SVG_POOL", pool):
            server._dispatch_svg_queue()

        self.assertEqual(self._status_counts(), {"failed": 1, "generating": 2})
        self.assertEqual(len(pool.submitted), 3)

    def test_global_limit_is_six_across_different_relays(self):
        for index in range(8):
            self._add_relay(f"relay-{index}")
            self._queue(f"relay-{index}", f"2026-10-22T10:00:0{index}")
        pool = _FakePool()
        with patch.object(server, "SVG_POOL", pool):
            server._dispatch_svg_queue()

        self.assertEqual(self._status_counts(), {"generating": 6, "queued": 2})
        self.assertEqual(len(pool.submitted), 6)

    def test_failure_callback_always_reschedules_queue(self):
        self._add_relay("relay-a")
        generation_id = self._queue("relay-a", "2026-10-22T10:00:00")[0]
        con = sqlite3.connect(self.db)
        con.execute("UPDATE svg_generations SET status='generating' WHERE id=?", (generation_id,))
        con.commit()
        con.close()

        relay = {"name": "relay-a", "label": "A", "model": "model-a", "apiKey": "secret"}
        with patch.object(server, "_record_svg_worker_failure", return_value="模拟失败"), \
                patch.object(server, "_dispatch_svg_queue") as dispatch:
            server._finish_svg_generation(
                _FakeFuture(RuntimeError("boom")), (generation_id, relay)
            )

        dispatch.assert_called_once()
        con = sqlite3.connect(self.db)
        try:
            self.assertEqual(
                con.execute("SELECT status FROM svg_generations WHERE id=?", (generation_id,)).fetchone()[0],
                "failed",
            )
        finally:
            con.close()


class SVGMigrationTests(unittest.TestCase):
    def test_legacy_unique_index_is_removed_and_rows_are_preserved(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            data_dir = Path(temp_dir)
            db_path = data_dir / "history.db"
            con = sqlite3.connect(db_path)
            con.execute(
                """CREATE TABLE svg_generations(
                       id INTEGER PRIMARY KEY AUTOINCREMENT,
                       relay TEXT NOT NULL, relay_label TEXT, model_id TEXT,
                       status TEXT NOT NULL, trigger TEXT NOT NULL DEFAULT 'manual',
                       svg_content TEXT, error_detail TEXT, requested_at TEXT NOT NULL,
                       started_at TEXT, completed_at TEXT)"""
            )
            con.execute(
                """CREATE UNIQUE INDEX ux_svg_generations_active_relay
                   ON svg_generations(relay) WHERE status IN ('queued','generating')"""
            )
            con.executemany(
                """INSERT INTO svg_generations(relay, relay_label, model_id, status, requested_at)
                   VALUES('relay-a', '渠道 A', 'model-a', ?, ?)""",
                [("queued", "2026-10-22T10:00:00"), ("failed", "2026-10-22T10:01:00")],
            )
            con.commit()
            con.close()

            with patch.object(monitor, "DATA_DIR", data_dir), patch.object(monitor, "DB_PATH", db_path):
                con = monitor.init_db()
                rows = con.execute(
                    "SELECT id, status FROM svg_generations ORDER BY id"
                ).fetchall()
                old_index = con.execute(
                    """SELECT name FROM sqlite_master
                       WHERE type='index' AND name='ux_svg_generations_active_relay'"""
                ).fetchone()
                new_index = con.execute(
                    """SELECT name FROM sqlite_master
                       WHERE type='index' AND name='ix_svg_generations_relay_status'"""
                ).fetchone()
                cache_table = con.execute(
                    """SELECT name FROM sqlite_master
                       WHERE type='table' AND name='relay_models_cache'"""
                ).fetchone()
                con.close()

        # 迁移不关闭、不改写旧记录；并发由调度器控制。
        self.assertEqual(rows, [(1, "queued"), (2, "failed")])
        self.assertIsNone(old_index)
        self.assertIsNotNone(new_index)
        self.assertIsNotNone(cache_table)


if __name__ == "__main__":
    unittest.main()
