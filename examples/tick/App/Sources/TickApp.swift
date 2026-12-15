import SwiftUI
import TickCore

private struct Clock: TimeSource {
    func now() -> Double { Date().timeIntervalSince1970 }
}

@main
struct TickApp: App {
    @State private var beat = Heartbeat()

    var body: some Scene {
        WindowGroup {
            VStack(spacing: 20) {
                Text(beat.lastTick == 0 ? "Ready" : "Tick recorded")
                    .font(.title)
                    .accessibilityIdentifier("status")
                if beat.lastTick != 0 {
                    Text(Date(timeIntervalSince1970: beat.lastTick), style: .time)
                }
                Button("Tick") {
                    beat = beat.ticked(using: Clock())
                }
                .buttonStyle(.borderedProminent)
                .accessibilityIdentifier("tick")
            }
        }
    }
}
