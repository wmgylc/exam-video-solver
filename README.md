# exam-video-solver

把手机做题录屏视频整理成题目文本，并逐题给出答案与解析的技能包。

## 功能

- 输入一段做题 App 的录屏视频，用画面变化自动截取每道题的关键帧，避开开头的等待/封面页和顶部倒计时干扰。
- 调用 macOS 原生 Vision 做中英文 OCR，自动二值化去浅色水印、清洗界面文字、过滤非题目画面，并按题号和文本相似度去重。
- 截帧与 OCR 流水线并行，每张候选帧一次 FFmpeg 调用同时产出原图与二值化图，默认保持保守并发（截帧最多 4 线程、OCR 最多 2 进程）。
- 输出题目原文、关键帧截图与结构化识别结果，供助手逐题作答并保存 Markdown 解析文档。

## 环境要求

- macOS（OCR 依赖系统 Vision 框架）
- Python 3（仅使用标准库）
- FFmpeg / ffprobe：已随仓库内置在 `vendor/ffmpeg`（Apple Silicon 版本，无需安装）；Intel Mac 会自动回退到系统 `ffmpeg`，可自行 `brew install ffmpeg`
- OCR 工具：已随仓库内置 Apple Silicon 版本在 `vendor/ocr_vision`，无需编译；Intel Mac 或移除内置工具后会用系统 `swiftc` 编译，需要安装 Xcode Command Line Tools（`xcode-select --install`）

## 安装

克隆到全局技能目录：

```bash
git clone https://github.com/wmgylc/exam-video-solver.git ~/.agents/skills/exam-video-solver
```

也可以把仓库内容放到 `~/.agents/skills/exam-video-solver`。技能已设置 `disable-model-invocation: true`，只能手动显式触发，不会被模型自动调用。

## 使用

在对话中手动点名技能并附上视频路径；或先单独运行抽帧与 OCR：

```bash
python3 ~/.agents/skills/exam-video-solver/scripts/extract_and_ocr.py "/path/to/录屏.mp4"
```

运行后在视频同级目录生成 `<视频名>_ocr_work/`：

- `frames/`：关键帧原图（用于查看配图或补全识别）
- `frames_ocr/`：OCR 用的二值化图
- `questions_raw.txt`：按顺序整理后的题目文本
- `ocr_result.json`：时间点、题号、缺失题号、逐行 OCR 结果、过滤与去重记录

完整技能流程中，助手会读取上述结果，必要时查看关键帧原图补全视觉信息，逐题给出答案与解析，并把最终结果保存为视频同级的 `<视频名>_解析.md`。

## 常用参数

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--crop-top` | `0.20` | 变化检测裁掉的顶部比例，用于避开状态栏与倒计时 |
| `--sample-fps` | `4.0` | 画面变化检测采样帧率，翻题很快时可调高 |
| `--diff-threshold` | `0.8` | 换题判定阈值，漏题调低、误切题调高 |
| `--ocr-threshold` | `160` | OCR 前二值化阈值，用于去浅色水印，`0` 为关闭 |
| `--text-sim-threshold` | `0.85` | OCR 文本去重相似度阈值 |
| `--workers` | 自动（截帧最多 4 线程，OCR 最多 2 进程） | 并行截帧线程数；一般无需调整 |
| `--out-dir` | 视频同级 `<视频名>_ocr_work` | 中间产物输出目录 |
| `--keep-all-frames` | 关闭 | 保留去重前的候选帧，便于排查 |

## 适用与限制

- 主要面向竖屏手机做题 App 的录屏页面；若倒计时区域更高或水印更深，可调整 `--crop-top` 与 `--ocr-threshold`。
- 所有视频处理与 OCR 均在本机完成，不会上传网络。
- 已用含倒计时、斜向水印、快速翻题和等待页的录屏做过端到端测试。

## 测试与部署

- 运行 `./test.sh` 执行纯标准库单元测试与 Python 语法检查，不依赖 macOS Vision 或 FFmpeg。
- 运行日志遵循统一单行 JSON 契约，配置见 `.log-contract.json`，探针脚本为 `scripts/log_probe.py`。
- `./deploy.sh` 用于统一部署门禁校验：检查必要文件与脚本语法；该技能包默认在本地 macOS 使用，无需常驻服务。设置 `EXAM_VIDEO_SOLVER_INSTALL_DIR` 时会把技能包同步到指定目录。

## 目录结构

```text
.
├── SKILL.md                  # 技能定义与执行流程
├── scripts
│   ├── extract_and_ocr.py    # 抽帧、去重、OCR 主脚本
│   └── ocr_vision.swift      # macOS Vision OCR 工具
├── vendor/ocr_vision         # 内置 OCR 可执行文件（Apple Silicon，编译自 ocr_vision.swift）
└── vendor/ffmpeg             # 内置 FFmpeg 8.1.2 可执行文件与依赖库
```

## 许可证

[MIT](LICENSE)
