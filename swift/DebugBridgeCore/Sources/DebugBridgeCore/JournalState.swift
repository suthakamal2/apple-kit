import Foundation

/// The in-memory model of a journal: pending records plus the counters that
/// persist across launches. A pure value type; `JournalCore` owns locking and
/// storage, `JournalReplay` rebuilds it from disk.
struct JournalState {
    struct Entry {
        let seq: UInt64
        let record: LogRecord
        /// Size of the record's JSON encoding, for the `maxBytes` budget.
        let bytes: Int
    }

    /// Pending entries live in `entries[head...]`; the prefix is reclaimed lazily.
    private var entries: [Entry] = []
    private var head = 0
    private(set) var pendingBytes = 0

    /// The highest sequence ever issued.
    private(set) var lastSequence: UInt64 = 0
    /// Every record up to here was acknowledged by the server.
    private(set) var acknowledged: UInt64 = 0
    /// Every record up to here was discarded for capacity.
    private(set) var discardedThrough: UInt64 = 0
    /// Records discarded for capacity since the journal was created.
    private(set) var dropTotal: UInt64 = 0
    /// How many of `dropTotal` have been reported to the server.
    private(set) var dropsReported: UInt64 = 0
    /// The most recently appended record, acknowledged or not.
    private(set) var lastRecord: JournaledRecord?

    var pendingCount: Int { entries.count - head }

    var pendingEntries: ArraySlice<Entry> { entries[head...] }

    var droppedSinceAcknowledge: Int {
        dropTotal > dropsReported ? Int(clamping: dropTotal - dropsReported) : 0
    }

    // MARK: - Records

    /// Note that `seq` was issued for `record` (moves `lastSequence` and `lastRecord`).
    mutating func noteRecord(seq: UInt64, record: LogRecord) {
        lastSequence = max(lastSequence, seq)
        if seq >= (lastRecord?.seq ?? 0) {
            lastRecord = JournaledRecord(seq: seq, record: record)
        }
    }

    /// Queue an entry unless it is already acknowledged, discarded or out of order.
    mutating func push(_ entry: Entry) {
        guard entry.seq > max(acknowledged, discardedThrough),
              entry.seq > (entries.last?.seq ?? 0) else { return }
        entries.append(entry)
        pendingBytes += entry.bytes
    }

    func pending(limit: Int, through: UInt64) -> [JournaledRecord] {
        var out: [JournaledRecord] = []
        var index = head
        while index < entries.count, out.count < limit, entries[index].seq <= through {
            out.append(JournaledRecord(seq: entries[index].seq, record: entries[index].record))
            index += 1
        }
        return out
    }

    // MARK: - Cursors

    mutating func acknowledge(through seq: UInt64) {
        acknowledged = max(acknowledged, seq)
        popThrough(acknowledged)
    }

    mutating func discard(through seq: UInt64) {
        discardedThrough = max(discardedThrough, seq)
        popThrough(discardedThrough)
    }

    /// Record that `reported` more drops reached the server; nil means all of them.
    mutating func acknowledgeDrops(_ reported: Int?) {
        guard let reported else {
            dropsReported = dropTotal
            return
        }
        dropsReported = min(dropTotal, dropsReported + UInt64(max(0, reported)))
    }

    mutating func noteDropTotal(_ total: UInt64) {
        dropTotal = max(dropTotal, total)
    }

    mutating func noteDropsReported(_ reported: UInt64) {
        dropsReported = max(dropsReported, reported)
    }

    mutating func restore(_ header: JournalHeader) {
        lastSequence = max(lastSequence, header.n)
        acknowledge(through: header.a)
        discard(through: header.x)
        noteDropTotal(header.d)
        noteDropsReported(header.k)
        if let seq = header.ls, let record = header.lr {
            noteRecord(seq: seq, record: record)
        }
    }

    var header: JournalHeader {
        JournalHeader(
            a: acknowledged, x: discardedThrough, n: lastSequence,
            d: dropTotal, k: dropsReported, ls: lastRecord?.seq, lr: lastRecord?.record
        )
    }

    // MARK: - Capacity

    /// Discard the oldest pending entries while over either limit, always
    /// keeping the newest one. Returns how many were discarded.
    mutating func enforce(maxRecords: Int, maxBytes: Int) -> Int {
        var dropped = 0
        while pendingCount > 1, pendingCount > maxRecords || pendingBytes > maxBytes {
            discardedThrough = max(discardedThrough, entries[head].seq)
            pendingBytes -= entries[head].bytes
            head += 1
            dropped += 1
        }
        dropTotal += UInt64(dropped)
        reclaim()
        return dropped
    }

    private mutating func popThrough(_ seq: UInt64) {
        while head < entries.count, entries[head].seq <= seq {
            pendingBytes -= entries[head].bytes
            head += 1
        }
        reclaim()
    }

    /// Release popped entries once they are at least half the array (amortised O(1)).
    private mutating func reclaim() {
        if head > 0, head * 2 >= entries.count {
            entries.removeFirst(head)
            head = 0
        }
    }
}
