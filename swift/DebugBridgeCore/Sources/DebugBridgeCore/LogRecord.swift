import Foundation

/// A single structured log line captured on device.
///
/// `Codable` for JSON transport, `Sendable` for actor boundaries, `Equatable`
/// for tests. The `dedupKey` lets the backend discard re-uploaded records
/// without needing a distributed unique-ID scheme — same (ts, category, message)
/// always maps to the same key.
public struct LogRecord: Codable, Sendable, Equatable {
    public let ts: Double          // Unix epoch, seconds
    public let level: String       // "debug" | "info" | "warn" | "error"
    public let category: String    // subsystem / component tag
    public let message: String
    public let fields: [String: String]   // structured extras (default empty)

    public init(
        ts: Double,
        level: String,
        category: String,
        message: String,
        fields: [String: String] = [:]
    ) {
        self.ts = ts
        self.level = level
        self.category = category
        self.message = message
        self.fields = fields
    }

    /// A deterministic deduplication key derived from (ts, category, message).
    ///
    /// Implemented as FNV-1a (32-bit) over the UTF-8 encoding of the three
    /// fields joined by `\0`. Pure Swift, no Crypto import required.
    public var dedupKey: UInt32 {
        var hash: UInt32 = 2_166_136_261   // FNV offset basis
        let prime: UInt32 = 16_777_619
        let separator: UInt8 = 0x00
        func mix(_ byte: UInt8) {
            hash ^= UInt32(byte)
            hash = hash &* prime
        }
        for byte in "\(ts)".utf8 { mix(byte) }
        mix(separator)
        for byte in category.utf8 { mix(byte) }
        mix(separator)
        for byte in message.utf8 { mix(byte) }
        return hash
    }
}
