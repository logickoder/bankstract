"""
PalmPay statement parser.

Reads each transaction from its band of filled table cells. Baseline
grouping reads only the page-1 header totals. PalmPay statements do NOT carry a
running-balance column; the parser instead reads the header's
`Total Money In` / `Total Money Out` values into ParseResult.total_credit /
total_debit so reconciliation falls back to a sum-based check
(`bankstract.reconcile.verify_totals`).
"""

from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal

from .._layout import (
    NAIRA_TOK,
    Box,
    Word,
    classify,
    group_by_baseline,
)
from .._source import Source
from ..schema import LayoutDriftError, ParseResult, StatementMetadata, Transaction
from . import register
from ._common import (
    emit,
    extract_words_and_boxes_per_page,
    first_page_text,
    marker_fraction,
    raise_empty_pdf,
    raise_no_transactions,
)
from ._money import mask_account_number, parse_amount
from ._palmpay_bands import (
    CELLS_PER_BAND,
    DATE,
    MONEY_IN,
    MONEY_OUT,
    NARRATION,
    REFERENCE,
    Band,
    has_date,
    is_column_date,
    split_bands,
)
from .base import Parser

# Structural markers, not brand strings — the brand name doesn't always
# survive fixture redaction, and substring "PalmPay" was previously a
# false-positive surface. Both `Total Money In/Out` lines are unique to the
# PalmPay statement layout we've observed.
HEADER_MARKERS: tuple[str, ...] = (
    "Total Money In",
    "Total Money Out",
    "Money In (NGN)",
    "Money Out (NGN)",
)

FORMAT_VERSION = "palmpay-2026-01"

ROW_TOL = 4.0


def _extract_totals(
    words_per_page: list[list[Word]],
) -> tuple[Decimal | None, Decimal | None]:
    if not words_per_page:
        return (None, None)
    rows = group_by_baseline(words_per_page[0], ROW_TOL)

    total_in: Decimal | None = None
    total_out: Decimal | None = None
    for row in rows:
        joined = " ".join(w.text for w in row)
        amt = next((w.text for w in row if NAIRA_TOK.fullmatch(w.text)), None)
        if amt is None:
            continue
        if "Total Money In" in joined:
            total_in = parse_amount(amt)
        elif "Total Money Out" in joined:
            total_out = parse_amount(amt)
    return (total_in, total_out)


def _build_transaction(
    datetime_str: str,
    narration_tokens: list[str],
    amount_token: str,
    txid: str | None,
) -> Transaction:
    # PalmPay row carries full timestamp ("MM/DD/YYYY HH:MM:SS AM/PM").
    # Falls back to date-only when the row lacks time tokens.
    try:
        parsed_dt = datetime.strptime(datetime_str, "%m/%d/%Y %I:%M:%S %p")
        has_time = True
    except ValueError:
        parsed_dt = datetime.strptime(datetime_str.split()[0], "%m/%d/%Y")
        has_time = False
    amount = parse_amount(amount_token)
    debit = -amount if amount < 0 else Decimal("0")
    credit = amount if amount > 0 else Decimal("0")
    narration = " ".join(narration_tokens).strip()
    return Transaction(
        date=parsed_dt,
        narration=narration,
        debit=debit,
        credit=credit,
        balance=None,
        reference=txid,
        has_time=has_time,
    )


def _drift(page: int, what: str) -> LayoutDriftError:
    return LayoutDriftError(
        f"Row on page {page} {what}. "
        "The statement layout differs from the one the parser knows. "
        "Report the statement layout so the parser can learn it.",
        format_version=FORMAT_VERSION,
    )


def _band_transaction(page: int, band: Band) -> Transaction | None:
    if len(band.cells) != CELLS_PER_BAND:
        if has_date(band.words):
            raise _drift(page, f"has {len(band.cells)} cells, not {CELLS_PER_BAND}")
        return None
    date_words = band.column(DATE)
    if not has_date(date_words):
        # The table header band: column titles, no date.
        return None
    amounts = [
        w.text
        for col in (MONEY_IN, MONEY_OUT)
        for w in band.column(col)
        if classify(w.text) == "amount"
    ]
    if len(amounts) != 1:
        raise _drift(page, f"has {len(amounts)} amounts, not 1")
    datetime_str = " ".join(w.text for w in date_words)
    narration = [w.text for w in band.column(NARRATION)]
    txid = next((w.text for w in band.column(REFERENCE) if classify(w.text) == "alnum"), None)
    return _build_transaction(datetime_str, narration, amounts[0], txid)


def _walk_pages(pages: list[tuple[list[Word], list[Box]]]) -> list[Transaction]:
    transactions: list[Transaction] = []
    total_pages = len(pages)
    for i, (words, boxes) in enumerate(pages, 1):
        bands, outside = split_bands(words, boxes)
        stray_dates = sum(1 for w in outside if is_column_date(w))
        if stray_dates:
            raise _drift(i, f"has {stray_dates} dates outside any row band")
        for band in bands:
            tx = _band_transaction(i, band)
            if tx is not None:
                transactions.append(tx)
        emit("walk_page", i, total_pages)
    return transactions


_NAME_RE = re.compile(r"^Name\s*(.+?)\s*$", re.MULTILINE)
_ACCT_RE = re.compile(r"Account Number\s+([\d\s]+?)(?:\s*$|\s{2,})", re.MULTILINE)
_PERIOD_RE = re.compile(r"Statement Period\s+(\d{2}/\d{2}/\d{4})\s*[-–]\s*(\d{2}/\d{2}/\d{4})")


def _parse_period_date(token: str) -> datetime | None:
    try:
        return datetime.strptime(token, "%m/%d/%Y")
    except ValueError:
        return None


def _extract_metadata(text: str) -> StatementMetadata:
    name_match = _NAME_RE.search(text)
    acct_match = _ACCT_RE.search(text)
    period_match = _PERIOD_RE.search(text)
    return StatementMetadata(
        bank="palmpay",
        account_holder=name_match.group(1).strip() if name_match else None,
        account_number_masked=mask_account_number(acct_match.group(1)) if acct_match else None,
        statement_period_start=_parse_period_date(period_match.group(1)) if period_match else None,
        statement_period_end=_parse_period_date(period_match.group(2)) if period_match else None,
        opening_balance=None,
        closing_balance=None,
    )


class PalmPayParser(Parser):
    bank = "palmpay"

    def detect(self, source: Source) -> bool:
        text = first_page_text(source)
        return all(marker in text for marker in HEADER_MARKERS)

    def detect_confidence(self, source: Source) -> float:
        return marker_fraction(first_page_text(source), HEADER_MARKERS)

    def parse(self, source: Source) -> ParseResult:
        pages = extract_words_and_boxes_per_page(source)
        words_per_page = [words for words, _ in pages]
        if not words_per_page:
            raise_empty_pdf(FORMAT_VERSION)

        total_in, total_out = _extract_totals(words_per_page)
        # PalmPay has no per-row balance column, so reconciliation depends
        # entirely on these header totals. If we can't read them, fail loud
        # rather than silently downgrade to a no-op check.
        if total_in is None or total_out is None:
            raise LayoutDriftError(
                "header totals (Total Money In/Out) not found — layout drift",
                format_version=FORMAT_VERSION,
            )

        transactions = _walk_pages(pages)
        if not transactions:
            raise_no_transactions(
                format_version=FORMAT_VERSION,
                text=first_page_text(source),
                markers=HEADER_MARKERS,
            )

        return ParseResult(
            transactions=transactions,
            total_credit=total_in,
            total_debit=total_out,
            format_version=FORMAT_VERSION,
            metadata=_extract_metadata(first_page_text(source)),
        )


register(PalmPayParser())
