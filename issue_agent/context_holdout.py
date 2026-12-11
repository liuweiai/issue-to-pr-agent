"""Historical behavior regressions for the expanded context-strategy holdout."""

from .history_cases import HistoricalCase, Upstream


CLICK = Upstream(
    "pallets/click", "fd183b2ced1cb5857784fe7fb22f4982f671f098",
    "f7cdff5cfc614f34025d1fc238642be029dca1f3", "src/click/",
    ("test_options.py", "test_defaults.py", "test_types.py"),
)
PLUGGY = Upstream(
    "pytest-dev/pluggy", "2b6dfd7cfe3e8ac36a473d465979c78bb3912d6f",
    "9d19d4b8e07dc3d66a512124ccbb8dfdd9e4bfb1", "src/pluggy/",
    ("test_helpers.py", "test_multicall.py", "test_hookcaller.py"), test_directory="testing",
)
ATTRS = Upstream(
    "python-attrs/attrs", "19943b775d40c018e844f2cb1728442f58112a3b",
    "3dca08ce5bbe673d7df25f44f3dda92505d1043d", "src/",
    ("test_filters.py", "test_next_gen.py"),
)


CONTEXT_HOLDOUT = (
    HistoricalCase(
        "click-enum-help-default", CLICK, 3004, "Enum default in option help is rendered as a Python object",
        "A command whose option accepts enum members shows the default as a qualified enum object in --help. "
        "Show the member name in the default annotation. Keep normal invocation and choice validation working.",
        ("src/click/core.py",),
        '''from enum import Enum
import click
from click.testing import CliRunner

def test_enum_choice_help_default():
    class Mode(Enum):
        SAFE = "safe-value"
        QUICK = "quick-value"

    @click.command()
    @click.option("--mode", type=click.Choice(Mode), default=Mode.SAFE, show_default=True)
    def command(mode):
        click.echo(mode.value)

    runner = CliRunner()
    help_result = runner.invoke(command, ["--help"])
    assert help_result.exit_code == 0
    assert "[default: SAFE]" in help_result.output
    assert runner.invoke(command, []).output.strip() == "safe-value"
''',
        (("src/click/core.py", "Option.get_help_extra"),),
    ),
    HistoricalCase(
        "click-flag-envvar-mismatch", CLICK, 2956, "Environment override activates a string-valued flag",
        "A flag with a string type and a configured activation value can be set through the environment. "
        "An exact match should activate the flag. A different nonempty value should leave it disabled, "
        "including a case-only mismatch. An explicit command-line flag must still work.",
        ("src/click/core.py",),
        '''import click
from click.testing import CliRunner

def test_string_flag_requires_exact_environment_match():
    @click.command()
    @click.option("--format", "format_", type=str, is_flag=True, flag_value="wide", envvar="FORMAT_STYLE")
    def command(format_):
        click.echo(format_)

    runner = CliRunner()
    for supplied, expected in (("wide", "wide"), ("WIDE", "False"), ("narrow", "False")):
        result = runner.invoke(command, env={"FORMAT_STYLE": supplied})
        assert result.exit_code == 0
        assert result.output.strip() == expected
    explicit = runner.invoke(command, ["--format"], env={"FORMAT_STYLE": "narrow"})
    assert explicit.exit_code == 0 and explicit.output.strip() == "wide"
''',
        (("src/click/core.py", "Option.resolve_envvar_value"),
         ("src/click/core.py", "Option.value_from_envvar")),
    ),
    HistoricalCase(
        "pluggy-wrapper-stop-iteration", PLUGGY, 545, "A hook wrapper changes the exception raised by a plugin",
        "A plugin hook raises StopIteration to signal exhaustion. Generator-style hook wrappers must still "
        "run their cleanup and the exception reaching the caller should remain StopIteration, including "
        "when two wrappers are registered.",
        ("src/pluggy/_callers.py",),
        '''import pluggy
import pytest

def test_hook_exhaustion_preserves_exception_and_cleanup():
    markers = []
    spec = pluggy.HookspecMarker("demo")
    impl = pluggy.HookimplMarker("demo")
    exhausted = StopIteration("finished")

    class Spec:
        @spec
        def collect(self):
            """Collect values."""

    class Source:
        @impl
        def collect(self):
            raise exhausted

    class Wrapper:
        def __init__(self, name):
            self.name = name

        @impl(wrapper=True)
        def collect(self):
            try:
                return (yield)
            finally:
                markers.append(self.name)

    manager = pluggy.PluginManager("demo")
    manager.add_hookspecs(Spec)
    for plugin in (Source(), Wrapper("inner"), Wrapper("outer")):
        manager.register(plugin)
    with pytest.raises(StopIteration) as failure:
        manager.hook.collect()
    assert failure.value is exhausted
    assert markers == ["inner", "outer"]
''',
        (("src/pluggy/_callers.py", "_multicall"),),
    ),
    HistoricalCase(
        "attrs-generator-field-transformer", ATTRS, 1417, "Generator-based field selection loses generated attributes",
        "A class decorator accepts a field transformer that yields selected fields instead of returning a list. "
        "The yielded definitions must survive class creation in order and be used for the initializer and "
        "field introspection. Dropped fields must stay out of the initializer.",
        ("src/attr/_make.py",),
        '''import attrs
import pytest

def test_field_transformer_can_yield_selected_fields():
    def choose_fields(cls, fields):
        for field in fields:
            if field.name != "ignored":
                yield field

    @attrs.define(field_transformer=choose_fields)
    class Record:
        name: str
        count: int = 2
        ignored: str = ""

    record = Record("item")
    assert (record.name, record.count) == ("item", 2)
    assert [field.name for field in attrs.fields(Record)] == ["name", "count"]
    with pytest.raises(TypeError):
        Record("item", ignored="unexpected")
''',
        (("src/attr/_make.py", "_transform_attrs"),),
    ),
)


FOLLOWUP_QUERIES = {
    "click-enum-help-default": "get_help_extra enum default help",
    "click-flag-envvar-mismatch": "resolve_envvar_value value_from_envvar flag_value",
    "pluggy-wrapper-stop-iteration": "_multicall generator wrapper teardown StopIteration",
    "attrs-generator-field-transformer": "_transform_attrs field_transformer",
}
