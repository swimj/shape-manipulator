"""Publish the Mac ZIP from a tagged GitHub Release to the mini's static update site."""

import argparse
import fcntl
import filecmp
import json
import os
import plistlib
import re
import stat
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from urllib.parse import urljoin

REPO = "swimj/shape-manipulator"
ASSET = "Shape-Manipulator-macOS.zip"
ACCOUNT = "shape-manipulator"
SPARKLE = "{http://www.andymatuschak.org/xml-namespaces/sparkle}"


def fetch_release(tag, built_zip, archive):
    release = json.loads(subprocess.check_output([
        "gh", "release", "view", tag, "--repo", REPO, "--json", "isDraft,isPrerelease",
    ]))
    if release["isDraft"] or release["isPrerelease"]:
        raise ValueError("Choose a published stable GitHub Release")
    subprocess.run(["gh", "release", "download", tag, "--repo", REPO, "--pattern", ASSET,
                    "--output", archive], check=True)
    if not filecmp.cmp(built_zip, archive, shallow=False):
        raise ValueError("The GitHub ZIP differs from the local release build")


def signed_feed(archive, version, feed_url, public_key, tools, signing_args):
    with zipfile.ZipFile(archive) as bundle:
        info = plistlib.loads(bundle.read("Shape Manipulator.app/Contents/Info.plist"))
    expected = {
        "CFBundleIdentifier": "local.shape-manipulator.monitor",
        "CFBundleVersion": version,
        "SUFeedURL": feed_url,
        "SUPublicEDKey": public_key,
        "SURequireSignedFeed": True,
        "SUVerifyUpdateBeforeExtraction": True,
    }
    for name, value in expected.items():
        if info.get(name) != value:
            raise ValueError(f"Release app has unexpected {name}")

    subprocess.run([tools / "generate_appcast", *signing_args, "--maximum-deltas", "0",
                    "--download-url-prefix", urljoin(feed_url, "."), archive.parent], check=True)
    feed = archive.parent / "appcast.xml"
    item = ET.parse(feed).find("channel/item")
    if item is None or item.findtext(SPARKLE + "version") != version:
        raise ValueError("Generated feed is missing the release version")
    enclosure = item.find("enclosure")
    if enclosure is None or enclosure.get("url") != urljoin(feed_url, archive.name):
        raise ValueError("Generated feed does not point to the versioned release ZIP")
    signature = enclosure.attrib[SPARKLE + "edSignature"]
    verify = [tools / "sign_update", *signing_args, "--verify"]
    subprocess.run([*verify, archive, signature], check=True)
    subprocess.run([*verify, feed], check=True)
    return feed


def install_feed(site, version, archive, feed):
    # Serialize the rollback check and the two renames across concurrent publications.
    lock = os.open(site, os.O_RDONLY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = site / "appcast.xml"
        if current.exists():
            previous = ET.parse(current).findtext("channel/item/" + SPARKLE + "version")
            if tuple(map(int, previous.split("."))) > tuple(map(int, version.split("."))):
                raise ValueError("A newer release is already being served")
        destination = site / archive.name
        if destination.exists():
            if not filecmp.cmp(archive, destination, shallow=False):
                raise ValueError("A different ZIP is already published for this version")
        else:
            archive.replace(destination)
        feed.replace(current)
    finally:
        os.close(lock)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag", help="published vX.Y.Z tag")
    parser.add_argument("feed_url", help="HTTPS URL embedded in the release app")
    parser.add_argument("site", type=Path, help="static site directory on the mini")
    parser.add_argument("built_zip", type=Path, help="the exact ZIP uploaded to the release")
    parser.add_argument("--signing-dir", type=Path, help="release account directory containing ed25519.key and public.key")
    args = parser.parse_args()
    if not re.fullmatch(r"v\d+\.\d+\.\d+", args.tag):
        parser.error("expected a vX.Y.Z release tag")
    version = args.tag[1:]
    site = args.site.resolve()
    site.mkdir(parents=True, exist_ok=True)
    # Stage beside the served directory so the final renames stay on the same volume.
    with tempfile.TemporaryDirectory(dir=site.parent) as staging, tempfile.TemporaryDirectory() as sdk:
        subprocess.run([Path(__file__).with_name("sparkle.sh").resolve(), sdk], check=True)
        tools = Path(sdk) / "bin"
        if args.signing_dir:
            private = args.signing_dir.resolve() / "ed25519.key"
            metadata = private.lstat()
            if (private.is_relative_to(site) or not stat.S_ISREG(metadata.st_mode)
                    or metadata.st_uid != os.getuid() or metadata.st_mode & 0o077):
                raise ValueError("Signing key must be an owner-only file outside the update site")
            public_key = (private.parent / "public.key").read_text().strip()
            signing_args = ["--ed-key-file", private]
        else:
            public_key = subprocess.check_output(
                [tools / "generate_keys", "--account", ACCOUNT, "-p"], text=True).strip()
            signing_args = ["--account", ACCOUNT]
        archive = Path(staging) / f"Shape-Manipulator-{version}-macOS.zip"
        fetch_release(args.tag, args.built_zip, archive)
        feed = signed_feed(archive, version, args.feed_url, public_key, tools, signing_args)
        install_feed(site, version, archive, feed)
    print(f"Published {args.tag} at {args.feed_url}")


if __name__ == "__main__":
    main()
