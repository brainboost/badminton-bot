"""Pure chunking helpers: structure signals, sections, size-bounded splits, semantic cuts."""

import math
import re
import statistics
from dataclasses import dataclass

from badminton_bot.rag.extract import Line

MIN_CHARS = 200
MAX_CHARS = 2000

_HEADING = re.compile(r"^(#{1,6}) +(\S.*)$")
_NUMBERED = re.compile(r"^(\d+(?:\.\d+)*)\.?\s+\S")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+|\n+")


@dataclass(frozen=True)
class Section:
    path: str
    lines: list[Line]


def _is_numbered(text: str) -> bool:
    return len(text) < 120 and _NUMBERED.match(text) is not None


def signals(lines: list[Line]) -> dict:
    return {
        "headings": sum(1 for x in lines if _HEADING.match(x.text)),
        "numbered": sum(1 for x in lines if _is_numbered(x.text)),
        "tables": sum(1 for x in lines if x.text.startswith("|")),
    }


def heading_boundaries(lines: list[Line]) -> list[tuple[int, str, int]]:
    out = []
    for i, x in enumerate(lines):
        if m := _HEADING.match(x.text):
            out.append((i, m[2].strip(), len(m[1])))
        elif _is_numbered(x.text):
            out.append((i, x.text.strip(), _NUMBERED.match(x.text)[1].count(".") + 1))
    return out


def sections(lines: list[Line], boundaries: list[tuple[int, str, int]]) -> list[Section]:
    bounds = sorted(boundaries)
    if not bounds:
        return [Section("", lines)] if lines else []
    out: list[Section] = []
    if any(x.text.strip() for x in lines[: bounds[0][0]]):
        out.append(Section("", lines[: bounds[0][0]]))
    stack: list[tuple[int, str]] = []
    for n, (start, title, level) in enumerate(bounds):
        stack = [(lv, t) for lv, t in stack if lv < level] + [(level, title)]
        end = bounds[n + 1][0] if n + 1 < len(bounds) else len(lines)
        out.append(Section(" > ".join(t for _, t in stack), lines[start:end]))
    return out


def _hard_cut(text: str, size: int) -> list[str]:
    """Cut at whitespace so each piece is <= size."""
    out = []
    while len(text) > size:
        cut = text.rfind(" ", 0, size)
        cut = cut if cut > 0 else size
        out.append(text[:cut].strip())
        text = text[cut:].strip()
    return out + [text] if text else out


def sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENTENCE_END.split(text) if s and s.strip()]


def split(text: str) -> list[str]:
    """Pack paragraphs (then sentences) into pieces of MIN_CHARS..MAX_CHARS.

    Units are capped at MAX_CHARS - MIN_CHARS, so a piece below MIN_CHARS always has room for
    the next unit: only the last piece can be short.
    """
    cap = MAX_CHARS - MIN_CHARS
    units: list[str] = []
    for para in re.split(r"\n\s*\n", text):
        para = para.strip()
        if len(para) <= cap:
            units += [para] if para else []
        else:
            for s in sentences(para):
                units += _hard_cut(s, cap)
    pieces: list[str] = []
    cur = ""
    for u in units:
        if cur and len(cur) + 2 + len(u) > MAX_CHARS:
            pieces.append(cur)
            cur = u
        else:
            cur = f"{cur}\n\n{u}" if cur else u
    return pieces + [cur] if cur else pieces


def _cosine(a: list[float], b: list[float]) -> float:
    na, nb = math.hypot(*a), math.hypot(*b)
    return sum(x * y for x, y in zip(a, b, strict=True)) / (na * nb) if na and nb else 0.0


def semantic(sents: list[str], embeddings: list[list[float]]) -> list[str]:
    """Cut where neighbour similarity falls below the 25th percentile (never under MIN_CHARS)."""
    sims = [_cosine(embeddings[i], embeddings[i + 1]) for i in range(len(sents) - 1)]
    threshold = statistics.quantiles(sims, n=4)[0] if len(sims) >= 2 else -2.0
    pieces: list[str] = []
    cur = ""
    for i, s in enumerate(sents):
        if cur and (
            len(cur) + 1 + len(s) > MAX_CHARS or (sims[i - 1] < threshold and len(cur) >= MIN_CHARS)
        ):
            pieces.append(cur)
            cur = ""
        cur = f"{cur} {s}" if cur else s
    if cur:
        pieces.append(cur)
    return [p for piece in pieces for p in _hard_cut(piece, MAX_CHARS)]
