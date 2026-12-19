import hashlib

import pytest

from issue_agent import adapters
from issue_agent.core import AgentError, Blob, Profile


def blob_sha(raw):
    return hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()


def test_github_publish_and_recover_without_duplicate(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic")
    profile = Profile(tmp_path, tmp_path / "state.sqlite3", github="owner/demo")
    base, base_tree, candidate_tree, commit = ("1" * 40, "2" * 40, "3" * 40, "4" * 40)
    ref = "issue-agent/" + "a" * 32
    path = "src/example.py"
    new = "answer = 42\n"
    candidate_blob = blob_sha(new.encode())
    task = {"id": "a" * 32, "base_sha": base, "approval": {"digest": "d" * 64},
            "issue": {"number": 1}, "candidate": {"changes": {path: new}}}
    files = {path: Blob("100644", b"answer = 0\n")}
    refs = {"main": base}
    pulls = []
    calls = []

    def request(service, url, method="GET", *, headers=None, data=None):
        endpoint = url.removeprefix("https://api.github.com/repos/owner/demo")
        calls.append((method, endpoint))
        if endpoint.startswith("/pulls?"):
            return pulls[:]
        if endpoint.startswith("/git/ref/heads/"):
            branch = endpoint.removeprefix("/git/ref/heads/")
            if branch not in refs:
                raise adapters.APIError("GitHub", 404)
            return {"ref": "refs/heads/" + branch, "object": {"sha": refs[branch]}}
        if endpoint == "/git/commits/" + base:
            return {"tree": {"sha": base_tree}}
        if endpoint == "/git/blobs":
            return {"sha": candidate_blob}
        if endpoint == "/git/trees":
            assert data == {"base_tree": base_tree, "tree": [
                {"path": path, "mode": "100644", "type": "blob", "sha": candidate_blob}
            ]}
            return {"sha": candidate_tree}
        if endpoint == "/git/commits":
            assert data["parents"] == [base]
            return {"sha": commit}
        if endpoint == "/git/refs":
            refs[ref] = data["sha"]
            return {}
        if endpoint == "/pulls":
            assert data["draft"] and data["head"] == ref and data["base"] == "main"
            result = {"number": 42, "html_url": "https://github.com/owner/demo/pull/42",
                      "state": "open", "draft": True,
                      "head": {"ref": ref, "sha": commit, "repo": {"full_name": "owner/demo"}},
                      "base": {"ref": "main", "sha": base, "repo": {"full_name": "owner/demo"}}, "body": data["body"]}
            pulls.append(result)
            # Simulate a lost response after GitHub committed the mutation.
            raise AgentError("interrupted after POST")
        if endpoint == "/git/commits/" + commit:
            return {"parents": [{"sha": base}], "tree": {"sha": candidate_tree}}
        if endpoint == "/git/trees/" + candidate_tree + "?recursive=1":
            return {"truncated": False, "tree": [
                {"path": path, "mode": "100644", "type": "blob", "sha": candidate_blob}
            ]}
        pytest.fail(f"unexpected GitHub endpoint {endpoint}")

    monkeypatch.setattr(adapters, "api_json", request)
    publisher = adapters.GitHubPublisher()
    with pytest.raises(AgentError, match="interrupted"):
        publisher.publish(profile, task, files)
    assert publisher.publish(profile, task, files)["number"] == 42
    assert calls.count(("POST", "/pulls")) == 1
    pulls[0]["head"]["repo"]["full_name"] = "other/demo"
    with pytest.raises(AgentError):
        publisher.publish(profile, task, files)
    pulls[0]["head"]["repo"]["full_name"] = "owner/demo"
    pulls[0]["body"] = "unrelated"
    with pytest.raises(AgentError, match="unrelated"):
        publisher.publish(profile, task, files)
    pulls.clear()
    refs["main"] = "5" * 40
    calls.clear()
    with pytest.raises(AgentError, match="base changed"):
        publisher.publish(profile, task, files)
    assert all(method == "GET" for method, _ in calls)


@pytest.mark.parametrize("changed", ["head", "base", "draft", "number"])
def test_server_must_confirm_exact_draft_before_recording_success(monkeypatch, tmp_path, changed):
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic")
    profile = Profile(tmp_path, tmp_path / "state.sqlite3", github="owner/demo")
    base, head = "a"*40, "b"*40
    task = {"id": "0"*32, "base_sha": base, "approval": {"digest": "1"*64},
            "issue": {"number": 1}, "candidate": {"changes": {"src/a.py": "pass"}}}
    branch = "issue-agent/" + task["id"]
    def request(self, url, method="GET", data=None):
        if url.startswith("/pulls?"):
            return []
        assert url == "/pulls" and method == "POST"
        repo = {"full_name": profile.github}
        result = {"html_url": "https://github.com/owner/demo/pull/1", "number": 1, "state": "open",
                  "head": {"sha": head, "ref": branch, "repo": repo}, "draft": True, "body": data["body"],
                  "base": {"sha": base, "repo": repo, "ref": "main"}}
        if changed in {"head", "base"}:
            result[changed]["sha"] = "f"*40
        else:
            result[changed] = False
        return result
    monkeypatch.setattr(adapters.GitHub, "request", request)
    monkeypatch.setattr(adapters.GitHub, "branch", lambda self, name: base if name == "main" else head)
    monkeypatch.setattr(adapters.GitHubPublisher, "check_head", lambda *a: None)
    with pytest.raises(AgentError):
        adapters.GitHubPublisher().publish(profile, task, {})


def test_issue_url_pinned_to_one_repo(tmp_path, monkeypatch):
    monkeypatch.setattr(adapters, "api_json", lambda *a, **k: pytest.fail("unexpected API call"))
    github = adapters.GitHub("owner/demo")
    for url in ("https://github.com/other/demo/issues/1", "https://github.com/owner/demo/pull/1",
                "https://github.com/owner/demo/issues/1?unexpected=1"):
        with pytest.raises(AgentError):
            github.issue(url)
