"""Turn an uploaded file into text sections, then into chunks small enough to embed.

Supported: .md .txt .csv .json .log .html .htm .pdf .docx
Each section keeps where it came from (page number for PDFs) so search results can point back to it.
"""
from __future__ import annotations

import io
import re
import zipfile
from html.parser import HTMLParser
from xml.etree import ElementTree

TEXT_TYPES = {".md", ".markdown", ".txt", ".csv", ".json", ".log"}
SUPPORTED = TEXT_TYPES | {".html", ".htm", ".pdf", ".docx"}


class UnsupportedFile(ValueError):
    pass


def extract(filename: str, data: bytes) -> list[dict]:
    """-> [{"text": ..., "page": int | None}]"""
    ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext in TEXT_TYPES:
        return [{"text": data.decode("utf-8", errors="replace"), "page": None}]
    if ext in (".html", ".htm"):
        return [{"text": _html_text(data.decode("utf-8", errors="replace")), "page": None}]
    if ext == ".pdf":
        return _pdf(data)
    if ext == ".docx":
        return [{"text": _docx(data), "page": None}]
    raise UnsupportedFile(f"{ext or 'no extension'} is not supported; use one of {', '.join(sorted(SUPPORTED))}")


def _pdf(data: bytes) -> list[dict]:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    return [{"text": page.extract_text() or "", "page": i} for i, page in enumerate(reader.pages, 1)]


def _docx(data: bytes) -> str:
    """No python-docx needed: a .docx is a zip, the text is in word/document.xml."""
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        root = ElementTree.fromstring(z.read("word/document.xml"))
    paras = ["".join(t.text or "" for t in p.iter(f"{ns}t")) for p in root.iter(f"{ns}p")]
    return "\n\n".join(p for p in paras if p.strip())


class _Text(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "tr", "section", "article"}

    def __init__(self) -> None:
        super().__init__()
        self.out: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        elif tag in self.BLOCK:
            self.out.append("\n\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


def _html_text(html: str) -> str:
    p = _Text()
    p.feed(html)
    return "".join(p.out)


def title_of(filename: str, sections: list[dict]) -> str:
    """First markdown heading if there is one, otherwise the file name without extension."""
    first = next((s["text"] for s in sections if s["text"].strip()), "")
    m = re.match(r"\s*#\s+(.+)", first)
    return m.group(1).strip()[:120] if m else filename.rsplit(".", 1)[0][:120]


def chunk(sections: list[dict], size: int = 900, overlap: int = 120) -> list[dict]:
    """Pack paragraphs into chunks of about `size` characters. A paragraph longer than that is cut
    into windows that overlap a little, so a sentence on the boundary still lands whole in one chunk."""
    out: list[dict] = []
    for sec in sections:
        paras = [re.sub(r"[ \t]+", " ", p).strip() for p in re.split(r"\n\s*\n", sec["text"])]
        buf = ""
        for p in filter(None, paras):
            if len(p) > size:
                if buf:
                    out.append({"text": buf, "page": sec["page"]})
                    buf = ""
                step = size - overlap
                out.extend({"text": p[i:i + size], "page": sec["page"]} for i in range(0, len(p), step)
                           if p[i:i + size].strip())
            elif len(buf) + len(p) + 2 > size:
                out.append({"text": buf, "page": sec["page"]})
                buf = p
            else:
                buf = f"{buf}\n\n{p}" if buf else p
        if buf:
            out.append({"text": buf, "page": sec["page"]})
    return out
