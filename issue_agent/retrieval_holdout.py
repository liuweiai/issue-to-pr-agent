"""Held-out behavioral regressions from three additional Python libraries."""

from .history_cases import HistoricalCase, Upstream


SEMVER = Upstream(
    "python-semver/python-semver", "6adf8765f6e21910f1f0c13151ce84f32f8d431d",
    "642d1bc8949d38cca7922df478d0f2c06513f99d", "src/semver/",
    ("test_bump.py", "test_compare.py", "test_parsing.py", "coerce.py", "semverwithvprefix.py"),
)
WCWIDTH_CENTER = Upstream(
    "jquast/wcwidth", "3bf7ba58bf54e4234c087bf6a46274c18af1f5cf",
    "c3310f9107791ec5b4cc9f314b7537451e648f45", "wcwidth/",
    ("test_justify.py", "test_width.py"),
)
WCWIDTH_LIMIT = Upstream(
    "jquast/wcwidth", "d1c99feafdec64bc2757cecf9910cdba929304d5",
    "4c914039ba6c70ea2508420b591e3319683d5185", "wcwidth/",
    ("test_term_overrides.py", "test_width.py"),
)
MORE_ITERTOOLS_SLICE = Upstream(
    "more-itertools/more-itertools", "8c1a6ef241b51ff055e89219f050ccf4f15f37f6",
    "5b43c0dc5f67713130ab534d448f8db1cf493e09", "more_itertools/",
    ("test_more.py", "test_recipes.py"),
)
MORE_ITERTOOLS_EMPTY = Upstream(
    "more-itertools/more-itertools", "247e15b3a489d5805375c95dfa79486c9bd0eb1b",
    "64be96ceb2a6e836f76f069f4a96d2394d59fd0c", "more_itertools/",
    ("test_recipes.py",),
)


class ReleaseCase(HistoricalCase):
    @property
    def url(self):
        release = {1100: "v11.0.0", 1110: "v11.1.0"}[self.reference]
        return f"https://github.com/{self.upstream.repository}/releases/tag/{release}"


RETRIEVAL_HOLDOUT = (
    HistoricalCase(
        "semver-build-only-patch", SEMVER, 469,
        "A patch release keeps its version number when only build metadata is set",
        "When requesting the next patch version of 2.4.7+nightly, the result should be 2.4.8. "
        "An actual prerelease such as 2.4.7-rc.2+nightly should still finalize to 2.4.7.",
        ("src/semver/version.py",),
        """from semver import Version

def test_build_metadata_does_not_mark_a_prerelease():
    assert str(Version.parse("2.4.7-rc.2+nightly").next_version("patch")) == "2.4.7"
    assert str(Version.parse("8.0.0+pipeline.42").next_version("major")) == "9.0.0"
    assert str(Version.parse("2.4.7+nightly").next_version("patch")) == "2.4.8"
""",
        (("src/semver/version.py", "Version.next_version"),),
    ),
    HistoricalCase(
        "semver-prerelease-token-reset", SEMVER, 472,
        "Changing the prerelease label continues the old series",
        "For a release candidate of 3.2.1, requesting the next prerelease under a different label "
        "should start that label at sequence number 1. Using the same label should increment the "
        "existing number. Build metadata should not carry across the label change.",
        ("src/semver/version.py",),
        """from semver import Version

def test_prerelease_labels_are_separate_sequences():
    current = Version.parse("3.2.1-rc.8+pipeline.14")
    assert str(current.next_version("prerelease", prerelease_token="beta")) == "3.2.1-beta.1"
    assert str(Version.parse("5.1.3-beta.6").next_version(
        "prerelease", prerelease_token="beta"
    )) == "5.1.3-beta.7"
""",
        (("src/semver/version.py", "Version.next_version"),),
    ),
    HistoricalCase(
        "wcwidth-center-parity", WCWIDTH_CENTER, 188,
        "Center alignment puts the extra padding column on the wrong side",
        "For plain ASCII output, terminal-column centering should agree with Python's str.center "
        "for both odd and even target widths. This matters when aligning tabular content and using a "
        "visible fill character. Centering double-width text should still use terminal columns.",
        ("wcwidth/wcwidth.py",),
        """from wcwidth import center, width

def test_center_matches_ascii_padding_rules():
    for text in ("OK", "done", "ready"):
        for columns in range(6, 12):
            assert center(text, columns, fillchar=".") == text.center(columns, ".")
    assert width(center("界界", 10)) == 10
""",
        (("wcwidth/wcwidth.py", "center"),),
    ),
    HistoricalCase(
        "wcwidth-oversized-prefix", WCWIDTH_LIMIT, 228,
        "Measuring a string with a longer character limit raises IndexError",
        "The optional POSIX character limit in both generic and terminal-specific string measurement "
        "should cap the measured prefix. If the limit exceeds the input length, measure the whole "
        "string, including double-width characters. A smaller limit should still truncate the prefix.",
        ("wcwidth/_wcswidth.py",),
        """from wcwidth import wcswidth, wcstwidth

def test_width_prefix_is_bounded_by_string_length():
    for measure in (wcswidth, wcstwidth):
        assert measure("a界Z", n=12) == 4
        assert measure("a界Z", n=2) == 3
        assert measure("", n=5) == 0
""",
        (("wcwidth/_wcswidth.py", "wcswidth"), ("wcwidth/_wcswidth.py", "wcstwidth")),
    ),
    ReleaseCase(
        "more-itertools-reversed-slice", MORE_ITERTOOLS_SLICE, 1100,
        "Slicing a numeric range backwards loses elements",
        "A range over non-integer numbers should follow the same indexing rules as a built-in range. "
        "A slice with a negative stride, including omitted endpoints, should select the same positions "
        "as applying that slice to the materialized list without changing the original range.",
        ("more_itertools/more.py",),
        """from fractions import Fraction

from more_itertools import numeric_range

def test_negative_slice_uses_sequence_positions():
    numbers = numeric_range(Fraction(3, 2), Fraction(13, 2), Fraction(1, 2))
    expected = list(numbers)
    assert list(numbers[::-2]) == expected[::-2]
    assert list(numbers[8:2:-3]) == expected[8:2:-3]
    assert list(numbers[2:8:3]) == expected[2:8:3]
""",
        (("more_itertools/more.py", "numeric_range.__getitem__"),),
    ),
    ReleaseCase(
        "more-itertools-reversed-empty", MORE_ITERTOOLS_EMPTY, 1110,
        "Reversing an empty numeric range raises IndexError",
        "A numeric range with a start below its stop and a negative step is empty. Calling reversed "
        "on an empty range should return an empty iterator as it does for a built-in range. Reversing "
        "a non-empty range should still yield values in reverse order.",
        ("more_itertools/more.py",),
        """from more_itertools import numeric_range

def test_reversed_accepts_empty_ranges():
    assert list(reversed(numeric_range(2, 11, -3))) == []
    assert list(reversed(numeric_range(8, 8, 2))) == []
    assert list(reversed(numeric_range(0, 7, 3))) == [6, 3, 0]
""",
        (("more_itertools/more.py", "numeric_range.__reversed__"),),
    ),
)
