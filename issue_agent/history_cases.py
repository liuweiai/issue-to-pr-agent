"""Non-security regressions from two upstream release pairs."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Upstream:
    repository: str
    before: str
    fixed: str
    source: str
    original_tests: tuple[str, ...]
    test_directory: str = "tests"


BOLTONS = Upstream(
    "mahmoud/boltons", "1d525271754ed7aea7f2347ed16ddbcedb1097a3",
    "4332b35a278d694f30c99881faa61cde695c7a96", "boltons/",
    ("test_setutils.py", "test_strutils.py", "test_dictutils.py", "test_urlutils.py", "test_namedutils.py"),
)
HUMANIZE = Upstream(
    "python-humanize/humanize", "2ddb5903cdc1c7e6eb6b083f4f99f73db50aecd9",
    "3c577d7650508d52aa2982e930b0e744c343082f", "src/humanize/",
    ("test_filesize.py", "test_number.py", "test_lists.py"),
)
PACKAGING = Upstream(
    "pypa/packaging", "f58537628042c7f29780b9d33f31597e7fc9d664",
    "3b77a26f5a27473ad3b08194d773f325d018a2d0", "src/packaging/",
    ("test_licenses.py", "test_requirements.py"),
)


@dataclass(frozen=True)
class HistoricalCase:
    name: str
    upstream: Upstream
    reference: int
    title: str
    body: str
    files: tuple[str, ...]
    oracle: str
    symbols: tuple[tuple[str, str], ...] = ()

    @property
    def url(self):
        return f"https://github.com/{self.upstream.repository}/pull/{self.reference}"


CASES = (
    HistoricalCase(
        "multi-iterable-set", BOLTONS, 474, "Updating an ordered set stores the input collections",
        "When updating an insertion-ordered set with multiple collections in one call, the result should "
        "append the individual new values in input order, ignoring duplicates across collections.",
        ("boltons/setutils.py",),
        """from boltons.setutils import IndexedSet
def test_regression():
    values = IndexedSet([10])
    values.update([11, 10], iter([12, 11, 13]))
    assert list(values) == [10, 11, 12, 13]
""",
        (("boltons/setutils.py", "IndexedSet.update"),),
    ),
    HistoricalCase(
        "unicode-line-boundaries", BOLTONS, 475, "Date labels are split at ordinary spaces before 28 and 29",
        "Formatting text with an indent splits labels containing dates such as February 28. The actual "
        "Unicode line separator and paragraph separator should start a new line, while date labels should stay intact.",
        ("boltons/strutils.py",),
        """from boltons import strutils
def test_regression():
    text = "May 28\\u2028May 29\\u2029June 1"
    assert list(strutils.iter_splitlines(text)) == ["May 28", "May 29", "June 1"]
    assert strutils.indent(text, "  ") == "  May 28\\n  May 29\\n  June 1"
""",
        (("boltons/strutils.py", "iter_splitlines"), ("boltons/strutils.py", "indent")),
    ),
    HistoricalCase(
        "multimap-generator", BOLTONS, 458, "A generator loses its values when adding multiple values under one key",
        "This affects both the ordered multi-value mapping and its URL query parameter mapping. Adding a "
        "one-shot iterable should keep its values and order. An empty iterator should not introduce a key.",
        ("boltons/dictutils.py", "boltons/urlutils.py"),
        """from boltons.dictutils import OrderedMultiDict
from boltons.urlutils import QueryParamDict
import pytest
@pytest.mark.parametrize("factory", [OrderedMultiDict, QueryParamDict])
def test_regression(factory):
    values = factory()
    values.addlist("a", iter(["2", "1"]))
    values.addlist("empty", iter(()))
    assert values.getlist("a") == ["2", "1"]
    assert "empty" not in values
""",
        (("boltons/dictutils.py", "OrderedMultiDict.addlist"), ("boltons/urlutils.py", "OrderedMultiDict.addlist")),
    ),
    HistoricalCase(
        "empty-record-names", BOLTONS, 462, "An empty identifier crashes the record class factory",
        "Creating a tuple-style or list-style record type with an empty type name or empty field name "
        "should report ValueError, as it does for other invalid names.",
        ("boltons/namedutils.py",),
        """from boltons.namedutils import namedlist, namedtuple
import pytest
@pytest.mark.parametrize("factory", [namedlist, namedtuple])
def test_regression(factory):
    for typename, fields in [("", ["x"]), ("Record", [""])]:
        with pytest.raises(ValueError):
            factory(typename, fields)
""",
        (("boltons/namedutils.py", "namedlist"), ("boltons/namedutils.py", "namedtuple")),
    ),
    HistoricalCase(
        "file-size-rollover", HUMANIZE, 329, "File-size formatting shows 1000 of one unit instead of the next unit",
        "When a value just below a unit boundary rounds to 1000 at the requested display precision, use "
        "the next available unit, preserving the caller's output precision.",
        ("src/humanize/filesize.py",),
        """from humanize import naturalsize
def test_regression():
    assert naturalsize(999999) == "1.0 MB"
    assert naturalsize(999999999) == "1.0 GB"
""",
        (("src/humanize/filesize.py", "naturalsize"),),
    ),
    HistoricalCase(
        "si-prefix-rollover", HUMANIZE, 328, "An electrical measurement becomes 1000 V after rounding",
        "Formatting a numeric measurement with SI prefixes should carry to the next prefix when the "
        "display value rounds to a thousand, preserving the requested number of significant digits.",
        ("src/humanize/number.py",),
        """from humanize import metric
def test_regression():
    assert metric(999.9, "V") == "1.00 kV"
    assert metric(999.99, "V") == "1.00 kV"
""",
        (("src/humanize/number.py", "metric"),),
    ),
    HistoricalCase(
        "negative-mixed-number", HUMANIZE, 320, "Formatting a negative mixed fraction produces two minus signs",
        "A negative number such as negative one and a half should show the sign once, at the start. A "
        "negative proper fraction should still display its negative sign.",
        ("src/humanize/number.py",),
        """from humanize import fractional
def test_regression():
    assert fractional(-1.5) == "-1 1/2"
    assert fractional(-0.5) == "-1/2"
""",
        (("src/humanize/number.py", "fractional"),),
    ),
    HistoricalCase(
        "empty-human-list", HUMANIZE, 318, "An empty sequence crashes the human-readable list formatter",
        "Formatting a list for display should return an empty string for an empty input. Nonempty lists "
        "should retain the existing separator and conjunction behavior.",
        ("src/humanize/lists.py",),
        """from humanize import natural_list
def test_regression():
    assert natural_list([]) == ""
    assert natural_list(["a", "b"]) == "a and b"
""",
        (("src/humanize/lists.py", "natural_list"),),
    ),
)


HOLDOUT = (
    HistoricalCase(
        "empty-license-operand", PACKAGING, 879, "An empty group is treated as a valid license operand",
        "A metadata license expression with an empty parenthesized operand is invalid and must raise the same "
        "validation error as an unknown license. A complete grouped expression should still normalize.",
        ("src/packaging/licenses/__init__.py",),
        """from packaging.licenses import InvalidLicenseExpression, canonicalize_license_expression
import pytest
def test_empty_operand():
    with pytest.raises(InvalidLicenseExpression):
        canonicalize_license_expression("BSD-3-Clause AND ()")
    assert canonicalize_license_expression("(BSD-3-Clause OR MIT)") == "(BSD-3-Clause OR MIT)"
""",
        (("src/packaging/licenses/__init__.py", "canonicalize_license_expression"),),
    ),
    HistoricalCase(
        "nested-license-groups", PACKAGING, 931, "Nested groups fail license metadata normalization",
        "An expression can contain nested parentheses around a single identifier or a complete expression. "
        "Accept those groups, keep the parentheses and normalize whitespace and SPDX identifier casing.",
        ("src/packaging/licenses/__init__.py",),
        """from packaging.licenses import canonicalize_license_expression
def test_nested_groups():
    assert canonicalize_license_expression("(( apache-2.0 ))") == "((Apache-2.0))"
    assert canonicalize_license_expression("(ISC AND ((BSD-3-Clause)))") == "(ISC AND ((BSD-3-Clause)))"
""",
        (("src/packaging/licenses/__init__.py", "canonicalize_license_expression"),),
    ),
)
