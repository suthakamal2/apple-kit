import Foundation

/// The last application state written by the shell. Stored separately from the
/// upload journal so acknowledging log records cannot erase exit evidence.
public struct SessionMarker: Codable, Sendable, Equatable {
    public enum State: String, Codable, Sendable {
        case active, inactive, background
    }

    public let sid: String
    public let state: State
    public let markedAt: Double
    public let ageSeconds: Double

    public init(sid: String, state: State, markedAt: Double, ageSeconds: Double) {
        self.sid = sid
        self.state = state
        self.markedAt = markedAt
        self.ageSeconds = ageSeconds
    }
}
