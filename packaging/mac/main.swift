// The Mac app: a menu bar icon that starts the dashboard's gateway, opens the dashboard in the browser
// and stops the gateway again. The dashboard itself is the Python code in Resources/app, run by the
// Python in Resources/python; this program only starts and watches it.
//
// Nothing inside the app ever changes. A newer version replaces the whole app: the gateway downloads
// it, checks it (the publisher's release signature, the same Apple developer, Apple's own check) and
// has a helper put it in this one's place and open it (src/asaw/gateway/appupdate.py). Opened that
// way ("--updated"), the app starts the gateway without opening the browser again.

import AppKit
import CryptoKit
import Network

let appName = "Sovereign AI Workforce"
let busyStates = ["installing", "updating", "restarting"]

/// Back to the main thread, also while an alert is open or the app is waiting to quit: the main queue would be stuck
/// then, and so would a block that was handed to the run loop together with the one that is waiting. A timer is not.
func onMain(_ work: @escaping () -> Void) {
    let timer = CFRunLoopTimerCreateWithHandler(nil, 0, 0, 0, 0) { _ in work() }
    for mode in [CFRunLoopMode.commonModes!, CFRunLoopMode(RunLoop.Mode.modalPanel.rawValue as CFString)] {
        CFRunLoopAddTimer(CFRunLoopGetMain(), timer, mode)
    }
}

func onMain(after seconds: Double, _ work: @escaping () -> Void) {
    DispatchQueue.global().asyncAfter(deadline: .now() + seconds) { onMain(work) }
}

// MARK: - the gateway

/// What a running gateway answers about itself.
struct Status {
    var pid: Int32 = 0
    var state = ""
    var spark = ""
    var message = ""
    var update = ""          // the app's own update: "", downloading, ready, installing
    var newer = ""           // a newer version of the app that this one can become
}

/// The gateway's command line and its side door for this user's own programs (control.key).
final class Gateway {
    let resources = Bundle.main.resourceURL!
    let home: URL
    private let session: URLSession

    init() {
        let named = ProcessInfo.processInfo.environment["ASAW_GATEWAY_HOME"]          // tests move it
        home = named.map { URL(fileURLWithPath: ($0 as NSString).expandingTildeInPath) }
            ?? FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".config/sovereign-ai-gateway")
        let config = URLSessionConfiguration.ephemeral
        config.connectionProxyDictionary = [:]                                       // it is on this computer: never through a proxy
        config.timeoutIntervalForRequest = 5
        session = URLSession(configuration: config)
    }

    var log: URL { home.appendingPathComponent("gateway.out") }

    /// Run `python -m asaw.gateway <command>` and hand back whether it worked and what it said.
    func run(_ command: String, done: @escaping (Bool, String) -> Void) {
        let task = Process(), pipe = Pipe()
        task.executableURL = resources.appendingPathComponent("python/bin/python3")
        task.arguments = ["-m", "asaw.gateway", command]
        task.currentDirectoryURL = URL(fileURLWithPath: "/")
        var env = ProcessInfo.processInfo.environment
        for name in env.keys where name.hasPrefix("PYTHON") { env[name] = nil }       // this Python, its library and nothing else
        env["PYTHONPATH"] = resources.appendingPathComponent("app/src").path
        env["PYTHONNOUSERSITE"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"                                          // a file added here would break the app's signature
        env["ASAW_GATEWAY_APP"] = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "?"
        task.environment = env
        task.standardInput = FileHandle.nullDevice
        task.standardOutput = pipe
        task.standardError = pipe
        DispatchQueue.global(qos: .userInitiated).async {
            do { try task.run() } catch {
                onMain { done(false, error.localizedDescription) }
                return
            }
            let said = String(decoding: pipe.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
            task.waitUntilExit()
            let worked = task.terminationStatus == 0
            onMain { done(worked, said.trimmingCharacters(in: .whitespacesAndNewlines)) }
        }
    }

    private func ask(_ method: String, _ path: String, done: @escaping ([String: Any]?) -> Void) {
        guard let data = try? Data(contentsOf: home.appendingPathComponent("gateway.json")),
              let info = try? JSONSerialization.jsonObject(with: data) as? [String: Any], let port = info["port"] as? Int,
              let key = try? String(contentsOf: home.appendingPathComponent("control.key"), encoding: .utf8),
              let url = URL(string: "http://127.0.0.1:\(port)\(path)") else { return done(nil) }
        var request = URLRequest(url: url)
        request.httpMethod = method
        if method != "POST" { return send(request, done) }
        let secret = key.trimmingCharacters(in: .whitespacesAndNewlines)
        request.setValue(secret, forHTTPHeaderField: "X-ASAW-Control")
        request.httpBody = Data()
        request.setValue("0", forHTTPHeaderField: "Content-Length")
        isOwn(port, secret) { own in
            if own { self.send(request, done) } else { done(nil) }
        }
    }

    /// Another program on this computer can sit on the port, so the gateway shows that it knows the key before the key is
    /// sent there ("proof" in src/asaw/gateway/server.py).
    private func isOwn(_ port: Int, _ key: String, _ done: @escaping (Bool) -> Void) {
        let question = UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased()
        var request = URLRequest(url: URL(string: "http://127.0.0.1:\(port)/healthz")!)
        request.setValue(question, forHTTPHeaderField: "X-ASAW-Ask")
        let right = HMAC<SHA256>.authenticationCode(for: Data("asaw-gateway \(port) \(question)".utf8), using: SymmetricKey(data: Data(key.utf8)))
        send(request) { answer in done(answer?["proof"] as? String == right.map { String(format: "%02x", $0) }.joined()) }
    }

    private func send(_ request: URLRequest, _ done: @escaping ([String: Any]?) -> Void) {
        session.dataTask(with: request) { body, answer, _ in
            let good = (answer as? HTTPURLResponse)?.statusCode == 200
            let found = good ? body.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] } : nil
            onMain { done(found) }
        }.resume()
    }

    /// nil: no gateway of this person answers.
    func status(_ done: @escaping (Status?) -> Void) {
        ask("POST", "/gateway/control/status") { answer in
            guard let answer, let pid = answer["pid"] as? Int else { return done(nil) }
            let connection = answer["connection"] as? [String: Any] ?? [:]
            let spark = connection["spark"] as? [String: Any] ?? [:]
            let mine = answer["app_update"] as? [String: Any] ?? [:]
            let can = mine["can"] as? Bool ?? false
            done(Status(pid: Int32(pid), state: connection["state"] as? String ?? "", spark: spark["name"] as? String ?? "",
                        message: connection["message"] as? String ?? "", update: can ? mine["state"] as? String ?? "" : "",
                        newer: can ? (mine["ready"] as? String ?? mine["available"] as? String ?? "") : ""))
        }
    }

    /// Was it started from this app? A gateway that somebody started from a project folder is theirs to stop.
    func isOurs(_ pid: Int32) -> Bool {
        var buffer = [CChar](repeating: 0, count: 4 * Int(MAXPATHLEN))
        guard proc_pidpath(pid, &buffer, UInt32(buffer.count)) > 0 else { return false }
        guard let real = realpath(Bundle.main.bundlePath, nil) else { return false }      // both as the system itself writes them
        defer { free(real) }
        return String(cString: buffer).hasPrefix(String(cString: real) + "/")
    }

    /// The new version of the app takes this one's place now (downloaded first when it is not yet).
    func updateNow(_ done: @escaping (Bool) -> Void) {
        ask("POST", "/gateway/control/app-update") { answer in done(answer != nil) }
    }

    func stop(_ done: @escaping () -> Void) {
        ask("POST", "/gateway/control/stop") { _ in self.waitUntilGone(tries: 25, done) }
    }

    private func waitUntilGone(tries: Int, _ done: @escaping () -> Void) {
        ask("GET", "/healthz") { answer in
            if answer == nil || tries == 0 { return done() }
            onMain(after: 0.2) { self.waitUntilGone(tries: tries - 1, done) }
        }
    }
}

// MARK: - access to the local network

/// macOS asks once whether this app may look for devices on the local network. Looking for SSH by Bonjour
/// brings the question up at the first start, and says afterwards when the answer was no.
final class LocalNetwork {
    private(set) var refused = false
    private var browser: NWBrowser?

    func watch() {
        let browser = NWBrowser(for: .bonjour(type: "_ssh._tcp", domain: nil), using: .tcp)
        browser.stateUpdateHandler = { [weak self] state in
            switch state {
            case .waiting(let error), .failed(let error):
                if case .dns(let code) = error { self?.refused = Int(code) == Int(kDNSServiceErr_PolicyDenied) }
            case .ready:
                self?.refused = false
            default:
                break
            }
        }
        browser.start(queue: .main)
        self.browser = browser
    }
}

// MARK: - the menu bar icon

/// The mark of the dashboard: one node on top of two.
func markImage() -> NSImage {
    let image = NSImage(size: NSSize(width: 18, height: 18), flipped: true) { _ in
        let scale = NSAffineTransform()
        scale.scale(by: 18.0 / 14.0)
        scale.translateX(by: -5, yBy: -4.8)
        scale.concat()
        NSColor.black.set()
        let lines = NSBezierPath()
        lines.lineWidth = 1.2
        lines.lineCapStyle = .round
        for (from, to) in [((12, 7.6), (12, 11.7)), ((12, 11.7), (7.8, 16)), ((12, 11.7), (16.2, 16))] as [((Double, Double), (Double, Double))] {
            lines.move(to: NSPoint(x: from.0, y: from.1))
            lines.line(to: NSPoint(x: to.0, y: to.1))
        }
        lines.stroke()
        for (x, y) in [(12, 7.6), (7.8, 16), (16.2, 16)] as [(Double, Double)] {
            NSBezierPath(ovalIn: NSRect(x: x - 1.9, y: y - 1.9, width: 3.8, height: 3.8)).fill()
        }
        return true
    }
    image.isTemplate = true
    image.accessibilityDescription = appName
    return image
}

// MARK: - the app

final class App: NSObject, NSApplicationDelegate, NSMenuDelegate {
    private let gateway = Gateway()
    private let network = LocalNetwork()
    private var item: NSStatusItem!
    private var menuTimer: Timer?
    private let statusLine = NSMenuItem(title: "Starting…", action: nil, keyEquivalent: "")
    private let networkLine = NSMenuItem(title: "Allow Local Network Access…", action: #selector(openPrivacySettings), keyEquivalent: "")
    private let openLine = NSMenuItem(title: "Open Dashboard", action: #selector(openDashboard), keyEquivalent: "o")
    private let updateLine = NSMenuItem(title: "Update", action: #selector(updateNow), keyEquivalent: "")
    private var opening = false
    private var quitting = false

    func applicationDidFinishLaunching(_ note: Notification) {
        if isInWrongPlace() { return }
        item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        item.button?.image = markImage()
        item.button?.toolTip = appName
        item.menu = makeMenu()
        network.watch()
        Timer.scheduledTimer(withTimeInterval: 10, repeats: true) { [weak self] _ in self?.refresh() }
        if CommandLine.arguments.contains("--updated") { startQuietly() } else { openDashboard() }
    }

    /// After an update: the browser that was open finds the gateway again by itself.
    private func startQuietly() {
        opening = true
        statusLine.title = "Starting…"
        gateway.run("start") { [weak self] worked, said in
            guard let self else { return }
            self.opening = false
            self.refresh()
            if !worked { self.couldNotStart(said) }
        }
    }

    /// Opening the app again while it runs opens the dashboard again.
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows: Bool) -> Bool {
        if item != nil { openDashboard() }
        return false
    }

    /// On the disk image (or where macOS runs a downloaded app from before it was moved) the dashboard would
    /// keep the image busy and stop when it is ejected.
    private func isInWrongPlace() -> Bool {
        let path = Bundle.main.bundlePath
        guard path.hasPrefix("/Volumes/") || path.contains("/AppTranslocation/") else { return false }
        NSApp.activate(ignoringOtherApps: true)
        let alert = NSAlert()
        alert.messageText = "Move \(appName) to Applications first"
        alert.informativeText = "Drag it onto the Applications folder next to it, then open it from there."
        alert.addButton(withTitle: "OK")
        alert.runModal()
        NSApp.terminate(nil)
        return true
    }

    // MARK: menu

    private func makeMenu() -> NSMenu {
        let menu = NSMenu()
        menu.delegate = self
        menu.autoenablesItems = false
        statusLine.isEnabled = false
        networkLine.isHidden = true
        updateLine.isHidden = true
        menu.addItem(statusLine)
        menu.addItem(networkLine)
        menu.addItem(updateLine)
        menu.addItem(.separator())
        menu.addItem(openLine)
        menu.addItem(.separator())
        menu.addItem(NSMenuItem(title: "About \(appName)", action: #selector(about), keyEquivalent: ""))
        menu.addItem(NSMenuItem(title: "Quit", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q"))
        for line in menu.items where line.action != #selector(NSApplication.terminate(_:)) { line.target = self }
        return menu
    }

    func menuWillOpen(_ menu: NSMenu) {
        refresh()
        let timer = Timer(timeInterval: 2, repeats: true) { [weak self] _ in self?.refresh() }
        RunLoop.main.add(timer, forMode: .common)                                     // also while the menu is open
        menuTimer = timer
    }

    func menuDidClose(_ menu: NSMenu) {
        menuTimer?.invalidate()
        menuTimer = nil
    }

    private func refresh() {
        networkLine.isHidden = !network.refused
        gateway.status { [weak self] status in
            guard let self, !self.opening, !self.quitting else { return }
            self.show(status)
        }
    }

    private func show(_ status: Status?) {
        statusLine.title = words(for: status)
        let newer = status?.newer ?? "", update = status?.update ?? ""
        updateLine.isHidden = newer.isEmpty
        updateLine.isEnabled = update != "downloading" && update != "installing" && !busyStates.contains(status?.state ?? "")
        updateLine.title = update == "downloading" ? "Downloading Version \(newer)…"
            : update == "installing" ? "Installing Version \(newer)…" : "Update to Version \(newer)"
        item.button?.appearsDisabled = status == nil
        item.button?.toolTip = "\(appName): \(statusLine.title)"
    }

    private func words(for status: Status?) -> String {
        guard let status else { return "The dashboard is not running" }
        let spark = status.spark.isEmpty ? "a Spark" : status.spark
        switch status.state {
        case "connected": return "Connected to \(spark)"
        case "connecting": return "Connecting to \(spark)…"
        case "reconnecting": return "Reconnecting to \(spark)…"
        case "installing": return "Setting up \(spark)…"
        case "updating": return "Updating \(spark)…"
        case "restarting": return "Restarting \(spark)…"
        case "needs_login": return "\(spark) needs your password"
        case "error": return "Could not connect to \(spark)"
        default: return "Not connected to a Spark"
        }
    }

    // MARK: actions

    @objc private func openDashboard() {
        if opening || quitting { return }
        opening = true
        openLine.isEnabled = false
        statusLine.title = "Opening the dashboard…"
        gateway.run("open") { [weak self] worked, said in
            guard let self else { return }
            self.opening = false
            self.openLine.isEnabled = true
            self.refresh()
            if !worked { self.couldNotStart(said) }
        }
    }

    private func couldNotStart(_ said: String) {
        // "did not start, see the log": the last line there is the gateway's own reason
        let log = said.contains(gateway.log.lastPathComponent) ? (try? String(contentsOf: gateway.log, encoding: .utf8)) ?? "" : ""
        let reason = log.split(separator: "\n").last.map(String.init) ?? said
        NSApp.activate(ignoringOtherApps: true)
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = "The dashboard could not be opened"
        alert.informativeText = String(reason.prefix(400))
        alert.addButton(withTitle: "OK")
        alert.addButton(withTitle: "Show Log")
        if alert.runModal() == .alertSecondButtonReturn { NSWorkspace.shared.activateFileViewerSelecting([gateway.log]) }
    }

    @objc private func updateNow() {
        updateLine.isEnabled = false
        gateway.updateNow { [weak self] worked in
            guard let self else { return }
            if !worked {
                NSApp.activate(ignoringOtherApps: true)
                let alert = NSAlert()
                alert.messageText = "The app could not be updated now"
                alert.informativeText = "Open the dashboard and look under Versions for the reason."
                alert.addButton(withTitle: "OK")
                alert.runModal()
            }
            self.refresh()
        }
    }

    @objc private func openPrivacySettings() {
        NSWorkspace.shared.open(URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_LocalNetwork")!)
    }

    @objc private func about() {
        NSApp.activate(ignoringOtherApps: true)
        NSApp.orderFrontStandardAboutPanel(nil)
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        if item == nil || quitting { return .terminateNow }
        stopAndQuit()
        return .terminateLater
    }

    private func stopAndQuit() {
        if opening {                                                                  // a gateway that is just starting is stopped too
            return onMain(after: 0.3) { self.stopAndQuit() }
        }
        gateway.status { [weak self] status in
            guard let self else { return }
            guard let status, self.gateway.isOurs(status.pid) else { return NSApp.reply(toApplicationShouldTerminate: true) }
            if busyStates.contains(status.state) && !self.confirmQuit(self.words(for: status)) {
                return NSApp.reply(toApplicationShouldTerminate: false)
            }
            self.quitting = true
            self.statusLine.title = "Quitting…"
            self.gateway.stop { NSApp.reply(toApplicationShouldTerminate: true) }
        }
    }

    private func confirmQuit(_ what: String) -> Bool {
        NSApp.activate(ignoringOtherApps: true)
        let alert = NSAlert()
        alert.messageText = "Quit while work is going on?"
        alert.informativeText = "\(what) If you quit now, it may stay unfinished, or finish without the dashboard noticing."
        alert.addButton(withTitle: "Keep Running")
        alert.addButton(withTitle: "Quit")
        return alert.runModal() == .alertSecondButtonReturn
    }
}

let app = NSApplication.shared
let delegate = App()
app.delegate = delegate
signal(SIGTERM, SIG_IGN)                                       // told to end from outside: the same way as Quit
let ended = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
ended.setEventHandler { onMain { app.terminate(nil) } }
ended.resume()
app.setActivationPolicy(.accessory)
app.run()
