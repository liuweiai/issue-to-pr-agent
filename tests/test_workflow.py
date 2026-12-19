import hashlib

import pytest

from issue_agent.adapters import APIError
from issue_agent.control import ControlPolicy
from issue_agent.core import AgentError, PolicyError, Profile
from issue_agent.fixtures import CASES, FixturePlanner, FixturePublisher, fixture
from issue_agent.workflow import Workflow


class TestRunner:
    __test__ = False
    name = "test-double"

    def __init__(self, outcomes=("passed",)):
        self.outcomes = iter(outcomes)
        self.image = "sha256:" + "a" * 64

    def identify(self, profile):
        return self.image

    def run(self, profile, image, snapshot):
        return {"sandbox": image, "archive_sha256": hashlib.sha256(snapshot).hexdigest(),
                "status": next(self.outcomes), "output": "synthetic", "duration_ms": 1}


@pytest.fixture
def setup(tmp_path):
    case = CASES[0]
    repo = tmp_path / "repo"
    fixture(case, repo)
    return case, Profile(repo, tmp_path / "state.sqlite3"), FixturePublisher(tmp_path / "receipts")


def workflow_for(setup, outcomes=("passed",), publisher=None):
    case, profile, default_publisher = setup
    return Workflow(profile, planner=FixturePlanner(case), runner=TestRunner(outcomes),
                    publisher=publisher or default_publisher)


def submit(setup, workflow, target="demo"):
    return workflow.submit(setup[0].issue(), target=target)["id"]


@pytest.mark.parametrize("second_action", ["patch", "search", "clarify", "budget"])
def test_adaptive_search_is_persisted_and_bounded(setup, second_action):
    case, profile, publisher = setup

    class AdaptivePlanner(FixturePlanner):
        def propose_action(self, profile, issue, context, attempt, feedback, search_available):
            assert search_available == (attempt == 1)
            if attempt == 1 or second_action == "search":
                return {"action": "search", "reason": "Check the lower bound", "query": "clamp lower"}, {}
            if second_action == "clarify":
                return {"action": "clarify", "reason": "What should happen below the lower bound?"}, {}
            return self.propose(profile, issue, context, attempt, feedback)

    policy = ControlPolicy(max_iterations=6) if second_action == "budget" else None
    workflow = Workflow(profile, planner=AdaptivePlanner(case), runner=TestRunner(), publisher=publisher,
                        policy=policy)
    task_id = submit(setup, workflow)
    result = workflow.resume(task_id)
    trace = workflow.store.trace(task_id)
    assert result["attempts"] == (1 if second_action == "budget" else 2)
    locations = [span["data"] for span in trace if span["step"] == "locate"]
    assert [item["focused"] for item in locations] == [False, True]
    assert locations[1]["timing"]["reused"] == 1
    assert result["base_sha"] == locations[1]["base_sha"]
    if second_action == "patch":
        assert result["status"] == "pending_approval"
    elif second_action == "clarify":
        assert result["status"] == "awaiting_input"
        assert result["clarification"] == "What should happen below the lower bound?"
        assert not any(span["step"] == "test" for span in trace)
    else:
        expected = {"search": "ContextActionPolicyViolation",
                    "budget": "MaxIterationLimit"}[second_action]
        assert result["status"] == "needs_human"
        assert result["stop"]["reason"] == expected
        assert not any(span["step"] == "test" for span in trace)
    assert not publisher.directory.exists()


def test_handoff_stale_fingerprint_and_persistent_approval(setup):
    workflow = workflow_for(setup)
    task_id = submit(setup, workflow)
    task = workflow.resume(task_id)
    assert task["status"] == "pending_approval"
    assert workflow.resume(task_id)["status"] == "pending_approval"
    assert not setup[2].directory.exists()

    restored = workflow_for(setup, ())
    with pytest.raises(AgentError, match="fingerprint changed"):
        restored.decide(task_id, "approve", "wrong", "reviewer")
    assert restored.decide(task_id, "approve", task["review_digest"], "reviewer")["status"] == "approved"
    assert not setup[2].directory.exists()
    assert restored.resume(task_id)["status"] == "pr_created"
    assert restored.resume(task_id)["status"] == "pr_created"
    assert len(list(setup[2].directory.iterdir())) == 1
    trace = restored.store.trace(task_id)
    assert [row["step"] for row in trace if not row["step"].startswith("tool.") and row["step"] != "queue"] == [
        "issue", "issue_resolved", "snapshot", "locate", "model", "test", "review", "publish_started", "publish"
    ]
    assert next(row["data"]["actor"] for row in trace if row["step"] == "review") == "reviewer"
    assert next(row["data"]["params"]["transport"] for row in trace
                if row["step"] == "tool.dispatch" and row["data"]["tool"] == "search_repository") == "mcp_stdio"


def test_rejection_retains_audit_without_publish(setup):
    workflow = workflow_for(setup)
    task_id = submit(setup, workflow)
    task = workflow.resume(task_id)
    rejected = workflow.decide(task_id, "reject", task["review_digest"], "reviewer", "no change")
    assert "candidate" not in rejected
    assert workflow.resume(task_id)["status"] == "rejected"
    assert not setup[2].directory.exists()
    assert any(span["data"].get("diff") for span in workflow.store.trace(task_id))


def test_two_retry_limit_and_exclusive_lock(setup):
    workflow = workflow_for(setup, ("failed", "timeout", "failed"))
    task_id = submit(setup, workflow)
    with workflow.store.lock(task_id), pytest.raises(AgentError, match="already running"):
        workflow.resume(task_id)
    task = workflow.resume(task_id)
    assert task["status"] == "needs_human"
    assert task["attempts"] == 3
    assert not setup[2].directory.exists()


def test_local_issue_can_be_reviewed_without_publication(setup):
    workflow = workflow_for(setup)
    task_id = submit(setup, workflow, "local")
    pending = workflow.resume(task_id)
    reviewed = workflow.decide(task_id, "approve", pending["review_digest"], "reviewer")
    assert reviewed["status"] == "reviewed"
    assert workflow.resume(task_id)["status"] == "reviewed"
    assert not setup[2].directory.exists()


def test_publication_restart_adopts_existing_receipt(setup):
    publisher = FixturePublisher(setup[2].directory, fail_once=True)
    workflow = workflow_for(setup, publisher=publisher)
    task_id = submit(setup, workflow)
    pending = workflow.resume(task_id)
    workflow.decide(task_id, "approve", pending["review_digest"], "reviewer")
    with pytest.raises(AgentError, match="simulated connection loss"):
        workflow.resume(task_id)
    assert workflow.store.get(task_id)["status"] == "publishing"
    resumed = workflow_for(setup, (), publisher=publisher).resume(task_id)
    assert resumed["status"] == "pr_created"
    assert len(list(publisher.directory.iterdir())) == 1


def test_approved_candidate_change_blocks_publication(setup):
    workflow = workflow_for(setup)
    task_id = submit(setup, workflow)
    pending = workflow.resume(task_id)
    task = workflow.decide(task_id, "approve", pending["review_digest"], "reviewer")
    task["candidate"]["reason"] = "different from the reviewed bundle"
    workflow.store.save(task, "injected_test_state", {})
    with pytest.raises(AgentError, match="exact candidate"):
        workflow.resume(task_id)
    assert not setup[2].directory.exists()


def test_issue_limits(setup):
    workflow = workflow_for(setup)
    with pytest.raises(PolicyError):
        workflow.submit({"title": "\n", "body": "empty"})


def test_tool_backoff_and_iteration_budget_survive_reopen(setup, monkeypatch):
    case, profile, publisher = setup

    class RateLimited(FixturePlanner):
        def propose(self, *args):
            raise APIError("synthetic", 429, retry_after=5)

    workflow = Workflow(profile, planner=RateLimited(case), runner=TestRunner(),
                        publisher=publisher, policy=ControlPolicy(max_iterations=6))
    task_id = submit(setup, workflow)
    paused = workflow.resume(task_id)
    assert paused["status"] == "located"
    assert paused["control"]["iterations"] == 5
    assert paused["attempts"] == 1
    trace = workflow.store.trace(task_id)
    assert trace[-1]["data"]["retry_after"] == 5

    restored = Workflow(profile, planner=RateLimited(case), runner=TestRunner(), publisher=publisher)
    monkeypatch.setattr("issue_agent.workflow.time.time", lambda: paused["retry_not_before"] - 1)
    assert restored.resume(task_id)["control"]["iterations"] == 5
    monkeypatch.setattr("issue_agent.workflow.time.time", lambda: paused["retry_not_before"] + 1)
    finished = restored.resume(task_id)
    assert finished["stop"]["reason"] == "MaxIterationLimit"
    assert finished["control"]["iterations"] == 6
    assert finished["attempts"] == 1
    assert not publisher.directory.exists()
