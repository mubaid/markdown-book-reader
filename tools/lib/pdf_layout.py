"""Layout-aware PDF text extraction and chapter assembly.

The PDF converter used to work on PyMuPDF *blocks* and guess paragraphs from
capitalisation. That is too coarse for typeset books: running heads, folios,
drop caps, footnotes, indented quotations, hanging-indent reference lists and
hyphenated line breaks all survive as body text.

This module works on *lines* and keeps the layout signals a book page
actually provides:

* x position - margin, first-line indent, quote and list indents,
* font size - body, footnote, heading, drop cap, running head,
* y position - running head, body, footnote block at the page foot,
* repetition across pages - running heads and folios.

Everything here is generic. Facts that cannot be guessed belong in an
optional *profile* (see :func:`load_profile`):

* ``tools/pdf_font_maps.json`` - character repairs for fonts whose encoding
  is broken (the repair table belongs to the *font*, not to the book),
* ``tools/pdf_profiles/<slug>.json`` - the facts of one book: chapter list,
  pages to skip, per-page line overrides, small-cap spelling, literal fixes.

A profile chapter looks like this::

    {
      "file": "00-foreword.md",
      "title": "Foreword",
      "pages": [4, 5],
      "body": 13.0,
      "heading_min": 15.0,
      "overrides": {"4": [{"pattern": "^Foreword$", "kind": "title"}]}
    }

``kind`` is one of ``drop``, ``title``, ``own``, ``ownstart``, ``owncont``,
``note``, ``quote``, ``ref``, ``head`` or ``body``. A chapter may also carry
``split`` to cut a page range into several chapters::

    "split": {"pattern": "^chapter\\\\s*\\\\[(\\\\d+)\\\\]\\\\s*(.*)$",
              "title": "Chapter {1}: {2}"}
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from collections import Counter, defaultdict

try:  # package import
    from .common import slugify
except ImportError:  # direct import
    from common import slugify

# --------------------------------------------------------------------------
# Character classes
# --------------------------------------------------------------------------

FOLIO = re.compile(r"^(?:[ivxlcdm]{1,7}|\d{1,4}|[-–—]\s*\d{1,4}\s*[-–—])$", re.I)
LETTER_SPACED = re.compile(r"^(?:[A-Za-z]\s){3,}[A-Za-z]\.?$")
SENTENCE_END = re.compile(r"[.!?:;)\]}\"”’]\s*$")
CHAPTER_LABEL = re.compile(
    r"^(?:chapter|part|book|volume|section)\s+([0-9]+|[ivxlcdm]+)\b", re.I
)

# Words that head a section even when the type size does not stand out.
SECTION_WORDS = re.compile(
    r"^(?:foreword|acknowledg(e)?ments?|introduction|conclusion|"
    r"epilogue|preface|prologue|references|bibliography|contents|index|"
    r"appendix|notes|summary|abstract|afterword)\b",
    re.I,
)

# Characters that show up when a PDF font has no ToUnicode map and the reader
# falls back to the Macintosh character set. They are almost never what the
# author wrote, so the converter reports them.
# Characters that only show up when a PDF font with a broken encoding falls
# back to the Macintosh character set. Legitimate typography such as a bullet
# or an ellipsis is not part of this set.
MOJIBAKE = set("Ï‰¥¢¤ß·^~|<>¬ƒ")

# Line roles.
DROP = "drop"
DROPCAP = "dropcap"
BODY = "body"
HEADING = "heading"
TITLE = "title"
QUOTE = "quote"
LIST = "list"
NOTE = "note"
OWN = "own"
OWN_START = "ownstart"
OWN_CONT = "owncont"

# Fonts that only draw ornaments, rules and other decoration.
DECORATIVE_FONTS = ("Poetica", "LDecoration", "MinionExp", "BemboExpert",
                     "MyriadPro")

# --------------------------------------------------------------------------
# Profiles: optional per-book overrides
# --------------------------------------------------------------------------

DEFAULT_PROFILE = {
    "title": None,
    "authors": [],
    "year": None,
    "language": None,
    "cover": None,
    "chapters": [],           # [{"title", "pages", "body", "heading_min", ...}]
    "page_overrides": {},     # {"31": [{"pattern": "...", "kind": "own"}]}
    "small_caps_fonts": [],   # font names that render small caps
    "small_cap_words": {},    # exact small-cap text -> preferred casing
    "replacements": [],       # [{"from": ..., "to": ..., "regex": true}]
    "drop_pages": [],         # page numbers to skip entirely
    "note_heading": "Notes",
    "keep_hyphen": [],        # extra word stems that keep a hyphen
    "font_maps": {},          # per font character repair tables
    "heading_min": 0.0,       # absolute size that starts a heading
    "note_max_size": None,    # absolute size that ends a footnote
    "small_max_size": None,   # absolute size that ends quote/reference type
}


def load_profile(path: str | None) -> dict:
    """Load and validate an optional JSON profile."""
    profile = json.loads(json.dumps(DEFAULT_PROFILE))
    if not path:
        return profile
    with open(path, "r", encoding="utf-8") as handle:
        raw = json.load(handle)
    for key, value in raw.items():
        if key.startswith("_"):
            continue  # comment key
        if key not in profile:
            raise ValueError(f"unknown profile key: {key}")
        profile[key] = value
    return profile


def discover_profile(source: str, book_id: str | None = None) -> str | None:
    """Find a profile next to the PDF, then in ``tools/pdf_profiles``."""
    stem = os.path.splitext(os.path.basename(source))[0]
    sibling = os.path.join(os.path.dirname(os.path.abspath(source)), stem + ".profile.json")
    if os.path.isfile(sibling):
        return sibling
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidates = []
    if book_id:
        candidates.append(book_id)
    candidates.append(slugify(stem, fallback=""))
    for slug in candidates:
        if not slug:
            continue
        repo_profile = os.path.join(here, "pdf_profiles", slug + ".json")
        if os.path.isfile(repo_profile):
            return repo_profile
    return None


def shared_font_map_path() -> str:
    """Path of the shared per-font character repair table."""
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(here, "pdf_font_maps.json")


# --------------------------------------------------------------------------
# Line extraction
# --------------------------------------------------------------------------


def _span_dict(span: dict) -> dict:
    x0, y0, x1, y1 = span.get("bbox", (0, 0, 0, 0))
    return {
        "text": span.get("text") or "",
        "font": span.get("font") or "",
        "size": round(float(span.get("size") or 0), 2),
        "flags": int(span.get("flags") or 0),
        "x0": x0,
        "y0": y0,
        "x1": x1,
        "y1": y1,
    }


def join_spans(spans: list[dict]) -> str:
    """Concatenate the spans of one line.

    A PDF sometimes places two spans a hair apart without a space between
    them. The gap between the glyph boxes shows that, except when both sides
    are letters (a word split over two fonts).
    """
    out: list[str] = []
    prev: dict | None = None
    for span in spans:
        text = span["text"]
        if prev is not None and out:
            gap = span["x0"] - prev["x1"]
            prev_letter = prev["text"][-1:].isalpha()
            next_letter = text[:1].isalpha()
            if (gap > 0.35 and not prev["text"].endswith((" ", " "))
                    and not text.startswith(" ") and not out[-1].endswith(" ")
                    and not (prev_letter and next_letter)):
                out.append(" ")
        out.append(text)
        prev = span
    return "".join(out)


def extract_lines(page) -> list[dict]:
    """Return the text lines of one page with their span layout."""
    lines: list[dict] = []
    height = float(page.rect.height or 0)
    width = float(page.rect.width or 0)
    data = page.get_text("dict")
    for raw in data.get("blocks", []):
        if raw.get("type") != 0:
            continue
        for raw_line in raw.get("lines") or []:
            spans = [_span_dict(span) for span in raw_line.get("spans") or []]
            spans = [span for span in spans if span["text"]]
            if not spans:
                continue
            x0, y0, x1, y1 = raw_line.get("bbox", (0, 0, 0, 0))
            text = join_spans(spans)
            if not text.strip():
                continue
            lines.append({
                "page": page.number + 1,
                "x0": x0,
                "y0": y0,
                "x1": x1,
                "y1": y1,
                "size": max(span["size"] for span in spans),
                "text": text,
                "spans": spans,
                "fonts": sorted({span["font"] for span in spans}),
                "page_width": width,
                "page_height": height,
            })
    return lines


def order_lines(lines: list[dict], page_width: float) -> list[dict]:
    """Sort lines for reading, keeping two-column pages in column order."""
    if not lines:
        return []
    mid = page_width / 2
    spanning = [l for l in lines if l["x0"] < mid - 5 and l["x1"] > mid + 5]
    left = [l for l in lines if l not in spanning and (l["x0"] + l["x1"]) / 2 < mid]
    right = [l for l in lines if l not in spanning and (l["x0"] + l["x1"]) / 2 >= mid]

    if len(left) >= 4 and len(right) >= 4:
        ordered = sorted(left, key=lambda l: l["y0"]) + sorted(right, key=lambda l: l["y0"])
        if spanning:
            first_right = min(l["y0"] for l in right)
            top = [l for l in spanning if l["y0"] <= first_right]
            rest = [l for l in spanning if l not in top]
            ordered = sorted(top, key=lambda l: l["y0"]) + ordered + sorted(rest, key=lambda l: l["y0"])
        return ordered

    return sorted(lines, key=lambda l: (round(l["y0"], 1), l["x0"]))


# --------------------------------------------------------------------------
# Font maps and small caps
# --------------------------------------------------------------------------


def load_font_maps(path: str) -> dict[str, dict[str, str]]:
    """Load the shared font -> character repair table."""
    if not path or not os.path.isfile(path):
        return {}
    with open(path, "r", encoding="utf-8") as handle:
        raw = json.load(handle)
    return {str(font): {str(k): str(v) for k, v in mapping.items()}
            for font, mapping in raw.items()
            if not str(font).startswith("_")}


def _font_key(font: str) -> str:
    """Subset fonts carry a prefix such as ``ABCDEF+``; drop it."""
    return font.split("+")[-1] if "+" in font else font


def apply_font_maps(lines: list[dict], font_maps: dict[str, dict[str, str]]) -> set[str]:
    """Repair characters in fonts whose encoding is broken.

    Each line gets an ``unresolved`` entry with the suspicious characters that
    no map covers. The caller decides whether they matter: a cover page may
    carry presentation forms that the reader never shows.
    """
    if not font_maps:
        return set()
    tables = {font: table for font, table in font_maps.items()}
    shared = tables.get("*") or {}
    unresolved: set[str] = set()
    for line in lines:
        local: set[str] = set()
        for span in line["spans"]:
            table = dict(shared)
            table.update(tables.get(span["font"]) or {})
            table.update(tables.get(_font_key(span["font"])) or {})
            if table:
                span["text"] = "".join(table.get(char, char) for char in span["text"])
            for char in span["text"]:
                if is_mojibake_char(char):
                    local.add(char)
        line["text"] = join_spans(line["spans"])
        line["unresolved"] = local
        unresolved |= local
    return unresolved


def is_mojibake_char(char: str) -> bool:
    """True when a character looks like a broken-encoding artefact."""
    if char in MOJIBAKE:
        return True
    code = ord(char)
    # Private use area: Arabic presentation forms dumped as PUA.
    return 0xE000 <= code <= 0xF8FF


def detect_small_cap_fonts(lines: list[dict]) -> set[str]:
    """Guess which fonts render small caps.

    A small-caps face stores its text in lowercase letters while the page
    shows capitals, so a font whose alphabetic content is *only* lowercase is
    a small-caps font.
    """
    letters: dict[str, set[str]] = defaultdict(set)
    usage: Counter = Counter()
    for line in lines:
        for span in line["spans"]:
            font = span["font"]
            usage[font] += len(span["text"].strip())
            for char in span["text"]:
                if char.isalpha():
                    letters[font].add(char)

    suspects = set()
    for font, chars in letters.items():
        if usage[font] < 10 or len(chars) < 3:
            continue
        if any(char.isupper() for char in chars):
            continue
        suspects.add(font)
    return suspects


def apply_small_caps(lines: list[dict], fonts: set[str], words: dict[str, str]) -> None:
    """Uppercase small-cap spans and collapse letter-spaced headings.

    ``words`` maps the exact stored text to the casing the page shows, so a
    profile can keep ``Fuat Sezgin`` in title case while the rest of the
    small capitals become ``CE``, ``AH`` and friends.
    """
    if not fonts:
        return
    for line in lines:
        for span in line["spans"]:
            if span["font"] not in fonts and _font_key(span["font"]) not in fonts:
                continue
            text = span["text"]
            stripped = text.strip()
            if not stripped or not re.search(r"[A-Za-z]", stripped):
                continue
            lead = text[: len(text) - len(text.lstrip())]
            trail = text[len(text.rstrip()):]
            preferred = words.get(stripped)
            if preferred is not None:
                mapped = preferred
            elif LETTER_SPACED.match(stripped):
                mapped = re.sub(r"\s+", "", stripped).rstrip(".").title()
            else:
                mapped = stripped.upper()
            span["text"] = lead + mapped + trail
        line["text"] = join_spans(line["spans"])


# --------------------------------------------------------------------------
# Page metrics
# --------------------------------------------------------------------------


def _weight(line: dict) -> int:
    return max(1, len(line["text"].strip()))


def body_font_size(lines: list[dict], page_height: float = 0.0) -> float:
    """The dominant text size of a page (ignoring heads, feet and folios)."""
    weighted: Counter = Counter()
    for line in lines:
        if page_height and (line["y0"] < page_height * 0.09 or line["y1"] > page_height * 0.93):
            continue
        if FOLIO.match(line["text"].strip()):
            continue
        weighted[round(line["size"] * 2) / 2] += _weight(line)
    if not weighted:
        weighted = Counter({round(l["size"] * 2) / 2: _weight(l) for l in lines})
    if not weighted:
        return 11.0
    return min(weighted.items(), key=lambda item: (-item[1], item[0]))[0]


def dominant_size(lines: list[dict]) -> float:
    """The most common text size of a set of lines, weighted by length."""
    weighted: Counter = Counter()
    for line in lines:
        weighted[round(line["size"] * 2) / 2] += _weight(line)
    if not weighted:
        return 11.0
    return min(weighted.items(), key=lambda item: (-item[1], item[0]))[0]


def page_margin(lines: list[dict], body_size: float) -> float | None:
    """The left edge of the text column of a page.

    Pages alternate their margins, so this is measured per page. When a page
    holds no body-size text (a reference list, a title page) the left-most
    small type is used instead.
    """
    counts: Counter = Counter()
    for line in lines:
        if abs(line["size"] - body_size) > 0.25:
            continue
        counts[round(line["x0"], 1)] += 1
    if counts:
        return min(counts.items(), key=lambda item: (-item[1], item[0]))[0]
    small = [line for line in lines
             if body_size - 1.9 < line["size"] <= body_size - 1.2]
    if small:
        return min(line["x0"] for line in small)
    return None


def right_edge(lines: list[dict], body_size: float) -> float:
    """The right edge of the text column of a page."""
    best = 0.0
    for line in lines:
        if abs(line["size"] - body_size) > 0.6:
            continue
        best = max(best, line["x1"])
    return best


# --------------------------------------------------------------------------
# Running heads and folios
# --------------------------------------------------------------------------


def _normalise(text: str) -> str:
    text = re.sub(r"\d+", "#", text.lower())
    return re.sub(r"\s+", " ", text).strip()


def find_running_lines(pages: list[list[dict]], heights: list[float]) -> set[tuple[int, int]]:
    """Return (page, index) pairs of running heads, feet and folios."""
    counts: Counter = Counter()
    for lines in pages:
        if not lines:
            continue
        height = heights[lines[0]["page"] - 1]
        for line in lines:
            if not (line["y0"] < height * 0.09 or line["y1"] > height * 0.93):
                continue
            key = _normalise(line["text"])
            if len(key) > 2:
                counts[key] += 1

    threshold = max(3, int(len(pages) * 0.12))
    repeated = {key for key, count in counts.items() if count >= threshold}

    dropped: set[tuple[int, int]] = set()
    for lines in pages:
        if not lines:
            continue
        height = heights[lines[0]["page"] - 1]
        for index, line in enumerate(lines):
            text = line["text"].strip()
            if not (line["y0"] < height * 0.09 or line["y1"] > height * 0.93):
                continue
            if FOLIO.match(text) or _normalise(text) in repeated:
                dropped.add((line["page"], index))
                continue
            if line["y0"] < height * 0.09 and len(text) <= 90:
                letters = [char for char in text if char.isalpha()]
                if letters and all(char.isupper() for char in letters):
                    dropped.add((line["page"], index))
    return dropped


# --------------------------------------------------------------------------
# Classification
# --------------------------------------------------------------------------


def _bold_ratio(line: dict) -> float:
    bold = 0
    total = 0
    for span in line["spans"]:
        chars = len(span["text"].strip())
        total += chars
        if not chars:
            continue
        flags = span["flags"]
        font = span["font"].lower()
        if flags & 16 or "bold" in font or "black" in font or "semibold" in font:
            bold += chars
    return bold / total if total else 0.0


def override_kind(line: dict, page_overrides: dict) -> str | None:
    """Apply the profile's per-page line overrides."""
    for rule in page_overrides.get(str(line["page"])) or []:
        pattern = rule.get("pattern")
        if pattern and re.match(pattern, line["text"].strip(), re.I):
            return rule.get("kind")
    return None


def classify_line(line: dict, body_size: float, margin: float, page_height: float,
                  heading_min: float = 0.0, note_max: float | None = None,
                  small_max: float | None = None) -> str:
    """Assign a role to one line.

    ``note_max`` and ``small_max`` are the type sizes that separate body
    text from footnotes and from quote or reference type. They default to
    offsets from the body size.
    """
    text = line["text"].strip()
    size = line["size"]
    if not text:
        return DROP
    if "\x00" in text or "¶" in text:
        return DROP
    if any(name in font for font in line["fonts"] for name in DECORATIVE_FONTS):
        return DROP
    if FOLIO.match(text) and size <= body_size - 0.5:
        return DROP

    if note_max is None:
        note_max = body_size - 1.9
    if small_max is None:
        small_max = body_size - 1.2

    if size >= body_size * 1.4 and len(text) <= 2:
        return DROPCAP
    if size <= note_max:
        return NOTE
    if size <= small_max:
        if margin and line["x0"] > margin + 18:
            return QUOTE
        return LIST
    if heading_min and size >= heading_min:
        return HEADING
    if not heading_min:
        # Without a profile hint the size of the type has to decide.
        if size >= body_size * 1.25:
            return HEADING
    if _bold_ratio(line) >= 0.6 and size >= body_size * 1.04:
        return HEADING
    if SECTION_WORDS.match(text) and len(text) <= 60:
        return HEADING
    if CHAPTER_LABEL.match(text) and size >= body_size * 1.05:
        return HEADING
    return BODY


# --------------------------------------------------------------------------
# Text repair helpers
# --------------------------------------------------------------------------


def build_vocabulary(lines: list[dict]) -> set[str]:
    """All word forms that appear in the document."""
    words: set[str] = set()
    for line in lines:
        for token in re.findall(r"\S+", line["text"]):
            token = token.strip(".,;:!?()[]\"“”‘’—–-")
            if token:
                words.add(token.lower())
    return words


DEFAULT_KEEP_HYPHEN = {
    "al", "self", "well", "far", "non", "uni", "multi", "counter", "ex",
    "quasi", "pseudo", "co", "psycho", "manic", "belief", "obsessive",
}


def join_hyphen(left: str, right: str, vocabulary: set[str],
                keep: set[str] | None = None) -> str:
    """Join a word that was broken across lines.

    A hyphen that survives typesetting is either a real compound (keep it) or
    a soft break (drop it). The document's own vocabulary decides: if the
    hyphenated form occurs elsewhere, the compound is real.
    """
    keep = DEFAULT_KEEP_HYPHEN if keep is None else keep
    left = left.rstrip()
    right = right.lstrip()
    if not left.endswith("-"):
        return left + " " + right
    head = left[:-1]
    if not head:
        return left + right
    if "-" in head:
        # A compound that already contains a hyphen: only the break hyphen goes.
        return head + right
    if head.isdigit() and right[:1].isdigit():
        # A page range such as "190-" + "191".
        return head + "-" + right
    if (head + "-" + right).lower() in vocabulary:
        return head + "-" + right
    if (head + right).lower() in vocabulary:
        return head + right
    if head.lower() in keep:
        return head + "-" + right
    return head + right


def append_text(buffer: list[str], text: str, vocabulary: set[str],
                keep: set[str] | None = None) -> list[str]:
    """Append a line to a paragraph buffer, healing a line-break hyphen."""
    if not buffer:
        buffer.append(text)
        return buffer
    prev = buffer[-1].rstrip()
    if prev.endswith("/"):
        buffer[-1] = prev + text.lstrip()
        return buffer
    if prev.endswith("-"):
        parts = prev.split()
        left = parts[-1] if parts else ""
        right = text.split()[0] if text.split() else ""
        if right:
            joined = join_hyphen(left, right, vocabulary, keep)
            buffer[-1] = prev[: len(prev) - len(left)] + joined + text[len(right):]
            return buffer
    buffer.append(text)
    return buffer


def fix_page_ranges(text: str) -> str:
    """Restore the en dash in page ranges such as ``(p. 272 273)``."""
    return re.sub(r"(\b[Pp]{1,2}\.\s*\d{1,4})\s+(\d{1,4})", r"\1–\2", text)


def fix_spacing(text: str) -> str:
    """Repair missing and duplicated spaces."""
    text = re.sub(r"(?<=\d)(?=[A-Z][a-z])", " ", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\s+([,.;:!?%])", r"\1", text)
    return text


def apply_replacements(text: str, replacements: list[dict]) -> str:
    """Apply the profile's literal and regular-expression replacements."""
    for rule in replacements or []:
        source = rule.get("from")
        if not source:
            continue
        target = rule.get("to", "")
        if rule.get("regex"):
            text = re.sub(source, target, text)
        else:
            text = text.replace(source, target)
    return text


def fix_small_cap_opener(text: str) -> str:
    """Turn a leading run of capitals into sentence case.

    Books often open a chapter with a small-caps phrase such as
    ``IN THE FIRST PART of this book``. The capitals carry no meaning, so
    only the first word keeps its capital.
    """
    match = re.match(r"^([A-Z]{2,}(?:\s+[A-Z]{2,})*)(\s+)([a-z])", text)
    if not match:
        return text
    words = match.group(1).split()
    fixed = words[0].capitalize() + " " + " ".join(w.lower() for w in words[1:])
    return fixed + match.group(2) + match.group(3) + text[match.end():]


# --------------------------------------------------------------------------
# Chapter planning
# --------------------------------------------------------------------------


def plan_chapters(doc, pages: list[list[dict]], profile: dict) -> list[dict]:
    """Decide where the chapters start.

    A profile wins. Without one, the PDF outline is used, and if the document
    has no outline the biggest type on each page is taken as a chapter start.
    """
    specs = profile.get("chapters") or []
    if specs:
        planned: list[dict] = []
        for index, spec in enumerate(specs):
            page_numbers = spec.get("pages")
            if not page_numbers:
                start = spec.get("start_page") or spec.get("page")
                end = spec.get("end_page")
                page_numbers = list(range(int(start or 1),
                                          int(end) + 1 if end else len(pages) + 1))
            planned.append({
                "title": spec.get("title") or f"Chapter {index + 1}",
                "file": spec.get("file"),
                "pages": [int(page) for page in page_numbers],
                "body": float(spec.get("body") or 0) or None,
                "heading_min": float(spec.get("heading_min") or 0),
                "overrides": spec.get("overrides") or {},
                "split": spec.get("split"),
            })
        return planned

    outline = []
    try:
        outline = doc.get_toc(simple=True) or []
    except Exception:
        outline = []
    if outline:
        planned = []
        for index, entry in enumerate(outline):
            level, title, page = entry[0], entry[1], entry[2]
            if level != 1:
                continue
            start = max(1, int(page))
            end = len(pages)
            for other in outline:
                if other[0] == 1 and int(other[2]) > start:
                    end = int(other[2]) - 1
                    break
            planned.append({
                "title": title,
                "file": None,
                "pages": list(range(start, end + 1)),
                "body": None,
                "heading_min": float(profile.get("heading_min") or 0),
                "overrides": {},
                "split": None,
            })
        if planned:
            return planned

    # No outline: the largest type on a page starts a chapter.
    planned = []
    current_title = None
    current_pages: list[int] = []
    for index, lines in enumerate(pages):
        if not lines:
            continue
        body = body_font_size(lines, lines[0].get("page_height", 0))
        big = [line for line in lines if line["size"] >= body * 1.25]
        if big and current_pages:
            planned.append({
                "title": current_title,
                "file": None,
                "pages": current_pages,
                "body": None,
                "heading_min": float(profile.get("heading_min") or 0),
                "overrides": {},
                "split": None,
            })
            current_pages = []
        if big:
            current_title = big[0]["text"].strip()
        current_pages.append(lines[0]["page"])
    if current_pages:
        planned.append({
            "title": current_title or "Chapter 1",
            "file": None,
            "pages": current_pages,
            "body": None,
            "heading_min": float(profile.get("heading_min") or 0),
            "overrides": {},
            "split": None,
        })
    return planned


# --------------------------------------------------------------------------
# Assembly
# --------------------------------------------------------------------------


def note_numbers(lines: list[dict], note_max: float) -> set[int]:
    """Footnote numbers defined at the bottom of a page."""
    numbers: set[int] = set()
    for line in lines:
        if line["size"] > note_max:
            continue
        match = re.match(r"^(\d{1,3})[.)]?\s", line["text"].strip())
        if match:
            numbers.add(int(match.group(1)))
    return numbers


def strip_markers(line: dict, body_size: float, numbers: set[int]) -> None:
    """Drop inline footnote markers (small digit spans that match a note)."""
    if not numbers:
        return
    kept = []
    for span in line["spans"]:
        text = span["text"]
        if span["size"] < body_size - 0.4 and re.fullmatch(r"\s*\d{1,3}\s*", text):
            if int(text.strip()) in numbers:
                continue
        kept.append(span)
    line["spans"] = kept
    line["text"] = join_spans(line["spans"])


def attach_drop_caps(lines: list[dict], body_size: float, margin: float | None) -> None:
    """Attach drop-cap letters to the line they belong to.

    A drop cap sits in the margin, sometimes slightly below the first line of
    its paragraph. The letter belongs to the closest indented line.
    """
    used: set[int] = set()
    for index, line in enumerate(lines):
        text = line["text"].strip()
        if len(text) > 2 or line["size"] < body_size * 1.4:
            continue
        best = None
        for other_index, other in enumerate(lines):
            if other_index == index or other_index in used:
                continue
            if abs(other["y0"] - line["y0"]) > 16:
                continue
            if margin is not None and other["x0"] <= margin + 5:
                continue
            if best is None or other["y0"] < lines[best]["y0"]:
                best = other_index
        if best is None:
            continue
        target = lines[best]
        # The drop-cap letter belongs to the first word of the paragraph, so
        # it is merged into that word instead of being added as its own span.
        # A separate span would gain a space from the span joiner.
        target["spans"] = list(target["spans"])
        if target["spans"]:
            target["spans"][0]["text"] = text + target["spans"][0]["text"]
        target["text"] = text + target["text"]
        # The size of the line stays that of the paragraph it belongs to. A
        # drop cap must not turn its paragraph into a heading.
        used.add(index)


def merge_notes(notes: list[str], vocabulary: set[str],
                keep: set[str] | None = None) -> list[str]:
    """Group note lines into notes, healing line-break hyphens."""
    merged: list[list[str]] = []
    last_num: int | None = None
    for line in notes:
        match = re.match(r"^(\d{1,3}|\*)\s", line)
        if match:
            marker = match.group(1)
            if marker == "*":
                new_note = True
                last_num = None
            else:
                num = int(marker)
                new_note = last_num is None or num > last_num
                if new_note:
                    last_num = num
        else:
            new_note = False
        if new_note or not merged:
            merged.append([line])
        else:
            append_text(merged[-1], line, vocabulary, keep)
    return [" ".join(part.strip() for part in group).strip() for group in merged]


def _format_split_title(template: str, groups: tuple[str, ...]) -> str:
    """Fill a split title template such as ``"Chapter {1}: {2}"``.

    The placeholders are one-based so they line up with the groups of the
    split pattern, not with ``str.format``'s zero-based indexing.
    """
    def repl(match: re.Match) -> str:
        index = int(match.group(1))
        if 1 <= index <= len(groups):
            return groups[index - 1]
        return match.group(0)

    return re.sub(r"\{(\d+)\}", repl, template)


def assemble_chapter(spec: dict, pages: list[list[dict]], profile: dict,
                      vocabulary: set[str]) -> list[dict]:
    """Fold the pages of one chapter into sections.

    Each section is ``{"title", "blocks", "notes"}``. A chapter without a
    ``split`` rule yields exactly one section.
    """
    body_size = spec.get("body") or 0.0
    heading_min = float(spec.get("heading_min") or profile.get("heading_min") or 0)
    note_max = profile.get("note_max_size")
    small_max = profile.get("small_max_size")
    keep = DEFAULT_KEEP_HYPHEN | {w.lower() for w in profile.get("keep_hyphen") or []}
    overrides = dict(profile.get("page_overrides") or {})
    for page, rules in (spec.get("overrides") or {}).items():
        overrides.setdefault(str(page), [])
        overrides[str(page)] = list(overrides[str(page)]) + list(rules)
    split = spec.get("split") or {}
    split_pattern = split.get("pattern")
    split_title = split.get("title")

    sections: list[dict] = []
    blocks: list[tuple[str, str]] = []
    notes: list[str] = []
    title = spec.get("title")
    para: list[str] = []
    quote_buf: list[str] = []
    ref_buf: str | None = None
    pending_head: list[str] = []
    prev_x0: float | None = None

    def flush_para() -> None:
        nonlocal para
        if para:
            blocks.append(("p", " ".join(para).strip()))
            para = []

    def flush_quote() -> None:
        nonlocal quote_buf
        if quote_buf:
            blocks.append(("quote", " ".join(quote_buf).strip()))
            quote_buf = []

    def flush_ref() -> None:
        nonlocal ref_buf
        if ref_buf:
            blocks.append(("ref", ref_buf.strip()))
            ref_buf = None

    def flush_head() -> None:
        nonlocal pending_head, blocks, notes, title
        if not pending_head:
            return
        joined = " ".join(pending_head).strip()
        pending_head = []
        match = re.match(split_pattern, joined, re.I) if split_pattern else None
        if match and split_title:
            flush_para()
            flush_quote()
            flush_ref()
            if blocks or notes:
                sections.append({"title": title, "blocks": blocks, "notes": notes})
                blocks = []
                notes = []
            title = _format_split_title(split_title, match.groups())
        else:
            blocks.append(("h2", joined))

    for page_number in spec.get("pages") or []:
        if page_number < 1 or page_number > len(pages):
            continue
        lines = list(pages[page_number - 1])
        if not lines:
            continue
        if not body_size:
            body_size = body_font_size(lines, lines[0].get("page_height", 0))
        if note_max is None:
            note_max = body_size - 1.9
        if small_max is None:
            small_max = body_size - 1.2
        margin = page_margin(lines, body_size)
        numbers = note_numbers(lines, note_max)
        attach_drop_caps(lines, body_size, margin)

        for line in lines:
            kind = override_kind(line, overrides) or classify_line(
                line, body_size, margin or 0.0, line.get("page_height", 10 ** 6),
                heading_min, note_max, small_max)
            text = line["text"].strip()
            if kind in (DROP, DROPCAP):
                continue
            if kind == TITLE:
                flush_head()
                flush_para()
                flush_quote()
                flush_ref()
                continue
            if kind == OWN:
                flush_head()
                flush_para()
                flush_quote()
                flush_ref()
                blocks.append(("p", text))
                prev_x0 = line["x0"]
                continue
            if kind == OWN_CONT:
                append_text(para, text, vocabulary, keep)
                prev_x0 = line["x0"]
                continue
            if kind == OWN_START:
                flush_head()
                flush_para()
                flush_quote()
                flush_ref()
                para = [text]
                prev_x0 = line["x0"]
                continue
            if kind == NOTE:
                # A footnote block at the page foot must not break the
                # paragraph that continues on the next page.
                flush_head()
                flush_quote()
                flush_ref()
                notes.append(text)
                continue
            if kind == QUOTE:
                flush_head()
                flush_para()
                flush_ref()
                if quote_buf:
                    prev = quote_buf[-1].rstrip()
                    if re.search(r"[.!?'\"”')\]]$", prev) and re.match(r"[A-Z]", text):
                        flush_quote()
                append_text(quote_buf, text, vocabulary, keep)
                continue
            if kind == LIST:
                flush_head()
                flush_para()
                flush_quote()
                indented = margin is not None and line["x0"] > margin + 5
                if indented or ref_buf is None:
                    flush_ref()
                    ref_buf = text
                else:
                    ref_buf = ref_buf + " " + text
                continue
            if kind == HEADING:
                flush_para()
                flush_quote()
                flush_ref()
                pending_head.append(text)
                continue
            # Body text.
            flush_head()
            flush_quote()
            flush_ref()
            spans = [dict(span) for span in line["spans"]]
            working = {"spans": spans, "text": line["text"]}
            strip_markers(working, body_size, numbers)
            text = working["text"].strip()
            if not text:
                continue
            indented = margin is not None and line["x0"] > margin + 5
            same_slot = prev_x0 is not None and abs(prev_x0 - line["x0"]) < 0.6
            new_para = (not para) or (indented and not same_slot)
            prev_x0 = line["x0"]
            if new_para:
                flush_para()
                para = [text]
            else:
                append_text(para, text, vocabulary, keep)

    flush_head()
    flush_para()
    flush_quote()
    flush_ref()
    if title is not None:
        sections.append({"title": title, "blocks": blocks, "notes": notes})
    return sections


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------


def polish_text(text: str, profile: dict) -> str:
    """Apply the profile's literal fixes and the generic typography repairs."""
    text = apply_replacements(text, profile.get("replacements") or [])
    text = fix_page_ranges(text)
    text = fix_spacing(text)
    return text


def render_section(section: dict, profile: dict, vocabulary: set[str]) -> str:
    """Render one section as chapter Markdown."""
    keep = DEFAULT_KEEP_HYPHEN | {w.lower() for w in profile.get("keep_hyphen") or []}
    out: list[str] = [f"# {section['title']}", ""]
    for kind, text in section["blocks"]:
        if kind == "h2":
            out.append("## %s" % polish_text(text, profile))
            out.append("")
        elif kind == "ref":
            out.append("- %s" % polish_text(text, profile))
        elif kind == "p":
            out.append(fix_small_cap_opener(polish_text(text, profile)))
            out.append("")
        elif kind == "quote":
            out.append("> %s" % polish_text(text, profile))
            out.append("")
    merged = merge_notes(section.get("notes") or [], vocabulary, keep)
    if merged:
        if out and out[-1] != "":
            out.append("")
        out.append("## %s" % profile.get("note_heading") or "Notes")
        out.append("")
        for note in merged:
            text = polish_text(note, profile)
            if text.startswith("* "):
                text = "\\* " + text[2:]
            out.append("- %s" % text)
            out.append("")
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip() + "\n"


def normalise_markdown(text: str) -> str:
    """Light cleanup of the final Markdown."""
    text = unicodedata.normalize("NFC", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip() + "\n"
