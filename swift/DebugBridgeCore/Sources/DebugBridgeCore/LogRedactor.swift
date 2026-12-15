import Foundation

/// Removes secrets and personal data from free text before it is stored or sent.
///
/// The rules (see `README.md`, "Redaction table") are applied by a single
/// left-to-right byte scanner (`RedactionScanner`), so redaction runs in time
/// linear in the input, never throws, and leaves non-ASCII text untouched.
/// Text longer than the limit is cut and ends in `…[+N]`, where N is the number
/// of characters removed. `redact(redact(x)) == redact(x)` for every input.
public struct LogRedactor: Sendable {
    /// The redactor `DebugBridge` uses unless told otherwise.
    public static let standard = LogRedactor()

    /// The placeholder that replaces a secret value.
    static let placeholder = "[redacted]"

    /// Limits below this are raised to it, so the `…[+N]` suffix always fits.
    static let minimumLimit = 32

    let maxMessageLength: Int
    let maxFieldLength: Int
    /// Exact public identifiers supplied by the application at startup.
    let allowlistedIdentifiers: Set<String>

    public init(
        maxMessageLength: Int = 2000,
        maxFieldLength: Int = 500,
        allowlistedIdentifiers: Set<String> = []
    ) {
        self.maxMessageLength = max(Self.minimumLimit, maxMessageLength)
        self.maxFieldLength = max(Self.minimumLimit, maxFieldLength)
        self.allowlistedIdentifiers = allowlistedIdentifiers
    }

    /// Redact a log message: apply every rule, then truncate to `maxMessageLength`.
    public func redact(_ text: String) -> String {
        redact(text, limit: maxMessageLength)
    }

    /// Redact field values. A value whose key names a secret (`token`, `password`,
    /// `x-amz-*`, …) is replaced whole; every other value goes through the text
    /// rules and is truncated to `maxFieldLength`. Keys are kept as they are.
    public func redact(fields: [String: String]) -> [String: String] {
        var out = [String: String](minimumCapacity: fields.count)
        for (key, value) in fields {
            if SensitiveKeys.matches(key) {
                out[key] = value.isEmpty ? value : Self.placeholder
            } else {
                out[key] = redact(value, limit: maxFieldLength)
            }
        }
        return out
    }

    func redact(_ text: String, limit: Int) -> String {
        truncate(stable(text), limit: limit)
    }

    /// Apply the rules until the text stops changing. One pass is already
    /// idempotent by construction (tested over generated inputs); the extra
    /// pass is a guard, and text that has not settled after four passes is
    /// replaced whole.
    func stable(_ text: String) -> String {
        var current = RedactionScanner.apply(text, allowlistedIdentifiers: allowlistedIdentifiers)
        for _ in 0..<3 {
            let next = RedactionScanner.apply(current, allowlistedIdentifiers: allowlistedIdentifiers)
            if next == current { return current }
            current = next
        }
        return "[redacted:\(current.count)]"
    }

    // MARK: - Truncation

    /// Cut `text` (already redacted) to at most `limit` characters, ending in
    /// `…[+N]`. The cut point is moved back (to a word start, then a line start,
    /// then the very beginning) until the rules leave the result unchanged, so a
    /// cut can never split a placeholder or a URL into something a second pass
    /// would rewrite. That is what keeps redaction idempotent.
    func truncate(_ text: String, limit: Int) -> String {
        let total = text.count
        guard total > limit else { return text }
        let characters = Array(text)
        let keep = max(0, limit - Self.suffix(removed: total).count)
        for cut in Self.candidateCuts(characters, keep: keep) {
            let candidate = String(characters[0..<cut]) + Self.suffix(removed: total - cut)
            if RedactionScanner.apply(candidate, allowlistedIdentifiers: allowlistedIdentifiers) == candidate { return candidate }
        }
        return Self.suffix(removed: total)
    }

    static func suffix(removed: Int) -> String {
        "…[+\(removed)]"
    }

    private static func candidateCuts(_ characters: [Character], keep: Int) -> [Int] {
        var wordStart = keep
        while wordStart > 0, !characters[wordStart - 1].isWhitespace { wordStart -= 1 }
        var lineStart = wordStart
        while lineStart > 0, !characters[lineStart - 1].isNewline { lineStart -= 1 }
        var cuts: [Int] = []
        for cut in [keep, wordStart, lineStart, 0] where cuts.last != cut {
            cuts.append(cut)
        }
        return cuts
    }
}

// MARK: - Sensitive key names

/// Key names whose values are secrets, matched case-insensitively.
enum SensitiveKeys {
    /// A key containing any of these is sensitive.
    static let fragments = [
        "token", "secret", "password", "passwd", "apikey", "api_key", "api-key",
        "authorization", "cookie", "signature",
    ]

    static func matches(_ key: String) -> Bool {
        let lower = key.lowercased()
        if lower.hasPrefix("x-amz-") || lower.hasPrefix("x_amz_") { return true }
        if fragments.contains(where: { lower.contains($0) }) { return true }
        // `sig` only as a whole component, so `signal` or `design` stay readable.
        return lower.split(whereSeparator: { "_-.".contains($0) }).contains("sig")
    }

    /// Header-style keys whose unquoted value runs to the end of the line
    /// (`Authorization: Basic abc`, `Cookie: a=b; c=d`).
    static func valueRunsToLineEnd(_ key: String) -> Bool {
        let lower = key.lowercased()
        return lower.contains("authorization") || lower.contains("cookie")
    }
}
