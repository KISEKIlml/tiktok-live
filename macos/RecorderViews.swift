import AppKit
import SwiftUI

private func adaptive(_ light: UInt32, _ dark: UInt32) -> Color {
    Color(nsColor: NSColor(name: nil) { appearance in
        let rgb = appearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua ? dark : light
        return NSColor(srgbRed: CGFloat(rgb >> 16) / 255, green: CGFloat((rgb >> 8) & 255) / 255,
                       blue: CGFloat(rgb & 255) / 255, alpha: 1)
    })
}

private let navy = adaptive(0x344D84, 0xA6BFFF)
private let ink = adaptive(0x20283C, 0xEEF2FF)
private let quiet = adaptive(0x546079, 0xBCC6DC)
private let paper = adaptive(0xF2F5FB, 0x202635)
private let film = adaptive(0xFFFFFF, 0x303A4D)
private let green = adaptive(0x13724F, 0x83E1B5)
private let amber = adaptive(0x89510B, 0xFFCA81)

private struct WindowWash: View {
    @Environment(\.accessibilityReduceTransparency) private var solid
    var body: some View {
        ZStack {
            LinearGradient(colors: [adaptive(0xABCDDF, 0x243F54), adaptive(0xC7C4E9, 0x443C55),
                                    adaptive(0xC0DCD5, 0x294A49)],
                           startPoint: .topLeading, endPoint: .bottomTrailing)
            if !solid {
                GeometryReader { geo in
                    Ellipse().stroke(.white.opacity(0.36), lineWidth: 16)
                        .frame(width: geo.size.width * 1.22, height: geo.size.height * 0.72)
                        .rotationEffect(.degrees(12)).blur(radius: 7)
                        .offset(x: geo.size.width * 0.20, y: -geo.size.height * 0.65)
                }
            }
        }.ignoresSafeArea().allowsHitTesting(false).accessibilityHidden(true)
    }
}

private func clockText(_ iso: String, date: Bool = false) -> String {
    guard !iso.isEmpty, let instant = try? Date(iso, strategy: .iso8601) else { return iso }
    if date {
        return instant.formatted(.dateTime.month(.defaultDigits).day().hour(.twoDigits(amPM: .omitted)).minute())
    }
    return instant.formatted(.dateTime.hour(.twoDigits(amPM: .omitted)).minute().second())
}

private struct TaskStatus {
    let text, symbol: String
    let color: Color
    init(_ text: String, _ symbol: String, _ color: Color) {
        self.text = text; self.symbol = symbol; self.color = color
    }
}

private extension Job {
    var inProgress: Bool { active || canStop }
    var shortQuality: String {
        let size = resolution.lowercased().replacingOccurrences(of: "×", with: "x")
            .split(separator: "x").compactMap { Int($0) }
        guard size.count == 2, let edge = size.min(), edge > 0 else { return "待测" }
        return "\(edge)p" + (fps > 0 ? " · \(Int(fps.rounded())) fps" : "")
    }
    var label: TaskStatus {
        if active {
            if processing == "running" || ["stopping", "finalizing", "stopped", "completed", "recovered"].contains(phase) {
                return TaskStatus("正在收尾", "hourglass", navy)
            }
            if phase == "recording" {
                if health == "track_warning" { return TaskStatus("检查音视频", "waveform", amber) }
                return health == "ok" ? TaskStatus("录制中", "circle.fill", green) : TaskStatus("检查写入", "waveform", amber)
            }
            return TaskStatus(phaseName(phase), "waveform", phase == "reconnecting" ? amber : navy)
        }
        if canStop { return TaskStatus("中断待收尾", "exclamationmark.triangle", amber) }
        if !problem.isEmpty { return TaskStatus(problem, "exclamationmark.triangle", amber) }
        if expected > passed { return TaskStatus("\(expected - passed) 段待修复", "exclamationmark.triangle", amber) }
        if productState == "failed" || processing == "failed" { return TaskStatus("收尾待检查", "exclamationmark.triangle", amber) }
        if productState == "incompatible" { return TaskStatus("已保留分片", "square.stack", amber) }
        if mp4Count > 0 { return TaskStatus(fullDecode ? "MP4 已校验" : "MP4 已保存", "checkmark.circle", quiet) }
        return TaskStatus(phaseName(phase), phase == "failed" ? "exclamationmark.circle" : "circle", quiet)
    }
    var detailQuality: String {
        quality + (bitrate > 0 ? String(format: " · %.2f Mbps", bitrate / 1000) : "")
    }
}

private struct StatusLabel: View {
    let value: TaskStatus
    var body: some View {
        HStack(spacing: 5) {
            Image(systemName: value.symbol).font(.system(size: value.symbol == "circle.fill" ? 7 : 12, weight: .medium))
            Text(value.text)
        }.font(.callout.weight(.medium)).foregroundStyle(value.color).fixedSize()
    }
}

private struct SectionTitle: View {
    let name: String
    let count: Int
    var body: some View {
        HStack(spacing: 8) {
            Text(name).font(.headline).foregroundStyle(ink)
            Text(String(count)).font(.caption.monospacedDigit()).foregroundStyle(quiet)
        }.accessibilityElement(children: .combine)
    }
}

private struct WriteBar: View {
    let spans: [WritingSpan]
    var body: some View {
        Canvas { context, size in
            let total = spans.reduce(0) { $0 + $1.seconds }
            context.fill(Path(roundedRect: CGRect(origin: .zero, size: size), cornerRadius: 3),
                         with: .color(quiet.opacity(0.16)))
            guard total > 0 else { return }
            var elapsed = 0.0
            for span in spans {
                let x = size.width * elapsed / total
                elapsed += span.seconds
                let width = size.width * elapsed / total - x
                let rect = CGRect(x: x, y: 0, width: max(0, width - min(1, width * 0.1)), height: size.height)
                context.fill(Path(roundedRect: rect, cornerRadius: min(2, rect.width / 2)),
                             with: .color(span.writing ? green : amber))
            }
        }.frame(height: 5).accessibilityHidden(true)
    }
}

private struct Stat: View {
    let title, value: String
    var primary = false
    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            Text(title).font(.caption).foregroundStyle(quiet)
            Text(value).font(.system(size: primary ? 24 : 19, weight: .semibold))
                .monospacedDigit().foregroundStyle(ink).lineLimit(1).minimumScaleFactor(0.75)
        }.frame(maxWidth: .infinity, alignment: .leading).accessibilityElement(children: .combine)
    }
}

private struct ActiveRecording: View {
    @EnvironmentObject private var model: RecorderModel
    @State private var confirmingStop = false
    let job: Job
    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Text("@\(job.author)").font(.headline).textSelection(.enabled)
                Text(job.channel.contains("twitcasting.tv/") ? "TwitCasting" : "TikTok").font(.caption).foregroundStyle(quiet)
                if job.external { Label("外部任务", systemImage: "lock").font(.caption).foregroundStyle(quiet) }
                Spacer()
                StatusLabel(value: job.label)
                if job.canStop {
                    Button(model.busyJobs.contains(job.id) ? "收尾中…" : "停止…") { confirmingStop = true }
                        .buttonStyle(.glass).controlSize(.small).disabled(model.busyJobs.contains(job.id))
                }
            }
            Text([job.title, job.startedAt.isEmpty ? "" : clockText(job.startedAt) + " 开始"]
                .filter { !$0.isEmpty }.joined(separator: " · ")).font(.callout).foregroundStyle(quiet)
            HStack(spacing: 12) {
                Stat(title: "已录时长", value: duration(job.seconds), primary: true)
                Stat(title: "当前画质", value: job.shortQuality).help(job.detailQuality)
                Stat(title: "已写入 TS", value: ByteCountFormatter.string(fromByteCount: job.sourceBytes, countStyle: .file))
            }.padding(.vertical, 5)
            WriteBar(spans: job.timeline)
            HStack {
                Text(job.timeline.isEmpty ? "等候写入记录" : "写入记录 · 已重连 \(job.reconnects) 次")
                Spacer()
                if !job.lastWriteAt.isEmpty { Text("最近写入 \(clockText(job.lastWriteAt))").monospacedDigit() }
            }.font(.caption).foregroundStyle(quiet)
            if !job.message.isEmpty { Text(job.message).font(.caption).foregroundStyle(amber).textSelection(.enabled) }
            if confirmingStop && job.canStop {
                Divider()
                HStack {
                    Text("停止后将封装 MP4。").font(.callout)
                    Spacer()
                    Button("继续录制") { confirmingStop = false }
                    Button("停止并收尾", role: .destructive) { confirmingStop = false; model.stop(job) }
                }.buttonStyle(.glass).controlSize(.small)
            }
            if !job.output.isEmpty {
                Button { model.openFolder(job.output) } label: { Label("打开产物", systemImage: "folder") }
                    .buttonStyle(.link).font(.caption).tint(navy)
            }
        }.padding(16).foregroundStyle(ink)
            .background(film.opacity(0.86), in: RoundedRectangle(cornerRadius: 13))
            .overlay(RoundedRectangle(cornerRadius: 13).strokeBorder(quiet.opacity(0.15), lineWidth: 0.75))
    }
}

private struct FoldRow<Detail: View>: View {
    let author, subtitle: String
    let status: TaskStatus
    @ViewBuilder let detail: () -> Detail
    @State private var expanded = false
    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            Divider()
            Button {
                expanded.toggle()
            } label: {
                HStack(spacing: 10) {
                    VStack(alignment: .leading, spacing: 4) {
                        Text("@\(author)").font(.headline).foregroundStyle(ink)
                        Text(subtitle).font(.caption).foregroundStyle(quiet).lineLimit(2)
                    }
                    Spacer(minLength: 10)
                    StatusLabel(value: status)
                    Image(systemName: expanded ? "chevron.down" : "chevron.right")
                        .font(.caption.weight(.semibold)).foregroundStyle(quiet).frame(width: 12)
                }.contentShape(Rectangle()).padding(.vertical, 13)
            }.buttonStyle(.plain).accessibilityValue(expanded ? "已展开" : "已折叠")
            if expanded {
                VStack(alignment: .leading, spacing: 8, content: detail)
                    .font(.callout).foregroundStyle(quiet).padding(.bottom, 14)
            }
        }
    }
}

private struct FinishedRecording: View {
    @EnvironmentObject private var model: RecorderModel
    let job: Job
    var body: some View {
        let subtitle = [clockText(job.createdAt, date: true), job.seconds > 0 ? duration(job.seconds) : "",
                        job.expected > 0 ? "\(job.passed)/\(job.expected) 段通过" : job.title]
            .filter { !$0.isEmpty }.joined(separator: " · ")
        FoldRow(author: job.author, subtitle: (job.channel.contains("twitcasting.tv/") ? "TwitCasting · " : "") + subtitle, status: job.label) {
            if !job.title.isEmpty { Text(job.title).foregroundStyle(ink).textSelection(.enabled) }
            if !job.detailQuality.isEmpty { Text(job.detailQuality).textSelection(.enabled) }
            if job.expected > 0 {
                Text("源片段抽检 \(job.passed)/\(job.expected) 段通过"
                     + (job.fullDecode && job.expected == job.passed ? " · 合成文件已完整解码" : ""))
            }
            ForEach(job.missing.keys.sorted(), id: \.self) { name in
                Text("\(name)　\(job.missing[name] ?? "")").font(.caption).textSelection(.enabled)
            }
            if !job.message.isEmpty { Text(job.message).font(.caption).textSelection(.enabled) }
            Text(job.id).font(.caption.monospaced()).foregroundStyle(.secondary).textSelection(.enabled)
            if !job.output.isEmpty {
                Button { model.openFolder(job.output) } label: { Label("打开产物", systemImage: "folder") }
                    .buttonStyle(.glass).controlSize(.small)
            }
        }
    }
}

private struct WatchRow: View {
    @EnvironmentObject private var model: RecorderModel
    let watch: WatchJob
    var body: some View {
        let labels = ["retrying": "准备重试", "waiting_after_error": "异常结束 · 等下一场", "waiting": "等候开播", "following": "跟随录制", "cancelled": "已取消等候",
                      "completed": "监控结束", "timeout": "等候超时", "failed": "监控失败", "interrupted": "监控中断"]
        let title = labels[watch.state] ?? watch.state
        let platform = watch.channel.contains("twitcasting.tv/") ? "TwitCasting" : "TikTok"
        let mode = watch.repeatMode ? "连续" : "单场"
        let cadence = "\(platform) · \(mode) · 每 \(Int(watch.poll)) 秒检查 · 窗口 \(watch.hours.formatted()) 小时"
        FoldRow(author: watch.author, subtitle: watch.active ? cadence : clockText(watch.createdAt, date: true),
                status: TaskStatus(title, "clock", ["failed", "interrupted", "waiting_after_error"].contains(watch.state) ? amber : (watch.active ? navy : quiet))) {
            Text("监控开始　\(watch.at) · \(cadence)")
            if !watch.message.isEmpty { Text(watch.message).font(.caption).textSelection(.enabled) }
            if watch.active {
                Button(watch.repeatMode ? "结束监控" : (watch.state == "following" ? "结束跟随" : "取消等候")) { model.cancelWatch(watch) }
                    .buttonStyle(.glass).controlSize(.small).disabled(model.busyJobs.contains(watch.id))
            }
        }
    }
}

private enum HistoryItem: Identifiable {
    case recording(Job), watch(WatchJob)
    var id: String {
        switch self { case .recording(let job): "job-" + job.id; case .watch(let watch): "watch-" + watch.id }
    }
    var date: String {
        switch self { case .recording(let job): job.createdAt; case .watch(let watch): watch.createdAt }
    }
}

private struct TaskList: View {
    let state: Snapshot
    var body: some View {
        let active = state.jobs.filter(\.inProgress)
        let waiting = state.watches.filter(\.active)
        let history = (state.jobs.filter { !$0.inProgress }.map(HistoryItem.recording)
                       + state.watches.filter { !$0.active }.map(HistoryItem.watch)).sorted { $0.date > $1.date }
        LazyVStack(alignment: .leading, spacing: 0) {
            SectionTitle(name: "进行中", count: active.count + waiting.count).padding(.bottom, 8)
            if active.isEmpty && waiting.isEmpty {
                Text("当前没有进行中的任务").font(.callout).foregroundStyle(quiet).padding(.vertical, 10)
            }
            ForEach(active) { job in ActiveRecording(job: job).padding(.bottom, 6) }
            ForEach(waiting) { WatchRow(watch: $0) }
            SectionTitle(name: "历史任务", count: history.count).padding(.top, 19).padding(.bottom, 8)
            ForEach(history) { item in
                switch item {
                case .recording(let job): FinishedRecording(job: job)
                case .watch(let watch): WatchRow(watch: watch)
                }
            }
            if history.isEmpty { Text("尚无历史任务").font(.callout).foregroundStyle(quiet).padding(.vertical, 10) }
        }.padding(.horizontal, 20).padding(.vertical, 18)
    }
}

struct ContentView: View {
    @EnvironmentObject var model: RecorderModel
    @Environment(\.accessibilityReduceTransparency) private var solid
    var body: some View {
        VStack(spacing: 8) {
            ScrollView {
                if let current = model.snapshot {
                    TaskList(state: current)
                } else {
                    ProgressView("读取任务…").frame(maxWidth: .infinity).padding(30)
                }
            }.frame(maxWidth: .infinity, maxHeight: .infinity)
                .background(paper.opacity(solid ? 1 : 0.91), in: RoundedRectangle(cornerRadius: 15))
                .overlay(RoundedRectangle(cornerRadius: 15).strokeBorder(.white.opacity(0.36), lineWidth: 0.75))
            if !model.notice.isEmpty && model.dialog == nil {
                HStack(alignment: .firstTextBaseline) {
                    Image(systemName: model.noticeIsError ? "exclamationmark.circle" : "info.circle")
                    Text(model.notice).textSelection(.enabled)
                    Spacer()
                    Button { model.setNotice("") } label: { Image(systemName: "xmark") }
                        .buttonStyle(.plain).accessibilityLabel("关闭消息")
                }.font(.caption).foregroundStyle(model.noticeIsError ? amber : quiet).padding(.horizontal, 6)
            }
            HStack(spacing: 6) {
                Image(systemName: "internaldrive")
                if let state = model.snapshot {
                    Text("可用空间 \(state.freeGiB, specifier: "%.1f") GiB")
                        .monospacedDigit().foregroundStyle(state.freeGiB < 6 ? amber : quiet)
                    Spacer()
                    Button { model.openFolder(state.outputRoot) } label: {
                        Label((state.outputRoot as NSString).abbreviatingWithTildeInPath, systemImage: "folder")
                            .lineLimit(1).truncationMode(.middle)
                    }.buttonStyle(.plain).help("打开录像目录")
                }
            }.font(.caption).foregroundStyle(quiet).padding(.horizontal, 6)
        }.padding(.horizontal, 12).padding(.top, 4).padding(.bottom, 10)
            .frame(minWidth: 560, minHeight: 390)
            .background { WindowWash() }
            .toolbarBackgroundVisibility(.hidden, for: .windowToolbar)
            .toolbar {
                ToolbarItem(placement: .primaryAction) {
                    Button { model.present(.settings) } label: { Label("设置", systemImage: "slider.horizontal.3").labelStyle(.titleAndIcon) }
                        .buttonStyle(.glass).accessibilityIdentifier("settings")
                }
                ToolbarItem(placement: .primaryAction) {
                    Button { model.present(.newRecording) } label: { Label("新增录制", systemImage: "plus").labelStyle(.titleAndIcon) }
                        .buttonStyle(.glassProminent).tint(navy).accessibilityIdentifier("newRecording")
                }
            }
            .sheet(item: $model.dialog) { sheet in
                switch sheet { case .settings: SettingsDialog(); case .newRecording: NewRecordingDialog() }
            }
    }
}

private struct SheetHeading: View {
    let text: String
    var body: some View {
        Text(text).font(.title3.weight(.semibold)).foregroundStyle(ink)
            .frame(maxWidth: .infinity, alignment: .leading).padding(.horizontal, 20).padding(.vertical, 14)
            .background { WindowWash().opacity(0.56) }
            .overlay(alignment: .bottom) { Divider() }
    }
}

private struct NewRecordingDialog: View {
    @EnvironmentObject private var model: RecorderModel
    var body: some View {
        VStack(spacing: 0) {
            SheetHeading(text: "新增录制")
            VStack(alignment: .leading, spacing: 15) {
                VStack(alignment: .leading, spacing: 5) {
                    HStack {
                        Text("TikTok / TwitCasting 直播链接").font(.callout.weight(.semibold))
                        Spacer()
                        if !model.recentChannels.isEmpty {
                            Menu("最近频道") {
                                ForEach(model.recentChannels.prefix(12), id: \.self) { channel in
                                    Button(channel.replacingOccurrences(of: "https://", with: "")) {
                                        model.link = channel
                                    }
                                }
                            }.fixedSize()
                        }
                    }
                    TextField("tiktok.com/@用户名/live 或 twitcasting.tv/频道名", text: $model.link)
                        .textFieldStyle(.roundedBorder).controlSize(.large).accessibilityIdentifier("liveURL")
                        .onSubmit { model.start(watch: model.waitForLive) }
                }
                Picker("录制方式", selection: $model.waitForLive) {
                    Text("立即录制").tag(false)
                    Text("监控开播").tag(true)
                }.pickerStyle(.segmented).labelsHidden().controlSize(.large)
                if model.waitForLive {
                    VStack(alignment: .leading, spacing: 5) {
                        Text("开始监控（留空立即）").font(.callout.weight(.medium))
                        TextField("例如 20:00", text: $model.startAt)
                    }
                    HStack(spacing: 14) {
                        VStack(alignment: .leading) {
                            Text("监控窗口（小时）").font(.callout)
                            TextField("6", text: $model.waitHours)
                        }
                        VStack(alignment: .leading) {
                            Text("检查间隔（秒）").font(.callout)
                            TextField("15", text: $model.pollSeconds)
                        }
                    }
                    Toggle("连续监控 · 本场结束或重连耗尽后等待新场次", isOn: $model.repeatMode).toggleStyle(.checkbox)
                    Text("窗口到期不打断正在录制的场次。手动停止录制会结束监控。")
                        .font(.caption).foregroundStyle(quiet)
                }
                if !model.isTwitCasting {
                    Toggle("开录前逐档实测画质（较慢）", isOn: $model.fullProbe).toggleStyle(.checkbox)
                }
                Text(model.isTwitCasting ? "仅限公开 HLS 视频直播，指定 movie 链接只录该场。" :
                     (model.fullProbe ? "实测后按分辨率、帧率和编码选档。" : "快速开录 · 优先原画，边保存边校验，失败自动换档。"))
                    .font(.caption).foregroundStyle(quiet)
                Toggle("音画时间轴和完整解码均通过后清理对应 TS", isOn: $model.keepMP4Only).toggleStyle(.checkbox)
                if model.noticeIsError || model.working {
                    Text(model.notice).font(.callout).foregroundStyle(model.noticeIsError ? amber : quiet).textSelection(.enabled)
                }
            }.padding(20).textFieldStyle(.roundedBorder).disabled(model.working)
            HStack {
                if model.working { ProgressView().controlSize(.small) }
                Spacer()
                Button("取消") { model.dialog = nil }.keyboardShortcut(.cancelAction).buttonStyle(.glass)
                Button(model.waitForLive ? "开始等候" : "开始录制") { model.start(watch: model.waitForLive) }
                    .buttonStyle(.glassProminent).tint(navy).keyboardShortcut(.defaultAction)
                    .accessibilityIdentifier(model.waitForLive ? "watchRecording" : "startRecording")
            }.disabled(model.working).padding(.horizontal, 20).padding(.bottom, 16)
        }.frame(width: 490).background(paper).interactiveDismissDisabled(model.working)
    }
}

private struct SettingsDialog: View {
    @EnvironmentObject private var model: RecorderModel
    @State private var showPath = false
    var body: some View {
        VStack(spacing: 0) {
            SheetHeading(text: "设置")
            VStack(alignment: .leading, spacing: 13) {
                HStack {
                    VStack(alignment: .leading, spacing: 4) {
                        Text("TikTok 登录").font(.headline)
                        Text(model.cookiePath.isEmpty
                             ? (model.snapshot?.cookieExists == true ? "当前来源 · App 保存的 Cookie" : "尚未保存 Cookie")
                             : "当前来源 · \(URL(fileURLWithPath: model.cookiePath).lastPathComponent)")
                            .font(.caption).foregroundStyle(quiet)
                    }
                    Spacer()
                    Button("获取 Cookie") { model.showLogin = true }.buttonStyle(.glassProminent).tint(navy)
                        .accessibilityIdentifier("getCookie")
                }
                HStack {
                    Button("引用已有文件…") { model.chooseCookie() }
                    Button(showPath ? "收起路径" : "输入文件路径") { showPath.toggle() }
                    if !model.cookiePath.isEmpty {
                        Button("使用 App 文件") { Task { await model.selectCookie(TikTokSessionFile.destination.path, saved: true) } }
                    }
                }.buttonStyle(.glass).controlSize(.small)
                if showPath {
                    HStack {
                        TextField("Netscape Cookie 文件路径", text: $model.cookieInput).textFieldStyle(.roundedBorder)
                            .onSubmit { Task { await model.selectCookie(model.cookieInput) } }
                        Button("引用路径") { Task { await model.selectCookie(model.cookieInput) } }
                    }
                }
                if !model.cookieFeedback.isEmpty {
                    Text(model.cookieFeedback).font(.caption).foregroundStyle(model.cookieFeedbackIsError ? amber : green)
                        .textSelection(.enabled)
                }
                Divider()
                HStack {
                    VStack(alignment: .leading, spacing: 4) {
                        Text("录像保存位置").font(.headline)
                        let output = model.snapshot?.outputRoot ?? "~/Movies/TikTok-LIVE"
                        Button((output as NSString).abbreviatingWithTildeInPath) { model.openFolder(output) }
                            .font(.caption).buttonStyle(.plain).foregroundStyle(quiet).lineLimit(2).help(output)
                    }
                    Spacer()
                    Button("更改目录…") { model.chooseOutput() }.buttonStyle(.glass)
                }
                Divider()
                VStack(alignment: .leading, spacing: 4) {
                    Text("封装方式").font(.headline)
                    Text("连续写入 TS，收尾时无损封装为 MP4。").font(.caption).foregroundStyle(quiet)
                }
                HStack {
                    Button("环境检查") { Task { await model.perform(["check"]) } }
                    Button("打开状态目录") { model.openFolder(model.snapshot?.stateRoot ?? "") }
                    if model.working { ProgressView().controlSize(.small) }
                }.buttonStyle(.glass).controlSize(.small)
            }.padding(20).disabled(model.working)
            HStack {
                Spacer()
                Button("完成") { model.dialog = nil }.keyboardShortcut(.defaultAction).buttonStyle(.glass).disabled(model.working)
            }.padding(.horizontal, 20).padding(.bottom, 16)
        }.frame(width: 490).background(paper).interactiveDismissDisabled(model.working)
            .sheet(isPresented: $model.showEnvironment) {
                VStack(alignment: .leading, spacing: 15) {
                    Text("内置运行环境").font(.title3.bold())
                    ScrollView { Text(model.environmentReport).font(.system(.callout, design: .monospaced))
                        .textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading) }
                    Button("完成") { model.showEnvironment = false }.buttonStyle(.glass).keyboardShortcut(.defaultAction)
                }.padding(20).frame(width: 560, height: 420)
            }
            .sheet(isPresented: $model.showLogin) {
                TikTokLoginDialog(onCancel: { model.showLogin = false }, onSaved: {
                    model.adoptCookie("", message: "TikTok 登录 Cookie 已安全保存，新任务将使用此次登录。")
                    model.showLogin = false
                })
            }
    }
}
