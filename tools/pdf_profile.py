#!/usr/bin/env python3
"""Draft a PDF profile so a new book needs a JSON file, not a custom script.

The profile holds the facts that cannot be read from the page: which pages
belong to which chapter, the type sizes that separate body text from
footnotes, the per-page overrides, and how the small capitals are spelled.
This script looks at a PDF and prints a first draft of that profile.

    .venv/bin/python tools/pdf_profile.py books/My-Novel.pdf > draft.json

The draft is a starting point, not an answer. Open it, correct the chapter
titles and page ranges, and save it as ``tools/pdf_profiles/<slug>.json`` (the
slug is the file name without extension) or next to the PDF as
``<name>.profile.json``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter

import pymupdf

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib import pdf_layout  # noqa: E402


def read_lines(doc: pymupdf.Document) -> list[list[dict]]:
    pages: list[list[dict]] = []
    for page in doc:
        lines = pdf_layout.extract_lines(page)
        pages.append(pdf_layout.order_lines(lines, page.rect.width))
    flat = [line for page in pages for line in page]
    font_maps = pdf_layout.load_font_maps(pdf_layout.shared_font_map_path())
    if font_maps:
        pdf_layout.apply_font_maps(flat, font_maps)
    return pages


def draft_chapters(pages: list[list[dict]]) -> list[dict]:
    """Group the pages by the places where the type size jumps up."""
    chapters: list[dict] = []
    current: dict | None = None
    for index, lines in enumerate(pages):
        if not lines:
            continue
        body = pdf_layout.body_font_size(lines, lines[0].get("page_height", 0.0))
        margin = pdf_layout.page_margin(lines, body)
        heads = []
        for line in lines:
            kind = pdf_layout.classify_line(
                line, body, margin or 0.0, line.get("page_height", 10 ** 6))
            if kind == pdf_layout.HEADING:
                heads.append(line["text"].strip())
        page_number = lines[0]["page"]
        if heads and current is not None:
            current["end_page"] = page_number - 1
            chapters.append(current)
            current = None
        if heads:
            current = {
                "title": heads[0],
                "start_page": page_number,
                "end_page": len(pages),
                "body": round(body, 2),
                "heading_min": round(max(line["size"] for line in lines
                                         if line["text"].strip()), 2),
                "overrides": {},
            }
        elif current is not None:
            current["end_page"] = page_number
    if current is not None:
        chapters.append(current)
    return chapters


def draft_small_caps(pages: list[list[dict]]) -> list[str]:
    flat = [line for page in pages for line in page]
    return sorted(pdf_layout.detect_small_cap_fonts(flat))


def draft_small_cap_words(pages: list[list[dict]], fonts: list[str]) -> dict[str, str]:
    """Small-capital runs and how they are spelled in the text layer."""
    words: dict[str, str] = {}
    for page in pages:
        for line in page:
            for span in line["spans"]:
                if not any(name.lower() in span["font"].lower() for name in fonts):
                    continue
                text = span["text"].strip()
                if not text or not any(char.isalpha() for char in text):
                    continue
                if pdf_layout.LETTER_SPACED.match(text):
                    # "r e f e r e n c e s" is one word, set in spaced capitals.
                    words.setdefault(text, "".join(text.split()).capitalize())
                else:
                    words.setdefault(text, text.upper())
    return words


def draft_replacements(pages: list[list[dict]]) -> list[dict]:
    """Characters that a font map does not cover."""
    flat = [line for page in pages for line in page]
    suspicious: Counter[str] = Counter()
    for line in flat:
        for char in line["text"]:
            if pdf_layout.is_mojibake_char(char):
                suspicious[char] += 1
    return [{"from": char, "to": "", "note": f"{count} occurrences"}
            for char, count in suspicious.most_common()]


def main() -> int:
    parser = argparse.ArgumentParser(description="Draft a PDF profile.")
    parser.add_argument("source", help="path to the .pdf file")
    parser.add_argument("--title", default=None, help="book title")
    args = parser.parse_args()

    if not os.path.isfile(args.source):
        print(f"error: no such file: {args.source}", file=sys.stderr)
        return 1

    doc = pymupdf.open(args.source)
    pages = read_lines(doc)
    metadata = doc.metadata or {}
    fonts = draft_small_caps(pages)

    draft = {
        "_comment": "Draft profile. Check the chapter titles and page ranges, "
                    "then save as tools/pdf_profiles/<slug>.json.",
        "title": args.title or metadata.get("title") or "",
        "authors": [metadata["author"]] if metadata.get("author") else [],
        "year": None,
        "language": None,
        "small_caps_fonts": fonts,
        "small_cap_words": draft_small_cap_words(pages, fonts),
        "replacements": draft_replacements(pages),
        "keep_hyphen": [],
        "chapters": draft_chapters(pages),
    }

    print(json.dumps(draft, ensure_ascii=False, indent=2))
    doc.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
