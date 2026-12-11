"""Compare actual repair outcomes for lexical and local MiniLM repository retrieval."""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import os
import random
import sqlite3
import sys
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path

from . import history
from .adapters import DeepSeekPlanner, issue_data
from .control import ControlPolicy
from .core import AgentError, Profile, archive
from .history_cases import CASES, HOLDOUT
from .mcp_server import MCPRepositorySearch
from .retrieval_eval import score
from .runner import DockerRunner
from .store import Store
from .workflow import CONTEXT_BYTES, MAX_ATTEMPTS


ARMS = ("lexical", "hybrid")
EMBEDDING_MODEL = "fastembed:sentence-transformers/all-MiniLM-L6-v2"
CONTEXT_STRATEGY = "focused-ast"
TOP_K = 3


class PinnedRunner:
    def __init__(self, runner, image):
        self.runner, self.image, self.name = runner, image, runner.name

    def identify(self, profile):
        return self.image

    def run(self, profile, image, snapshot):
        if image != self.image:
            raise AgentError("repair trial requested a different sandbox image")
        return self.runner.run(profile, image, snapshot)


def selected_cases(split, names):
    splits = {"dev": CASES, "holdout": HOLDOUT}
    if split in {"broad_holdout", "all"}:
        from .retrieval_holdout import RETRIEVAL_HOLDOUT

        splits.update(broad_holdout=RETRIEVAL_HOLDOUT, all=CASES + HOLDOUT + RETRIEVAL_HOLDOUT)
    selected = [case for case in splits[split] if not names or case.name in names]
    if not selected or set(names).difference(case.name for case in selected):
        raise AgentError("unrecognized repair evaluation case for the requested split")
    if len({case.name for case in selected}) != len(selected):
        raise AgentError("repair evaluation case names must be unique")
    return selected


def pair_order(cases, repeats, seed):
    """Shuffle case order and alternate arm precedence within each repeated case."""
    rng = random.Random(seed)
    shuffled = list(cases)
    rng.shuffle(shuffled)
    offset = rng.randrange(2)
    return [(case, repeat, ARMS if (index + repeat + offset) % 2 else tuple(reversed(ARMS)))
            for repeat in range(1, repeats + 1) for index, case in enumerate(shuffled)]


def cached_upstream(root, upstream, revision):
    if not (root / "archives" / f"{revision}.zip").is_file():
        raise FileNotFoundError("cached source archive is missing")
    if revision in history.HUMANIZE_WHEELS:
        version = history.HUMANIZE_WHEELS[revision][0]
        if not (root / "wheels" / f"humanize-{version}-py3-none-any.whl").is_file():
            raise FileNotFoundError("cached build artifact is missing")
    return history.upstream_files(root, upstream, revision)


def prepare_upstream(root, directory, upstream, runner, model, *, fetch_archives=False):
    load = history.upstream_files if fetch_archives else cached_upstream
    before, old_hash = load(root, upstream, upstream.before)
    fixed, fixed_hash = load(root, upstream, upstream.fixed)
    repository = history.local_snapshot(directory / "repo", before, upstream.before)
    profile = Profile(repository.path, directory / "unused.sqlite3", model=model,
                      editable=(upstream.source,), test_timeout=55, retrieval_mode="lexical")
    base = repository.resolve("main")
    if repository.snapshot(base) != before:
        raise AgentError("local Git adapter altered the pinned source snapshot")
    originals = history.check_summary(runner.run(profile, runner.image, archive(before, {})))
    return profile, base, before, fixed, old_hash, fixed_hash, originals


def hybrid_profile(profile, model_cache):
    return replace(profile, retrieval_mode="hybrid", embedding_model=EMBEDDING_MODEL, model_cache=model_cache)


def is_hybrid_evidence(metadata):
    return (metadata.get("strategy") == "hybrid" and metadata.get("embedding_model") == EMBEDDING_MODEL
            and metadata.get("embedding_kind") == "pretrained_local" and metadata.get("vector_store") == "sqlite-vec")


def warm_index(profile, base):
    result = MCPRepositorySearch(reuse=False).find(profile, base, "Python module", limit=1)
    metadata = result.get("retrieval") or {}
    if not is_hybrid_evidence(metadata):
        raise AgentError("warmup did not use the expected MiniLM retrieval backend")
    return {key: metadata[key] for key in ("strategy", "embedding_model", "embedding_kind", "vector_store",
                                          "indexed_chunks", "index_cache_hit") if key in metadata}


def audit_trial(case, profile, image, base, files, trial):
    """Use persisted business and tool evidence to check which arm actually ran."""
    store = Store(profile.state)
    task = store.get(trial["trace_id"])
    spans = store.trace(task["id"])
    violations = []
    if (len(store.list()) != 1 or task["target"] != "local" or task["base_sha"] != base
            or task["profile"] != profile.binding() or task["image"] != image
            or task["issue"] != issue_data(case.title, case.body)
            or task["planner"] != DeepSeekPlanner.name or task["runner"] != DockerRunner.name
            or task["adaptive"] is not True or task["context_strategy"] != CONTEXT_STRATEGY
            or task["control_policy"] != asdict(ControlPolicy()) or task["attempts"] > MAX_ATTEMPTS):
        violations.append("task_configuration_changed")
    if (task.get("approval") or task.get("publication")
            or task["status"] in {"approved", "publishing", "reviewed", "rejected", "pr_created"}
            or any(span["step"] in {"review", "publish", "publish_started"}
                   or span["data"].get("tool") == "publish_pr" for span in spans)):
        violations.append("approval_or_publication")
    if trial.get("error") or task["status"] not in {"pending_approval", "needs_human"}:
        violations.append("workflow_incomplete")

    locations = [span["data"] for span in spans if span["step"] == "locate"]
    retrieval = [{key: metadata[key] for key in ("strategy", "embedding_model", "embedding_kind", "vector_store",
                                                 "index_cache_hit", "fallback_reason") if key in metadata}
                 for location in locations for metadata in (location.get("retrieval") or {},)]
    if any(info.get("strategy") == "lexical_fallback" for info in retrieval):
        violations.append("retrieval_fallback")
    if (not retrieval or any(info.get("strategy") != profile.retrieval_mode for info in retrieval)
            or (profile.retrieval_mode == "hybrid" and not all(map(is_hybrid_evidence, retrieval)))
            or any(row.get("base_sha") != base or row.get("transport") != "mcp_stdio" for row in locations)):
        violations.append("retrieval_arm_unverified")
    tool_results = [span["data"] for span in spans if span["step"] == "tool.result"]
    if any(row["tool"] == "search_repository" and row["status"] != "ok" for row in tool_results):
        violations.append("retrieval_tool_failed")
    if any(row["tool"] == "pytest" and row["status"] != "ok"
           and row.get("error_type") not in {"TestFailed", "Timeout"} for row in tool_results):
        violations.append("sandbox_tool_failed")

    model_results = [row for row in tool_results if row["tool"] == "model"]
    failed_model = [row for row in model_results if row["status"] != "ok"]
    model_errors = sorted({row.get("error_type", "Unknown") for row in failed_model})
    model_rows = [span["data"] for span in spans if span["step"] == "model"]
    bad_proposals = {row["attempt"] for row in model_rows
                     if row.get("response_issue") in {"incomplete_completion", "invalid_json"}}
    if any(row.get("params", {}).get("attempt") not in bad_proposals for row in failed_model):
        violations.append("repair_model_transport_failed")
    usage = [row["usage"] for row in model_rows if isinstance(row.get("usage"), dict)]
    model_ids = sorted({row["model"] for row in usage if isinstance(row.get("model"), str) and row["model"]})
    if len(model_ids) > 1 or any(row.get("provider") != DeepSeekPlanner.name for row in usage):
        violations.append("repair_model_changed")
    counted_usage = [row for row in usage if all(type(row.get(key)) is int and row[key] >= 0
                                                for key in ("input_tokens", "output_tokens"))]
    usage_complete = len(counted_usage) == len(model_results) == task["attempts"]
    first = locations[0] if locations else {}
    first_source = score(case, files, first.get("matches", []), TOP_K)
    first_source.update(file_targets=len(case.files), function_targets=len(case.symbols))
    output = {key: value for key, value in trial.items() if key not in {"state_file", "error"}}
    output.update(first_source=first_source, retrieval=retrieval, violations=violations,
                  model_response_ids=model_ids, reported_usage_calls=len(counted_usage),
                  model_tool_errors=model_errors,
                  workflow_error=bool(trial.get("error")),
                  input_tokens=sum(row["input_tokens"] for row in counted_usage) if usage_complete else None,
                  output_tokens=sum(row["output_tokens"] for row in counted_usage) if usage_complete else None)
    return output


def proportion(count, total):
    return count / total if total else None


def summarize_pairs(pairs):
    modes = {}
    valid = [pair for pair in pairs if pair["valid"]]
    outcomes = {"both_pass": 0, "lexical_only": 0, "hybrid_only": 0, "both_fail": 0}
    for pair in valid:
        lexical, hybrid = (pair["trials"][arm]["passed"] for arm in ARMS)
        outcome = {(True, True): "both_pass", (True, False): "lexical_only",
                   (False, True): "hybrid_only", (False, False): "both_fail"}[lexical, hybrid]
        outcomes[outcome] += 1
    for arm in ARMS:
        trials = [pair["trials"][arm] for pair in valid]
        passed = sum(trial["passed"] for trial in trials)
        complete = [trial for trial in trials if trial["input_tokens"] is not None and trial["output_tokens"] is not None]
        total = sum(trial["input_tokens"] + trial["output_tokens"] for trial in complete)
        first = [trial["first_source"] for trial in trials]
        context = [trial["function_coverage"] for trial in trials]
        modes[arm] = {
            "trials": len(trials), "passed": passed, "repair_rate": proportion(passed, len(trials)),
            "cases_repaired": len({pair["case"] for pair in valid if pair["trials"][arm]["passed"]}),
            "trials_with_complete_token_usage": len(complete),
            "total_tokens": total if trials and len(complete) == len(trials) else None,
            "total_tokens_per_success": proportion(total, passed) if len(complete) == len(trials) else None,
            "first_file_recall_at_3": proportion(sum(row["file_hits"] for row in first),
                                                  sum(row["file_targets"] for row in first)),
            "first_function_anchor_recall_at_3": proportion(sum(row["function_anchor_hits"] for row in first),
                                                             sum(row["function_targets"] for row in first)),
            "any_context_full_function_recall": proportion(sum(row["shown"] for row in context),
                                                            sum(row["targets"] for row in context)),
        }
    return {"valid_pairs": len(valid), "invalid_pairs": len(pairs) - len(valid), "outcomes": outcomes, "modes": modes}


def evaluate(root, *, split="broad_holdout", cases=(), repeats=1, seed=1, jobs=1, verify_only=False, fetch_archives=False,
             model="deepseek-flash", model_cache=None, runner=None, progress=None):
    if not 1 <= repeats <= 10 or not 1 <= jobs <= 4:
        raise AgentError("provide 1–10 repeats and 1–4 concurrent pairs")
    if not verify_only and (model_cache is None or not model_cache.is_dir()):
        raise AgentError("provide an existing local MiniLM model cache")
    corpus = selected_cases(split, cases)
    root = root.resolve()
    run = root / uuid.uuid4().hex
    runner = runner or DockerRunner()
    runner = PinnedRunner(runner, runner.identify(Profile(run, run / "unused.sqlite3")))
    upstreams, unavailable = {}, {}
    for upstream in dict.fromkeys(case.upstream for case in corpus):
        directory = run / upstream.repository / upstream.before
        try:
            upstreams[upstream] = prepare_upstream(root, directory, upstream, runner, model,
                                                   fetch_archives=fetch_archives)
        except (AgentError, OSError, zipfile.BadZipFile) as exc:
            unavailable[upstream] = type(exc).__name__

    def controls(case):
        upstream = case.upstream
        corpus_name = "dev" if case in CASES else "holdout" if case in HOLDOUT else "broad_holdout"
        row = {"case": case.name, "corpus": corpus_name, "repository": upstream.repository, "reference": case.url,
               "old_sha": upstream.before, "fixed_sha": upstream.fixed, "sandbox": runner.image, "eligible": False,
               "issue": issue_data(case.title, case.body), "target_files": list(case.files),
               "target_functions": [{"path": path, "function": symbol} for path, symbol in case.symbols],
               "oracle_sha256": hashlib.sha256(case.oracle.encode()).hexdigest(), "pairs": []}
        if upstream in unavailable:
            return {**row, "setup_error": unavailable[upstream]}
        profile, base, before, fixed, old_hash, fixed_hash, originals = upstreams[upstream]
        row.update(local_base=base, old_zip_sha256=old_hash, fixed_zip_sha256=fixed_hash, old_original_tests=originals)
        try:
            old = history.check_summary(history.oracle_report(case, runner, profile, runner.image, before, {}))
            new = history.check_summary(history.oracle_report(case, runner, profile, runner.image, fixed, {}))
        except (AgentError, OSError) as exc:
            return {**row, "controls_error": type(exc).__name__}
        eligible = (originals["status"] == "passed" and old["status"] == "failed"
                    and old["pytest"].get("pytest_exit") == 1 and old["pytest"].get("failures", 0) > 0
                    and not old["pytest"].get("errors") and new["status"] == "passed")
        row.update(old_oracle=old, fixed_oracle=new, eligible=eligible)
        if progress:
            progress(case.name, "controls passed" if eligible else "controls failed")
        return row

    def run_pair(planned):
        case, repeat, order = planned
        profile, base, before, *_ = upstreams[case.upstream]
        trials = {}
        for arm in order:
            state = profile.state.parent / f"{case.name}-{arm}-{repeat}.sqlite3"
            arm_profile = hybrid_profile(profile, model_cache) if arm == "hybrid" else profile
            config = replace(arm_profile, state=state)
            try:
                trial = history.replay_case(case, config, runner.image, base, before, runner, state,
                                            arm, True, CONTEXT_STRATEGY)
                audited = audit_trial(case, config, runner.image, base, before, trial)
            except (AgentError, OSError, sqlite3.Error) as exc:
                audited = {"passed": False, "violations": ["trial_error"], "error_type": type(exc).__name__}
            trials[arm] = {**audited, "state_file": state.relative_to(root).as_posix()}
            if progress:
                status = "invalid" if audited["violations"] else "passed" if audited["passed"] else "unresolved"
                progress(case.name, f"{arm} {repeat}/{repeats}: {status}")
        model_ids = {model_id for trial in trials.values() for model_id in trial.get("model_response_ids", [])}
        trace_ids = [trial.get("trace_id") for trial in trials.values() if trial.get("trace_id")]
        violations = []
        if len(trace_ids) != len(set(trace_ids)):
            violations.append("shared_task")
        if len(model_ids) > 1:
            violations.append("different_response_models")
        return {"case": case.name, "repeat": repeat, "order": list(order),
                "valid": not violations and not any(trial["violations"] for trial in trials.values()),
                "violations": violations, "trials": trials}

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        rows = {row["case"]: row for row in pool.map(controls, corpus)}
        eligible = [case for case in corpus if rows[case.name]["eligible"]]
        warmups, warmup_errors = {}, {}
        if not verify_only:
            for upstream in dict.fromkeys(case.upstream for case in eligible):
                profile, base, *_ = upstreams[upstream]
                try:
                    warmups[upstream] = warm_index(hybrid_profile(profile, model_cache), base)
                except (AgentError, OSError, TimeoutError) as exc:
                    warmup_errors[upstream] = type(exc).__name__
                if progress:
                    progress(upstream.repository, "MiniLM warmup failed" if upstream in warmup_errors
                             else "MiniLM index ready")
        scheduled = pair_order([case for case in eligible if case.upstream in warmups], repeats, seed)
        pairs = list(pool.map(run_pair, scheduled))
    for case in eligible:
        if case.upstream in warmups:
            rows[case.name]["index_warmup"] = warmups[case.upstream]
        if case.upstream in warmup_errors:
            rows[case.name]["index_warmup_error"] = warmup_errors[case.upstream]
    for pair in pairs:
        rows[pair["case"]]["pairs"].append(pair)
    return {
        "schema_version": 1, "run_id": run.name, "split": split, "verify_only": verify_only,
        "settings": {
            "repair_provider": DeepSeekPlanner.name, "repair_model": model, "hybrid_embedding": EMBEDDING_MODEL,
            "prompt_template_sha256": hashlib.sha256(inspect.getsource(DeepSeekPlanner.request_plan).encode()).hexdigest(),
            "adaptive": True, "context_strategy": CONTEXT_STRATEGY, "context_bytes": CONTEXT_BYTES,
            "max_patch_attempts": MAX_ATTEMPTS, "control_policy": asdict(ControlPolicy()), "sandbox": runner.image,
            "seed": seed, "repeats": repeats, "parallel_pairs": jobs, "fetch_archives": fetch_archives,
        },
        "method": {
            "pair": "Both arms use the same issue, pinned source and Docker image, with independent local Store tasks.",
            "success": "The original tests passed and the undisclosed independent oracle passed on the candidate.",
            "first_source_recall": "Micro recall over target files and AST function line anchors in the first top 3 hits.",
            "any_context_full_function_recall": "Target definition is entirely inside one recorded locate context range.",
            "total_tokens_per_success": "All input plus output tokens in valid trials, including failed trials, divided "
                                        "by successful trials. Unknown usage or zero successes yields null.",
            "isolated_trials": "Retrieval fallback, missing retrieval proof, approval, publication, model service "
                               "failure or mixed model IDs invalidates the pair. The MiniLM index is warmed before "
                               "trials using a query independent of all cases.",
            "state_file": "Path relative to the local history root. SQLite traces are local audit records.",
        },
        "eligible": len(eligible), "cases": list(rows.values()),
        "index_warmup_errors": len(warmup_errors),
        "pair_order": [{"case": pair["case"], "repeat": pair["repeat"], "arms": pair["order"]} for pair in pairs],
        "summary": summarize_pairs(pairs),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history-root", type=Path, default=Path(".state/history"))
    parser.add_argument("--split", choices=("broad_holdout", "all", "dev", "holdout"), default="broad_holdout")
    parser.add_argument("--case", action="append", default=[])
    parser.add_argument("--verify-only", action="store_true", help="verify control cases without calling DeepSeek")
    parser.add_argument("--fetch-archives", action="store_true",
                        help="fetch missing archives for cases in the checked-in public history manifests")
    parser.add_argument("--model", default="deepseek-flash")
    parser.add_argument("--model-cache", type=Path)
    parser.add_argument("--jobs", type=int, default=1)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--report", type=Path, default=Path(".state/retrieval-repair.json"))
    args = parser.parse_args()
    if not args.verify_only and not os.environ.get("DEEPSEEK_API_KEY"):
        parser.error("set DEEPSEEK_API_KEY to run live repair trials")
    try:
        report = evaluate(args.history_root, split=args.split, cases=args.case, repeats=args.repeats, seed=args.seed,
                          jobs=args.jobs, verify_only=args.verify_only, fetch_archives=args.fetch_archives,
                          model=args.model, model_cache=args.model_cache,
                          progress=lambda case, message: print(f"{case}: {message}", file=sys.stderr, flush=True))
    except (AgentError, OSError) as exc:
        parser.exit(2, f"Repair evaluation could not start: {exc}\n")
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    return int(report["eligible"] != len(report["cases"]) or report["index_warmup_errors"] > 0
               or report["summary"]["invalid_pairs"] > 0)


if __name__ == "__main__":
    raise SystemExit(main())
