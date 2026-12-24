#!/usr/bin/env python3
"""Extract question keyframes from exam screen-recording videos and run macOS Vision OCR."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import difflib
import json
import logging
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from log_contract import configure_logging  # noqa: E402


DETECT_WIDTH = 128
DETECT_HEIGHT = 128
FRAME_BYTES = DETECT_WIDTH * DETECT_HEIGHT


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="从手机做题录屏视频中按画面变化截取题目关键帧，并调用 macOS Vision OCR 识别去重。"
    )
    parser.add_argument("video", help="输入录屏视频路径")
    parser.add_argument(
        "--out-dir",
        default=None,
        help="输出目录（默认在视频同级目录创建 <视频名>_ocr_work）",
    )
    parser.add_argument(
        "--sample-fps",
        type=float,
        default=4.0,
        help="画面变化检测的采样帧率（默认 4.0）",
    )
    parser.add_argument(
        "--crop-top",
        type=float,
        default=0.20,
        help="检测区顶部裁切比例（默认 0.20，避开状态栏与倒计时）",
    )
    parser.add_argument(
        "--diff-threshold",
        type=float,
        default=0.8,
        help="换题判定阈值（128x128 灰度图平均像素差 0-255，默认 0.8）",
    )
    parser.add_argument(
        "--text-sim-threshold",
        type=float,
        default=0.85,
        help="OCR 文本二次去重相似度阈值（默认 0.85）",
    )
    parser.add_argument(
        "--ocr-threshold",
        type=int,
        default=160,
        help="OCR 前灰度二值化阈值（0-255，默认 160；0 表示关闭）",
    )
    parser.add_argument(
        "--keep-all-frames",
        action="store_true",
        help="保留去重前的所有候选关键帧 PNG 供调试",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=0,
        help="并行截帧线程数（默认自动，最多 4；OCR 另用最多 2 个进程）",
    )
    return parser.parse_args()


def resolve_media_tools() -> tuple[str, str]:
    vendor_dir = Path(__file__).resolve().parent.parent / "vendor" / "ffmpeg"
    if platform.machine() == "arm64":
        ffmpeg = vendor_dir / "ffmpeg"
        ffprobe = vendor_dir / "ffprobe"
        if (
            ffmpeg.is_file()
            and ffprobe.is_file()
            and os.access(ffmpeg, os.X_OK)
            and os.access(ffprobe, os.X_OK)
        ):
            return str(ffmpeg), str(ffprobe)
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if ffmpeg and ffprobe:
        return ffmpeg, ffprobe
    raise SystemExit("未找到可用的 ffmpeg/ffprobe（仓库内置版本仅支持 Apple Silicon，其他架构请先安装 ffmpeg）")


def probe_video(video_path: Path, ffprobe_bin: str) -> dict[str, Any]:
    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height,r_frame_rate,avg_frame_rate,duration",
        "-show_entries",
        "format=duration",
        "-of",
        "json",
        str(video_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise SystemExit(f"ffprobe 失败:\n{proc.stderr.strip()}")
    data = json.loads(proc.stdout)
    streams = data.get("streams") or []
    if not streams:
        raise SystemExit(f"未在视频中找到视频流: {video_path}")
    stream = streams[0]
    width = int(stream["width"])
    height = int(stream["height"])
    def parse_fps(rate_str: str | None) -> float:
        if not rate_str or rate_str == "0/0":
            return 0.0
        try:
            num, _, den = rate_str.partition("/")
            return float(num) / float(den) if den else float(num)
        except (ValueError, ZeroDivisionError):
            return 0.0

    fps = parse_fps(stream.get("avg_frame_rate")) or parse_fps(stream.get("r_frame_rate"))
    duration = float(
        stream.get("duration") or (data.get("format") or {}).get("duration") or 0.0
    )
    return {
        "width": width,
        "height": height,
        "fps": round(fps, 3),
        "duration": round(duration, 3),
    }


def compute_crop_box(width: int, height: int, crop_top: float) -> tuple[int, int, int, int]:
    if not (0.0 <= crop_top < 1.0):
        raise SystemExit(f"参数错误: --crop-top 必须在 [0.0, 1.0) 范围内，当前为 {crop_top}")
    y = int(round(height * crop_top))
    return width, max(2, height - y), 0, y


def stream_gray_frames(
    video_path: Path,
    sample_fps: float,
    crop_box: tuple[int, int, int, int],
    ffmpeg_bin: str,
) -> list[bytes]:
    cw, ch, cx, cy = crop_box
    vf = f"fps={sample_fps},crop={cw}:{ch}:{cx}:{cy},scale={DETECT_WIDTH}:{DETECT_HEIGHT}:flags=area"
    cmd = [
        ffmpeg_bin,
        "-v",
        "error",
        "-i",
        str(video_path),
        "-vf",
        vf,
        "-an",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "gray",
        "pipe:1",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdout is not None and proc.stderr is not None

    frames: list[bytes] = []
    while True:
        chunk = proc.stdout.read(FRAME_BYTES)
        if len(chunk) < FRAME_BYTES:
            break
        frames.append(chunk)

    stderr_text = proc.stderr.read().decode("utf-8", errors="replace").strip()
    if proc.wait() != 0:
        raise SystemExit(f"ffmpeg 采样失败:\n{stderr_text}")
    return frames


def mean_abs_diff(a: bytes, b: bytes) -> float:
    return sum(abs(pa - pb) for pa, pb in zip(a, b)) / len(a)


def detect_candidates(
    frames: list[bytes],
    sample_fps: float,
    diff_threshold: float,
    duration: float,
) -> list[dict[str, Any]]:
    if not frames:
        return []

    # 1. 按画面差异切分为连续的静态段
    segments: list[tuple[int, int]] = []
    seg_start = 0
    for i in range(1, len(frames)):
        if mean_abs_diff(frames[i - 1], frames[i]) >= diff_threshold:
            segments.append((seg_start, i - 1))
            seg_start = i
    segments.append((seg_start, len(frames) - 1))

    # 2. 过滤只有一帧的翻页混合过渡帧
    stable_segments: list[tuple[int, int]] = []
    for idx, (s, e) in enumerate(segments):
        if s == e and 0 < idx < len(segments) - 1:
            prev_mid = frames[sum(segments[idx - 1]) // 2]
            next_mid = frames[sum(segments[idx + 1]) // 2]
            cur = frames[s]
            d_prev = mean_abs_diff(prev_mid, cur)
            d_next = mean_abs_diff(cur, next_mid)
            d_skip = mean_abs_diff(prev_mid, next_mid)
            if d_prev < diff_threshold or d_next < diff_threshold:
                continue
            if (
                d_skip > 0
                and d_prev < d_skip * 0.80
                and d_next < d_skip * 0.80
                and d_prev + d_next <= d_skip * 1.35
            ):
                continue
        stable_segments.append((s, e))

    if not stable_segments:
        stable_segments = segments

    # 3. 每段取中间帧作为代表帧，并跳过与上一段视觉上仍相同的段
    candidates: list[dict[str, Any]] = []
    last_rep: bytes | None = None
    max_ts = max(0.0, duration - 0.05)
    for s, e in stable_segments:
        rep = (s + e) // 2
        rep_bytes = frames[rep]
        diff_from_prev = 0.0
        if last_rep is not None:
            diff_from_prev = mean_abs_diff(last_rep, rep_bytes)
            if diff_from_prev < diff_threshold:
                continue
        ts = min((rep + 0.5) / sample_fps, max_ts)
        candidates.append(
            {
                "segment_index": len(candidates) + 1,
                "timestamp": round(ts, 3),
                "start_time": round(s / sample_fps, 3),
                "end_time": round((e + 1) / sample_fps, 3),
                "diff_from_prev": round(diff_from_prev, 3),
            }
        )
        last_rep = rep_bytes
    return candidates


def extract_frame_pair(
    video_path: Path,
    timestamp: float,
    frame_png: Path,
    ocr_png: Path,
    threshold: int,
    ffmpeg_bin: str,
) -> Path:
    """一次 ffmpeg 调用同时抽取原图与二值化 OCR 图，减少进程启动和视频跳转。"""
    cmd = [
        ffmpeg_bin,
        "-v",
        "error",
        "-y",
        "-ss",
        f"{timestamp:.3f}",
        "-i",
        str(video_path),
    ]
    if threshold <= 0:
        cmd += ["-frames:v", "1", str(frame_png)]
        ocr_path = frame_png
    else:
        cmd += [
            "-filter_complex",
            "[0:v]split=2[orig][bw];"
            f"[bw]format=gray,lut=y='if(lt(val,{threshold}),0,255)'[bwout]",
            "-map",
            "[orig]",
            "-frames:v",
            "1",
            str(frame_png),
            "-map",
            "[bwout]",
            "-frames:v",
            "1",
            str(ocr_png),
        ]
        ocr_path = ocr_png
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    outputs = [frame_png, ocr_path] if threshold > 0 else [frame_png]
    if proc.returncode != 0 or any(not path.exists() for path in outputs):
        raise SystemExit(
            f"ffmpeg 抽取关键帧失败 (t={timestamp:.3f}s -> {frame_png}):\n{proc.stderr.strip()}"
        )
    return ocr_path


def extract_and_ocr_candidates(
    video_path: Path,
    candidates: list[dict[str, Any]],
    frames_dir: Path,
    ocr_frames_dir: Path,
    threshold: int,
    ffmpeg_bin: str,
    swift_bin: Path,
    workers: int,
) -> dict[str, dict[str, Any]]:
    if not candidates:
        return {}

    def extract_one(cand: dict[str, Any]) -> Path:
        frame_png = frames_dir / f"frame_{cand['segment_index']:04d}.png"
        ocr_png = ocr_frames_dir / f"frame_{cand['segment_index']:04d}_ocr.png"
        ocr_path = extract_frame_pair(
            video_path, cand["timestamp"], frame_png, ocr_png, threshold, ffmpeg_bin
        )
        cand["frame_path"] = str(frame_png.resolve())
        cand["ocr_frame_path"] = str(ocr_path.resolve())
        return ocr_path

    # Vision 在单进程内的并发识别加速有限，默认用小批量多进程并保持保守并发。
    ocr_processes = max(1, min(2, workers))
    target_batches = ocr_processes * 3
    batch_size = max(4, (len(candidates) + target_batches - 1) // target_batches)
    ocr_results: dict[str, dict[str, Any]] = {}

    with (
        ThreadPoolExecutor(max_workers=workers) as extract_pool,
        ThreadPoolExecutor(max_workers=ocr_processes) as ocr_pool,
    ):
        extraction_futures = [extract_pool.submit(extract_one, cand) for cand in candidates]
        ocr_futures = []
        pending: list[Path] = []
        for future in as_completed(extraction_futures):
            pending.append(future.result())
            if len(pending) >= batch_size:
                ocr_futures.append(ocr_pool.submit(run_vision_ocr_batch, swift_bin, pending))
                pending = []
        if pending:
            ocr_futures.append(ocr_pool.submit(run_vision_ocr_batch, swift_bin, pending))
        for future in ocr_futures:
            for item in future.result():
                ocr_results[item["path"]] = item
    return ocr_results


QUESTION_TYPE_RE = re.compile(r"(单选题|多选题|判断题|填空题|简答题|不定项选择题)")
OPTION_LINE_RE = re.compile(r"^\s*([A-H])\s*[.、．：:\)）]?\s*\S+")
NUMBERED_LINE_RE = re.compile(r"^\s*(\d{1,3})\s*[.、．]\s*\S+")

UI_LINE_PATTERNS = [
    re.compile(r"^\d{1,2}[:：]\d{2}\b"),
    re.compile(r"浙银智慧云"),
    re.compile(r"^[＜<〈く×Xx\s]+$"),
    re.compile(r"^[•·・…\.\s]+$"),
    re.compile(r"^交卷$"),
    re.compile(r"已答"),
    re.compile(r"剩余时间"),
    re.compile(r"上一题|下一题"),
    re.compile(r"答题卡|大题卡|笞题卡|答颗卡"),
    re.compile(r"^A\+$"),
    re.compile(r"^[O0Ｏo品]{1,3}$"),
    re.compile(r"^[（(]?\d+[)）]?$"),
    re.compile(r"^[（(]?\d+\s*[/\\|｜]\s*\d+[)）]?$"),
    re.compile(r"中国电信|中国联通|中国移动|VPN"),
]

WATERMARK_TAIL_RE = re.compile(r"\s*(?:林川|A\d{4,6}|20\d{2}/\d{1,2}/\d{1,2})\s*$")


def normalize_for_similarity(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", text.lower(), flags=re.UNICODE)


def collect_repeated_keys(line_groups: list[list[str]], min_ratio: float = 0.6) -> set[str]:
    groups = [lines for lines in line_groups if lines]
    if len(groups) < 2:
        return set()
    counts: dict[str, int] = {}
    for lines in groups:
        keys = {normalize_for_similarity(line) for line in lines if line.strip()}
        for key in keys:
            if key:
                counts[key] = counts.get(key, 0) + 1
    threshold = max(2, int(len(groups) * min_ratio))
    return {key for key, count in counts.items() if count >= threshold}


def clean_ocr_lines(raw_lines: list[str], repeated_keys: set[str]) -> list[str]:
    cleaned: list[str] = []
    for raw in raw_lines:
        line = raw.strip()
        if not line:
            continue
        line = line.replace("［", "[").replace("］", "]")
        key = normalize_for_similarity(line)
        if not key:
            continue

        type_match = QUESTION_TYPE_RE.search(line)
        if (
            type_match
            and not NUMBERED_LINE_RE.match(line)
            and len(key) <= len(type_match.group(1)) + 4
        ):
            normalized_type = f"[{type_match.group(1)}]"
            if not cleaned or cleaned[-1] != normalized_type:
                cleaned.append(normalized_type)
            continue

        if any(pattern.search(line) for pattern in UI_LINE_PATTERNS):
            continue
        if key in repeated_keys:
            continue
        if not re.search(r"[\u4e00-\u9fffA-Za-z]", line):
            continue

        line = WATERMARK_TAIL_RE.sub("", line).strip()
        if line and normalize_for_similarity(line):
            cleaned.append(line)
    return cleaned


def analyze_question_text(lines: list[str]) -> tuple[str, int | None, bool]:
    text = "\n".join(lines).strip()
    question_number: int | None = None
    for line in lines:
        match = NUMBERED_LINE_RE.match(line)
        if match:
            question_number = int(match.group(1))
            break
    option_count = sum(1 for line in lines if OPTION_LINE_RE.match(line))
    has_type = bool(QUESTION_TYPE_RE.search(text))
    is_question = has_type or (question_number is not None and option_count >= 2)
    return text, question_number, is_question


def resolve_swift_binary(swift_src: Path) -> Path:
    vendor_bin = (
        Path(__file__).resolve().parent.parent / "vendor" / "ocr_vision" / "ocr_vision"
    )
    if (
        platform.machine() == "arm64"
        and vendor_bin.is_file()
        and os.access(vendor_bin, os.X_OK)
    ):
        return vendor_bin

    target: Path | None = None
    for cand in (
        Path.home() / ".cache" / "exam-video-solver" / "ocr_vision",
        Path("/tmp") / "exam-video-solver-ocr_vision",
    ):
        try:
            cand.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
        if os.access(cand.parent, os.W_OK):
            target = cand
            break
    if target is None:
        raise SystemExit("无法找到可写缓存目录来编译 ocr_vision.swift")

    if target.exists() and swift_src.stat().st_mtime <= target.stat().st_mtime:
        return target
    if not shutil.which("swiftc"):
        raise SystemExit("未找到 swiftc，无法编译 macOS Vision OCR 工具")

    tmp_out = target.with_suffix(".tmp")
    cmd = [
        "swiftc",
        "-O",
        "-framework",
        "AppKit",
        "-framework",
        "CoreGraphics",
        "-framework",
        "ImageIO",
        "-framework",
        "Vision",
        str(swift_src),
        "-o",
        str(tmp_out),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        if tmp_out.exists():
            tmp_out.unlink()
        raise SystemExit(f"编译 ocr_vision.swift 失败:\n{proc.stderr.strip()}")
    tmp_out.replace(target)
    return target


def run_vision_ocr_batch(
    swift_bin: Path, frame_paths: list[Path]
) -> list[dict[str, Any]]:
    if not frame_paths:
        return []
    stdin = "\n".join(str(p.resolve()) for p in frame_paths) + "\n"
    proc = subprocess.run(
        [str(swift_bin), "--workers", "1", "--stdin"],
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise SystemExit(f"Vision OCR 运行失败:\n{proc.stderr.strip()}")
    payload = json.loads(proc.stdout)
    return payload.get("results", [])


def text_similarity(a: str, b: str) -> float:
    na = normalize_for_similarity(a)
    nb = normalize_for_similarity(b)
    if not na and not nb:
        return 1.0
    if not na or not nb:
        return 0.0
    return difflib.SequenceMatcher(None, na, nb).ratio()


def cleanup_item_frames(item: dict[str, Any], keep_all_frames: bool) -> None:
    if keep_all_frames:
        return
    for key in ("frame_path", "ocr_frame_path"):
        path = Path(item.get(key) or "")
        if path.is_file():
            path.unlink()


def deduplicate_items(
    items: list[dict[str, Any]],
    text_sim_threshold: float,
    keep_all_frames: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    kept: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []

    for item in items:
        text = item.get("text", "").strip()
        if not text:
            has_error = bool(item.get("ocr_error"))
            item["dedup_status"] = "dropped_ocr_error" if has_error else "dropped_empty"
            removed.append(item)
            cleanup_item_frames(item, keep_all_frames)
            continue

        cur_num = item.get("question_number")
        best_idx = -1
        best_score = 0.0
        best_raw_sim = 0.0
        for idx, prev in enumerate(kept):
            raw_sim = text_similarity(prev.get("text", ""), text)
            prev_num = prev.get("question_number")
            if cur_num is not None and prev_num is not None:
                score = min(1.0, raw_sim + 0.2) if cur_num == prev_num else raw_sim * 0.7
            else:
                score = raw_sim
            if score > best_score:
                best_idx, best_score, best_raw_sim = idx, score, raw_sim

        if best_idx >= 0 and best_score >= text_sim_threshold:
            prev = kept[best_idx]
            prev_len = len(normalize_for_similarity(prev.get("text", "")))
            cur_len = len(normalize_for_similarity(text))
            if cur_len > prev_len:
                prev["dedup_status"] = "replaced_by_more_complete"
                prev["merged_into_frame"] = item["frame_path"]
                prev["similarity"] = round(best_raw_sim, 4)
                removed.append(prev)
                cleanup_item_frames(prev, keep_all_frames)
                item["dedup_status"] = "kept"
                item["merged_from_similarity"] = round(best_raw_sim, 4)
                kept[best_idx] = item
            else:
                item["dedup_status"] = "dropped_duplicate"
                item["merged_into_frame"] = prev["frame_path"]
                item["similarity"] = round(best_raw_sim, 4)
                removed.append(item)
                cleanup_item_frames(item, keep_all_frames)
        else:
            item["dedup_status"] = "kept"
            kept.append(item)

    for idx, item in enumerate(kept, start=1):
        item["question_index"] = idx
    return kept, removed


def write_questions_txt(path: Path, kept_items: list[dict[str, Any]]) -> None:
    blocks: list[str] = []
    for item in kept_items:
        num = item.get("question_number")
        num_label = f"OCR题号={num}" if num is not None else "OCR题号=?"
        blocks.append(
            f"=== 第 {item['question_index']} 题（{num_label} | "
            f"t={item['timestamp']:.2f}s | {item['frame_path']}）===\n"
            f"{item['text'].strip()}"
        )
    path.write_text("\n\n".join(blocks) + ("\n" if blocks else ""), encoding="utf-8")


def main() -> None:
    configure_logging(level=logging.INFO, stream=sys.stderr)
    logger = logging.getLogger("exam_video_solver.extract")
    args = parse_args()
    logger.info(
        "开始处理录屏",
        extra={
            "event": "extract_started",
            "fields": {
                "sample_fps": args.sample_fps,
                "crop_top": args.crop_top,
                "diff_threshold": args.diff_threshold,
                "text_sim_threshold": args.text_sim_threshold,
                "ocr_threshold": args.ocr_threshold,
                "keep_all_frames": args.keep_all_frames,
                "workers": args.workers,
            },
        },
    )

    if args.sample_fps <= 0:
        raise SystemExit("--sample-fps 必须大于 0")
    if not (0.0 <= args.text_sim_threshold <= 1.0):
        raise SystemExit("--text-sim-threshold 必须在 [0.0, 1.0] 范围内")
    if not (0 <= args.ocr_threshold <= 255):
        raise SystemExit("--ocr-threshold 必须在 [0, 255] 范围内")
    if args.workers < 0:
        raise SystemExit("--workers 不能为负数")
    ffmpeg_bin, ffprobe_bin = resolve_media_tools()
    workers = args.workers or min(4, max(2, os.cpu_count() or 2))

    video_path = Path(args.video).expanduser().resolve()
    if not video_path.exists():
        raise SystemExit(f"视频文件不存在: {video_path}")

    out_dir = (
        Path(args.out_dir).expanduser().resolve()
        if args.out_dir
        else video_path.parent / f"{video_path.stem}_ocr_work"
    )
    frames_dir = out_dir / "frames"
    ocr_frames_dir = out_dir / "frames_ocr"
    frames_dir.mkdir(parents=True, exist_ok=True)
    ocr_frames_dir.mkdir(parents=True, exist_ok=True)

    meta = probe_video(video_path, ffprobe_bin)
    crop_box = compute_crop_box(meta["width"], meta["height"], args.crop_top)
    logger.info(
        "视频信息探测完成",
        extra={
            "event": "video_probed",
            "fields": {
                "duration_s": meta["duration"],
                "width": meta["width"],
                "height": meta["height"],
                "fps": meta["fps"],
            },
        },
    )

    sampled_frames = stream_gray_frames(video_path, args.sample_fps, crop_box, ffmpeg_bin)
    candidates = detect_candidates(
        sampled_frames, args.sample_fps, args.diff_threshold, meta["duration"]
    )
    logger.info(
        "候选关键帧检测完成",
        extra={
            "event": "candidates_detected",
            "fields": {
                "sampled_frames": len(sampled_frames),
                "candidate_frames": len(candidates),
            },
        },
    )

    script_dir = Path(__file__).resolve().parent
    swift_src = script_dir / "ocr_vision.swift"
    if not swift_src.exists():
        raise SystemExit(f"缺少 OCR 脚本: {swift_src}")
    swift_bin = resolve_swift_binary(swift_src)
    ocr_map = extract_and_ocr_candidates(
        video_path,
        candidates,
        frames_dir,
        ocr_frames_dir,
        args.ocr_threshold,
        ffmpeg_bin,
        swift_bin,
        workers,
    )
    logger.info(
        "候选帧 OCR 完成",
        extra={
            "event": "ocr_completed",
            "fields": {
                "candidate_frames": len(candidates),
                "ocr_results": len(ocr_map),
            },
        },
    )

    items: list[dict[str, Any]] = []
    for cand in candidates:
        ocr_res = ocr_map.get(cand["ocr_frame_path"], {})
        item = dict(cand)
        item["ocr_raw_text"] = ocr_res.get("text", "")
        item["ocr_lines"] = ocr_res.get("lines", [])
        item["raw_lines"] = [
            line.get("text", "")
            for line in (ocr_res.get("lines") or [])
            if isinstance(line, dict)
        ]
        if ocr_res.get("error"):
            item["ocr_error"] = ocr_res["error"]
        items.append(item)

    repeated_keys = collect_repeated_keys([item["raw_lines"] for item in items])
    filtered_out: list[dict[str, Any]] = []
    valid_items: list[dict[str, Any]] = []
    for item in items:
        cleaned_lines = clean_ocr_lines(item.pop("raw_lines"), repeated_keys)
        text, question_number, is_question = analyze_question_text(cleaned_lines)
        item["text"] = text
        item["lines"] = cleaned_lines
        item["question_number"] = question_number
        if not is_question:
            item["filtered_status"] = "non_question_screen"
            filtered_out.append(item)
            cleanup_item_frames(item, args.keep_all_frames)
            continue
        valid_items.append(item)

    kept_items, removed_items = deduplicate_items(
        valid_items, args.text_sim_threshold, args.keep_all_frames
    )
    logger.info(
        "题目过滤与去重完成",
        extra={
            "event": "questions_filtered",
            "fields": {
                "filtered_non_question": len(filtered_out),
                "kept_questions": len(kept_items),
                "removed_duplicates": len(removed_items),
            },
        },
    )

    detected_numbers = [
        item["question_number"]
        for item in kept_items
        if item.get("question_number") is not None
    ]
    max_number = max(detected_numbers, default=0)
    present = set(detected_numbers)
    missing_numbers = [n for n in range(1, max_number + 1) if n not in present]

    result_json_path = out_dir / "ocr_result.json"
    questions_txt_path = out_dir / "questions_raw.txt"

    result_payload = {
        "video_path": str(video_path),
        "video_meta": meta,
        "params": {
            "sample_fps": args.sample_fps,
            "crop_top": args.crop_top,
            "diff_threshold": args.diff_threshold,
            "text_sim_threshold": args.text_sim_threshold,
            "ocr_threshold": args.ocr_threshold,
            "keep_all_frames": args.keep_all_frames,
            "workers": workers,
        },
        "detect_crop_box_px": {
            "width": crop_box[0],
            "height": crop_box[1],
            "x": crop_box[2],
            "y": crop_box[3],
        },
        "sampled_frame_count": len(sampled_frames),
        "candidate_frame_count": len(candidates),
        "filtered_non_question_count": len(filtered_out),
        "kept_question_count": len(kept_items),
        "detected_question_numbers": detected_numbers,
        "missing_question_numbers": missing_numbers,
        "questions": kept_items,
        "dedup_removed": removed_items,
        "filtered_non_question": filtered_out,
    }
    result_json_path.write_text(
        json.dumps(result_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    write_questions_txt(questions_txt_path, kept_items)
    logger.info(
        "结果文件已写入",
        extra={
            "event": "results_written",
            "fields": {
                "kept_questions": len(kept_items),
                "missing_questions": len(missing_numbers),
                "out_dir": str(out_dir),
            },
        },
    )

    print(
        json.dumps(
            {
                "video": str(video_path),
                "duration_s": meta["duration"],
                "sampled_frames": len(sampled_frames),
                "candidate_frames": len(candidates),
                "filtered_non_question": len(filtered_out),
                "kept_questions": len(kept_items),
                "detected_question_numbers": detected_numbers,
                "missing_question_numbers": missing_numbers,
                "out_dir": str(out_dir),
                "ocr_result_json": str(result_json_path),
                "questions_raw_txt": str(questions_txt_path),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
