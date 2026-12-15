import Foundation

/// Health of a `DebugBridge`, for a diagnostics screen or a state snapshot.
public struct BridgeStatus: Sendable, Equatable {
    /// Records in the in-memory ring buffer.
    public let buffered: Int
    /// Records awaiting upload: unacknowledged journal records, or the ring
    /// buffer when the bridge has no journal.
    public let pending: Int
    /// Records discarded for capacity and not yet reported to the server
    /// (journal), or ring-buffer evictions since the last successful flush.
    public let dropped: Int
    /// Flushes in a row that threw.
    public let consecutiveFlushFailures: Int
    /// Unix time of the last flush that delivered at least one batch and
    /// finished without error.
    public let lastFlushSucceededAt: Double?
}

/// How a telemetry bridge cleans and stamps records.
struct CapturePipeline: Sendable {
    let redactor: LogRedactor
    let sessionID: String
    /// Identity fields plus `sid`, stamped onto every record.
    let stamp: [String: String]

    init(redactor: LogRedactor, identity: BuildIdentity?, sessionID: String) {
        self.redactor = redactor
        self.sessionID = sessionID
        var stamp = identity?.fields ?? [:]
        stamp[ReservedField.session] = sessionID
        self.stamp = stamp
    }
}

/// Synthetic `lifecycle` records.
enum Lifecycle {
    static let category = "lifecycle"
    static let sessionStart = "session_start"
    static let sessionEnd = "session_end"
    static let previousSessionUnclean = "previous_session_unclean"
    static let previousSessionEndedInBackground = "previous_session_ended_in_background"
    static let recordsDropped = "records_dropped"
    /// Most records per `transport.send(records:)` call.
    static let batchLimit = 200

    /// True when `last`, the final record of an earlier session, is not its
    /// `session_end`.
    static func endedUncleanly(_ last: JournaledRecord, currentSession: String) -> Bool {
        let record = last.record
        if record.fields[ReservedField.session] == currentSession { return false }
        return !(record.category == category && record.message == sessionEnd)
    }

    /// A missing marker retains the legacy warning; a background mark is an
    /// expected iOS suspension, even if the journal has no `session_end`.
    static func previousExit(
        _ last: JournaledRecord, marker: SessionMarker?, currentSession: String
    ) -> (level: String, message: String, fields: [String: String])? {
        guard endedUncleanly(last, currentSession: currentSession) else { return nil }
        let sid = last.record.fields[ReservedField.session] ?? ""
        let matched = marker?.sid == sid ? marker : nil
        var fields = ["prev_sid": sid, "prev_last_seq": String(last.seq)]
        if let matched {
            fields["prev_state"] = matched.state.rawValue
            fields["prev_age_ms"] = String(Int(max(0, matched.ageSeconds) * 1000))
        } else {
            fields["prev_state"] = "unknown"
        }
        if matched?.state == .background {
            return ("info", previousSessionEndedInBackground, fields)
        }
        return ("warn", previousSessionUnclean, fields)
    }
}

/// A `records_dropped` record made at flush time (never journaled) and the
/// number of drops it reports.
struct DropMarker {
    let record: LogRecord
    let count: Int
}

extension DebugBridge {

    // MARK: - Lifecycle

    /// Load the journal, record `session_start`, then classify a previous
    /// session without `session_end` using its durable application-state mark.
    /// Runs once; a later call, or
    /// any call on a bridge built with `init(capacity:)`, does nothing.
    public func start() async {
        guard pipeline != nil, !started else { return }
        started = true
        let previous = journalCore?.lastRecordBeforeLoad
        capture(level: "info", category: Lifecycle.category, message: Lifecycle.sessionStart, fields: [:])
        guard let previous, let pipeline,
              let result = Lifecycle.previousExit(previous, marker: previousSession, currentSession: pipeline.sessionID)
        else { return }
        capture(
            level: result.level,
            category: Lifecycle.category,
            message: result.message,
            fields: result.fields
        )
    }

    /// Record `session_end` only for an observed process termination.
    public func markCleanExit() async {
        guard pipeline != nil else { return }
        capture(level: "info", category: Lifecycle.category, message: Lifecycle.sessionEnd, fields: [:])
    }

    public func status() async -> BridgeStatus {
        BridgeStatus(
            buffered: buffer.count,
            pending: journalCore?.pendingCount ?? buffer.count,
            dropped: journalCore?.droppedSinceAcknowledge() ?? ringDropped,
            consecutiveFlushFailures: consecutiveFlushFailures,
            lastFlushSucceededAt: lastFlushSucceededAt
        )
    }

    // MARK: - Journal flush

    func flushJournal(_ core: JournalCore, using transport: some DebugTransport) async throws {
        guard !isFlushing else { return }
        isFlushing = true
        defer { isFlushing = false }
        let highWater = core.lastSequence
        var marker = dropMarker(count: core.droppedSinceAcknowledge())
        var delivered = false
        while true {
            let room = Lifecycle.batchLimit - (marker == nil ? 0 : 1)
            let batch = core.pending(limit: room, through: highWater)
            if batch.isEmpty, marker == nil { break }
            let records = (marker.map { [$0.record] } ?? []) + batch.map(\.record)
            do {
                try await transport.send(records: records)
            } catch {
                consecutiveFlushFailures += 1
                throw error
            }
            core.acknowledge(through: batch.last?.seq ?? 0, dropsReported: marker?.count ?? 0)
            marker = nil
            delivered = true
        }
        if delivered { noteFlushSucceeded() }
    }

    func noteFlushSucceeded() {
        consecutiveFlushFailures = 0
        lastFlushSucceededAt = clock()
        ringDropped = 0
    }

    /// The `records_dropped` record for `count` drops, stamped like any other
    /// record but without `seq`, since it is not journaled.
    private func dropMarker(count: Int) -> DropMarker? {
        guard count > 0, let pipeline else { return nil }
        var fields = pipeline.stamp
        fields[ReservedField.dropped] = String(count)
        let record = LogRecord(
            ts: clock(), level: "warn", category: Lifecycle.category,
            message: Lifecycle.recordsDropped, fields: fields
        )
        return DropMarker(record: record, count: count)
    }
}
