import Foundation

// MARK: - DebugCommand

/// Commands the debug backend can send to the on-device bridge.
///
/// JSON discriminator scheme: every value encodes as `{"type": "<type_string>", ...}`
/// where `<type_string>` is the snake_case name of the case.
///
/// Examples:
/// - `{"type":"ping"}`
/// - `{"type":"dump_logs"}`
/// - `{"type":"snapshot_state"}`
/// - `{"type":"trigger_sync","domain":"health"}`
/// - `{"type":"set_flag","name":"verbose","value":true}`
public enum DebugCommand: Sendable, Equatable {
    case ping
    case dumpLogs
    case snapshotState
    case triggerSync(domain: String?)
    case setFlag(name: String, value: Bool)
}

// MARK: - Codable conformance (custom, type-discriminated)

extension DebugCommand: Codable {
    private enum TypeKey: String, Codable {
        case ping
        case dump_logs
        case snapshot_state
        case trigger_sync
        case set_flag
    }

    private enum CodingKeys: String, CodingKey {
        case type
        case domain
        case name
        case value
    }

    public init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let type_ = try container.decode(TypeKey.self, forKey: .type)
        switch type_ {
        case .ping:
            self = .ping
        case .dump_logs:
            self = .dumpLogs
        case .snapshot_state:
            self = .snapshotState
        case .trigger_sync:
            let domain = try container.decodeIfPresent(String.self, forKey: .domain)
            self = .triggerSync(domain: domain)
        case .set_flag:
            let name = try container.decode(String.self, forKey: .name)
            let value = try container.decode(Bool.self, forKey: .value)
            self = .setFlag(name: name, value: value)
        }
    }

    public func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        switch self {
        case .ping:
            try container.encode(TypeKey.ping, forKey: .type)
        case .dumpLogs:
            try container.encode(TypeKey.dump_logs, forKey: .type)
        case .snapshotState:
            try container.encode(TypeKey.snapshot_state, forKey: .type)
        case .triggerSync(let domain):
            try container.encode(TypeKey.trigger_sync, forKey: .type)
            try container.encodeIfPresent(domain, forKey: .domain)
        case .setFlag(let name, let value):
            try container.encode(TypeKey.set_flag, forKey: .type)
            try container.encode(name, forKey: .name)
            try container.encode(value, forKey: .value)
        }
    }
}

// MARK: - CommandEnvelope

/// Wraps a command with a stable ID so responses can be correlated.
public struct CommandEnvelope: Codable, Sendable {
    /// Caller-assigned stable identifier (e.g. UUID string).
    public let id: String
    /// The command to execute.
    public let command: DebugCommand

    public init(id: String, command: DebugCommand) {
        self.id = id
        self.command = command
    }
}

// MARK: - CommandResult

/// The device's response to a single `CommandEnvelope`.
public struct CommandResult: Codable, Sendable {
    /// Mirrors `CommandEnvelope.id` so the backend can correlate.
    public let id: String
    /// `true` if the command completed without error.
    public let ok: Bool
    /// Optional human-readable detail (error message, summary, etc.).
    public let detail: String?
    /// Unix epoch when the result was produced.
    public let ts: Double

    public init(id: String, ok: Bool, detail: String? = nil, ts: Double) {
        self.id = id
        self.ok = ok
        self.detail = detail
        self.ts = ts
    }
}
