import shutil

import pytest

from catix.docs import ocr_worker
from catix.docs.sources import lighton, ocr_queue, raster, regulations, tesseract
from catix.docs.sources.ocr_queue import Scan
from tests.test_docs_archive_documents import standalone_pdf


@pytest.mark.parametrize("engine", [lighton, tesseract])
def test_oversized_pdf_page_is_refused_before_rasterization(monkeypatch, tmp_path, engine):
    """DOCS-OCR-RASTER-LIMIT: a tiny PDF can describe an oversized raster."""
    if not shutil.which("pdfinfo"):
        pytest.skip("requires Poppler")
    pdf = tmp_path / "wide.pdf"
    pdf.write_bytes(standalone_pdf(width=250_000))
    monkeypatch.setattr(engine, "available", lambda: True)
    run = raster._run

    def inspect_only(command, *args):
        assert command[0] == "pdfinfo", "the oversized PDF reached the renderer"
        return run(command, *args)

    monkeypatch.setattr(raster, "_run", inspect_only)
    with pytest.raises(raster.RasterLimit, match="dimensions"):
        engine.text_of_pdf(pdf)


def test_normal_pdf_page_reaches_ocr_with_a_bounded_raster(monkeypatch, tmp_path):
    """DOCS-OCR-RASTER-LIMIT: an ordinary scanned page is still readable."""
    if not all(map(shutil.which, ("pdfinfo", "pdftoppm"))):
        pytest.skip("requires Poppler")
    from PIL import Image

    pdf = tmp_path / "page.pdf"
    pdf.write_bytes(standalone_pdf())
    monkeypatch.setattr(tesseract, "available", lambda: True)

    def read(image):
        with Image.open(image) as page:
            assert 0 < page.width < page.height and page.width * page.height <= raster.MAX_PIXELS
        return "OCR returned the page text."

    monkeypatch.setattr(tesseract, "read_page", read)
    assert "OCR returned the page text." in tesseract.text_of_pdf(pdf)


def test_the_worker_reads_only_what_waits_and_only_when_the_server_answers(monkeypatch):
    queues = iter([[], [Scan(source="regs", key="k1", title="t", url="u", pages=3, too_long=False),
                        Scan(source="regs", key="long", title="t", url="u", pages=90, too_long=True)]] * 2)
    monkeypatch.setattr(ocr_queue, "scans", lambda: next(queues))
    answers = iter([False, True])
    monkeypatch.setattr(lighton, "available", lambda: next(answers))
    monkeypatch.setattr(tesseract, "available", lambda: False)
    calls: list[dict] = []
    monkeypatch.setattr(regulations, "read_new", lambda **kw: calls.append(kw) or ["k1"])

    assert ocr_worker.read_once() == (0, True)  # nothing queued
    assert ocr_worker.read_once() == (0, False)  # a scan waits, the server is away
    assert calls == []
    next(queues)  # (skip the empty list of the second pair)
    assert ocr_worker.read_once() == (1, True)
    assert calls == [{"prefixes": ("k1",), "ocr": True}]

    monkeypatch.setattr(lighton, "available", lambda: False)  # (LightOnOCR away, tesseract installed: it reads)
    monkeypatch.setattr(tesseract, "available", lambda: True)
    queues = iter([[Scan(source="regs", key="k1", title="t", url="u", pages=3, too_long=False)]])
    monkeypatch.setattr(ocr_queue, "scans", lambda: next(queues))
    assert ocr_worker.read_once() == (1, True)
