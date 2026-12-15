# -*- coding: utf-8 -*-
"""人工标注样本库：证据快照不被重新评分覆盖，筛选后可导出 JSONL。"""

import base64
import datetime
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

import monitor
import server
from relay_monitor import svg_review

# 1x1 PNG，仅用于验证证据原样留存与导出，不参与真实渲染。
PNG_A = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAFgwJ/lK3iSAAAAABJRU5ErkJggg=="
)
PNG_B = PNG_A[:-1] + b"\x00"
SVG_A = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><circle cx="5" cy="5" r="4"/></svg>'
SVG_B = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><rect width="10" height="10"/></svg>'
DETAIL_A = {
    "score": 82.0, "review_basis": "rendered-image", "rubric_version": "8",
    "mechanism": "ai-rendered-image-review", "relay": "score-relay",
    "relay_label": "评分渠道", "model": "review-model-a",
    "review_reasoning_effort": "low", "reviewed_at": "2026-12-15T10:05:00",
    "comment": "主体可辨，车轮悬空", "problems": ["车轮悬空"],
}
DETAIL_B = {
    **DETAIL_A, "score": 41.0, "model": "review-model-b", "relay": "score-relay-b",
    "comment": "重新评分结果", "problems": [],
}
PARAMS = {
    "protocol": "openai", "max_tokens": 32768, "max_input_tokens": 262144,
    "api_timeout_minutes": 15, "reasoning_effort": "high",
}


class SVGAnnotationAPITests(unittest.TestCase):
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
        con.executemany(
            """INSERT INTO svg_generations(
                   id, relay, relay_label, model_id, status, trigger, svg_content,
                   requested_at, started_at, completed_at, score, score_detail, attempts,
                   reasoning_effort, draw_prompt, generation_params, scored_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            [
                (
                    1, "relay-a", "渠道 A", "draw-model-a", "completed", "manual", SVG_A,
                    "2026-12-15T10:00:00", "2026-12-15T10:00:01", "2026-12-15T10:03:00",
                    82.0, json.dumps(DETAIL_A, ensure_ascii=False), 1, "high",
                    "鹈鹕骑复古自行车，沿海岸公路", json.dumps(PARAMS, ensure_ascii=False),
                    "2026-12-15T10:05:00",
                ),
                (
                    2, "relay-b", "渠道 B", "draw-model-b", "completed", "scheduled", SVG_B,
                    "2026-12-15T11:00:00", "2026-12-15T11:00:01", "2026-12-15T11:02:00",
                    63.0, json.dumps({**DETAIL_A, "score": 63.0, "model": "review-model-b"},
                                     ensure_ascii=False), 2, "medium",
                    "鹈鹕骑复古自行车，沿海岸公路", json.dumps(PARAMS, ensure_ascii=False),
                    "2026-12-15T11:04:00",
                ),
            ],
        )
        con.execute(
            """INSERT INTO svg_generations(id, relay, status, trigger, requested_at)
               VALUES(3, 'relay-c', 'generating', 'manual', '2026-12-15T12:00:00')"""
        )
        con.commit()
        con.close()
        server._svg_render_path(1).parent.mkdir(parents=True, exist_ok=True)
        server._svg_render_path(1).write_bytes(PNG_A)
        server._svg_render_path(2).write_bytes(PNG_B)
        get_connection = patch.object(server, "get_con", side_effect=lambda: sqlite3.connect(self.db))
        get_connection.start()
        self.addCleanup(get_connection.stop)
        self.client = TestClient(server.app)  # 不启动后台定时器。
        self.addCleanup(self.client.close)

    def annotate(self, generation_id, note=""):
        response = self.client.post(
            f"/api/svg-generations/{generation_id}/annotation", json={"note": note},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_evidence_snapshot_survives_later_rescoring(self):
        created = self.annotate(1, "车轮悬空")
        self.assertEqual(created["annotator"], "手动标注")
        self.assertEqual(created["note"], "车轮悬空")
        self.assertEqual(created["score"], 82.0)
        self.assertTrue(created["render_available"])

        # 模拟同一记录之后被重新评分，并覆盖评分时渲染图。
        with sqlite3.connect(self.db) as con:
            con.execute(
                """UPDATE svg_generations
                   SET score=?, score_detail=?, scored_at=? WHERE id=1""",
                (41.0, json.dumps(DETAIL_B, ensure_ascii=False), "2026-12-16T09:00:00"),
            )
        server._svg_render_path(1).write_bytes(PNG_B)

        listing = self.client.get("/api/svg-annotations").json()
        sample = next(item for item in listing["items"] if item["generation_id"] == 1)
        self.assertEqual(sample["score"], 82.0)
        self.assertEqual(sample["review_model"], "review-model-a")
        self.assertEqual(sample["scored_at"], "2026-12-15T10:05:00")
        self.assertEqual(sample["note"], "车轮悬空")

        render = self.client.get(f"/api/svg-annotations/{sample['id']}/render")
        self.assertEqual(render.status_code, 200)
        self.assertEqual(render.content, PNG_A)
        source = self.client.get(f"/api/svg-annotations/{sample['id']}/svg")
        self.assertEqual(source.content.decode("utf-8"), SVG_A)

        # 生成记录本身已指向新评分，标注入口仍显示已标注。
        row = next(item for item in self.client.get("/api/svg-generations").json()["items"]
                   if item["id"] == 1)
        self.assertEqual(row["score"], 41.0)
        self.assertEqual(row["score_model"], "review-model-b")
        self.assertEqual(row["annotation"]["note"], "车轮悬空")

        # 补充备注只改文字，不会把快照更新成新评分。
        edited = self.client.patch(
            "/api/svg-generations/1/annotation", json={"note": "背景也糊了"},
        )
        self.assertEqual(edited.status_code, 200)
        self.assertEqual(edited.json()["score"], 82.0)
        self.assertEqual(edited.json()["review_model"], "review-model-a")
        self.assertEqual(edited.json()["note"], "背景也糊了")

    def test_samples_can_be_filtered_and_exported_as_self_contained_jsonl(self):
        self.annotate(1, "车轮悬空")
        self.annotate(2, "配色发灰")

        export = self.client.get("/api/svg-annotations/export")
        self.assertEqual(export.status_code, 200)
        self.assertEqual(export.headers["content-type"].split(";")[0], "application/x-ndjson")
        self.assertIn("attachment", export.headers["content-disposition"])
        records = [json.loads(line) for line in export.text.splitlines() if line.strip()]
        self.assertEqual({record["generation_id"] for record in records}, {1, 2})
        record = next(item for item in records if item["generation_id"] == 1)
        self.assertEqual(record["score"], 82.0)
        self.assertEqual(record["draw_model"], "draw-model-a")
        self.assertEqual(record["draw_reasoning_effort"], "high")
        self.assertEqual(record["review_model"], "review-model-a")
        self.assertEqual(record["draw_prompt"], "鹈鹕骑复古自行车，沿海岸公路")
        self.assertEqual(record["generation_params"], PARAMS)
        self.assertEqual(record["score_detail"]["model"], "review-model-a")
        self.assertEqual(record["svg"], SVG_A)
        self.assertEqual(base64.b64decode(record["render_png_base64"]), PNG_A)

        by_relay = [json.loads(line) for line in self.client.get(
            "/api/svg-annotations/export?relay=relay-a",
        ).text.splitlines() if line.strip()]
        self.assertEqual([item["generation_id"] for item in by_relay], [1])
        by_model = [json.loads(line) for line in self.client.get(
            "/api/svg-annotations/export?model=review-model-b",
        ).text.splitlines() if line.strip()]
        self.assertEqual([item["generation_id"] for item in by_model], [2])
        today = datetime.date.today().isoformat()
        future = (datetime.date.today() + datetime.timedelta(days=1)).isoformat()
        within = [json.loads(line) for line in self.client.get(
            f"/api/svg-annotations/export?start={today}&end={today}",
        ).text.splitlines() if line.strip()]
        self.assertEqual({item["generation_id"] for item in within}, {1, 2})
        self.assertEqual(self.client.get(
            f"/api/svg-annotations/export?start={future}",
        ).text, "")

    def test_only_completed_records_can_be_annotated_and_delete_clears_sample(self):
        self.assertEqual(self.client.post(
            "/api/svg-generations/3/annotation", json={"note": ""},
        ).status_code, 409)
        created = self.annotate(2)
        with sqlite3.connect(self.db) as con:
            stored = con.execute(
                "SELECT render_path FROM svg_annotations WHERE id=?", (created["id"],),
            ).fetchone()[0]
        render_path = (self.root / stored).parent
        self.assertTrue(render_path.is_dir())
        self.assertEqual(self.client.delete("/api/svg-generations/2/annotation").status_code, 200)
        self.assertFalse(render_path.exists())
        self.assertEqual(self.client.get("/api/svg-annotations").json()["items"], [])


RELAY = {
    "name": "review", "label": "评分渠道", "protocol": "openai",
    "baseUrl": "https://example.com/v1", "apiKey": "test-key", "model": "review-model",
}
SETTINGS = {
    "svg_review_enabled": True, "svg_review_relay": "review",
    "svg_review_model": "", "svg_review_prompt": svg_review.DEFAULT_REVIEW_PROMPT,
    "svg_review_reasoning_effort": "low", "svg_review_retry_count": 0, "api_timeout_minutes": 1,
}


class RenderEvidenceTests(unittest.TestCase):
    def test_scoring_render_is_persisted_even_before_annotation(self):
        with tempfile.TemporaryDirectory() as temp_dir, \
                patch.object(monitor, "DATA_DIR", Path(temp_dir)), \
                patch.object(server, "get_con", return_value=MagicMock()), \
                patch.object(server.monitor, "load_relays", return_value=[RELAY]), \
                patch.object(server.svg_review, "render_svg_preview", return_value=PNG_A), \
                patch.object(server.svg_review, "review_svg",
                             return_value={"score": 88.0, "review_basis": "rendered-image"}):
            score, detail = server._review_svg(7, SVG_A, SETTINGS)
            self.assertEqual(server._svg_render_path(7).read_bytes(), PNG_A)

        self.assertEqual(score, 88.0)
        saved = json.loads(detail)
        self.assertEqual(saved["review_reasoning_effort"], "low")
        self.assertTrue(saved["reviewed_at"])


if __name__ == "__main__":
    unittest.main()
