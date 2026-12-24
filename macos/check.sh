#!/bin/sh
set -eu
cd "$(dirname "$0")/.."

xcrun swiftc -typecheck -parse-as-library -suppress-warnings \
    -target "$(uname -m)-apple-macosx14.0" -module-cache-path dist/swift-module-cache \
    macos/Snapshot.swift macos/ClientService.swift macos/ConnectionLog.swift macos/ClientChanges.swift macos/ReadStore.swift macos/Workspace.swift macos/Inbox.swift macos/ClientUpdates.swift macos/Merges.swift macos/Banners.swift macos/SnapshotRefresh.swift macos/Markdown.swift macos/ChiefAttachments.swift macos/ClientChat.swift macos/ChiefOutbox.swift macos/ChiefChat.swift macos/ProjectSettings.swift macos/ShapeMonitor.swift

for test in tests/workspace.swift tests/packet_notices.swift tests/instance_settings.swift tests/wiki_snapshot.swift tests/background_snapshots.swift tests/offline_reads.swift tests/ssh_reads.swift; do
    cat macos/Snapshot.swift macos/ClientService.swift macos/ConnectionLog.swift macos/ClientChanges.swift macos/ReadStore.swift macos/Workspace.swift macos/SnapshotRefresh.swift "$test" | \
        xcrun swift -module-cache-path dist/swift-module-cache -
done

for test in tests/merges.swift tests/inbox.swift tests/banners.swift tests/chief_chat.swift; do
    cat macos/Snapshot.swift macos/ClientService.swift macos/ConnectionLog.swift macos/ClientChanges.swift macos/ReadStore.swift macos/Workspace.swift macos/Inbox.swift macos/ClientUpdates.swift macos/Merges.swift macos/Banners.swift macos/Markdown.swift \
        macos/ChiefAttachments.swift macos/ClientChat.swift macos/ChiefOutbox.swift macos/ChiefChat.swift "$test" | \
        xcrun swift -module-cache-path dist/swift-module-cache -
done
