import XCTest
@testable import DebugBridgeCore

final class DebugBridgeTelemetryTests: XCTestCase {

    private func lifecycle(_ records: [LogRecord]) -> [String] {
        records.filter { $0.category == "lifecycle" }.map(\.message)
    }

    // MARK: - Capture

    func testReservedFieldsAreStamped() async {
        let journal = LogJournal(storage: MemoryStorage())
        let bridge = Fixtures.bridge(journal)
        await bridge.record(level: "info", category: "net", message: "hello", fields: ["k": "v"])
        let stored = await journal.pending(limit: 10)
        XCTAssertEqual(stored.count, 1)
        XCTAssertEqual(stored[0].record.fields, [
            "k": "v", "b": "212", "v": "1.4.0", "sha": "3dcf4e655dda", "plat": "ios", "sid": "a1b2c3d4", "seq": "1",
        ])
        XCTAssertEqual(stored[0].record.ts, 1000)
        XCTAssertEqual(stored[0].record.explicitDedupKey, "a1b2c3d4-1")
        XCTAssertNil(Fixtures.record("no reserved fields").explicitDedupKey)
    }

    func testCallerFieldsNamedLikeReservedKeysMoveToXPrefix() async {
        let journal = LogJournal(storage: MemoryStorage())
        let bridge = Fixtures.bridge(journal)
        await bridge.record(level: "info", category: "c", message: "m", fields: [
            "seq": "caller-seq", "sid": "caller-sid", "b": "caller-b", "dropped": "9", "x_seq": "kept",
        ])
        let fields = await journal.pending(limit: 1).first?.record.fields ?? [:]
        XCTAssertEqual(fields["seq"], "1")
        XCTAssertEqual(fields["sid"], "a1b2c3d4")
        XCTAssertEqual(fields["b"], "212")
        XCTAssertNil(fields["dropped"])
        XCTAssertEqual(fields["x_seq"], "kept")
        XCTAssertEqual(fields["x_x_seq"], "caller-seq")
        XCTAssertEqual(fields["x_sid"], "caller-sid")
        XCTAssertEqual(fields["x_b"], "caller-b")
        XCTAssertEqual(fields["x_dropped"], "9")
    }

    func testRedactionHappensBeforeAnythingIsStored() async throws {
        let storage = MemoryStorage()
        let journal = LogJournal(storage: storage)
        let bridge = Fixtures.bridge(journal)
        await bridge.record(level: "error", category: "auth", message: "401 with Bearer abc.def-123", fields: [
            "password": "hunter2", "url": "https://u:p@h/x?token=xyz789",
        ])
        let first = await journal.pending(limit: 1).first?.record
        let stored = try XCTUnwrap(first)
        XCTAssertEqual(stored.message, "401 with Bearer [redacted]")
        XCTAssertEqual(stored.fields["password"], "[redacted]")
        XCTAssertEqual(stored.fields["url"], "https://[redacted]@h/x?[redacted]")
        for secret in ["abc.def-123", "hunter2", "xyz789", "u:p@"] {
            XCTAssertFalse(storage.text.contains(secret), secret)
        }
        let transport = RecordingTransport()
        _ = await bridge.handle(
            CommandEnvelope(id: "d", command: .dumpLogs), using: transport,
            stateProvider: { StateSnapshot(deviceId: "d", appVersion: "1", ts: 0) },
            syncTrigger: { _ in true }, flagSetter: { _, _ in }
        )
        let dumped = await transport.allRecords
        XCTAssertEqual(dumped, [stored])
    }

    // MARK: - Flush

    func testFlushAcknowledgesOnlyAfterSuccessfulSend() async throws {
        let journal = LogJournal(storage: MemoryStorage())
        let clock = TestClock(1000)
        let bridge = Fixtures.bridge(journal, clock: clock)
        for i in 1...3 { await bridge.record(level: "info", category: "c", message: "m\(i)") }
        clock.set(2000)
        let transport = RecordingTransport()
        try await bridge.flush(using: transport)
        let batches = await transport.batches
        XCTAssertEqual(batches.map { $0.map(\.message) }, [["m1", "m2", "m3"]])
        let pending = await journal.pending(limit: 10)
        XCTAssertTrue(pending.isEmpty)
        let status = await bridge.status()
        XCTAssertEqual(status, BridgeStatus(
            buffered: 3, pending: 0, dropped: 0, consecutiveFlushFailures: 0, lastFlushSucceededAt: 2000
        ))
    }

    func testFailingSendKeepsEverythingUnsentAndRethrows() async throws {
        let journal = LogJournal(storage: MemoryStorage())
        let bridge = Fixtures.bridge(journal)
        for i in 1...450 { await bridge.record(level: "info", category: "c", message: "m\(i)") }
        let transport = RecordingTransport()
        await transport.failCalls([2])
        do {
            try await bridge.flush(using: transport)
            XCTFail("flush must rethrow the transport error")
        } catch TelemetryTestError.sendFailed {
            // expected
        }
        let afterFailure = await journal.pending(limit: 1000)
        XCTAssertEqual(afterFailure.first?.seq, 201)
        XCTAssertEqual(afterFailure.count, 250)
        let failedStatus = await bridge.status()
        XCTAssertEqual(failedStatus.consecutiveFlushFailures, 1)
        XCTAssertNil(failedStatus.lastFlushSucceededAt)

        try await bridge.flush(using: transport)
        let batches = await transport.batches
        XCTAssertEqual(batches.map(\.count), [200, 200, 50])
        let sequences = batches.flatMap { $0 }.compactMap { $0.fields["seq"] }
        XCTAssertEqual(sequences, (1...450).map { String($0) })
        let status = await bridge.status()
        XCTAssertEqual(status.consecutiveFlushFailures, 0)
        XCTAssertEqual(status.pending, 0)
    }

    func testRecordsCapturedDuringASuspendedSendAreNeitherLostNorDuplicated() async throws {
        let journal = LogJournal(storage: MemoryStorage())
        let bridge = Fixtures.bridge(journal)
        await bridge.record(level: "info", category: "c", message: "before-1")
        await bridge.record(level: "info", category: "c", message: "before-2")
        let gate = GateTransport()
        let flushing = Task { try await bridge.flush(using: gate) }
        await gate.waitUntilEntered()
        await bridge.record(level: "info", category: "c", message: "during")
        try await bridge.flush(using: RecordingTransport())   // overlapping flush: returns, sends nothing
        await gate.open()
        try await flushing.value

        let gated = await gate.batches
        XCTAssertEqual(gated.map { $0.map(\.message) }, [["before-1", "before-2"]])
        let pending = await journal.pending(limit: 10)
        XCTAssertEqual(pending.map(\.record.message), ["during"])
        let next = RecordingTransport()
        try await bridge.flush(using: next)
        let sent = await next.allRecords
        XCTAssertEqual(sent.map(\.message), ["during"])
    }

    // MARK: - Lifecycle

    func testPreviousSessionClassificationUsesLastDurableState() async throws {
        for (state, message, level) in [
            (SessionMarker.State.background, "previous_session_ended_in_background", "info"),
            (.active, "previous_session_unclean", "warn"),
            (.inactive, "previous_session_unclean", "warn"),
        ] {
            let storage = MemoryStorage()
            let first = Fixtures.bridge(LogJournal(storage: storage), sid: "11111111")
            await first.start()
            await first.record(level: "info", category: "c", message: "work")
            let marker = SessionMarker(sid: "11111111", state: state, markedAt: 1012, ageSeconds: 12)
            let journal = LogJournal(storage: storage)
            let second = DebugBridge(journal: journal, identity: Fixtures.identity,
                                     sessionID: "22222222", previousSession: marker)
            await second.start()
            let pending = await journal.pending(limit: 10)
            let record = try XCTUnwrap(pending.last?.record)
            XCTAssertEqual(record.message, message)
            XCTAssertEqual(record.level, level)
            XCTAssertEqual(record.fields["prev_sid"], "11111111")
            XCTAssertEqual(record.fields["prev_last_seq"], "2")
            XCTAssertEqual(record.fields["prev_state"], state.rawValue)
            XCTAssertEqual(record.fields["prev_age_ms"], "12000")
        }
    }

    func testStaleMarkerDoesNotClassifyAnotherSessionAsBackground() async throws {
        let storage = MemoryStorage()
        let first = Fixtures.bridge(LogJournal(storage: storage), sid: "11111111")
        await first.start()
        let marker = SessionMarker(sid: "old", state: .background, markedAt: 1, ageSeconds: 1)
        let journal = LogJournal(storage: storage)
        let second = DebugBridge(journal: journal, identity: Fixtures.identity,
                                 sessionID: "22222222", previousSession: marker)
        await second.start()
        let pending = await journal.pending(limit: 10)
        let record = try XCTUnwrap(pending.last?.record)
        XCTAssertEqual(record.message, "previous_session_unclean")
        XCTAssertEqual(record.fields["prev_state"], "unknown")
        XCTAssertNil(record.fields["prev_age_ms"])
    }

    func testPreviousSessionUncleanAfterASessionWithoutSessionEnd() async throws {
        let storage = MemoryStorage()
        let first = Fixtures.bridge(LogJournal(storage: storage), sid: "11111111")
        await first.start()
        await first.record(level: "info", category: "c", message: "last words")

        let journal = LogJournal(storage: storage)
        let second = Fixtures.bridge(journal, sid: "22222222")
        await second.start()
        let records = await journal.pending(limit: 10).map(\.record)
        XCTAssertEqual(lifecycle(records), ["session_start", "session_start", "previous_session_unclean"])
        let unclean = try XCTUnwrap(records.last)
        XCTAssertEqual(unclean.level, "warn")
        XCTAssertEqual(unclean.fields["prev_sid"], "11111111")
        XCTAssertEqual(unclean.fields["prev_last_seq"], "2")
        XCTAssertEqual(unclean.fields["sid"], "22222222")
        XCTAssertEqual(unclean.fields["seq"], "4")
    }

    func testCleanExitSuppressesTheUncleanRecord() async {
        let storage = MemoryStorage()
        let first = Fixtures.bridge(LogJournal(storage: storage), sid: "11111111")
        await first.start()
        await first.record(level: "info", category: "c", message: "work")
        await first.markCleanExit()

        let journal = LogJournal(storage: storage)
        let second = Fixtures.bridge(journal, sid: "22222222")
        await second.record(level: "info", category: "c", message: "logged before start")
        await second.start()
        await second.start()   // idempotent
        let records = await journal.pending(limit: 10).map(\.record)
        XCTAssertEqual(lifecycle(records), ["session_start", "session_end", "session_start"])
    }

    // MARK: - Capacity and status

    func testDroppedRecordsAreReportedOnceAndShownInStatus() async throws {
        let journal = LogJournal(storage: MemoryStorage(), configuration: .init(maxRecords: 3))
        let bridge = Fixtures.bridge(journal, capacity: 5)
        for i in 1...6 { await bridge.record(level: "info", category: "c", message: "m\(i)") }
        let before = await bridge.status()
        XCTAssertEqual(before, BridgeStatus(
            buffered: 5, pending: 3, dropped: 3, consecutiveFlushFailures: 0, lastFlushSucceededAt: nil
        ))

        let transport = RecordingTransport()
        await transport.failCalls([1])
        do { try await bridge.flush(using: transport) } catch {}
        try await bridge.flush(using: transport)
        await bridge.record(level: "info", category: "c", message: "m7")
        try await bridge.flush(using: transport)

        let batches = await transport.batches
        XCTAssertEqual(batches.map { $0.map(\.message) }, [["records_dropped", "m4", "m5", "m6"], ["m7"]])
        let marker = batches[0][0]
        XCTAssertEqual(marker.category, "lifecycle")
        XCTAssertEqual(marker.fields["dropped"], "3")
        XCTAssertEqual(marker.fields["sid"], "a1b2c3d4")
        XCTAssertNil(marker.fields["seq"])
        let after = await bridge.status()
        XCTAssertEqual(after.dropped, 0)
        XCTAssertEqual(after.pending, 0)
    }

    // MARK: - Bridges without a journal

    func testLegacyBridgeBehavesAsBefore() async throws {
        let bridge = DebugBridge(capacity: 3)
        await bridge.start()
        await bridge.markCleanExit()
        await bridge.record(level: "info", category: "c", message: "Bearer abc.def-123", fields: ["seq": "7", "password": "x"])
        for i in 1...3 { await bridge.record(level: "info", category: "c", message: "m\(i)") }
        let status = await bridge.status()
        XCTAssertEqual(status, BridgeStatus(
            buffered: 3, pending: 3, dropped: 1, consecutiveFlushFailures: 0, lastFlushSucceededAt: nil
        ))
        let transport = RecordingTransport()
        try await bridge.flush(using: transport)
        let sent = await transport.allRecords
        XCTAssertEqual(sent.map(\.message), ["m1", "m2", "m3"])
        XCTAssertTrue(sent.allSatisfy { $0.fields.isEmpty })

        let raw = DebugBridge()
        await raw.record(level: "info", category: "c", message: "Bearer abc.def-123", fields: ["seq": "7", "password": "x"])
        let rawTransport = RecordingTransport()
        try await raw.flush(using: rawTransport)
        let rawSent = await rawTransport.allRecords
        XCTAssertEqual(rawSent.first?.message, "Bearer abc.def-123")
        XCTAssertEqual(rawSent.first?.fields, ["seq": "7", "password": "x"])
    }

    func testTelemetryBridgeWithoutJournalStampsButHasNoSequence() async throws {
        let bridge = Fixtures.bridge(nil)
        await bridge.start()
        await bridge.record(level: "info", category: "c", message: "token=abc")
        let transport = RecordingTransport()
        try await bridge.flush(using: transport)
        let sent = await transport.allRecords
        XCTAssertEqual(sent.map(\.message), ["session_start", "token=[redacted]"])
        XCTAssertEqual(sent.last?.fields["sid"], "a1b2c3d4")
        XCTAssertNil(sent.last?.fields["seq"])
        XCTAssertNil(sent.last?.explicitDedupKey)
    }
}

extension Fixtures {
    static let identity = BuildIdentity(version: "1.4.0", build: "212", sha: "3dcf4e655dda5a894f", platform: "ios")

    static func bridge(
        _ journal: LogJournal?,
        sid: String = "a1b2c3d4",
        capacity: Int = 500,
        clock: TestClock = TestClock(1000)
    ) -> DebugBridge {
        DebugBridge(
            capacity: capacity, journal: journal, identity: identity, sessionID: sid,
            redactor: .standard, clock: { clock.now }
        )
    }
}

final class BuildIdentityTests: XCTestCase {
    func testFieldsTruncateAndOmitTheSha() {
        XCTAssertEqual(Fixtures.identity.fields, ["b": "212", "v": "1.4.0", "sha": "3dcf4e655dda", "plat": "ios"])
        let unknown = BuildIdentity(version: "2.0", build: "7", sha: " ", platform: "watchos")
        XCTAssertEqual(unknown.fields, ["b": "7", "v": "2.0", "plat": "watchos"])
        XCTAssertNil(BuildIdentity(version: "2.0", build: "7", sha: nil, platform: "macos").fields["sha"])
    }
}
