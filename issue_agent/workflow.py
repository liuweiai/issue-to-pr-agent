from __future__ import annotations

import getpass
import hashlib
import hmac
import os
import time
import uuid
from contextlib import nullcontext
from dataclasses import asdict

from . import reproduction
from .adapters import DeepSeekPlanner, GitHub, GitHubPublisher, issue_data, render_diff, validate_plan
from .context import source_excerpt
from .control import ControlPolicy, ControlStop, ToolError, ToolResult, queue_wait_ms, tool_error
from .core import AgentError, PolicyError, Repository, archive, digest
from .mcp_server import MCPRepositorySearch
from .outcomes import read_merge_outcome
from .runner import DockerRunner
from .store import Store, now

MAX_ATTEMPTS = 3
ACTIVE = {"intake", "submitted", "located", "patched"}
CONTEXT_BYTES = 56_000


def review_digest(task):
    evidence = {key: task[key] for key in (
        "id", "issue", "target", "profile", "base_sha", "image", "candidate", "test"
    )}
    if "reproduction" in task:
        evidence.update(reproduction=task["reproduction"], issue_check=task.get("issue_check"))
    return digest(evidence)


def issue_verified(task):
    evidence = task.get("issue_check") or {}
    return "reproduction" not in task or (
        evidence.get("baseline", {}).get("verdict") == "mismatch"
        and evidence.get("candidate", {}).get("verdict") == "matched"
        and evidence.get("candidate_digest") == digest(task["candidate"]["changes"])
    )


def reviewer():
    return getpass.getuser()


class Workflow:
    def __init__(self, profile, *, planner=None, runner=None, publisher=None, searcher=None, policy=None,
                 adaptive=True, context_strategy="focused-ast"):
        self.profile = profile
        self.repo = Repository(profile.repo)
        self.store = Store(profile.state)
        self.planner = planner or DeepSeekPlanner()
        self.runner = runner or DockerRunner()
        self.publisher = publisher or GitHubPublisher()
        self.searcher = searcher or MCPRepositorySearch()
        self.policy = policy or ControlPolicy()
        self.adaptive = adaptive and callable(getattr(self.planner, "propose_action", None))
        self.context_strategy = context_strategy

    def submit_github(self, url, *, repro=None):
        if not self.profile.github:
            raise PolicyError("configure the GitHub repository first")
        issue = {"title": "GitHub Issue intake", "body": ""}
        if not isinstance(url, str) or len(url) > 350:
            raise PolicyError("invalid GitHub issue URL")
        return self.submit(issue, target="github", issue_url=url, repro=repro)

    def submit(self, issue, *, target="local", base=None, issue_url=None, repro=None):
        start = time.monotonic()
        issue = issue_data(issue["title"], issue.get("body", ""), issue.get("number"))
        task = {
            "id": uuid.uuid4().hex, "status": "submitted" if base else "intake", "created": now(),
            "issue": issue, "target": target, "profile": self.profile.binding(),
            "base_sha": base, "issue_url": issue_url,
            "image": None, "planner": self.planner.name,
            "runner": self.runner.name, "attempts": 0, "feedback": None,
            "control_policy": asdict(self.policy),
            "adaptive": self.adaptive,
            "context_strategy": self.context_strategy,
        }
        if repro is not None:
            task["reproduction"] = {"spec": reproduction.validate(repro), "submitted_by": reviewer()}
        intake = {"issue": issue, "base_sha": base, "target": target}
        if "reproduction" in task:
            intake["reproduction"] = task["reproduction"]
        self.record(task, "issue", intake, start)
        return task

    def record(self, task, step, data, start):
        self.store.save(task, step, data, round((time.monotonic() - start) * 1000))

    def checked(self, task_id):
        task = self.store.get(task_id)
        if task["profile"] != self.profile.binding():
            raise AgentError("task belongs to a different configuration")
        if task["planner"] != self.planner.name or task["runner"] != self.runner.name:
            raise AgentError("task requires its original planner and sandbox backend")
        return task

    def control(self, task):
        return task.setdefault("control", {"iterations": 0, "reflections": 0, "failures": {},
                                           "failed_candidates": {}, "duplicate_candidates": 0})

    def effective_policy(self, task):
        return ControlPolicy(**task["control_policy"]) if "control_policy" in task else self.policy

    def breaker(self, task, reason, error=None):
        task["status"] = "needs_human"
        outcome = {"reason": reason, "iterations": self.control(task)["iterations"]}
        if error:
            outcome["error"] = error.packet()
        task["stop"] = outcome
        self.store.save(task, "circuit_breaker", outcome)
        raise ControlStop(reason)

    def invoke(self, task, name, params, operation, *, application_error=None):
        state = self.control(task)
        policy = self.effective_policy(task)
        if state["iterations"] >= policy.max_iterations:
            self.breaker(task, "MaxIterationLimit")
        state["iterations"] += 1
        receipt = {"tool": name, "iteration": state["iterations"], "params": params}
        self.store.save(task, "tool.dispatch", receipt)
        start = time.monotonic()
        value = None
        try:
            value = operation()
            error = application_error(value) if application_error else None
        except Exception as exc:
            value = None
            error = tool_error(exc)
        streak = state["failures"].get(name, 0) + 1 if error else 0
        state["failures"][name] = streak
        outcome = error.packet() if error else {"status": "ok"}
        self.record(task, "tool.result", {**receipt, **outcome, "failure_streak": streak}, start)
        return ToolResult(value, error)

    def defer_or_stop(self, task, name, error):
        if not error.retryable:
            self.breaker(task, error.error_type, error)
        if self.control(task)["failures"].get(name, 0) >= self.effective_policy(task).failure_limit:
            self.breaker(task, "ConsecutiveToolFailures", error)
        if error.retry_after and error.retry_after > 0:
            task["retry_not_before"] = time.time() + error.retry_after
            self.store.save(task, "tool.backoff", {"tool": name, **error.packet()})
            raise ControlStop("ToolBackoff")

    def require(self, task, name, params, operation):
        while True:
            result = self.invoke(task, name, params, operation)
            if not result.error:
                return result.value
            self.defer_or_stop(task, name, result.error)
            self.store.save(task, "tool.retry", {"tool": name, **result.error.packet()})

    def intake(self, task):
        def resolve():
            base = self.repo.resolve(self.profile.base)
            if task["target"] == "github":
                github = GitHub(self.profile.github, os.environ.get("GITHUB_READ_TOKEN"))
                issue = github.issue(task["issue_url"])
                if base != github.branch(self.profile.base):
                    raise PolicyError("local base must match GitHub before testing")
                return base, issue
            return base, task["issue"]

        task["base_sha"], task["issue"] = self.require(
            task, "issue_intake", {"target": task["target"], "branch": self.profile.base}, resolve
        )
        task["status"] = "submitted"
        self.store.save(task, "issue_resolved", {"issue": task["issue"], "base_sha": task["base_sha"]})

    def resume(self, task_id):
        with self.store.lock(task_id):
            task = self.checked(task_id)
            start = time.monotonic()
            try:
                if time.time() < task.get("retry_not_before", 0):
                    return task
                task.pop("retry_not_before", None)
                if task["status"] in ACTIVE:
                    if not task.get("started"):
                        task["started"] = now()
                        self.store.save(task, "queue", {"wait_ms": queue_wait_ms(task["created"])})
                    if task["status"] == "intake":
                        self.intake(task)
                    self.run_to_review(task)
                elif task["status"] in {"approved", "publishing"}:
                    self.publish(task)
            except ControlStop:
                return task
            except (AgentError, OSError) as exc:
                message = str(exc)
                self.record(task, "interrupted", {"message": message, "attempt": task["attempts"]}, start)
                raise AgentError(f"task {task_id}: {message}") from exc
            return task

    def run_to_review(self, task):
        start = time.monotonic()
        files = self.require(task, "git_snapshot", {"base_sha": task["base_sha"]},
                             lambda: self.repo.snapshot(task["base_sha"]))
        if task["image"] is None:
            task["image"] = self.require(task, "sandbox_image", {"image": self.profile.image},
                                         lambda: self.runner.identify(self.profile))
            self.record(task, "snapshot", {"base_sha": task["base_sha"], "files": len(files),
                                          "image": task["image"]}, start)
        if "reproduction" in task:
            if "issue_check" not in task:
                baseline = self.run_issue_check(task, files, "baseline")
                task["issue_check"] = {"baseline": baseline}
                self.record(task, "issue_check.baseline", baseline, start)
            baseline = task["issue_check"]["baseline"]
            if baseline["verdict"] != "mismatch":
                self.breaker(task, "IssueNotReproduced" if baseline["verdict"] == "matched"
                             else "IssueCheckUnavailable")
        scope = getattr(self.searcher, "scope", None)
        with scope(self.profile, task["base_sha"]) if scope else nullcontext():
            while task["status"] in ACTIVE:
                start = time.monotonic()
                if task["status"] == "submitted":
                    self.locate(task, files, start)
                elif task["status"] == "located":
                    self.patch(task, files, start)
                else:
                    self.test(task, files, start)

    def locate(self, task, files, start):
        issue = task["issue"]
        feedback = task["feedback"] or {}
        focused = task.get("search_request")
        query = focused or (issue["title"] + "\n" + issue["body"][:4000] + "\n" + feedback.get("output", "")[:1200])
        readable = {path: blob for path, blob in files.items() if (
            self.profile.writable(path) or path.startswith(self.profile.tests + "/")
        ) and path.endswith(".py") and blob.text() is not None}
        editable = {path: blob for path, blob in readable.items() if self.profile.writable(path)}
        tests = {path: blob for path, blob in readable.items() if path not in editable}
        hits = self.require(
            task, "search_repository", {"transport": self.searcher.name, "base_sha": task["base_sha"],
                                       "query": query, "limit": 6},
            lambda: self.searcher.find(self.profile, task["base_sha"], query, limit=6),
        )
        source_hits = [hit for hit in hits["source"] if hit["path"] in editable]
        test_hits = [hit for hit in hits["tests"] if hit["path"] in tests]
        anchors = {hit["path"]: [match["line"] for match in hit["matches"]]
                   for hit in source_hits + test_hits}
        source_paths = [hit["path"] for hit in source_hits]
        if focused:
            source_paths += [path for path in task["context"] if path in editable and path not in source_paths]
            for path in source_paths:
                anchors.setdefault(path, task.get("context_anchors", {}).get(path, []))
        source_paths += [path for path in editable if path not in source_paths]
        paths = []
        ranges = {}
        remaining = CONTEXT_BYTES
        strategy = task.get("context_strategy", "window")
        if strategy == "focused-ast":
            strategy = "ast" if focused else "window"
        task["excerpt_strategy"] = strategy
        task["context_query"] = query
        for path in source_paths[:6] + [hit["path"] for hit in test_hits]:
            excerpt = source_excerpt(readable[path].text(), anchors.get(path, []),
                                     strategy=strategy, query=query)
            size = len(excerpt.text.encode())
            if size <= remaining:
                paths.append(path)
                ranges[path] = excerpt.ranges
                remaining -= size
        task["context"] = paths
        task["context_anchors"] = {path: anchors.get(path, []) for path in paths}
        task["allowed"] = [path for path in paths if path in editable]
        task["status"] = "located" if task["allowed"] else "needs_human"
        task.pop("search_request", None)
        self.record(task, "locate", {"attempt": task["attempts"] + 1, "paths": paths,
                                     "editable": task["allowed"], "matches": source_hits,
                                     "focused": bool(focused), "timing": hits.get("timing"),
                                     "transport": self.searcher.name, "base_sha": task["base_sha"],
                                     "context_ranges": ranges, "context_strategy": strategy}, start)
        if not task["allowed"]:
            self.breaker(task, "NoEditableSource")

    def patch(self, task, files, start):
        if task["attempts"] >= MAX_ATTEMPTS:
            self.breaker(task, "ModelAttemptLimit")
        if self.control(task)["iterations"] >= self.effective_policy(task).max_iterations:
            self.breaker(task, "MaxIterationLimit")
        context = [{"path": path, "editable": path in task["allowed"],
                    "content": source_excerpt(files[path].text(), task.get("context_anchors", {}).get(path, []),
                                              strategy=task.get("excerpt_strategy", task.get("context_strategy", "window")),
                                              query=task.get("context_query", "")).text}
                   for path in task["context"]]
        attempt = task["attempts"] + 1
        task["attempts"] = attempt
        adaptive = task.get("adaptive", False)
        search_available = not task.get("search_used") and attempt < MAX_ATTEMPTS

        def propose():
            issue = task["issue"]
            if "reproduction" in task:
                issue = {**issue, "maintainer_reproduction": task["reproduction"]["spec"]}
            args = (self.profile, issue, context, attempt, task["feedback"])
            if adaptive:
                return self.planner.propose_action(*args, search_available)
            return self.planner.propose(*args)

        result = self.invoke(
            task, "model", {"attempt": attempt, "files": task["context"],
                            "feedback_type": (task["feedback"] or {}).get("error_type")},
            propose,
        )
        if result.error:
            self.defer_or_stop(task, "model", result.error)
            self.reflect(task, result.error)
            return
        plan, usage = result.value
        if adaptive and isinstance(plan, dict) and "action" in plan:
            self.handle_context_action(task, plan, usage, search_available, start)
            return
        try:
            proposal = validate_plan(self.profile, files, task["allowed"], plan)
        except PolicyError as exc:
            task["status"] = "needs_human"
            error = ToolError("ModelDeferred" if str(exc).startswith("model deferred:") else "PatchPolicyViolation",
                              str(exc))
            self.record(task, "model", {"attempt": attempt, "usage": usage, **error.packet()}, start)
            self.breaker(task, error.error_type, error)
        task["candidate"] = proposal
        task["status"] = "patched"
        self.record(task, "model", {"attempt": attempt, "usage": usage, "reason": proposal["reason"],
                                    "files": sorted(proposal["changes"]), "diff": proposal["diff"]}, start)

    def handle_context_action(self, task, plan, usage, search_available, start):
        action, reason, query = plan.get("action"), plan.get("reason"), plan.get("query")
        valid_reason = isinstance(reason, str) and 1 <= len(reason.strip()) <= 1500
        if (action == "search" and search_available and valid_reason
                and set(plan) == {"action", "reason", "query"}
                and isinstance(query, str) and 1 <= len(query.strip()) <= 300 and query.isprintable()):
            task["search_used"] = True
            task["search_request"] = query.strip()
            task["status"] = "submitted"
            self.record(task, "model", {"attempt": task["attempts"], "usage": usage, "action": action,
                                        "reason": reason, "query": query.strip()}, start)
            return
        if action == "clarify" and valid_reason and set(plan) == {"action", "reason"}:
            task["clarification"] = reason.strip()
            self.record(task, "model", {"attempt": task["attempts"], "usage": usage, "action": action,
                                        "reason": reason}, start)
            self.breaker(task, "ClarificationRequested", ToolError("ClarificationRequested", reason.strip()))
        self.record(task, "model", {"attempt": task["attempts"], "usage": usage, "action": "rejected"}, start)
        self.breaker(task, "ContextActionPolicyViolation")

    def check_loop(self, task):
        fingerprint = digest(task["candidate"]["changes"])
        state = self.control(task)
        previous_failure = state["failed_candidates"].get(fingerprint)
        if self.effective_policy(task).deduplicate and previous_failure:
            attempt = task["attempts"]
            error = ToolError("RepeatedFailedCandidate", "candidate is byte-identical to an earlier pytest failure",
                              True)
            if state.get("last_duplicate_attempt") != attempt:
                state["duplicate_candidates"] += 1
                state["last_duplicate_attempt"] = attempt
                self.store.save(task, "loop_detected", {"fingerprint": fingerprint,
                                "first_attempt": previous_failure["attempt"], "attempt": attempt, **error.packet()})
            if state["duplicate_candidates"] >= 2 or attempt >= MAX_ATTEMPTS:
                self.breaker(task, "RepeatedFailedCandidate", error)
            self.reflect(task, error, previous_failure["output"])
            return True
        return False

    def reflect(self, task, error, output=""):
        state = self.control(task)
        if task["attempts"] >= MAX_ATTEMPTS or state["reflections"] >= self.effective_policy(task).reflection_limit:
            self.breaker(task, "ReflectionLimit", error)
        candidate = task.pop("candidate", {})
        strategy = {
            "Timeout": "avoid the expensive or hanging behavior and use a bounded implementation",
            "RepeatedFailedCandidate": "reuse the failed candidate's evidence and propose a different change",
            "TestFailed": "use the failed assertion to revise the affected behavior",
            "IssueCheckFailed": "use the observed and expected values to revise the affected behavior",
        }.get(error.error_type, "retry the proposal using the classified tool error")
        state["reflections"] += 1
        task["feedback"] = {
            **error.packet(), "previous_diff": candidate.get("diff", "")[:4500], "output": output[-2800:],
            "previous_attempt": task["attempts"], "strategy": strategy,
        }
        task["status"] = "submitted"
        self.store.save(task, "reflection", {"reflection": state["reflections"], **task["feedback"]})

    def run_issue_check(self, task, files, phase, changes=None):
        return self.require(
            task, "issue_check", {"phase": phase, "image": task["image"], "base_sha": task["base_sha"]},
            lambda: reproduction.check(self.runner, self.profile, task["image"], files,
                                       changes or {}, task["reproduction"]["spec"]),
        )

    def test(self, task, files, start):
        if self.check_loop(task):
            return
        candidate = task["candidate"]
        snapshot = archive(files, candidate["changes"])
        archive_sha = hashlib.sha256(snapshot).hexdigest()

        def run():
            report = self.runner.run(self.profile, task["image"], snapshot)
            if report["archive_sha256"] != archive_sha or report["sandbox"] != task["image"]:
                raise PolicyError("test evidence does not match the candidate snapshot")
            return report

        def error_for(report):
            if report["status"] == "passed":
                return None
            if report["status"] == "timeout":
                return ToolError("Timeout", "pytest reached the configured deadline", True)
            return ToolError("TestFailed", "pytest did not produce passing evidence", True)

        outcome = self.invoke(task, "pytest", {"image": task["image"], "archive_sha256": archive_sha,
                                              "test_path": self.profile.tests,
                                              "timeout_seconds": self.profile.test_timeout}, run,
                              application_error=error_for)
        result = outcome.value
        if result:
            task["test"] = result
        if not outcome.error:
            if "reproduction" in task:
                check = self.run_issue_check(task, files, "candidate", candidate["changes"])
                fingerprint = digest(candidate["changes"])
                task["issue_check"].update(candidate=check, candidate_digest=fingerprint, attempt=task["attempts"])
                self.record(task, "issue_check.candidate", check, start)
                if check["verdict"] != "matched":
                    if check["verdict"] != "mismatch":
                        self.breaker(task, "IssueCheckUnavailable")
                    spec = task["reproduction"]["spec"]
                    feedback = f'Observed {check["actual"]!r}, expected {spec["expected"]!r}'
                    self.control(task)["failed_candidates"][fingerprint] = {
                        "attempt": task["attempts"], "output": feedback,
                    }
                    self.reflect(task, ToolError("IssueCheckFailed", "candidate does not fix the Issue", True),
                                 feedback)
                    return
            task["status"] = "pending_approval"
            task["review_digest"] = review_digest(task)
            self.record(task, "test", {"attempt": task["attempts"], **result,
                                       "review_digest": task["review_digest"]}, start)
            return
        error = outcome.error
        output = result["output"] if result else ""
        counts = (result or {}).get("pytest") or {}
        if error.error_type == "TestFailed" and counts.get("pytest_exit") == 1 and counts.get("failures", 0) > 0:
            self.control(task)["failed_candidates"][digest(candidate["changes"])] = {
                "attempt": task["attempts"], "output": output[-2800:],
            }
        self.record(task, "test", {"attempt": task["attempts"], **(result or {}), "error": error.packet()}, start)
        self.defer_or_stop(task, "pytest", error)
        self.reflect(task, error, output)

    def decide(self, task_id, decision, expected, actor, note=""):
        with self.store.lock(task_id):
            task = self.checked(task_id)
            start = time.monotonic()
            if decision not in {"approve", "reject"} or not actor or len(actor) > 200 or len(note) > 1000:
                raise PolicyError("invalid review decision")
            if task["status"] != "pending_approval":
                raise AgentError("task is not awaiting review")
            actual = review_digest(task)
            if not hmac.compare_digest(actual, task["review_digest"]) or not hmac.compare_digest(
                actual.encode(), expected.encode()
            ):
                raise AgentError("review fingerprint changed. Reload the diff before deciding.")
            if task["test"]["status"] != "passed" or not issue_verified(task):
                raise AgentError("a passing test run is required")
            audit = {"decision": decision, "digest": actual, "actor": actor, "note": note, "at": now()}
            task["approval"] = audit
            if decision == "reject":
                task["status"] = "rejected"
                task.pop("candidate")
            elif task["target"] == "local":
                task["status"] = "reviewed"
            else:
                task["status"] = "approved"
            self.record(task, "review", audit, start)
            return task

    def publish(self, task):
        start = time.monotonic()
        candidate = task["candidate"]
        approval = task.get("approval", {})
        if (
            task["target"] != self.publisher.name or task["test"]["status"] != "passed" or not issue_verified(task)
            or approval.get("decision") != "approve" or approval.get("digest") != review_digest(task)
            or task["review_digest"] != approval["digest"]
        ):
            raise AgentError("publication requires approval of this exact candidate")
        files = self.require(task, "git_snapshot", {"base_sha": task["base_sha"]},
                             lambda: self.repo.snapshot(task["base_sha"]))
        if render_diff(files, candidate["changes"]) != candidate["diff"] or hashlib.sha256(
            archive(files, candidate["changes"])
        ).hexdigest() != task["test"]["archive_sha256"]:
            raise AgentError("published candidate must match the reviewed and tested snapshot")
        if task["status"] == "approved":
            task["status"] = "publishing"
            self.record(task, "publish_started", {"digest": approval["digest"]}, start)
        result = self.invoke(task, "publish_pr", {"target": task["target"], "digest": approval["digest"],
                                                 "base_sha": task["base_sha"]},
                             lambda: self.publisher.publish(self.profile, task, files))
        if result.error:
            self.defer_or_stop(task, "publish_pr", result.error)
            raise AgentError(result.error.message)
        task["publication"] = result.value
        task["status"] = "pr_created"
        self.record(task, "publish", task["publication"], start)

    def observe_merge(self, task_id):
        with self.store.lock(task_id):
            task = self.checked(task_id)
            if task["status"] != "pr_created" or task["target"] != "github":
                raise AgentError("merge observation requires a published GitHub PR")
            start = time.monotonic()
            number = task["publication"]["number"]
            try:
                files = self.repo.snapshot(task["base_sha"])
                github = GitHub(self.profile.github, os.environ.get("GITHUB_READ_TOKEN"))
                result = read_merge_outcome(github, task, files)
            except Exception as exc:
                result = tool_error(exc).packet()
            self.record(task, "merge_observed", {"pr": number, **result}, start)
            return result
