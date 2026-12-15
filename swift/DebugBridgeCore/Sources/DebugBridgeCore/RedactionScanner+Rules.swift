import Foundation

/// Email and long-run rules of `RedactionScanner`.
extension RedactionScanner {

    // MARK: - Email addresses

    mutating func matchEmail(_ i: Int, _ end: Int) -> Int? {
        var p = i
        while p < end, Bytes.isWord(input[p]) { p += 1 }
        guard p > i, p < end, input[p] == Bytes.at else { return nil }
        let domainStart = p + 1
        var q = domainStart
        while q < end, Bytes.isDomain(input[q]) { q += 1 }
        q = trimDomain(domainStart, q)
        // `a@b.com.1`: back off one label at a time until the domain is valid.
        while q > domainStart, !isEmailDomain(domainStart, q) {
            guard let lastDot = input[domainStart..<q].lastIndex(of: Bytes.dot) else { return nil }
            q = trimDomain(domainStart, lastDot)
        }
        guard q > domainStart else { return nil }
        output.append(contentsOf: Self.emailPlaceholder)
        return wordEnd(q, end)
    }

    /// The end of the word containing `p`. Every replacement swallows the rest
    /// of its word, so a placeholder is never followed by a word byte: a second
    /// pass then sees exactly the same word starts, which keeps redaction
    /// idempotent.
    func wordEnd(_ p: Int, _ end: Int) -> Int {
        var q = p
        while q < end, Bytes.isWord(input[q]) { q += 1 }
        return q
    }

    private func trimDomain(_ start: Int, _ end: Int) -> Int {
        var q = end
        while q > start, input[q - 1] == Bytes.dot || input[q - 1] == Bytes.hyphen { q -= 1 }
        return q
    }

    /// At least one dot, no leading dot, and a final label of two or more letters.
    private func isEmailDomain(_ start: Int, _ end: Int) -> Bool {
        guard end > start, input[start] != Bytes.dot,
              let lastDot = input[start..<end].lastIndex(of: Bytes.dot) else { return false }
        let label = input[(lastDot + 1)..<end]
        return label.count >= 2 && label.allSatisfy(Bytes.isAlpha)
    }

    // MARK: - Long base64url / hex runs

    /// Emit the run starting at `i`. A run of 32+ bytes is a secret, except
    /// for UUIDs, which are kept along with short pieces between them, so
    /// `req_<uuid>` stays readable. The first long piece and the rest of its
    /// word become `[redacted:<length>]`.
    mutating func emitRun(_ i: Int, _ end: Int) -> Int {
        var j = i
        while j < end, Bytes.isRun(input[j]) { j += 1 }
        guard j - i >= Self.longRun else {
            output.append(contentsOf: input[i..<j])
            return j
        }
        // The entire candidate run must equal a catalogue key. A changed
        // character or an added prefix/suffix still follows the secret rule.
        if allowlistedIdentifiers.contains(String(decoding: input[i..<j], as: UTF8.self)) {
            output.append(contentsOf: input[i..<j])
            return j
        }
        if isHealthKitIdentifier(i, j) {
            output.append(contentsOf: input[i..<j])
            return j
        }
        var pieceStart = i
        var p = i
        while p + 36 <= j {
            guard isUUID(at: p), p == i || !Bytes.isAlnum(input[p - 1]), p + 36 == j || !Bytes.isAlnum(input[p + 36])
            else {
                p += 1
                continue
            }
            if p - pieceStart >= Self.longRun { return redactToWordEnd(pieceStart, end) }
            output.append(contentsOf: input[pieceStart..<(p + 36)])
            p += 36
            pieceStart = p
        }
        if j - pieceStart >= Self.longRun { return redactToWordEnd(pieceStart, end) }
        output.append(contentsOf: input[pieceStart..<j])
        return j
    }

    /// Only the three public HealthKit type namespaces are exempted. The
    /// suffix must be a short Pascal-case identifier; arbitrary long words,
    /// hex, base64 and keys with punctuation still take the secret path.
    private func isHealthKitIdentifier(_ start: Int, _ end: Int) -> Bool {
        let prefixes = ["HKCorrelationTypeIdentifier", "HKQuantityTypeIdentifier", "HKCategoryTypeIdentifier"]
        for prefix in prefixes {
            let bytes = Array(prefix.utf8)
            let suffix = start + bytes.count
            guard suffix < end, end - suffix <= 32,
                  input[start..<suffix].elementsEqual(bytes),
                  input[suffix] >= UInt8(ascii: "A"), input[suffix] <= UInt8(ascii: "Z"),
                  input[suffix..<end].allSatisfy(Bytes.isAlnum)
            else { continue }
            return true
        }
        return false
    }

    private mutating func redactToWordEnd(_ start: Int, _ end: Int) -> Int {
        let stop = wordEnd(start, end)
        output.append(contentsOf: Array("[redacted:\(stop - start)]".utf8))
        return stop
    }

    /// 8-4-4-4-12 hex digits.
    private func isUUID(at p: Int) -> Bool {
        for offset in 0..<36 {
            let byte = input[p + offset]
            switch offset {
            case 8, 13, 18, 23:
                if byte != Bytes.hyphen { return false }
            default:
                if !Bytes.isHex(byte) { return false }
            }
        }
        return true
    }
}
