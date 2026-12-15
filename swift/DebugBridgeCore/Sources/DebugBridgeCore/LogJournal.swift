import Foundation

/// A record together with the journal sequence it was stored under.
public struct JournaledRecord: Sendable, Equatable {
    public let seq: UInt64
    public let record: LogRecord
}

/// Capacity limits for a `LogJournal`. Beyond either limit the oldest
/// unacknowledged records are discarded and counted. Values below 1 are
/// treated as 1. `maxBytes` budgets the JSON encoding of the records.
public struct JournalConfiguration: Sendable {
    public var maxRecords: Int
    public var maxBytes: Int

    public init(maxRecords: Int = 2000, maxBytes: Int = 1_000_000) {
        self.maxRecords = maxRecords
        self.maxBytes = maxBytes
    }
}

/// What `LogJournal.load()` found on storage.
public struct JournalLoadReport: Sendable, Equatable {
    /// Unacknowledged records found (after applying the capacity limits).
    public let recovered: Int
    /// Torn, undecodable or blank lines ignored.
    public let skippedLines: Int
    /// The highest sequence ever issued by this journal.
    public let lastSequence: UInt64
}

/// A persistent, crash-tolerant queue of log records awaiting upload.
///
/// Records are appended as JSON lines and stay until `acknowledge(through:)`
/// covers them. Sequences start at 1, never repeat within one journal file and
/// keep increasing across reloads and compactions. A torn last line or a
/// garbage line is skipped on load and removed by the next write. The file is
/// rewritten only on compaction, which is amortised over many appends.
///
/// Every method loads the journal first if `load()` has not been called.
/// Storage errors never surface: records stay in memory and the next write
/// rewrites the file.
public actor LogJournal {
    /// The synchronous, lock-protected implementation. `DebugBridge` appends
    /// through it so that capture stays synchronous and strictly ordered.
    nonisolated let core: JournalCore

    public init(storage: any JournalStorage, configuration: JournalConfiguration = .init()) {
        core = JournalCore(storage: storage, configuration: configuration)
    }

    /// Read storage and rebuild state. Only the first call reads; later calls
    /// return the first report.
    public func load() -> JournalLoadReport {
        core.load()
    }

    /// Store a record and return its sequence.
    @discardableResult
    public func append(_ record: LogRecord) -> UInt64 {
        core.append { _ in record }
    }

    /// Unacknowledged records, oldest first, at most `limit`.
    public func pending(limit: Int) -> [JournaledRecord] {
        core.pending(limit: limit, through: .max)
    }

    /// Forget every record up to and including `seq` (clamped to the last
    /// issued sequence) and reset the dropped-record count.
    public func acknowledge(through seq: UInt64) {
        core.acknowledge(through: seq, dropsReported: nil)
    }

    /// Records discarded for capacity since the last acknowledgement.
    public func droppedSinceAcknowledge() -> Int {
        core.droppedSinceAcknowledge()
    }
}

// MARK: - File format

/// One JSON object per line:
///
/// - record: `{"s":<seq>,"r":<LogRecord>}`; when the append discarded older
///   records it also carries `"x":<discarded through>,"d":<drops ever>`;
/// - acknowledgement: `{"a":<acknowledged through>,"k":<drops reported>}`;
/// - header, first line after a compaction: `{"h":{"v":1,"a":…,"x":…,"n":<last
///   seq>,"d":…,"k":…,"ls":<last record seq>,"lr":<last record>}}`.
///
/// Replay applies lines in order and takes the maximum of every counter, so a
/// stale or duplicated line can never move state backwards.
struct JournalLine: Decodable {
    var h: JournalHeader?
    var s: UInt64?
    var r: LogRecord?
    var a: UInt64?
    var k: UInt64?
    var x: UInt64?
    var d: UInt64?

    var isMeaningful: Bool {
        h != nil || a != nil || x != nil || (s != nil && r != nil)
    }
}

struct JournalHeader: Codable {
    var v = 1
    var a: UInt64
    var x: UInt64
    var n: UInt64
    var d: UInt64
    var k: UInt64
    var ls: UInt64?
    var lr: LogRecord?
}

enum JournalLineFormat {
    /// `{"s":seq,["x":x,"d":d,]"r":json}\n`, built by hand so each record is
    /// JSON-encoded exactly once per write.
    static func recordLine(seq: UInt64, json: Data, drop: (x: UInt64, d: UInt64)?) -> Data {
        var line = Data("{\"s\":\(seq),".utf8)
        if let drop {
            line.append(contentsOf: Array("\"x\":\(drop.x),\"d\":\(drop.d),".utf8))
        }
        line.append(contentsOf: Array("\"r\":".utf8))
        line.append(json)
        line.append(contentsOf: Array("}\n".utf8))
        return line
    }

    /// Bytes of a record line that are not the record's JSON (newline excluded),
    /// so load-time accounting matches append-time accounting.
    static func overhead(seq: UInt64, drop: (x: UInt64, d: UInt64)?) -> Int {
        let base = "{\"s\":\(seq),\"r\":}".utf8.count
        guard let drop else { return base }
        return base + "\"x\":\(drop.x),\"d\":\(drop.d),".utf8.count
    }

    static func ackLine(acknowledged: UInt64, reported: UInt64) -> Data {
        Data("{\"a\":\(acknowledged),\"k\":\(reported)}\n".utf8)
    }
}
