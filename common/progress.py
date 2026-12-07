"""This module shows how far a long run has got, on standard error, so that
standard output keeps only the run's results.

On a terminal, one line shows the count done, the percentage and a bar, and
is redrawn in place as the run goes on; it is erased at the end, so the
report that follows starts on a clean line. Anywhere else, such as a CI log,
redrawing would leave every version of the line behind, so a plain line is
printed each time another tenth of the run is done."""

from __future__ import annotations

import sys
from time import monotonic
from typing import TextIO

BAR_WIDTH = 30
# How often the line on a terminal may be redrawn, in seconds.
REDRAW = 0.1
# Off a terminal, a line is printed each time this share of the run is done.
STEP = 0.1


class Progress:
    """How many of total steps of a run, named what, are done."""

    def __init__(self, total: int, what: str, stream: TextIO = sys.stderr) -> None:
        self.total = total
        self.what = what
        self.stream = stream
        self.done = 0
        self.live = stream.isatty()
        self.drawn = 0.0  # when the line was last drawn
        self.reported = 0  # off a terminal, how many tenths have been printed

    def __enter__(self) -> Progress:
        if self.live:
            self._draw()
        return self

    def __exit__(self, *exc: object) -> None:
        if self.live:
            self.stream.write("\r\x1b[K")
            self.stream.flush()

    def advance(self, steps: int = 1) -> None:
        """Count steps more done."""
        self.done += steps
        if self.live:
            if self.done == self.total or monotonic() - self.drawn >= REDRAW:
                self._draw()
        elif self.total:
            tenths = int(self.done / self.total / STEP)
            if tenths > self.reported:
                self.reported = tenths
                print(f"{self.what}: {self._count()}", file=self.stream, flush=True)

    def _count(self) -> str:
        share = self.done / self.total if self.total else 1.0
        return f"{self.done}/{self.total} ({share:.0%})"

    def _draw(self) -> None:
        share = self.done / self.total if self.total else 1.0
        filled = round(share * BAR_WIDTH)
        bar = "#" * filled + "." * (BAR_WIDTH - filled)
        self.stream.write(f"\r\x1b[K{self.what}: [{bar}] {self._count()}")
        self.stream.flush()
        self.drawn = monotonic()
