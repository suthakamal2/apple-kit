import Foundation

/// Byte storage behind a `LogJournal`. The journal only ever appends complete
/// lines and occasionally replaces the whole content when it compacts.
public protocol JournalStorage: Sendable {
    /// The whole journal, or nil when it does not exist yet.
    func read() throws -> Data?
    /// Append bytes to the end of the journal, creating it when missing.
    func append(_ data: Data) throws
    /// Replace the whole journal atomically.
    func replace(_ data: Data) throws
}

/// A journal stored in one file. `replace` writes a temporary file and renames
/// it over the journal, so a crash leaves either the old or the new content.
///
/// The file is swapped on every compaction, so per-file attributes such as
/// "excluded from backup" do not survive: set them on the containing directory.
public struct FileJournalStorage: JournalStorage {
    private let url: URL

    public init(url: URL) {
        self.url = url
    }

    public func read() throws -> Data? {
        guard FileManager.default.fileExists(atPath: url.path) else { return nil }
        return try Data(contentsOf: url)
    }

    public func append(_ data: Data) throws {
        guard FileManager.default.fileExists(atPath: url.path) else {
            try createDirectory()
            try data.write(to: url)
            return
        }
        let handle = try FileHandle(forWritingTo: url)
        defer { try? handle.close() }
        try handle.seekToEnd()
        try handle.write(contentsOf: data)
    }

    public func replace(_ data: Data) throws {
        try createDirectory()
        try data.write(to: url, options: .atomic)
    }

    private func createDirectory() throws {
        try FileManager.default.createDirectory(
            at: url.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
    }
}
