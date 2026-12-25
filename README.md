# ttlive — TikTok LIVE / TwitCasting 本地录制工具

录制 TikTok LIVE 或 TwitCasting 公开 HLS 视频直播。任务和录像保存在本机。

- 解析当前直播，绑定 `live_id`；
- App 默认快速开录，优先原画并对实际录像做音视频校验。TikTok 也可选择逐档实测；
- 用 FFmpeg `stream copy` 连续写一个可恢复的 MPEG-TS 文件，默认不定时切片；
- 录制停止后无损封装成 fast-start MP4；同格式的多次连接在收尾时合并；
- 后台独立运行，不依赖聊天窗口；
- 停止、断流、429、崩溃后都有明确状态和恢复路径。

在“新增录制”中粘贴链接或选择最近频道。选“监控开播”可定时启动、默认每 15 秒检查。默认只录一场。勾选连续监控后，在同一时间窗口内按直播 ID 区分新场次。窗口到期保留已启动的录制。手动停止录制结束该监控，取消监控保留正在录制的任务。

支持 https://twitcasting.tv/频道名 和带 /movie/数字 的单场链接。单场链接只录匹配的直播 ID，不能用于连续监控。暂不支持回放、密码场、付费场、纯音频或仅提供 WebSocket 的直播。TikTok Cookie 不会用于 TwitCasting。

**macOS App 1.1.1** 适用于 Apple Silicon 和 macOS 26 及以上。请按[安装与构建说明](macos/README.md)从源码构建。

仓库只包含源码、构建脚本、使用说明和测试。登录文件、任务状态、录像、测试媒体和安装包均保存在本地。分享诊断信息前，请检查频道、直播 ID 和本机路径。


---

## 1. 环境与安装

参考环境

- macOS 27.0.1 (arm64)
- Python 3.13.14（项目独立 venv）
- Streamlink 8.6.2
- FFmpeg / ffprobe 8.1.2

`setup` 会检查 FLV demuxer、MPEG-TS/MP4/segment muxer、HEVC/H.264/AAC decoder 和 `segment_list_flags`；换版本后请先跑 `setup` 和本地测试。

### 示例目录

```text
~/Projects/tiktok-live/       项目、venv、状态和日志
~/Movies/TikTok-LIVE/         录像输出（可按需改）
```

### 首次准备

如果项目目录里还没有 `.venv`（全新机器），先：

```bash
cd ~/Projects/tiktok-live
./bootstrap.sh
```

`bootstrap.sh` 会用 Python 3.11+ 创建 `.venv`、从 `requirements.txt` 安装 Streamlink，然后调用 `setup`。

已有 `.venv` 时，直接：

```bash
cd ~/Projects/tiktok-live
./bin/ttlive setup
```

`setup` 会：

- 检查 Python >= 3.11；
- 检查项目 `.venv` 内的 Streamlink；
- 检查 ffmpeg / ffprobe 及所需封装/编码能力；
- 创建输出目录和状态目录；
- 把版本与检查结果写入 `var/versions.json`。

如果缺 FFmpeg：

```bash
brew install ffmpeg
```

或从官方页面下载：<https://ffmpeg.org/download.html>。

Streamlink 只装进项目 venv：

```bash
.venv/bin/python -m pip install "streamlink==8.6.2"
```

> 本项目不修改系统 Python，也不把依赖装进系统 site-packages。

---

## 2. 入口

```bash
cd ~/Projects/tiktok-live

# 1) 检查环境（不会开录）
./bin/ttlive setup

# 2) 开始录当前这一场
./bin/ttlive start 'https://www.tiktok.com/@example_channel/live'

# TikTok CLI 保留原有逐档默认值，添加 --fast-start 使用 App 的快速模式
./bin/ttlive start 'https://www.tiktok.com/@user/live' --fast-start

# TwitCasting 自动使用快速模式
./bin/ttlive start 'https://twitcasting.tv/c:example'
./bin/ttlive watch 'https://twitcasting.tv/c:example' --poll 15 --max-wait 6 --repeat --notify none

# 3) 查看状态
./bin/ttlive status
./bin/ttlive status <job>
./bin/ttlive status --all
./bin/ttlive status <job> --json

# 4) 停止指定任务
./bin/ttlive stop <job>

# 5) 等到开播再自动录（只盯这一场，录完退出）
./bin/ttlive watch 'https://www.tiktok.com/@user/live' --at 20:00
```

辅助入口：

```bash
./bin/ttlive list
./bin/ttlive logs <job> --ffmpeg
./bin/ttlive recover <job>
```

### watch：按需短时监控

主播说 8 点开播但常常不准点，用 `watch` 盯住这一场：

```bash
# 到 20:00 开始每 60 秒查一次，一开播立刻录，录完自己退出
./bin/ttlive watch 'https://www.tiktok.com/@user/live' --at 20:00

# 挂后台（关终端也继续）
./bin/ttlive watch 'https://www.tiktok.com/@user/live' --at 20:00 --detach
```

| 参数 | 默认 | 说明 |
|---|---|---|
| `--at` | 立即 | `HH:MM` 或 ISO；**已过去就立即开始**，不会傻等到明天 |
| `--poll` | `60` | 每多少秒查一次开播 |
| `--max-wait` | `6` | 最多等几小时还没开播就放弃 |
| `--retry` | `6` | 启动总尝试次数。依次等待 2、5、10、15、30 秒，额外尝试间隔上限 30 秒 |
| `--notify` | `telegram` | `hermes send` 目标，逗号分隔；`none` 关闭 |
| `--detach` | 关 | 后台运行，日志在 `var/logs/watch_*.log` |
| `--keep-mp4-only` | 关 | 将录后验证清理 TS 策略传给录制任务；失败或不确定的源分段保留 |
| `--fast-start` | TikTok CLI 默认关 | 直接录制并校验，TwitCasting 始终开启 |
| `--repeat` | 关 | 在原监控窗口内继续等下一场，窗口限制为 0.05–72 小时 |

每次监控一个频道，不安装常驻服务。连续监控在旧场全部写入进程退出后即可等待下一场，旧任务独立完成 MP4 封装和校验。重连耗尽时保留错误记录，当前场次不再自动重开。连续模式仅在原窗口内等待新 ID。取消监控不停止已创建的任务，停止录制则结束其跟随监控。
Ctrl-C 只停监控，不影响已经开始的录制（用 `./bin/ttlive stop <job>` 停录制）。

`watch` 只有在 worker 确认画面、声音和持续写入、进入健康录制状态后，才通知「开始录制」。后台任务创建成功不代表已经录上。

- API 已公布 `status=2`，但解析仍离线或缺少真实 `live_id` 时，回到原监控窗口按 `--poll` 等待，不消耗 `--retry` 的实际启动失败次数；等待窗口不会重新计时。
- 首次启动出现临时网络或写入验证错误后，按上表重试。单场模式在多次尝试之间保留第一个有效的 streamId。App 已保存 TikTok 登录时，开播监控与录制共用同一种解析方式。
- 等待窗口届满后不再新建录制任务；已经开始的任务仍跟随到结束，不会被等待截止时间切断，也不会自动录下一场。
- 监控接口或 worker 返回 401/403/429、用户停止、磁盘不足等明确终止原因时，不会自动重启。429 的 `Retry-After` 仅在响应提供时显示。

`start` 默认最多等 80 秒，只有确认**画面、声音、文件持续增长**后才报告「已开录」。脚本化场景可以：

```bash
./bin/ttlive start 'https://www.tiktok.com/@user/live' --no-wait
```

默认单文件录制；`--segment-seconds 0` 表示不定时分段。正数仅用于显式启用兼容的分段模式：

```bash
./bin/ttlive start 'https://www.tiktok.com/@user/live' --segment-seconds 300
```

---

## 3. 输出结构

默认每次连续连接只写 `segments/a01.ts` 一个源文件；`segments/` 是兼容历史任务的目录名，不再按时间生成多段。停止或下播后生成一个不带分段序号的 MP4。同格式重连会无损合为一个总文件；编码、分辨率或音轨不兼容时保留原文件并在 `single_file` 和录制信息中说明。合并不补录断线缺失，也不宣称去除了画质切换重叠。

源 TS 默认保留。多连接合并的源文件为便于恢复仍保留，即使使用 `--keep-mp4-only`；单连接仍执行原有完整校验清理。

```text
~/Movies/TikTok-LIVE/
└── @example_channel/
    └── 2025-01-01_20-00-00__直播标题/
        ├── mp4/
        │   ├── example_channel_2025-01-01_20-00-00_00001_1080p60_H264.mp4
        │   └── ...
        ├── segments/             # 原始 TS 和分段 CSV
        ├── failed/               # 收尾后将校验失败的 MP4 放在这里（如有）
        ├── 录制信息.txt
        └── manifest.json
```

- 默认保留原始 `.ts`。仅显式使用 `--keep-mp4-only` 才在录后验证清理，规则见下。
- 每次封装保留源 TS；MP4 做 ffprobe、严格音视频短解码（较长段检查头、尾）和 SHA-256。恢复可产生历史尝试，统计不会把同源段的多次成功重复累加。
- `manifest.json` 包含画质、分段、MP4、SHA-256、文件到达间隙/重叠估算和完整性说明。文件 birth/mtime 不能证明精确直播缺失或去重内容覆盖，未知值保持未知。
- 目录按「主播 / 任务启动日期时间＋标题」分层；支持中文、日文，过滤路径字符并限制长度，重名追加序号。完整直播 ID 保留在清单中。目录时间是任务启动时间，实际录制时间以清单和 `录制信息.txt` 为准。
- 录制中保留内部 `part_*.mp4` 名称；收尾后按主播、任务时间、序号和各段实测画质改名，并将失败 MP4 移到 `failed/`。分段序号对应封装尝试，失败或重试可能使序号不连续。

### 音视频时间轴检查

录制中分别追踪 TS 音频与视频的时间戳。单轨超过 6 秒没有进展时提示检查，超过 20 秒进入有界重连。封装保留源时间戳，逐包检查源与成品的音画时间轴。相邻时间戳跳变超过 0.75 秒、音画首尾相差超过 0.5 秒、封装前后相对时间偏移超过 0.1 秒或包数不符，都按异常处理。时间戳检查不判断画面是否固定、声音是否静音，也无法恢复上游缺失的数据。

异常片段保留 TS 和诊断用 MP4（如已生成，在 failed 目录），不计入合格成品。自动清理前再次检查两条轨道与完整解码结果。输入文件没有变化且诊断 MP4 仍在时，恢复流程不重复封装已发现时间轴异常的片段。

### 可选：录完只保留合格 MP4

```bash
./bin/ttlive start 'https://www.tiktok.com/@user/live' --keep-mp4-only
./bin/ttlive watch 'https://www.tiktok.com/@user/live' --at 20:00 --detach --keep-mp4-only
```

- **录制与封装期间始终保留 TS**；全部写入进程和封装线程结束后，才逐段处理。因此减少的是最终占用，不会降低本次录制的峰值空间需求。
- 清理要求：源文件快照与封装时一致；对应 MP4 的大小和 SHA-256 一致；音视频、分辨率与源一致；源与 MP4 容器时长差不超过 0.5 秒；MP4 与已记录时长差不超过 0.1 秒；最后完整解码全片并确认有视频帧、正常结束且没有错误。解码仅用于校验，保存的媒体仍是 stream copy。
- 完整解码单段预算为 `max(30, min(600, 媒体秒数×2+30))` 秒。失败、超时、疑似截断、文件变化、缺失成品、路径不匹配、缺少封装时源快照的旧录像，均保留 TS，并在清单和 `录制信息.txt` 说明原因。
- TS 删除前先持久化验证与删除意图，删除后更新状态；原始分段时间信息继续保留。重复整理、崩溃中断后重试与 `recover` 不重复计数，也不把有意清理当成待恢复分段。
- 长录的完整校验可能超过 `stop` 默认等待时间；此时提示正在整理并返回，不强制杀掉校验进程。用 `status` 查看 `Products` 和 `TS cleanup`。
- `--keep-mp4-only` 是清理合格源分段的选项，不能保证最终目录里完全没有 TS：无法确认安全的分段必须留下。

### 整理旧目录

```bash
./bin/ttlive organize <完整job_id>                         # 预览目录与文件改名
./bin/ttlive organize <完整job_id> --apply                 # 执行整理，保留 TS
./bin/ttlive organize <完整job_id> --apply --keep-mp4-only # 同时验证清理符合条件的 TS
```

一次只处理一个已经结束的任务，不启动监控或录制。迁移同步更新 job/status、两份 manifest、recovery 和 CSV 中的路径；与恢复操作共用互斥锁。变更前的元数据保存在该 job 下的 `products-backup-*.json`，中断的迁移会在下次整理时先回滚。不要直接在 Finder 中改名，否则状态内的绝对路径会失效。历史失败 MP4 只移动到 `failed/`，不自动删除。

任务状态和日志在：

```text
~/Projects/tiktok-live/var/jobs/<job>/
├── job.json          # 请求参数
├── status.json       # 实时状态（原子写入）
├── events.jsonl      # 阶段、重试、429、错误等结构化事件
├── worker.log       # worker 日志
├── ffmpeg_a01.log   # 每次 FFmpeg 尝试的日志
├── adapter_a01.log  # legacy HEVC 适配器日志（如使用）
├── segments/        # 如果任务在解析阶段失败，这里可能为空
├── mp4/
├── manifest.json
├── worker.pid
└── ffmpeg.pid
```

`status` 会显示：

- 实际开始时间（第一段写入时间，不是命令执行时间）；
- 最近写入时间；
- 已录媒体时长（实时从 FFmpeg 媒体进度计算，不把卡住时间计入）、已关闭段数、当前段；
- 实际画质（分辨率/帧率/编码/码率/音轨/适配器）；
- 剩余磁盘空间；
- 异常、重试、429、质量降级/切换记录；
- 输出目录、封装尝试/实际文件/有效成品/失败片段分别计数；有效 MP4 容器时长合计不是连续完整直播或逐画面去重时长。

---

## 4. 画质选择

### 快速开录（App 默认）

按平台档位排序，过滤别名、重复地址、纯音频。先尝试 TikTok 原画或 TwitCasting high，同档优先 H.264。TikTok H.265 走本地 FLV 适配器。首次连接直接写入 TS。画面尺寸、音轨、媒体时间和文件增长、严格短解码均通过后才标为录制中。失败时尝试其他档位，401、403、429 和手动停止会终止尝试。标签未必反映画质高低，快速模式不承诺选中实测最高码率，不在录制中主动升级。

### TikTok 逐档实测（CLI 默认）

在 App 的“新增录制”中勾选“开录前逐档实测画质”即可使用。

1. 从 Streamlink 拿到所有 `h264_<quality>` / `h265_<quality>` 的 HTTP-FLV URL。
2. 先读每个流的前几百 KB，嗅探第一个视频 tag：
   - H.264；
   - Enhanced HEVC（`hvc1`）；
   - legacy HEVC-in-FLV（codec ID `0x0C`，未置 enhanced 位）。
3. 对每个候选实际录 3–5 秒，`ffprobe` 得到宽高、帧率、编码、音轨，计算实测码率，并做短解码检查。
   **默认串行探测**（`TTLIVE_PROBE_WORKERS=1`）：并发拉多个高档位会把带宽打满
   （实测 1080p×2 约 19Mbps），丢包会让 HEVC 解码失败，把最高画质误判成不可用。
   网络充裕时才调大这个值。
4. 排序：

```text
(有音频, 高度, 宽度, 帧率, H.264?, 实测码率)
```

含义：

- 先保证有声音；
- 再按实际分辨率和帧率；
- 同分辨率/帧率下 **H.264 优先**；实测 HEVC 1080p（7.9Mbps）反复报 `non monotonically increasing dts`，
  H.264 1080p（9.2Mbps）连续 60 秒零错误。要的是真能录成 1080p，不是「选了 1080p 就算」；
- 码率只在同编码内作为最后比较，不拿 H.264 和 HEVC 的码率直接比高低。

如果最高档不可用：

- 先录同场可用的兼容档，并在 `status` / `manifest` 里明确写「最高候选失败，已降级」；
- 录制稳定后，延迟约 45 秒再尝试一次最高档（`TTLIVE_UPGRADE_DELAY` 可调）；
- 新流必须通过「画面 + 声音 + 持续写入 + 短解码」验证，才停止旧流；
- 两路会有几秒重叠，`manifest.json` 的 `overlaps` 会记录，不会假装无缝。

### legacy HEVC-in-FLV

TikTok 的部分 HEVC 流使用旧式 FLV 封装（codec ID `0x0C`），**不同布局的原生兼容性不同**。逐档模式先做有短超时的 FFmpeg 直连探测；实际宽高、音轨及解码通过时不添加适配器。某些布局可能报：

```text
extract_extradata: No start code is found
```

也可能以 0 退出却只写出音频 TS，故不能只看退出码。确实不兼容时才用内置的**无损 FLV tag 重写器**：

- 只改视频 tag 首字节和 fourcc；
- sequence header 用 packet type 0，按已验证布局处理有/无 3 字节零 CTS 的变体；
- coded frame 用 packet type 1，保留原来的 3 字节 composition time；
- NALU、音频、时间戳完全不动；
- 通过 `127.0.0.1` 上的临时 HTTP 适配器喂给 FFmpeg；
- 不重新编码，不放大分辨率。

如果适配器也失败，会回退到兼容档并明确告知，不会静默输出无声/无画面的文件。

---

## 5. 分段、封装和完整性

录制命令的核心是：

```bash
ffmpeg -hide_banner -nostdin -loglevel info -rw_timeout 20000000 \
  -i '<resolved-flv-url>' \
  -map 0:v:0 -map 0:a:0 -c copy -max_muxing_queue_size 4096 \
  -f segment -segment_time 300 -segment_format mpegts -reset_timestamps 1 \
  -segment_list segments/a01.csv -segment_list_type csv \
  -segment_list_flags +live -segment_start_number 0 \
  segments/a01_%05d.ts
```

- 显式 `-map 0:v:0 -map 0:a:0`，视频和音频都保留；
- `-c copy`：不重编码；
- `-segment_list_flags +live`：CSV 只写**已关闭**的分段；
- 每次重连使用新的 `aNN` 前缀和独立 CSV，不覆盖上一轮；
- 5 分钟分段因关键帧会有少量时长偏差，这是正常的。

封装：

```bash
ffmpeg -hide_banner -nostdin -loglevel error -y \
  -i segments/a01_00000.ts -map 0:v:0 -map 0:a:0 -c copy \
  -avoid_negative_ts make_zero -tag:v hvc1 \
  -movflags +faststart mp4/part_00001.mp4
```

- HEVC 输出加 `-tag:v hvc1`，Apple 播放器兼容性更好；
- H.264 默认 `avc1`；
- 每个 MP4 检查音视频、时长、编码、SHA-256，执行 `-xerror -err_detect explode` 头部短解码；超过 6 秒的成品再检查尾部。解码必须实际输出视频帧；这是抽检，不是全片完整性保证；
- TS 近期窗口校验先从有效起点建立参考帧，再截取目标时间；不会用输入端快速跳转把健康的 P/B 帧误判为缺少参考帧。MP4 索引尾检继续使用快速跳转，校验超时预算不变；
- 探测、开录、MP4 短解码以及清理前的完整解码，临时 null 输出均保留输入时间基，避免把毫秒时间戳取整成 `1/fps` 后误报 DTS 重复。严格解码、stderr 错误、音视频映射和实际出帧检查仍保留；
- 封装失败保留 TS 并标记错误，不删除。

---

## 6. 停止、崩溃和断流

### 正常停止

```bash
./bin/ttlive stop <job>
```

只停止指定 job：

1. 校验 worker 的 PID 与该 job 的精确命令行，写 `STOP` 和停止请求状态；
2. 立即向该 worker 发 SIGTERM，唤醒解析/探测/重连中的停止事件，不先空等 90 秒；
3. worker 对 ffmpeg 发 SIGINT，让 segment muxer 关闭最后一段并写 CSV；
4. 等 20 秒，必要时只对该 PID 发 SIGTERM / SIGKILL；
5. 封装已关闭分段和可恢复尾段；
6. 列出文件路径、总时长、画质、缺失时段和重叠时段。

不会使用 `pkill ffmpeg` 或按名称广泛杀进程。

### 崩溃恢复

如果 worker 被 kill，但 ffmpeg 还在写：

```bash
./bin/ttlive status <job>
./bin/ttlive recover <job>
```

`recover` 会：

1. 确认 worker 已停；
2. 按 `segments_dir` 精确找到 ffmpeg PID，并校验命令行包含该目录；
3. 对 ffmpeg 发 SIGINT，等它关闭当前段；
4. 只封装没有合格 MP4 的新片段；不重复尝试未变化的失败尾段，源文件变更后才允许新的恢复尝试；
5. 对不在 CSV 里的尾段做容错封装，并标记 `possibly_truncated`；
6. 更新 status 和 manifest，不覆盖已有成品。

### 断流与 429

- EOF、网络错误或媒体卡顿后，先刷新直播地址，核对原 `live_id`，再尝试同场档位，恢复前验证实际写入的音视频。轮完当前可用档或地址过期后再次刷新。TLS 等临时解析错误及暂缺媒体地址都按退避节奏重试。
- App 每个异常周期默认最多 24 轮、600 秒，CLI 默认 5 轮、120 秒。退避间隔最长 30 秒。媒体时间健康前进约 60 秒才重置重连预算。连续 20 秒媒体时间不前进按卡顿处理。
- TLS EOF、NAL 截断、demux/mux 失败分别保留证据，不再把所有退出都归为正常 EOF。异常结束后封装与安全停止仍可能额外耗时。
- 断流刷新时，首次离线后在原重连预算内等约 2 秒复核，连续两次离线才确认下播。直播 ID 改变、401/403 或 429 时直接结束当前任务的自动重试。
- 初始解析、探测、开录和重连媒体任一阶段遇到 429：停止自动尝试（已在途请求可完成，取消后续排队），记录可获取的 `Retry-After`（支持秒或 HTTP-date）；缺失时不给虚构等待值，不绕过限制、不自动再试。
- 如果视频连接先 EOF，随后查询直播信息才遇到 429，`stop_reason` 会是 `eof_then_resolve_429`，状态会明确写：

```text
视频连接先 EOF 结束；随后查询遇到 429，录像不是被 429 切断的。
```

### 磁盘

- 启动前默认要求至少 6 GiB 空闲；
- 录制中低于 2 GiB 会安全停止并保住文件；
- 可用环境变量调整（见下）。
- 高画质会快速占用空间；使用 `status` 的当前磁盘读数，不把旧会话的空间数字当实时值。

### 休眠

worker 会启动：

```bash
caffeinate -dimsu -w <worker_pid>
```

只防止空闲休眠，**不永久修改系统设置**。断网、关机、合盖仍可能中断录制。

---

## 7. 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `TTLIVE_OUTPUT_ROOT` | `~/Movies/TikTok-LIVE` | 输出根目录 |
| `TTLIVE_STATE` | `<project>/var` | 状态/日志根目录 |
| `TTLIVE_SEGMENT_SECONDS` | `0` | 0 为单文件；正数显式启用定时分段 |
| `TTLIVE_MIN_FREE_GIB` | `6.0` | 启动所需空闲空间 |
| `TTLIVE_STOP_FREE_GIB` | `2.0` | 录制中安全停止阈值 |
| `TTLIVE_RETRY_WINDOW` | CLI `120`，App `600` | 同一连续抖动期的连接尝试窗口（秒） |
| `TTLIVE_RETRY_MAX_ATTEMPTS` | CLI `5`，App `24` | 同期最多尝试轮数（上限 24） |
| `TTLIVE_RETRY_STABLE_SECONDS` | `60` | 健康媒体进度多久后重置预算 |
| `TTLIVE_STALL_SECONDS` | `20` | 媒体时间不前进的卡顿阈值 |
| `TTLIVE_PROBE_SECONDS` | `4` | 每档探测秒数 |
| `TTLIVE_MAX_PROBES` | `10` | 最多探测候选数 |
| `TTLIVE_PROBE_WORKERS` | `1` | 探测并发数。串行最稳；并发会抢带宽把高画质误判为不可用 |
| `TTLIVE_UPGRADE_DELAY` | `45` | 降级后尝试升级的延迟（秒） |
| `TTLIVE_COOKIE_FILE` | — | 指定本地 Netscape Cookie 文件 |

`TTLIVE_TEST_MODE=1` 只给测试用，不要在日常录制中设置。

### 登录态（cookie）

CLI 优先使用 `TTLIVE_COOKIE_FILE` 指定的 Netscape 格式文件。未指定时检查项目下的 `secrets/cookies.txt`，没有文件时使用未登录模式。App 支持在 TikTok 官方页面登录，详见 [macOS 说明](macos/README.md)。请将登录文件权限设为 `0600`，不要提交或分享。

---

## 8. 测试

测试使用本地生成的媒体和模拟服务器。未提供损坏样本或历史日志时，对应的两项检查会跳过。


```bash
cd ~/Projects/tiktok-live

# 生成测试样本（H.264/AAC、legacy HEVC/AAC、不同分辨率/码率）
.venv/bin/python tests/gen_media.py

# 跑全部测试
./tests/run_tests.sh
```

测试脚本先执行单元和回归测试，再运行以下端到端用例。

1. URL 规整和跟踪参数剥离；
2. FLV 重写器（H.264 幂等、legacy HEVC 无损转换、截断输入）；
3. TikTok 风格 legacy sequence header（3 字节零 CTS）；
4. 实际档位探测和排序；
5. H.264 录制、分段、封装、停止；
6. legacy HEVC 适配端到端；
7. 最高档失败时降级并告警；
8. 初始 API 429；
9. EOF 后查询 429（区分 EOF 与 429）；
10. 直播 ID 改变时停止；
11. 重试成功（同一 live ID）；
12. 崩溃恢复；
13. 重复任务拒绝；
14. 低磁盘安全停止；
15. 降级后质量升级（新流验证后才停旧流）；
16. 只停止指定任务，不影响另一个任务。


---

## 9. 使用限制

- **没有在 FFmpeg 7.1.5 上实测**；本项目实测 8.1.2。
- **长时间连续多段录制未验证**：已验证第一段 300 秒；尚未验证数小时连续录制、跨段断流和磁盘耗尽。
- legacy HEVC 适配器已覆盖「无零 CTS」和「3 字节零 CTS」两种 sequence header；如果 TikTok 使用另一种旧封装布局，适配器可能失败，此时会回退并明确告警。
- `caffeinate` 不能防合盖休眠；断网、关机、系统更新仍会中断。
- `start` 只录当前场次。需要等待开播时使用 `watch`，连续监控需显式设置 `--repeat`。
- 录制从实际开录时刻开始，**不是整场完整录像**；`manifest.json` 和 `stop` 输出都会注明开始时间与缺失时段。
- 真实 429 限流尚未遇到；自动化测试用 mock 覆盖了 429 和 Retry-After。

---

## 10. 代码结构

```text
ttlive/
├── products.py   # 易读目录、录后整理、迁移回滚、显式 TS 清理
├── cli.py        # setup/start/status/stop/recover/logs
├── config.py     # 路径、阈值、环境变量
├── deps.py       # 环境和 FFmpeg 能力检查
├── urls.py       # TikTok URL 规整
├── resolve.py    # Streamlink 解析 + mock resolver
├── flvfix.py     # legacy HEVC-in-FLV 无损重写 + loopback 适配器
├── probe.py      # 档位嗅探、探测、排序
├── record.py     # FFmpeg 分段器、CSV、MP4 封装、校验
├── worker.py     # 后台任务编排、重试、升级、恢复、manifest
├── state.py      # job/status/events 持久化
└── util.py       # 时间、磁盘、PID、脱敏、哈希
```

依赖：

```text
streamlink==8.6.2
requests>=2.31,<3
```

---

## 11. 隐私和日志

- 修复后的 FFmpeg stdout/stderr 在写盘前逐行脱敏，处理跨块 URL、整行 Cookie/Authorization 和超长行，日志 reader 不阻塞录制；旧日志显示时也再次脱敏。历史原始日志不在本次录像修复中自动删除或改写；不要直接分享旧 `ffmpeg_*.log` 原文。
- URL 统一脱敏为 `scheme://host/<redacted>`；
- 不把媒体地址、Cookie 或令牌写进 status/manifest；
- 只记录请求次数、错误类别、HTTP 状态、Retry-After 和时间；
- 所有录制文件只写本地磁盘。
