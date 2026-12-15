import XCTest
@testable import DebugBridgeCore

/// Regression tests for two pre-existing gaps in state-snapshot redaction.
final class SnapshotRedactionTests: XCTestCase {

    /// `StateSnapshot.redacted()` is documented as the second safety pass, but
    /// `handle(.snapshotState)` sent whatever the provider returned.
    func testSnapshotStateCommandAppliesTheRedactionPass() async {
        let bridge = DebugBridge()
        let transport = RecordingStateTransport()
        let snapshot = StateSnapshot(
            deviceId: "dev", appVersion: "1.0", ts: 1, config: ["apiToken": "abc123", "theme": "dark"]
        )
        let result = await bridge.handle(
            CommandEnvelope(id: "s", command: .snapshotState), using: transport,
            stateProvider: { snapshot }, syncTrigger: { _ in true }, flagSetter: { _, _ in }
        )
        XCTAssertTrue(result.ok)
        let sent = await transport.states
        XCTAssertEqual(sent.first?.config["apiToken"], "<redacted>")
        XCTAssertEqual(sent.first?.config["theme"], "dark")
    }

    /// `redacted()` checked config key names only: free-text `lastErrors` (where
    /// server error bodies land) and config values left the device untouched,
    /// and `cookie`/`passwd`/`sig`/`x-amz-*` keys were not recognised.
    func testRedactedScrubsFreeTextAndAllSensitiveKeyNames() {
        let snapshot = StateSnapshot(
            deviceId: "dev", appVersion: "1.0", ts: 1,
            config: [
                "endpoint": "https://svc:pw@h/x?token=abc", "sessionCookie": "c00kie", "db_passwd": "p",
                "x-amz-security": "s", "theme": "dark",
            ],
            lastErrors: ["401 from https://h/x?token=abc: Bearer xyz.123", "disk full"]
        )
        let safe = snapshot.redacted()
        XCTAssertEqual(safe.config["endpoint"], "https://[redacted]@h/x?[redacted]")
        XCTAssertEqual(safe.config["sessionCookie"], "<redacted>")
        XCTAssertEqual(safe.config["db_passwd"], "<redacted>")
        XCTAssertEqual(safe.config["x-amz-security"], "<redacted>")
        XCTAssertEqual(safe.config["theme"], "dark")
        XCTAssertEqual(safe.lastErrors, ["401 from https://h/x?[redacted] Bearer [redacted]", "disk full"])
    }
}

private actor RecordingStateTransport: DebugTransport {
    private(set) var states: [StateSnapshot] = []
    func send(records: [LogRecord]) async throws {}
    func send(state: StateSnapshot) async throws { states.append(state) }
    func send(result: CommandResult) async throws {}
    func pullCommands() async throws -> [CommandEnvelope] { [] }
}
