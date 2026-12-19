from analysis import figures


def specs(**changed: float) -> dict[str, str]:
    return {
        name: f'{{"title": "{name}", "x": {changed.get(name, 0.25)!r}}}'
        for name in figures.README_FIGURES
    }


def test_specs_match_the_hashes_written_for_them():
    assert figures.stale(specs(), figures.spec_hashes(specs())) == []


def test_a_changed_spec_is_stale():
    kept = figures.spec_hashes(specs())
    assert figures.stale(specs(syscalls=0.5), kept) == ["syscalls"]


def test_every_figure_is_stale_without_hashes():
    assert figures.stale(specs(), "") == list(figures.README_FIGURES)


def test_floats_that_differ_in_the_last_bit_are_not_stale():
    kept = figures.spec_hashes(specs())
    assert figures.stale(specs(syscalls=0.25000000000000006), kept) == []
