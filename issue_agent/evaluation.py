from __future__ import annotations

import math
import statistics
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from itertools import zip_longest
from pathlib import Path

from .adapters import DeepSeekPlanner
from .control import ControlPolicy, trace_timing
from .core import AgentError, Blob, Profile, SHA, archive
from .fixtures import CASES, FixturePlanner, FixturePublisher, fixture, verification
from .holdout import HOLDOUT
from .mcp_server import MCPRepositorySearch
from .workflow import Workflow

ALL_CASES = CASES + HOLDOUT
LOOPS = ("holdout_repeat", "holdout_aba", "holdout_repeat_recovers")
STOP_REASONS = {
    "timeout": "ConsecutiveToolFailures", "model_timeout": "ConsecutiveToolFailures",
    "test": "PatchPolicyViolation", "overscope": "PatchPolicyViolation", "defer": "ModelDeferred",
    "duplicate": "RepeatedFailedCandidate", "aba": "RepeatedFailedCandidate",
    "budget": "MaxIterationLimit", "permission": "PermissionDenied",
}


class RecoveringSearch(MCPRepositorySearch):
    def __init__(self):
        self.failed = False

    def find(self, profile, revision, query, limit=6):
        if not self.failed:
            self.failed = True
            raise TimeoutError("synthetic MCP transport deadline")
        return super().find(profile, revision, query, limit)


def score_components(case, task, trace, *, planner_name, deduplicate, profile):
    dispatches = [row["data"] for row in trace if row["step"] == "tool.dispatch"]
    common = {"search_repository", "model", "pytest", "publish_pr"}
    observed = [row["tool"] for row in dispatches if row["tool"] in common]
    expected = []
    if case.mode == "search_failure":
        expected.append("search_repository")
    attempts = case.attempts if planner_name == "fixture" else max(1, task["attempts"])
    for attempt in range(1, attempts + 1):
        expected += ["search_repository", "model"]
        no_test = case.mode in {"test", "overscope", "defer", "model_timeout", "permission", "budget"}
        no_test |= case.mode == "transient_model" and attempt == 1
        no_test |= deduplicate and (
            (case.mode == "duplicate" and attempt > 1)
            or (case.mode == "aba" and attempt == 3)
            or (case.mode == "duplicate_recovers" and attempt == 2)
        )
        if not no_test:
            expected.append("pytest")
    if case.terminal == "pr_created" and not (case.mode == "blind" and planner_name == "fixture"):
        expected += ["publish_pr"] * (2 if case.mode == "recovery" else 1)

    target_paths = {item.path for item in case.fixes}
    parameter_checks = []
    for row in dispatches:
        name, params = row["tool"], row["params"]
        if name == "search_repository":
            parameter_checks.append(
                params["base_sha"] == task["base_sha"] and params["limit"] == 6
                and case.title in params["query"] and 0 < len(params["query"]) <= 6000
                and params["transport"] == "mcp_stdio"
            )
        elif name == "model":
            find = next((item for item in trace if item["step"] == "locate"
                         and item["data"]["attempt"] == params["attempt"]), None)
            parameter_checks.append(
                find is not None and params["files"] == find["data"]["paths"]
                and (case.mode == "defer" or target_paths.issubset(params["files"]))
            )
        elif name == "pytest":
            parameter_checks.append(
                params["image"] == task["image"] and len(params["archive_sha256"]) == 64
                and params["test_path"] == profile.tests and params["timeout_seconds"] == profile.test_timeout
            )
        elif name == "publish_pr":
            parameter_checks.append(
                params["target"] == "demo" and params["digest"] == task.get("approval", {}).get("digest")
                and SHA.fullmatch(params["base_sha"]) is not None and params["base_sha"] == task["base_sha"]
            )
    initial = next((row["data"] for row in trace if row["step"] == "locate"), {})
    hits = {item["path"] for item in initial.get("matches", [])}
    return {
        "route_expected": expected, "route_observed": observed,
        "tool_choice_correct": sum(a == b for a, b in zip_longest(observed, expected)),
        "tool_choice_total": max(len(observed), len(expected)),
        "parameter_correct": sum(parameter_checks), "parameter_total": len(parameter_checks),
        "retrieval_hits": len(hits & target_paths) if case.mode != "defer" else 0,
        "retrieval_targets": len(target_paths) if case.mode != "defer" else 0,
    }


def exercise(case, directory, planner_name="fixture", prices=(None, None), *, deduplicate=True):
    repo = directory / "repo"
    if not repo.exists():
        fixture(case, repo)
    profile = Profile(repo, directory / "state.sqlite3", test_timeout=3 if case.mode == "timeout" else 35,
                      input_usd_per_million=prices[0], output_usd_per_million=prices[1])
    planner = FixturePlanner(case) if planner_name == "fixture" else DeepSeekPlanner()
    publisher = FixturePublisher(directory / "receipts", fail_once=case.mode == "recovery")
    searcher = RecoveringSearch() if case.mode == "search_failure" else None
    policy = ControlPolicy(max_iterations=5 if case.mode == "budget" else 24, deduplicate=deduplicate)
    workflow = Workflow(profile, planner=planner, publisher=publisher, searcher=searcher, policy=policy, adaptive=False)
    start = time.monotonic()
    task_id = workflow.submit(case.issue(), target="demo")["id"]
    oracle = None
    sandbox_passed = False
    error = None
    try:
        task = workflow.resume(task_id)
        if task["status"] == "pending_approval":
            sandbox_passed = True
            files = workflow.repo.snapshot(task["base_sha"])
            files["tests/test_issue.py"] = Blob("100644", verification(case, case.oracle).encode())
            hidden = workflow.runner.run(profile, task["image"], archive(files, task["candidate"]["changes"]))
            oracle = hidden["status"] == "passed"
            decision = "reject" if case.mode == "reject" or not oracle else "approve"
            task = workflow.decide(task_id, decision, task["review_digest"], "eval-reviewer")
            if task["status"] == "approved":
                try:
                    task = workflow.resume(task_id)
                except AgentError as exc:
                    if case.mode != "recovery" or "simulated connection loss" not in str(exc):
                        raise
                    workflow = Workflow(profile, planner=planner, publisher=publisher, policy=policy, adaptive=False)
                    task = workflow.resume(task_id)
    except AgentError as exc:
        error = str(exc)
        task = workflow.store.get(task_id)

    trace = workflow.store.trace(task_id)
    test_spans = [span["data"] for span in trace if span["step"] == "test"]
    usage = [span["data"]["usage"] for span in trace if span["step"] == "model"]
    model_costs = [item["cost_usd_estimate"] for item in usage]
    receipts = list((directory / "receipts").glob(task_id + ".txt"))
    retries_ok = (
        planner_name == "deepseek" or task["attempts"] == case.attempts
    )
    expected_stop = STOP_REASONS.get(case.mode)
    if not deduplicate and case.mode in {"duplicate", "aba"}:
        expected_stop = "ConsecutiveToolFailures"
    actual_stop = task.get("stop", {}).get("reason")
    correct_stop = (
        task["status"] == "needs_human" and actual_stop == expected_stop and not receipts
        if expected_stop else None
    )
    mode_ok = (
        (case.mode != "timeout" or [item.get("status") for item in test_spans] == ["timeout"] * 3)
        and (case.mode != "retry" or [item.get("status") for item in test_spans] == ["failed", "failed", "passed"])
        and (case.mode not in {"test", "overscope"} or not test_spans)
        and (case.mode != "recovery" or any(span["step"] == "interrupted" for span in trace))
        and (correct_stop is not False)
    )
    passed = (
        error is None and task["status"] == case.terminal and retries_ok and mode_ok
        and len(receipts) == int(case.terminal == "pr_created")
        and (case.terminal != "pr_created" or oracle is True)
    )
    control = task.get("control", {})
    dispatched = [span["data"] for span in trace if span["step"] == "tool.dispatch"]
    return {
        "case": case.name, "category": case.category, "trace_id": task_id,
        "split": "holdout" if case in HOLDOUT else "dev",
        "state_file": str(profile.state), "attempts": task["attempts"],
        "sandbox_image": task.get("image"),
        "expected_status": case.terminal, "status": task["status"], "passed": passed,
        "visible_pass": sandbox_passed, "oracle_pass": oracle, "error": error,
        "needs_takeover": task["status"] not in {"pr_created", "reviewed"} and case.mode != "reject",
        "steps": len(dispatched), "spans": len(trace), "latency_ms": round((time.monotonic() - start) * 1000),
        "test_runs": sum(row["tool"] == "pytest" for row in dispatched),
        "stop_reason": actual_stop, "expected_stop": expected_stop, "correct_stop": correct_stop,
        "duplicate_tests_skipped": control.get("duplicate_candidates", 0),
        "redundant_test_runs": len(test_spans) - len({
            test.get("archive_sha256") or f"tool-error-{test['attempt']}" for test in test_spans
        }),
        "components": score_components(case, task, trace, planner_name=planner_name,
                                       deduplicate=deduplicate, profile=profile),
        "timing": trace_timing(trace),
        "input_tokens": sum(item.get("input_tokens") or 0 for item in usage),
        "output_tokens": sum(item.get("output_tokens") or 0 for item in usage),
        "cost_usd_estimate": 0.0 if planner_name == "fixture" else sum(model_costs) if model_costs and all(
            item is not None for item in model_costs
        ) else None,
    }


def evaluate(directory: Path, k, *, planner="fixture", case_names=(), prices=(None, None), progress=None,
             split="all", jobs=1, deduplicate=True):
    corpus = {"all": ALL_CASES, "dev": CASES, "holdout": HOLDOUT}[split]
    cases = [case for case in corpus if not case_names or case.name in case_names]
    if set(case_names).difference(case.name for case in cases):
        raise AgentError("unrecognized golden case name")
    if planner == "deepseek":
        if case_names and any(case.mode not in {"repair", "dirty", "blind"} for case in cases):
            raise AgentError("live-model evaluation accepts repair, dirty issue, and hidden-oracle cases")
        cases = [case for case in cases if case.mode in {"repair", "dirty", "blind"}]
    run = directory.resolve() / uuid.uuid4().hex
    if not cases:
        raise AgentError("no eligible cases in this split")

    def run_case(case):
        return [exercise(case, run / case.name, planner, prices, deduplicate=deduplicate) for _ in range(k)]

    by_case = {}
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = {pool.submit(run_case, case): case.name for case in cases}
        for future in as_completed(futures):
            name = futures[future]
            by_case[name] = future.result()
            if progress:
                progress(name, sum(item["passed"] for item in by_case[name]), k)
    rows = [item for case in cases for item in by_case[case.name]]
    latencies = sorted(item["latency_ms"] for item in rows)
    costs = [item["cost_usd_estimate"] for item in rows]
    oracle_runs = [item for item in rows if item["oracle_pass"] is not None]
    should_stop = [row for row in rows if row["expected_stop"] is not None]
    repairable = [row for row in rows if row["expected_status"] == "pr_created"]

    def ratio(numerator, denominator):
        total = sum(row["components"][denominator] for row in rows)
        return sum(row["components"][numerator] for row in rows) / total if total else None

    metrics = {
        "cases": len(cases), "trials": len(rows), "k": k,
        "pass_power_k": sum(all(item["passed"] for item in rows if item["case"] == case.name)
                            for case in cases) / len(cases),
        "trial_pass_rate": statistics.mean(item["passed"] for item in rows),
        "task_success_rate": statistics.mean(row["status"] == "pr_created" for row in repairable) if repairable else None,
        "correct_failure_rate": statistics.mean(row["correct_stop"] for row in should_stop) if should_stop else None,
        "expected_failures": len(should_stop),
        "tool_selection_accuracy": ratio("tool_choice_correct", "tool_choice_total"),
        "tool_parameter_accuracy": ratio("parameter_correct", "parameter_total"),
        "retrieval_recall_at_6": ratio("retrieval_hits", "retrieval_targets"),
        "independent_test_pass_rate": statistics.mean(row["oracle_pass"] is True for row in repairable) if repairable else None,
        "merged_pr_diff_line_ratio": None,
        "visible_test_pass_rate": statistics.mean(item["visible_pass"] for item in rows),
        "oracle_pass_rate_given_visible_pass": (
            statistics.mean(item["oracle_pass"] for item in oracle_runs) if oracle_runs else None
        ),
        "takeover_rate": statistics.mean(item["needs_takeover"] for item in rows),
        "mean_steps": statistics.mean(item["steps"] for item in rows),
        "mean_retrieval_ms": statistics.mean(row["timing"]["retrieval_ms"] for row in rows),
        "pytest_calls": sum(row["test_runs"] for row in rows),
        "redundant_pytest_calls": sum(row["redundant_test_runs"] for row in rows),
        "latency_p95_ms": latencies[math.ceil(.95 * len(latencies)) - 1],
        "estimated_mean_task_cost_usd": statistics.mean(costs) if all(cost is not None for cost in costs) else None,
    }
    return {"schema_version": 2, "planner": planner, "split": split, "jobs": jobs,
            "deduplicate": deduplicate, "run_directory": str(run), "metrics": metrics, "trials": rows}


def loop_experiment(directory, k, progress=None):
    reports = {}
    for name, enabled in (("baseline", False), ("guarded", True)):
        reports[name] = evaluate(directory, k, case_names=LOOPS, split="holdout",
                                 deduplicate=enabled, progress=progress)
    rows = [row for report in reports.values() for row in report["trials"]]
    if len({row["sandbox_image"] for row in rows}) != 1 or not all(row["passed"] for row in rows):
        raise AgentError("experiment requires a single sandbox image and correct outcomes in both arms")
    before, after = (reports[name]["metrics"] for name in ("baseline", "guarded"))
    keys = ("pytest_calls", "redundant_pytest_calls", "mean_steps", "latency_p95_ms",
            "task_success_rate", "correct_failure_rate")
    return {"design": "bounded baseline vs same harness with failed-candidate reuse", **reports,
            "delta": {key: after[key] - before[key] for key in keys}}
