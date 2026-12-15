import Foundation

/// Poll-interval policy for the debug bridge under persistent auth failure.
///
/// A device whose token is rejected (HTTP 401) would otherwise retry every `base`
/// seconds forever. After `threshold` consecutive rejections the delay doubles per
/// further failure up to `cap`, and `needsRepair` turns true so the app can say the
/// device must be re-paired. Any success resets it. Pure value type, no I/O.
public struct AuthBackoff: Sendable, Equatable {
    public let base: Double
    public let cap: Double
    public let threshold: Int
    public private(set) var consecutiveFailures: Int = 0

    public init(base: Double = 20, cap: Double = 1800, threshold: Int = 3) {
        self.base = base
        self.cap = cap
        self.threshold = max(1, threshold)
    }

    public var needsRepair: Bool { consecutiveFailures >= threshold }

    /// Seconds to wait before the next cycle.
    public var delay: Double {
        guard needsRepair else { return base }
        let doublings = min(consecutiveFailures - threshold + 1, 30)
        return min(cap, base * pow(2, Double(doublings)))
    }

    public mutating func recordAuthFailure() { consecutiveFailures += 1 }
    public mutating func recordSuccess() { consecutiveFailures = 0 }
}
