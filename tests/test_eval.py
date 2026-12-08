import pytest

from issue_agent.core import AgentError, Blob, Profile, archive
from issue_agent.evaluation import ALL_CASES, exercise
from issue_agent.fixtures import CASES, FixturePlanner, fixture
from issue_agent.review_web import task_view
from issue_agent.runner import DockerRunner
from issue_agent.workflow import Workflow


@pytest.fixture(scope="session")
def sandbox(tmp_path_factory, pytestconfig):
    root = tmp_path_factory.mktemp("docker")
    profile = Profile(root, root / "state.sqlite3")
    runner = DockerRunner()
    try:
        image = runner.identify(profile)
    except AgentError as exc:
        if pytestconfig.getoption("--require-docker"):
            pytest.fail(str(exc), pytrace=False)
        pytest.skip(str(exc))
    return profile, runner, image


@pytest.mark.docker
@pytest.mark.parametrize("case", ALL_CASES, ids=lambda case: case.name)
def test_golden_workflow(case, tmp_path, sandbox):
    outcome = exercise(case, tmp_path)
    if case.mode == "blind":
        assert outcome["visible_pass"] and outcome["oracle_pass"] is False
        assert not outcome["passed"]
        assert outcome["status"] == "rejected"
    else:
        assert outcome["passed"], outcome


@pytest.mark.docker
def test_sandbox_environment_and_empty_report(sandbox):
    profile, runner, image = sandbox
    code = b"""import os
import socket
from pathlib import Path

def test_isolation():
    assert os.getuid() == 10001
    assert {name for _, name in socket.if_nameindex()} == {"lo"}
    assert "DEEPSEEK_API_KEY" not in os.environ and "GITHUB_TOKEN" not in os.environ
    assert not Path("/var/run/docker.sock").exists()
    assert Path("/tmp/repo").is_dir()
"""
    assert runner.run(profile, image, archive({"tests/test_contract.py": Blob("100644", code)}, {}))["status"] == "passed"
    no_tests = {"tests/test_contract.py": Blob("100644", b"# No tests here\n")}
    assert runner.run(profile, image, archive(no_tests, {}))["status"] == "failed"


@pytest.mark.docker
def test_reproduction_blocks_false_green_and_binds_review(tmp_path, sandbox):
    case = CASES[0]
    repo = tmp_path / "repo"
    fixture(case, repo)

    class IncorrectThenCorrect(FixturePlanner):
        def propose(self, profile, issue, context, attempt, feedback):
            plan, usage = super().propose(profile, issue, context, attempt, feedback)
            if attempt == 1:
                plan["edits"] = [case.fixes[0].edit("    return max(n, low + 1) if n < -1 else min(max(n, low), high)")]
            else:
                assert feedback["error_type"] == "IssueCheckFailed"
                assert feedback["output"] == "Observed 1, expected 0"
            return plan, usage

    profile = Profile(repo, tmp_path / "state.sqlite3")
    workflow = Workflow(profile, planner=IncorrectThenCorrect(case))
    spec = {"module": "miniutils.numbers", "function": "clamp", "args": [-2, 0, 5], "expected": 0}
    task = workflow.resume(workflow.submit(case.issue(), repro=spec)["id"])
    trace = workflow.store.trace(task["id"])
    checks = [row for row in trace if row["step"] == "issue_check.candidate"]
    assert [(row["data"]["actual"], row["status"]) for row in checks] == [(1, "patched"), (0, "patched")]
    assert task["issue_check"]["baseline"]["actual"] == -2
    assert task["status"] == "pending_approval"
    assert task["test"]["status"] == "passed"
    page = task_view(task, trace, "csrf")
    assert all(fragment in page for fragment in ("Issue 专项验证", ">-2</code>", "符合预期", "value=\"approve\""))
    task["issue_check"]["candidate"]["actual"] = 9
    workflow.store.save(task, "tampered_test_evidence", {})
    with pytest.raises(AgentError, match="fingerprint changed"):
        workflow.decide(task["id"], "approve", task["review_digest"], "tester")
