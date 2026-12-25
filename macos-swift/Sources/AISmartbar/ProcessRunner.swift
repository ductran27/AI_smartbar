// Run a child process to completion under a kill timer — the one runner
// behind CswapClient and Launcher, so no helper can hang a worker thread
// (and pile up another stuck process on every timer tick) for ever.
import Foundation

enum ProcessRunner {
    struct Result {
        let status: Int32
        let stdout: Data
        let stderr: Data
        /// Ended by the limit, so its output may be cut short.
        var timedOut = false
    }

    /// Run `process` (configured, not yet started) and wait for it. A child
    /// still running after `timeout` seconds is terminated. Throws only when
    /// the process cannot be launched.
    static func run(_ process: Process, timeout: TimeInterval) throws -> Result {
        let stdoutPipe = Pipe()
        let stderrPipe = Pipe()
        process.standardOutput = stdoutPipe
        process.standardError = stderrPipe
        try process.run()

        let expired = NSLock()
        var timedOut = false
        let killTimer = DispatchWorkItem {
            guard process.isRunning else { return }
            expired.lock()
            timedOut = true
            expired.unlock()
            process.terminate()
        }
        DispatchQueue.global().asyncAfter(deadline: .now() + timeout,
                                          execute: killTimer)
        // Drain BOTH pipes before waiting: a child writing more than the
        // 64 KB pipe buffer (a chatty venv python on stderr, a long list)
        // blocks on write while we block in waitUntilExit — a deadlock only
        // the kill timer would end.
        var errData = Data()
        let drained = DispatchSemaphore(value: 0)
        DispatchQueue.global().async {
            errData = stderrPipe.fileHandleForReading.readDataToEndOfFile()
            drained.signal()
        }
        let outData = stdoutPipe.fileHandleForReading.readDataToEndOfFile()
        drained.wait()
        process.waitUntilExit()
        killTimer.cancel()
        expired.lock()
        defer { expired.unlock() }
        return Result(status: process.terminationStatus, stdout: outData,
                      stderr: errData, timedOut: timedOut)
    }
}
