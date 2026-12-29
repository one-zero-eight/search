"""Local guides and the public Catix pages maintained in one-zero-eight/website."""

import logging
import re
from pathlib import Path

import httpx

from catix.docs.sources import network
from catix.docs.store import PRODUCER, Document

log = logging.getLogger(__name__)
PREFIX = "guide/"
FOLDER = Path(__file__).resolve().parent.parent / "guide"
GITHUB = "https://github.com/one-zero-eight/search/blob/main/src/catix/docs/guide"
WEBSITE = "https://raw.githubusercontent.com/one-zero-eight/website/main/src/components/search/catix-docs"
REMOTE = ("how-it-works", "mcp")
LINKS = {
    "telegram": "https://t.me/catlxbot",
    "browser-extension": "https://innohassle.ru/extension",
    **{topic: f"https://innohassle.ru/catix/{topic}" for topic in REMOTE},
}
FILE = re.compile(r"^(?P<topic>[a-z-]+)\.(?P<lang>ru|en)\.md$")


def _document(topic: str, lang: str, text: str, resource: str) -> Document:
    title, _, body = text.strip().partition("\n")
    if not title.startswith("# ") or not title[2:].strip() or not body.strip():
        raise ValueError(f"guide file without a # title or body: {resource}")
    title = title[2:].strip()
    return Document(
        path=f"{PREFIX}{topic}.{lang}",
        meta={"type": "guide", "title": title, "resource": resource, "language": lang,
              "sources": [{"resource": LINKS[topic], "title": title}],
              "generated": {"by": f"{PRODUCER} guide"}, "status": "published"},
        body=text.strip() + "\n",
    )


def _markdown(mdx: str) -> str:
    # The website supplies the page's H1 and renders a private chat list inside RequireAuth.
    text = re.sub(r"^import .*;\s*$", "", mdx, flags=re.MULTILINE).strip()
    text = re.sub(r'<div className="not-prose">\s*<RequireAuth>.*?</RequireAuth>\s*</div>\s*', "", text, flags=re.DOTALL)
    if not text.startswith("## ") or "\n### " not in text or re.search(r"^\s*</?[A-Z]", text, re.MULTILINE):
        raise ValueError("unexpected website guide markup")
    # The index splits at H2: promote the page title to H1 and section headings to H2.
    text = re.sub(r"^(#{2,6}) ", lambda match: match.group(1)[1:] + " ", text, flags=re.MULTILINE)
    return text.replace("](/", "](https://innohassle.ru/")


def compile_all() -> tuple[list[Document], tuple[str, ...]]:
    """Return documents and paths to retain in the index when a website page fails to load."""
    documents = []
    for file in sorted(FOLDER.glob("*.md")):
        found = FILE.match(file.name)
        if not found:
            raise ValueError(f"guide file name: {file.name}")
        topic, lang = found["topic"], found["lang"]
        if topic not in LINKS:
            raise ValueError(f"guide topic without a link: {topic}")
        documents.append(_document(topic, lang, file.read_text(encoding="utf-8"), f"{GITHUB}/{file.name}"))

    keep = []
    try:
        with network.client(timeout=10) as client:
            for topic in REMOTE:
                for lang, suffix in (("en", ""), ("ru", ".ru")):
                    url = f"{WEBSITE}/{topic}{suffix}.mdx"
                    try:
                        response = network.read(client, "GET", url, lambda target: network.authority(target) == network.authority(WEBSITE),
                                                timeout=10, pause=0).raise_for_status()
                        text = _markdown(response.content.decode("utf-8"))
                        documents.append(_document(topic, lang, text, LINKS[topic]))
                    except (httpx.HTTPError, ValueError) as exc:
                        path = f"{PREFIX}{topic}.{lang}"
                        log.warning("Keeping indexed %s: %s", path, exc)
                        keep.append(path)
    except (httpx.HTTPError, ValueError) as exc:
        for topic in REMOTE:
            for lang in ("en", "ru"):
                path = f"{PREFIX}{topic}.{lang}"
                if path not in keep and not any(doc.path == path for doc in documents):
                    log.warning("Keeping indexed %s: %s", path, exc)
                    keep.append(path)
    documents.sort(key=lambda document: document.path)
    return documents, tuple(keep)
