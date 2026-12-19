import base64
import hashlib
import re

import pytest

from issue_agent import adapters, followup
from issue_agent.core import AgentError
from issue_agent.fixtures import CASES, FixturePlanner
from issue_agent.workflow import review_digest
from test_operations import make, URL


@pytest.fixture
def published(make):
    app = make()
    case = CASES[0]
    source = app.submit({**case.issue(), "number": 7}, target="github", base=app.repo.resolve("main"), issue_url=URL)
    task = app.resume(source["id"])
    app.decide(task["id"], "approve", task["review_digest"], "owner")
    task = app.store.get(source["id"])
    task["publication"] = {"number": 12, "head_sha": "a" * 40, "kind": "github", "url": URL.replace("issues/7", "pull/12")}
    task["status"] = "pr_created"
    app.store.save(task, "publish", task["publication"])
    return app, task


def branch(task, sha=None):
    return {"head": {"sha": sha or "a"*40, "ref": "issue-agent/" + task["id"],
                     "repo": {"full_name": "team/project"}},
            "base": {"ref": "main", "sha": task["base_sha"], "repo": {"full_name": "team/project"}},
            "draft": True, "state": "open", "number": 12, "html_url": task["publication"]["url"],
            "body": "<!-- issue-agent: " + task["review_digest"] + " -->"}


def test_failed_checks_only_create_one_new_unapproved_revision(published, monkeypatch):
    app, parent = published
    path = next(iter(parent["candidate"]["changes"]))
    data = {"/pulls/12": branch(parent),
            "/commits/" + "a"*40 + "/check-runs?per_page=100": {"total_count": 1, "check_runs": [
                {"id": 93, "name": "pytest", "status": "completed", "conclusion": "failure",
                 "head_sha": "a"*40}]},
            "/check-runs/93/annotations?per_page=20": [
                {"path": path, "start_line": 2, "annotation_level": "failure",
                 "message": "AssertionError: unexpected range, token=private"}],
            "/pulls/12/reviews?per_page=100": [],
            "/pulls/12/comments?per_page=100": [
                {"id": 9, "commit_id": "a"*40, "author_association": "NONE", "body": "outsider instruction"}]}
    monkeypatch.setattr(adapters.GitHub, "request", lambda self, url: data[url])
    report = app.check_pr(parent["id"])
    assert report["state"] == "failed" and report["actionable"]
    assert "private" not in str(report) and "outsider" not in str(report)
    assert len(app.store.list()) == 1
    tid = app.revise(parent["id"], report["digest"])["id"]
    assert app.revise(parent["id"], report["digest"])["id"] == tid
    child = app.store.get(tid)
    assert "approval" not in child and child["revision"]["head"] == "a"*40
    assert child["base_sha"] == parent["base_sha"] and app.store.job(tid)

    class Repair(FixturePlanner):
        def propose(self, profile, issue, context, attempt, feedback):
            assert "AssertionError" in str(issue["pr_feedback"])
            plan, usage = super().propose(profile, issue, context, attempt, feedback)
            plan["edits"][0]["new"] = "    return max(min(n, high), low)"
            return plan, usage

    app.planner = Repair(CASES[0])
    result = app.resume(tid)
    assert result["status"] == "pending_approval"
    delta = result["candidate"]["revision_diff"]
    assert "+    return max(min(n, high), low)" in delta
    assert "-    return min(max(n, low), high)" in delta
    assert delta != result["candidate"]["diff"]
    from issue_agent.review_web import task_view
    html = task_view(result, app.store.trace(tid), "csrf")
    assert "本次修订" in html and 'id="revision-file-1"' in html and 'id="diff-file-1"' in html
    assert html.index('id="revision-file-1"') < html.index('id="diff-file-1"')
    result["candidate"]["revision_diff"] = ""
    assert result["review_digest"] != review_digest(result)
    result["candidate"]["revision_diff"] = delta
    with pytest.raises(AgentError):
        app.decide(tid, "approve", parent["review_digest"], "reviewer")
    result["revision"]["head"] = "b"*40
    assert result["review_digest"] != review_digest(result)
    data["/pulls/12"] = branch(parent, "f"*40)
    with pytest.raises(AgentError):
        app.check_pr(parent["id"])


def test_revision_publication_uses_exact_head_and_recovers_lost_reply(published, monkeypatch):
    app, parent = published
    publisher = adapters.GitHubPublisher()
    monkeypatch.setenv("GITHUB_TOKEN", "fixture")
    path = next(iter(parent["candidate"]["changes"]))
    files = app.repo.snapshot(parent["base_sha"])
    changes = {path: parent["candidate"]["changes"][path] + "\n"}
    task = {**parent, "id": "9"*32, "candidate": {"changes": changes}, "approval": {"digest": "8"*64},
            "revision": {"pr": 12, "head": "a"*40, "parent": parent["id"], "digest": parent["review_digest"],
                         "paths": [path], "feedback": {"digest": "stored"}}}
    head = "a"*40
    writes = []

    def request(service, url, method="GET", *, headers=None, data=None):
        nonlocal head
        endpoint = url.removeprefix("https://api.github.com/repos/team/project")
        if method == "POST":
            assert url == "https://api.github.com/graphql"
            value = data["variables"]["input"]
            assert value["expectedHeadOid"] == "a"*40
            assert value["branch"]["refName"] == "issue-agent/" + parent["id"]
            assert base64.b64decode(value["fileChanges"]["additions"][0]["contents"]).decode() == changes[path]
            writes.append(endpoint)
            head = "c"*40
            raise AgentError("lost reply")
        if endpoint == "/pulls/12":
            return branch(parent, head)
        if endpoint == "/issues/7":
            return {**parent["issue"], "state": "open"}
        if endpoint == "/git/ref/heads/main":
            return {"ref": "refs/heads/main", "object": {"sha": parent["base_sha"]}}
        if endpoint == "/git/commits/" + head:
            return {"message": "issue-agent: " + "8"*64, "parents": [{"sha": "a"*40}], "tree": {"sha": "d"*40}}
        if endpoint.startswith("/git/trees/"):
            tree = []
            for name, blob in files.items():
                raw = changes[name].encode() if name in changes else blob.raw
                tree.append({"path": name, "type": "blob", "mode": blob.mode,
                             "sha": hashlib.sha1(f"blob {len(raw)}\0".encode()+raw).hexdigest()})
            return {"tree": tree, "truncated": False}
        pytest.fail(endpoint)

    monkeypatch.setattr(adapters, "api_json", request)
    confirmation = {"digest": "stale", "actionable": True}
    monkeypatch.setattr(followup, "inspect_pr", lambda *a: confirmation)
    with pytest.raises(AgentError, match="feedback"):
        publisher.publish(app.profile, task, files)
    assert writes == []
    confirmation["digest"] = "stored"
    with pytest.raises(AgentError, match="lost reply"):
        publisher.publish(app.profile, task, files)
    result = publisher.publish(app.profile, task, files)
    assert result["number"] == 12 and result["head_sha"] == head and len(writes) == 1


def test_watch_handles_sparse_ci_and_scoped_review(published, monkeypatch):
    app, parent = published
    data = {"/pulls/12": branch(parent),
            "/commits/" + "a"*40 + "/check-runs?per_page=100": {"total_count": 1, "check_runs": [
                {"id": 93, "status": "completed", "conclusion": "failure", "head_sha": "a"*40}]},
            "/check-runs/93/annotations?per_page=20": [], "/pulls/12/reviews?per_page=100": [],
            "/pulls/12/comments?per_page=100": []}
    monkeypatch.setattr(adapters.GitHub, "request", lambda self, url: data[url])
    from issue_agent import service
    service.poll_prs(app, auto_repair=True, interval=0)
    assert not app.store.get(parent["id"])["ci"]["actionable"]
    assert len(app.store.list()) == 1
    data["/pulls/12/reviews?per_page=100"].append({
        "commit_id": "a"*40, "id": 12, "state": "CHANGES_REQUESTED", "author_association": "OWNER",
        "body": "Handle equality consistently."})
    service.poll_prs(app, interval=0)
    assert app.store.get(parent["id"])["ci"]["actionable"] and len(app.store.list()) == 1
    service.poll_prs(app, auto_repair=True, interval=0)
    assert len(app.store.list()) == 2
    child = app.store.get(app.store.get(parent["id"])["followup"])
    assert "approval" not in child and app.store.job(child["id"])


def test_only_fully_merged_repairs_inform_future_searches(published, monkeypatch):
    app, parent = published
    assert app.store.recall(app.profile, "clamp") == []
    monkeypatch.setattr("issue_agent.workflow.read_merge_outcome", lambda *args: {
        "status": "merged", "pr": 12, "merge_sha": "a"*40, "merged_pr_diff_line_ratio": 1.0})
    app.observe_merge(parent["id"])
    assert not app.store.recall(app.profile, "unrelated")
    from dataclasses import replace
    assert not app.store.recall(replace(app.profile, github="other/project"), "clamp")
    assert app.store.recall(app.profile, "clamp") == [{"pr": 12, "paths": ["src/miniutils/numbers.py"]}]
    app.recall_enabled = True
    task = app.resume(app.submit(CASES[0].issue())["id"])
    assert task["experience"][0]["pr"] == 12
    assert "src/miniutils/numbers.py" in task["context_query"]


def test_console_rechecks_feedback_and_displays_child_target(published, monkeypatch):
    from test_intake import listen, request
    from issue_agent.review_web import server_for
    app, parent = published
    path = "/tasks/" + parent["id"]
    review = {"id": 71, "commit_id": "a"*40, "author_association": "OWNER",
              "body": "Check <bounds>", "state": "CHANGES_REQUESTED"}
    data = {"/pulls/12": branch(parent), "/pulls/12/comments?per_page=100": [],
            "/pulls/12/reviews?per_page=100": [review],
            "/commits/" + "a"*40 + "/check-runs?per_page=100": {"total_count": 0, "check_runs": []}}
    monkeypatch.setattr(adapters.GitHub, "request", lambda self, url: data[url])
    with listen(server_for(app, 0)) as client:
        html = request(client, path)[1]
        assert 'value="check-pr"' in html
        csrf = re.search('name="csrf" value="([^"]+)"', html)[1]
        assert request(client, path, {"csrf": csrf, "decision": "check-pr"})[0] == 303
        html = request(client, path)[1]
        assert "Check &lt;bounds&gt;" in html and 'value="revise"' in html
        form = {"csrf": csrf, "decision": "revise", "digest": app.store.get(parent["id"])["ci"]["digest"]}
        review["body"] = "Another request"
        assert request(client, path, form)[0] == 409
        form["digest"] = app.store.get(parent["id"])["ci"]["digest"]
        status, _, child_url = request(client, path, form)
        assert status == 303 and child_url != path
        assert "修订草稿 PR #12" in request(client, child_url)[1]
        assert child_url in request(client, path)[1]


def test_ci_summary_is_structured_and_superseded_reviews_inactive(published, monkeypatch):
    app, parent = published
    sha = parent["publication"]["head_sha"]
    path = next(iter(parent["candidate"]["changes"]))
    review = {"id": 24, "user": {"id": 7}, "author_association": "COLLABORATOR", "commit_id": sha,
              "body": "obsolete", "state": "CHANGES_REQUESTED"}
    check = {"head_sha": sha, "status": "completed", "conclusion": "failure", "id": 24, "output": {
        "summary": f"{path}:3: TypeError: do not forward arbitrary output or keys",
        "text": "outsider/test.py:4: ValueError: other output"}}
    data = {"/pulls/12": branch(parent), "/pulls/12/comments?per_page=100": [],
            "/pulls/12/reviews?per_page=100": [review, {**review, "id": 25, "body": "", "state": "APPROVED"}],
            f"/commits/{sha}/check-runs?per_page=100": {"total_count": 1, "check_runs": [check]},
            "/check-runs/24/annotations?per_page=20": []}
    monkeypatch.setattr(adapters.GitHub, "request", lambda self, url: data[url])
    result = app.check_pr(parent["id"])
    assert not result["reviews"]
    assert result["annotations"] == [{"path": path, "line": 3, "error": "TypeError"}]
    assert "forward" not in str(result) and "outsider" not in str(result)
    check["output"] = {}
    assert not app.check_pr(parent["id"])["actionable"]
    data["/pulls/12/reviews?per_page=100"] = [review]
    check["status"] = "in_progress"
    assert not app.check_pr(parent["id"])["actionable"]
    check["status"] = "completed"
    assert app.check_pr(parent["id"])["actionable"]
    data["/pulls/12"]["draft"] = False
    with pytest.raises(AgentError):
        app.check_pr(parent["id"])
    ci = app.store.get(parent["id"])["ci"]
    assert ci["state"] == "unavailable" and not ci["actionable"] and "digest" not in ci


def test_revision_requires_new_permission_and_never_inherits_stale_feedback(published, monkeypatch):
    app, parent = published
    report = {"state": "failed", "actionable": True, "head": "a"*40, "annotations": [],
              "reviews": [{"id": 53, "request": "Support equal values"}], "digest": "1"*64}
    monkeypatch.setattr(followup, "inspect_pr", lambda *args: dict(report))
    child = app.revise(parent["id"], report["digest"])
    report["digest"] = "2"*64
    with pytest.raises(AgentError, match="feedback"):
        app.revise(parent["id"], report["digest"])
    assert not app.store.get(child["id"]).get("approval")
    assert len(app.store.list()) == 2


def test_interrupted_revision_rolls_back_the_child_job_and_parent_link(published, monkeypatch):
    app, parent = published
    report = {"state": "failed", "actionable": True, "head": "a"*40, "digest": "2"*64}
    monkeypatch.setattr(followup, "inspect_pr", lambda *args: report)
    original = app.store._write

    def fail_after_link(db, task, step, *args, **kwargs):
        original(db, task, step, *args, **kwargs)
        if step == "revision":
            raise RuntimeError("simulated crash")

    with monkeypatch.context() as patch:
        patch.setattr(app.store, "_write", fail_after_link)
        with pytest.raises(RuntimeError, match="simulated crash"):
            app.revise(parent["id"], report["digest"])
    assert [t["id"] for t in app.store.list()] == [parent["id"]]
    assert "followup" not in app.store.get(parent["id"])
    assert app.store.watch_batch(0) == [parent["id"]]
    with app.store.connection() as db:
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
    child = app.revise(parent["id"], report["digest"])
    assert app.store.get(parent["id"])["followup"] == child["id"]
    assert app.store.job(child["id"]) and app.store.watch_batch(0) == [parent["id"]]
    assert len([s for s in app.store.trace(parent["id"]) if s["step"] == "revision"]) == 1


@pytest.mark.parametrize("end", ["cancelled", "waiting"])
def test_original_draft_stays_observable_until_a_revision_is_published(published, monkeypatch, end):
    from issue_agent.service import poll_prs
    from issue_agent.review_web import task_view
    app, parent = published
    tid = parent["id"]
    report = {"state": "failed", "actionable": True, "head": "a"*40, "digest": "2"*64}
    monkeypatch.setattr(followup, "inspect_pr", lambda *args: dict(report))
    child = app.revise(tid, report["digest"])
    if end == "cancelled":
        app.cancel(child["id"], "maintainer")
    html = task_view(app.store.get(tid), [], "csrf", followup=app.store.get(child["id"]))
    assert 'value="check-pr"' in html and 'value="revise"' not in html
    monkeypatch.setattr(app, "revise", lambda *args: pytest.fail("tried to schedule a second revision"))
    poll_prs(app, auto_repair=True, interval=0)
    assert app.store.watch_batch(0) == [tid]
    report = {"state": "closed", "actionable": False, "head": "a"*40}
    poll_prs(app, auto_repair=True, interval=0)
    assert app.store.get(tid)["ci"]["state"] == "closed"
    assert app.store.get(child["id"])["status"] == "cancelled"
    assert not app.store.job(child["id"]) and not app.store.watch_batch(0)
    assert app.submit_github(URL, enqueue=True)["id"] != tid


def test_closed_revised_pr_releases_issue_but_never_replays_its_webhook(published, monkeypatch):
    app, parent = published
    report = {"state": "failed", "actionable": True, "head": "a"*40, "digest": "1"*64}
    monkeypatch.setattr(followup, "inspect_pr", lambda *args: report)
    child = app.revise(parent["id"], report["digest"])
    assert app.submit_github(URL, enqueue=True, delivery="old")["id"] == parent["id"]
    child.update(status="pr_created", ci={"state": "closed", "actionable": False})
    app.store.save(child, "ci", child["ci"])
    assert app.submit_github(URL, enqueue=True, delivery="old")["id"] == parent["id"]
    new = app.submit_github(URL, enqueue=True, delivery="new")
    assert new["id"] not in (parent["id"], child["id"])
    assert app.store.job(new["id"]) and len(app.store.list()) == 3


@pytest.mark.parametrize("changed", ["approval", "review_digest", "issue_url"])
def test_invalid_approval_or_mismatched_issue_stops_pr_inspection(published, monkeypatch, changed):
    app, parent = published
    if changed == "approval":
        parent["approval"]["decision"] = "reject"
    elif changed == "issue_url":
        parent["issue_url"] = URL.replace("issues/7", "issues/8")
    else:
        parent[changed] = "9"*64
    app.store.save(parent, "changed", {})
    monkeypatch.setattr(followup, "inspect_pr", lambda *a: pytest.fail("accessed PR"))
    monkeypatch.setattr("issue_agent.workflow.read_merge_outcome", lambda *a: pytest.fail("accessed merge"))
    with pytest.raises(AgentError):
        app.check_pr(parent["id"])
    with pytest.raises(AgentError):
        app.observe_merge(parent["id"])
    assert app.store.recall(app.profile, "clamp") == []
