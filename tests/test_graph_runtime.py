import hashlib
import sqlite3
from contextlib import closing

import pytest
from langgraph.checkpoint.sqlite import SqliteSaver

from issue_agent import graph_runtime
from issue_agent.core import AgentError, Profile, Repository, search
from issue_agent.fixtures import CASES, FixturePlanner, FixturePublisher, fixture
from issue_agent.workflow import Workflow, review_digest


class Searcher:
    name = "fixture-search"

    def find(self, profile, revision, query, limit):
        files = Repository(profile.repo).snapshot(revision)
        return {"source": search(files, query, limit), "tests": []}


class Sandbox:
    name = "fixture-sandbox"

    def __init__(self, *, allow_test=True):
        self.allow_test = allow_test
        self.runs = 0

    def identify(self, profile):
        return "sha256:" + "1" * 64

    def run(self, profile, image, snapshot):
        assert self.allow_test, "recovery must not re-test an already verified candidate"
        self.runs += 1
        return {"sandbox": image, "archive_sha256": hashlib.sha256(snapshot).hexdigest(),
                "status": "passed", "output": "fixture passes", "duration_ms": 1}


@pytest.fixture
def graph_task(tmp_path):
    case = CASES[0]
    repo = tmp_path / "repo"
    fixture(case, repo)
    profile = Profile(repo, tmp_path / "state.sqlite3")
    publisher = FixturePublisher(tmp_path / "receipts")

    def workflow(*, allow_test=True):
        return Workflow(profile, planner=FixturePlanner(case), runner=Sandbox(allow_test=allow_test),
                        publisher=publisher, searcher=Searcher())

    task = workflow().submit(case.issue(), target="demo")
    return workflow, task["id"], profile.state, publisher.directory


def get_checkpoint(state, task_id):
    config = {"configurable": {"thread_id": task_id}}
    with closing(sqlite3.connect(state)) as connection:
        return SqliteSaver(connection).get_tuple(config)


def test_approval_interrupt_has_a_durable_minimal_checkpoint(graph_task):
    start, task_id, state, receipts = graph_task
    before = start()
    pending = before.resume(task_id)
    assert pending["status"] == "pending_approval"
    assert before.runner.runs == 1

    checkpoint = get_checkpoint(state, task_id)
    assert checkpoint is not None
    interrupts = [value for _, channel, value in checkpoint.pending_writes if channel == "__interrupt__"]
    assert interrupts
    values = checkpoint.checkpoint["channel_values"]
    assert not {"issue", "candidate", "test", "files", "profile", "feedback"}.intersection(values)
    with closing(sqlite3.connect(state)) as connection:
        for table in ("checkpoints", "writes"):
            rows = repr(connection.execute(f"SELECT * FROM {table}").fetchall())
            assert "fixture passes" not in rows
            assert "def clamp" not in rows

    reopened = start(allow_test=False)
    assert reopened.resume(task_id)["status"] == "pending_approval"
    with pytest.raises(AgentError, match="fingerprint changed"):
        reopened.decide(task_id, "approve", "stale", "reviewer")
    approved = reopened.decide(task_id, "approve", pending["review_digest"], "reviewer")
    assert approved["status"] == "approved"
    assert not receipts.exists()
    assert get_checkpoint(state, task_id).config != checkpoint.config
    assert reopened.resume(task_id)["status"] == "pr_created"
    assert reopened.resume(task_id)["status"] == "pr_created"
    assert len(list(receipts.iterdir())) == 1


def test_reopen_reconciles_business_commit_that_precedes_checkpoint(graph_task, monkeypatch):
    start, task_id, _, receipts = graph_task
    original = start()
    test_candidate = original.test

    def interrupted(task, files, started):
        test_candidate(task, files, started)
        raise RuntimeError("crash after verified candidate is committed")

    monkeypatch.setattr(original, "test", interrupted)
    with pytest.raises(RuntimeError, match="crash"):
        original.resume(task_id)
    pending = original.store.get(task_id)
    assert pending["status"] == "pending_approval"
    reopened = start(allow_test=False)
    assert reopened.resume(task_id)["status"] == "pending_approval"
    reopened.decide(task_id, "approve", pending["review_digest"], "reviewer")
    assert reopened.resume(task_id)["status"] == "pr_created"
    assert len(list(receipts.iterdir())) == 1


def test_legacy_approved_row_can_publish_without_an_existing_checkpoint(graph_task):
    start, task_id, state, receipts = graph_task
    issued = start()
    pending = issued.resume(task_id)
    approved = issued.decide(task_id, "approve", pending["review_digest"], "reviewer")
    # Restore the old binding schema and re-create the valid legacy fingerprint.
    approved["profile"].pop("retrieval_mode")
    approved["profile"].pop("embedding_model")
    approved["review_digest"] = review_digest(approved)
    approved["approval"]["digest"] = approved["review_digest"]
    issued.store.save(approved, "legacy_fixture", {})
    with closing(sqlite3.connect(state)) as connection:
        SqliteSaver(connection).delete_thread(task_id)
    assert get_checkpoint(state, task_id) is None
    assert start(allow_test=False).resume(task_id)["status"] == "pr_created"
    assert len(list(receipts.iterdir())) == 1


def test_reopen_after_intake_commit_uses_the_pinned_base(graph_task, monkeypatch):
    start, task_id, _, _ = graph_task
    original = start()
    intake = original.intake

    def fail_after_intake(task):
        intake(task)
        raise RuntimeError("crash after intake commits")

    monkeypatch.setattr(original, "intake", fail_after_intake)
    with pytest.raises(RuntimeError, match="crash"):
        original.resume(task_id)
    submitted = original.store.get(task_id)
    assert submitted["status"] == "submitted"
    reopened = start()
    pending = reopened.resume(task_id)
    assert pending["status"] == "pending_approval"
    assert pending["base_sha"] == submitted["base_sha"]
    assert sum(row["step"] == "issue_resolved" for row in reopened.store.trace(task_id)) == 1


def test_reopen_delivers_a_decision_committed_before_graph_resume(graph_task, monkeypatch):
    start, task_id, state, receipts = graph_task
    original = start()
    pending = original.resume(task_id)
    interrupted = get_checkpoint(state, task_id)

    def fail_advance(*args, **kwargs):
        raise RuntimeError("crash after approval is committed")

    with monkeypatch.context() as fault:
        fault.setattr(graph_runtime, "advance", fail_advance)
        with pytest.raises(RuntimeError, match="crash"):
            original.decide(task_id, "approve", pending["review_digest"], "reviewer")
    assert original.store.get(task_id)["status"] == "approved"
    assert interrupted.config == get_checkpoint(state, task_id).config
    assert not receipts.exists()
    reopened = start(allow_test=False)
    assert reopened.resume(task_id)["status"] == "pr_created"
    assert reopened.resume(task_id)["status"] == "pr_created"
    assert len(list(receipts.iterdir())) == 1
