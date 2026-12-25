import AppKit
import SwiftUI

struct Job: Decodable, Identifiable {
    let id, author, title, phase, channel: String
    let external, owned, active, canStop: Bool
    let seconds: Double
    let bytes: Int64
    let quality: String
    let bitrate: Double
    let health, startedAt, lastWriteAt, output, message, problem: String
    let mp4Count: Int
    let createdAt: String
    let resolution, productState, processing: String
    let fps: Double
    let sourceBytes: Int64
    let reconnects, passed, expected: Int
    let fullDecode: Bool
    let missing: [String: String]
    let timeline: [WritingSpan]
}

struct WritingSpan: Decodable {
    let writing: Bool
    let seconds: Double
}

struct WatchJob: Decodable, Identifiable {
    let id, author, at, state, createdAt, message, channel: String
    let repeatMode: Bool
    let hours: Double
    let poll: Double
    let active: Bool
}

struct Snapshot: Decodable {
    let ok: Bool
    let jobs: [Job]
    let watches: [WatchJob]
    let freeGiB: Double
    let outputRoot, stateRoot, cookiePath: String
    let cookieExists: Bool
    let version: String
}

struct Reply: Decodable {
    let ok: Bool
    let message: String?
    let path: String?
}

struct EngineResult: Sendable {
    let data: Data
    let code: Int32
}

enum Engine {
    static func run(_ arguments: [String], cookie: String, output: String) async throws -> EngineResult {
        try await Task.detached(priority: .utility) {
            let process = Process()
            guard let resources = Bundle.main.resourceURL else { throw CocoaError(.fileNoSuchFile) }
            process.executableURL = resources.appendingPathComponent("Backend/ttlive-engine")
            process.arguments = ["desktop"] + arguments
            var env = ProcessInfo.processInfo.environment
            // Normal UI launches cannot inherit CLI mock/test settings or a different state tree.
            for key in env.keys.filter({ $0.hasPrefix("TTLIVE_") && $0 != "TTLIVE_DESKTOP_HOME" }) {
                env.removeValue(forKey: key)
            }
            if !cookie.isEmpty { env["TTLIVE_COOKIE_FILE"] = cookie }
            if !output.isEmpty { env["TTLIVE_OUTPUT_ROOT"] = output }
            env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
            env["PYTHONUNBUFFERED"] = "1"
            process.environment = env
            process.currentDirectoryURL = FileManager.default.homeDirectoryForCurrentUser
            let pipe = Pipe()
            process.standardOutput = pipe
            // stdout is the engine's JSON protocol. Native/loader diagnostics
            // on stderr must not invalidate a valid response or reveal secrets.
            process.standardError = FileHandle.nullDevice
            process.standardInput = FileHandle.nullDevice
            try process.run()
            let data = pipe.fileHandleForReading.readDataToEndOfFile()
            process.waitUntilExit()
            return EngineResult(data: data, code: process.terminationStatus)
        }.value
    }
}

enum RecorderDialog: String, Identifiable {
    case settings
    case newRecording
    var id: String { rawValue }
}

@MainActor
final class RecorderModel: ObservableObject {
    @Published var dialog: RecorderDialog?
    @Published var link = ""
    @Published var startAt = ""
    @Published var waitHours = "6"
    @Published var pollSeconds = "15"
    @Published var fullProbe = false
    @Published var repeatMode = false
    @Published var keepMP4Only = false
    @Published var waitForLive = false
    @Published var cookiePath: String
    @Published var cookieInput: String
    @Published var outputRoot: String
    @Published var snapshot: Snapshot?
    @Published var working = false
    @Published var busyJobs: Set<String> = []
    @Published var notice = ""
    @Published var noticeIsError = false
    @Published var environmentReport = ""
    @Published var showEnvironment = false
    @Published var showLogin = false
    @Published var cookieFeedback = ""
    @Published var cookieFeedbackIsError = false
    private var refreshing = false
    private var timer: Timer?

    init() {
        let savedCookiePath = UserDefaults.standard.string(forKey: "cookiePath") ?? ""
        cookiePath = savedCookiePath
        cookieInput = savedCookiePath
        outputRoot = UserDefaults.standard.string(forKey: "outputRoot") ?? ""
        timer = Timer.scheduledTimer(withTimeInterval: 3, repeats: true) { [weak self] _ in
            Task { @MainActor in await self?.refresh() }
        }
        Task { await refresh() }
    }

    var isTwitCasting: Bool { link.localizedCaseInsensitiveContains("twitcasting.tv/") }

    var recentChannels: [String] {
        guard let snapshot else { return [] }
        let recordings = snapshot.jobs.filter { $0.owned && !$0.external }.map { ($0.createdAt, $0.channel) }
        let watches = snapshot.watches.map { ($0.createdAt, $0.channel) }
        var seen = Set<String>()
        return (recordings + watches).sorted { $0.0 > $1.0 }.map { $0.1 }
            .filter { !$0.isEmpty && seen.insert($0.lowercased()).inserted }
    }

    var activeCount: Int {
        (snapshot?.jobs.filter { $0.owned && $0.active }.count ?? 0)
        + (snapshot?.watches.filter(\.active).count ?? 0)
    }

    func refresh() async {
        guard !refreshing else { return }
        refreshing = true
        defer { refreshing = false }
        do {
            let requestedCookie = cookiePath
            let result = try await Engine.run(["snapshot"], cookie: requestedCookie, output: outputRoot)
            guard requestedCookie == cookiePath else { return }
            if result.code == 0, let value = try? JSONDecoder().decode(Snapshot.self, from: result.data) {
                snapshot = value
            } else if let reply = try? JSONDecoder().decode(Reply.self, from: result.data) {
                setNotice(reply.message ?? "状态读取失败", error: true)
            } else {
                setNotice("录制引擎未返回有效状态，请运行环境检查。", error: true)
            }
        } catch {
            setNotice("无法启动内置录制引擎：\(error.localizedDescription)", error: true)
        }
    }

    func setNotice(_ text: String, error: Bool = false) {
        notice = text
        noticeIsError = error
    }

    func present(_ sheet: RecorderDialog) {
        guard !working, dialog == nil else { return }
        setNotice("")
        dialog = sheet
    }

    func perform(_ arguments: [String], busyID: String? = nil) async {
        if let busyID { busyJobs.insert(busyID) } else { working = true }
        defer {
            if let busyID { busyJobs.remove(busyID) } else { working = false }
        }
        do {
            let result = try await Engine.run(arguments, cookie: cookiePath, output: outputRoot)
            let reply = try JSONDecoder().decode(Reply.self, from: result.data)
            if arguments.first == "check" {
                environmentReport = reply.message ?? "环境检查结束"
                showEnvironment = true
                setNotice(reply.ok ? "内置运行环境检查通过。" : "运行环境检查未通过，请查看检查报告。", error: !reply.ok)
            } else if reply.ok && arguments.first == "start" {
                setNotice("任务已创建，画面、声音和持续写入通过验证后会显示「录制中」。")
                Task {
                    for _ in 0..<8 {
                        try? await Task.sleep(for: .milliseconds(600))
                        await refresh()
                        if snapshot?.jobs.contains(where: { $0.active && ["starting", "resolving", "probing", "connecting", "verifying"].contains($0.phase) }) == false { break }
                    }
                }
            } else if reply.ok && arguments.first == "stop" {
                setNotice("已处理此任务的停止请求，请查看任务阶段与 MP4 产物；较长录像的收尾可能继续。")
            } else {
                setNotice(String((reply.message ?? (reply.ok ? "操作完成" : "操作失败")).prefix(1200)), error: !reply.ok)
            }
            if reply.ok && (arguments.first == "start" || arguments.first == "watch") {
                dialog = nil
            }
        } catch {
            setNotice("操作未完成：\(error.localizedDescription)", error: true)
        }
        await refresh()
    }

    func start(watch: Bool) {
        guard !working else { return }
        let url = link.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !url.isEmpty else { setNotice("请先输入 TikTok 或 TwitCasting 直播链接。", error: true); return }
        var args = [watch ? "watch" : "start", url]
        if keepMP4Only { args.append("--keep-mp4-only") }
        if fullProbe && !isTwitCasting { args.append("--full-probe") }
        if watch && repeatMode { args.append("--repeat") }
        if watch {
            guard let hours = Double(waitHours), (0.05...72).contains(hours),
                  let poll = Double(pollSeconds), (15...3600).contains(poll) else {
                setNotice("请填写有效等待时长（0.05–72 小时）和检查间隔（15–3600 秒）。", error: true)
                return
            }
            args += ["--hours", waitHours, "--poll", pollSeconds]
            if !startAt.trimmingCharacters(in: .whitespaces).isEmpty { args += ["--at", startAt] }
        }
        setNotice(watch ? "正在创建开播监控…" : "正在启动录制…")
        working = true
        Task { await perform(args) }
    }

    func stop(_ job: Job) {
        guard job.owned && !job.external && job.canStop else { return }
        Task { await perform(["stop", job.id], busyID: job.id) }
    }

    func cancelWatch(_ watch: WatchJob) {
        Task { await perform(["cancel-watch", watch.id], busyID: watch.id) }
    }

    func openFolder(_ path: String) {
        guard !path.isEmpty else { return }
        let url = URL(fileURLWithPath: path)
        do {
            try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
            NSWorkspace.shared.open(url)
        } catch { setNotice(error.localizedDescription, error: true) }
    }

    func selectCookie(_ rawPath: String, saved: Bool = false) async {
        guard !working else { return }
        let path = (rawPath.trimmingCharacters(in: .whitespacesAndNewlines) as NSString).expandingTildeInPath
        working = true
        defer { working = false }
        do {
            guard path.hasPrefix("/") else { throw CocoaError(.fileReadNoSuchFile) }
            let result = try await Engine.run(["check-cookie-file"], cookie: path, output: outputRoot)
            let reply = try JSONDecoder().decode(Reply.self, from: result.data)
            if result.code == 0 && reply.ok {
                adoptCookie(saved ? "" : path, message: (saved ? "已使用 App 保存的 Cookie。" : "已引用所选文件。")
                            + (reply.message ?? ""))
            } else {
                cookieFeedback = reply.message ?? "文件校验失败。"
                cookieFeedbackIsError = true
            }
        } catch {
            cookieFeedback = "无法验证文件。请检查路径和读取权限。"
            cookieFeedbackIsError = true
        }
    }

    func adoptCookie(_ path: String, message: String) {
        cookiePath = path
        cookieInput = path
        if path.isEmpty { UserDefaults.standard.removeObject(forKey: "cookiePath") }
        else { UserDefaults.standard.set(path, forKey: "cookiePath") }
        cookieFeedback = message
        cookieFeedbackIsError = false
        setNotice(message)
        Task { await refresh() }
    }

    func chooseCookie() {
        let panel = NSOpenPanel()
        panel.title = "选择 Netscape Cookie 文件"
        panel.canChooseDirectories = false
        panel.allowsMultipleSelection = false
        panel.begin { [weak self] response in
            if response == .OK, let path = panel.url?.path {
                Task { @MainActor in await self?.selectCookie(path) }
            }
        }
    }

    func chooseOutput() {
        let panel = NSOpenPanel()
        panel.title = "选择录像保存目录（对新任务生效）"
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        panel.canCreateDirectories = true
        panel.prompt = "保存到这里"
        panel.begin { [weak self] response in
            if response == .OK, let url = panel.url {
                Task { @MainActor in
                    guard let self else { return }
                    self.outputRoot = url.path
                    UserDefaults.standard.set(url.path, forKey: "outputRoot")
                    await self.refresh()
                }
            }
        }
    }
}

func duration(_ seconds: Double) -> String {
    let value = max(0, Int(seconds))
    return String(format: "%02d:%02d:%02d", value / 3600, (value % 3600) / 60, value % 60)
}

func phaseName(_ phase: String) -> String {
    ["starting": "准备中", "resolving": "解析直播", "probing": "实测画质", "connecting": "连接媒体", "verifying": "已写入 · 校验中", "recording": "正在录制",
     "reconnecting": "重连中", "switching": "切换画质", "stopping": "正在停止", "finalizing": "生成 MP4",
     "completed": "已完成", "stopped": "已停止", "failed": "失败", "rate_limited": "请求受限",
     "offline": "未开播", "crashed": "进程退出", "recovered": "已恢复"][phase] ?? phase
}

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate {
    weak var model: RecorderModel?
    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.activate(ignoringOtherApps: true)
    }
    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard let model, model.activeCount > 0 else { return .terminateNow }
        let alert = NSAlert()
        alert.messageText = "退出 App，保留正在运行的任务？"
        alert.informativeText = "已启动的录制与开播监控会继续，重新打开 App 可查看或停止本 App 的任务。请勿在任务运行时移动或删除 App；如果从 DMG 启动，请先将 App 拷到“应用程序”。"
        alert.addButton(withTitle: "退出，任务继续")
        alert.addButton(withTitle: "返回 App")
        return alert.runModal() == .alertFirstButtonReturn ? .terminateNow : .terminateCancel
    }
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }
}

@main
struct RecorderApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) var delegate
    @StateObject private var model = RecorderModel()
    var body: some Scene {
        WindowGroup("录制任务") {
            ContentView().environmentObject(model).onAppear { delegate.model = model }
        }
        .windowToolbarStyle(.unifiedCompact)
        .defaultSize(width: 900, height: 650)
        .windowResizability(.contentMinSize)
        .commands {
            CommandGroup(replacing: .newItem) {
                Button("新增录制…") { model.present(.newRecording) }.keyboardShortcut("n")
            }
            CommandGroup(replacing: .appSettings) {
                Button("设置…") { model.present(.settings) }.keyboardShortcut(",")
            }
        }
    }
}
