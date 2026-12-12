import AppKit
import Darwin
import Foundation

// This bundle owns the permission boundary. Credentials stay inside the existing
// CLI and its verified 0600 cache; only a bounded, allowlisted receipt is stored.
final class CookieRefreshDelegate: NSObject, NSApplicationDelegate {
    private let root: URL = {
        #if COOKIE_REFRESH_TESTING
        if let path = ProcessInfo.processInfo.environment["GEMINI_COOKIE_REFRESH_TEST_STATE"] {
            return URL(fileURLWithPath: path, isDirectory: true)
        }
        #endif
        return FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".local/state/gemini-web-mcp/cookie-refresh", isDirectory: true)
    }()
    private var lockFD: Int32 = -1
    private var timer: Timer?
    private var refreshing = false
    private let once = CommandLine.arguments.contains("--once")

    func applicationDidFinishLaunching(_ notification: Notification) {
        do {
            try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true,
                attributes: [.posixPermissions: 0o700])
            lockFD = open(root.appendingPathComponent("worker.lock").path, O_CREAT | O_RDWR, 0o600)
            guard lockFD >= 0 else { exit(1) }
            guard flock(lockFD, LOCK_EX | LOCK_NB) == 0 else { exit(once ? 75 : 0) }
            refresh()
        } catch { exit(1) }
    }

    private func refresh() {
        guard !refreshing else { return }
        refreshing = true
        DispatchQueue.global(qos: .utility).async { [self] in
            let result = runRefresh()
            let delay: TimeInterval = result["ok"] as? Bool == true ? 300 : 60
            var receipt = result
            receipt["mode"] = once ? "once" : "service"
            receipt["pid"] = ProcessInfo.processInfo.processIdentifier
            receipt["checked_at"] = ISO8601DateFormatter().string(from: Date())
            if !once {
                receipt["next_attempt_at"] = ISO8601DateFormatter().string(from: Date().addingTimeInterval(delay))
            }
            do {
                let data = try JSONSerialization.data(withJSONObject: receipt, options: [.sortedKeys])
                let destination = root.appendingPathComponent("status.json")
                // 0600 is also applied to the temporary inode used by atomic write.
                let temporary = root.appendingPathComponent(UUID().uuidString)
                FileManager.default.createFile(atPath: temporary.path, contents: data,
                    attributes: [.posixPermissions: 0o600])
                guard rename(temporary.path, destination.path) == 0 else {
                    try? FileManager.default.removeItem(at: temporary)
                    throw CocoaError(.fileWriteUnknown)
                }
            } catch { /* A status-write failure must not expose raw CLI output. */ }
            DispatchQueue.main.async { [self] in
                refreshing = false
                if once { exit(result["ok"] as? Bool == true ? 0 : 1) }
                timer = Timer.scheduledTimer(withTimeInterval: delay, repeats: false) { [weak self] _ in
                    self?.refresh()
                }
            }
        }
    }

    private func runRefresh() -> [String: Any] {
        let process = Process()
        #if COOKIE_REFRESH_TESTING
        let cli = ProcessInfo.processInfo.environment["GEMINI_COOKIE_REFRESH_TEST_CLI"]
            ?? FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".local/bin/gemini-web-cli").path
        #else
        let cli = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".local/bin/gemini-web-cli").path
        #endif
        process.executableURL = URL(fileURLWithPath: cli)
        process.arguments = ["--compact", "refresh-cookies"]
        var environment = ProcessInfo.processInfo.environment
        environment["PATH"] = FileManager.default.homeDirectoryForCurrentUser.path
            + "/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        environment["GEMINI_BROWSER_COOKIE_PROFILE"] = environment["GEMINI_BROWSER_COOKIE_PROFILE"] ?? "Default"
        environment["GEMINI_BROWSER_AUTO_LOAD"] = "true"
        process.environment = environment
        let output = Pipe()
        process.standardOutput = output
        process.standardError = FileHandle.nullDevice
        process.standardInput = FileHandle.nullDevice
        do { try process.run() }
        catch { return ["ok": false, "error": "CLI_START_FAILED"] }
        // This is a read/verify operation, not an accepted generation. A hung
        // Keychain/browser probe may be stopped without replaying user work.
        #if COOKIE_REFRESH_TESTING
        let deadline = ProcessInfo.processInfo.systemUptime + 1
        #else
        let deadline = ProcessInfo.processInfo.systemUptime + 90
        #endif
        let descriptor = output.fileHandleForReading.fileDescriptor
        _ = fcntl(descriptor, F_SETFL, fcntl(descriptor, F_GETFL) | O_NONBLOCK)
        var bytes = Data()
        var failure: String?
        var buffer = [UInt8](repeating: 0, count: 65_536)
        while true {
            if ProcessInfo.processInfo.systemUptime >= deadline { failure = "CLI_TIMEOUT"; break }
            let count = read(descriptor, &buffer, buffer.count)
            if count > 0 {
                if bytes.count + count > 1_048_576 { failure = "CLI_OUTPUT_LIMIT"; break }
                bytes.append(contentsOf: buffer.prefix(count))
            } else if count == 0 || !process.isRunning { break }
            else if errno != EAGAIN && errno != EINTR { failure = "CLI_READ_FAILED"; break }
            else { usleep(50_000) }
        }
        if failure != nil && process.isRunning {
            process.terminate()
            let grace = ProcessInfo.processInfo.systemUptime + 2
            while process.isRunning && ProcessInfo.processInfo.systemUptime < grace { usleep(50_000) }
            if process.isRunning { kill(process.processIdentifier, SIGKILL) }
        }
        // A descendant retaining the pipe must not keep this worker blocked.
        try? output.fileHandleForReading.close()
        if let failure = failure { return ["ok": false, "verified": false, "error": failure] }
        let exitDeadline = ProcessInfo.processInfo.systemUptime + 2
        while process.isRunning && ProcessInfo.processInfo.systemUptime < exitDeadline { usleep(50_000) }
        if process.isRunning {
            kill(process.processIdentifier, SIGKILL)
            return ["ok": false, "verified": false, "error": "CLI_TIMEOUT"]
        }
        guard let envelope = (try? JSONSerialization.jsonObject(with: bytes)) as? [String: Any] else {
            return ["ok": false, "error": "CLI_INVALID_RESPONSE"]
        }
        let data = envelope["data"] as? [String: Any] ?? [:]
        let ok = process.terminationStatus == 0 && envelope["ok"] as? Bool == true && data["verified"] as? Bool == true
        var receipt: [String: Any] = ["ok": ok, "verified": ok]
        // Do not persist arbitrary exception messages, identifiers or CLI output.
        if !ok {
            let error = envelope["error"] as? [String: Any] ?? [:]
            let reason = error["auth_reason"] as? String ?? "REFRESH_FAILED"
            let known = ["BROWSER_COOKIE_ACCESS_DENIED", "BROWSER_COOKIE_ACCOUNT_MISMATCH",
                "BROWSER_COOKIE_AUTH_UNVERIFIED", "BROWSER_COOKIE_NOT_FOUND", "BROWSER_COOKIE_RATE_LIMITED",
                "BROWSER_COOKIE_DEPENDENCY_MISSING", "BROWSER_COOKIE_PROFILE_NOT_FOUND"]
            receipt["error"] = known.contains(reason) ? reason : "REFRESH_FAILED"
        }
        return receipt
    }
}

let delegate = CookieRefreshDelegate()
let application = NSApplication.shared
application.delegate = delegate
application.setActivationPolicy(.accessory)
application.run()
