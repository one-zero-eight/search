"""Isolated reader of a course file a user uploaded (moodle_files.read_file runs it). Only the parent chooses its arguments.

argv[1] is the file's suffix, stdin its bytes; stdout is one JSON object {"page_texts", "method", "pages", "skipped"}, where
page_texts is a list of [page or null, text] (a PDF page or slide each; null: not paged) or null, and "outline" is the PDF's
bookmarks [{"level", "title", "page"}]. argv[2] may be `outline`: then stdout is only {"outline"} (no text is read). argv[2] may
be `pages` with argv[3]/argv[4] the first/last page: then stdout is {"pages": <count>, "images": [base64 JPEG, ...]} for the
pages in range that exist; no text is read and OCR never runs, so it never exits 75. Exit 75:
no OCR engine is available (retry later); any other failure exits 1 without saying anything about the file."""

import base64
import io
import json
import resource
import sys
from pathlib import Path

MAX_BYTES = 100 * 1024 * 1024
MAX_TEXT_CHARS = 1_000_000
MAX_TEXT_PAGES = 1000
TEXT_LIMIT_NOTE = "too much extracted text to index"
MAX_PIXELS = 40_000_000
AWAY = 75
IMAGE_FORMATS = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".webp": "WEBP"}
OFFICE = {".doc", ".docx", ".rtf", ".odt", ".ppt", ".pptx", ".odp", ".xls", ".xlsx", ".ods"}
MAX_OUTLINE = 500
MAX_SIDE = 1600  # longest side of a page image, px
JPEG_QUALITY = 85


def _image(data: bytes, suffix: str):
    from PIL import Image, ImageOps

    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    im = Image.open(io.BytesIO(data))
    if im.format != IMAGE_FORMATS[suffix] or im.width * im.height > MAX_PIXELS or getattr(im, "n_frames", 1) != 1:
        raise ValueError("image limits/format")
    im.verify()
    im = Image.open(io.BytesIO(data))
    im.load()
    return ImageOps.exif_transpose(im)


def _plain(data: bytes) -> dict:
    if len(data) > 4 * MAX_TEXT_CHARS + 3:  # no UTF-8 string of this size could fit the character limit
        return _too_much_text(1)
    text = data.decode("utf-8-sig")
    if len(text) > MAX_TEXT_CHARS:
        return _too_much_text(1)
    if any(ord(c) < 32 and c not in "\t\r\n" for c in text):
        raise ValueError("not plain text")
    return {"page_texts": [[None, text]], "method": "plain text", "pages": 1}


def _ocr_image(data: bytes, suffix: str) -> dict:
    import httpx
    from PIL import Image

    from catix.docs.sources import lighton, tesseract

    im = _image(data, suffix)
    rgba = im.convert("RGBA")
    Image.alpha_composite(Image.new("RGBA", rgba.size, "white"), rgba).convert("RGB").save("page.png", format="PNG")
    if lighton.available():
        try:
            markdown = lighton.read_page(Path("page.png"))
            return {"page_texts": [[1, lighton.text_of_pages([markdown])]], "method": lighton.METHOD, "pages": 1}
        except httpx.HTTPError:
            if lighton.available():
                raise
    if not tesseract.available():
        sys.exit(AWAY)
    text = tesseract.read_page(Path("page.png"))  # (a failure exits non-zero: the reader's caller takes it as ReadFailed)
    return {"page_texts": [[1, tesseract.text_of_pages([text])]], "method": tesseract.METHOD, "pages": 1}


def _outline(pdf: Path) -> list[dict]:
    """The PDF's bookmarks: [{"level", "title", "page"}] (page 1-based), in order; [] when it has none."""
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(str(pdf))
    try:
        found = []
        for item in doc.get_toc(max_depth=3):
            dest = item.get_dest()
            index = dest.get_index() if dest is not None else None
            title = " ".join(item.get_title().split())
            if index is None or not title:
                continue
            found.append({"level": item.level, "title": title[:200], "page": index + 1})
            if len(found) >= MAX_OUTLINE:
                break
        return found
    finally:
        doc.close()


def _safe_outline(pdf: Path) -> list[dict]:
    try:
        return _outline(pdf)
    except Exception:  # noqa: BLE001 - a broken outline must not cost the text
        return []


def _too_much_text(pages: int, outline: list[dict] | None = None) -> dict:
    return {"page_texts": None, "method": "", "pages": pages, "skipped": TEXT_LIMIT_NOTE, "outline": outline or []}


def _pdf(pdf: Path) -> dict:
    from catix.docs.sources import opendataloader, regulations

    outline = _safe_outline(pdf)
    pages = regulations.pages_of(pdf)
    if pages > regulations.MAX_PAGES:
        return {"page_texts": None, "method": "", "pages": pages, "skipped": f"more than {regulations.MAX_PAGES} pages", "outline": outline}
    layer = regulations.layer_text(pdf, marked=True)
    if layer is not None:
        text, method = layer
    else:
        if pages > regulations.MAX_OCR_PAGES:
            return {"page_texts": None, "method": "", "pages": pages, "skipped": "scan too long for OCR", "outline": outline}
        try:
            text, method = regulations.ocr_text(pdf, marked=True)
        except regulations.NotRead as e:
            if e.away:
                sys.exit(AWAY)
            raise
    if len(text) > MAX_TEXT_CHARS:
        return _too_much_text(pages, outline)
    return {"page_texts": opendataloader.split_pages(text), "method": method, "pages": pages, "outline": outline}


def _jpeg(im) -> str:
    from PIL import Image

    im.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
    rgba = im.convert("RGBA")
    flat = Image.alpha_composite(Image.new("RGBA", rgba.size, "white"), rgba).convert("RGB")
    buffer = io.BytesIO()
    flat.save(buffer, format="JPEG", quality=JPEG_QUALITY)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def _page_images(pdf: Path, first: int, last: int) -> dict:
    """{"pages": count, "images": [base64 JPEG of each page first..last that exists]}."""
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(str(pdf))
    try:
        count = len(doc)
        images = []
        for index in range(first - 1, min(last, count)):
            page = doc[index]
            width, height = page.get_size()
            images.append(_jpeg(page.render(scale=MAX_SIDE / max(width, height)).to_pil()))
        return {"pages": count, "images": images}
    finally:
        doc.close()


def read(data: bytes, suffix: str, outline_only: bool = False, pages: tuple[int, int] | None = None) -> dict:
    if pages is not None and suffix in IMAGE_FORMATS:
        return {"pages": 1, "images": [_jpeg(_image(data, suffix))] if pages[0] == 1 else []}
    if outline_only and suffix != ".pdf" and suffix not in OFFICE:
        return {"outline": []}
    if pages is None and suffix in (".txt", ".md"):
        return _plain(data)
    if pages is None and suffix in IMAGE_FORMATS:
        return _ocr_image(data, suffix)
    if suffix != ".pdf" and suffix not in OFFICE:
        raise ValueError("format")
    path = Path(f"input{suffix}")
    path.write_bytes(data)
    if suffix in OFFICE:
        from catix.docs.sources import regulations

        path = regulations.to_pdf(path)
        if not path.exists():
            raise ValueError("conversion")
    if outline_only:
        return {"outline": _outline(path)}
    if pages is not None:
        return _page_images(path, *pages)
    return _pdf(path)


def main() -> None:
    resource.setrlimit(resource.RLIMIT_AS, (4 * 1024**3, 4 * 1024**3))
    resource.setrlimit(resource.RLIMIT_CPU, (1200, 1200))
    resource.setrlimit(resource.RLIMIT_FSIZE, (512 * 1024**2, 512 * 1024**2))
    resource.setrlimit(resource.RLIMIT_NOFILE, (1024, 1024))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    data = sys.stdin.buffer.read(MAX_BYTES + 1)
    if not data or len(data) > MAX_BYTES:
        raise ValueError("size")
    # Imported modules may print (tracing banner): only the result goes to the real stdout.
    out, sys.stdout = sys.stdout, sys.stderr
    mode = sys.argv[2] if len(sys.argv) > 2 else None
    pages = (int(sys.argv[3]), int(sys.argv[4])) if mode == "pages" else None
    result = read(data, sys.argv[1], outline_only=mode == "outline", pages=pages)
    if texts := result.get("page_texts"):
        if len(texts) > MAX_TEXT_PAGES or sum(len(text) for _, text in texts) > MAX_TEXT_CHARS:
            result = _too_much_text(result["pages"], result.get("outline"))
    out.write(json.dumps(result))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # Never disclose file content, filenames, parser diagnostics, or local paths.
        sys.exit(1)
