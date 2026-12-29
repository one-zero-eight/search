"""Bound the Poppler processes and temporary images used by both OCR engines."""

import math
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path

MAX_PAGES = 100  # hard ceiling, including manually requested OCR
MAX_EDGE = 4096
MAX_PIXELS = 16_000_000
MAX_IMAGE_BYTES = 52 * 1024 * 1024
MEMORY_BYTES = 512 * 1024 * 1024
INFO_BYTES = 1024 * 1024
PAGE_TIMEOUT = 30
RENDER_TIME = 180
WINDOW = 4  # per scan: at most this many temporary images waiting for OCR
_PAGE_COUNT = re.compile(rb"(?m)^Pages:\s+([0-9]+)$")
_PAGE_SIZE = re.compile(rb"(?m)^Page\s+([0-9]+)\s+size:\s+(\S+) x (\S+) pts")
# Set limits in the child, never via preexec_fn in the threaded docs worker.
_LIMITED_EXEC = """
import os, resource, sys
memory, size = map(int, sys.argv[1:3])
for which, limit in ((resource.RLIMIT_AS, memory), (resource.RLIMIT_FSIZE, size), (resource.RLIMIT_CORE, 0)):
    _, hard = resource.getrlimit(which)
    bounded = limit if hard == resource.RLIM_INFINITY else min(hard, limit)
    resource.setrlimit(which, (bounded, bounded))
os.execvp(sys.argv[3], sys.argv[3:])
"""


class RasterLimit(ValueError):
    """The scan exceeds the safety limits of the OCR rasterizer."""


def _run(command: list[str], output, limit: int, deadline: float) -> None:
    timeout = min(PAGE_TIMEOUT, deadline - time.monotonic())
    if timeout <= 0:
        raise RasterLimit("PDF rasterization exceeded its document time limit")
    try:
        subprocess.run([sys.executable, "-I", "-c", _LIMITED_EXEC, str(MEMORY_BYTES), str(limit), *command],
                       stdout=output, stderr=subprocess.DEVNULL, env={**os.environ, "LC_ALL": "C"}, timeout=timeout, check=True)
    except (OSError, subprocess.SubprocessError) as error:
        raise RasterLimit(f"cannot safely rasterize PDF ({type(error).__name__})") from error


def _scales(pdf: Path, dpi: int, work: Path, deadline: float) -> list[int]:
    with (work / "pdfinfo").open("w+b") as output:
        _run(["pdfinfo", "-f", "1", "-l", str(MAX_PAGES), str(pdf)], output, INFO_BYTES, deadline)
        output.seek(0)
        info = output.read()
    count = _PAGE_COUNT.search(info)
    if not count or len(count[1]) > len(str(MAX_PAGES)) or not 1 <= int(count[1]) <= MAX_PAGES:
        raise RasterLimit("PDF exceeds the OCR page limit or has no pages")
    scales = []
    for number, width, height in _PAGE_SIZE.findall(info):
        x, y = float(width) * dpi / 72, float(height) * dpi / 72
        if not (0 < x <= MAX_EDGE and 0 < y <= MAX_EDGE) or math.ceil(x) * math.ceil(y) > MAX_PIXELS:
            raise RasterLimit("PDF page exceeds the OCR raster dimensions")
        if int(number) != len(scales) + 1:
            raise RasterLimit("cannot determine all PDF page dimensions")
        scales.append(math.ceil(max(x, y)))
    if len(scales) != int(count[1]):
        raise RasterLimit("cannot determine all PDF page dimensions")
    return scales


def read_pages(pdf: Path, dpi: int, pool: ThreadPoolExecutor, read: Callable[[Path], str]) -> list[str]:
    """Preflight all dimensions, then render and read through a small spool window."""
    with tempfile.TemporaryDirectory(prefix="catix-raster-") as temporary:
        work = Path(temporary)
        deadline = time.monotonic() + RENDER_TIME
        scales = _scales(pdf, dpi, work, deadline)
        pending, pages = deque(), []

        def finish() -> None:
            png, future = pending[0]
            pages.append(future.result())
            pending.popleft()
            png.unlink()

        try:
            for page, scale in enumerate(scales, 1):
                if len(pending) >= WINDOW:
                    waited = time.monotonic()
                    finish()
                    deadline += time.monotonic() - waited  # OCR time is separate from renderer time
                png = work / f"p{page}.png"
                # Poppler's own scale cap applies even if reported dimensions were inaccurate.
                _run(["pdftoppm", "-f", str(page), "-l", str(page), "-singlefile", "-cropbox",
                      "-scale-to", str(scale), "-png", str(pdf), str(png.with_suffix(""))],
                     subprocess.DEVNULL, MAX_IMAGE_BYTES, deadline)
                with png.open("rb") as image:
                    header = image.read(24)
                if len(header) != 24 or header[:8] != b"\x89PNG\r\n\x1a\n":
                    raise RasterLimit("PDF renderer did not produce an image")
                width, height = int.from_bytes(header[16:20]), int.from_bytes(header[20:24])
                if not (0 < width <= MAX_EDGE and 0 < height <= MAX_EDGE) or width * height > MAX_PIXELS:
                    raise RasterLimit("PDF renderer exceeded the OCR raster dimensions")
                pending.append((png, pool.submit(read, png)))
            while pending:
                finish()
        finally:
            futures = [future for _, future in pending]
            for future in futures:
                future.cancel()
            wait(futures)  # keep the spool until readers of its images have stopped
    return pages
