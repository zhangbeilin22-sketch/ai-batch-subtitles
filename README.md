# AI 批量字幕

Windows 桌面工具，用本地模型把日语或英语视频批量转成简体中文字幕。也可以直接翻译已有的 `.srt`，保留字幕编号和时间轴。安装依赖后，视频识别和字幕翻译均在本机运行，无需 API 密钥。

| 输入 | 处理方式 | 输出 |
| --- | --- | --- |
| 日语视频 | FFmpeg 提取音轨，CrispASR + Cohere 识别，Hy-MT2 翻译 | `视频名.zh-CN.srt` |
| 英语视频 | 另装 Whisper GGML 识别模型，再用 Hy-MT2 翻译 | `视频名.zh-CN.srt` |
| 日语或英语 SRT | 自动根据文本判断语言，直接用 Hy-MT2 翻译 | `原文件名.zh-CN.srt` |

## 下载与安装

1. 从 [GitHub 发布页](https://github.com/zhangbeilin22-sketch/ai-batch-subtitles/releases/latest) 下载 `AI-Batch-Subtitles-v1.3.0-Windows-x64.zip` 并解压到可写的本地目录，例如 `C:\AI-Batch-Subtitles`。推荐使用 NTFS。
2. 安装 **64 位 Python 3.14**，保留 Tcl/Tk、pip 和 Python 启动器。用 `py -3.14 --version` 确认版本。需要 Windows 10/11 x64 和支持 CUDA 13.3 的 NVIDIA 显卡驱动。建议预留 10 GB 磁盘空间给模型、推理引擎、下载缓存及临时音频。 [Python Windows 下载](https://www.python.org/downloads/windows/) · [NVIDIA 驱动](https://www.nvidia.com/Download/index.aspx)
3. 双击 `安装运行依赖.cmd`。脚本会下载固定版本的引擎和日语识别所需模型，校验 SHA-256 后放入项目目录。下载中断时可重新运行。首次安装需访问 GitHub、PyPI 和 Hugging Face（模型可回退到镜像）。
4. 双击 `启动AI批量字幕.cmd` 或运行 `py -3.14 app.py`。Hy-MT2 服务自动启动，固定监听 `127.0.0.1:8086`。关掉界面后服务仍可复用，运行 `停止HyMT2翻译服务.cmd` 可释放显存。

只翻译已有 SRT 时，可以从项目目录执行 `py -3.14 scripts/setup_windows.py --translation-only`，省去 FFmpeg 和识别模型的下载。安装完成后直接打开界面的「翻译」页，或使用下方命令。

## 批量生成字幕

1. 在「文件」页添加视频或文件夹，也可以从资源管理器拖放。视频原文件以只读方式打开。
2. 选择输入语言并开始批处理。默认选日语，在视频同目录写入 `.zh-CN.srt`。例如，同目录有 `film.mp4` 和 `film.mkv` 时，会分别使用 `film.mp4.zh-CN.srt` 和 `film.mkv.zh-CN.srt`。已有对应目标字幕默认跳过。
3. 中断后重新打开程序，可利用保存的队列和缓存继续。部分对白翻译失败时，程序保留编号和时间轴，可在「翻译」页补译空行。如果所有需要翻译的对白都失败，本次任务报错，并保留已有字幕。

界面与命令行默认使用同一份队列。同一时间只有一个实例可以读写该队列；占用它的程序退出后即可继续。若要独立运行另一组视频，可以给命令行传入 `--state "D:\Batch2\queue.json"`。

英语视频需要兼容的 `ggml-small.en.bin` 等 Whisper GGML 模型。若使用视频语言自动检测，另需 `ggml-base.bin` 等多语言版本。模型放在 `软件/SubtitleEdit/CrispASR/models/` 后会被自动发现，也可用 `config.json` 的 `english_asr_model`、`lid_model` 指定本地路径。英语 SRT 文本翻译仅需 Hy-MT2。 [Whisper GGML 模型](https://huggingface.co/ggerganov/whisper.cpp)

自动关机默认关闭。开启后，界面会检查当前队列及后台任务，再安排 60 秒倒计时。倒计时中添加任务会先撤销关机；系统撤销失败时，窗口会显示原因并保留重试入口。命令行的 `--shutdown-after` 可用 `shutdown /a` 取消计划。

## 命令行

在 PowerShell 中进入解压目录后运行。

```powershell
# 打开图形界面
py -3.14 app.py

# 批量处理文件夹中的日语视频
py -3.14 app.py --headless --input "D:\Videos" --language ja

# 翻译日语或英语 SRT，可省略 --output 使用默认文件名
py -3.14 app.py --translate-srt "D:\Videos\movie.en.srt" --output "D:\Videos\movie.zh-CN.srt"

# 翻译服务和自检
py -3.14 app.py --start-translator
py -3.14 app.py --translator-status
py -3.14 app.py --stop-translator
py -3.14 app.py --self-test
```

`--self-test` 会检查完整的视频处理依赖，并执行一次真实翻译。仅装翻译依赖时，可以用实际 SRT 验证。所有命令见 `py -3.14 app.py --help`。

## 文件位置与排查

| 内容 | 位置 |
| --- | --- |
| 设置、队列 | `config.json`、`queue_state.json`，由程序运行时生成 |
| 运行日志、翻译日志 | `日志/运行日志.txt`、`日志/hy-mt2-8086.log` |
| 断点缓存、临时音频 | `缓存/AIZimu/` |
| 下载缓存 | `下载/dependencies/`，安装结束后可删除，重新安装会再次下载 |
| FFmpeg | `软件/FFmpeg/bin/`，也识别原版的 `软件/FFmpeg/` 和系统 `PATH` |
| llama.cpp 与 CUDA 运行库 | `软件/llama.cpp-hy-mt2/` |
| Hy-MT2 模型 | `模型/Hy-MT2-1.8B-GGUF/Hy-MT2-1.8B-Q8_0.gguf` |
| CrispASR 与日语模型 | `软件/SubtitleEdit/CrispASR/` 和其中的 `models/` |

- **显存不足**时可先关闭其他推理服务。ASR 会根据显存情况选择 GPU 或 CPU，当前翻译安装包使用 CUDA 推理。
- **8086 已被占用**时，请先确认该端口上的进程。程序只会复用加载了 Hy-MT2 的服务。
- **安装校验失败**时，按脚本输出的路径检查损坏文件。ZIP 可从对应的上游发布页手动下载到 `下载/dependencies/`。模型可从下表手动下载，文件名和路径按上表放置。脚本再次运行时会校验这些文件。
- **引擎读不到含中文的路径**时，检查 Windows 临时目录是否可写并使用 ASCII 路径。程序为需要的模型和缓存目录创建本地 NTFS 联接以兼容原生引擎。输入视频路径可包含中文和空格。
- **想用 Subtitle Edit 手动校对**时，可另行下载便携版，将其解压到 `软件/SubtitleEdit/`，再双击该目录上一级的 `启动AI字幕.vbs`。 [Subtitle Edit 发布页](https://github.com/SubtitleEdit/subtitleedit/releases)

## 版本和许可

项目源码和启动脚本采用 [MIT 许可证](LICENSE)。发布 ZIP 包含源码、安装脚本和说明。运行库和模型由安装脚本从各自来源下载，并遵循各自的许可。

| 组件 | 安装版本与来源 |
| --- | --- |
| llama.cpp | b10891 Windows x64 CUDA 13.3，含独立 CUDA 运行库下载项。 [上游发布页](https://github.com/ggml-org/llama.cpp/releases/tag/b10891) · [NVIDIA CUDA 许可](https://docs.nvidia.com/cuda/eula/index.html) |
| FFmpeg | Gyan 8.1.2 Essentials Windows 构建。 [发布页](https://github.com/GyanD/codexffmpeg/releases/tag/8.1.2) |
| CrispASR | 0.8.50 Windows x64 CUDA 13。 [上游发布页](https://github.com/CrispStrobe/CrispASR/releases/tag/v0.8.50) |
| Hy-MT2 | 腾讯混元 1.8B Q8_0。 [模型和许可证](https://huggingface.co/tencent/Hy-MT2-1.8B-GGUF) |
| Cohere 日语识别 | `cohere-asr-ja-q8_0.gguf`。 [模型和许可证](https://huggingface.co/CKHO/cohere-asr-ja-GGUF) |
| Silero VAD | 6.2.0 GGML，默认关闭。 [模型和许可证](https://huggingface.co/ggml-org/whisper-vad) |
| tkinterdnd2 | 0.7.0，支持 Windows 资源管理器拖放。 [PyPI](https://pypi.org/project/tkinterdnd2/0.7.0/) |

## 开发与验证

克隆或解压本仓库后，安装方式与发布 ZIP 相同。`app.py` 是 GUI 和 CLI 入口，`core/` 保存识别、翻译、队列和 SRT 处理逻辑，`scripts/setup_windows.py` 管理固定版本和 SHA-256 校验。

```powershell
py -3.14 app.py --gui-check
py -3.14 app.py --self-test
py -3.14 -m unittest discover -s 测试 -p "test_*.py"
```

回归测试需要本地 Hy-MT2 服务。关机测试使用模拟命令，可直接运行。
