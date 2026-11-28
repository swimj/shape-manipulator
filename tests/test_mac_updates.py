"""Exercise release builds, GitHub assets and feed updates against local destinations."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

MACOS = Path(__file__).resolve().parents[1] / "macos"
ZIP = "Shape-Manipulator-macOS.zip"


def test_interrupted_publication_and_retry(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(MACOS))
    from publish_update import install_feed

    site = tmp_path / "site"
    site.mkdir()
    current = site / "appcast.xml"
    feed = tmp_path / "appcast.xml"
    namespace = "http://www.andymatuschak.org/xml-namespaces/sparkle"

    def xml(version):
        return (
            f'<rss xmlns:sparkle="{namespace}"><channel><item>'
            f'<sparkle:version>{version}</sparkle:version></item></channel></rss>'
        )

    current.write_text(xml("1.9.0"))
    archive = tmp_path / "Shape-Manipulator-1.10.0-macOS.zip"
    archive.write_bytes(b"published release")

    # A failure at the final rename leaves the previous feed usable.
    with pytest.raises(FileNotFoundError):
        install_feed(site, "1.10.0", archive, feed)
    assert current.read_text() == xml("1.9.0")
    assert (site / archive.name).read_bytes() == b"published release"

    feed.write_text(xml("1.10.0"))
    archive.write_bytes(b"different release")
    with pytest.raises(ValueError, match="different ZIP"):
        install_feed(site, "1.10.0", archive, feed)
    assert current.read_text() == xml("1.9.0")

    archive.write_bytes(b"published release")
    install_feed(site, "1.10.0", archive, feed)
    assert current.read_text() == xml("1.10.0")
    with pytest.raises(ValueError, match="newer release"):
        install_feed(site, "1.9.0", archive, feed)


def tag_release(repo, version):
    (repo / "pyproject.toml").write_text(f'version = "{version}"\n')
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                    "commit", "-qm", version], cwd=repo, check=True)
    subprocess.run(["git", "tag", f"v{version}"], cwd=repo, check=True)


@pytest.mark.parametrize("path", ["macos/Snapshot.swift", "src/shape_manipulator/overview.py",
                                  "src/shape_manipulator/activity.py"])
def test_app_sources_compared_with_last_published_app(tmp_path, monkeypatch, path):
    monkeypatch.syspath_prepend(str(MACOS))
    from app_release import app_decision

    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q"], check=True)
    tag_release(tmp_path, "1.0.0")
    changed = tmp_path / path
    changed.parent.mkdir(parents=True)
    changed.write_text("changed")
    tag_release(tmp_path, "1.1.0")
    tag_release(tmp_path, "1.2.0")
    publish, reason = app_decision("v1.2.0", "1.0.0")
    assert publish and path in reason


def test_release_assets_and_feed(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    macos = repo / "macos"
    macos.mkdir(parents=True)
    for script in ("release-on-mini.sh", "app_release.py"):
        shutil.copy(MACOS / script, macos)
    (repo / ".gitignore").write_text("dist/\n")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("SM_FORCE_APP", raising=False)
    (tmp_path / ".sm-signing").mkdir()
    (tmp_path / ".sm-signing/public.key").write_text("test")

    def stub(path, body):
        path.write_text("#!/bin/sh\nset -eu\n" + body)
        path.chmod(0o755)

    stub(bin_dir / "gh", """
        test "$1" = release
        release="$HOME/$3"
        case "$2" in
            view) ls -1 "$release" ;;
            create|upload)
                if [ "$2" = create ]; then mkdir "$release"; fi
                for arg do
                    case "$arg" in *.whl|*.zip) cp "$arg" "$release/" ;; esac
                done ;;
            *) exit 1 ;;
        esac
    """)
    stub(bin_dir / "uv", """
        test "$1 $2 $3" = 'build --wheel --out-dir'
        version=$(cut -d '"' -f 2 pyproject.toml)
        touch "$4/shape_manipulator-$version-py3-none-any.whl"
    """)
    stub(macos / "build.sh", 'echo build >> dist/builds\necho app > "dist/Shape Manipulator.zip"')
    stub(bin_dir / "codesign", "exit 0")
    (macos / "publish_update.py").write_text("""
import sys
from pathlib import Path
tag, _, site, archive = sys.argv[1:5]
assert Path(archive).read_bytes() == (Path.home() / tag / Path(archive).name).read_bytes()
Path(site).mkdir(parents=True, exist_ok=True)
Path(site, "appcast.xml").write_text('<rss xmlns:s="http://www.andymatuschak.org/xml-namespaces/sparkle">'
    f'<channel><item><s:version>{tag[1:]}</s:version></item></channel></rss>')
with open("dist/publications", "a") as calls:
    print(tag, file=calls)
""")
    feed = tmp_path / "Library/Application Support/Shape Manipulator Updates/site/appcast.xml"
    builds = repo / "dist/builds"
    publications = repo / "dist/publications"

    def release(version):
        return subprocess.run([macos / "release-on-mini.sh", f"v{version}"], cwd=repo,
                              check=True, capture_output=True, text=True).stderr

    def assets(version):
        return {p.name for p in (tmp_path / f"v{version}").iterdir()}

    tag_release(repo, "1.0.0")
    assert "no published app" in release("1.0.0")
    assert assets("1.0.0") == {"shape_manipulator-1.0.0-py3-none-any.whl", ZIP}
    first_feed = feed.read_bytes()

    package = repo / "src/shape_manipulator"
    package.mkdir(parents=True)
    (package / "dispatch.py").write_text("# unrelated Python change")
    tag_release(repo, "1.1.0")
    for _ in range(2):
        assert "match v1.0.0" in release("1.1.0")
        assert assets("1.1.0") == {"shape_manipulator-1.1.0-py3-none-any.whl"}
        assert feed.read_bytes() == first_feed
        assert builds.read_text().splitlines() == ["build"]
        assert publications.read_text().splitlines() == ["v1.0.0"]

    monkeypatch.setenv("SM_FORCE_APP", "1")
    assert "SM_FORCE_APP=1" in release("1.1.0")
    assert assets("1.1.0") == {"shape_manipulator-1.1.0-py3-none-any.whl", ZIP}
    new_feed = feed.read_bytes()
    assert new_feed != first_feed
    monkeypatch.delenv("SM_FORCE_APP")
    # Retry an interrupted force-publish with the GitHub ZIP already uploaded.
    feed.write_bytes(first_feed)
    assert "finishing publication" in release("1.1.0")
    assert "already offers v1.1.0" in release("1.1.0")
    assert feed.read_bytes() == new_feed
    assert builds.read_text().splitlines() == ["build", "build"]
    assert publications.read_text().splitlines() == ["v1.0.0", "v1.1.0", "v1.1.0"]

    (package / "overview.py").write_text("# snapshot producer change")
    tag_release(repo, "1.2.0")
    assert "src/shape_manipulator/overview.py changed since v1.1.0" in release("1.2.0")
    assert assets("1.2.0") == {"shape_manipulator-1.2.0-py3-none-any.whl", ZIP}
    assert publications.read_text().splitlines()[-1] == "v1.2.0"
