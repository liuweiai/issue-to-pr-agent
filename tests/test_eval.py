import pytest

from issue_agent.core import AgentError, Blob, Profile, archive
from issue_agent.evaluation import ALL_CASES, exercise
from issue_agent.runner import DockerRunner


@pytest.fixture(scope="session")
def sandbox(tmp_path_factory):
    root = tmp_path_factory.mktemp("docker")
    profile = Profile(root, root / "state.sqlite3")
    runner = DockerRunner()
    try:
        image = runner.identify(profile)
    except AgentError as exc:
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
