"""A maintainer-supplied example of the behavior an Issue requires."""

import json
import re
from dataclasses import replace
from hashlib import sha256

from .core import Blob, PolicyError, archive

DIRECTORY = "issue_agent_reproduction"
LIMIT = 4096
IDENTIFIER = r"[A-Za-z_][A-Za-z_0-9]*"


def validate(spec):
    if not isinstance(spec, dict) or not {"module", "function", "expected"} <= spec.keys() or (
        spec.keys() - {"module", "function", "args", "kwargs", "expected"}
    ):
        raise PolicyError("reproduction requires module, function and expected; args and kwargs are optional")
    module, function = spec["module"], spec["function"]
    if not isinstance(module, str) or not re.fullmatch(rf"{IDENTIFIER}(?:\.{IDENTIFIER})*", module):
        raise PolicyError("invalid reproduction module")
    if not isinstance(function, str) or not re.fullmatch(IDENTIFIER, function) or function.startswith("_"):
        raise PolicyError("reproduction function must name a public Python function")
    args, kwargs = spec.get("args", []), spec.get("kwargs", {})
    if not isinstance(args, list) or not isinstance(kwargs, dict):
        raise PolicyError("reproduction args must be an array and kwargs must be an object")
    # Round-trip through JSON and cap the payload before it can enter the task or sandbox.
    normalized = {**spec, "args": args, "kwargs": kwargs}
    try:
        encoded = json.dumps(normalized, allow_nan=False)
        if len(encoded) <= LIMIT:
            return json.loads(encoded)
    except (TypeError, ValueError, RecursionError):
        pass
    raise PolicyError("reproduction must contain up to 4 KiB of finite JSON values")


def check(runner, profile, image, files, changes, spec):
    if any(path.split("/")[0].casefold() == DIRECTORY for path in files):
        raise PolicyError("repository conflicts with the reproduction test directory")
    module_path = spec["module"].replace(".", "/")
    if not any(prefix + module_path + suffix in files
               for prefix in ("", "src/") for suffix in (".py", "/__init__.py")):
        raise PolicyError("reproduction module must come from the pinned Git snapshot")
    source = f'''
from importlib import import_module
import json

def test_issue_reproduction(record_property):
    spec = json.loads({json.dumps(spec, allow_nan=False)!r})
    function = getattr(import_module(spec["module"]), spec["function"])
    actual = json.dumps(function(*spec["args"], **spec["kwargs"]), sort_keys=True, allow_nan=False)
    assert len(actual) <= {LIMIT}, "observed result exceeds the evidence size limit"
    record_property("issue_observed_json", actual)
    assert actual == json.dumps(spec["expected"], sort_keys=True, allow_nan=False)
'''
    snapshot = archive({**files, f"{DIRECTORY}/test_issue.py": Blob("100644", source.encode())}, changes)
    report = runner.run(replace(profile, tests=DIRECTORY), image, snapshot)
    if report["sandbox"] != image or report["archive_sha256"] != sha256(snapshot).hexdigest():
        raise PolicyError("issue check evidence does not match the sandbox snapshot")
    counts = report["pytest"]
    observed = counts.get("issue_observed_json")
    if isinstance(observed, str) and len(observed) <= LIMIT and counts.get("tests") == 1:
        actual = json.loads(observed)
        equal = json.dumps(actual, sort_keys=True) == json.dumps(spec["expected"], sort_keys=True)
        if equal and report["status"] == "passed":
            return {**report, "verdict": "matched", "actual": actual}
        if not equal and counts.get("pytest_exit") == 1 and counts.get("failures") == 1:
            return {**report, "verdict": "mismatch", "actual": actual}
    return {**report, "verdict": "unverified"}
