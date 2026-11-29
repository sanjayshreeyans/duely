// Duely's menu bar app (macOS). The app bundle's main program.
//
// It starts Duely's local server through Resources/launch.sh (the same start-up script the
// app always used), keeps it running after the dashboard tab closes, and shows:
//   * a small Duely glyph in the menu bar; the number inside it = work due within 24 hours
//   * a menu that answers most questions at a glance: what's due in the next 3 days, your
//     latest grades and announcements, then Open Duely / Check Now / settings / Quit
//   * a notification for each alert the server queues (new grades, due soon, announcements)
// The server does the hourly Blackboard check (DUELY_MENUBAR=1). This app only talks to
// http://127.0.0.1:8787, which never leaves this computer.
//
// Notifications: macOS shows its permission prompt only when the student asks (the
// onboarding's "Turn on alerts" or the menu), never at launch, where it gets dismissed.
//
// Build: tools/packaging/build_macos_app.sh (compiled with swiftc, no Xcode project).
import AppKit
import SwiftUI
import UserNotifications

let port = 8787
let base = "http://127.0.0.1:\(port)"
let loginAgentLabel = "io.github.sanjayshreeyans.duely"
let itemName = "Duely"     // status item autosave name (macOS remembers where it sits)

// <home>/logs/menubar.log: notification permission and delivery problems (no grades, no cookies).
func log(_ line: String) {
    let home = ProcessInfo.processInfo.environment["GRADEBOOK_HOME"].map { URL(fileURLWithPath: $0) }
        ?? FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Application Support/Duely")
    let f = home.appendingPathComponent("logs/menubar.log")
    try? FileManager.default.createDirectory(at: f.deletingLastPathComponent(), withIntermediateDirectories: true)
    guard let data = "\(ISO8601DateFormatter().string(from: Date())) \(line)\n".data(using: .utf8) else { return }
    if let h = try? FileHandle(forWritingTo: f) { h.seekToEndOfFile(); h.write(data); try? h.close() }
    else { try? data.write(to: f) }
}

// The menu bar icon: Duely's own app icon (in colour), nothing else. Only when Duely needs
// you (signed out) does a small red "!" appear beside it; what's due is in the menu. Drawn on demand, so the
// badge follows the menu bar's light or dark look.
let appIcon: NSImage? = {
    guard let url = Bundle.main.url(forResource: "MenuIcon", withExtension: "png") ?? Bundle.main.url(forResource: "AppIcon", withExtension: "icns")
    else { return nil }
    return NSImage(contentsOf: url)
}()

func glyph(count: Int, warning: Bool) -> NSImage {
    let mark: String? = warning ? "!" : nil
    let iconSide: CGFloat = 17
    let width: CGFloat = mark == nil ? iconSide : iconSide + (mark!.count > 1 ? 15 : 12)
    let img = NSImage(size: NSSize(width: width, height: 18), flipped: false) { _ in
        appIcon?.draw(in: NSRect(x: 0, y: 0.5, width: iconSide, height: iconSide),
                      from: .zero, operation: .sourceOver, fraction: 1)
        if let mark = mark {
            let disc = NSRect(x: iconSide + 2, y: 3.5, width: width - iconSide - 2.5, height: 11)
            (warning ? NSColor.systemRed : NSColor.labelColor).setFill()
            NSBezierPath(roundedRect: disc, xRadius: 5.5, yRadius: 5.5).fill()
            let attrs: [NSAttributedString.Key: Any] = [.font: NSFont.systemFont(ofSize: 8.5, weight: .heavy),
                                                        .foregroundColor: warning ? NSColor.white : NSColor.windowBackgroundColor]
            let s = NSAttributedString(string: mark, attributes: attrs)
            let sz = s.size()
            s.draw(at: NSPoint(x: disc.midX - sz.width / 2, y: disc.midY - sz.height / 2 + 0.3))
        }
        return true
    }
    img.isTemplate = false
    return img
}


// MARK: - The panel (opens from the menu bar icon, like OneDrive's)

struct DueRow: Identifiable { let id = UUID(); let title, detail: String; let url: String?; let symbol: String; let tint: Color }

final class Model: ObservableObject {
    @Published var upcoming: [DueRow] = []
    @Published var latest: [DueRow] = []
    @Published var dueToday = 0
    @Published var signedOut = false
    @Published var permission = "not_determined"
    @Published var checked = ""
    @Published var checking = false
    @Published var paused = false
    @Published var openAtLogin = false
    @Published var links: [String: String] = [:]
    @Published var makerPhoto: NSImage?
    var share: () -> Void = {}
    var openLink: (String) -> Void = { _ in }
    var open: (String?) -> Void = { _ in }
    var check: () -> Void = {}
    var fixAlerts: () -> Void = {}
    var togglePause: () -> Void = {}
    var toggleLogin: () -> Void = {}
    var quit: () -> Void = {}
}

// An icon for each kind of work, from its name.
func symbolFor(_ title: String) -> (String, Color) {
    let t = title.lowercased()
    if t.contains("quiz") { return ("checklist", .blue) }
    if t.contains("exam") || t.contains("test") || t.contains("midterm") || t.contains("final") { return ("graduationcap.fill", .purple) }
    if t.contains("discussion") || t.contains("packback") || t.contains("post") { return ("bubble.left.and.bubble.right.fill", .teal) }
    if t.contains("zybook") || t.contains("reading") || t.contains("chapter") { return ("book.fill", .orange) }
    if t.contains("lab") { return ("flask.fill", .green) }
    if t.contains("project") { return ("hammer.fill", .indigo) }
    return ("doc.text.fill", .gray)
}

struct PanelRow: View {
    let row: DueRow
    let action: () -> Void
    @State private var hover = false
    var body: some View {
        Button(action: action) {
            HStack(spacing: 10) {
                Image(systemName: row.symbol)
                    .font(.system(size: 13, weight: .semibold))
                    .foregroundColor(.white)
                    .frame(width: 28, height: 28)
                    .background(RoundedRectangle(cornerRadius: 7).fill(LinearGradient(colors: [row.tint.opacity(0.8), row.tint], startPoint: .top, endPoint: .bottom)))
                VStack(alignment: .leading, spacing: 1) {
                    Text(row.title).font(.system(size: 13, weight: .medium)).lineLimit(1)
                    Text(row.detail).font(.system(size: 11)).foregroundColor(.secondary).lineLimit(1)
                }
                Spacer(minLength: 4)
                Image(systemName: "arrow.up.right").font(.system(size: 10, weight: .semibold))
                    .foregroundColor(.secondary).opacity(hover ? 1 : 0)
            }
            .padding(.horizontal, 8).padding(.vertical, 5)
            .background(RoundedRectangle(cornerRadius: 8).fill(Color.primary.opacity(hover ? 0.08 : 0)))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { hover = $0 }
        .help(row.url?.hasPrefix("https://") == true ? "Open in Blackboard" : "Open in Duely")
    }
}

struct ToolButton: View {
    let symbol: String, help: String
    let action: () -> Void
    @State private var hover = false
    var body: some View {
        Button(action: action) {
            Image(systemName: symbol).font(.system(size: 15))
                .frame(width: 34, height: 30)
                .background(RoundedRectangle(cornerRadius: 7).fill(Color.primary.opacity(hover ? 0.09 : 0)))
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain).onHover { hover = $0 }.help(help)
    }
}

struct SmallPill<Label: View>: View {
    let help: String
    let tint: Bool
    let action: () -> Void
    @ViewBuilder let label: () -> Label
    @State private var hover = false
    var body: some View {
        Button(action: action) {
            HStack(spacing: 5) { label() }
                .font(.system(size: 11.5, weight: .semibold))
                .foregroundColor(tint ? .accentColor : .primary)
                .padding(.horizontal, 9).frame(height: 24)
                .fixedSize()                                 // a pill never shrinks to "C…"
                .background(Capsule().fill(tint ? Color.accentColor.opacity(hover ? 0.22 : 0.14)
                                                : Color.primary.opacity(hover ? 0.12 : 0.07)))
                .contentShape(Capsule())
        }
        .buttonStyle(.plain).onHover { hover = $0 }.help(help)
    }
}

struct PanelView: View {
    @ObservedObject var m: Model
    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 10) {
                if let icon = appIcon { Image(nsImage: icon).resizable().frame(width: 26, height: 26) }
                Text("Duely").font(.system(size: 15, weight: .bold))
                Spacer()
                Text(m.checking ? "Checking…" : m.checked.isEmpty ? "" : "Checked \(m.checked)")
                    .font(.system(size: 11)).foregroundColor(.secondary)
            }
            .padding(.horizontal, 16).padding(.top, 14).padding(.bottom, 12)
            Divider().padding(.horizontal, 12)

            status.padding(.horizontal, 8).padding(.vertical, 6)

            if !m.upcoming.isEmpty {
                Divider().padding(.horizontal, 12)
                section("Due in the next 3 days")
                ForEach(m.upcoming) { r in PanelRow(row: r) { m.open(r.url) } }
            }
            if !m.latest.isEmpty {
                Divider().padding(.horizontal, 12).padding(.top, 6)
                section("Latest")
                ForEach(m.latest) { r in PanelRow(row: r) { m.open(r.url) } }
            }

            // Made by: a quiet signature line. Name and photo on the left; Connect and Share as
            // small pills on the right. Present, but not an advert.
            HStack(spacing: 9) {
                if let photo = m.makerPhoto {
                    Image(nsImage: photo).resizable().scaledToFill().frame(width: 28, height: 28).clipShape(Circle())
                }
                VStack(alignment: .leading, spacing: 0) {
                    Text("Made by").font(.system(size: 10)).foregroundColor(.secondary)
                    // first and middle name: "Sanjay Shreeyans" fits beside the two pills
                    Text((m.links["maker_full"] ?? m.links["maker"] ?? "a student").split(separator: " ").prefix(2).joined(separator: " "))
                        .font(.system(size: 12, weight: .semibold)).lineLimit(1)
                }
                Spacer(minLength: 6)
                if let li = m.links["linkedin"], !li.isEmpty {
                    SmallPill(help: "Connect on LinkedIn", tint: false, action: { m.openLink(li) }) {
                        Text("in").font(.system(size: 9.5, weight: .heavy)).foregroundColor(.white)
                            .frame(width: 14, height: 14)
                            .background(RoundedRectangle(cornerRadius: 3).fill(Color(red: 0.04, green: 0.4, blue: 0.76)))
                        Text("Connect")
                    }
                }
                SmallPill(help: "Share Duely with a friend (Messages, AirDrop, Mail…)", tint: true, action: { m.share() }) {
                    Image(systemName: "square.and.arrow.up").font(.system(size: 11, weight: .semibold))
                    Text("Share")
                }
            }
            .padding(.horizontal, 14).padding(.top, 10).padding(.bottom, 4)

            Divider().padding(.horizontal, 12).padding(.top, 6)
            HStack(spacing: 4) {
                Spacer()
                ToolButton(symbol: "macwindow", help: "Open Duely") { m.open(nil) }
                ToolButton(symbol: "arrow.clockwise", help: "Check Blackboard now") { m.check() }
                ToolButton(symbol: m.paused ? "bell.slash" : "bell", help: m.paused ? "Alerts paused: click to resume" : "Pause alerts") { m.togglePause() }
                Menu {
                    if let li = m.links["linkedin"], !li.isEmpty {
                        Button("Connect with \(m.links["maker"] ?? "the maker") on LinkedIn") { m.openLink(li) }
                    }
                    if let rv = m.links["review"], !rv.isEmpty {
                        Button("Leave a Review") { m.openLink(rv) }
                    }
                    Divider()
                    Button(m.openAtLogin ? "✓ Open at Login" : "Open at Login") { m.toggleLogin() }
                    Divider()
                    Button("Quit Duely") { m.quit() }
                } label: {
                    Image(systemName: "ellipsis").font(.system(size: 15)).frame(width: 34, height: 30)
                }
                .menuStyle(.borderlessButton).menuIndicator(.hidden).fixedSize().help("More")
            }
            .padding(.horizontal, 10).padding(.vertical, 8)
        }
        .padding(.bottom, 2)
        .frame(width: 360)
        .fixedSize(horizontal: false, vertical: true)
    }

    private func section(_ title: String) -> some View {
        Text(title).font(.system(size: 11, weight: .semibold)).foregroundColor(.secondary)
            .padding(.horizontal, 16).padding(.top, 10).padding(.bottom, 4)
    }

    // The one-line answer at the top, like OneDrive's "Backed up and synced".
    @ViewBuilder private var status: some View {
        if m.signedOut {
            statusRow("exclamationmark.circle.fill", .red, "Signed out", "Click to sign in to Blackboard") { m.open(nil) }
        } else if m.permission != "granted" {
            statusRow("bell.badge.fill", .orange, m.permission == "denied" ? "Alerts are off" : "Turn on alerts",
                      m.permission == "denied" ? "Click to turn them on in Settings" : "Get new grades and deadlines here") { m.fixAlerts() }
        } else if m.dueToday > 0 {
            statusRow("clock.fill", .orange, m.dueToday == 1 ? "1 thing due within 24 hours" : "\(m.dueToday) things due within 24 hours",
                      "Alerts are on") { m.open("#/due") }
        } else {
            statusRow("checkmark.circle.fill", .green, "All caught up", "Nothing due in the next 24 hours") { m.open("#/due") }
        }
    }

    private func statusRow(_ symbol: String, _ tint: Color, _ title: String, _ detail: String, action: @escaping () -> Void) -> some View {
        PanelRow(row: DueRow(title: title, detail: detail, url: nil, symbol: symbol, tint: tint), action: action)
    }
}

final class App: NSObject, NSApplicationDelegate, UNUserNotificationCenterDelegate {
    private var item: NSStatusItem!
    private let model = Model()
    private let popover = NSPopover()
    private var hosting: NSHostingController<PanelView>!
    private var timer: Timer?
    private var failures = 0
    private var starting = false
    private var status: [String: Any] = [:]
    private var permission = "not_determined"
    private let defaults = UserDefaults.standard
    private var lastSeen: Int {
        get { defaults.integer(forKey: "lastAlertId") }
        set { defaults.set(newValue, forKey: "lastAlertId") }
    }
    private var paused: Bool {
        get { defaults.bool(forKey: "alertsPaused") }
        set { defaults.set(newValue, forKey: "alertsPaused") }
    }

    func applicationDidFinishLaunching(_ note: Notification) {
        // One Duely at a time: a second launch just opens the dashboard.
        let me = Bundle.main.bundleIdentifier ?? loginAgentLabel
        if NSRunningApplication.runningApplications(withBundleIdentifier: me).count > 1 {
            openDashboard()
            NSApp.terminate(nil)
            return
        }
        // New menu bar icons go on the far left, which on a notched MacBook is behind the
        // notch. The first time, ask for a spot on the right, next to the system icons; after
        // that macOS keeps wherever the student Cmd-drags it.
        let key = "NSStatusItem Preferred Position \(itemName)"
        if defaults.object(forKey: key) == nil { defaults.set(40, forKey: key) }
        item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        item.autosaveName = itemName
        item.button?.image = glyph(count: 0, warning: false)
        item.button?.toolTip = "Duely"
        item.button?.target = self
        item.button?.action = #selector(togglePanel)
        model.open = { [weak self] page in self?.popover.performClose(nil); self?.openDashboard(page: page) }
        model.check = { [weak self] in self?.checkClicked() }
        model.fixAlerts = { [weak self] in self?.popover.performClose(nil); self?.askPermission() }
        model.togglePause = { [weak self] in self?.pauseClicked() }
        model.toggleLogin = { [weak self] in self?.loginClicked() }
        model.quit = { [weak self] in self?.quitClicked() }
        model.share = { [weak self] in self?.shareDuely() }
        model.openLink = { [weak self] link in
            self?.popover.performClose(nil)
            if let url = URL(string: link) { NSWorkspace.shared.open(url) }
        }
        popover.behavior = .transient
        popover.animates = true
        hosting = NSHostingController(rootView: PanelView(m: model))
        popover.contentViewController = hosting
        rebuildMenu()

        UNUserNotificationCenter.current().delegate = self
        refreshPermission()

        if !defaults.bool(forKey: "loginChosen") {     // first run: start with the Mac by default
            defaults.set(true, forKey: "loginChosen")
            setOpenAtLogin(true)
        }
        startServer(show: !CommandLine.arguments.contains("--background"))
        timer = Timer.scheduledTimer(withTimeInterval: 30, repeats: true) { [weak self] _ in self?.poll() }
        DispatchQueue.main.asyncAfter(deadline: .now() + 3) { [weak self] in self?.poll() }
        Thread.detachNewThread { [weak self] in self?.listen() }
    }

    // A click on Duely in the Dock or Finder while it runs: show the dashboard.
    func applicationShouldHandleReopen(_ app: NSApplication, hasVisibleWindows: Bool) -> Bool {
        openDashboard()
        return false
    }

    // MARK: talking to the server

    private func request(_ path: String, method: String = "GET", json: [String: Any]? = nil,
                         timeout: TimeInterval = 5) -> [String: Any]? {
        guard let url = URL(string: base + path) else { return nil }   // plain join: keeps "?query" intact
        var req = URLRequest(url: url, timeoutInterval: timeout)
        req.httpMethod = method
        req.setValue("1", forHTTPHeaderField: "X-Duely")
        if method == "POST" {
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
            req.httpBody = (try? JSONSerialization.data(withJSONObject: json ?? [:])) ?? Data("{}".utf8)
        }
        let done = DispatchSemaphore(value: 0)
        var out: [String: Any]?
        URLSession.shared.dataTask(with: req) { data, resp, _ in
            if let data = data, (resp as? HTTPURLResponse)?.statusCode ?? 500 < 300 {
                out = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
            }
            done.signal()
        }.resume()
        _ = done.wait(timeout: .now() + timeout + 1)
        return out
    }

    private func startServer(show: Bool) {
        guard !starting, let script = Bundle.main.url(forResource: "launch", withExtension: "sh") else { return }
        starting = true
        DispatchQueue.global().async {
            // A server started the old way (quits with its tab, no hourly checks) is replaced.
            if let hello = self.request("/api/hello"), (hello["menubar"] as? Bool) != true {
                _ = self.request("/api/quit", method: "POST")
                for _ in 0..<40 where self.request("/api/hello") != nil { Thread.sleep(forTimeInterval: 0.25) }
            }
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/bin/bash")
            p.arguments = [script.path]
            var env = ProcessInfo.processInfo.environment
            env["DUELY_MENUBAR"] = "1"
            if !show { env["DUELY_NO_SHOW"] = "1" }
            p.environment = env
            try? p.run()
            p.waitUntilExit()                       // returns once the server answers (or gives up)
            DispatchQueue.main.async { self.starting = false; self.reportPermission(); self.poll() }
        }
    }

    // Requests from the page ("Turn on alerts" in onboarding) arrive here at once.
    private func listen() {
        while true {
            guard let reply = request("/api/menubar/wait", timeout: 30) else { Thread.sleep(forTimeInterval: 3); continue }
            for event in reply["events"] as? [String] ?? [] {
                DispatchQueue.main.async { event == "ask" ? self.askPermission() : self.openNotificationSettings() }
            }
        }
    }

    // MARK: notifications permission

    private func refreshPermission() {
        UNUserNotificationCenter.current().getNotificationSettings { s in
            let p: String
            switch s.authorizationStatus {
            case .denied: p = "denied"
            case .notDetermined: p = "not_determined"
            default: p = "granted"
            }
            DispatchQueue.main.async {
                if p != self.permission { log("notifications: \(p)") }
                self.permission = p
                self.reportPermission()
                self.rebuildMenu()
            }
        }
    }

    private func reportPermission() {
        let p = permission
        DispatchQueue.global().async { _ = self.request("/api/menubar/state", method: "POST", json: ["notifications": p]) }
    }

    @objc private func askPermission() {
        if permission == "denied" { openNotificationSettings(); return }   // macOS asks only once
        NSApp.activate(ignoringOtherApps: true)
        UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound, .badge]) { granted, err in
            log("notifications: asked, \(granted ? "allowed" : "not allowed")\(err.map { " (\($0.localizedDescription))" } ?? "")")
            self.refreshPermission()
        }
    }

    @objc private func openNotificationSettings() {
        let id = Bundle.main.bundleIdentifier ?? loginAgentLabel
        if let url = URL(string: "x-apple.systempreferences:com.apple.Notifications-Settings.extension?id=\(id)") {
            NSWorkspace.shared.open(url)
        }
    }

    // MARK: alerts

    private func poll() {
        DispatchQueue.global().async {
            let first = !self.defaults.bool(forKey: "seenOnce")
            let reply = self.request("/api/alerts?after=\(first ? 1_000_000_000 : self.lastSeen)")
            DispatchQueue.main.async { self.handle(reply, first: first) }
        }
    }

    private func handle(_ reply: [String: Any]?, first: Bool) {
        guard let reply = reply else {
            failures += 1
            if failures >= 3 && !starting { failures = 0; startServer(show: false) }   // server gone: restart quietly
            return
        }
        failures = 0
        status = reply
        refreshPermission()
        let latest = reply["latest"] as? Int ?? 0
        if first {                                   // never replay alerts from before this app ran
            defaults.set(true, forKey: "seenOnce")
            lastSeen = latest
        }
        for a in (reply["alerts"] as? [[String: Any]] ?? []) {
            let id = a["id"] as? Int ?? 0
            guard id > lastSeen else { continue }
            lastSeen = id
            if !paused && permission == "granted" { notify(a) }
        }
        let signedOut = reply["signed_out"] as? Bool ?? false
        let due = reply["due_soon"] as? Int ?? 0
        item.button?.image = glyph(count: due, warning: signedOut)
        item.button?.toolTip = signedOut ? "Duely: sign in needed" : due == 0 ? "Duely" : "Duely: \(due) due within 24 hours"
        rebuildMenu()
    }

    private func notify(_ a: [String: Any]) {
        let c = UNMutableNotificationContent()
        c.title = a["title"] as? String ?? "Duely"
        c.subtitle = a["subtitle"] as? String ?? ""
        c.body = a["body"] as? String ?? ""
        c.sound = .default
        c.userInfo = ["page": a["url"] as? String ?? a["page"] as? String ?? ""]
        let r = UNNotificationRequest(identifier: "duely-\(a["id"] ?? UUID().uuidString)", content: c, trigger: nil)
        UNUserNotificationCenter.current().add(r) { err in
            if let err = err { log("notification failed: \(err.localizedDescription)") }
        }
    }

    func userNotificationCenter(_ c: UNUserNotificationCenter, didReceive r: UNNotificationResponse,
                                withCompletionHandler done: @escaping () -> Void) {
        openDashboard(page: r.notification.request.content.userInfo["page"] as? String)
        done()
    }

    func userNotificationCenter(_ c: UNUserNotificationCenter, willPresent n: UNNotification,
                                withCompletionHandler done: @escaping (UNNotificationPresentationOptions) -> Void) {
        done([.banner, .sound])
    }

    // MARK: the menu

    private func info(_ text: String) -> NSMenuItem {
        let i = NSMenuItem(title: text, action: nil, keyEquivalent: "")
        i.isEnabled = false
        return i
    }

    private func header(_ text: String) -> NSMenuItem {
        if #available(macOS 14.0, *) { return NSMenuItem.sectionHeader(title: text) }
        return info(text.uppercased())
    }

    // Two lines: what it is, then when / which class in grey.
    private func row(_ title: String, _ detail: String, page: String) -> NSMenuItem {
        let i = NSMenuItem(title: title, action: #selector(rowClicked(_:)), keyEquivalent: "")
        i.target = self
        i.representedObject = page
        let s = NSMutableAttributedString(string: title, attributes: [.font: NSFont.menuFont(ofSize: 0)])
        s.append(NSAttributedString(string: "\n" + detail, attributes: [
            .font: NSFont.systemFont(ofSize: NSFont.smallSystemFontSize),
            .foregroundColor: NSColor.secondaryLabelColor]))
        i.attributedTitle = s
        return i
    }

    private func ago(_ iso: String?) -> String {
        guard let iso = iso, let d = ISO8601DateFormatter.flexible(iso) else { return "" }
        let f = RelativeDateTimeFormatter()
        f.unitsStyle = .short
        return f.localizedString(for: d, relativeTo: Date())
    }

    // The popover keeps the size it opened with; grow or shrink it to the content, or macOS
    // clips the top (the header and status row) when the list fills in afterwards.
    private func fitPanel() {
        guard let view = hosting?.view else { return }
        view.layoutSubtreeIfNeeded()
        let size = view.fittingSize
        if size.height > 0 && popover.contentSize != size { popover.contentSize = size }
    }

    private func rebuildMenu() {
        model.signedOut = status["signed_out"] as? Bool ?? false
        model.permission = permission
        model.dueToday = status["due_soon"] as? Int ?? 0
        model.checked = ago(status["fetched"] as? String)
        model.paused = paused
        model.openAtLogin = openAtLogin
        if let l = status["links"] as? [String: String] {
            model.links = l
            if model.makerPhoto == nil, let path = l["photo"], let url = URL(string: base + path) {
                DispatchQueue.global().async {
                    let img = NSImage(contentsOf: url)
                    DispatchQueue.main.async { self.model.makerPhoto = img; self.fitPanel() }
                }
            }
        }
        model.upcoming = (status["upcoming"] as? [[String: Any]] ?? []).map { u in
            let title = u["title"] as? String ?? ""
            let (sym, tint) = symbolFor(title)
            return DueRow(title: title, detail: "\((u["when"] as? String ?? "").capitalizedFirst) · \(u["course"] as? String ?? "")",
                          url: u["url"] as? String ?? "#/due", symbol: sym, tint: tint)
        }
        model.latest = (status["recent"] as? [[String: Any]] ?? []).map { r in
            let grade = (r["kind"] as? String) == "grade"
            let sub = (r["subtitle"] as? String ?? "").components(separatedBy: " · ").first ?? ""
            return DueRow(title: r["title"] as? String ?? "", detail: "\(sub) · \(ago(r["at"] as? String))",
                          url: r["url"] as? String ?? r["page"] as? String, symbol: grade ? "rosette" : "megaphone.fill",
                          tint: grade ? .pink : .blue)
        }
        DispatchQueue.main.async { self.fitPanel() }
    }

    @objc private func rowClicked(_ sender: NSMenuItem) { openDashboard(page: sender.representedObject as? String) }
    // macOS's own share sheet (Messages, AirDrop, Mail, …), anchored to the menu bar icon.
    private func shareDuely() {
        popover.performClose(nil)
        let l = model.links
        let link = URL(string: l["share"] ?? "https://github.com/sanjayshreeyans/duely")!
        let text = l["share_text"] ?? "I use Duely to see my real grades and everything due on Blackboard. It's free:"
        guard let button = item.button else { return }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.15) {
            NSSharingServicePicker(items: [text, link]).show(relativeTo: button.bounds, of: button, preferredEdge: .minY)
        }
    }

    @objc private func togglePanel() {
        if popover.isShown { popover.performClose(nil); return }
        guard let button = item.button else { return }
        rebuildMenu()
        poll()
        fitPanel()
        NSApp.activate(ignoringOtherApps: true)
        popover.show(relativeTo: button.bounds, of: button, preferredEdge: .minY)
    }
    @objc private func openClicked() { openDashboard() }
    @objc private func checkClicked() {
        model.checking = true
        DispatchQueue.global().async {
            _ = self.request("/api/check", method: "POST")
            Thread.sleep(forTimeInterval: 6)            // a check takes a few seconds
            DispatchQueue.main.async { self.model.checking = false; self.poll() }
        }
    }
    @objc private func pauseClicked() { paused.toggle(); rebuildMenu() }
    @objc private func loginClicked() { setOpenAtLogin(!openAtLogin); rebuildMenu() }
    @objc private func quitClicked() {
        timer?.invalidate()
        DispatchQueue.global().async {
            _ = self.request("/api/quit", method: "POST")
            DispatchQueue.main.async { NSApp.terminate(nil) }
        }
    }

    private func openDashboard(page: String? = nil) {
        let target = (page ?? "").hasPrefix("https://") ? page! : base + "/" + (page ?? "")
        guard let url = URL(string: target) else { return }
        let chrome = URL(fileURLWithPath: "/Applications/Google Chrome.app")
        if FileManager.default.fileExists(atPath: chrome.path) {
            NSWorkspace.shared.open([url], withApplicationAt: chrome, configuration: NSWorkspace.OpenConfiguration())
        } else {
            NSWorkspace.shared.open(url)
        }
    }

    // MARK: open at login (a per-user LaunchAgent: visible in System Settings > Login Items)

    private var agentFile: URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/LaunchAgents/\(loginAgentLabel).plist")
    }
    private var openAtLogin: Bool { FileManager.default.fileExists(atPath: agentFile.path) }

    private func setOpenAtLogin(_ on: Bool) {
        if !on { try? FileManager.default.removeItem(at: agentFile); return }
        guard let exe = Bundle.main.executablePath else { return }
        let plist: [String: Any] = ["Label": loginAgentLabel, "ProgramArguments": [exe, "--background"],
                                    "RunAtLoad": true, "LimitLoadToSessionType": "Aqua", "ProcessType": "Interactive"]
        try? FileManager.default.createDirectory(at: agentFile.deletingLastPathComponent(), withIntermediateDirectories: true)
        if let data = try? PropertyListSerialization.data(fromPropertyList: plist, format: .xml, options: 0) {
            try? data.write(to: agentFile, options: .atomic)
        }
    }
}

extension String {
    var capitalizedFirst: String { prefix(1).uppercased() + dropFirst() }
}

extension ISO8601DateFormatter {
    static func flexible(_ s: String) -> Date? {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let d = f.date(from: s) { return d }
        f.formatOptions = [.withInternetDateTime]
        return f.date(from: s)
    }
}

let app = NSApplication.shared
let delegate = App()
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()
