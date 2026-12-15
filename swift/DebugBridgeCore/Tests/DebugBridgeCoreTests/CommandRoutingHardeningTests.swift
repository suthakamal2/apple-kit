import XCTest
import Foundation
@testable import DebugBridgeCore

final class CommandRoutingHardeningTests: XCTestCase, @unchecked Sendable {

    // Fake transport for testing
    final class FakeTransport: DebugTransport, @unchecked Sendable {
        var sentRecords: [[LogRecord]] = []
        var sentStates: [StateSnapshot] = []
        var sentResults: [CommandResult] = []

        var shouldThrowSendRecords = false
        var shouldThrowSendState = false

        func send(records: [LogRecord]) async throws {
            if shouldThrowSendRecords { throw URLError(.notConnectedToInternet) }
            sentRecords.append(records)
        }
        func send(state: StateSnapshot) async throws {
            if shouldThrowSendState { throw URLError(.notConnectedToInternet) }
            sentStates.append(state)
        }
        func send(result: CommandResult) async throws {
            sentResults.append(result)
        }
        func pullCommands() async throws -> [CommandEnvelope] { return [] }
    }

    private func createDummyState() -> StateSnapshot {
        return StateSnapshot(
            deviceId: "test-device",
            appVersion: "1.0",
            ts: 12345.0,
            config: [
                "safe": "value1",
                "secret_key": "123456"
            ]
        )
    }

    func testPingCommand() async {
        let bridge = DebugBridge()
        let transport = FakeTransport()

        let envelope = CommandEnvelope(id: "ping-123", command: .ping)

        let result = await bridge.handle(
            envelope,
            using: transport,
            stateProvider: { self.createDummyState() },
            syncTrigger: { _ in true },
            flagSetter: { _, _ in }
        )

        XCTAssertEqual(result.id, "ping-123")
        XCTAssertTrue(result.ok)
        XCTAssertEqual(result.detail, "pong")
    }

    func testDumpLogsCommandSuccess() async {
        // Test RingBuffer capacity enforcement
        let bridge = DebugBridge(capacity: 2)
        let transport = FakeTransport()

        await bridge.record(level: "info", category: "test", message: "msg 1")
        await bridge.record(level: "info", category: "test", message: "msg 2")
        await bridge.record(level: "info", category: "test", message: "msg 3")

        let envelope = CommandEnvelope(id: "dump-123", command: .dumpLogs)
        let result = await bridge.handle(
            envelope,
            using: transport,
            stateProvider: { self.createDummyState() },
            syncTrigger: { _ in true },
            flagSetter: { _, _ in }
        )

        XCTAssertEqual(result.id, "dump-123")
        XCTAssertTrue(result.ok)
        XCTAssertEqual(result.detail, "2 records sent")
        XCTAssertEqual(transport.sentRecords.count, 1)
        XCTAssertEqual(transport.sentRecords.first?.count, 2)
        XCTAssertEqual(transport.sentRecords.first?[0].message, "msg 2")
        XCTAssertEqual(transport.sentRecords.first?[1].message, "msg 3")
    }

    func testDumpLogsCommandFailure() async {
        let bridge = DebugBridge()
        let transport = FakeTransport()
        transport.shouldThrowSendRecords = true

        await bridge.record(level: "info", category: "test", message: "msg 1")

        let envelope = CommandEnvelope(id: "dump-123", command: .dumpLogs)
        let result = await bridge.handle(
            envelope,
            using: transport,
            stateProvider: { self.createDummyState() },
            syncTrigger: { _ in true },
            flagSetter: { _, _ in }
        )

        XCTAssertEqual(result.id, "dump-123")
        XCTAssertFalse(result.ok)
        XCTAssertNotNil(result.detail) // Error message
        XCTAssertTrue(transport.sentRecords.isEmpty)
    }

    func testSnapshotStateCommandSuccess() async {
        let bridge = DebugBridge()
        let transport = FakeTransport()

        let envelope = CommandEnvelope(id: "snap-123", command: .snapshotState)
        let state = createDummyState().redacted()

        let result = await bridge.handle(
            envelope,
            using: transport,
            stateProvider: { state },
            syncTrigger: { _ in true },
            flagSetter: { _, _ in }
        )

        XCTAssertEqual(result.id, "snap-123")
        XCTAssertTrue(result.ok)
        XCTAssertNil(result.detail)
        XCTAssertEqual(transport.sentStates.count, 1)
        XCTAssertEqual(transport.sentStates.first?.deviceId, "test-device")
        XCTAssertEqual(transport.sentStates.first?.config["secret_key"], "<redacted>")
        XCTAssertEqual(transport.sentStates.first?.config["safe"], "value1")
    }

    func testSnapshotStateCommandFailure() async {
        let bridge = DebugBridge()
        let transport = FakeTransport()
        transport.shouldThrowSendState = true

        let envelope = CommandEnvelope(id: "snap-123", command: .snapshotState)

        let result = await bridge.handle(
            envelope,
            using: transport,
            stateProvider: { self.createDummyState() },
            syncTrigger: { _ in true },
            flagSetter: { _, _ in }
        )

        XCTAssertEqual(result.id, "snap-123")
        XCTAssertFalse(result.ok)
        XCTAssertNotNil(result.detail)
        XCTAssertTrue(transport.sentStates.isEmpty)
    }

    func testTriggerSyncCommandSuccess() async {
        let bridge = DebugBridge()
        let transport = FakeTransport()

        let envelope = CommandEnvelope(id: "sync-123", command: .triggerSync(domain: "health"))

        let result = await bridge.handle(
            envelope,
            using: transport,
            stateProvider: { self.createDummyState() },
            syncTrigger: { domain in
                XCTAssertEqual(domain, "health")
                return true
            },
            flagSetter: { _, _ in }
        )

        XCTAssertEqual(result.id, "sync-123")
        XCTAssertTrue(result.ok)
        XCTAssertNil(result.detail)
    }

    func testTriggerSyncCommandFailure() async {
        let bridge = DebugBridge()
        let transport = FakeTransport()

        let envelope = CommandEnvelope(id: "sync-123", command: .triggerSync(domain: "health"))

        let result = await bridge.handle(
            envelope,
            using: transport,
            stateProvider: { self.createDummyState() },
            syncTrigger: { _ in return false },
            flagSetter: { _, _ in }
        )

        XCTAssertEqual(result.id, "sync-123")
        XCTAssertFalse(result.ok)
        XCTAssertEqual(result.detail, "sync failed for domain: health")
    }

    final class FlagState: @unchecked Sendable {
        var called = false
    }

    func testSetFlagCommand() async {
        let bridge = DebugBridge()
        let transport = FakeTransport()

        let envelope = CommandEnvelope(id: "flag-123", command: .setFlag(name: "verbose", value: true))

        let flagState = FlagState()
        let result = await bridge.handle(
            envelope,
            using: transport,
            stateProvider: { self.createDummyState() },
            syncTrigger: { _ in true },
            flagSetter: { name, value in
                XCTAssertEqual(name, "verbose")
                XCTAssertTrue(value)
                flagState.called = true
            }
        )

        XCTAssertEqual(result.id, "flag-123")
        XCTAssertTrue(result.ok)
        XCTAssertEqual(result.detail, "verbose = true")
        XCTAssertTrue(flagState.called)
    }

    func testMalformedJSONDecoderRecovery() async throws {
        // Just verify we can decode proper and throw on malformed correctly
        let jsonStr = """
        {
            "id": "1",
            "command": { "type": "ping" }
        }
        """
        let data = jsonStr.data(using: .utf8)!
        let decoder = JSONDecoder()

        let env = try decoder.decode(CommandEnvelope.self, from: data)
        XCTAssertEqual(env.id, "1")
        XCTAssertEqual(env.command, .ping)

        let malformedStr = """
        {
            "id": "1",
            "command": { "type": "unknown_type" }
        }
        """
        XCTAssertThrowsError(try decoder.decode(CommandEnvelope.self, from: malformedStr.data(using: .utf8)!))
    }
}
