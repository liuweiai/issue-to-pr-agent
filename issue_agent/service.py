"""Local worker pool and isolated, opt-in GitHub webhook ingress."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .core import AgentError, PolicyError
from .store import QueueFull, TaskBusy

LOG = logging.getLogger(__name__)


def poll_prs(app, *, auto_repair=False, interval=120, stop=None):
    for tid in app.store.watch_batch(interval):
        if stop and stop.is_set():
            break
        try:
            report = app.check_pr(tid)
            if report["state"] == "merged":
                app.observe_merge(tid)
            elif report["actionable"] and auto_repair and not app.store.get(tid).get("followup"):
                app.revise(tid, report["digest"])
        except Exception as exc:
            LOG.warning("PR check skipped for %s (%s)", tid, type(exc).__name__)


class Worker:
    def __init__(self, workflow, limit=2, timeout=600):
        if not 1 <= limit <= 8 or not 10 <= timeout <= 3600:
            raise PolicyError("workers must be 1–8 and task timeout 10–3600 seconds")
        self.app = workflow
        self.limit = limit
        self.timeout = timeout

    def once(self):
        store = self.app.store
        job = store.claim(self.limit, self.timeout, time.time())
        if not job:
            return False
        tid = job["task_id"]
        stop = threading.Event()

        def heartbeat():
            while not stop.wait(15):
                try:
                    store.renew(job)
                except Exception as exc:
                    LOG.warning("Lease renewal for %s failed (%s)", tid, type(exc).__name__)

        keeper = threading.Thread(target=heartbeat, daemon=True)
        keeper.start()
        try:
            task = self.app.resume(tid, deadline=job["deadline"])
            retry_at = task.get("retry_not_before")
            if retry_at and task["status"] in {"approved", "publishing"}:
                store.finish(job, error="请在等待期结束后核对远端分支，再手动恢复已审批的发布。")
            else:
                store.finish(job, retry_at=retry_at)
        except Exception as exc:
            # No automatic retry of an ambiguous publication. An operator can reconcile by resuming.
            message = str(exc)[:300] if isinstance(exc, AgentError) else type(exc).__name__
            if isinstance(exc, TaskBusy) and job["failures"] < 3:
                store.finish(job, retry_at=time.time() + 2)
            else:
                store.finish(job, error=message)
                LOG.warning("Paused task %s (%s)", tid, type(exc).__name__)
        finally:
            stop.set()
            keeper.join()
        return True

    @contextmanager
    def running(self, *, watch=False, auto_repair=False):
        stop = threading.Event()

        def loop():
            while not stop.is_set():
                try:
                    if self.once():
                        continue
                except Exception as exc:
                    LOG.error("Queue error: %s", type(exc).__name__)
                stop.wait(0.5)

        threads = [threading.Thread(target=loop, daemon=True) for _ in range(self.limit)]
        if watch:
            def monitor():
                while not stop.is_set():
                    try:
                        poll_prs(self.app, auto_repair=auto_repair, stop=stop)
                    except Exception as exc:
                        LOG.warning("Monitor paused (%s)", type(exc).__name__)
                    stop.wait(120)

            threads.append(threading.Thread(target=monitor, daemon=True))
        for thread in threads:
            thread.start()
        try:
            yield
        finally:
            stop.set()
            for thread in threads:
                thread.join()


def webhook_server(workflow, port, secret, users):
    """Forward ONLY this loopback endpoint via an HTTPS reverse proxy, never the console."""
    if not workflow.profile.github or not secret or len(secret) < 32 or not users:
        raise PolicyError("webhook requires a repository, a 32+ character secret and allowed senders")
    allowed = {user.casefold() for user in users}

    class Hook(BaseHTTPRequestHandler):
        timeout = 10

        def do_POST(self):
            self.connection.settimeout(10)
            if self.path != "/hooks/github":
                return self.send_error(404)
            length = self.headers.get("Content-Length", "")
            if (not re.fullmatch(r"[0-9]{1,7}", length) or int(length) > 512_000
                    or self.headers.get_content_type() != "application/json"
                    or self.headers.get("Transfer-Encoding")):
                return self.send_error(400)
            raw = self.rfile.read(int(length))
            sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(sig.encode(), self.headers.get("X-Hub-Signature-256", "").encode()):
                return self.send_error(403)
            delivery = self.headers.get("X-GitHub-Delivery", "")
            if not re.fullmatch(r"[A-Za-z0-9-]{1,128}", delivery):
                return self.send_error(400)
            try:
                payload = json.loads(raw)
                if (self.headers.get("X-GitHub-Event") != "issues"
                        or payload.get("action") not in {"labeled", "closed"}):
                    return self.empty(204)
                if (payload["repository"]["full_name"].casefold() != workflow.profile.github.casefold()
                        or payload["sender"]["login"].casefold() not in allowed):
                    return self.send_error(403)
                issue = payload["issue"]
                if "pull_request" in issue:
                    return self.empty(204)
                if type(issue["number"]) is not int or not 1 <= issue["number"] <= 9_999_999_999:
                    raise ValueError
                if payload["action"] == "closed":
                    if issue["state"] != "closed":
                        raise ValueError
                    actor = "github:" + payload["sender"]["login"]
                    for tid in workflow.store.close_issue(workflow.profile, issue["number"], actor, delivery):
                        workflow.consume_cancel(tid)
                    return self.empty(202)
                if payload["label"]["name"] != "agent:fix" or issue["state"] != "open":
                    return self.empty(204)
                workflow.submit_github(
                    f"https://github.com/{workflow.profile.github}/issues/{issue['number']}",
                    delivery=delivery, enqueue=True)
            except QueueFull:
                return self.send_error(429)
            except (AttributeError, KeyError, TypeError, ValueError, RecursionError, AgentError):
                return self.send_error(400)
            self.empty(202)

        def empty(self, status):
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

    return ThreadingHTTPServer(("127.0.0.1", port), Hook)
