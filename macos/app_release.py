"""Decide whether a tagged release needs a Mac build and a Sparkle update."""

import argparse
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

SPARKLE = "{http://www.andymatuschak.org/xml-namespaces/sparkle}"
APP_PATHS = ("macos/", "src/shape_manipulator/overview.py", "src/shape_manipulator/activity.py")


def published_version(feed):
    try:
        version = ET.parse(feed).findtext("channel/item/" + SPARKLE + "version")
    except FileNotFoundError:
        return None
    if not re.fullmatch(r"\d+\.\d+\.\d+", version or ""):
        raise ValueError(f"Missing or invalid Sparkle version in {feed}")
    return version


def app_decision(tag, previous, *, force=False, resume=False):
    if previous is None:
        return True, "the feed has no published app"
    if tuple(map(int, previous.split("."))) >= tuple(map(int, tag[1:].split("."))):
        return False, f"the feed already offers v{previous}"
    if force:
        return True, "SM_FORCE_APP=1"
    if resume:
        return True, f"finishing publication of the existing {tag} ZIP"
    changes = subprocess.check_output([
        "git", "diff", "--name-only", "--no-renames", f"refs/tags/v{previous}", f"refs/tags/{tag}",
        "--", *APP_PATHS,
    ], text=True).splitlines()
    if changes:
        return True, f"{', '.join(changes)} changed since v{previous}"
    return False, f"app and snapshot/heartbeat sources match v{previous}"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag")
    parser.add_argument("feed", type=Path)
    parser.add_argument("--resume", action="store_true", help="the release already has a built ZIP")
    args = parser.parse_args()
    publish, reason = app_decision(args.tag, published_version(args.feed),
                                   force=os.environ.get("SM_FORCE_APP") == "1", resume=args.resume)
    action = "Publishing the wheel and Mac app" if publish else "Skipping the Mac build and feed update"
    print(f"{action} for {args.tag} ({reason}).", file=sys.stderr)
    print("publish" if publish else "skip")
