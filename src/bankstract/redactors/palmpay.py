"""
PalmPay statement redactor.

Phrase-based, NOT keyword-based. PalmPay narration vocabulary overlaps with
counterparty business names (e.g. `POS`, `TOP`, `CARD`), so a keyword allowlist
leaks PII fragments. This pass instead:

1. Label-anchors header fields (Name / Address) by bbox geometry.
2. Transaction rows come from the statement's drawn cell bands (shared with
   the parser in `parsers/_palmpay_bands`). The narration cell is read line
   by line: a known phrase is kept, an anchor keeps only its own words, and
   anything else is blanked. Every alnum token is shape-preserved.
3. Words outside a band (header, page chrome, a page with no bands) fall
   back to baseline rows:
     a. Static regex sweep for phone / account-number / email.
     b. If the row has a date+amount, slice the narration column (tokens
        between AM/PM and amount). If that text exactly matches a known
        transaction-type phrase, keep it. If it begins with an anchor
        ("Send to" / "Received from"), keep the anchor and blank everything
        after. Otherwise blank the whole narration column.
     c. If the row has no date+amount, treat it as continuation or page
        chrome: blank text tokens unless they're in HEADER_CHROME.
"""

from __future__ import annotations

import re
from typing import Any

from .._layout import classify, from_pymupdf_words, group_by_baseline
from .._pymupdf import page_rects
from .._pymupdf import rect as _rect
from ..parsers._palmpay_bands import CELLS_PER_BAND, DATE, NARRATION, Band, has_date, split_bands
from . import register
from ._shared import (
    EMAIL_RE,
    EMAIL_REPLACEMENT,
    PHONE_RE,
    PHONE_REPLACEMENT,
    redact_range,
    redact_rect,
    redact_word,
    shape_preserve,
)
from .base import Redactor

HEADER_LABELS: dict[str, str] = {
    "Name": "TEST USER",
    "Address": "Test Address",
}

ACCT_SPACED_RE = re.compile(r"\b\d{3}\s\d{3}\s\d{4}\b")

NARRATION_PHRASES: frozenset[str] = frozenset(
    s.lower()
    for s in {
        "CashBox Interest",
        "CashBox Auto Save",
        "Stamp Duty",
        "Card Payment-WEB",
        "Card Payment-POS",
        "Buy Data bundle",
        "Card Top up",
        "Card Top-up",
    }
)

ANCHOR_PHRASES: tuple[str, ...] = ("Send to", "Received from")
_ANCHOR_TOKENS: tuple[tuple[str, ...], ...] = tuple(
    tuple(a.lower().split()) for a in ANCHOR_PHRASES
)

HEADER_CHROME: frozenset[str] = frozenset(
    {
        "TOTAL",
        "MONEY",
        "IN",
        "OUT",
        "STATEMENT",
        "PERIOD",
        "PRINT",
        "TIME",
        "TRANSACTION",
        "DETAIL",
        "DATE",
        "ID",
        "PAGE",
        "OF",
        "NGN",
        "NAME",
        "PHONE",
        "NUMBER",
        "ACCOUNT",
        "ADDRESS",
        "PALMPAY",
        "PALM",
        "PAY",
        "REDACTED",
        "PARTY",
        "TEST",
        "USER",
    }
)

ROW_TOL = 4.0


def _narration_span(classes: list[str]) -> tuple[int, int] | None:
    """Return [start, end) row indices of the narration column for a tx row."""
    try:
        date_idx = classes.index("date")
    except ValueError:
        return None
    try:
        amt_idx = next(i for i, c in enumerate(classes) if c == "amount" and i > date_idx)
    except StopIteration:
        return None
    start = date_idx + 1
    while start < amt_idx and classes[start] in ("time", "ampm"):
        start += 1
    return (start, amt_idx)


_BAND_KEEP: frozenset[str] = frozenset({"date", "time", "ampm", "amount"})


def _redact_band(
    page: Any,
    band: Band,
    pending_text: list[tuple[Any, str]],
    audit: list[str],
) -> None:
    """Redact one transaction row read from its cell band.

    The narration cell holds every narration line in reading order, so the
    phrase and anchor checks see the narration as printed. Nothing outside
    the narration cell should carry text, so every other word except the
    date, the amount and the shaped references is blanked, and the phone /
    email / account sweeps have nothing left to find here."""
    covered: set[int] = set()
    # Shape-preserving redaction of every alnum token, as on baseline rows.
    for w in band.words:
        if classify(w.text) == "alnum":
            redact_word(page, w, shape_preserve(w.text), pending_text)
            covered.add(id(w))
            audit.append(f"txid: {w.text!r} -> {shape_preserve(w.text)!r}")

    narration = band.column(NARRATION)
    normalized = " ".join(w.text for w in narration).lower()
    tokens = tuple(w.text.lower() for w in narration)
    anchor = next((a for a in _ANCHOR_TOKENS if tokens[: len(a)] == a), None)
    if normalized in NARRATION_PHRASES:
        kept = narration
    else:
        kept = narration[: len(anchor)] if anchor else []
    covered.update(id(w) for w in kept)

    # Blank by default. Outside the kept narration, a band holds only the
    # date, the amount and the shaped reference, so any other word is text
    # the statement shouldn't have there.
    for w in band.words:
        if id(w) in covered or classify(w.text) in _BAND_KEEP:
            continue
        redact_word(page, w, "", pending_text)
        audit.append(f"band-text: {w.text!r}")


class PalmPayRedactor(Redactor):
    bank = "palmpay"

    def redact_header(
        self,
        page: Any,
        pending_text: list[tuple[Any, str]],
        audit: list[str],
    ) -> None:
        page_rect = page.rect
        for label, replacement in HEADER_LABELS.items():
            for hit in page.search_for(label):
                target = _rect(hit.x1 + 2, hit.y0, page_rect.x1 - 20, hit.y1 + 2)
                redact_rect(page, target, replacement, pending_text)
                audit.append(f"header[{label}] -> {replacement!r}")
                if label == "Address":
                    wrap = _rect(hit.x0, hit.y1, page_rect.x1 - 20, hit.y1 + 14)
                    redact_rect(page, wrap, "", pending_text)
                    audit.append("header[Address-wrap] -> (blank)")

    def redact_body(
        self,
        page: Any,
        pending_text: list[tuple[Any, str]],
        audit: list[str],
    ) -> None:
        bands, outside = split_bands(from_pymupdf_words(page.get_text("words")), page_rects(page))
        for band in bands:
            if len(band.cells) == CELLS_PER_BAND and has_date(band.column(DATE)):
                _redact_band(page, band, pending_text, audit)
            else:
                outside.extend(band.words)
        # Header, page chrome and any page without cell bands.
        rows = group_by_baseline(outside, ROW_TOL)

        for row in rows:
            line_text = " ".join(w.text for w in row)
            covered: set[int] = set()

            for regex, replacement, label in (
                (PHONE_RE, PHONE_REPLACEMENT, "phone"),
                (ACCT_SPACED_RE, "000 000 0000", "acct-spaced"),
                (EMAIL_RE, EMAIL_REPLACEMENT, "email"),
            ):
                for m in regex.finditer(line_text):
                    redact_range(page, row, m.start(), m.end(), replacement, covered, pending_text)
                    audit.append(f"{label}: {m.group(0)!r} -> {replacement!r}")

            classes = [classify(w.text) for w in row]

            # Shape-preserving redaction of every alnum token (transaction IDs
            # and the long internal references on stamp-duty rows). Opaque
            # tokens combined with date+amount could correlate back to a real
            # transaction via the bank's support channel.
            for idx, w in enumerate(row):
                if idx in covered or classes[idx] != "alnum":
                    continue
                redact_word(page, w, shape_preserve(w.text), pending_text)
                covered.add(idx)
                audit.append(f"txid: {w.text!r} -> {shape_preserve(w.text)!r}")

            span = _narration_span(classes)

            if span is not None:
                start, end = span
                # Blank by default: text outside the narration span (after
                # the amount, in the margin) has no business on a tx row.
                for idx, w in enumerate(row):
                    if start <= idx < end or idx in covered or classes[idx] != "text":
                        continue
                    redact_word(page, w, "", pending_text)
                    covered.add(idx)
                    audit.append(f"row-text: {w.text!r}")
                narration_text = " ".join(w.text for w in row[start:end]).strip()
                normalized = re.sub(r"\s+", " ", narration_text).lower()

                if normalized in NARRATION_PHRASES:
                    continue

                # Match whole words. A prefix test let "Send TOxxx" pass as
                # "Send to" when a second narration line's name sorted in
                # after "Send", and kept the name.
                tokens = tuple(w.text.lower() for w in row[start:end])
                anchor = next((a for a in _ANCHOR_TOKENS if tokens[: len(a)] == a), None)
                if anchor:
                    skip = start + len(anchor)
                    for idx in range(skip, end):
                        if idx in covered:
                            continue
                        redact_word(page, row[idx], "", pending_text)
                        covered.add(idx)
                        audit.append(f"anchor-tail: {row[idx].text!r}")
                else:
                    for idx in range(start, end):
                        if idx in covered:
                            continue
                        redact_word(page, row[idx], "", pending_text)
                        covered.add(idx)
                        audit.append(f"unknown-narration: {row[idx].text!r}")
                continue

            # No date+amount → continuation row or page chrome.
            for idx, w in enumerate(row):
                if idx in covered or classes[idx] != "text" or len(w.text) <= 1:
                    continue
                stripped = re.sub(r"[-_.,;:'/&()\[\]{}\"]+", "", w.text).upper()
                if stripped in HEADER_CHROME:
                    continue
                redact_word(page, w, "", pending_text)
                covered.add(idx)
                audit.append(f"continuation: {w.text!r}")


register(PalmPayRedactor())
