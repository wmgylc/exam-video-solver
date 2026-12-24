"""Pure-stdlib tests for the extraction pipeline and logging contract."""

from __future__ import annotations

import io
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import extract_and_ocr as eo  # noqa: E402
import log_contract as lc  # noqa: E402


class ExtractPureFunctionTests(unittest.TestCase):
    def test_normalize_for_similarity_removes_punctuation_and_case(self) -> None:
        self.assertEqual(eo.normalize_for_similarity("  Hello，World!  "), "helloworld")
        self.assertEqual(eo.normalize_for_similarity("A-1_2"), "a12")

    def test_text_similarity_handles_empty_and_similar_text(self) -> None:
        self.assertEqual(eo.text_similarity("", "  "), 1.0)
        self.assertEqual(eo.text_similarity("题目", ""), 0.0)
        self.assertGreater(eo.text_similarity("1. 下列说法正确的是", "1. 下列说法正确的是。"), 0.95)

    def test_collect_repeated_keys_uses_group_ratio(self) -> None:
        groups = [
            ["1. 题干", "A. 选项一"],
            ["1. 题干", "B. 选项二"],
            ["2. 另一题", "A. 选项一"],
        ]
        repeated = eo.collect_repeated_keys(groups)
        self.assertIn("1题干", repeated)
        self.assertIn("a选项一", repeated)
        self.assertNotIn("2另一题", repeated)
        self.assertEqual(eo.collect_repeated_keys([["只有一组"]]), set())

    def test_clean_ocr_lines_filters_ui_and_repeated_lines(self) -> None:
        raw = [
            "12:30",
            "单选题",
            "1. 下列说法正确的是",
            "A. 选项一",
            "A. 选项一",
            "林川",
            "［提示］",
        ]
        cleaned = eo.clean_ocr_lines(raw, {"a选项一"})
        self.assertEqual(cleaned, ["[单选题]", "1. 下列说法正确的是", "[提示]"])

    def test_analyze_question_text_detects_numbered_choice_question(self) -> None:
        text, number, is_question = eo.analyze_question_text(
            ["1. 下列说法正确的是", "A. 甲", "B. 乙"]
        )
        self.assertEqual(number, 1)
        self.assertTrue(is_question)
        self.assertIn("下列说法", text)
        _, _, type_only = eo.analyze_question_text(["[判断题]", "这是判断题"])
        self.assertTrue(type_only)
        _, number_none, not_question = eo.analyze_question_text(["普通说明文字"])
        self.assertIsNone(number_none)
        self.assertFalse(not_question)

    def test_compute_crop_box_and_invalid_ratio(self) -> None:
        self.assertEqual(eo.compute_crop_box(1080, 2400, 0.2), (1080, 1920, 0, 480))
        self.assertEqual(eo.compute_crop_box(100, 100, 0.99), (100, 2, 0, 99))
        with self.assertRaises(SystemExit):
            eo.compute_crop_box(100, 100, 1.0)

    def test_detect_candidates_and_mean_abs_diff(self) -> None:
        frame_a = bytes([10]) * eo.FRAME_BYTES
        frame_b = bytes([20]) * eo.FRAME_BYTES
        self.assertEqual(eo.mean_abs_diff(frame_a, frame_b), 10.0)
        candidates = eo.detect_candidates(
            [frame_a, frame_a, frame_b, frame_b], sample_fps=4.0, diff_threshold=0.8, duration=1.0
        )
        self.assertEqual(len(candidates), 2)
        self.assertEqual(candidates[0]["segment_index"], 1)
        self.assertEqual(candidates[1]["segment_index"], 2)

    def test_deduplicate_items_keeps_more_complete_duplicate(self) -> None:
        items = [
            {"text": "1. 题干", "question_number": 1, "frame_path": "/tmp/a.png"},
            {"text": "1. 题干 更完整", "question_number": 1, "frame_path": "/tmp/b.png"},
        ]
        kept, removed = eo.deduplicate_items(items, 0.8, keep_all_frames=True)
        self.assertEqual(len(kept), 1)
        self.assertEqual(len(removed), 1)
        self.assertEqual(kept[0]["text"], "1. 题干 更完整")
        self.assertEqual(removed[0]["dedup_status"], "replaced_by_more_complete")


class LogContractTests(unittest.TestCase):
    def test_configure_logging_emits_contract_records(self) -> None:
        buf = io.StringIO()
        root = logging.getLogger()
        old_handlers = list(root.handlers)
        old_level = root.level
        old_service = os.environ.get("LOG_SERVICE_NAME")
        old_trace = os.environ.get("LOG_PROBE_TRACE_ID")
        try:
            os.environ["LOG_SERVICE_NAME"] = "exam-video-solver"
            os.environ["LOG_PROBE_TRACE_ID"] = "trace-test"
            lc.configure_logging(level=logging.INFO, stream=buf)
            logger = logging.getLogger("exam_video_solver.test")
            logger.info("测试信息", extra={"event": "test_info", "fields": {"count": 2}})
            try:
                raise ValueError("boom")
            except ValueError:
                logger.error("测试错误", exc_info=True, extra={"event": "test_error"})
            records = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
        finally:
            root.handlers = old_handlers
            root.setLevel(old_level)
            if old_service is None:
                os.environ.pop("LOG_SERVICE_NAME", None)
            else:
                os.environ["LOG_SERVICE_NAME"] = old_service
            if old_trace is None:
                os.environ.pop("LOG_PROBE_TRACE_ID", None)
            else:
                os.environ["LOG_PROBE_TRACE_ID"] = old_trace
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["service"], "exam-video-solver")
        self.assertEqual(records[0]["trace_id"], "trace-test")
        self.assertEqual(records[0]["event"], "test_info")
        self.assertEqual(records[1]["level"], "error")
        self.assertEqual(records[1]["error_type"], "ValueError")

    def test_log_probe_script_emits_info_and_error(self) -> None:
        env = os.environ.copy()
        env["LOG_SERVICE_NAME"] = "ci-probe-test"
        env["LOG_PROBE_TRACE_ID"] = "trace-probe-test"
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "log_probe.py")],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        records = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        self.assertGreaterEqual(len(records), 2)
        self.assertTrue(any(r["level"] == "info" for r in records))
        self.assertTrue(any(r["level"] == "error" and r.get("error_type") for r in records))
        self.assertTrue(all(r["service"] == "ci-probe-test" for r in records))
        self.assertTrue(all(r["trace_id"] == "trace-probe-test" for r in records))


if __name__ == "__main__":
    unittest.main()
