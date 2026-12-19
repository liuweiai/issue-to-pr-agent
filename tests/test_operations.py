from concurrent.futures import ThreadPoolExecutor
import time

import pytest

from issue_agent.core import AgentError, Profile
from issue_agent.fixtures import CASES, FixturePlanner, FixturePublisher, fixture
from issue_agent.review_web import task_view
from issue_agent.workflow import Workflow
from test_graph_runtime import Sandbox, Searcher, get_checkpoint

URL = "https://github.com/team/project/issues/7"


class Ask(FixturePlanner):
    def propose_action(self, profile, issue, context, attempt, feedback, search_available):
        if attempt < 3:
            return {"action": "clarify", "reason": "Which bound?"}, {}
        assert [pair["answer"] for pair in issue["maintainer_answers"]] == ["Lower", "Inclusive"]
        return self.propose(profile, issue, context, attempt, feedback)


@pytest.fixture
def make(tmp_path):
    repo = tmp_path / "repo"
    fixture(CASES[0], repo)
    profile = Profile(repo, tmp_path / "test.sqlite3", github="team/project")

    def build(planner=FixturePlanner, runner=None, **kwargs):
        return Workflow(profile, planner=planner(CASES[0]), runner=runner or Sandbox(), searcher=Searcher(),
                        publisher=FixturePublisher(tmp_path / "receipts"), **kwargs)
    return build


def test_same_issue_has_one_active_task_even_under_concurrent_submission(make):
    app = make()
    with ThreadPoolExecutor(max_workers=4) as pool:
        tasks = list(pool.map(app.submit_github, [URL, URL.replace("team", "Team") + "/", URL, URL]))
    assert len({t["id"] for t in tasks}) == 1
    assert len(app.store.list()) == 1
    with pytest.raises(AgentError):
        app.submit_github(URL, repro={"module": "foo", "function": "f", "expected": 1})
    app.cancel(tasks[0]["id"], "tester")
    assert app.submit_github(URL)["id"] != tasks[0]["id"]


def test_wrong_repo_does_not_enter_queue(make):
    app = make()
    with pytest.raises(AgentError):
        app.submit_github(URL.replace("team", "evil"))
    with pytest.raises(AgentError):
        app.submit({**CASES[0].issue(), "number": 8}, target="github", issue_url=URL)
    assert not app.store.list()


def test_clarification_survives_reopens_and_never_refills_budget(make):
    app = make(Ask)
    tid = app.submit(CASES[0].issue())["id"]
    first = app.resume(tid)
    assert first["status"] == "awaiting_input"
    assert any(channel == "__interrupt__" for _, channel, _ in get_checkpoint(app.profile.state, tid).pending_writes)
    assert 'name="answer"' in task_view(first, app.store.trace(tid), "csrf")
    q = first["question_id"]
    with pytest.raises(AgentError):
        app.answer(tid, q, " ", "maintainer")
    make(Ask).answer(tid, q, "Lower", "maintainer")
    second = make(Ask).resume(tid)
    assert second["status"] == "awaiting_input" and second["question_id"] != q
    with pytest.raises(AgentError):
        app.answer(tid, q, "stale", "maintainer")
    app.answer(tid, second["question_id"], "Inclusive", "maintainer")
    done = make(Ask).resume(tid)
    assert done["status"] == "pending_approval"
    assert done["attempts"] == 3 and done["base_sha"] == first["base_sha"]
    assert done["control"]["iterations"] > second["control"]["iterations"]
    assert len([s for s in app.store.trace(tid) if s["step"] == "answer"]) == 2
    done["answers"][0]["answer"] = "edited"
    app.store.save(done, "tamper", {})
    with pytest.raises(AgentError, match="fingerprint"):
        app.decide(tid, "approve", done["review_digest"], "operator")


def test_cancellation_during_tool_prevents_further_calls(make):
    class Cancel(Sandbox):
        def run(self, *args):
            make().cancel(tid, "alice")
            return super().run(*args)
    app = make(runner=Cancel())
    tid = app.submit(CASES[0].issue())["id"]
    task = app.resume(tid)
    assert task["status"] == "cancelled" and "candidate" not in task
    assert app.resume(tid)["status"] == "cancelled"
    assert app.store.trace(tid)[-1]["step"] == "cancel"


def test_queue_admits_at_most_limit_and_recovers_abandoned_lease(make):
    app = make()
    ids = [app.submit(CASES[i].issue(), enqueue=True)["id"] for i in (0, 1)]
    now = time.time()
    first = app.store.claim(1, 300, now)
    assert first["task_id"] == ids[0]
    assert make().store.claim(1, 300, now + 1) is None
    retry = make().store.claim(1, 300, now + 100)
    assert retry["task_id"] == ids[0] and retry["lease"] != first["lease"]
    app.store.finish(first)
    assert app.store.claim(1, 300, now + 101) is None
    app.store.finish(retry)
    assert app.store.claim(1, 300, now + 101)["task_id"] == ids[1]


def test_queue_timeout_stops_before_taking_model_budget(make):
    app = make()
    tid = app.submit(CASES[0].issue(), enqueue=True)["id"]
    job = app.store.claim(1, 30, time.time())
    result = app.resume(tid, deadline=time.time() - 1)
    assert job["task_id"] == tid and result["status"] == "needs_human"
    assert result["stop"]["reason"] == "ExecutionTimeout" and result["attempts"] == 0


def test_closing_waiting_task_invalidates_review(make):
    app = make()
    task = app.resume(app.submit(CASES[0].issue())["id"])
    assert app.cancel(task["id"], "user")["status"] == "cancelled"
    with pytest.raises(AgentError):
        app.decide(task["id"], "approve", task["review_digest"], "operator")


def test_racing_cancellation_and_review_have_one_winner(make, monkeypatch):
    app = make()
    task = app.resume(app.submit(CASES[0].issue(), target="demo")["id"])
    store = app.store
    save = store.save

    def cancel_after_validation(task, step, *args, **kwargs):
        if step == "review":
            make().cancel(task["id"], "other")
        return save(task, step, *args, **kwargs)

    monkeypatch.setattr(store, "save", cancel_after_validation)
    with pytest.raises(AgentError, match="cancel"):
        app.decide(task["id"], "approve", task["review_digest"], "owner", enqueue=True)
    assert app.resume(task["id"])["status"] == "cancelled"
    assert not store.job(task["id"])
    assert "approval" not in store.get(task["id"])
    assert all(s["step"] != "review" for s in store.trace(task["id"]))


def test_late_cancel_cannot_write_after_decision(make):
    app = make()
    task = app.resume(app.submit(CASES[0].issue(), target="demo")["id"])
    app.decide(task["id"], "approve", task["review_digest"], "owner")
    with pytest.raises(AgentError):
        app.store.request_cancel(task["id"], "other")
    assert not app.store.cancellation(task["id"])


def test_duplicate_submission_queues_an_idle_task_and_never_replaces_a_lease(make):
    app = make()
    tid = app.submit_github(URL)["id"]
    assert not app.store.job(tid)
    assert app.submit_github(URL, enqueue=True)["id"] == tid
    job = app.store.claim(1, 120, time.time())
    assert job and job["task_id"] == tid
    app.submit_github(URL, enqueue=True)
    assert app.store.job(tid) == job


def test_final_clarification_cannot_leave_an_unanswerable_prompt(make):
    class Endless(Ask):
        def propose_action(self, *args):
            return {"action": "clarify", "reason": "one more detail?"}, {}
    app = make(Endless)
    task = app.resume(app.submit(CASES[0].issue())["id"])
    for i in range(2):
        app.answer(task["id"], task["question_id"], str(i), "operator")
        task = app.resume(task["id"])
    assert task["status"] == "needs_human" and task["stop"]["reason"] == "ModelAttemptLimit"
    assert "question_id" not in task and "clarification" not in task
    assert "ModelAttemptLimit" in task_view(task, [], "csrf")


def test_queue_backpressure_does_not_consume_delivery_or_block_duplicates(make, monkeypatch):
    import issue_agent.store as storage
    app = make()
    monkeypatch.setattr(storage, "MAX_INTAKE_JOBS", 1, raising=False)
    tid = app.submit_github(URL, enqueue=True, delivery="one")["id"]
    assert app.submit_github(URL, enqueue=True, delivery="one-more")["id"] == tid
    with pytest.raises(AgentError, match="queue"):
        app.submit_github(URL+"1", enqueue=True, delivery="retry")
    assert len(app.store.list()) == 1
    app.cancel(tid, "owner")
    new = app.submit_github(URL+"1", enqueue=True, delivery="retry")
    assert app.store.job(new["id"])


def test_admission_migration_uses_existing_task_without_starting_it(make):
    app = make()
    recorded = app.submit_github(URL)
    with app.store.connection() as db:
        db.execute("DROP TABLE admissions")
    restored = make()
    assert restored.submit_github(URL)["id"] == recorded["id"]
    assert restored.store.job(recorded["id"]) is None
    assert len(restored.store.trace(recorded["id"])) == 1


def test_backoff_that_exceeds_worker_timeout_wakes_at_deadline(make):
    app = make()
    tid = app.submit(CASES[0].issue(), enqueue=True)["id"]
    job = app.store.claim(1, 30, time.time())
    app.store.finish(job, retry_at=job["deadline"]+3600)
    assert app.store.job(tid)["due"] == job["deadline"]
    replacement = app.store.claim(1, 30, job["deadline"]+1)
    assert replacement["deadline"] == job["deadline"]
    app.store.finish(replacement, error="operator attention")
    app.store.enqueue(tid)
    assert app.store.job(tid)["deadline"] == job["deadline"]


def test_legacy_database_and_new_task_can_share_one_worker(make):
    from issue_agent.service import Worker
    app = make()
    tid = app.submit(CASES[0].issue(), enqueue=True)["id"]
    job = app.store.claim(1, 60, time.time())
    assert app.resume(tid)["status"] == "pending_approval"
    app.store.finish(job, error="late failure")
    assert app.store.job(tid) is None
    assert not Worker(make()).once()
