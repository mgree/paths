"""This module holds what every results file the harness writes needs:
where the files go, the commit they were made from, each driver's entry in
the header, and writing a record. harness.bench, harness.syscalls and
harness.cold use it."""

from __future__ import annotations

import json
import subprocess
from typing import TextIO

from protocol import client

RESULTS = client.REPO / "results" / "raw"


def git(*args: str) -> str:
    """Return what git prints for args, run in the repository."""
    r = subprocess.run(["git", *args], cwd=client.REPO, capture_output=True, text=True)
    return r.stdout.strip()


def driver_entry(
    driver: client.Driver,
    offered: list[client.StrategyInfo],
    chosen: list[client.StrategyInfo],
) -> dict:
    """Return driver's entry in a session's header: its command, with a hash of
    each file it runs (client.hashes), so a result can be traced to the exact
    code that produced it; the strategies chosen; and what the driver says
    about every strategy it offers."""
    return {
        "name": driver.name,
        "command": client.absolute(driver.command),
        "sha256": client.hashes(driver.command, driver.sources),
        "strategies": [s.name for s in chosen],
        "mechanisms": {s.name: s.mechanism for s in offered},
        "unavailable": {s.name: s.unavailable for s in offered if s.unavailable},
        "how": {s.name: s.how for s in offered if s.how},
    }


def write_record(out: TextIO, record: dict) -> None:
    """Write record as one line of out, and flush it, so a session that
    stops early still leaves every record it made."""
    out.write(json.dumps(record) + "\n")
    out.flush()
