/// ASCII byte classes used by `RedactionScanner`. Bytes of non-ASCII
/// characters (0x80 and above) belong to none of the ASCII classes.
enum Bytes {
    static let equals = UInt8(ascii: "=")
    static let colon = UInt8(ascii: ":")
    static let doubleQuote = UInt8(ascii: "\"")
    static let singleQuote = UInt8(ascii: "'")
    static let backslash = UInt8(ascii: "\\")
    static let slash = UInt8(ascii: "/")
    static let at = UInt8(ascii: "@")
    static let dot = UInt8(ascii: ".")
    static let hyphen = UInt8(ascii: "-")
    static let underscore = UInt8(ascii: "_")
    static let plus = UInt8(ascii: "+")
    static let percent = UInt8(ascii: "%")
    static let question = UInt8(ascii: "?")
    static let hash = UInt8(ascii: "#")

    private static let valueDelimiters = Array("&,;\"')}><|\\".utf8)
    private static let urlTerminators = Array("\"'<>`\\".utf8)
    /// Bearer token bytes beyond alphanumerics; a superset of the word bytes,
    /// so a token always ends at a non-word byte.
    private static let bearerExtras = Array("-._~+/=%".utf8)

    static func isAlpha(_ b: UInt8) -> Bool {
        let folded = b | 0x20
        return folded >= 0x61 && folded <= 0x7A
    }

    static func isDigit(_ b: UInt8) -> Bool { b >= 0x30 && b <= 0x39 }

    static func isAlnum(_ b: UInt8) -> Bool { isAlpha(b) || isDigit(b) }

    static func isHex(_ b: UInt8) -> Bool {
        let folded = b | 0x20
        return isDigit(b) || (folded >= 0x61 && folded <= 0x66)
    }

    /// base64url / hex run characters.
    static func isRun(_ b: UInt8) -> Bool { isAlnum(b) || b == hyphen || b == underscore }

    /// Word characters: a rule may only start after a non-word byte.
    static func isWord(_ b: UInt8) -> Bool { isRun(b) || b == dot || b == percent || b == plus }

    static func isKey(_ b: UInt8) -> Bool { isRun(b) || b == dot }

    static func isDomain(_ b: UInt8) -> Bool { isAlnum(b) || b == hyphen || b == dot }

    static func isSchemeChar(_ b: UInt8) -> Bool { isAlnum(b) || b == plus || b == dot || b == hyphen }

    static func isSpace(_ b: UInt8) -> Bool { b == 0x20 || b == 0x09 }

    static func isLineEnd(_ b: UInt8) -> Bool { b == 0x0A || b == 0x0D }

    /// Ends an unquoted `key=value` value: whitespace, controls and `&,;"')}><|\`.
    static func isValueDelimiter(_ b: UInt8) -> Bool {
        b <= 0x20 || b == 0x7F || valueDelimiters.contains(b)
    }

    /// Ends a URL: whitespace, controls and `"'<>` plus backtick and backslash.
    static func endsURL(_ b: UInt8) -> Bool {
        b <= 0x20 || b == 0x7F || urlTerminators.contains(b)
    }

    static func endsAuthority(_ b: UInt8) -> Bool { b == slash || b == question || b == hash }

    static func startsQuery(_ b: UInt8) -> Bool { b == question || b == hash }

    static func isBearerToken(_ b: UInt8) -> Bool { isAlnum(b) || bearerExtras.contains(b) }

    static func lower(_ b: UInt8) -> UInt8 { isAlpha(b) ? b | 0x20 : b }
}
