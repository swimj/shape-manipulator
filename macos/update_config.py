"""Stamp release-only Sparkle settings into the staged app bundle."""

import base64
import plistlib
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit


def configure(plist, version, feed_url, public_key):
    url = urlsplit(feed_url)
    if (url.scheme != "https" or not url.hostname or url.username is not None
            or url.query or url.fragment or not url.path.endswith("/appcast.xml")):
        raise ValueError("Expected an HTTPS URL ending in /appcast.xml")
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("Expected a three-part release version")
    if len(base64.b64decode(public_key, validate=True)) != 32:
        raise ValueError("Expected a base64-encoded Ed25519 public key")
    info = plistlib.loads(plist.read_bytes())
    info.update(
        CFBundleVersion=version,
        CFBundleShortVersionString=version,
        SUFeedURL=feed_url,
        SUPublicEDKey=public_key,
        # AppUpdates schedules information-only probes. Sparkle's scheduler can present UI.
        SUEnableAutomaticChecks=False,
        SUAllowsAutomaticUpdates=False,
        SURequireSignedFeed=True,
        SUVerifyUpdateBeforeExtraction=True,
    )
    plist.write_bytes(plistlib.dumps(info))


if __name__ == "__main__":
    configure(Path(sys.argv[1]), *sys.argv[2:])
