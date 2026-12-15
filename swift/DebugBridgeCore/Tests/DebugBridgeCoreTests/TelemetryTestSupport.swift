import Foundation
import XCTest
@testable import DebugBridgeCore

enum TelemetryTestError: Error {
    case sendFailed
    case storageFailed
}

/// In-memory `JournalStorage` that counts calls and can be made to fail.
final class MemoryStorage: JournalStorage, @unchecked Sendable {
    private let lock = NSLock()
    private var bytes: Data?
    private var appends = 0
    private var replaces = 0
    private var failWrites = false
    private var failReads = false

    init(_ initial: Data? = nil) {
        bytes = initial
    }

    func read() throws -> Data? {
        try locked {
            if failReads { throw TelemetryTestError.storageFailed }
            return bytes
        }
    }

    func append(_ data: Data) throws {
        try locked {
            appends += 1
            if failWrites { throw TelemetryTestError.storageFailed }
            var current = bytes ?? Data()
            bytes = nil   // keep `current` uniquely referenced so append is in place
            current.append(data)
            bytes = current
        }
    }

    func replace(_ data: Data) throws {
        try locked {
            replaces += 1
            if failWrites { throw TelemetryTestError.storageFailed }
            bytes = data
        }
    }

    var data: Data? { locked { bytes } }
    var appendCalls: Int { locked { appends } }
    var replaceCalls: Int { locked { replaces } }
    var text: String { String(decoding: data ?? Data(), as: UTF8.self) }

    func setData(_ data: Data?) { locked { bytes = data } }
    func setFailWrites(_ fail: Bool) { locked { failWrites = fail } }
    func setFailReads(_ fail: Bool) { locked { failReads = fail } }

    /// Complete lines (the text before each newline).
    var completeLines: [String] {
        var lines = text.components(separatedBy: "\n")
        lines.removeLast()   // whatever follows the last newline
        return lines
    }

    private func locked<T>(_ body: () throws -> T) rethrows -> T {
        lock.lock()
        defer { lock.unlock() }
        return try body()
    }
}

/// Transport that records batches and fails on chosen calls (1-based).
actor RecordingTransport: DebugTransport {
    private(set) var batches: [[LogRecord]] = []
    private var calls = 0
    private var failingCalls: Set<Int> = []

    func failCalls(_ numbers: Set<Int>) { failingCalls = numbers }

    func send(records: [LogRecord]) async throws {
        calls += 1
        if failingCalls.contains(calls) { throw TelemetryTestError.sendFailed }
        batches.append(records)
    }

    func send(state: StateSnapshot) async throws {}
    func send(result: CommandResult) async throws {}
    func pullCommands() async throws -> [CommandEnvelope] { [] }

    var allRecords: [LogRecord] { batches.flatMap { $0 } }
}

/// Transport whose `send(records:)` suspends until the test opens the gate.
actor GateTransport: DebugTransport {
    private(set) var batches: [[LogRecord]] = []
    private var entered = false
    private var enteredWaiter: CheckedContinuation<Void, Never>?
    private var release: CheckedContinuation<Void, Never>?
    private var opened = false

    func send(records: [LogRecord]) async throws {
        batches.append(records)
        entered = true
        enteredWaiter?.resume()
        enteredWaiter = nil
        if opened { return }
        await withCheckedContinuation { release = $0 }
    }

    /// Returns once a send is suspended at the gate.
    func waitUntilEntered() async {
        if entered { return }
        await withCheckedContinuation { enteredWaiter = $0 }
    }

    func open() {
        opened = true
        release?.resume()
        release = nil
    }

    func send(state: StateSnapshot) async throws {}
    func send(result: CommandResult) async throws {}
    func pullCommands() async throws -> [CommandEnvelope] { [] }
}

/// A settable clock for deterministic timestamps.
final class TestClock: @unchecked Sendable {
    private let lock = NSLock()
    private var value: Double

    init(_ start: Double) { value = start }

    var now: Double {
        lock.lock()
        defer { lock.unlock() }
        return value
    }

    func set(_ newValue: Double) {
        lock.lock()
        value = newValue
        lock.unlock()
    }
}

enum Fixtures {
    static func record(_ message: String, ts: Double = 1000.5, fields: [String: String] = [:]) -> LogRecord {
        LogRecord(ts: ts, level: "info", category: "test", message: message, fields: fields)
    }
}
