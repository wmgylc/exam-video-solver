---
name: exam-video-solver
description: 仅限用户显式手动调用（如通过斜杠命令或明确点名），禁止模型自动触发。从手机做题录屏视频中按画面变化截取题目关键帧，调用 macOS 原生 Vision OCR 识别题目文本并去重，最后给出全部题目答案与简明解析并保存为 Markdown 文档。
disable-model-invocation: true
---

# 考试录屏解题助手（exam-video-solver）

仅在用户显式手动调用本技能时执行：从手机做题录屏视频按画面变化截取题目关键帧，用 macOS 原生 Vision OCR 识别并去重，必要时查看原图补全视觉信息，最后逐题给出答案与解析并保存 Markdown。

## 约束

- **严禁修改任何 `AGENTS.md`**。
- 仅使用 Python 3 标准库、仓库内置的 `ffmpeg`/`ffprobe` 与 OCR 工具（Apple Silicon）和 macOS 原生 Vision，不依赖第三方 pip 包；非 Apple Silicon 自动回退系统 `ffmpeg`，并用系统 `swiftc` 编译 OCR 工具。
- 画面变化检测默认裁掉顶部 20%（`--crop-top 0.20`），避开状态栏和倒计时；OCR 截图保留完整画面。
- OCR 前默认二值化（`--ocr-threshold 160`）去掉浅色水印；识别后自动清洗界面文字并过滤非题目画面。

## 执行流程

1. **获取视频并确认参数**
   - 获取录屏视频路径，按需调整：`--crop-top`（默认 0.20）、`--sample-fps`（默认 4.0）、`--diff-threshold`（默认 0.8，漏题调低、误切题调高）、`--ocr-threshold`（默认 160，0 为关闭）、`--text-sim-threshold`（默认 0.85）、`--out-dir`（默认视频同级 `<视频名>_ocr_work`）。
   - Markdown 默认保存到视频同级 `<视频名>_解析.md`，也可由用户指定路径。

2. **运行抽帧与 OCR 脚本**
   ```bash
   python3 ~/.agents/skills/exam-video-solver/scripts/extract_and_ocr.py "<视频路径>"
   ```
   Apple Silicon 直接使用内置 OCR 工具；其他环境自动编译并缓存 `ocr_vision.swift` 到 `~/.cache/exam-video-solver/ocr_vision`（不可写时退回 `/tmp`）。默认以保守并发流水线执行（截帧最多 4 线程、OCR 最多 2 进程，可用 `--workers` 调整），输出目录包含：
   - `frames/frame_XXXX.png` 关键帧原图（看图补全用）与 `frames_ocr/` 二值化图；
   - `ocr_result.json`：时间点、题号、缺失题号、识别文本、行置信度与边界框、被过滤/去重记录；
   - `questions_raw.txt`：按顺序整理后的题目文本。

3. **读取结果并按需看图补全**
   - 读取 `questions_raw.txt` 与 `ocr_result.json`。
   - 若某题文本过短、残缺/乱码、公式失真、选项字母丢失，或包含“如图”“下图”“曲线”等配图提示，直接读取对应 `frame_path` 原图补全后再作答。
   - 若 `missing_question_numbers` 非空或发现漏题/误合并，可调整 `--diff-threshold`、`--sample-fps` 或 `--ocr-threshold` 重跑一次，或用 `--keep-all-frames` 保留候选帧排查。

4. **逐题作答并保存 Markdown**
   - 对全部题目按顺序给出题号、题干摘要、题型、正确答案与简明解析；不确定处如实标注。
   - 在对话中直接输出完整结果，同时保存 Markdown 文档到约定路径。
