"""Replay closed upstream bug reports with the normal Docker and review workflow."""

from __future__ import annotations

import hashlib
import io
import json
import stat
import statistics
import sys
import time
import urllib.request
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

from .adapters import DeepSeekPlanner
from .context import function_ranges
from .context_holdout import CONTEXT_HOLDOUT, FOLLOWUP_QUERIES
from .control import trace_timing
from .core import AgentError, Blob, MAX_REPO_BYTES, Profile, Repository, archive, capture, safe_path
from .history_cases import CASES, HOLDOUT
from .public_cases import PUBLIC_CASES
from .mcp_server import MCPRepositorySearch
from .runner import DockerRunner
from .workflow import MAX_ATTEMPTS, Workflow

HUMANIZE_WHEELS = {
    "2ddb5903cdc1c7e6eb6b083f4f99f73db50aecd9": (
        "4.15.0", "b1186eb9f5a9749cd9cb8565aee77919dd7c8d076161cf44d70e59e3301e1769"),
    "3c577d7650508d52aa2982e930b0e744c343082f": (
        "4.16.0", "353eb2f34c09d098b2880eee8bef21832eae6d174f48c5762fff7e5fcb74d01d"),
}


def humanize_build_artifacts(root, revision):
    version, expected = HUMANIZE_WHEELS[revision]
    directory = root / "wheels"
    path = directory / f"humanize-{version}-py3-none-any.whl"
    if not path.exists():
        directory.mkdir(parents=True, exist_ok=True)
        result = capture([sys.executable, "-m", "pip", "download", "--disable-pip-version-check",
                          "--only-binary=:all:", "--no-deps", "--dest", str(directory), f"humanize=={version}"],
                         timeout=40, limit=2000)
        if result.code or result.timed_out:
            raise AgentError("could not download the pinned humanize wheel")
    wheel = path.read_bytes()
    if hashlib.sha256(wheel).hexdigest() != expected:
        raise AgentError("humanize wheel checksum mismatch")
    with zipfile.ZipFile(io.BytesIO(wheel)) as package:
        return {"src/" + name: Blob("100644", package.read(name)) for name in package.namelist()
                if name == "humanize/_version.py" or (name.startswith("humanize/locale/")
                    and name.endswith(".mo") and safe_path(name))}


def upstream_files(root, upstream, revision):
    cache = root / "archives" / (revision + ".zip")
    if not cache.exists():
        url = f"https://codeload.github.com/{upstream.repository}/zip/{revision}"
        with urllib.request.urlopen(url, timeout=35) as response:
            raw = response.read(MAX_REPO_BYTES + 1)
    else:
        with cache.open("rb") as handle:
            raw = handle.read(MAX_REPO_BYTES + 1)
    files = archive_files(upstream, revision, raw)
    if revision in HUMANIZE_WHEELS:
        for name, blob in humanize_build_artifacts(root, revision).items():
            files.setdefault(name, blob)
    if not cache.exists():
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(raw)
    return files, hashlib.sha256(raw).hexdigest()


def archive_files(upstream, revision, raw):
    """Select the same pinned files for replay and offline search, without network access."""
    if len(raw) > MAX_REPO_BYTES:
        raise AgentError("upstream archive exceeds download limit")
    files = {}
    tests = {f"{upstream.test_directory}/{name}": f"tests/{name}"
             for name in (*upstream.original_tests, "__init__.py", "conftest.py")}
    # These two pinned semver fixtures are Git symlinks to runnable doc examples.
    # Replay their exact archive contents as ordinary files in the test directory.
    fixture_sources = {}
    if upstream.repository == "python-semver/python-semver":
        fixture_sources = {
            f"docs/advanced/{name}": f"tests/{name}"
            for name in ("coerce.py", "semverwithvprefix.py") if f"tests/{name}" in tests
        }
    fixture_links = {path: source for source, path in fixture_sources.items()}
    seen_links = set()
    total = 0
    with zipfile.ZipFile(io.BytesIO(raw)) as source:
        if source.comment != revision.encode("ascii"):
            raise AgentError("upstream archive does not declare the pinned commit")
        for entry in source.infolist():
            _, _, path = entry.filename.partition("/")
            if path in fixture_links:
                target = ("../" + fixture_links[path]).encode("ascii")
                if (path in seen_links or not stat.S_ISLNK(entry.external_attr >> 16)
                        or entry.file_size != len(target) or source.read(entry) != target):
                    raise AgentError("unexpected link in the pinned upstream test fixtures")
                seen_links.add(path)
                continue
            if path in fixture_sources:
                if stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG):
                    raise AgentError("pinned upstream test fixture is not an ordinary file")
                path = fixture_sources[path]
            elif entry.is_dir() or not (path.startswith(upstream.source) or path in tests):
                continue
            path = tests.get(path, path)
            total += entry.file_size
            if not safe_path(path) or path in files or total > MAX_REPO_BYTES:
                raise AgentError("unsupported upstream archive entry")
            files[path] = Blob("100644", source.read(entry))
    if seen_links != fixture_links.keys() or not seen_links <= files.keys():
        raise AgentError("missing link or target in the pinned upstream test fixtures")
    return files


def local_snapshot(directory, files, upstream_sha):
    directory.mkdir(parents=True)
    for name, blob in files.items():
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(blob.raw)
    repository = Repository(directory)
    repository.git("init", "--initial-branch=main")
    repository.git("-c", "core.autocrlf=false", "add", "--all")
    repository.git("-c", "user.name=History replay", "-c", "user.email=replay@example.invalid",
                   "-c", "commit.gpgsign=false", "-c", f"core.hooksPath={directory / '.no-hooks'}",
                   "commit", "-m", f"Replay source and selected tests from upstream {upstream_sha}")
    return repository


def oracle_report(case, runner, profile, image, files, changes):
    tests = {"replay_oracle/test_regression.py": Blob("100644", case.oracle.encode())}
    return runner.run(replace(profile, tests="replay_oracle"), image, archive({**files, **tests}, changes))


def check_summary(report):
    return {"status": report["status"], "pytest": report["pytest"], "duration_ms": report["duration_ms"]}


def first_recall(located, case, limit):
    ranked = [match["path"] for match in located.get("matches", [])][:limit]
    return len(set(ranked).intersection(case.files)) / len(case.files)


def symbol_hits(case, files, locations):
    ranges = [(path, begin, end) for path, symbol in case.symbols
              for name, begin, end in function_ranges(files[path].text()) if name == symbol]
    if len(ranges) != len(case.symbols):
        raise AgentError(f"{case.name}: target functions must identify unique definitions in the pinned snapshot")
    seen = sum(any(low <= begin and end <= high
                   for location in locations for low, high in location.get("context_ranges", {}).get(path, []))
               for path, begin, end in ranges)
    return {"shown": seen, "targets": len(ranges)}


class FixedFollowupPlanner(DeepSeekPlanner):
    """Use a common query for attempt one, then delegate repairs to DeepSeek."""

    def __init__(self, query):
        self.query = query

    def propose_action(self, profile, issue, context, attempt, feedback, search_available):
        if attempt == 1 and search_available:
            return {
                "action": "search", "query": self.query,
                "reason": "Use the preselected query to compare context strategies.",
            }, {"provider": "fixed_followup"}
        return super().propose_action(profile, issue, context, attempt, feedback, search_available)


def replay_case(case, profile, image, base, files, runner, state, mode, adaptive, context_strategy,
                *, followup_query=None):
    planner = FixedFollowupPlanner(followup_query) if followup_query else None
    workflow = Workflow(replace(profile, state=state), runner=runner, adaptive=adaptive,
                        context_strategy=context_strategy, planner=planner)
    task = workflow.submit({"title": case.title, "body": case.body}, base=base)
    start = time.monotonic()
    error = None
    try:
        task = workflow.resume(task["id"])
    except AgentError as exc:
        error = str(exc)
        task = workflow.store.get(task["id"])
    review_ms = round((time.monotonic() - start) * 1000)
    spans = workflow.store.trace(task["id"])
    locations = [s["data"] for s in spans if s["step"] == "locate"]
    first = locations[0] if locations else {}
    last = locations[-1] if locations else {}
    followup = next((location for location in locations if location.get("focused")), None)
    model_rows = [s["data"] for s in spans if s["step"] == "model"]
    passed, oracle = False, None
    if task["status"] == "pending_approval":
        oracle = oracle_report(case, runner, profile, image, files, task["candidate"]["changes"])
        passed = oracle["status"] == "passed"
    usages = [r["usage"] for r in model_rows if r.get("usage")]
    scripted_attempts = sum(usage.get("provider") == "fixed_followup" for usage in usages)
    return {
        "case": case.name, "mode": mode,
        "passed": passed, "status": task["status"], "stop": task.get("stop", {}).get("reason"),
        "error": error, "original_tests_passed": task["status"] == "pending_approval",
        "independent_check": check_summary(oracle) if oracle else None,
        "first_recall_at_1": first_recall(first, case, 1),
        "first_recall_at_3": first_recall(first, case, 3),
        "final_context_recall": len(set(last.get("editable", [])).intersection(case.files)) / len(case.files),
        "function_coverage": symbol_hits(case, files, locations),
        "model_calls": task["attempts"] - scripted_attempts, "focused_search": bool(task.get("search_used")),
        "focused_context": {"strategy": followup["context_strategy"],
                            "function_coverage": symbol_hits(case, files, [followup])} if followup else None,
        "clarification": bool(task.get("clarification")),
        "usage_complete": len(usages) == task["attempts"] and task["attempts"] > scripted_attempts and all(
            u.get("provider") == "fixed_followup" or (
                type(u.get("input_tokens")) is int and u["input_tokens"] > 0
                and type(u.get("output_tokens")) is int and u["output_tokens"] >= 0) for u in usages),
        "input_tokens": sum(u.get("input_tokens") or 0 for u in usages),
        "output_tokens": sum(u.get("output_tokens") or 0 for u in usages),
        "review_ms": review_ms, "timing": trace_timing(spans), "trace_id": task["id"],
        "state_file": str(state),
        "actions": [row.get("action") or ("invalid_proposal" if row.get("response_issue") else "patch")
                    for row in model_rows],
    }


def public_report(report):
    """Project our generated history report onto measurements, omitting raw errors and trace locations."""
    def pick(record, names):
        return {name: record[name] for name in names.split() if name in record}

    data = pick(report, "schema_version model jobs split k action_budget search_protocol candidate_mode "
                        "eligible modes gate comparison")
    if "model_preflight" in report:
        data["model_preflight"] = pick(report["model_preflight"], "status reason http_status")
    data["cases"] = []
    for row in report["cases"]:
        case = pick(row, "case reference old_sha fixed_sha old_zip_sha256 fixed_zip_sha256 "
                         "old_original_tests old_oracle fixed_oracle eligible corpus followup_query")
        case["trials"] = [
            pick(trial, "mode repeat passed status stop original_tests_passed independent_check actions "
                        "first_recall_at_1 first_recall_at_3 final_context_recall function_coverage "
                        "initial_context_function_coverage model_calls focused_search focused_context "
                        "clarification usage_complete input_tokens output_tokens review_ms timing")
            for trial in row["trials"]
        ]
        data["cases"].append(case)
    return data


def select_cases(split, case_names=()):
    corpus = {"dev": CASES, "holdout": HOLDOUT, "context-holdout": CONTEXT_HOLDOUT,
              "all": CASES + HOLDOUT, "public": PUBLIC_CASES}[split]
    cases = [case for case in corpus if not case_names or case.name in case_names]
    if not cases or set(case_names).difference(case.name for case in cases):
        raise AgentError("unrecognized historical case")
    return cases


def replay_history(root, case_names=(), jobs=2, verify_only=False, progress=None, *,
                   split="dev", k=1, compare_context=False, candidate_context="focused-ast",
                   fixed_followup=False, baseline_context="window"):
    if fixed_followup and (split != "context-holdout" or not compare_context or candidate_context != "focused-ast"
                           or baseline_context != "window" or verify_only):
        raise AgentError("fixed follow-up requires the context holdout and a window vs focused-ast repair comparison")
    if compare_context and baseline_context == candidate_context:
        raise AgentError("choose two different context strategies")
    if not compare_context and baseline_context != "window":
        raise AgentError("--baseline-context requires --compare-context")
    cases = select_cases(split, case_names)
    runner = DockerRunner()
    variants = (
        ((baseline_context, True, baseline_context), (candidate_context, True, candidate_context))
        if compare_context else (("fixed", False, "window"), ("adaptive", True, candidate_context)))
    run = root.resolve() / uuid.uuid4().hex
    upstreams = {}
    for upstream in dict.fromkeys(case.upstream for case in cases):
        files, before_zip_sha = upstream_files(root, upstream, upstream.before)
        fixed, fixed_zip_sha = upstream_files(root, upstream, upstream.fixed)
        directory = run / (upstream.repository.split("/")[-1] + "-" + upstream.before[:12])
        repo = local_snapshot(directory / "repo", files, upstream.before)
        profile = Profile(repo.path, directory / "state.sqlite3", editable=(upstream.source,), test_timeout=55)
        base = repo.resolve("main")
        if repo.snapshot(base) != files:
            raise AgentError("local Git adapter altered upstream file bytes")
        image = runner.identify(profile)
        control = runner.run(profile, image, archive(files, {}))
        upstreams[upstream] = (profile, image, base, files, fixed, check_summary(control),
                               before_zip_sha, fixed_zip_sha)
        if progress:
            progress(upstream.repository, "original tests: " + control["status"])

    def run_case(index, case):
        profile, image, base, files, fixed, control, before_hash, fixed_hash = upstreams[case.upstream]
        symbol_hits(case, files, [])
        old = oracle_report(case, runner, profile, image, files, {})
        new = oracle_report(case, runner, profile, image, fixed, {})
        eligible = (control["status"] == "passed" and old["status"] == "failed"
                    and old["pytest"].get("pytest_exit") == 1 and old["pytest"].get("failures", 0) > 0
                    and not old["pytest"].get("errors") and new["status"] == "passed")
        row = {"case": case.name, "reference": case.url, "old_sha": case.upstream.before,
               "fixed_sha": case.upstream.fixed, "old_zip_sha256": before_hash, "fixed_zip_sha256": fixed_hash,
               "sandbox": image, "old_original_tests": control, "old_oracle": check_summary(old),
               "fixed_oracle": check_summary(new), "eligible": eligible,
               "corpus": "public" if case in PUBLIC_CASES else "context-holdout" if case in CONTEXT_HOLDOUT
               else "holdout" if case in HOLDOUT else "dev",
               "trials": []}
        followup_query = FOLLOWUP_QUERIES[case.name] if fixed_followup else None
        if followup_query:
            row["followup_query"] = followup_query
        if progress:
            progress(case.name, "controls passed" if eligible else "controls failed")
        if eligible and not verify_only:
            for repeat in range(1, k + 1):
                arms = variants if (index + repeat) % 2 else tuple(reversed(variants))
                for mode, adaptive, context_strategy in arms:
                    state = profile.state.parent / f"{case.name}-{mode}-{repeat}.sqlite3"
                    trial = replay_case(case, profile, image, base, files, runner, state,
                                        mode, adaptive, context_strategy, followup_query=followup_query)
                    trial["repeat"] = repeat
                    row["trials"].append(trial)
                    if progress:
                        progress(case.name, f"{mode} {repeat}/{k}: " +
                                 ("passed" if trial["passed"] else "unresolved"))
        return row

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = [pool.submit(run_case, index, case) for index, case in enumerate(cases)]
        rows = [future.result() for future in futures]
    modes = {}
    for mode, _, _ in variants:
        trials = [trial for row in rows for trial in row["trials"] if trial["mode"] == mode]
        if trials:
            resolved = sum(t["passed"] for t in trials)
            total_tokens = sum(t["input_tokens"] + t["output_tokens"] for t in trials)
            targets = sum(t["function_coverage"]["targets"] for t in trials)
            covered = sum(t["function_coverage"]["shown"] for t in trials)
            by_case = {row["case"]: [t["passed"] for t in row["trials"] if t["mode"] == mode] for row in rows}
            modes[mode] = {"resolved": resolved, "trials": len(trials),
                           "pass_power_k_cases": sum(len(items) == k and all(items) for items in by_case.values()),
                           "function_coverage": {"shown": covered, "targets": targets},
                           "tokens_per_resolved_trial": round(total_tokens / resolved)
                           if resolved and all(t.get("usage_complete", True) for t in trials) else None,
                           "first_recall_at_1": statistics.mean(t["first_recall_at_1"] for t in trials),
                           "first_recall_at_3": statistics.mean(t["first_recall_at_3"] for t in trials),
                           "final_context_recall": statistics.mean(t["final_context_recall"] for t in trials),
                           "mean_review_ms": round(statistics.mean(t["review_ms"] for t in trials)),
                           "input_tokens": sum(t["input_tokens"] for t in trials),
                           "output_tokens": sum(t["output_tokens"] for t in trials),
                           "focused_searches": sum(t["focused_search"] for t in trials),
                           "clarifications": sum(t["clarification"] for t in trials)}
    return {"schema_version": 2, "model": next(iter(upstreams.values()))[0].model, "jobs": jobs, "split": split, "k": k,
            "action_budget": MAX_ATTEMPTS, "search_protocol": "fixed-first" if fixed_followup else "model-selected",
            "candidate_mode": variants[-1][0],
            "eligible": sum(row["eligible"] for row in rows), "cases": rows, "modes": modes}


def compare_sessions(profile, queries, repeats):
    revision = Repository(profile.repo).resolve(profile.base)
    trials = []
    for index in range(repeats):
        responses = {}
        for reuse in ((False, True) if index % 2 == 0 else (True, False)):
            searcher = MCPRepositorySearch(reuse=reuse)
            timings, evidence = [], []
            batch_started = time.monotonic()
            with searcher.scope(profile, revision):
                for query in queries:
                    started = time.monotonic()
                    response = searcher.find(profile, revision, query)
                    timings.append({**response.pop("timing"),
                                    "lookup_ms": round((time.monotonic() - started) * 1000)})
                    # Index work varies with cache state, even when ranked evidence is identical.
                    retrieval = response.get("retrieval", {})
                    timings[-1].update({key: retrieval.pop(key) for key in
                                       ("index_cache_hit", "embedded_chunks", "reused_chunks") if key in retrieval})
                    evidence.append(response)
            responses[reuse] = evidence
            trials.append({"reuse": reuse, "elapsed_ms": round((time.monotonic() - batch_started) * 1000),
                           "queries": timings})
        if responses[False] != responses[True]:
            raise AgentError("cold and reused MCP sessions returned different evidence")
    return {"revision": revision, "queries": len(queries), "paired_trials": repeats,
            "identical_evidence": True, "trials": trials}
