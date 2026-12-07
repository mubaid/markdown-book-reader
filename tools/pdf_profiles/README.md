# PDF profiles

A PDF profile holds the facts about **one book** that cannot be read from the
page layout: which pages belong to which chapter, which lines are bylines or
title pages, how the publisher spells a small-capital abbreviation, and the
typos the publisher left in.

Because those entries quote the book (chapter titles, the publisher's own
spelling of words, the text of a correction), a profile is personal data, not
project data. Profiles in this folder are therefore ignored by git
(`.gitignore`: `tools/pdf_profiles/*.json`) and stay on the machine that owns
the book.

Two places a profile can live:

| Location | Use it for |
| --- | --- |
| `<name>.profile.json` next to the PDF | the normal case; it travels with the source book in `books/<book>/source/` |
| `tools/pdf_profiles/<slug>.json` | a profile you want to keep beside the other tooling; the slug is the PDF file name without its extension |

`tools/lib/pdf_layout.py` looks for the sibling file first, then for
`tools/pdf_profiles/<book id>.json`, then for `tools/pdf_profiles/<slug>.json`.

Draft one from the PDF, next to the PDF it describes:

```bash
.venv/bin/python tools/pdf_profile.py books/My-Novel.pdf > "books/My-Novel.profile.json"
```

The shared, book-independent part of the pipeline lives elsewhere:
`tools/pdf_font_maps.json` repairs characters per font (a property of the
font, not of the book), and `tools/lib/pdf_layout.py` holds the layout rules.
