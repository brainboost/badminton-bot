"""File bytes -> lines with page numbers. Dev/script only: the Lambda never imports this."""

import io
from dataclasses import dataclass
from pathlib import PurePath


@dataclass(frozen=True)
class Line:
    page: int | None
    text: str


def _pdf(data: bytes) -> list[Line]:
    from pypdf import PdfReader

    out = []
    for n, page in enumerate(PdfReader(io.BytesIO(data)).pages, start=1):
        out += [Line(n, t) for t in (page.extract_text() or "").splitlines()]
    if not any(line.text.strip() for line in out):
        raise ValueError("no extractable text (scanned PDF?)")
    return out


def _docx(data: bytes) -> list[Line]:
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    doc = Document(io.BytesIO(data))
    out = []
    for el in doc.element.body.iterchildren():
        if el.tag.endswith("}p"):
            p = Paragraph(el, doc)
            style = p.style.name if p.style is not None else ""
            if style.startswith("Heading ") and style[8:].isdigit():
                out.append(Line(None, "#" * int(style[8:]) + " " + p.text))
            else:
                out.append(Line(None, p.text))
        elif el.tag.endswith("}tbl"):
            for row in Table(el, doc).rows:
                out.append(Line(None, "| " + " | ".join(c.text.strip() for c in row.cells) + " |"))
    return out


def lines(name: str, data: bytes) -> list[Line]:
    match PurePath(name).suffix.lower():
        case ".pdf":
            return _pdf(data)
        case ".docx":
            return _docx(data)
        case ".md" | ".txt":
            return [Line(None, t) for t in data.decode("utf-8").splitlines()]
    raise ValueError("unsupported file type")
