# macOS App

版本 1.1.1。按下方步骤构建后，双击 `dist/1.1.1/TikTok LIVE Recorder.app` 即可运行，也可从同目录的 DMG 安装到“应用程序”。

主窗口使用 macOS 原生液态玻璃工具栏。进行中的录制显示写入时间线、重连次数和当前画质，历史任务可展开查看片段校验结果。⌘, 打开设置，⌘N 新增录制；取消后保留草稿。

- 新增录制支持最近频道、TikTok 和 TwitCasting 公开 HLS 视频直播。指定 /movie/数字 时严格匹配场次。
- 默认快速开录，首选档直接写盘并验证声音、画面、媒体时间和文件增长。TikTok 可选较慢的逐档实测。
- 断流后连续两次确认离线才结束同场重连。重连耗尽时，连续监控保留告警并只等待新场次。上场可在后台封装。音画时间轴异常时保留 TS。
- 监控默认每 15 秒检查一次。可选在最长 72 小时窗口内等下一场。手动停录同时结束监控，取消监控不影响已经开始的录制。
- 原生 SwiftUI 界面，TikTok 登录页使用 WebKit，后台调用内置 Python 录制引擎。
- Apple Silicon / arm64，最低 macOS 26。
- 内置 Python 3.13.14、Streamlink 8.6.2、PyCryptodome、FFmpeg/ffprobe 8.1.2 及动态库。无须 venv、Homebrew 或原项目目录。
- 默认连续 TS、结束后 stream copy 转 MP4、保留 TS；同格式重连素材按现有逻辑合并。可选清理仅转发现有 `--keep-mp4-only`。
- 断流后限时刷新同一场的直播地址，必要时切换档位并验证新连接。临时网络错误支持退避重试，默认最多 10 分钟、24 轮。
- 退出窗口/App 保留已启动的录制与有限开播监控，重开可管理；没有后台自启动组件。

## 文件与任务归属

App 的状态位于 `~/Library/Application Support/TikTok LIVE Recorder/var`，默认录像仍在 `~/Movies/TikTok-LIVE/@主播/日期时间__标题`。每个 App 任务额外写 `desktop-owner.json`；停止入口要求目录和归属标记都匹配，再调用原 CLI 的严格 PID 校验与停止/收尾。

App 读取其他活跃 `_worker` 进程对应的状态，只显示公开录制信息。外部任务没有停止入口；App 开始新任务前拒绝同主播的外部活动录制。macOS 进程参数通过 `KERN_PROCARGS2` 取真实边界，供含空格路径的身份校验使用；不记录原始参数或环境。

在“设置”点“获取 Cookie”，在 TikTok 官方页面扫码或用手机、邮箱登录，然后点“使用此次登录”。App 校验本次登录后，将 TikTok Cookie 以权限 0600 原子保存到用户资料目录的 `secrets/cookies.txt`。也可引用已有 Netscape 文件，验证通过后对新任务生效。之前版本保存的 App 文件可以继续使用。窗口会显示文件来源与操作结果。

App、DMG、ZIP 均采用明确文件白名单构建；不会复制项目的 `secrets/`、`var/`、录像、历史日志、备份或测试样本。第三方许可及供审阅的源码在 App 的 Resources 中。

## 本地构建

```bash
cd ~/Projects/tiktok-live
.venv/bin/python macos/build_app.py
```

构建脚本创建独立的 `.build/macos/build-venv`，按 `build-requirements.txt` 安装打包依赖，不修改录制所用的 `.venv`。需 Xcode 命令行工具、arm64 Python 3.13 和 `/opt/homebrew/bin/ffmpeg`、`ffprobe`；后两者及依赖仅在构建时读取，交付物内使用已重定位副本。

产物在 `dist/1.1.1/`，中间文件在 `.build/macos/`。构建执行原生编译、PyInstaller、嵌套本地 ad-hoc 签名、严格签名检查、Mach-O 动态库路径检查和用户数据文件排除，再生成 DMG、ZIP 与 SHA-256。

本地构建使用 ad-hoc 签名，未经 Apple 公证。默认 Bundle ID 为 `org.example.ttlive.recorder`。如果自定义该标识，请同时修改 `build_app.py` 和 `desktop_backend.py`。标识不同的历史任务会被视为外部任务，无法从新版本停止。
