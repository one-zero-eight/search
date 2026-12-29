"""On-demand archive bytes; real decoder, synthetic university HTTP, no raw PDF cache."""

import hashlib
import io
import zipfile

import httpx
import pytest

from catix.db.docs import DocHit
from catix.settings import settings
from catix.docs import previews
from catix.docs.sources import network

URL = "https://innopolis.university/documents/programmes.zip"
MEMBER = "2026/Нужная программа.pdf"
PDF = b"%PDF-1.7\ncorrect member\n%%EOF"
SHA = hashlib.sha256(PDF).hexdigest()


def zipped(members):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as output:
        for name, body in members:
            output.writestr(name, body)
    return stream.getvalue()


METADATA: dict = {}  # what the store keeps of the page: the archive member and its digest (a test may change it)


def read():
    """previews.read of a course programme with the metadata above."""
    hit = DocHit(id=1, path="course-programmes/a", seq=0, heading="", clause="", sha="c", text="", cites=[], title="A", type="course-programme",
                 trust="official", audience=[], resource=URL, status=None, review=None, source_warning=None, stale_after=None,
                 issued=None, page_sha="a" * 16, archive_member=METADATA["archive_member"], archive_sha256=METADATA["sha256"])
    return previews.read(hit)


@pytest.fixture
def remote(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(settings, "archive_preview_cache", tmp_path / "cache")
    METADATA.clear()
    METADATA.update(archive_member=MEMBER, sha256=SHA)
    metadata = METADATA
    asked = []
    replies = {URL: httpx.Response(200, content=zipped([("wrong.pdf", b"%PDF-1.7\nwrong"), (MEMBER, PDF)]))}

    def handle(request):
        asked.append(request)
        return replies[str(request.url)]

    monkeypatch.setattr(network, "client", lambda **kwargs: httpx.Client(transport=httpx.MockTransport(handle), **kwargs))
    return metadata, replies, asked


def test_download_archive_then_open_exact_pdf_without_local_original(remote, tmp_path):
    metadata, replies, asked = remote
    found = read()
    assert found == (PDF, "Нужная программа.pdf")
    assert len(asked) == 1 and str(asked[0].url) == URL
    assert "authorization" not in asked[0].headers
    assert not list(tmp_path.glob("raw")) and not list(tmp_path.glob("wiki"))


@pytest.mark.parametrize("part", ["pdf", "archive"])
def test_corrupt_cache_never_serves_unverified_bytes(remote, part):
    _, _, asked = remote
    assert read()[0] == PDF
    root = settings.archive_preview_cache
    cached = next(root.rglob("*.pdf"))
    cached.write_bytes(b"%PDF-1.7\nwrong cached bytes")
    if part == "archive":
        next(root.rglob("*.archive")).write_bytes(b"corrupt")
    assert read()[0] == PDF
    assert len(asked) == (2 if part == "archive" else 1)


@pytest.mark.parametrize("part", ["pdf", "archive"])
def test_cache_symlink_is_not_used_or_touched(remote, tmp_path, part):
    _, _, asked = remote
    assert read()[0] == PDF
    root = settings.archive_preview_cache
    pdf = next(root.rglob("*.pdf"))
    cached = pdf if part == "pdf" else next(root.rglob("*.archive"))
    if part == "archive":
        pdf.unlink()
    outside = tmp_path / "outside"
    cached.rename(outside)
    modified = outside.stat().st_mtime_ns
    cached.symlink_to(outside)

    assert read()[0] == PDF
    assert not cached.is_symlink()
    assert outside.stat().st_mtime_ns == modified
    assert len(asked) == (2 if part == "archive" else 1)


def test_new_cited_revision_refreshes_old_archive_cache(remote):
    metadata, replies, asked = remote
    assert read()[0] == PDF
    changed = PDF + b"\nnew revision"
    metadata["sha256"] = hashlib.sha256(changed).hexdigest()
    replies[URL] = httpx.Response(200, content=zipped([(MEMBER, changed)]))
    assert read()[0] == changed
    assert len(asked) == 2


def test_failed_refresh_preserves_previous_complete_cache(remote):
    metadata, replies, asked = remote
    assert read()[0] == PDF
    root = settings.archive_preview_cache
    previous = {p.name: p.read_bytes() for p in root.rglob("*") if p.suffix in {".pdf", ".archive"}}
    metadata["sha256"] = "b" * 64
    replies[URL] = httpx.Response(503)
    with pytest.raises(httpx.HTTPStatusError):
        read()
    assert {p.name: p.read_bytes() for p in root.rglob("*") if p.suffix in {".pdf", ".archive"}} == previous
    assert not list(root.rglob(".download-*"))


def test_redirect_to_private_or_untrusted_host_is_not_followed(remote):
    from catix.docs.sources.archives import ArchiveError

    _, replies, asked = remote
    replies[URL] = httpx.Response(302, headers={"Location": "http://127.0.0.1/private"})
    with pytest.raises(ArchiveError):
        read()
    assert len(asked) == 1
    assert not list(settings.archive_preview_cache.rglob("*.archive"))


def test_archive_download_byte_limit_is_enforced(remote, monkeypatch):
    from catix.docs.sources import archives

    monkeypatch.setattr(archives, "MAX_ARCHIVE_BYTES", 10)
    with pytest.raises(archives.ArchiveError) as error:
        read()
    assert error.value.status == "limit"
    assert not list(settings.archive_preview_cache.rglob(".download-*"))
