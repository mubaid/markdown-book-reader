#!/usr/bin/env python3
"""Convert a PDF into library/<id>/: book.json, chapter Markdown, cover.

The text of a typeset book is not a stream of paragraphs. It is a page
layout: running heads, folios, drop caps, footnotes at the foot of the
page, indented quotations, hanging-indent reference lists and words broken
across lines. This converter reads those signals instead of guessing from
capitalisation.

The layout rules are generic and live in ``lib/pdf_layout.py``. Facts that
cannot be read from the page - which pages belong to which chapter, which
lines are bylines, how the small capitals are spelled - come from an
optional profile:

* ``tools/pdf_font_maps.json`` - character repairs for fonts whose encoding
  is broken. The table belongs to the font, not to the book.
* ``tools/pdf_profiles/<slug>.json`` - the facts of one book.

A PDF without a profile still converts; it simply gets fewer chapters and
no repair for broken fonts.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import datetime, timezone
from importlib.metadata import version as package_version

import pymupdf

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib import pdf_layout  # noqa: E402
from lib.common import chapter_id, clean_text, slugify, write_book  # noqa: E402


def tidy_title(text: str) -> str:
    text = re.sub(r"\s+\.{2,}\s*\d+\s*$", "", text)
    text = re.sub(r"\s+", " ", text).strip(" .·-–—")
    return text or "Untitled"


def render_cover(doc: pymupdf.Document, out_dir: str) -> str | None:
    if doc.page_count == 0:
        return None
    page = doc[0]
    if len(page.get_text().strip()) < 20 and not page.get_images() and doc.page_count > 1:
        page = doc[1]
    zoom = max(1.0, min(2.5, 700 / max(page.rect.width, 1)))
    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom))
    filename = "cover.jpg"
    pixmap.save(os.path.join(out_dir, filename), jpg_quality=80)
    return filename


def read_pages(doc: pymupdf.Document, profile: dict) -> tuple[list[list[dict]], list[float]]:
    """Extract the lines of every page and repair the character encoding."""
    pages: list[list[dict]] = []
    heights: list[float] = []
    for page in doc:
        heights.append(page.rect.height)
        lines = pdf_layout.extract_lines(page)
        pages.append(pdf_layout.order_lines(lines, page.rect.width))

    font_maps = dict(pdf_layout.load_font_maps(pdf_layout.shared_font_map_path()))
    font_maps.update(profile.get("font_maps") or {})
    flat = [line for page in pages for line in page]
    pdf_layout.apply_font_maps(flat, font_maps)

    fonts = set(profile.get("small_caps_fonts") or [])
    fonts |= pdf_layout.detect_small_cap_fonts(flat)
    pdf_layout.apply_small_caps(flat, fonts, profile.get("small_cap_words") or {})

    running = pdf_layout.find_running_lines(pages, heights)
    kept: list[list[dict]] = []
    for lines in pages:
        kept.append([line for index, line in enumerate(lines)
                     if (line["page"], index) not in running])
    return kept, heights


def convert(source: str, out_dir: str, book_identifier: str, source_label: str,
            no_cover: bool) -> dict:
    doc = pymupdf.open(source)
    if doc.page_count == 0:
        raise RuntimeError("PDF has no pages")
    os.makedirs(out_dir, exist_ok=True)

    profile = pdf_layout.load_profile(
        pdf_layout.discover_profile(source, book_identifier))
    pages, _ = read_pages(doc, profile)
    vocabulary = pdf_layout.build_vocabulary([line for page in pages for line in page])

    planned = pdf_layout.plan_chapters(doc, pages, profile)

    used_pages = {page for spec in planned for page in spec.get("pages") or []}
    unresolved: set[str] = set()
    for page_number in used_pages:
        for line in pages[page_number - 1] if page_number <= len(pages) else []:
            unresolved |= line.get("unresolved") or set()
    if unresolved:
        print("warning: unresolved characters: " + " ".join(sorted(unresolved)),
              file=sys.stderr)

    used_ids: set[str] = set()
    chapters: list[dict] = []
    for spec in planned:
        sections = pdf_layout.assemble_chapter(spec, pages, profile, vocabulary)
        for section in sections:
            title = section["title"] or "Untitled"
            markdown = pdf_layout.normalise_markdown(
                pdf_layout.render_section(section, profile, vocabulary))
            chap_id = chapter_id(len(chapters), title, used_ids)
            filename = chap_id + ".md"
            with open(os.path.join(out_dir, filename), "w", encoding="utf-8") as handle:
                handle.write(clean_text(markdown))
            chapters.append({
                "id": chap_id,
                "title": title,
                "file": filename,
                "page": spec["pages"][0] if spec.get("pages") else 1,
            })

    cover = None if no_cover else render_cover(doc, out_dir)

    metadata = doc.metadata or {}
    year_match = re.search(r"\b(\d{4})\b", str(metadata.get("creationDate") or ""))
    author = (metadata.get("author") or "").strip()
    title = profile.get("title") or tidy_title(
        metadata.get("title") or slugify(os.path.basename(source)))
    authors = profile.get("authors") or ([author] if author else [])
    year = profile.get("year") or (int(year_match.group(1)) if year_match else None)
    language = profile.get("language") or "und"

    payload = {
        "id": book_identifier,
        "title": title,
        "authors": list(authors),
        "year": year,
        "language": language,
        "source": {"file": source_label, "type": "pdf"},
        "cover": cover,
        "chapters": chapters,
        "convertedAt": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "converter": f"pymupdf-{package_version('pymupdf')}",
    }
    write_book(out_dir, payload)
    doc.close()
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description="Convert a PDF into Markdown chapters.")
    parser.add_argument("source", help="path to the .pdf file")
    parser.add_argument("--out", required=True, help="output directory, e.g. library/my-book")
    parser.add_argument("--id", required=True, help="book identifier used by the server")
    parser.add_argument("--source-file", default="", help="label stored in book.json source.file")
    parser.add_argument("--force", action="store_true", help="accepted for CLI symmetry")
    parser.add_argument("--no-images", action="store_true", help="accepted; PDF images are not extracted")
    parser.add_argument("--no-cover", action="store_true", help="skip cover rendering")
    args = parser.parse_args()

    source_label = args.source_file or os.path.basename(args.source)
    try:
        book = convert(args.source, args.out, args.id, source_label, args.no_cover)
    except Exception as error:  # noqa: BLE001 - CLI boundary
        print(f"error: {args.source}: {error}", file=sys.stderr)
        return 1

    print(f"converted {book['title']!r}: {len(book['chapters'])} chapters -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
