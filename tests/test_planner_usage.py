import pytest

from issue_agent import adapters
from issue_agent.core import AgentError, Profile
from issue_agent.fixtures import CASES, FixturePublisher, fixture
from issue_agent.workflow import Workflow


def test_invalid_provider_proposal_retains_billed_usage(tmp_path, monkeypatch):
    case = CASES[0]
    profile = Profile(tmp_path / "repo", tmp_path / "state.sqlite3", retrieval_mode="lexical")
    fixture(case, profile.repo)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fixture-key")
    monkeypatch.setattr(adapters, "api_json", lambda *args, **kwargs: {
        "model": "deepseek-flash",
        "choices": [{"finish_reason": "stop", "message": {"content": ""}}],
        "usage": {"prompt_tokens": 112, "completion_tokens": 3},
    })

    class Sandbox:
        name = "planner-usage-test"

        def identify(self, profile):
            return "sha256:" + "a" * 64

    workflow = Workflow(profile, runner=Sandbox(), publisher=FixturePublisher(tmp_path / "receipts"))
    task = workflow.submit(case.issue())
    result = workflow.resume(task["id"])
    assert result["status"] == "needs_human"
    assert result["attempts"] == 3

    rows = [span["data"] for span in workflow.store.trace(task["id"]) if span["step"] == "model"]
    assert len(rows) == 3
    assert [row["usage"]["input_tokens"] for row in rows] == [112] * 3
    assert [row["usage"]["output_tokens"] for row in rows] == [3] * 3
    assert [row["status"] for row in rows] == ["failed"] * 3

    with pytest.raises(AgentError, match="complete JSON proposal"):
        workflow.planner.propose(profile, case.issue(), [], 1, None)
