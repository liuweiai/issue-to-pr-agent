"""Full local acceptance path. Only model proposals and GitHub HTTP are simulated."""
import base64
import hashlib

import pytest

from issue_agent import adapters
from issue_agent.core import Profile
from issue_agent.fixtures import CASES, CLAMP, FixturePlanner, fixture
from issue_agent.service import Worker, poll_prs
from issue_agent.workflow import Workflow
from test_eval import sandbox


class BoundsPlanner(FixturePlanner):
    def propose_action(self, profile, issue, context, attempt, feedback, search_available):
        if not issue.get("maintainer_answers"):
            return {"action": "clarify", "reason": "Are bounds inclusive?"}, {}
        assert issue["maintainer_answers"][0]["answer"] == "yes"
        plan, usage = self.propose(profile, issue, context, attempt, feedback)
        if issue.get("pr_feedback"):
            assert issue["pr_feedback"]["reviews"][0]["request"] == "Use explicit comparisons"
            plan["edits"] = [CLAMP.edit("    return low if n < low else high if n > high else n")]
        return plan, usage


@pytest.mark.docker
def test_issue_clarification_reproduction_draft_feedback_and_second_review(sandbox, monkeypatch, tmp_path):
    fixture(CASES[0], tmp_path/"repo")
    repo = "team/project"
    profile = Profile(tmp_path/"repo", tmp_path/"queue.sqlite3", github=repo)
    monkeypatch.setenv("GITHUB_READ_TOKEN", "test-reader")
    monkeypatch.setenv("GITHUB_TOKEN", "test-writer")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)

    def reopen():
        return Workflow(profile, planner=BoundsPlanner(CASES[0]))

    app = reopen()
    base = app.repo.resolve("main")
    files = app.repo.snapshot(base)
    branch, pr, writes, revised = {}, {}, [], {}
    first, second = "1"*40, "2"*40

    def transport(service, url, method="GET", *, headers=None, data=None):
        assert service == "GitHub"
        path = url.removeprefix("https://api.github.com/repos/" + repo)
        if method != "GET":
            assert method == "POST" and headers["Authorization"] == "Bearer test-writer"
            writes.append(path)
        if path == "/issues/7":
            return {**CASES[0].issue(), "number": 7, "state": "open"}
        if path == "/git/ref/heads/main":
            return {"ref": "refs/heads/main", "object": {"sha": base}}
        if path.startswith("/git/ref/heads/issue-agent/"):
            if not branch:
                raise adapters.APIError("GitHub", 404)
            return {"ref": "refs/heads/" + branch["ref"], "object": {"sha": branch["sha"]}}
        if path.startswith("/pulls?"):
            return [pr] if pr else []
        if path == "/git/commits/" + base:
            return {"tree": {"sha": "3"*40}}
        if path == "/git/blobs":
            return {"sha": "4"*40}
        if path == "/git/trees":
            return {"sha": "5"*40}
        if path == "/git/commits":
            assert data["parents"] == [base]
            return {"sha": first}
        if path == "/git/refs":
            branch.update(ref=data["ref"].removeprefix("refs/heads/"), sha=first, repo={"full_name": repo})
            return {}
        if path == "/pulls":
            assert data["draft"] and data["head"] == branch["ref"]
            pr.update(number=8, head=branch, state="open", draft=True, body=data["body"],
                      base={"ref": "main", "sha": base, "repo": {"full_name": repo}},
                      html_url="https://github.com/team/project/pull/8")
        if path in ("/pulls", "/pulls/8"):
            return pr
        if path.startswith("/commits/") and path.endswith("/check-runs?per_page=100"):
            return {"total_count": 0, "check_runs": []}
        if path == "/pulls/8/comments?per_page=100":
            return []
        if path == "/pulls/8/reviews?per_page=100":
            return [{"id": 90, "commit_id": first, "state": "CHANGES_REQUESTED",
                     "author_association": "OWNER", "body": "Use explicit comparisons"}]
        if url == "https://api.github.com/graphql":
            change = data["variables"]["input"]
            assert change["expectedHeadOid"] == first == branch["sha"]
            assert change["branch"]["refName"] == branch["ref"]
            for entry in change["fileChanges"]["additions"]:
                revised[entry["path"]] = base64.b64decode(entry["contents"])
            revised["message"] = change["message"]["body"]
            branch["sha"] = second
            return {"data": {"createCommitOnBranch": {"commit": {"oid": second}}}}
        if path == "/git/commits/" + second:
            return {"message": revised["message"], "parents": [{"sha": first}], "tree": {"sha": "6"*40}}
        if path == "/git/trees/" + "6"*40 + "?recursive=1":
            tree = []
            for name, blob in files.items():
                raw = revised.get(name, blob.raw)
                oid = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
                tree.append({"type": "blob", "path": name, "mode": blob.mode, "sha": oid})
            return {"tree": tree, "truncated": False}
        pytest.fail(f"unexpected API path {path}")

    monkeypatch.setattr(adapters, "api_json", transport)
    spec = {"module": "miniutils.numbers", "function": "clamp", "args": [-8, 0, 4], "expected": 0}
    tid = app.submit_github("https://github.com/team/project/issues/7", repro=spec, enqueue=True)["id"]
    assert Worker(reopen()).once()
    question = app.store.get(tid)
    assert question["status"] == "awaiting_input" and writes == []
    app.answer(tid, question["question_id"], "yes", "local-reviewer", enqueue=True)
    assert Worker(reopen()).once()
    ready = app.store.get(tid)
    assert ready["status"] == "pending_approval" and writes == []
    assert ready["issue_check"]["baseline"]["actual"] == -8
    assert ready["issue_check"]["candidate"]["actual"] == 0
    app.decide(tid, "approve", ready["review_digest"], "local-reviewer", enqueue=True)
    assert Worker(reopen()).once()
    parent = app.store.get(tid)
    assert parent["publication"]["head_sha"] == first
    assert writes == ["/git/blobs", "/git/trees", "/git/commits", "/git/refs", "/pulls"]
    poll_prs(reopen(), auto_repair=True, interval=0)
    child = app.store.get(tid)["followup"]
    assert Worker(reopen()).once()
    candidate = app.store.get(child)
    assert candidate["status"] == "pending_approval" and "approval" not in candidate
    assert app.store.watch_batch(0) == [tid]
    assert candidate["issue_check"]["candidate"]["verdict"] == "matched"
    assert candidate["review_digest"] != ready["review_digest"] and len(writes) == 5
    app.decide(child, "approve", candidate["review_digest"], "local-reviewer", enqueue=True)
    assert Worker(reopen()).once()
    assert app.store.watch_batch(0) == [child]
    poll_prs(reopen(), auto_repair=True, interval=0)
    assert not Worker(reopen()).once() and len(app.store.list()) == 2
    final = app.store.get(child)
    assert final["status"] == "pr_created" and final["publication"]["head_sha"] == second
    assert final["publication"]["url"] == parent["publication"]["url"]
    assert len(writes) == 6 and writes[-1] == "https://api.github.com/graphql"
    for task_id in (tid, child):
        events = app.store.trace(task_id)
        steps = [s["step"] for s in events]
        assert steps.index("issue_check.candidate") < steps.index("review") < steps.index("publish")
        assert any(s["step"] == "locate" and s["data"]["transport"] == "mcp_stdio" for s in events)
