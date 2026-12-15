import Foundation

// MARK: - DebugTransport

/// The seam between the portable Core and the networking layer.
///
/// Implementations live in the Shell (URLSession, Network.framework) or in
/// tests (a `FakeTransport`). The Core never imports Foundation.Network,
/// URLSession, or any Darwin-only transport primitive.
public protocol DebugTransport: Sendable {
    /// Upload a batch of log records to the backend.
    func send(records: [LogRecord]) async throws
    /// Upload a state snapshot to the backend.
    func send(state: StateSnapshot) async throws
    /// Report the result of a command back to the backend.
    func send(result: CommandResult) async throws
    /// Poll the backend for pending commands. Returns an empty array when
    /// there are none; throws only on a hard transport failure.
    func pullCommands() async throws -> [CommandEnvelope]
}

// MARK: - DebugBridge

/// The orchestrator for on-device debug capture, streaming, and command
/// handling.
///
/// An `actor` so that `record(...)` and `flush(...)` calls from concurrent
/// contexts (e.g. a log sink on a background thread and a timer) are
/// serialised without explicit locking.
///
/// All Apple capabilities are reached through injected closures and the
/// `DebugTransport` protocol so the actor is fully testable on Linux.
public actor DebugBridge {

    private(set) var buffer: RingBuffer<LogRecord>
    /// Redaction and stamping; nil for a bridge built with `init(capacity:)`,
    /// which records exactly what it is given and has no lifecycle.
    let pipeline: CapturePipeline?
    /// The journal's synchronous core, so `record` persists before it returns.
    let journalCore: JournalCore?
    let previousSession: SessionMarker?
    let clock: @Sendable () -> Double
    static let systemClock: @Sendable () -> Double = { Date().timeIntervalSince1970 }

    var started = false
    var isFlushing = false
    var consecutiveFlushFailures = 0
    var lastFlushSucceededAt: Double?
    /// Ring-buffer evictions since the last successful flush (no journal only).
    var ringDropped = 0

    /// Create a bridge with the given ring buffer capacity (default 500).
    public init(capacity: Int = 500) {
        buffer = RingBuffer<LogRecord>(capacity: capacity)
        pipeline = nil
        journalCore = nil
        previousSession = nil
        clock = Self.systemClock
    }

    /// Create a telemetry bridge: every record is redacted with `redactor`,
    /// stamped with `identity` fields, `sid` = `sessionID` and (with a journal)
    /// `seq`, and persisted to `journal` before `record` returns.
    public init(
        capacity: Int = 500,
        journal: LogJournal?,
        identity: BuildIdentity?,
        sessionID: String,
        previousSession: SessionMarker? = nil,
        redactor: LogRedactor = .standard
    ) {
        self.init(
            capacity: capacity, journal: journal, identity: identity, sessionID: sessionID,
            previousSession: previousSession, redactor: redactor, clock: Self.systemClock
        )
    }

    /// As the public initialiser, with an injectable clock for tests.
    init(
        capacity: Int,
        journal: LogJournal?,
        identity: BuildIdentity?,
        sessionID: String,
        previousSession: SessionMarker? = nil,
        redactor: LogRedactor,
        clock: @escaping @Sendable () -> Double
    ) {
        buffer = RingBuffer<LogRecord>(capacity: max(1, capacity))
        pipeline = CapturePipeline(redactor: redactor, identity: identity, sessionID: sessionID)
        journalCore = journal?.core
        self.previousSession = previousSession
        self.clock = clock
    }

    // MARK: - Recording

    /// Append a log record. Drops the oldest entry when the buffer is full.
    ///
    /// A telemetry bridge first redacts `message` and the field values, moves
    /// caller fields named like a reserved key to `x_<key>`, stamps the
    /// reserved fields and writes the record to the journal.
    public func record(
        level: String,
        category: String,
        message: String,
        fields: [String: String] = [:]
    ) {
        guard let pipeline else {
            let r = LogRecord(
                ts: currentEpoch(),
                level: level,
                category: category,
                message: message,
                fields: fields
            )
            appendToBuffer(r)
            return
        }
        capture(
            level: level,
            category: category,
            message: pipeline.redactor.redact(message),
            fields: ReservedField.relocate(pipeline.redactor.redact(fields: fields))
        )
    }

    /// Stamp the reserved fields onto already-clean content, then store it in
    /// the journal (which issues `seq`) and the ring buffer.
    func capture(level: String, category: String, message: String, fields: [String: String]) {
        guard let pipeline else { return }
        let ts = currentEpoch()
        let stamped = fields.merging(pipeline.stamp) { _, reserved in reserved }
        guard let journalCore else {
            appendToBuffer(LogRecord(ts: ts, level: level, category: category, message: message, fields: stamped))
            return
        }
        let stored = journalCore.appendRecord { seq in
            var withSequence = stamped
            withSequence[ReservedField.sequence] = String(seq)
            return LogRecord(ts: ts, level: level, category: category, message: message, fields: withSequence)
        }
        appendToBuffer(stored.record)
    }

    private func appendToBuffer(_ record: LogRecord) {
        if journalCore == nil, buffer.count == buffer.capacity { ringDropped += 1 }
        buffer.append(record)
    }

    // MARK: - Flushing

    /// Upload pending records via `transport`.
    ///
    /// Without a journal: snapshot the buffer, upload, then clear. If
    /// `transport.send(records:)` throws the buffer is NOT cleared so the
    /// records remain available for the next flush attempt. Records logged via
    /// actor reentrancy while `transport.send` is suspended are preserved.
    ///
    /// With a journal: send unacknowledged journal records oldest first in
    /// batches of at most 200 and acknowledge each batch only after `send`
    /// returns. Stops at the first failure and rethrows; nothing unsent is
    /// lost. Records captured during the flush wait for the next one. A flush
    /// called while another is in progress returns at once.
    public func flush(using transport: some DebugTransport) async throws {
        if let journalCore {
            try await flushJournal(journalCore, using: transport)
            return
        }
        let records = buffer.snapshot()
        guard !records.isEmpty else { return }
        buffer.clear()
        do {
            try await transport.send(records: records)
        } catch {
            let arrivedDuringSend = buffer.snapshot()
            buffer.clear()
            for r in records { appendToBuffer(r) }
            for r in arrivedDuringSend { appendToBuffer(r) }
            consecutiveFlushFailures += 1
            throw error
        }
        noteFlushSucceeded()
    }

    // MARK: - Command handling

    /// Execute a single command envelope using the provided closures.
    ///
    /// - Parameters:
    ///   - envelope: The command to execute.
    ///   - transport: Used to send records/state back when the command requests it.
    ///   - stateProvider: Returns a `StateSnapshot` on demand (e.g. reads UserDefaults).
    ///   - syncTrigger: Triggers a sync for the given domain. Returns `true` on success.
    ///   - flagSetter: Persists a feature-flag value.
    /// - Returns: A `CommandResult` ready to be sent back to the backend.
    public func handle(
        _ envelope: CommandEnvelope,
        using transport: some DebugTransport,
        stateProvider: @Sendable () -> StateSnapshot,
        syncTrigger: @Sendable (String?) async -> Bool,
        flagSetter: @Sendable (String, Bool) -> Void
    ) async -> CommandResult {
        let id = envelope.id
        let now = currentEpoch()

        switch envelope.command {
        case .ping:
            return CommandResult(id: id, ok: true, detail: "pong", ts: now)

        case .dumpLogs:
            let records = buffer.snapshot()
            do {
                try await transport.send(records: records)
                return CommandResult(id: id, ok: true, detail: "\(records.count) records sent", ts: now)
            } catch {
                return CommandResult(id: id, ok: false, detail: error.localizedDescription, ts: now)
            }

        case .snapshotState:
            // The documented second safety pass; providers should pre-filter too.
            let snapshot = stateProvider().redacted()
            do {
                try await transport.send(state: snapshot)
                return CommandResult(id: id, ok: true, detail: nil, ts: now)
            } catch {
                return CommandResult(id: id, ok: false, detail: error.localizedDescription, ts: now)
            }

        case .triggerSync(let domain):
            let success = await syncTrigger(domain)
            return CommandResult(
                id: id,
                ok: success,
                detail: success ? nil : "sync failed for domain: \(domain ?? "all")",
                ts: now
            )

        case .setFlag(let name, let value):
            flagSetter(name, value)
            return CommandResult(id: id, ok: true, detail: "\(name) = \(value)", ts: now)
        }
    }

    // MARK: - Helpers

    /// Current Unix epoch in seconds. Foundation-only, no Darwin clock_gettime.
    private func currentEpoch() -> Double {
        clock()
    }
}
