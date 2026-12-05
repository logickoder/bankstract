"""PalmPay table rows, read from the cells the statement draws.

Shared by the palmpay parser and redactor.

PalmPay draws each table row as a band of seven filled cells: margin, date,
narration, money in, money out, reference, margin. A band is as tall as its
narration, so it bounds a row exactly. Baseline grouping can't: a narration
that wraps to five lines puts the date and amount 4 pt from the lines around
them, one tolerance away, and two-line narrations interleave once a row is
ordered by x.
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass

from .._layout import Box, Word, classify

CELLS_PER_BAND = 7
DATE, NARRATION, MONEY_IN, MONEY_OUT, REFERENCE = 1, 2, 3, 4, 5

# Dates print at x0 26, in the cell from 24 to 137. A band is keyed on that
# cell. The page-1 header also prints dates, at x0 477 and beyond.
_DATE_CELL_MAX_X0 = 26.0
DATE_COL_MAX_X0 = 120.0
# Narration prints at x0 139. The date cell ends before it, which leaves out
# full-width boxes.
_NARRATION_X0 = 139.0

# Narration lines sit 8 pt apart. A gap wider than this starts a new line,
# so a word nudged 0.1 pt by a symbol stays in its line's x order.
_LINE_GAP = 2.0

Cell = tuple[float, float]


@dataclass(frozen=True)
class Band:
    cells: list[Cell]
    words: list[Word]

    def column(self, index: int) -> list[Word]:
        """Words in cell `index`, line by line, each line left to right."""
        x0, x1 = self.cells[index]
        lines: list[list[Word]] = []
        for w in sorted((w for w in self.words if x0 <= w.x0 < x1), key=lambda w: w.top):
            if lines and w.top - lines[-1][-1].top <= _LINE_GAP:
                lines[-1].append(w)
            else:
                lines.append([w])
        return [w for line in lines for w in sorted(line, key=lambda w: w.x0)]


def has_date(words: list[Word]) -> bool:
    return any(classify(w.text) == "date" for w in words)


def is_column_date(w: Word) -> bool:
    return w.x0 < DATE_COL_MAX_X0 and classify(w.text) == "date"


def _row_bands(boxes: list[Box]) -> list[tuple[tuple[float, float], list[Cell]]]:
    cells: dict[tuple[float, float], set[Cell]] = {}
    for x0, top, x1, bottom in boxes:
        # Rounded so a re-save's sub-0.01 pt drift keeps a row's cells together.
        cells.setdefault((round(top, 2), round(bottom, 2)), set()).add((x0, x1))
    return [
        (band, sorted(row))
        for band, row in sorted(cells.items())
        if any(x0 < _DATE_CELL_MAX_X0 and DATE_COL_MAX_X0 < x1 < _NARRATION_X0 for x0, x1 in row)
    ]


def split_bands(words: list[Word], boxes: list[Box]) -> tuple[list[Band], list[Word]]:
    """Bands with their words, top to bottom, and the words outside any band.

    Real statements never overlap two bands. A page that does is not trusted
    for bands at all: every word comes back outside, so the parser raises on
    the stray dates and the redactor blanks by baseline rows."""
    bands = _row_bands(boxes)
    if any(nxt[0][0] < prev[0][1] for prev, nxt in zip(bands, bands[1:], strict=False)):
        return [], list(words)
    tops = [top for (top, _), _ in bands]
    inside: list[list[Word]] = [[] for _ in bands]
    outside: list[Word] = []
    for w in words:
        mid = (w.top + w.bottom) / 2
        k = bisect.bisect_right(tops, mid) - 1
        # Bands don't overlap, so the last band starting above the word's
        # middle is the only one that can hold it.
        if k >= 0 and mid < bands[k][0][1]:
            inside[k].append(w)
        else:
            outside.append(w)
    return [Band(cells, ws) for (_, cells), ws in zip(bands, inside, strict=True)], outside
