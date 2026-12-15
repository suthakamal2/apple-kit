import XCTest
@testable import DebugBridgeCore

// MARK: - SendableBox

/// A reference-type box for capturing mutable state in @Sendable closures under
/// Swift 6 strict concurrency. Tests are single-threaded by design; the box is
/// purely a concurrency annotation workaround, not a synchronisation primitive.
private final class SendableBox<T>: @unchecked Sendable {
    var value: T
    init(_ value: T) { self.value = value }
}

// MARK: - FakeTransport

/// In-memory transport that records every call. Thread-safe via actor isolation.
private actor FakeTransport: DebugTransport {
    var sentRecords: [[LogRecord]] = []
    var sentStates: [StateSnapshot] = []
    var sentResults: [CommandResult] = []
    var pendingCommands: [CommandEnvelope] = []
    var shouldThrowOnSend = false

    func send(records: [LogRecord]) async throws {
        if shouldThrowOnSend { throw FakeError.sendFailed }
        sentRecords.append(records)
    }
    func send(state: StateSnapshot) async throws {
        if shouldThrowOnSend { throw FakeError.sendFailed }
        sentStates.append(state)
    }
    func send(result: CommandResult) async throws {
        sentResults.append(result)
    }
    func pullCommands() async throws -> [CommandEnvelope] {
        return pendingCommands
    }

    // Accessors for test inspection
    func allSentRecords() -> [[LogRecord]] { sentRecords }
    func allSentStates() -> [StateSnapshot] { sentStates }
    func allSentResults() -> [CommandResult] { sentResults }
    func setShouldThrow(_ value: Bool) { shouldThrowOnSend = value }
}

private enum FakeError: Error {
    case sendFailed
}

// MARK: - RingBufferTests

final class RingBufferTests: XCTestCase {

    func testAppendBelowCapacityPreservesOrder() {
        var buf = RingBuffer<Int>(capacity: 5)
        buf.append(1)
        buf.append(2)
        buf.append(3)
        XCTAssertEqual(buf.snapshot(), [1, 2, 3])
        XCTAssertEqual(buf.count, 3)
        XCTAssertFalse(buf.isEmpty)
    }

    func testFillToCapacity() {
        var buf = RingBuffer<Int>(capacity: 3)
        buf.append(10)
        buf.append(20)
        buf.append(30)
        XCTAssertEqual(buf.count, 3)
        XCTAssertEqual(buf.snapshot(), [10, 20, 30])
    }

    func testEvictionDropsOldest() {
        var buf = RingBuffer<Int>(capacity: 3)
        buf.append(1)
        buf.append(2)
        buf.append(3)
        buf.append(4)   // evicts 1
        XCTAssertEqual(buf.snapshot(), [2, 3, 4])
        XCTAssertEqual(buf.count, 3)
    }

    func testMultipleEvictions() {
        var buf = RingBuffer<String>(capacity: 2)
        buf.append("a")
        buf.append("b")
        buf.append("c")   // evicts "a"
        buf.append("d")   // evicts "b"
        XCTAssertEqual(buf.snapshot(), ["c", "d"])
    }

    func testIsEmptyOnFreshBuffer() {
        let buf = RingBuffer<Int>(capacity: 4)
        XCTAssertTrue(buf.isEmpty)
        XCTAssertEqual(buf.count, 0)
        XCTAssertEqual(buf.snapshot(), [])
    }

    func testClearRemovesAll() {
        var buf = RingBuffer<Int>(capacity: 4)
        buf.append(1)
        buf.append(2)
        buf.clear()
        XCTAssertTrue(buf.isEmpty)
        XCTAssertEqual(buf.snapshot(), [])
    }

    func testClearThenAppendWorks() {
        var buf = RingBuffer<Int>(capacity: 3)
        buf.append(1)
        buf.append(2)
        buf.clear()
        buf.append(99)
        XCTAssertEqual(buf.snapshot(), [99])
        XCTAssertEqual(buf.count, 1)
    }

    func testSnapshotDoesNotMutate() {
        var buf = RingBuffer<Int>(capacity: 3)
        buf.append(5)
        let snap1 = buf.snapshot()
        buf.append(6)
        let snap2 = buf.snapshot()
        XCTAssertEqual(snap1, [5])
        XCTAssertEqual(snap2, [5, 6])
    }

    func testCapacityOne() {
        var buf = RingBuffer<Int>(capacity: 1)
        buf.append(1)
        buf.append(2)
        buf.append(3)
        XCTAssertEqual(buf.snapshot(), [3])
        XCTAssertEqual(buf.count, 1)
    }

    func testOrderingWithManyEvictions() {
        var buf = RingBuffer<Int>(capacity: 4)
        for i in 1...10 {
            buf.append(i)
        }
        // After 10 appends into capacity-4: should hold [7, 8, 9, 10]
        XCTAssertEqual(buf.snapshot(), [7, 8, 9, 10])
    }
}

// MARK: - LogRecordTests

final class LogRecordTests: XCTestCase {

    private func makeRecord(ts: Double = 1.0, category: String = "net", message: String = "hello") -> LogRecord {
        LogRecord(ts: ts, level: "info", category: category, message: message)
    }

    func testDedupKeyIsDeterministic() {
        let r = makeRecord()
        XCTAssertEqual(r.dedupKey, r.dedupKey)
    }

    func testSameInputsSameKey() {
        let r1 = makeRecord(ts: 100.5, category: "auth", message: "login")
        let r2 = makeRecord(ts: 100.5, category: "auth", message: "login")
        XCTAssertEqual(r1.dedupKey, r2.dedupKey)
    }

    func testDifferentTsDifferentKey() {
        let r1 = makeRecord(ts: 1.0)
        let r2 = makeRecord(ts: 2.0)
        XCTAssertNotEqual(r1.dedupKey, r2.dedupKey)
    }

    func testDifferentCategoryDifferentKey() {
        let r1 = makeRecord(category: "net")
        let r2 = makeRecord(category: "db")
        XCTAssertNotEqual(r1.dedupKey, r2.dedupKey)
    }

    func testDifferentMessageDifferentKey() {
        let r1 = makeRecord(message: "connected")
        let r2 = makeRecord(message: "disconnected")
        XCTAssertNotEqual(r1.dedupKey, r2.dedupKey)
    }

    func testFieldsDoNotAffectKey() {
        // The dedup key deliberately does NOT include fields — only (ts, category, message).
        let r1 = makeRecord()
        let r2 = LogRecord(ts: r1.ts, level: r1.level, category: r1.category, message: r1.message, fields: ["extra": "value"])
        XCTAssertEqual(r1.dedupKey, r2.dedupKey)
    }

    func testEquatable() {
        let r = makeRecord()
        XCTAssertEqual(r, r)
        XCTAssertNotEqual(r, makeRecord(message: "other"))
    }

    func testCodableRoundTrip() throws {
        let original = LogRecord(ts: 1_718_000_000.5, level: "error", category: "sync", message: "timeout", fields: ["retries": "3"])
        let data = try JSONEncoder().encode(original)
        let decoded = try JSONDecoder().decode(LogRecord.self, from: data)
        XCTAssertEqual(original, decoded)
    }
}

// MARK: - StateSnapshotTests

final class StateSnapshotTests: XCTestCase {

    private func makeSnapshot(config: [String: String]) -> StateSnapshot {
        StateSnapshot(
            deviceId: "dev-001",
            appVersion: "1.0.0",
            buildSha: "abc123",
            ts: 1_718_000_000.0,
            config: config,
            syncWatermarks: ["health": 1_717_000_000.0],
            lastErrors: ["disk full"]
        )
    }

    func testRedactedStripsTokenKey() {
        let snap = makeSnapshot(config: ["apiToken": "secret-value", "theme": "dark"])
        let safe = snap.redacted()
        XCTAssertEqual(safe.config["apiToken"], "<redacted>")
        XCTAssertEqual(safe.config["theme"], "dark")
    }

    func testRedactedStripsSecretKey() {
        let snap = makeSnapshot(config: ["clientSecret": "abc", "locale": "en"])
        let safe = snap.redacted()
        XCTAssertEqual(safe.config["clientSecret"], "<redacted>")
        XCTAssertEqual(safe.config["locale"], "en")
    }

    func testRedactedStripsKeySubstring() {
        let snap = makeSnapshot(config: ["api_key": "xyz", "retryCount": "3"])
        let safe = snap.redacted()
        XCTAssertEqual(safe.config["api_key"], "<redacted>")
        XCTAssertEqual(safe.config["retryCount"], "3")
    }

    func testRedactedStripsPasswordKey() {
        let snap = makeSnapshot(config: ["db_password": "hunter2", "host": "localhost"])
        let safe = snap.redacted()
        XCTAssertEqual(safe.config["db_password"], "<redacted>")
        XCTAssertEqual(safe.config["host"], "localhost")
    }

    func testRedactedStripsAuthorizationKey() {
        let snap = makeSnapshot(config: ["Authorization": "Bearer tok", "version": "2"])
        let safe = snap.redacted()
        XCTAssertEqual(safe.config["Authorization"], "<redacted>")
        XCTAssertEqual(safe.config["version"], "2")
    }

    func testRedactedCaseInsensitive() {
        let snap = makeSnapshot(config: ["API_TOKEN": "secret", "label": "prod"])
        let safe = snap.redacted()
        XCTAssertEqual(safe.config["API_TOKEN"], "<redacted>")
        XCTAssertEqual(safe.config["label"], "prod")
    }

    func testRedactedPreservesNonSecretFields() {
        let snap = makeSnapshot(config: ["debug": "true", "theme": "light", "locale": "en-AU"])
        let safe = snap.redacted()
        XCTAssertEqual(safe.config["debug"], "true")
        XCTAssertEqual(safe.config["theme"], "light")
        XCTAssertEqual(safe.config["locale"], "en-AU")
    }

    func testNonConfigFieldsAreUnchanged() {
        let snap = makeSnapshot(config: [:])
        let safe = snap.redacted()
        XCTAssertEqual(safe.deviceId, snap.deviceId)
        XCTAssertEqual(safe.appVersion, snap.appVersion)
        XCTAssertEqual(safe.buildSha, snap.buildSha)
        XCTAssertEqual(safe.ts, snap.ts)
        XCTAssertEqual(safe.syncWatermarks, snap.syncWatermarks)
        XCTAssertEqual(safe.lastErrors, snap.lastErrors)
    }

    func testCodableRoundTrip() throws {
        let snap = makeSnapshot(config: ["debug": "true"])
        let data = try JSONEncoder().encode(snap)
        let decoded = try JSONDecoder().decode(StateSnapshot.self, from: data)
        XCTAssertEqual(decoded.deviceId, snap.deviceId)
        XCTAssertEqual(decoded.config, snap.config)
        XCTAssertEqual(decoded.syncWatermarks, snap.syncWatermarks)
    }
}

// MARK: - DebugCommandCodableTests

final class DebugCommandCodableTests: XCTestCase {

    private let encoder = JSONEncoder()
    private let decoder = JSONDecoder()

    private func roundTrip(_ command: DebugCommand) throws -> DebugCommand {
        let data = try encoder.encode(command)
        return try decoder.decode(DebugCommand.self, from: data)
    }

    // Helper: decode a command from a JSON literal string.
    private func decodeJSON(_ json: String) throws -> DebugCommand {
        try decoder.decode(DebugCommand.self, from: Data(json.utf8))
    }

    // Helper: encode to JSON string.
    private func encodeJSON(_ command: DebugCommand) throws -> String {
        String(data: try encoder.encode(command), encoding: .utf8) ?? ""
    }

    func testPingRoundTrip() throws {
        XCTAssertEqual(try roundTrip(.ping), .ping)
    }

    func testDumpLogsRoundTrip() throws {
        XCTAssertEqual(try roundTrip(.dumpLogs), .dumpLogs)
    }

    func testSnapshotStateRoundTrip() throws {
        XCTAssertEqual(try roundTrip(.snapshotState), .snapshotState)
    }

    func testTriggerSyncWithDomainRoundTrip() throws {
        XCTAssertEqual(try roundTrip(.triggerSync(domain: "health")), .triggerSync(domain: "health"))
    }

    func testTriggerSyncNilDomainRoundTrip() throws {
        XCTAssertEqual(try roundTrip(.triggerSync(domain: nil)), .triggerSync(domain: nil))
    }

    func testSetFlagRoundTrip() throws {
        XCTAssertEqual(try roundTrip(.setFlag(name: "verbose", value: true)), .setFlag(name: "verbose", value: true))
        XCTAssertEqual(try roundTrip(.setFlag(name: "verbose", value: false)), .setFlag(name: "verbose", value: false))
    }

    // --- Discriminator shapes (the exact JSON the backend sends) ---

    func testPingDiscriminator() throws {
        let cmd = try decodeJSON(#"{"type":"ping"}"#)
        XCTAssertEqual(cmd, .ping)
    }

    func testDumpLogsDiscriminator() throws {
        let cmd = try decodeJSON(#"{"type":"dump_logs"}"#)
        XCTAssertEqual(cmd, .dumpLogs)
    }

    func testSnapshotStateDiscriminator() throws {
        let cmd = try decodeJSON(#"{"type":"snapshot_state"}"#)
        XCTAssertEqual(cmd, .snapshotState)
    }

    func testTriggerSyncWithDomainDiscriminator() throws {
        let cmd = try decodeJSON(#"{"type":"trigger_sync","domain":"health"}"#)
        XCTAssertEqual(cmd, .triggerSync(domain: "health"))
    }

    func testTriggerSyncNoDomainDiscriminator() throws {
        let cmd = try decodeJSON(#"{"type":"trigger_sync"}"#)
        XCTAssertEqual(cmd, .triggerSync(domain: nil))
    }

    func testSetFlagDiscriminator() throws {
        let cmd = try decodeJSON(#"{"type":"set_flag","name":"x","value":true}"#)
        XCTAssertEqual(cmd, .setFlag(name: "x", value: true))
    }

    // --- Encode produces expected type strings ---

    func testPingEncodesCorrectType() throws {
        let json = try encodeJSON(.ping)
        XCTAssertTrue(json.contains("\"type\":\"ping\"") || json.contains("\"type\" : \"ping\""), json)
    }

    func testDumpLogsEncodesCorrectType() throws {
        let json = try encodeJSON(.dumpLogs)
        XCTAssertTrue(json.contains("dump_logs"), json)
    }

    func testTriggerSyncEncodesCorrectType() throws {
        let json = try encodeJSON(.triggerSync(domain: "health"))
        XCTAssertTrue(json.contains("trigger_sync"), json)
        XCTAssertTrue(json.contains("health"), json)
    }

    func testSetFlagEncodesCorrectType() throws {
        let json = try encodeJSON(.setFlag(name: "myFlag", value: false))
        XCTAssertTrue(json.contains("set_flag"), json)
        XCTAssertTrue(json.contains("myFlag"), json)
    }
}

// MARK: - DebugBridgeTests

final class DebugBridgeTests: XCTestCase {

    // MARK: record + flush

    func testFlushSendsBufferedRecordsAndClears() async throws {
        let bridge = DebugBridge(capacity: 10)
        let transport = FakeTransport()

        await bridge.record(level: "info", category: "test", message: "msg1")
        await bridge.record(level: "warn", category: "test", message: "msg2")
        try await bridge.flush(using: transport)

        let batches = await transport.allSentRecords()
        XCTAssertEqual(batches.count, 1)
        XCTAssertEqual(batches[0].count, 2)
        XCTAssertEqual(batches[0][0].message, "msg1")
        XCTAssertEqual(batches[0][1].message, "msg2")

        // Buffer should be empty after flush.
        let transport2 = FakeTransport()
        try await bridge.flush(using: transport2)
        let batches2 = await transport2.allSentRecords()
        XCTAssertEqual(batches2.count, 0)   // nothing to send
    }

    func testFlushOnEmptyBufferDoesNotCallTransport() async throws {
        let bridge = DebugBridge(capacity: 5)
        let transport = FakeTransport()
        try await bridge.flush(using: transport)
        let batches = await transport.allSentRecords()
        XCTAssertEqual(batches.count, 0)
    }

    func testFlushErrorPreservesBuffer() async throws {
        let bridge = DebugBridge(capacity: 5)
        let transport = FakeTransport()
        await transport.setShouldThrow(true)

        await bridge.record(level: "error", category: "net", message: "timeout")

        do {
            try await bridge.flush(using: transport)
            XCTFail("expected flush to throw")
        } catch {
            // Expected.
        }

        // Records should still be in the buffer.
        await transport.setShouldThrow(false)
        try await bridge.flush(using: transport)
        let batches = await transport.allSentRecords()
        XCTAssertEqual(batches.count, 1)
        XCTAssertEqual(batches[0].count, 1)
        XCTAssertEqual(batches[0][0].message, "timeout")
    }

    func testRingBufferEvictionInBridge() async throws {
        let bridge = DebugBridge(capacity: 3)
        let transport = FakeTransport()

        await bridge.record(level: "info", category: "a", message: "old1")
        await bridge.record(level: "info", category: "a", message: "old2")
        await bridge.record(level: "info", category: "a", message: "old3")
        await bridge.record(level: "info", category: "a", message: "new4")  // evicts old1

        try await bridge.flush(using: transport)
        let batches = await transport.allSentRecords()
        XCTAssertEqual(batches[0].map { $0.message }, ["old2", "old3", "new4"])
    }

    // MARK: handle — ping

    func testHandlePingReturnsOk() async {
        let bridge = DebugBridge()
        let transport = FakeTransport()
        let envelope = CommandEnvelope(id: "ping-1", command: .ping)

        let result = await bridge.handle(
            envelope,
            using: transport,
            stateProvider: { makeSnapshot() },
            syncTrigger: { _ in true },
            flagSetter: { _, _ in }
        )
        XCTAssertEqual(result.id, "ping-1")
        XCTAssertTrue(result.ok)
        XCTAssertEqual(result.detail, "pong")
    }

    // MARK: handle — dumpLogs

    func testHandleDumpLogsSendsBufferContents() async {
        let bridge = DebugBridge()
        let transport = FakeTransport()

        await bridge.record(level: "debug", category: "test", message: "hello")
        let envelope = CommandEnvelope(id: "dump-1", command: .dumpLogs)

        let result = await bridge.handle(
            envelope,
            using: transport,
            stateProvider: { makeSnapshot() },
            syncTrigger: { _ in true },
            flagSetter: { _, _ in }
        )
        XCTAssertTrue(result.ok)
        let batches = await transport.allSentRecords()
        XCTAssertEqual(batches.count, 1)
        XCTAssertEqual(batches[0].count, 1)
        XCTAssertEqual(batches[0][0].message, "hello")
    }

    // MARK: handle — snapshotState

    func testHandleSnapshotStateSendsSnapshot() async {
        let bridge = DebugBridge()
        let transport = FakeTransport()
        let snapshot = makeSnapshot(appVersion: "2.0.0")
        let envelope = CommandEnvelope(id: "snap-1", command: .snapshotState)

        let result = await bridge.handle(
            envelope,
            using: transport,
            stateProvider: { snapshot },
            syncTrigger: { _ in true },
            flagSetter: { _, _ in }
        )
        XCTAssertTrue(result.ok)
        let states = await transport.allSentStates()
        XCTAssertEqual(states.count, 1)
        XCTAssertEqual(states[0].appVersion, "2.0.0")
    }

    // MARK: handle — triggerSync

    func testHandleTriggerSyncSuccess() async {
        let bridge = DebugBridge()
        let transport = FakeTransport()
        let envelope = CommandEnvelope(id: "sync-1", command: .triggerSync(domain: "calendar"))

        let result = await bridge.handle(
            envelope,
            using: transport,
            stateProvider: { makeSnapshot() },
            syncTrigger: { _ in true },
            flagSetter: { _, _ in }
        )
        XCTAssertTrue(result.ok)
        XCTAssertEqual(result.id, "sync-1")
    }

    func testHandleTriggerSyncFailure() async {
        let bridge = DebugBridge()
        let transport = FakeTransport()
        let envelope = CommandEnvelope(id: "sync-2", command: .triggerSync(domain: "health"))

        let result = await bridge.handle(
            envelope,
            using: transport,
            stateProvider: { makeSnapshot() },
            syncTrigger: { _ in false },
            flagSetter: { _, _ in }
        )
        XCTAssertFalse(result.ok)
    }

    func testHandleTriggerSyncNilDomain() async {
        let bridge = DebugBridge()
        let transport = FakeTransport()
        let envelope = CommandEnvelope(id: "sync-3", command: .triggerSync(domain: nil))

        let capturedDomain = SendableBox<String?>("sentinel")
        let result = await bridge.handle(
            envelope,
            using: transport,
            stateProvider: { makeSnapshot() },
            syncTrigger: { domain in capturedDomain.value = domain; return true },
            flagSetter: { _, _ in }
        )
        XCTAssertTrue(result.ok)
        XCTAssertNil(capturedDomain.value)
    }

    // MARK: handle — setFlag

    func testHandleSetFlagCallsFlagSetter() async {
        let bridge = DebugBridge()
        let transport = FakeTransport()
        let envelope = CommandEnvelope(id: "flag-1", command: .setFlag(name: "verbose", value: true))

        let capturedName = SendableBox("")
        let capturedValue = SendableBox(false)
        let result = await bridge.handle(
            envelope,
            using: transport,
            stateProvider: { makeSnapshot() },
            syncTrigger: { _ in true },
            flagSetter: { name, value in capturedName.value = name; capturedValue.value = value }
        )
        XCTAssertTrue(result.ok)
        XCTAssertEqual(capturedName.value, "verbose")
        XCTAssertTrue(capturedValue.value)
    }

    func testHandleSetFlagFalse() async {
        let bridge = DebugBridge()
        let transport = FakeTransport()
        let envelope = CommandEnvelope(id: "flag-2", command: .setFlag(name: "debug", value: false))

        let capturedValue = SendableBox(true)
        _ = await bridge.handle(
            envelope,
            using: transport,
            stateProvider: { makeSnapshot() },
            syncTrigger: { _ in true },
            flagSetter: { _, v in capturedValue.value = v }
        )
        XCTAssertFalse(capturedValue.value)
    }
}

// MARK: - Helpers

private func makeSnapshot(appVersion: String = "1.0.0") -> StateSnapshot {
    StateSnapshot(
        deviceId: "test-device",
        appVersion: appVersion,
        buildSha: nil,
        ts: 1_718_000_000.0
    )
}

// MARK: - AuthBackoff

final class AuthBackoffTests: XCTestCase {
    func testSteadyStateKeepsBaseDelay() {
        var b = AuthBackoff(base: 20, cap: 1800, threshold: 3)
        XCTAssertEqual(b.delay, 20)
        b.recordAuthFailure(); b.recordAuthFailure()
        XCTAssertFalse(b.needsRepair)
        XCTAssertEqual(b.delay, 20)
    }

    func testBacksOffAfterThresholdAndCaps() {
        var b = AuthBackoff(base: 20, cap: 1800, threshold: 3)
        for _ in 0..<3 { b.recordAuthFailure() }
        XCTAssertTrue(b.needsRepair)
        XCTAssertEqual(b.delay, 40)
        b.recordAuthFailure()
        XCTAssertEqual(b.delay, 80)
        for _ in 0..<100 { b.recordAuthFailure() }
        XCTAssertEqual(b.delay, 1800)
    }

    func testSuccessResets() {
        var b = AuthBackoff()
        for _ in 0..<10 { b.recordAuthFailure() }
        XCTAssertTrue(b.needsRepair)
        b.recordSuccess()
        XCTAssertFalse(b.needsRepair)
        XCTAssertEqual(b.delay, 20)
    }
}

public struct FrameDecoder {
    private var buffer = Data()
    private let delimiter: Data

    public init(delimiter: Data = Data([0x0A])) {
        self.delimiter = delimiter
    }

    public mutating func feed(_ chunk: Data) -> [Data] {
        buffer.append(chunk)
        var frames = [Data]()
        while let range = buffer.range(of: delimiter) {
            let frame = buffer.subdata(in: 0..<range.lowerBound)
            frames.append(frame)
            buffer.removeSubrange(0..<range.upperBound)
        }
        return frames
    }

    public mutating func recoverTruncated() -> Data? {
        guard !buffer.isEmpty else { return nil }
        let frame = buffer
        buffer.removeAll()
        return frame
    }
}

final class TruncatedFrameRecoveryTests: XCTestCase {
    func testNormalFraming() {
        var decoder = FrameDecoder(delimiter: Data([0x0A]))
        let chunk1 = Data("frame1\nfra".utf8)
        let chunk2 = Data("me2\n".utf8)

        let frames1 = decoder.feed(chunk1)
        XCTAssertEqual(frames1.count, 1)
        XCTAssertEqual(String(data: frames1[0], encoding: .utf8), "frame1")

        let frames2 = decoder.feed(chunk2)
        XCTAssertEqual(frames2.count, 1)
        XCTAssertEqual(String(data: frames2[0], encoding: .utf8), "frame2")
    }

    func testTruncatedFrameRecovery() {
        var decoder = FrameDecoder(delimiter: Data([0x0A]))
        let chunk = Data("frame1\nincomplete_frame".utf8)

        let frames = decoder.feed(chunk)
        XCTAssertEqual(frames.count, 1)
        XCTAssertEqual(String(data: frames[0], encoding: .utf8), "frame1")

        let recovered = decoder.recoverTruncated()
        XCTAssertNotNil(recovered)
        XCTAssertEqual(String(data: recovered!, encoding: .utf8), "incomplete_frame")

        XCTAssertNil(decoder.recoverTruncated())
    }
}
