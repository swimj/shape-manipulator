#!/bin/sh
set -eu
cd "$(dirname "$0")/.."

xcrun swiftc -typecheck -parse-as-library -suppress-warnings \
    -target "$(uname -m)-apple-macosx14.0" -module-cache-path dist/swift-module-cache \
    macos/Snapshot.swift macos/SnapshotRefresh.swift macos/ShapeMonitor.swift

cat macos/Snapshot.swift macos/SnapshotRefresh.swift tests/wiki_snapshot.swift | \
    xcrun swift -module-cache-path dist/swift-module-cache -
