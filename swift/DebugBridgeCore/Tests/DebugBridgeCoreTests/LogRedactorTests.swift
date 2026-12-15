import XCTest
@testable import DebugBridgeCore

final class LogRedactorTests: XCTestCase {
    func testExactDescriptorAllowlistPreservesOnlyWholeIdentifiers() {
        let identifier = "rapidPoundingOrFlutteringHeartbeat" // 34 characters
        let longHealthKitIdentifier = "HKQuantityTypeIdentifierAppleSleepingBreathingDisturbances"
        let redactor = LogRedactor(allowlistedIdentifiers: [identifier, longHealthKitIdentifier])
        XCTAssertEqual(redactor.redact("descriptor=\(identifier)"), "descriptor=\(identifier)")
        XCTAssertEqual(redactor.redact("Observed \(identifier)."), "Observed \(identifier).")
        XCTAssertEqual(redactor.redact("descriptor=\(identifier)X"), "descriptor=[redacted:35]")
        XCTAssertEqual(redactor.redact("descriptor=x\(identifier)y"), "descriptor=[redacted:36]")
        XCTAssertEqual(redactor.redact("token=\(identifier)"), "token=[redacted]")
        XCTAssertEqual(redactor.redact("type=\(longHealthKitIdentifier)"), "type=\(longHealthKitIdentifier)")
        XCTAssertEqual(redactor.redact(redactor.redact("descriptor=\(identifier)")), "descriptor=\(identifier)")

        let empty = LogRedactor(allowlistedIdentifiers: [])
        for text in ["descriptor=\(identifier)", "Observed \(identifier)."] {
            XCTAssertEqual(empty.redact(text), LogRedactor.standard.redact(text))
            XCTAssertFalse(empty.redact(text).contains(identifier))
        }
    }

    func testHealthKitIdentifiersRemainReadableWithoutExemptingSecrets() {
        let redactor = LogRedactor.standard
        for identifier in [
            "HKCorrelationTypeIdentifierBloodPressure",
            "HKQuantityTypeIdentifierDietaryVitaminB12",
            "HKCategoryTypeIdentifierSleepAnalysis",
            "appleSleepingWristTemperature",
            "bloodPressureCorrelation",
            "distanceWalkingRunning",
        ] {
            XCTAssertEqual(redactor.redact(identifier), identifier)
        }
        for secret in [
            "0123456789abcdef0123456789abcdef01234567",
            "aB3dE5fG7hI9jK1lM3nO5pQ7rS9tU1vW3xY5z+/=",
            ["eyJhbGciOiJIUzI1NiJ9", "eyJzdWIiOiIxMjM0NTY3ODkwIn0", syntheticSignature].joined(separator: "."),
            "Bearer aB3dE5fG7hI9jK1lM3nO5pQ7rS9tU1vW3xY5z",
            "aB3dE5fG7hI9jK1lM3nO5pQ7rS9tU1vW3xY5z",
            "QzvMkrTpnLxqWbfHjdRsyVcgNpmXtrKq",
        ] {
            let result = redactor.redact(secret)
            XCTAssertFalse(result.contains(secret), secret)
            XCTAssertTrue(result.contains("[redacted"), secret)
        }
    }
    // Keep realistic segment lengths without storing signed tokens in the test suite.
    private let syntheticSignature = String(repeating: "x", count: 43)
    private let redactor = LogRedactor.standard
    private let uuid = "123e4567-e89b-12d3-a456-426614174000"
    private let hex40 = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b"

    // MARK: - Redaction table, row by row

    func testBearerToken() {
        XCTAssertEqual(redactor.redact("Bearer abc.def-123"), "Bearer [redacted]")
        XCTAssertEqual(redactor.redact("sent bearer  abc/def+g== ok"), "sent bearer  [redacted] ok")
    }

    func testAuthorizationHeaderToEndOfLine() {
        XCTAssertEqual(redactor.redact("Authorization: anything to end of line"), "Authorization: [redacted]")
        XCTAssertEqual(
            redactor.redact("GET /x\nauthorization: Basic dXNlcjpwYXNz\nAccept: */*"),
            "GET /x\nauthorization: [redacted]\nAccept: */*"
        )
    }

    func testURLQueryAndFragment() {
        XCTAssertEqual(redactor.redact("https://h/p?a=1&t=2#x"), "https://h/p?[redacted]")
        XCTAssertEqual(redactor.redact("https://h/p#access_token=abc"), "https://h/p#[redacted]")
        XCTAssertEqual(
            redactor.redact("GET https://api.example.com/v1/items?token=abc&page=2 failed"),
            "GET https://api.example.com/v1/items?[redacted] failed"
        )
        XCTAssertEqual(redactor.redact("https://h/p? done"), "https://h/p? done")
    }

    func testURLUserinfo() {
        XCTAssertEqual(redactor.redact("https://user:pw@h/p"), "https://[redacted]@h/p")
        XCTAssertEqual(redactor.redact("postgres://svc:s3cr3t@db.internal:5432/app"), "postgres://[redacted]@db.internal:5432/app")
        // Redacting inside the authority must not move where the authority ends.
        XCTAssertEqual(redactor.redact("http://token=a/b;user@h"), "http://token=[redacted]/b;user@h")
    }

    func testSensitiveKeyValueForms() {
        let keys = [
            "token", "secret", "password", "passwd", "api_key", "apikey", "api-key", "authorization",
            "cookie", "signature", "sig", "x-amz-signature", "X-Amz-Credential", "TOKEN", "Password",
            "access_token", "client_secret",
        ]
        for key in keys {
            XCTAssertEqual(redactor.redact("\(key)=s3cr3t"), "\(key)=[redacted]", key)
            XCTAssertEqual(redactor.redact("{\"\(key)\": \"s3cr3t\"}"), "{\"\(key)\": \"[redacted]\"}", key)
        }
        XCTAssertEqual(redactor.redact("login password = hunter2, user=bob"), "login password = [redacted], user=bob")
        XCTAssertEqual(redactor.redact("{\\\"token\\\":\\\"abc\\\",\\\"n\\\":1}"), "{\\\"token\\\":\\\"[redacted]\\\",\\\"n\\\":1}")
        XCTAssertEqual(redactor.redact("token: Bearer abc def"), "token: [redacted]")
    }

    func testNonSensitiveKeysAreKept() {
        let text = "signal=strong design=flat user=bob seq=42 sid=a1b2c3d4"
        XCTAssertEqual(redactor.redact(text), text)
    }

    func testLongRunsAreRedactedWithLength() {
        XCTAssertEqual(redactor.redact("sha1 \(hex40) done"), "sha1 [redacted:40] done")
        let jwt = ["eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", "eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4ifQ", syntheticSignature].joined(separator: ".")
        XCTAssertEqual(redactor.redact(jwt), "[redacted:127]")
        // A secret-looking key name is redacted too; the value still is.
        XCTAssertEqual(redactor.redact("\(hex40).authorization: v"), "[redacted:54]: [redacted]")
        let thirtyOne = String(repeating: "a", count: 31)
        XCTAssertEqual(redactor.redact(thirtyOne), thirtyOne)
        XCTAssertEqual(redactor.redact(String(repeating: "a", count: 32)), "[redacted:32]")
    }

    func testEmailAddresses() {
        XCTAssertEqual(redactor.redact("contact jane.doe+x@example.co.uk now"), "contact [email] now")
        XCTAssertEqual(redactor.redact("mail a@b.com, thanks"), "mail [email], thanks")
        XCTAssertEqual(redactor.redact("user@localhost stays"), "user@localhost stays")
        // A match never ends mid-word: the rest of the word goes with it.
        XCTAssertEqual(redactor.redact("x a@b.com.1 y"), "x [email] y")
        XCTAssertEqual(redactor.redact("a@b.com_Authorization: v"), "[email]: v")
    }

    func testTruncationSuffix() {
        let input = String(repeating: "word ", count: 1000)   // 5000 characters
        let output = redactor.redact(input)
        XCTAssertLessThanOrEqual(output.count, 2000)
        let kept = output.prefix(while: { $0 != "…" }).count
        XCTAssertTrue(output.hasSuffix("…[+\(5000 - kept)]"), String(output.suffix(20)))
        XCTAssertTrue(input.hasPrefix(String(output.prefix(kept))))
    }

    func testTruncationNeverLeavesAPartialPlaceholderOrURL() {
        let small = LogRedactor(maxMessageLength: 40, maxFieldLength: 40)
        // A cut inside `?[redacted]` would be re-redacted on a second pass, so
        // the cut moves back to the start of the URL's word.
        let url = small.redact("aaaa https://host.example/path?q=1 " + String(repeating: "b", count: 50))
        XCTAssertEqual(url, "aaaa …[+50]")
        XCTAssertEqual(small.redact(url), url)
        // A cut right after `Authorization:` would expose the suffix as a value.
        let header = small.redact(String(repeating: "x ", count: 10) + "Authorization: Basic abcdef")
        XCTAssertEqual(header, "x x x x x x x x x x …[+25]")
        XCTAssertEqual(small.redact(header), header)
    }

    // MARK: - Preservation

    func testUUIDsAndShortIdentifiersStayReadable() {
        for text in [
            "device \(uuid) ok",
            "req_\(uuid)",
            "\(uuid.uppercased())-\(uuid)",
            "sid=a1b2c3d4 seq=42 sha=3dcf4e655dda build 212",
        ] {
            XCTAssertEqual(redactor.redact(text), text)
        }
        XCTAssertEqual(redactor.redact("\(uuid)_\(hex40)"), "\(uuid)[redacted:41]")
        // A long piece swallows the rest of its word, UUIDs included.
        XCTAssertEqual(redactor.redact("\(hex40)_\(uuid) x"), "[redacted:77] x")
    }

    func testNonASCIIIsPreserved() {
        let text = "café ✓ 日本語 — naïve 🎉 Ünïcödé Ελληνικά"
        XCTAssertEqual(redactor.redact(text), text)
        XCTAssertEqual(redactor.redact("日本語 token=abc 🎉"), "日本語 token=[redacted] 🎉")
        XCTAssertEqual(redactor.redact("こんにちは https://h/パス?q=秘密 です"), "こんにちは https://h/パス?[redacted] です")
        let emoji = String(repeating: "🎉", count: 3000)
        let cut = redactor.redact(emoji)
        XCTAssertLessThanOrEqual(cut.count, 2000)
        XCTAssertTrue(cut.hasPrefix("🎉🎉"))
    }

    // MARK: - Fields

    func testFieldRedaction() {
        let fields = [
            "password": "hunter2", "note": "Bearer abc", "count": "3", "x-amz-date": "20261109",
            "signal": "strong", "empty_token": "", "url": "https://u:p@h/x?token=1",
        ]
        XCTAssertEqual(redactor.redact(fields: fields), [
            "password": "[redacted]", "note": "Bearer [redacted]", "count": "3", "x-amz-date": "[redacted]",
            "signal": "strong", "empty_token": "", "url": "https://[redacted]@h/x?[redacted]",
        ])
        let long = redactor.redact(fields: ["detail": String(repeating: "word ", count: 200)])["detail"] ?? ""
        XCTAssertLessThanOrEqual(long.count, 500)
        XCTAssertTrue(long.contains("…[+"))
    }

    // MARK: - Idempotence and cost

    func testTableIsIdempotent() {
        let inputs = [
            "Bearer abc.def-123", "Authorization: x y", "https://h/p?a=1&t=2#x", "https://user:pw@h/p",
            "token=abc", "\"password\": \"x\"", hex40, "a@b.com", String(repeating: "word ", count: 1000),
            "[redacted] [redacted:40] [email] …[+3]",
        ]
        for input in inputs {
            let once = redactor.redact(input)
            XCTAssertEqual(redactor.redact(once), once, input)
        }
    }

    func testGeneratedInputsAreIdempotent() {
        let fragments = [
            "Bearer ", "bearer\t", "Basic ", "abc.def-123", "Authorization:", "Authorization: ", "Cookie: ",
            "https://", "http://", "ftp+x://", "user:pw@", "h.example.com", "/p", "?", "#", "?a=1&t=2", "token=",
            "TOKEN =", "\"password\": \"", "\"", "'", "\\\"", "\\", "x@example.com", "@b.co", ".com", "user@",
            uuid, uuid.uppercased(), hex40, String(hex40.prefix(32)), "café", "日本", "é", " ", "\t", "\n", "\r\n",
            "=", ":", "[redacted]", "[redacted:40]", "[email]", "…[+3]", "-", "_", ".", "@", "a", "Z9", "%", "%20",
            "+", "~", "==", "sig=", "x-amz-date:", "x-amz-", "req_", "(", ")", "&", ",", ";", "/", "<", ">", "`",
            "{", "}", "[", "]",
        ]
        var rng = SplitMix64(seed: 0x5EED)
        let small = LogRedactor(maxMessageLength: 40, maxFieldLength: 40)
        for _ in 0..<4000 {
            var text = ""
            for _ in 0..<(1 + rng.next(below: 40)) {
                text += fragments[rng.next(below: fragments.count)]
            }
            let pass = RedactionScanner.apply(text)
            XCTAssertEqual(RedactionScanner.apply(pass), pass, "single pass, input: \(text.debugDescription)")
            for candidate in [redactor, small] {
                let once = candidate.redact(text)
                XCTAssertEqual(candidate.redact(once), once, "input: \(text.debugDescription)")
                XCTAssertLessThanOrEqual(once.count, candidate.maxMessageLength)
            }
        }
    }

    func testPathologicalInputsFinish() {
        let inputs = [
            String(repeating: "password ", count: 30_000),
            String(repeating: "a", count: 300_000),
            "a@" + String(repeating: "b.", count: 100_000),
            String(repeating: "http://", count: 40_000),
            String(repeating: "Bearer ", count: 40_000),
            String(repeating: "\"token\":", count: 30_000),
        ]
        for input in inputs {
            XCTAssertLessThanOrEqual(redactor.redact(input).count, 2000)
        }
    }
}

/// Deterministic PRNG for generated inputs.
struct SplitMix64 {
    private var state: UInt64

    init(seed: UInt64) { state = seed }

    mutating func next() -> UInt64 {
        state &+= 0x9E37_79B9_7F4A_7C15
        var z = state
        z = (z ^ (z >> 30)) &* 0xBF58_476D_1CE4_E5B9
        z = (z ^ (z >> 27)) &* 0x94D0_49BB_1331_11EB
        return z ^ (z >> 31)
    }

    mutating func next(below bound: Int) -> Int {
        Int(next() % UInt64(bound))
    }
}
