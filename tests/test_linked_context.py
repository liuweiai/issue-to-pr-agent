from dataclasses import replace

import pytest

from issue_agent.context import FILE_CONTEXT_BYTES, source_excerpt
from issue_agent.core import PolicyError
from issue_agent.fixtures import CASES
from test_operations import make

FILL = "# additional documentation\n" * 610


def test_local_call_chain_with_cycles_preserves_anchor_and_depth_limit():
    code = ("def convert(x):\n    return normalize(x)\n" + FILL
            + "def normalize(x):\n    return parse(x)\n" + FILL
            + "def parse(x):\n    return hidden(x) if not x else normalize(x - 1)\n" + FILL
            + "def hidden(x):\n    return 0\n")
    assert "def normalize" not in source_excerpt(code, [1], query="convert").text
    excerpt = source_excerpt(code, [1], strategy="linked-ast", query="convert")
    assert "def parse(" in excerpt.text and "def normalize(" in excerpt.text and "def hidden(" not in excerpt.text
    assert excerpt.text.count("def convert(") == 1
    assert len(excerpt.text.encode()) <= FILE_CONTEXT_BYTES


def test_explicit_class_context_and_self_method_edges():
    code = ("class Interval:\n" + FILL + "    def __init__(self):\n        self.reset()\n" + FILL
            + "    def reset(self):\n        self.low = 0\n" + FILL
            + "class Other:\n    def reset(self):\n        return 10\n")
    excerpt = source_excerpt(code, [1], strategy="linked-ast", query="Interval loses its lower bound")
    assert "def __init__" in excerpt.text and "self.low" in excerpt.text and "return 10" not in excerpt.text


def test_unresolved_calls_and_invalid_python_do_not_follow_unrelated_functions():
    code = "def main():\n    return remote.parse()\n" + FILL + "def parse():\n    return 'other'\n"
    assert "def parse" not in source_excerpt(code, [1], strategy="linked-ast", query="main").text
    invalid = "broken(\n" + FILL
    assert source_excerpt(invalid, [1], strategy="linked-ast") == source_excerpt(invalid, [1], strategy="window")


def test_call_expansion_cannot_displace_matched_functions_or_exceed_byte_cap():
    code = "def main():\n    return helper()\n" + FILL + "def helper():\n" + "    # 注释\n"*1150 + "    pass\n"
    code += FILL + "def second():\n    return 10\n"
    out = source_excerpt(code, [1, len(code.splitlines())-1], strategy="linked-ast")
    assert "def main(" in out.text and "def second(" in out.text
    assert len(out.text.encode()) <= FILE_CONTEXT_BYTES
    assert all(high < start or low > end for i, (low, high) in enumerate(out.ranges)
               for start, end in out.ranges[i+1:])


def test_linked_context_is_opt_in_and_retained_by_task(make):
    from issue_agent.workflow import Workflow
    app = make()
    with pytest.raises(PolicyError):
        replace(app.profile, context_strategy="arbitrary")
    profile = replace(app.profile, context_strategy="linked-ast")
    linked = Workflow(profile, planner=app.planner, runner=app.runner, searcher=app.searcher, publisher=app.publisher)
    pending = linked.submit(CASES[0].issue())
    assert pending["context_strategy"] == "linked-ast"
    assert app.resume(pending["id"])["excerpt_strategy"] == "linked-ast"
    assert app.submit(CASES[0].issue())["context_strategy"] == "focused-ast"


def test_linked_context_reassembles_adjacent_ranges_in_source_order():
    code = FILL + "def before():\n    return 1\n\ndef middle():\n    return before()\n" + FILL
    result = source_excerpt(code, [614], query="middle", strategy="linked-ast")
    assert len(result.ranges) == 1
    assert "return 1\n\ndef middle():" in result.text
