import Foundation

/// The single-pass byte scanner behind `LogRedactor`.
///
/// Works on UTF-8 bytes. Every rule is ASCII-only, so bytes of non-ASCII
/// characters are copied verbatim and the output is always valid UTF-8 (spans
/// are only ever replaced between ASCII positions).
///
/// Rules are tried only at a word start (the first byte, or a byte after a
/// non-word byte) and each one scans at most the word it starts on plus what it
/// consumes, so the whole pass is linear in the input length.
struct RedactionScanner {
    let input: [UInt8]
    let allowlistedIdentifiers: Set<String>
    var output: [UInt8] = []

    static let placeholder = Array(LogRedactor.placeholder.utf8)
    static let emailPlaceholder = Array("[email]".utf8)
    private static let bearer = Array("bearer".utf8)
    private static let authSchemes = [Array("bearer ".utf8), Array("basic ".utf8)]
    /// A run of this many base64url/hex bytes (that is not a UUID) is a secret.
    static let longRun = 32

    private init(_ text: String, allowlistedIdentifiers: Set<String>) {
        input = Array(text.utf8)
        self.allowlistedIdentifiers = allowlistedIdentifiers
        output.reserveCapacity(input.count)
    }

    /// Apply every rule to `text` (no truncation).
    static func apply(_ text: String, allowlistedIdentifiers: Set<String> = []) -> String {
        var scanner = RedactionScanner(text, allowlistedIdentifiers: allowlistedIdentifiers)
        scanner.scan(0, scanner.input.count, allowURL: true)
        return String(decoding: scanner.output, as: UTF8.self)
    }

    // MARK: - Main loop

    private mutating func scan(_ start: Int, _ end: Int, allowURL: Bool) {
        var i = start
        while i < end {
            if i == start || !Bytes.isWord(input[i - 1]), let next = matchRule(i, end, allowURL: allowURL) {
                i = next
            } else if Bytes.isRun(input[i]), i == start || !Bytes.isRun(input[i - 1]) {
                i = emitRun(i, end)
            } else {
                output.append(input[i])
                i += 1
            }
        }
    }

    /// Try each rule at a word start. On a match, append the replacement and
    /// return the index just past the consumed input.
    private mutating func matchRule(_ i: Int, _ end: Int, allowURL: Bool) -> Int? {
        if let next = matchKeyValue(i, end) { return next }
        if allowURL, let next = matchURL(i, end) { return next }
        if let next = matchBearer(i, end) { return next }
        return matchEmail(i, end)
    }

    // MARK: - key=value, "key": "value", Authorization: …

    private mutating func matchKeyValue(_ i: Int, _ end: Int) -> Int? {
        var p = i + quoteLength(i, end)
        let keyStart = p
        while p < end, Bytes.isKey(input[p]) { p += 1 }
        let keyEnd = p
        guard keyEnd > keyStart else { return nil }
        p = skipSpaces(p + quoteLength(p, end), end)
        guard p < end, input[p] == Bytes.equals || input[p] == Bytes.colon else { return nil }
        let key = String(decoding: input[keyStart..<keyEnd], as: UTF8.self)
        guard SensitiveKeys.matches(key) else { return nil }
        p = skipSpaces(p + 1, end)
        let quote = quoteLength(p, end)
        let valueStart = p + quote
        let valueEnd: Int
        if quote > 0 {
            valueEnd = quotedEnd(valueStart, end, quote: Array(input[p..<valueStart]))
        } else if SensitiveKeys.valueRunsToLineEnd(key) || startsAuthScheme(valueStart, end) {
            valueEnd = lineEnd(valueStart, end)
        } else {
            valueEnd = delimitedEnd(valueStart, end)
        }
        guard valueEnd > valueStart else { return nil }
        output.append(contentsOf: input[i..<keyStart])
        emitRuns(keyStart, keyEnd)
        output.append(contentsOf: input[keyEnd..<valueStart])
        output.append(contentsOf: Self.placeholder)
        return valueEnd
    }

    /// Copy `start..<end`, applying only the long-run rule (for key names).
    private mutating func emitRuns(_ start: Int, _ end: Int) {
        var p = start
        while p < end {
            if Bytes.isRun(input[p]), p == start || !Bytes.isRun(input[p - 1]) {
                p = emitRun(p, end)
            } else {
                output.append(input[p])
                p += 1
            }
        }
    }

    /// `Bearer x` or `Basic x` as an unquoted value: redact the whole rest of the line.
    private func startsAuthScheme(_ p: Int, _ end: Int) -> Bool {
        Self.authSchemes.contains { hasPrefixIgnoringCase($0, at: p, end) }
    }

    private func hasPrefixIgnoringCase(_ lowered: [UInt8], at p: Int, _ end: Int) -> Bool {
        guard p + lowered.count <= end else { return false }
        for (offset, byte) in lowered.enumerated() where Bytes.lower(input[p + offset]) != byte {
            return false
        }
        return true
    }

    /// Length of an opening quote at `p`: `"`, `'` or an escaped `\"`.
    private func quoteLength(_ p: Int, _ end: Int) -> Int {
        guard p < end else { return 0 }
        if input[p] == Bytes.doubleQuote || input[p] == Bytes.singleQuote { return 1 }
        if input[p] == Bytes.backslash, p + 1 < end, input[p + 1] == Bytes.doubleQuote { return 2 }
        return 0
    }

    /// Index of the closing quote (or the line end when unterminated).
    private func quotedEnd(_ start: Int, _ end: Int, quote: [UInt8]) -> Int {
        var p = start
        while p < end, !Bytes.isLineEnd(input[p]) {
            if quote.count == 2 {
                if input[p] == Bytes.backslash, p + 1 < end, input[p + 1] == quote[1] { return p }
            } else if input[p] == quote[0] {
                return p
            } else if input[p] == Bytes.backslash, p + 1 < end, !Bytes.isLineEnd(input[p + 1]) {
                p += 1
            }
            p += 1
        }
        return p
    }

    private func lineEnd(_ start: Int, _ end: Int) -> Int {
        var p = start
        while p < end, !Bytes.isLineEnd(input[p]) { p += 1 }
        return p
    }

    private func delimitedEnd(_ start: Int, _ end: Int) -> Int {
        var p = start
        while p < end, !Bytes.isValueDelimiter(input[p]) { p += 1 }
        return p
    }

    private func skipSpaces(_ start: Int, _ end: Int) -> Int {
        var p = start
        while p < end, Bytes.isSpace(input[p]) { p += 1 }
        return p
    }

    // MARK: - URLs

    /// `scheme://userinfo@host/path?query#fragment`: userinfo and everything
    /// from the first `?` (or `#`) become `[redacted]`; host and path go
    /// through the other rules.
    private mutating func matchURL(_ i: Int, _ end: Int) -> Int? {
        guard Bytes.isAlpha(input[i]) else { return nil }
        var p = i + 1
        while p < end, Bytes.isSchemeChar(input[p]) { p += 1 }
        guard p + 2 < end, input[p] == Bytes.colon, input[p + 1] == Bytes.slash, input[p + 2] == Bytes.slash
        else { return nil }
        let authorityStart = p + 3
        var urlEnd = authorityStart
        while urlEnd < end, !Bytes.endsURL(input[urlEnd]) { urlEnd += 1 }
        guard urlEnd > authorityStart else { return nil }
        let authorityEnd = firstIndex(authorityStart, urlEnd, where: Bytes.endsAuthority)
        let queryStart = firstIndex(authorityEnd, urlEnd, where: Bytes.startsQuery)
        output.append(contentsOf: input[i..<authorityStart])
        var hostStart = authorityStart
        if let at = input[authorityStart..<authorityEnd].lastIndex(of: Bytes.at), at > authorityStart {
            output.append(contentsOf: Self.placeholder)
            hostStart = at
        }
        // Host and path are scanned separately so a replacement can never
        // remove the `/` that ends the authority (a second pass would then see
        // a different authority).
        scan(hostStart, authorityEnd, allowURL: false)
        scan(authorityEnd, queryStart, allowURL: false)
        if queryStart + 1 < urlEnd {
            output.append(input[queryStart])
            output.append(contentsOf: Self.placeholder)
        } else if queryStart < urlEnd {
            output.append(input[queryStart])
        }
        return urlEnd
    }

    private func firstIndex(_ start: Int, _ end: Int, where predicate: (UInt8) -> Bool) -> Int {
        var p = start
        while p < end, !predicate(input[p]) { p += 1 }
        return p
    }

    // MARK: - Bearer tokens

    private mutating func matchBearer(_ i: Int, _ end: Int) -> Int? {
        guard hasPrefixIgnoringCase(Self.bearer, at: i, end) else { return nil }
        let spaceStart = i + Self.bearer.count
        let tokenStart = skipSpaces(spaceStart, end)
        guard tokenStart > spaceStart else { return nil }
        var p = tokenStart
        while p < end, Bytes.isBearerToken(input[p]) { p += 1 }
        guard p > tokenStart else { return nil }
        output.append(contentsOf: input[i..<tokenStart])
        output.append(contentsOf: Self.placeholder)
        return p
    }
}
