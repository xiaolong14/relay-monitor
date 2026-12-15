# -*- coding: utf-8 -*-
"""评测任务持久化与重启恢复测试。"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import monitor
import server
from relay_monitor import eval_tasks


class EvalTaskRecoveryTests(unittest.TestCase):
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
        # init_db 负责建表；测试同时验证表确实由统一迁移创建。
        self.con = monitor.init_db()

    def tearDown(self):
        self.con.close()
        for item in reversed(self.patches):
            item.stop()
        self._temp.cleanup()

    def test_restart_marks_unfinished_tasks_interrupted(self):
        running = eval_tasks.create_task(self.con, "manual", ["relay-a"], status="running")
        queued = eval_tasks.create_task(self.con, "scheduled", status="queued")
        completed = eval_tasks.create_task(self.con, "manual", status="running")
        eval_tasks.finish_task(self.con, completed, "completed", summary="2 个站点完成")

        recovered = eval_tasks.recover_interrupted(self.con)

        self.assertEqual(recovered, {"running": 1, "queued": 1})
        tasks = {task["id"]: task for task in eval_tasks.list_tasks(self.con)}
        self.assertEqual(tasks[running]["status"], "interrupted")
        self.assertIn("重启", tasks[running]["note"])
        self.assertTrue(tasks[running]["can_rerun"])
        self.assertEqual(tasks[queued]["status"], "interrupted")
        self.assertIn("尚未开始", tasks[queued]["note"])
        # 正常完成的任务不受重启影响，用户能一眼区分
        self.assertEqual(tasks[completed]["status"], "completed")
        self.assertEqual(tasks[completed]["summary"], "2 个站点完成")
        self.assertFalse(tasks[completed]["can_rerun"])

    def test_recovery_is_idempotent(self):
        eval_tasks.create_task(self.con, "manual", status="running")
        self.assertEqual(eval_tasks.recover_interrupted(self.con)["running"], 1)
        self.assertEqual(eval_tasks.recover_interrupted(self.con), {"running": 0, "queued": 0})

    def test_relay_scope_roundtrip_and_finish(self):
        task_id = eval_tasks.create_task(self.con, "rerun", ["relay-a", "relay-b"])
        eval_tasks.mark_running(self.con, task_id)
        eval_tasks.finish_task(self.con, task_id, "stopped", note="用户强制停止")

        task = eval_tasks.get_task(self.con, task_id)
        self.assertEqual(task["relays"], ["relay-a", "relay-b"])
        self.assertEqual(task["status"], "stopped")
        self.assertTrue(task["can_rerun"])
        self.assertTrue(task["started_at"])
        self.assertTrue(task["finished_at"])

    def test_all_relays_scope_is_null(self):
        task_id = eval_tasks.create_task(self.con, "scheduled")
        self.assertIsNone(eval_tasks.get_task(self.con, task_id)["relays"])

    def test_server_startup_uses_recovery_helper(self):
        """服务启动入口必须走恢复逻辑，否则重启后仍会显示进行中。"""
        task_id = eval_tasks.create_task(self.con, "manual", status="running")
        recovered = server.recover_eval_tasks(self.con)
        self.assertEqual(recovered["running"], 1)
        self.assertEqual(eval_tasks.get_task(self.con, task_id)["status"], "interrupted")


if __name__ == "__main__":
    unittest.main()
