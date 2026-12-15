import Foundation

/// Which build produced a record. The shell builds it from `Info.plist`
/// (`CFBundleShortVersionString`, `CFBundleVersion`, `BuildSha`).
public struct BuildIdentity: Sendable, Equatable, Codable {
    public let version: String
    public let build: String
    public let sha: String?
    /// `ios`, `ipados`, `macos` or `watchos`.
    public let platform: String

    public init(version: String, build: String, sha: String?, platform: String) {
        self.version = version
        self.build = build
        self.sha = sha
        self.platform = platform
    }

    /// The reserved fields `b`, `v` and `plat`, plus `sha` (at most 12
    /// characters, surrounding whitespace removed) when it is non-empty.
    public var fields: [String: String] {
        var out = ["b": build, "v": version, "plat": platform]
        let trimmed = (sha ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmed.isEmpty {
            out["sha"] = String(trimmed.prefix(12))
        }
        return out
    }
}

/// `fields` keys that only the bridge sets.
enum ReservedField {
    static let build = "b"
    static let version = "v"
    static let sha = "sha"
    static let platform = "plat"
    static let session = "sid"
    static let sequence = "seq"
    static let dropped = "dropped"

    static let all: Set<String> = [build, version, sha, platform, session, sequence, dropped]

    /// Move caller fields that collide with a reserved key to `x_<key>`
    /// (prefixing again in the unlikely case that is taken too).
    static func relocate(_ fields: [String: String]) -> [String: String] {
        var out = fields.filter { !all.contains($0.key) }
        for key in all.sorted() {
            guard let value = fields[key] else { continue }
            var target = "x_" + key
            while out[target] != nil { target = "x_" + target }
            out[target] = value
        }
        return out
    }
}

extension LogRecord {
    /// The explicit deduplication key `"<sid>-<seq>"`, or nil unless both
    /// reserved fields are present and non-empty. Shells send it with each
    /// record so the server does not derive its own from ts/category/message.
    public var explicitDedupKey: String? {
        guard let sid = fields[ReservedField.session], !sid.isEmpty,
              let seq = fields[ReservedField.sequence], !seq.isEmpty else { return nil }
        return "\(sid)-\(seq)"
    }
}
