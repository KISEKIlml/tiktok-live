import AppKit
import Darwin
import SwiftUI
import WebKit

enum TikTokSessionFile {
    static func owns(_ host: String) -> Bool {
        let name = host.lowercased()
        return name == "tiktok.com" || name.hasSuffix(".tiktok.com")
    }

    static var destination: URL {
        let home = ProcessInfo.processInfo.environment["TTLIVE_DESKTOP_HOME"].map {
            URL(fileURLWithPath: ($0 as NSString).expandingTildeInPath, isDirectory: true)
        } ?? FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/TikTok LIVE Recorder", isDirectory: true)
        return home.appendingPathComponent("secrets/cookies.txt")
    }

    enum SaveError: Error { case loginNeeded, writeFailed }

    static func save(_ cookies: [HTTPCookie], to url: URL) throws {
        let now = Date()
        let valid = cookies.filter { cookie in
            let host = cookie.domain.hasPrefix(".") ? String(cookie.domain.dropFirst()) : cookie.domain
            return owns(host) && !cookie.name.isEmpty && !cookie.value.isEmpty
                && (cookie.expiresDate.map { $0 > now } ?? true)
                && cookie.path.hasPrefix("/")
                && [cookie.domain, cookie.path, cookie.name, cookie.value].allSatisfy {
                    $0.rangeOfCharacter(from: .controlCharacters) == nil
                }
        }
        // A guest page sets cookies too. Require a site login cookie applicable
        // to the recorder's www.tiktok.com room endpoint before replacing a file.
        let room = URL(string: "https://www.tiktok.com/api-live/user/room/")!
        guard valid.contains(where: { cookie in
            let host = cookie.domain.lowercased()
            let matches = host == room.host || (host.hasPrefix(".") &&
                (room.host == String(host.dropFirst()) || room.host?.hasSuffix(host) == true))
            return matches && room.path.hasPrefix(cookie.path)
                && ["sessionid", "sessionid_ss"].contains(cookie.name)
        }) else { throw SaveError.loginNeeded }

        var contents = "# Netscape HTTP Cookie File\n"
        for cookie in valid {
            let domain = (cookie.isHTTPOnly ? "#HttpOnly_" : "") + cookie.domain
            contents += [domain, cookie.domain.hasPrefix(".") ? "TRUE" : "FALSE", cookie.path,
                         cookie.isSecure ? "TRUE" : "FALSE", String(Int(cookie.expiresDate?.timeIntervalSince1970 ?? 0)),
                         cookie.name, cookie.value].joined(separator: "\t") + "\n"
        }
        let directory = url.deletingLastPathComponent()
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true,
                                                attributes: [.posixPermissions: 0o700])
        var template = directory.appendingPathComponent(".login-XXXXXX").path.utf8CString
        let descriptor = template.withUnsafeMutableBufferPointer { mkstemp($0.baseAddress!) }
        guard descriptor >= 0 else { throw SaveError.writeFailed }
        let temp = template.withUnsafeBufferPointer { String(cString: $0.baseAddress!) }
        defer { unlink(temp) }
        let file = FileHandle(fileDescriptor: descriptor, closeOnDealloc: true)
        try file.write(contentsOf: Data(contents.utf8))
        try file.synchronize()
        try file.close()
        guard rename(temp, url.path) == 0 else { throw SaveError.writeFailed }
    }
}

@MainActor
final class TikTokLogin: NSObject, ObservableObject, WKNavigationDelegate {
    let web: WKWebView
    @Published var message = "请在 TikTok 官方页面登录，然后点击“使用此次登录”。"
    @Published var saving = false
    @Published var pageFailed = false
    private let loginURL = URL(string: "https://www.tiktok.com/login")!

    override init() {
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .default()
        web = WKWebView(frame: .zero, configuration: config)
        super.init()
        web.navigationDelegate = self
        loadPage()
    }

    func loadPage() {
        pageFailed = false
        message = "请在 TikTok 官方页面登录，然后点击“使用此次登录”。"
        web.load(URLRequest(url: loginURL))
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        if action.targetFrame?.isMainFrame == false { decisionHandler(.allow); return }
        guard let url = action.request.url, url.scheme == "https", TikTokSessionFile.owns(url.host ?? "") else {
            decisionHandler(.cancel)
            message = "请使用 TikTok 页面内的扫码、手机或邮箱登录方式。"
            return
        }
        if action.targetFrame == nil {
            decisionHandler(.cancel)
            webView.load(action.request)
        } else { decisionHandler(.allow) }
    }

    private func pageError(_ error: Error) {
        let issue = error as NSError
        guard !(issue.domain == NSURLErrorDomain && issue.code == NSURLErrorCancelled) else { return }
        pageFailed = true
        message = "TikTok 登录页加载失败。可以重试，或返回设置引用已有 Cookie 文件。"
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        pageError(error)
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        pageError(error)
    }

    func save() async -> Bool {
        guard !saving else { return false }
        saving = true
        defer { saving = false }
        let cookies = await web.configuration.websiteDataStore.httpCookieStore.allCookies()
        do {
            try TikTokSessionFile.save(cookies, to: TikTokSessionFile.destination)
            return true
        } catch TikTokSessionFile.SaveError.loginNeeded {
            message = "尚未检测到 TikTok 登录。请完成登录后再保存。"
        } catch {
            message = "无法保存登录文件。请检查 App 状态目录的可用空间和写入权限。"
        }
        return false
    }
}

private struct LoginPage: NSViewRepresentable {
    let web: WKWebView
    func makeNSView(context: Context) -> WKWebView { web }
    func updateNSView(_ view: WKWebView, context: Context) {}
}

struct TikTokLoginDialog: View {
    @StateObject private var login = TikTokLogin()
    let onCancel: () -> Void
    let onSaved: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("获取 TikTok Cookie").font(.title2.bold())
            Label("www.tiktok.com", systemImage: "lock").font(.callout).foregroundStyle(.secondary)
            LoginPage(web: login.web)
                .frame(minHeight: 270, idealHeight: 415, maxHeight: 460)
                .accessibilityIdentifier("tiktokLoginPage")
            Text(login.message).font(.callout).textSelection(.enabled)
            HStack {
                Button("取消", action: onCancel).keyboardShortcut(.cancelAction)
                if login.pageFailed { Button("重新加载") { login.loadPage() } }
                Spacer()
                Button("使用此次登录") {
                    Task { if await login.save() { onSaved() } }
                }.buttonStyle(.borderedProminent).accessibilityIdentifier("saveLogin")
            }.disabled(login.saving)
        }.padding(20).frame(width: 640).interactiveDismissDisabled(login.saving)
    }
}
