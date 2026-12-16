#!/bin/sh
set -eu
cd "$(dirname "$0")/.."

xcrun swiftc -typecheck -parse-as-library -suppress-warnings \
    -target "$(uname -m)-apple-macosx14.0" -module-cache-path dist/swift-module-cache \
    macos/Snapshot.swift macos/Workspace.swift macos/SnapshotRefresh.swift macos/Markdown.swift macos/ChiefAttachments.swift macos/ChiefChat.swift macos/ProjectSettings.swift macos/ShapeMonitor.swift

for test in tests/workspace.swift tests/instance_settings.swift tests/wiki_snapshot.swift tests/background_snapshots.swift; do
    cat macos/Snapshot.swift macos/Workspace.swift macos/SnapshotRefresh.swift "$test" | \
        xcrun swift -module-cache-path dist/swift-module-cache -
done

cat macos/Snapshot.swift macos/Markdown.swift macos/ChiefAttachments.swift macos/ChiefChat.swift tests/chief_chat.swift | \
    xcrun swift -module-cache-path dist/swift-module-cache -
