#!/usr/bin/env python3
"""Emit contract-compliant probe events for CI log validation."""

from __future__ import annotations

import logging
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from log_contract import configure_logging  # noqa: E402


def main() -> int:
    configure_logging(level=logging.INFO, stream=sys.stdout)
    logger = logging.getLogger("exam_video_solver.log_probe")
    logger.info(
        "日志探针运行正常",
        extra={"event": "log_probe_ok", "fields": {"probe": "ok"}},
    )
    try:
        raise RuntimeError("intentional log probe error")
    except RuntimeError:
        logger.error(
            "日志探针错误事件",
            exc_info=True,
            extra={"event": "log_probe_error", "fields": {"probe": "error"}},
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
