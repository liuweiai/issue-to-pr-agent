"""Additional public maintenance tasks. These are regression fixtures, never a blind test."""
from .history_cases import HistoricalCase, Upstream

MARKUP = Upstream(
    "pallets/markupsafe", "fbba4acd0312826cec9cfe18371c7df07962cb65",
    "7643710ef05e9d3bfe48325f29f671679d39aaab", "src/markupsafe/",
    ("test_escape.py", "test_markupsafe.py"),
)
TOMLI_INPUT = Upstream(
    "hukkin/tomli", "36ef51d6a5a55e0eca077b58695390d041061bd4",
    "3ec6775b118f2ae030d5b12c90939c7f65668e7e", "src/tomli/",
    ("test_error.py", "test_misc.py"),
)
TOMLI_ERRORS = Upstream(
    "hukkin/tomli", TOMLI_INPUT.fixed, "d6e045b1e6b36c56271d9f003794d915d713f962", "src/tomli/",
    TOMLI_INPUT.original_tests,
)
PACKAGING_SPACES = Upstream(
    "pypa/packaging", "a00861f4cb12f5705a95e277862cdcd7387abfde",
    "5a7d3386d2777180a381eb947f21293124ce8df5", "src/packaging/", ("test_requirements.py",),
)
PACKAGING_ITERABLE = Upstream(
    "pypa/packaging", "b17055e9f2a56d08a8df6913c237871077f8d79b",
    "9afc187996400b417b7109b1b3452d7fdcfe7696", "src/packaging/", ("test_requirements.py",),
)


class IssueCase(HistoricalCase):
    @property
    def url(self):
        return f"https://github.com/{self.upstream.repository}/issues/{self.reference}"


class ChangelogCase(HistoricalCase):
    @property
    def url(self):
        return f"https://github.com/{self.upstream.repository}/blob/{self.upstream.fixed}/CHANGELOG.md"


PUBLIC_CASES = (
    IssueCase(
        "markup-literal-replacement", MARKUP, 401,
        "Markup.replace cannot match literal punctuation",
        "Replacing an existing angle bracket in Markup should find the literal character. "
        "Continue escaping plain replacement text, respect count, and preserve the Markup type.",
        ("src/markupsafe/__init__.py",),
        """from markupsafe import Markup

def test_literal_match_and_typed_replacement():
    result = Markup("p>q>r").replace(">", "&", 1)
    assert isinstance(result, Markup)
    assert result == "p&amp;q>r"
    assert Markup("a<b").replace("<", Markup("<br>")) == "a<br>b"
""", (("src/markupsafe/__init__.py", "_simple_escaping_wrapper"),),
    ),
    ChangelogCase(
        "tomli-loads-input-kind", TOMLI_INPUT, 202,
        "loads leaks a string method error on unsupported inputs",
        "When a caller gives loads a non-string value, report TypeError consistently. "
        "Valid TOML strings must still parse.",
        ("src/tomli/_parser.py",),
        """import pytest
import tomli

def test_input_contract():
    for value in (None, 42, b"n=7", ["x=1"]):
        with pytest.raises(TypeError):
            tomli.loads(value)
    assert tomli.loads("n=7") == {"n": 7}
""", (("src/tomli/_parser.py", "loads"),),
    ),
    ChangelogCase(
        "tomli-error-location", TOMLI_ERRORS, 210,
        "Expose structured TOMLDecodeError locations to editors",
        "Tools need msg, doc, pos, lineno and colno on errors from loads. Use zero-based offsets, "
        "one-based line and column numbers, and keep the readable error message.",
        ("src/tomli/_parser.py",),
        r'''import pytest
import tomli

def test_error_location_fields():
    raw = "a=1\nb=]"
    with pytest.raises(tomli.TOMLDecodeError) as ex:
        tomli.loads(raw)
    err = ex.value
    assert (err.doc, err.pos, err.lineno, err.colno) == (raw, 6, 2, 3)
    assert err.msg and err.msg in str(err)
''', (("src/tomli/_parser.py", "suffixed_err"),),
    ),
    HistoricalCase(
        "packaging-spaced-constraint", PACKAGING_SPACES, 1531,
        "Requirement rejects a spaced constraint after arbitrary equality",
        "The metadata value 'demo===label,>= 2' should parse like 'demo===label,>=2'. "
        "The second constraint may have whitespace and a marker may follow it.",
        ("src/packaging/_parser.py",),
        '''from packaging.requirements import Requirement

def test_spaced_constraint_and_marker():
    raw = "pkg===snapshot , != 3.4 ; python_version >= '3.8'"
    req = Requirement(raw)
    assert req.name == "pkg"
    assert {str(spec) for spec in req.specifier} == {"===snapshot", "!=3.4"}
    assert req.marker is not None
    assert Requirement(raw.replace(" , ", ",")) == req
''', (("src/packaging/_parser.py", "_try_parse_specifier_set"),),
    ),
    HistoricalCase(
        "packaging-iterable-constraints", PACKAGING_ITERABLE, 1485,
        "SpecifierSet mishandles strings in a sequence of constraints",
        "A list containing a mix of Specifier instances and plain constraint strings must act "
        "like the equivalent comma-separated input. This should work with iterators too.",
        ("src/packaging/specifiers.py",),
        '''from packaging.specifiers import Specifier, SpecifierSet

def test_mixed_iterator():
    actual = SpecifierSet(iter([">=1.2", Specifier("<2"), "!=1.5"]))
    expected = SpecifierSet(">=1.2,<2,!=1.5")
    assert actual == expected and hash(actual) == hash(expected)
    assert "1.6" in actual and "1.5" not in actual
''', (("src/packaging/specifiers.py", "SpecifierSet.__init__"),),
    ),
)
