import Foundation

/// Rebuilds `JournalState` from journal bytes.
///
/// Complete lines (ending in `\n`) are decoded and applied in order. A line
/// that is blank, not JSON, or not a journal line is skipped and counted, as
/// is a final line without a newline (a torn write).
struct JournalReplay {
    private(set) var state = JournalState()
    private(set) var skipped = 0
    private(set) var lineCount = 0
    private(set) var byteCount = 0
    private let decoder = JSONDecoder()

    mutating func consume(_ data: Data) {
        let bytes = [UInt8](data)
        byteCount = bytes.count
        var start = 0
        for index in bytes.indices where bytes[index] == 0x0A {
            apply(bytes[start..<index])
            lineCount += 1
            start = index + 1
        }
        if start < bytes.count {
            skipped += 1
            lineCount += 1
        }
    }

    private mutating func apply(_ line: ArraySlice<UInt8>) {
        guard let decoded = try? decoder.decode(JournalLine.self, from: Data(line)),
              decoded.isMeaningful else {
            skipped += 1
            return
        }
        if let header = decoded.h { state.restore(header) }
        if let acknowledged = decoded.a { state.acknowledge(through: acknowledged) }
        if let reported = decoded.k { state.noteDropsReported(reported) }
        if let discarded = decoded.x { state.discard(through: discarded) }
        if let total = decoded.d { state.noteDropTotal(total) }
        if let seq = decoded.s, let record = decoded.r {
            applyRecord(seq: seq, record: record, decoded: decoded, lineLength: line.count)
        }
    }

    private mutating func applyRecord(seq: UInt64, record: LogRecord, decoded: JournalLine, lineLength: Int) {
        var drop: (x: UInt64, d: UInt64)?
        if let x = decoded.x, let d = decoded.d { drop = (x, d) }
        let bytes = max(1, lineLength - JournalLineFormat.overhead(seq: seq, drop: drop))
        state.noteRecord(seq: seq, record: record)
        state.push(JournalState.Entry(seq: seq, record: record, bytes: bytes))
    }
}
