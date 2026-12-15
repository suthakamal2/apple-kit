// swift-tools-version:6.0
import PackageDescription

// DebugBridgeCore — the portable, Foundation-only logic for the on-device debug bridge.
//
// The bridge captures logs and state snapshots and streams them to a backend
// over its own connection, and executes simple commands pulled from the backend.
//
// Deliberately free of Apple frameworks (no UIKit / SwiftUI / os.Logger / Network)
// so it builds and unit-tests on Linux (e.g. a swift:6.0 container in CI).
// The Apple-bound pieces — actual networking (URLSession/Network.framework), OS log
// capture, and UI — live in the Shell target and depend on this package for all
// logic. Networking is injected via the DebugTransport protocol.
let package = Package(
    name: "DebugBridgeCore",
    // Platform floor for when this package is consumed by the Apple Shell targets.
    // Linux ignores `platforms:` entirely, so the package builds and tests there unchanged.
    platforms: [.iOS(.v17), .macOS(.v13)],
    products: [
        .library(name: "DebugBridgeCore", targets: ["DebugBridgeCore"]),
    ],
    targets: [
        .target(name: "DebugBridgeCore"),
        .testTarget(name: "DebugBridgeCoreTests", dependencies: ["DebugBridgeCore"]),
    ]
)
