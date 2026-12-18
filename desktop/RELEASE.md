## 新增一键压制和可选声纹匹配

- 新导入的视频会在项目中保留一份副本。校对后点击「一键压制 MP4」即可保存修改、生成双语 ASS 并输出带字幕的新视频。音频项目和没有原视频副本的旧项目仍能导出 SRT / ASS。
- 需要区分说话人时，在导入页勾选「声纹匹配」，为 1–3 人各选择一份有授权的清晰单人语音。首次使用另下载约 72 MB。候选仅供听校，请人工判断。临时样本处理后删除，项目保留名字与相似度。
- 应用内置 Noto Sans CJK 中日文字体，附带 SIL OFL 许可。

## 下载后请先完整解压 ZIP

- Apple 芯片 Mac 请下载 **ShinyColors-Studio-macOS-arm64.zip**，解压后将 ShinyColors Studio 拖入「应用程序」，双击打开。按 ⌘Q 退出工作台服务。
- Windows 64 位 Intel / AMD 电脑请下载 **ShinyColors-Studio-Windows-x64.zip**，解压到较短的本地路径，双击文件夹内的 ShinyColors Studio.exe。请保留旁边的 Resources 文件夹。右键托盘图标可以退出。

应用会在默认浏览器打开本机工作台。无需安装 Python、FFmpeg 或 Node.js。首次转写会联网下载所选模型，推荐先用 Whisper Tiny 和本地日译中试跑（合计约 162 MB）。如连接失败可改选 HF Mirror。Qwen3-ASR 仅适用于 Apple 芯片。

导入自己的日语视频或音频，点击「开始转写和翻译」，听校后点击「保存并导出 SRT / ASS」。音轨、字幕、项目进度与模型缓存在本机。关闭浏览器标签页后服务仍在运行，退出应用前请等待处理完成。

本版未使用 Apple Developer ID 公证或 Windows 发行商证书，系统可能显示安全提醒。请从本仓库下载，核对 SHA256SUMS.txt，遵循设备的安全策略。GitHub 自动生成的 Source code 是源码包。
