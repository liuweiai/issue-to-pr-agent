"""Local crash drill. Real loopback HTTP, SQLite, Git, MCP and Docker. No external API calls."""
from __future__ import annotations

import argparse
import hashlib
import hmac
import http.client
import json
import multiprocessing
import os
import secrets
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from issue_agent.core import Profile, Repository
from issue_agent.fixtures import CASES, FixturePlanner, fixture
from issue_agent.mcp_server import MCPRepositorySearch
from issue_agent.service import Worker, webhook_server
from issue_agent.workflow import Workflow


def require(condition, description):
    if not condition:
        raise RuntimeError(description)


def deliver(workflow):
    key = secrets.token_hex(32)
    raw = json.dumps({"action": "labeled", "sender": {"login": "maintainer"},
                      "repository": {"full_name": workflow.profile.github},
                      "issue": {"number": 1, "state": "open"}, "label": {"name": "agent:fix"}}).encode()
    signature = "sha256=" + hmac.new(key.encode(), raw, hashlib.sha256).hexdigest()
    with webhook_server(workflow, 0, key, ["maintainer"]) as server:
        def send(index):
            client = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=15)
            try:
                client.request("POST", "/hooks/github", raw, headers={
                    "Content-Type": "application/json", "X-GitHub-Delivery": f"local-{index // 3}",
                    "X-GitHub-Event": "issues", "X-Hub-Signature-256": signature})
                response = client.getresponse()
                response.read()
                return response.status
            finally:
                client.close()

        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with ThreadPoolExecutor(max_workers=4) as pool:
                codes = list(pool.map(send, range(24)))
        finally:
            server.shutdown()
            thread.join()
    with workflow.store.connection() as db:
        return {"requests": len(codes), "accepted": codes.count(202),
                "deliveries": db.execute("SELECT count(*) FROM deliveries").fetchone()[0],
                "tasks": db.execute("SELECT count(*) FROM tasks").fetchone()[0],
                "jobs": db.execute("SELECT count(*) FROM jobs").fetchone()[0]}


class Interrupted(FixturePlanner):
    def propose(self, *args):
        # Only this spawned fixture worker is terminated, after the durable dispatch.
        os._exit(17)


def crash_worker(profile):
    def local_api(service, url, method="GET", **kwargs):
        require(service == "GitHub" and method == "GET", "unexpected provider call")
        if url.endswith("/issues/1"):
            return {**CASES[0].issue(), "state": "open"}
        if url.endswith("/git/ref/heads/main"):
            return {"ref": "refs/heads/main", "object": {"sha": Repository(profile.repo).resolve("main")}}
        raise RuntimeError("unexpected request")

    with patch("issue_agent.adapters.api_json", local_api):
        # Close the MCP child before simulating a crash of the planner process.
        app = Workflow(profile, planner=Interrupted(CASES[0]), searcher=MCPRepositorySearch(reuse=False))
        Worker(app).once()


def run_drill(root):
    profile = Profile(root / "repo", root / "drill.sqlite3", github="fixture/queue")
    fixture(CASES[0], profile.repo)
    app = Workflow(profile, planner=FixturePlanner(CASES[0]))
    intake = deliver(app)
    require(intake == {"requests": 24, "accepted": 24, "deliveries": 8, "tasks": 1, "jobs": 1},
            "duplicate request admission failed")
    tid = app.store.list()[0]["id"]
    process = multiprocessing.get_context("spawn").Process(target=crash_worker, args=(profile,))
    process.start()
    process.join(timeout=90)
    if process.is_alive():
        process.terminate()
        process.join()
        raise RuntimeError("fixture worker timed out")
    require(process.exitcode == 17, "worker did not reach the intended crash point")
    old = app.store.job(tid)
    first = app.store.trace(tid)
    crash = {"exit_code": process.exitcode, "budget_used": app.store.get(tid)["attempts"],
             "model_results": sum(s["step"] == "model" for s in first)}
    require(old and old["lease"] and crash["budget_used"] == 1 and not crash["model_results"],
            "uncommitted model result or missing lease")
    require(any(s["step"] == "locate" and s["data"]["transport"] == "mcp_stdio" for s in first),
            "the drill never reached MCP search")
    leases = []

    class Restarted(FixturePlanner):
        def propose(self, *args):
            leases.append(restored.store.job(tid))
            return super().propose(*args)

    restored = Workflow(profile, planner=Restarted(CASES[0]))
    worker = Worker(restored)
    with patch("issue_agent.adapters.api_json", side_effect=RuntimeError("unexpected external request")):
        require(time.time() < old["expires"], "lease already expired before the early check")
        early = int(worker.once())
        require(not early, "reclaimed an unexpired lease")
        started = time.monotonic()
        time.sleep(max(0, old["expires"] - time.time()) + 0.05)
        waited = round(time.monotonic() - started, 3)
        require(worker.once() and len(leases) == 1, "expected one replacement model call")
        require(not worker.once(), "finished job was claimed twice")
    task = restored.store.get(tid)
    calls = [s["data"] for s in restored.store.trace(tid) if s["step"] == "tool.dispatch"]
    result = {"early_claims": early, "wait_for_expiry_seconds": waited,
              "same_deadline": old["deadline"] == leases[0]["deadline"],
              "new_lease": old["lease"] != leases[0]["lease"], "budget_used": task["attempts"],
              "model_dispatches": [s["params"]["attempt"] for s in calls if s["tool"] == "model"],
              "status": task["status"], "pytest_status": task.get("test", {}).get("status"),
              "publication_attempts": sum(s["tool"] == "publish_pr" for s in calls),
              "jobs": int(restored.store.job(tid) is not None)}
    require(result["same_deadline"] and result["new_lease"] and result["budget_used"] == 2
            and result["model_dispatches"] == [1, 2] and result["status"] == "pending_approval"
            and result["pytest_status"] == "passed" and not result["publication_attempts"] and not result["jobs"],
            "recovery or approval invariant failed")
    return {"scope": "local signed deliveries; simulated GitHub and planner; live lease expiry, MCP and Docker",
            "webhook": intake, "crash": crash, "recovery": result}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, default=Path(".state/queue-recovery.json"))
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="issue-agent-recovery-") as folder:
        output = json.dumps(run_drill(Path(folder)), indent=2) + "\n"
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(output, encoding="utf-8")
    print(output, end="")
