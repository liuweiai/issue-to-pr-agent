import hashlib
import hmac
import http.client
import json
import re
import threading
from contextlib import contextmanager
from urllib.parse import urlencode

import pytest

from issue_agent import review_web
from issue_agent.fixtures import CASES
from test_operations import make, URL, Ask


@contextmanager
def listen(server):
    with server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=6)
        finally:
            server.shutdown()
            thread.join()


def request(client, path="/", data=None, headers=None):
    if isinstance(data, dict):
        data = urlencode(data)
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
    client.request("POST" if data is not None else "GET", path, data, headers or {})
    response = client.getresponse()
    return response.status, response.read().decode(), response.getheader("Location")


def test_review_console_submits_real_issue_only_with_valid_csrf(make):
    from issue_agent.adapters import GitHubPublisher
    app = make()
    app.publisher = GitHubPublisher()
    with listen(review_web.server_for(app, 0)) as client:
        home = request(client)[1]
        assert 'name="issue"' in home and "team/project" in home
        csrf = re.search('name="csrf" value="([^"]+)"', home)[1]
        assert request(client, "/tasks", {"issue": URL, "csrf": "bad"})[0] != 303
        assert not app.store.list()
        spec = {"module": "pkg", "function": "func", "expected": "v"}
        status, _, location = request(client, "/tasks", {"issue": URL, "csrf": csrf, "repro": json.dumps(spec)})
        assert status == 303
        task = app.store.list()[0]
        assert location == "/tasks/" + task["id"]
        assert task["reproduction"]["spec"]["expected"] == "v"
        assert app.store.job(task["id"])["lease"] is None
        assert request(client, location, {"decision": "cancel", "csrf": csrf})[0] == 303
        assert app.store.get(task["id"])["status"] == "cancelled"


def test_worker_and_http_answer_do_not_repeat_completed_round(make):
    app = make(Ask)
    from issue_agent.service import Worker
    tid = app.submit(CASES[0].issue(), enqueue=True)["id"]
    assert Worker(app).once()
    assert not app.store.job(tid)
    with listen(review_web.server_for(app, 0)) as client:
        path = "/tasks/" + tid
        for ans in ["Lower", "Inclusive"]:
            content = request(client, path)[1]
            form = {k:v for k,v in re.findall('name="(csrf|question_id)" value="([^"]+)"', content)}
            form.update(decision="answer", answer=ans)
            assert request(client, path, form)[0] == 303
            assert request(client, path, form)[0] == 409
            assert Worker(app).once()
        assert 'value="approve"' in request(client, path)[1]
    assert not Worker(app).once()
    assert app.store.get(tid)["attempts"] == 3


def test_signed_label_event_only_triggers_once_and_never_exposes_console(make):
    app = make()
    from issue_agent.service import webhook_server
    key = "x" * 32
    with listen(webhook_server(app, 0, key, {"alice"})) as client:
        def send(actor="alice", repo="team/project", signature=None, label="agent:fix"):
            payload = json.dumps({"repository": {"full_name": repo}, "issue": {"number": 7, "state": "open"},
                                  "sender": {"login": actor}, "label": {"name": label}, "action": "labeled"}).encode()
            sig = "sha256=" + hmac.new(key.encode(), payload, hashlib.sha256).hexdigest()
            return request(client, "/hooks/github", payload, {
                "X-GitHub-Delivery": "d27ca319-2291-4485-8abe-a24fbacf88cb",
                "X-GitHub-Event": "issues", "X-Hub-Signature-256": signature or sig,
                "Content-Type": "application/json"})[0]
        assert request(client)[0] >= 400
        assert send(signature="bad") == 403
        assert send(actor="outsider") == 403
        assert send(repo="team/other") == 403
        assert send(label="other") == 204
        assert app.store.list() == []
        assert send() == 202
        t = app.store.list()[0]
        assert app.store.job(t["id"]) and t["issue_url"] == URL
        app.cancel(t["id"], "alice")
        assert send() == 202
        assert len(app.store.list()) == 1 and app.store.job(t["id"]) is None


def test_cli_file_and_followup_options(make, monkeypatch, tmp_path):
    from issue_agent import __main__ as cli
    app = make()
    monkeypatch.setattr(cli.Profile, "load", lambda config: app.profile)
    monkeypatch.setattr(cli, "Workflow", lambda profile: app)
    source = tmp_path / "issue.json"
    source.write_text(json.dumps(CASES[0].issue()), encoding="utf-8")
    assert cli.execute(cli.parser().parse_args(["run", "--file", str(source), "--enqueue"])) == 0
    assert app.store.job(app.store.list()[0]["id"])
    for cmd in ("serve", "worker"):
        opts = cli.parser().parse_args([cmd, "--watch-pr", "--auto-repair"])
        assert opts.watch_pr and opts.auto_repair
    assert cli.parser().parse_args(["revise", "t", "--digest", "evidence"]).digest == "evidence"
    assert cli.parser().parse_args(["check-pr", "t"]).id == "t"


def test_evidence_links_use_only_versioned_public_reports(make):
    app = make()
    secret_title = "local private sample"
    app.submit({"title": secret_title, "body": "local detail"})
    with listen(review_web.server_for(app, 0)) as client:
        assert 'href="/evidence"' in request(client)[1]
        page = request(client, "/evidence")[1]
        assert all(word in page for word in ("自然回放", "296", "1.00 kV", "189,409", "229,399", "5 / 5"))
        assert all(word in page for word in ("完整函数覆盖", "9 / 13", "4 / 5", "107,487", "未覆盖"))
        assert all(word in page for word in ("补检索留出 4 题", "跨仓库留出 6 题", "5 / 7",
                                             "119,610", "95,423", "114,985", "118,994"))
        assert page.count("关联 AST 覆盖") == 7
        assert all(word in page for word in ("进程中断后", "24 次", "8 个投递 ID", "1 个任务",
                                             "调用序号", "1 → 2", "发布调用 0 次", "模拟 GitHub"))
        assert secret_title not in page and "state_file" not in page
        fixed = request(client, "/evidence?view=fixed")[1]
        assert "4 / 8" in fixed and "0 / 8" in fixed and "43,937" in fixed
        assert "click-enum-help-default" in fixed and "pytest-dev/pluggy" in fixed
        assert request(client, "/evidence?view=../../config")[0] == 400
        assert request(client, "/evidence/verification-results.json")[0] == 404
        assert not app.store.job(app.store.list()[0]["id"])


def test_close_webhook_cancels_only_matching_unapproved_issue_once(make):
    from issue_agent.service import webhook_server
    app = make()
    key = "x"*32
    tid = app.submit_github(URL, enqueue=True)["id"]
    other = app.submit_github(URL + "1", enqueue=True)["id"]
    with listen(webhook_server(app, 0, key, {"alice"})) as client:
        payload = json.dumps({"repository": {"full_name": "team/project"},
                              "issue": {"number": 7, "state": "closed"}, "action": "closed",
                              "sender": {"login": "alice"}}).encode()
        headers = {"X-GitHub-Delivery": "close-1", "X-GitHub-Event": "issues",
                   "X-Hub-Signature-256": "sha256=" + hmac.new(key.encode(), payload, hashlib.sha256).hexdigest(),
                   "Content-Type": "application/json"}
        assert request(client, "/hooks/github", payload, headers)[0] == 202
        assert app.store.get(tid)["status"] == "cancelled" and not app.store.job(tid)
        assert app.store.get(other)["status"] == "intake" and app.store.job(other)
        replacement = app.submit_github(URL, enqueue=True)["id"]
        assert request(client, "/hooks/github", payload, headers)[0] == 202
        assert app.store.get(replacement)["status"] == "intake"


def test_demo_label_and_issue_reproduction_never_imply_a_real_pr(make):
    app = make()
    with listen(review_web.server_for(app, 0)) as client:
        page = request(client)[1]
        csrf = re.search('name="csrf" value="([^"]+)"', page)[1]
        code, _, path = request(client, "/tasks", {"csrf": csrf, "example": "retry"})
        assert code == 303
        task = app.store.get(path.split("/")[-1])
        assert task["reproduction"]["spec"]["function"] == "slug"
        detail = request(client, path)[1]
        assert "离线演示" in detail and "  Hello   World  " in detail
        assert "#verification code { white-space:pre-wrap" in detail
        result = app.resume(app.submit(CASES[0].issue(), target="demo")["id"])
        tid = result["id"]
        html = request(client, "/tasks/" + tid)[1]
        assert "批准模拟发布" in html and "工具调用" in html and "不会写入 GitHub" in html
        app.decide(tid, "approve", result["review_digest"], "demo")
        app.resume(tid)
        assert "已生成模拟收据" in request(client)[1]
        assert "已生成模拟收据" in request(client, "/tasks/" + tid)[1]


def test_queue_exposes_paused_jobs_without_showing_errors_on_home(make):
    import time
    app = make()
    tid = app.submit(CASES[0].issue(), enqueue=True)["id"]
    job = app.store.claim(1, 30, time.time())
    app.store.finish(job, error="private failure")
    with listen(review_web.server_for(app, 0)) as client:
        page = request(client, "/?status=attention")[1]
        assert tid in page and "执行已暂停" in page and "private failure" not in page
        assert tid not in request(client, "/?status=active")[1]
        details = request(client, "/tasks/" + tid)[1]
        assert "恢复任务" in details and "private failure" in details
        app.cancel(tid, "tester")
        assert tid in request(client, "/?status=stopped")[1]
        assert tid not in request(client, "/?status=attention")[1]
