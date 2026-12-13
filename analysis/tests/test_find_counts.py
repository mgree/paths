"""Tests of how the figures choose the system-call counts to draw a bench
session against: counts from other driver binaries never fit, and of those
that do, the counts made alongside the session come first, then counts from
its seed, whichever is newest."""

import json
from pathlib import Path

import pytest
from analysis import figures

DRIVERS = [{"name": "c", "sha256": {"driver": "a"}}]
STAMP = "20261213T120000Z"


def write_counts(directory: Path, stamp: str, seed: int, sha: str = "a") -> Path:
    path = directory / f"syscalls-{stamp}.jsonl"
    header = {
        "kind": "header",
        "drivers": [{"name": "c", "sha256": {"driver": sha}}],
        "options": {"seed": seed},
    }
    path.write_text(json.dumps(header) + "\n" + json.dumps({"kind": "end"}) + "\n")
    return path


@pytest.fixture
def raw(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(figures, "COUNTS_DIRS", [tmp_path])
    return tmp_path


def find(seed: int) -> Path | None:
    session = Path(f"bench-{STAMP}.jsonl")
    return figures.find_counts(session, {"drivers": DRIVERS, "options": {"seed": seed}})


def test_the_counts_made_with_the_session_come_before_newer_ones(raw: Path) -> None:
    own = write_counts(raw, STAMP, seed=5)
    write_counts(raw, "20261214T000000Z", seed=5)
    assert find(5) == own


def test_then_the_newest_counts_from_the_sessions_seed(raw: Path) -> None:
    same_seed = write_counts(raw, "20261212T000000Z", seed=5)
    write_counts(raw, "20261214T000000Z", seed=6)
    assert find(5) == same_seed


def test_counts_from_other_binaries_never_fit(raw: Path) -> None:
    write_counts(raw, STAMP, seed=5, sha="b")
    assert find(5) is None
