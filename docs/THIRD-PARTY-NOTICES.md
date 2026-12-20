# 第三方组件与许可说明

本项目以 MIT 许可开源（见根目录 `LICENSE`）。仓库内与运行时涉及的第三方组件如下：

| 组件 | 位置 / 获取方式 | 许可 | 说明 |
|---|---|---|---|
| whisper.cpp（`whisper-cli.exe` 与 DLL） | `tools/whisper/`（Windows 构建，随仓库提供） | MIT | 仅用于可选的本机语种识别（`scripts/lang_detect.py`）；源码与许可见 <https://github.com/ggml-org/whisper.cpp> |
| whisper tiny 模型（`ggml-tiny.bin`） | 不入库；`python scripts/fetch_deps.py --what model` 下载 | MIT（whisper.cpp 模型） | 约 74MB，首次做语种识别时按需下载并校验 SHA-256 |
| ffmpeg / ffprobe | 不入库（211MB）；`python scripts/fetch_deps.py --what ffmpeg` 下载，Linux 用系统包 | GPL（见发行包内 LICENSE） | 转封装、抽音频、去水印；仅以独立可执行文件调用，不链接进本项目代码 |
| PySocks（可选） | `pip install PySocks` | BSD | 仅当 `PROXY` 为 `socks5://` / `socks5h://` 时需要；不安装时 HTTP 代理仍可用 |
| paramiko（可选） | `pip install paramiko` | LGPL | 仅可选 SFTP 相关脚本需要，主服务不依赖 |

说明：仓库不分发 ffmpeg 与 whisper 模型文件；`tools/whisper/` 下的可执行文件来自 whisper.cpp 项目的 Windows 构建（MIT），版权归 whisper.cpp 作者所有。
