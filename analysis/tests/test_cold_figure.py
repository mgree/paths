import json
import math
from pathlib import Path

import pytest

from analysis import bootstrap, figures
from harness.qualify import geomean


def header(direct_io: bool, layout: str = "a1") -> dict:
    return {
        "kind": "header",
        "dirty": False,
        "machine": {"pinned": True} | {k: "same" for k in bootstrap.MACHINE_FIELDS},
        "pinned_to": {"cpu": 4},
        "drivers": [{"name": "c", "sha256": {"driver": "abc"}}],
        "image": {"layout": layout},
        "filesystem": {
            "fstype": "ext4",
            "options": "rw,noatime",
            "inode_readahead_blks": 32,
            "loop": {"direct_io": direct_io},
        },
        "options": {"depths": [4], "requests": 1, "rounds": 1},
    }


def one_pass(strategy: str, cache: str, ns: int, disk_reads: int = 0) -> dict:
    """Return a pass with one call, in the histogram bucket that starts at ns."""
    return {
        "kind": "pass",
        "round": 0,
        "depth": 4,
        "driver": "c",
        "strategy": strategy,
        "cache": cache,
        "requests": 1,
        "failure": None,
        "outcomes": [{"ok": True, "hist": [[ns, 1]]}],
        "time_ns": ns,
        "reads": {"outer": {"ios": disk_reads}},
        "before": {"max_khz": 2600000},
    }


END = {"kind": "end"}


def run(direct_io: bool, passes: list[dict], layout: str = "a1") -> list[dict]:
    return [header(direct_io, layout), *passes, END]


def test_warm_calls_come_from_both_runs_and_in_root_twins_are_left_out():
    strategies = ["walk-beneath", "walk-in-root", "libpathrs"]
    direct = run(True, [one_pass(s, c, 1000) for s in strategies for c in ("warm", "cold")])
    buffered = run(False, [one_pass(s, c, 4000) for s in strategies for c in ("warm", "cold")])
    rows = figures.cold_rows([(direct, buffered)])
    # walk-in-root has a -beneath twin, so it's left out; libpathrs has none.
    assert {r["strategy"] for r in rows} == {"walk-beneath", "libpathrs"}
    warm = next(r for r in rows if r["strategy"] == "walk-beneath" and r["state"] == "warm")
    # The warm time pools both runs' warm passes: their geometric mean.
    both = math.sqrt(geomean([[1000, 1]]) * geomean([[4000, 1]])) / 1000
    assert warm["us"] == pytest.approx(both)


def test_a_buffered_pass_that_read_the_disk_keeps_its_run_out():
    records = run(False, [one_pass("walk-beneath", "cold", 1000, disk_reads=3)])
    assert any("disk" in why for why in figures.cold_problems(records, direct_io=False))


def test_only_sessions_set_up_like_the_newest_are_pooled(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(figures, "SESSIONS", tmp_path)
    passes = [one_pass("walk-beneath", c, 1000) for c in ("warm", "cold")]
    for stamp, layout in (("20260101T000000Z", "old"), ("20260102T000000Z", "a1"),
                          ("20260103T000000Z", "a1")):  # fmt: skip
        for name, direct_io in (("cold", True), ("cold-buffered", False)):
            lines = [json.dumps(r) for r in run(direct_io, passes, layout)]
            (tmp_path / f"{name}-{stamp}.jsonl").write_text("\n".join(lines) + "\n")
    _, names = figures.cold_sessions()
    assert names == ["20260102T000000Z", "20260103T000000Z"]


def test_the_interval_is_wider_when_sessions_disagree():
    def session(ns: int) -> tuple[list[dict], list[dict]]:
        passes = [one_pass("walk-beneath", c, ns) for c in ("warm", "cold")]
        return run(True, passes), run(False, passes)

    def width(sessions: list) -> float:
        row = next(r for r in figures.cold_rows(sessions) if r["state"] == "warm")
        return math.log(row["high"] / row["low"])

    assert width([session(1000), session(1000)]) == pytest.approx(0)
    assert width([session(1000), session(1200)]) > 0
