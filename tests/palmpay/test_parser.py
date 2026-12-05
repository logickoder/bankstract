from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest

from bankstract import reconcile_result
from bankstract._layout import Box, Word, classify
from bankstract.parsers import get
from bankstract.parsers.palmpay import (
    _walk_pages,
)
from bankstract.schema import LayoutDriftError, ParseResult

from .._fixtures import RECONCILIATION, parsed

FIXTURE_DIR = Path(__file__).parent / "fixtures"
SAMPLE = FIXTURE_DIR / "sample.pdf"
LOCAL = FIXTURE_DIR / "_local" / "statement.pdf"

_FIXTURES = [
    pytest.param(SAMPLE, id="sample"),
    pytest.param(
        LOCAL,
        id="local",
        marks=pytest.mark.skipif(
            not LOCAL.exists(), reason="raw fixture absent (CI / fresh clone)"
        ),
    ),
]


def test_parser_registered() -> None:
    parser = get("palmpay")
    assert parser.bank == "palmpay"


def test_classify_buckets() -> None:
    assert classify("06/13/2026") == "date"
    assert classify("06:38:19") == "time"
    assert classify("AM") == "ampm"
    assert classify("+3.79") == "amount"
    assert classify("-1,250.50") == "amount"
    assert classify("u835z3qh9b90y") == "alnum"
    assert classify("at_35pc6b9301") == "alnum"
    assert classify("CashBox") == "text"


@pytest.mark.skipif(not SAMPLE.exists(), reason="no palmpay sample fixture")
def test_parses_redacted_fixture() -> None:
    result: ParseResult = parsed("palmpay", SAMPLE)
    assert result.format_version == "palmpay-2026-01"
    assert len(result.transactions) > 0
    assert result.total_credit is not None
    assert result.total_debit is not None
    for tx in result.transactions:
        assert tx.debit > 0 or tx.credit > 0

    # Load-bearing invariant (AGENTS.md directive 2): parsed sums must equal
    # the totals printed in the statement header.
    assert reconcile_result(result).reconciliation == RECONCILIATION["palmpay"]


@pytest.mark.parametrize("fixture", _FIXTURES)
def test_metadata_extracted(fixture: Path) -> None:
    result = parsed("palmpay", fixture)
    md = result.metadata
    assert md is not None
    assert md.bank == "palmpay"
    assert md.account_holder is not None
    assert md.account_number_masked is not None and md.account_number_masked.startswith("X")
    assert md.statement_period_start is not None
    assert md.statement_period_end is not None
    assert md.statement_period_start <= md.statement_period_end
    # PalmPay statements omit a running-balance column → no opening/closing.
    assert md.opening_balance is None
    assert md.closing_balance is None
    if fixture == SAMPLE:
        assert md.account_holder == "TEST USER"
        assert md.account_number_masked == "XXXXXX0000"
        assert md.statement_period_start == datetime(2026, 6, 5)
        assert md.statement_period_end == datetime(2026, 6, 13)


def _at(top: float, x0: float, text: str) -> Word:
    return Word(text=text, x0=x0, top=top, x1=x0 + 30, bottom=top + 8)


# Cell edges copied from a real statement: margin, date, narration, money in,
# money out, reference, margin.
_EDGES = (0.0, 24.0, 137.0, 250.0, 369.0, 474.0, 571.0, 595.0)


def _band(top: float, bottom: float) -> list[Box]:
    return [(x0, top, x1, bottom) for x0, x1 in zip(_EDGES, _EDGES[1:], strict=False)]


def _row(top: float, amount: str, ref: str, *narration: str) -> list[Word]:
    amount_x0 = 252.0 if amount.startswith("+") else 371.0
    lines = [_at(top + 4 + 8 * i, 139.0, line) for i, line in enumerate(narration)]
    mid = top + 4 + 4 * (len(narration) - 1)
    return [
        _at(mid - 0.34, 26.0, "09/12/2026"),
        _at(mid - 0.34, 68.3, "10:37:13"),
        _at(mid - 0.34, 101.6, "AM"),
        *lines,
        _at(mid, amount_x0, amount),
        _at(mid, 476.0, ref),
    ]


def test_five_line_narration_keeps_row_and_order() -> None:
    # Tops copied from a real statement: the date sits 3.66 pt below line 2
    # and the amount 4 pt above line 3. Baseline grouping split this row.
    words = [
        *_row(461.0, "-4000.00", "033bbbbbbb06", "Send to FOO"),
        *_row(486.0, "-400.00", "033aaaaaaa0a", "Send to", "ACME GYM", "LIMITED - BAR", "QUUX"),
        *_row(522.0, "+35.20", "at_35pc6b9301", "CashBox Interest"),
    ]
    boxes = [*_band(461.0, 486.0), *_band(486.0, 522.0), *_band(522.0, 547.0)]
    txs = _walk_pages([(words, boxes)])
    assert [t.reference for t in txs] == ["033bbbbbbb06", "033aaaaaaa0a", "at_35pc6b9301"]
    assert [t.narration for t in txs] == [
        "Send to FOO",
        "Send to ACME GYM LIMITED - BAR QUUX",
        "CashBox Interest",
    ]
    assert txs[1].debit == Decimal("400.00")
    assert txs[1].date == datetime(2026, 9, 12, 10, 37, 13)
    assert txs[2].credit == Decimal("35.20")


def test_narration_amount_and_date_tokens_stay_narration() -> None:
    words = _row(100.0, "-500.00", "033dddddddd1", "Airtime 500.00", "due 09/30/2026")
    txs = _walk_pages([(words, _band(100.0, 128.0))])
    assert [t.narration for t in txs] == ["Airtime 500.00 due 09/30/2026"]
    assert txs[0].debit == Decimal("500.00")


def test_header_band_without_date_is_skipped() -> None:
    words = [_at(70.0, 26.0, "Transaction"), _at(70.0, 139.0, "Description")]
    assert _walk_pages([(words, _band(60.0, 85.0))]) == []


def test_date_outside_any_band_raises() -> None:
    words = _row(100.0, "-500.00", "033dddddddd1", "FOO")
    with pytest.raises(LayoutDriftError, match="outside any row band"):
        _walk_pages([(words, [])])


def test_band_with_two_amounts_raises() -> None:
    words = [*_row(100.0, "-500.00", "033dddddddd1", "FOO"), _at(104.0, 252.0, "+1.00")]
    with pytest.raises(LayoutDriftError, match="2 amounts"):
        _walk_pages([(words, _band(100.0, 125.0))])


def test_band_with_missing_cells_raises() -> None:
    words = _row(100.0, "-500.00", "033dddddddd1", "FOO")
    with pytest.raises(LayoutDriftError, match="cells"):
        _walk_pages([(words, _band(100.0, 125.0)[:4])])


def test_word_nudged_on_its_line_keeps_x_order() -> None:
    # "FOO" sits 0.05 pt above "to". Sorting by top alone would read "Send FOO to".
    words = [w for w in _row(100.0, "-500.00", "033dddddddd1", "X") if w.text != "X"]
    words += [_at(104.0, 139.0, "Send"), _at(104.05, 160.0, "to"), _at(104.0, 170.0, "FOO")]
    txs = _walk_pages([(words, _band(100.0, 125.0))])
    assert [t.narration for t in txs] == ["Send to FOO"]


def test_overlapping_bands_raise() -> None:
    # A crafted page nests one band inside another. Bisect would put the
    # words in the inner band, so the page must not be read by bands at all.
    words = _row(100.0, "-500.00", "033dddddddd1", "FOO")
    boxes = [*_band(90.0, 140.0), *_band(100.0, 125.0)]
    with pytest.raises(LayoutDriftError, match="outside any row band"):
        _walk_pages([(words, boxes)])
