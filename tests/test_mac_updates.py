"""Release publication must be recoverable between installing a ZIP and its feed."""

from pathlib import Path

import pytest


def test_interrupted_publication_and_retry(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "macos"))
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
