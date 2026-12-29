"""Download public archive originals on demand; never write to the wiki checkout."""

import fcntl
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from catix.docs.sources import archive_documents, archives, crawl
from catix.settings import settings

MAX_PDF_BYTES = 25_000_000
MAX_CACHE_BYTES = 512 * 1024 * 1024
MAX_IDLE_SECONDS = 24 * 60 * 60
MISS_TTL = 60
MAX_WORKERS = 4
_HEX = r"[0-9a-f]{64}"


class PreviewPending(Exception):
    """Another worker is handling this archive; wait without occupying a thread."""


class PreviewBusy(Exception):
    """All download/decoder slots are in use."""


@contextmanager
def _lease(path: Path, *, directory: bool = False):
    """Nonblocking, cross-process lock. Directory leases need no persistent per-URL lock file."""
    flags = os.O_RDONLY | os.O_DIRECTORY if directory else os.O_RDWR | os.O_CREAT
    try:
        fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except FileNotFoundError:
        if not directory:
            raise
        yield False
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # The cleaner may have removed this directory after we opened it.
            held = not directory or os.fstat(fd).st_ino == path.lstat().st_ino
        except (BlockingIOError, FileNotFoundError):
            held = False
        yield held
    finally:
        os.close(fd)


@contextmanager
def _worker(root: Path):
    for i in range(MAX_WORKERS):
        with _lease(root / f".worker-{i}") as held:
            if held:
                yield
                return
    raise PreviewBusy


def _pdf(path: Path, digest: str) -> bytes | None:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_PDF_BYTES:
        return None
    with path.open("rb") as source:
        body = source.read(MAX_PDF_BYTES + 1)
    return body if len(body) <= MAX_PDF_BYTES and body.startswith(b"%PDF-") and hashlib.sha256(body).hexdigest() == digest else None


def _member(source: Path, folder: Path, member: str, digest: str) -> bytes | None:
    entries = archives.unpack(source, folder)
    found = next((item for item in entries if item["status"] == "ready" and item["ext"] == ".pdf"
                  and item["member"] == member and item["sha256"] == digest), None)
    if found is None or found["size"] > MAX_PDF_BYTES:
        return None
    return _pdf(folder / found["file"], digest)


def _provenance(path: Path) -> Path:
    return path.with_suffix(path.suffix + ".urls")


def _remove(path: Path) -> None:
    path.unlink(missing_ok=True)
    _provenance(path).unlink(missing_ok=True)


def _cached_urls(path: Path, resource: str, provider: str) -> list[str] | None:
    sidecar = _provenance(path)
    if path.is_symlink() or sidecar.is_symlink():
        _remove(path)
        return None
    if not path.is_file():
        return None
    if time.time() - path.stat().st_mtime <= MAX_IDLE_SECONDS and sidecar.is_file():
        try:
            urls = json.loads(sidecar.read_bytes())
        except ValueError:
            urls = None
        if isinstance(urls, list) and urls and urls[0] == resource and _permitted(urls, provider):
            return urls
    _remove(path)
    return None


def _permitted(urls: list[str], provider: str) -> bool:
    return all(isinstance(url, str) and crawl.provider(url) == provider for url in urls)


def _publish(source: Path, path: Path, urls: list[str], work: Path) -> None:
    pending = work / "provenance"
    pending.write_text(json.dumps(urls), encoding="utf-8")
    sidecar = _provenance(path)
    # After an interrupted replacement, never trust old provenance for new bytes.
    sidecar.unlink(missing_ok=True)
    source.replace(path)
    pending.replace(sidecar)


def _prune(root: Path, *, wrote: bool) -> None:
    maintenance = root / ".maintenance"
    with _lease(maintenance) as held:
        if not held:
            return
        now = time.time()
        if not wrote and now - maintenance.stat().st_mtime < MISS_TTL:
            return
        maintenance.touch()
        files = []
        for folder in root.iterdir():
            if re.fullmatch(rf"{_HEX}\.(pdf|archive)", folder.name):
                # Legacy cache objects have no provider provenance and are never reused.
                _remove(folder)
                continue
            if not re.fullmatch(_HEX, folder.name) or folder.is_symlink() or not folder.is_dir():
                continue
            with _lease(folder, directory=True) as owned:
                if not owned:
                    continue
                for path in folder.iterdir():
                    if path.is_symlink():
                        _remove(path)
                    elif path.name.startswith(".download-") and path.is_dir():
                        # Exclusive archive lease: a work directory here was abandoned.
                        shutil.rmtree(path)
                    elif path.is_file():
                        info = path.stat()
                        if path.suffix == ".miss" and now - info.st_mtime > MISS_TTL:
                            path.unlink()
                        elif path.suffix in {".pdf", ".archive"}:
                            if now - info.st_mtime > MAX_IDLE_SECONDS:
                                _remove(path)
                            else:
                                files.append((info.st_mtime_ns, info.st_size, path))
                        elif path.suffix == ".urls" and not path.with_suffix("").is_file():
                            path.unlink()
                if not any(folder.iterdir()):
                    folder.rmdir()
        total = sum(size for _, size, _ in files)
        for modified, size, path in sorted(files):
            if total <= MAX_CACHE_BYTES:
                break
            with _lease(path.parent, directory=True) as owned:
                if owned and path.is_file() and not path.is_symlink() and path.stat().st_mtime_ns == modified:
                    _remove(path)
                    total -= size
                    if not any(path.parent.iterdir()):
                        path.parent.rmdir()


def read(resource: str, member: str, digest: str) -> tuple[bytes, str] | None:
    root = settings.archive_preview_cache
    root.mkdir(parents=True, exist_ok=True)
    if root.is_symlink():
        raise OSError("Archive preview cache is a symlink")
    folder = root / hashlib.sha256(resource.encode()).hexdigest()
    folder.mkdir(exist_ok=True)
    key = hashlib.sha256(f"{member}\n{digest}".encode()).hexdigest()
    wrote = False
    try:
        with _lease(folder, directory=True) as owned:
            if not owned:
                raise PreviewPending
            provider = crawl.provider(resource)
            if provider is None:
                shutil.rmtree(folder)
                return None
            cached = folder / f"{key}.pdf"
            if (urls := _cached_urls(cached, resource, provider)) and (body := _pdf(cached, digest)):
                if not _permitted(urls, provider):
                    _remove(cached)
                    return None
                cached.touch()
            else:
                miss = folder / f"{key}.miss"
                if not miss.is_symlink() and miss.is_file() and time.time() - miss.stat().st_mtime < MISS_TTL:
                    return None
                with _worker(root):
                    wrote = True
                    body = _fill(folder, resource, provider, member, digest, cached, miss)
            return (body, PurePosixPath(member).name) if body is not None else None
    finally:
        _prune(root, wrote=wrote)


def _fill(folder: Path, resource: str, provider: str, member: str, digest: str, cached: Path, miss: Path) -> bytes | None:
    with tempfile.TemporaryDirectory(dir=folder, prefix=".download-") as temporary:
        work = Path(temporary)
        archive = folder / "source.archive"
        urls = _cached_urls(archive, resource, provider) or []
        body = None
        if urls:
            try:
                body = _member(archive, work / "cached-members", member, digest)
                if body is not None:
                    archive.touch()
            except archives.ArchiveError:
                pass  # A damaged or obsolete cached container may be replaced by a fresh download.
        if body is None:
            source = work / "source.archive"
            urls = []
            archive_documents.download(resource, source, visited=urls)
            body = _member(source, work / "members", member, digest)
            if urls[0] != resource:
                urls.insert(0, resource)  # Keep the indexed spelling as well as the actual request URL.
            if not _permitted(urls, provider):
                return None
            _publish(source, archive, urls, work)
        elif not _permitted(urls, provider):
            _remove(archive)
            return None
        if body is None:
            marker = work / "miss"
            marker.touch()
            marker.replace(miss)
            return None
        ready = work / "preview.pdf"
        ready.write_bytes(body)
        _publish(ready, cached, urls, work)
        miss.unlink(missing_ok=True)
        return body
