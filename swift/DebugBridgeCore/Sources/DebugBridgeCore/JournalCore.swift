import Foundation

/// The synchronous implementation behind `LogJournal`.
///
/// Every entry point takes `lock`, so the actor facade and `DebugBridge` (which
/// appends synchronously from its own isolation) can share one journal safely.
/// Storage I/O happens under the lock; no callback runs while it is held
/// except the record builder passed to `append`, which must not call back in.
final class JournalCore: @unchecked Sendable {
    private let lock = NSLock()
    private let storage: any JournalStorage
    private let maxRecords: Int
    private let maxBytes: Int
    /// Compact once the file holds this many lines or bytes (about twice the
    /// live data), so rewrites are amortised over at least `maxRecords` writes.
    private let lineLimit: Int
    private let byteLimit: Int
    private let encoder = JSONEncoder()

    private var state = JournalState()
    private var report: JournalLoadReport?
    private var lastBeforeLoad: JournaledRecord?
    private var diskLines = 0
    private var diskBytes = 0
    private var rewrite = RewritePolicy()
    /// Set when storage could not be read: writing would clobber records and
    /// reuse sequences, so this process keeps the journal in memory only.
    private var memoryOnly = false

    init(storage: any JournalStorage, configuration: JournalConfiguration) {
        self.storage = storage
        maxRecords = max(1, configuration.maxRecords)
        maxBytes = max(1, configuration.maxBytes)
        lineLimit = 2 * maxRecords + 16
        byteLimit = 2 * maxBytes + 65_536
    }

    // MARK: - Public operations

    func load() -> JournalLoadReport {
        locked { loadLocked() }
    }

    /// Issue the next sequence, build the record for it and store it.
    func append(_ build: (UInt64) -> LogRecord) -> UInt64 {
        appendRecord(build).seq
    }

    /// As `append`, returning the record as stored.
    func appendRecord(_ build: (UInt64) -> LogRecord) -> JournaledRecord {
        locked {
            _ = loadLocked()
            let seq = state.lastSequence + 1
            let record = Self.finite(build(seq))
            let json = encode(record)
            state.noteRecord(seq: seq, record: record)
            state.push(JournalState.Entry(seq: seq, record: record, bytes: json.count))
            let dropped = state.enforce(maxRecords: maxRecords, maxBytes: maxBytes)
            let drop: (x: UInt64, d: UInt64)? = dropped > 0 ? (state.discardedThrough, state.dropTotal) : nil
            persist(JournalLineFormat.recordLine(seq: seq, json: json, drop: drop))
            return JournaledRecord(seq: seq, record: record)
        }
    }

    func pending(limit: Int, through: UInt64) -> [JournaledRecord] {
        locked {
            _ = loadLocked()
            return state.pending(limit: limit, through: through)
        }
    }

    /// Acknowledge through `seq`. `dropsReported` is how many dropped records
    /// the acknowledged batch reported; nil resets the dropped count entirely.
    func acknowledge(through seq: UInt64, dropsReported: Int?) {
        locked {
            _ = loadLocked()
            let before = (state.acknowledged, state.dropsReported)
            state.acknowledge(through: min(seq, state.lastSequence))
            state.acknowledgeDrops(dropsReported)
            guard (state.acknowledged, state.dropsReported) != before else { return }
            persist(JournalLineFormat.ackLine(acknowledged: state.acknowledged, reported: state.dropsReported))
        }
    }

    func droppedSinceAcknowledge() -> Int {
        locked {
            _ = loadLocked()
            return state.droppedSinceAcknowledge
        }
    }

    var pendingCount: Int {
        locked {
            _ = loadLocked()
            return state.pendingCount
        }
    }

    var lastSequence: UInt64 {
        locked {
            _ = loadLocked()
            return state.lastSequence
        }
    }

    /// The newest record on storage when the journal was loaded, before this
    /// process appended anything: the end of the previous session.
    var lastRecordBeforeLoad: JournaledRecord? {
        locked {
            _ = loadLocked()
            return lastBeforeLoad
        }
    }

    // MARK: - Loading

    private func loadLocked() -> JournalLoadReport {
        if let report { return report }
        var replay = JournalReplay()
        do {
            if let data = try storage.read() { replay.consume(data) }
        } catch {
            memoryOnly = true
        }
        state = replay.state
        let dropped = state.enforce(maxRecords: maxRecords, maxBytes: maxBytes)
        diskLines = replay.lineCount
        diskBytes = replay.byteCount
        if replay.skipped > 0 || dropped > 0 { rewrite.request() }
        lastBeforeLoad = state.lastRecord
        let loaded = JournalLoadReport(
            recovered: state.pendingCount, skippedLines: replay.skipped, lastSequence: state.lastSequence
        )
        report = loaded
        return loaded
    }

    // MARK: - Writing

    /// Append one line, or rewrite the whole file when it has grown past the
    /// compaction limits or a previous write left it suspect.
    private func persist(_ line: Data) {
        guard !memoryOnly else { return }
        if rewrite.isRequested {
            if rewrite.shouldAttempt() { compact() }
            return
        }
        if diskLines + 1 > lineLimit || diskBytes + line.count > byteLimit {
            compact()
            return
        }
        do {
            try storage.append(line)
            diskLines += 1
            diskBytes += line.count
        } catch {
            rewrite.recordFailure()
        }
    }

    private func compact() {
        var data = Data()
        if let header = try? encoder.encode(JournalHeaderLine(h: state.header)) {
            data.append(header)
            data.append(0x0A)
        }
        var lines = 1
        for entry in state.pendingEntries {
            data.append(JournalLineFormat.recordLine(seq: entry.seq, json: encode(entry.record), drop: nil))
            lines += 1
        }
        do {
            try storage.replace(data)
            diskLines = lines
            diskBytes = data.count
            rewrite.recordSuccess()
        } catch {
            rewrite.recordFailure()
        }
    }

    private func encode(_ record: LogRecord) -> Data {
        (try? encoder.encode(record)) ?? Data("{}".utf8)
    }

    /// JSON cannot carry NaN or infinity; such a timestamp is stored as 0.
    private static func finite(_ record: LogRecord) -> LogRecord {
        guard !record.ts.isFinite else { return record }
        return LogRecord(ts: 0, level: record.level, category: record.category,
                         message: record.message, fields: record.fields)
    }

    private func locked<T>(_ body: () -> T) -> T {
        lock.lock()
        defer { lock.unlock() }
        return body()
    }
}

private struct JournalHeaderLine: Encodable {
    let h: JournalHeader
}

/// When to rewrite the file after a failed write or a suspect load. Retries
/// back off exponentially (in writes, not time) so a full disk does not turn
/// every log line into a whole-file rewrite.
struct RewritePolicy {
    private(set) var isRequested = false
    private var failures = 0
    private var skipsLeft = 0

    mutating func request() {
        isRequested = true
    }

    /// True when this write should attempt the rewrite.
    mutating func shouldAttempt() -> Bool {
        guard skipsLeft > 0 else { return true }
        skipsLeft -= 1
        return false
    }

    mutating func recordFailure() {
        isRequested = true
        failures = min(failures + 1, 8)
        skipsLeft = 1 << failures
    }

    mutating func recordSuccess() {
        isRequested = false
        failures = 0
        skipsLeft = 0
    }
}
