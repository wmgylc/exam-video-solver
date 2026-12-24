# 第三方组件声明

## FFmpeg

本仓库 `vendor/ffmpeg` 目录内置了 FFmpeg 8.1.2（ffmpeg、ffprobe 及其动态库），用于本地视频抽帧处理，遵循 GNU General Public License v3。

- 项目主页：https://ffmpeg.org
- 对应源码：https://ffmpeg.org/releases/ffmpeg-8.1.2.tar.xz
- 构建来源：Homebrew `ffmpeg` 8.1.2（Apple Silicon）
- 许可证全文见 `vendor/ffmpeg/COPYING.GPLv3`、`vendor/ffmpeg/LICENSE.md`

仓库仅调整了动态库加载路径以支持目录内独立运行，未修改 FFmpeg 功能代码。
