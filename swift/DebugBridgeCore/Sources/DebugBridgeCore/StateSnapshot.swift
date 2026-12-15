import Foundation

/// A point-in-time snapshot of the app's diagnostic state, safe to transmit
/// to the debug backend. Designed to carry only non-secret information; the
/// `redacted()` helper strips any config key whose name looks like a secret.
public struct StateSnapshot: Codable, Sendable {
    /// A stable identifier for this device/install (e.g. a UUID stored in
    /// UserDefaults — set by the Shell, opaque here).
    public let deviceId: String

    /// The human-readable app version string (e.g. "1.2.3").
    public let appVersion: String

    /// The git SHA baked in at build time, if available.
    public let buildSha: String?

    /// Unix epoch at the moment the snapshot was taken.
    public let ts: Double

    /// Mirror of non-secret config / UserDefaults values the caller chooses
    /// to expose. The Shell is responsible for pre-filtering secrets before
    /// populating this dict; `redacted()` adds a second safety pass.
    public let config: [String: String]

    /// Last-sync watermarks keyed by domain (e.g. `["health": 1718000000.0]`).
    public let syncWatermarks: [String: Double]

    /// The most recent error strings (newest first, already trimmed by the
    /// Shell to a sane count).
    public let lastErrors: [String]

    public init(
        deviceId: String,
        appVersion: String,
        buildSha: String? = nil,
        ts: Double,
        config: [String: String] = [:],
        syncWatermarks: [String: Double] = [:],
        lastErrors: [String] = []
    ) {
        self.deviceId = deviceId
        self.appVersion = appVersion
        self.buildSha = buildSha
        self.ts = ts
        self.config = config
        self.syncWatermarks = syncWatermarks
        self.lastErrors = lastErrors
    }

    /// Return a copy with any config entry whose key (lowercased) contains
    /// "token", "secret", "key", "password", or "authorization" — or matches
    /// any key `LogRedactor` treats as secret (`cookie`, `passwd`, `sig`,
    /// `x-amz-*`, …) — replaced by the literal string "<redacted>". Remaining
    /// config values and every `lastErrors` entry go through
    /// `LogRedactor.standard`, since error text often carries URLs, tokens and
    /// server response bodies.
    ///
    /// This is a belt-and-suspenders guard; the Shell should already omit
    /// secrets. `DebugBridge.handle(.snapshotState)` applies it before sending.
    public func redacted() -> StateSnapshot {
        let sensitiveSubstrings = ["token", "secret", "key", "password", "authorization"]
        let redactor = LogRedactor.standard
        var safe: [String: String] = [:]
        for (k, v) in config {
            let lower = k.lowercased()
            let isSensitive = sensitiveSubstrings.contains { lower.contains($0) } || SensitiveKeys.matches(k)
            safe[k] = isSensitive ? "<redacted>" : redactor.redact(v, limit: redactor.maxFieldLength)
        }
        return StateSnapshot(
            deviceId: deviceId,
            appVersion: appVersion,
            buildSha: buildSha,
            ts: ts,
            config: safe,
            syncWatermarks: syncWatermarks,
            lastErrors: lastErrors.map { redactor.redact($0) }
        )
    }
}
