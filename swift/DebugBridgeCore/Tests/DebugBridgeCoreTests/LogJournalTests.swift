import XCTest
@testable import DebugBridgeCore

final class LogJournalTests: XCTestCase {

    private func seqs(_ records: [JournaledRecord]) -> [UInt64] { records.map(\.seq) }

    /// Every complete line on storage decodes as a journal line.
    private func assertEveryLineDecodes(_ storage: MemoryStorage, file: StaticString = #filePath, line: UInt = #line) {
        let decoder = JSONDecoder()
        for text in storage.completeLines {
            let decoded = try? decoder.decode(JournalLine.self, from: Data(text.utf8))
            XCTAssertTrue(decoded?.isMeaningful ?? false, "undecodable line: \(text)", file: file, line: line)
        }
        XCTAssertEqual(storage.data?.last, 0x0A, "journal must end with a newline", file: file, line: line)
    }

    func testAppendPendingAcknowledge() async {
        let journal = LogJournal(storage: MemoryStorage())
        let first = await journal.append(Fixtures.record("one"))
        await journal.append(Fixtures.record("two"))
        await journal.append(Fixtures.record("three"))
        XCTAssertEqual(first, 1)
        let all = await journal.pending(limit: 10)
        XCTAssertEqual(seqs(all), [1, 2, 3])
        XCTAssertEqual(all.map(\.record.message), ["one", "two", "three"])
        let limited = await journal.pending(limit: 2)
        XCTAssertEqual(seqs(limited), [1, 2])
        await journal.acknowledge(through: 2)
        let rest = await journal.pending(limit: 10)
        XCTAssertEqual(seqs(rest), [3])
    }

    func testReloadRestoresPendingRecordsAndCursor() async {
        let storage = MemoryStorage()
        let journal = LogJournal(storage: storage)
        for i in 1...5 { await journal.append(Fixtures.record("m\(i)", fields: ["i": "\(i)"])) }
        await journal.acknowledge(through: 2)

        let reloaded = LogJournal(storage: storage)
        let report = await reloaded.load()
        XCTAssertEqual(report, JournalLoadReport(recovered: 3, skippedLines: 0, lastSequence: 5))
        let pending = await reloaded.pending(limit: 10)
        XCTAssertEqual(seqs(pending), [3, 4, 5])
        XCTAssertEqual(pending.first?.record, Fixtures.record("m3", fields: ["i": "3"]))
        let next = await reloaded.append(Fixtures.record("m6"))
        XCTAssertEqual(next, 6)
    }

    func testAcknowledgeCursorPersists() async {
        let storage = MemoryStorage()
        let journal = LogJournal(storage: storage)
        for i in 1...3 { await journal.append(Fixtures.record("m\(i)")) }
        await journal.acknowledge(through: 3)
        let reloaded = LogJournal(storage: storage)
        let report = await reloaded.load()
        XCTAssertEqual(report, JournalLoadReport(recovered: 0, skippedLines: 0, lastSequence: 3))
        let pending = await reloaded.pending(limit: 10)
        XCTAssertTrue(pending.isEmpty)
    }

    func testAcknowledgeBeyondLastSequenceIsClamped() async {
        let storage = MemoryStorage()
        let journal = LogJournal(storage: storage)
        await journal.append(Fixtures.record("a"))
        await journal.acknowledge(through: .max)
        let seq = await journal.append(Fixtures.record("b"))
        let pending = await journal.pending(limit: 10)
        XCTAssertEqual(seqs(pending), [seq])
        let reloaded = await LogJournal(storage: storage).pending(limit: 10)
        XCTAssertEqual(seqs(reloaded), [seq])
    }

    func testTornTailIsToleratedAndRepairedByTheNextAppend() async {
        let storage = MemoryStorage()
        let journal = LogJournal(storage: storage)
        for i in 1...3 { await journal.append(Fixtures.record("m\(i)")) }
        storage.setData((storage.data ?? Data()) + Data("{\"s\":4,\"r\":{\"ts\":1".utf8))

        let reloaded = LogJournal(storage: storage)
        let report = await reloaded.load()
        XCTAssertEqual(report, JournalLoadReport(recovered: 3, skippedLines: 1, lastSequence: 3))
        let next = await reloaded.append(Fixtures.record("m4"))
        XCTAssertEqual(next, 4)
        assertEveryLineDecodes(storage)

        let third = await LogJournal(storage: storage).load()
        XCTAssertEqual(third, JournalLoadReport(recovered: 4, skippedLines: 0, lastSequence: 4))
    }

    func testGarbageLinesAreSkippedAndCounted() async {
        let storage = MemoryStorage()
        let journal = LogJournal(storage: storage)
        await journal.append(Fixtures.record("first"))
        let good = storage.data ?? Data()
        let second = good.replacingOccurrences(of: "\"s\":1", with: "\"s\":2").replacingOccurrences(of: "first", with: "second")
        storage.setData(good + Data("not json\n{}\n\n[1,2]\n".utf8) + second)

        let reloaded = LogJournal(storage: storage)
        let report = await reloaded.load()
        XCTAssertEqual(report, JournalLoadReport(recovered: 2, skippedLines: 4, lastSequence: 2))
        let pending = await reloaded.pending(limit: 10)
        XCTAssertEqual(pending.map(\.record.message), ["first", "second"])
        await reloaded.append(Fixtures.record("third"))
        assertEveryLineDecodes(storage)
    }

    func testRecordCapacityDropsOldestAndCounts() async {
        let storage = MemoryStorage()
        let journal = LogJournal(storage: storage, configuration: .init(maxRecords: 3))
        for i in 1...5 { await journal.append(Fixtures.record("m\(i)")) }
        let pending = await journal.pending(limit: 10)
        XCTAssertEqual(seqs(pending), [3, 4, 5])
        let dropped = await journal.droppedSinceAcknowledge()
        XCTAssertEqual(dropped, 2)

        let reloaded = LogJournal(storage: storage, configuration: .init(maxRecords: 3))
        let report = await reloaded.load()
        XCTAssertEqual(report, JournalLoadReport(recovered: 3, skippedLines: 0, lastSequence: 5))
        let droppedAfterReload = await reloaded.droppedSinceAcknowledge()
        XCTAssertEqual(droppedAfterReload, 2)
        await reloaded.acknowledge(through: 3)
        let droppedAfterAck = await reloaded.droppedSinceAcknowledge()
        XCTAssertEqual(droppedAfterAck, 0)
    }

    func testByteCapacityDropsOldest() async throws {
        let one = try JSONEncoder().encode(Fixtures.record("m1")).count
        let journal = LogJournal(storage: MemoryStorage(), configuration: .init(maxRecords: 100, maxBytes: one * 2))
        for i in 1...4 { await journal.append(Fixtures.record("m\(i)")) }
        let pending = await journal.pending(limit: 10)
        XCTAssertEqual(seqs(pending), [3, 4])
        let dropped = await journal.droppedSinceAcknowledge()
        XCTAssertEqual(dropped, 2)
    }

    func testShrinkingCapacityOnReloadDropsAndPersists() async {
        let storage = MemoryStorage()
        let journal = LogJournal(storage: storage)
        for i in 1...6 { await journal.append(Fixtures.record("m\(i)")) }
        let smaller = LogJournal(storage: storage, configuration: .init(maxRecords: 2))
        let report = await smaller.load()
        XCTAssertEqual(report.recovered, 2)
        let dropped = await smaller.droppedSinceAcknowledge()
        XCTAssertEqual(dropped, 4)
        await smaller.acknowledge(through: 6)
        let again = LogJournal(storage: storage)
        let droppedAgain = await again.droppedSinceAcknowledge()
        XCTAssertEqual(droppedAgain, 0)
        let next = await again.append(Fixtures.record("m7"))
        XCTAssertEqual(next, 7)
    }

    func testSequencesKeepIncreasingAcrossCompactionAndReload() async {
        let storage = MemoryStorage()
        let journal = LogJournal(storage: storage, configuration: .init(maxRecords: 2))
        var issued: [UInt64] = []
        for i in 1...100 {
            issued.append(await journal.append(Fixtures.record("m\(i)")))
            if i % 3 == 0 { await journal.acknowledge(through: issued.last ?? 0) }
        }
        XCTAssertEqual(issued, Array(1...100))
        XCTAssertGreaterThan(storage.replaceCalls, 0, "the test must exercise compaction")
        await journal.acknowledge(through: 100)
        for i in 101...140 { await journal.append(Fixtures.record("m\(i)")) }
        await journal.acknowledge(through: 140)

        let reloaded = LogJournal(storage: storage, configuration: .init(maxRecords: 2))
        let report = await reloaded.load()
        XCTAssertEqual(report.lastSequence, 140)
        XCTAssertEqual(report.recovered, 0)
        let next = await reloaded.append(Fixtures.record("next"))
        XCTAssertEqual(next, 141)
        assertEveryLineDecodes(storage)
    }

    func testFiveThousandAppendsCauseFewRewrites() async {
        let storage = MemoryStorage()
        let journal = LogJournal(storage: storage)
        for i in 1...5000 { await journal.append(Fixtures.record("message \(i)", fields: ["i": "\(i)"])) }
        XCTAssertLessThanOrEqual(storage.replaceCalls, 3)
        XCTAssertGreaterThanOrEqual(storage.appendCalls, 4900)
        let dropped = await journal.droppedSinceAcknowledge()
        XCTAssertEqual(dropped, 3000)

        let acked = MemoryStorage()
        let withAcks = LogJournal(storage: acked)
        for i in 1...5000 {
            let seq = await withAcks.append(Fixtures.record("message \(i)"))
            if i % 50 == 0 { await withAcks.acknowledge(through: seq) }
        }
        XCTAssertLessThanOrEqual(acked.replaceCalls, 3)
        let report = await LogJournal(storage: acked).load()
        XCTAssertEqual(report, JournalLoadReport(recovered: 0, skippedLines: 0, lastSequence: 5000))
    }

    func testWriteFailureKeepsRecordsAndRewritesLater() async {
        let storage = MemoryStorage()
        let journal = LogJournal(storage: storage)
        await journal.append(Fixtures.record("m1"))
        storage.setFailWrites(true)
        await journal.append(Fixtures.record("m2"))
        storage.setFailWrites(false)
        for i in 3...6 { await journal.append(Fixtures.record("m\(i)")) }
        let pending = await journal.pending(limit: 10)
        XCTAssertEqual(seqs(pending), [1, 2, 3, 4, 5, 6])
        XCTAssertGreaterThan(storage.replaceCalls, 0)
        let reloaded = await LogJournal(storage: storage).load()
        XCTAssertEqual(reloaded, JournalLoadReport(recovered: 6, skippedLines: 0, lastSequence: 6))
        assertEveryLineDecodes(storage)
    }

    func testUnreadableStorageIsNeverOverwritten() async {
        let storage = MemoryStorage(Data("{\"s\":7,\"r\":{\"ts\":1,\"level\":\"info\",\"category\":\"c\",\"message\":\"m\",\"fields\":{}}}\n".utf8))
        storage.setFailReads(true)
        let journal = LogJournal(storage: storage)
        let report = await journal.load()
        XCTAssertEqual(report, JournalLoadReport(recovered: 0, skippedLines: 0, lastSequence: 0))
        await journal.append(Fixtures.record("memory only"))
        let pending = await journal.pending(limit: 10)
        XCTAssertEqual(pending.count, 1)
        XCTAssertEqual(storage.appendCalls + storage.replaceCalls, 0)
    }

    func testOperationsBeforeLoadLoadImplicitly() async {
        let storage = MemoryStorage()
        let first = LogJournal(storage: storage)
        for i in 1...2 { await first.append(Fixtures.record("m\(i)")) }
        let second = LogJournal(storage: storage)
        let seq = await second.append(Fixtures.record("m3"))
        XCTAssertEqual(seq, 3)
        let report = await second.load()
        XCTAssertEqual(report, JournalLoadReport(recovered: 2, skippedLines: 0, lastSequence: 2))
    }

    func testFileJournalStorageRoundTrip() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("debug-bridge-tests-\(UUID().uuidString)", isDirectory: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let url = directory.appendingPathComponent("journal/telemetry.jsonl")
        let storage = FileJournalStorage(url: url)
        XCTAssertNil(try storage.read())
        try storage.append(Data("a\n".utf8))
        try storage.append(Data("b\n".utf8))
        XCTAssertEqual(try storage.read(), Data("a\nb\n".utf8))
        try storage.replace(Data("c\n".utf8))
        XCTAssertEqual(try storage.read(), Data("c\n".utf8))

        let journal = LogJournal(storage: FileJournalStorage(url: directory.appendingPathComponent("j.jsonl")))
        await journal.append(Fixtures.record("persisted"))
        let reloaded = LogJournal(storage: FileJournalStorage(url: directory.appendingPathComponent("j.jsonl")))
        let pending = await reloaded.pending(limit: 10)
        XCTAssertEqual(pending.map(\.record.message), ["persisted"])
    }
}

private extension Data {
    func replacingOccurrences(of target: String, with replacement: String) -> Data {
        Data(String(decoding: self, as: UTF8.self).replacingOccurrences(of: target, with: replacement).utf8)
    }
}
