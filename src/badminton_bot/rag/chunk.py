"""Pure chunking helpers: structure signals, sections, size-bounded splits, semantic cuts."""

import math
import re
import statistics
from dataclasses import dataclass

from badminton_bot.rag.extract import Line

MIN_CHARS = 200
MAX_CHARS = 2000

_HEADING = re.compile(r"^(#{1,6}) +(\S.*)$")
# A clause number has a dot: "9." or "9.1" ("2 m from the net" is a wrapped line, not a clause).
_NUMBERED = re.compile(r"^(\d+(?:\.\d+)+|\d+(?=\.))\.?\s+\S")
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


def _with_prev(bounds: list[tuple[int, str, int]]):
    return zip(bounds, [-1] + [b[0] for b in bounds], strict=False)


def _lead_in(lines: list[Line], start: int, prev: int) -> int:
    """A line ending in ':' just before a heading introduces it ("In case of 2 above, the
    following variation shall apply:"), so it starts that section, not ends the previous one."""
    i = start
    while i - 1 > prev and not lines[i - 1].text.strip():
        i -= 1
    return i - 1 if i - 1 > prev and lines[i - 1].text.rstrip().endswith(":") else start


def sections(lines: list[Line], boundaries: list[tuple[int, str, int]]) -> list[Section]:
    bounds = [
        (_lead_in(lines, s, prev), t, lv) for (s, t, lv), prev in _with_prev(sorted(boundaries))
    ]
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


def _size(sec: Section) -> int:
    return len("\n".join(x.text for x in sec.lines).strip())


def _common(a: str, b: str) -> str:
    """Deepest shared ancestor of two section paths ("" if none)."""
    out = []
    for x, y in zip(a.split(" > "), b.split(" > "), strict=False):
        if x != y:
            break
        out.append(x)
    return " > ".join(out)


def pack(secs: list[Section]) -> list[Section]:
    """Pack consecutive sections that share an ancestor into groups of up to MAX_CHARS, labelled
    with that ancestor. A run of one-line items ("5.30. You used your communication device.")
    becomes one chunk under "5. Explanations for Warnings and Faults" instead of many tiny ones
    under the wrong label, and nothing crosses into another chapter. A full group starts a new
    one, so a long chapter keeps subsection labels; only a bare heading (a tiny group) may join
    past MAX_CHARS (split() cuts later). A tiny untitled preamble joins the next section."""
    out: list[Section] = []
    for sec in secs:
        if out:
            prev = out[-1]
            common = _common(prev.path, sec.path) if prev.path else ""
            fits = _size(prev) + _size(sec) <= MAX_CHARS
            if common and (fits or _size(prev) < MIN_CHARS):
                out[-1] = Section(common, prev.lines + sec.lines)
                continue
            if not prev.path and _size(prev) < MIN_CHARS:
                out[-1] = Section(sec.path, prev.lines + sec.lines)
                continue
        out.append(sec)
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
    units: list[tuple[str, str]] = []  # (separator before it, text)
    for para in re.split(r"\n\s*\n", text):
        para = para.strip()
        if len(para) <= cap:
            units += [("\n\n", para)] if para else []
        else:  # an oversize paragraph's sentences stay one paragraph
            cut = [c for s in sentences(para) for c in _hard_cut(s, cap)]
            units += [("\n\n" if i == 0 else " ", c) for i, c in enumerate(cut)]
    pieces: list[str] = []
    cur = ""
    for sep, u in units:
        if cur and len(cur) + len(sep) + len(u) > MAX_CHARS:
            pieces.append(cur)
            cur = u
        else:
            cur = f"{cur}{sep}{u}" if cur else u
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
