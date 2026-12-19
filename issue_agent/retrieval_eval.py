"""Compare retrieval on cached, pinned public maintenance reports without calling a model API."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import statistics
import sys
import time
import zipfile
from pathlib import Path

from . import mcp_server
from .context import function_ranges, source_excerpt
from .context_holdout import CONTEXT_HOLDOUT
from .core import AgentError, MAX_REPO_BYTES, Profile, canonical, digest
from .history import archive_files
from .history_cases import CASES, HOLDOUT
from .public_cases import PUBLIC_CASES
from .retrieval_holdout import RETRIEVAL_HOLDOUT

CONTEXTS = ("window", "ast", "linked-ast")
SPLITS = ("all", "dev", "holdout", "public", "context-holdout", "broad_holdout")


def cached_snapshot(root, upstream):
    path = root / "archives" / f"{upstream.before}.zip"
    with path.open("rb") as cache:
        raw = cache.read(MAX_REPO_BYTES + 1)
    profile = Profile(root, root / "unused.sqlite3", editable=(upstream.source,))
    files = archive_files(upstream, upstream.before, raw)
    source, tests = mcp_server.search_scope(files, profile)
    return source, tests, hashlib.sha256(raw).hexdigest()


def snapshot_sha256(source, tests):
    return digest({
        section: {path: (blob.mode, hashlib.sha256(blob.raw).hexdigest()) for path, blob in files.items()}
        for section, files in (("source", source), ("tests", tests))
    })


def score(case, files, matches, limit, query=""):
    """Count manifest targets found in top-k files and the returned line anchors."""
    ranked = {hit["path"]: {match["line"] for match in hit["matches"]} for hit in matches[:limit]}
    matched_files = [path for path in case.files if path in ranked]
    matched_functions = []
    covered = {strategy: [] for strategy in CONTEXTS}
    excerpts = {s: {p: source_excerpt(files[p].text(), sorted(lines), strategy=s, query=query)
                    for p, lines in ranked.items()} for s in CONTEXTS}
    for path, function in case.symbols:
        content = files[path].text() if path in files else None
        locations = [(begin, end) for name, begin, end in function_ranges(content or "") if name == function]
        if len(locations) != 1:
            raise AgentError(f"{case.name}: target {path}:{function} must have one pinned definition")
        begin, end = locations[0]
        if any(begin <= line <= end for line in ranked.get(path, ())):
            matched_functions.append({"path": path, "function": function})
        if path in ranked:
            for strategy in covered:
                shown = excerpts[strategy][path]
                if any(low <= begin and end <= high for low, high in shown.ranges):
                    covered[strategy].append({"path": path, "function": function})
    return {
        "ranked_files": list(ranked), "matched_files": matched_files, "matched_functions": matched_functions,
        "file_hits": len(matched_files), "function_anchor_hits": len(matched_functions),
        "covered_symbols": covered, "complete_functions": {k: len(v) for k, v in covered.items()},
        "context_bytes": {s: sum(len(e.text.encode()) for e in excerpts[s].values()) for s in CONTEXTS},
    }


def compare_case(case, query, root, vector, snapshot, limit, repeats):
    source, tests, _ = snapshot
    repo = root / case.upstream.repository
    methods = {
        "keyword": lambda: mcp_server.keyword_search(source, tests, query, limit),
        "hybrid": lambda: vector.find(repo, case.upstream.before, source, tests, query, limit=limit),
    }
    latencies = {mode: [] for mode in methods}
    timings = {mode: [] for mode in methods}
    cache_hits = []
    results = {}
    for run in range(repeats):
        order = tuple(methods) if run % 2 == 0 else tuple(reversed(methods))
        for mode in order:
            started = time.perf_counter_ns()
            result = methods[mode]()
            latencies[mode].append(round((time.perf_counter_ns() - started) / 1_000_000, 3))
            timings[mode].append(result.get("timing", {}))
            if mode == "hybrid":
                cache_hits.append(result.get("retrieval", {}).get("index_cache_hit"))
            if mode in results and result["source"] != results[mode]["source"]:
                raise AgentError(f"{case.name}: {mode} ranking changed between repeats")
            results[mode] = result
    modes = {}
    for mode, result in results.items():
        modes[mode] = {
            **score(case, source, result["source"], limit, query),
            "query_ms": latencies[mode],
            "backend_timing": timings[mode],
            "response_bytes": len(canonical({key: result[key] for key in ("results", "source", "tests")})),
            "retrieval": result.get("retrieval", {"strategy": mode}),
        }
    modes["hybrid"]["index_cache_hits"] = cache_hits
    return modes


def summarize(rows):
    summary = {}
    for name in SPLITS:
        subset = rows if name == "all" else [row for row in rows if row["corpus"] == name]
        if not subset:
            continue
        file_targets = sum(len(row["targets"]["files"]) for row in subset)
        function_targets = sum(len(row["targets"]["functions"]) for row in subset)
        summary[name] = {}
        for mode in ("keyword", "hybrid"):
            trials = [row["modes"][mode] for row in subset]
            latencies = sorted(latency for trial in trials for latency in trial["query_ms"])
            file_hits = sum(trial["file_hits"] for trial in trials)
            function_hits = sum(trial["function_anchor_hits"] for trial in trials)
            summary[name][mode] = {
                "cases": len(trials), "target_files": file_targets, "file_hits": file_hits,
                "target_functions": function_targets, "function_anchor_hits": function_hits,
                "complete_functions": {s: sum(t["complete_functions"][s] for t in trials) for s in CONTEXTS},
                "context_bytes": {s: sum(t["context_bytes"][s] for t in trials) for s in CONTEXTS},
                "file_recall_at_k": file_hits / file_targets if file_targets else None,
                "function_anchor_recall_at_k": function_hits / function_targets if function_targets else None,
                "median_query_ms": statistics.median(latencies),
                "p95_query_ms": latencies[math.ceil(len(latencies) * .95) - 1],
                "mean_response_bytes": round(statistics.mean(trial["response_bytes"] for trial in trials)),
            }
            if mode == "hybrid":
                warm_queries = sorted(latency for trial in trials
                                      for latency, hit in zip(trial["query_ms"], trial["index_cache_hits"], strict=True)
                                      if hit is True)
                summary[name][mode]["cache_hit_queries"] = len(warm_queries)
                summary[name][mode]["p95_cache_hit_query_ms"] = (
                    warm_queries[math.ceil(len(warm_queries) * .95) - 1] if warm_queries else None
                )
    return summary


def evaluate(root, vector, *, split="all", case_names=(), limit=3, repeats=3):
    root = root.resolve()
    splits = {"dev": CASES, "holdout": HOLDOUT, "all": CASES + HOLDOUT, "public": PUBLIC_CASES,
              "context-holdout": CONTEXT_HOLDOUT, "broad_holdout": RETRIEVAL_HOLDOUT}
    if split not in splits or not 1 <= limit <= 12 or not 1 <= repeats <= 20:
        raise AgentError("provide a valid split, 1–12 results and 1–20 repeats")
    cases = [case for case in splits[split] if not case_names or case.name in case_names]
    if set(case_names).difference(case.name for case in cases):
        raise AgentError("unrecognized retrieval case for the requested split")
    rows = []
    snapshots = {}
    for case in cases:
        upstream = case.upstream
        query = case.title + "\n" + case.body[:4000] + "\n"
        row = {
            "case": case.name, "corpus": split if split != "all" else "holdout" if case in HOLDOUT else "dev",
            "reference": case.url, "repository": upstream.repository, "base_sha": upstream.before,
            "query": query,
            "targets": {"files": list(case.files),
                        "functions": [{"path": path, "function": symbol} for path, symbol in case.symbols]},
        }
        if upstream not in snapshots:
            try:
                snapshot = cached_snapshot(root, upstream)
            except FileNotFoundError:
                snapshots[upstream] = None
            else:
                snapshots[upstream] = (snapshot, snapshot_sha256(snapshot[0], snapshot[1]))
        cached = snapshots[upstream]
        if cached is None:
            row.update(status="missing_snapshot", reason=f"no cached archive for {upstream.before}")
        else:
            snapshot, content_sha = cached
            modes = compare_case(case, query, root, vector, snapshot, limit, repeats)
            row.update(status="evaluated", archive_sha256=snapshot[2], snapshot_sha256=content_sha, modes=modes)
        rows.append(row)
    finished = [row for row in rows if row["status"] == "evaluated"]
    return {
        "schema_version": 2,
        "split": split, "top_k": limit, "repeats": repeats,
        "method": {
            "query": "Historical Issue title and body, with source targets and oracle excluded.",
            "recall": "Micro-average across independently labeled targets in the top-k source results.",
            "function_anchor": "At least one returned line is inside the labeled AST function definition.",
            "complete_functions": "Top-k sources only, identical anchors and per-file byte budget. "
                                  "Counts fully included definitions, not end-to-end repairs.",
            "context_bytes": "UTF-8 bytes of top-k source excerpts per case, excluding tests, prompt and retries.",
            "snapshot_sha256": "Canonical hash of selected source and test paths, modes and file contents.",
            "query_ms": "Wall time per direct retrieval call, including vector index construction on cache misses. "
                        "Includes query embedding; excludes archive loading, MCP transport, repair LLM calls and tests.",
            "p95": "Nearest-rank 95th percentile across repeated query timings.",
            "response_bytes": "Canonical JSON size of results, source and tests lists, excluding metadata.",
        },
        "evaluated": len(finished), "missing_snapshots": len(rows) - len(finished),
        "cases": rows, "summary": summarize(finished),
    }


def cases_by_name(report):
    cases = {}
    for row in report["cases"]:
        name = row["case"]
        if not isinstance(name, str) or not name or name in cases:
            raise ValueError("case names must be present and unique")
        cases[name] = row
    return cases


def evidence(trial, targets):
    metadata = trial["retrieval"]
    identity = tuple(metadata.get(key) for key in ("strategy", "vector_store", "embedding_model", "embedding_kind"))
    files = set(trial["matched_files"])
    functions = {(item["path"], item["function"]) for item in trial["matched_functions"]}
    valid_functions = {(item["path"], item["function"]) for item in targets["functions"]}
    if not identity[0] or not files.issubset(targets["files"]) or not functions <= valid_functions:
        raise ValueError("invalid retrieval evidence")
    return identity, files, functions


def compare_baseline(report, baseline):
    """Fail on a lost target in either arm of a compatible, frozen report."""
    current = cases_by_name(report)
    incompatible, regressions, failed = [], [], set()
    try:
        previous = cases_by_name(baseline)
    except (KeyError, TypeError, ValueError):
        return {"status": "incomparable", "regressions": [], "failed_cases": sorted(current),
                "incompatible": [{"fields": ["baseline"], "reason": "missing or invalid baseline report"}]}

    changed = [field for field in ("schema_version", "split", "top_k") if report[field] != baseline.get(field)]
    if changed:
        incompatible.append({"fields": changed})
        failed.update(current)
    elif current.keys() != previous.keys():
        missing = sorted(previous.keys() - current.keys())
        extra = sorted(current.keys() - previous.keys())
        incompatible.append({"fields": ["cases"], "missing_cases": missing, "unexpected_cases": extra})
        failed.update(missing + extra)
    else:
        for name, row in current.items():
            old = previous[name]
            fields = ("corpus", "repository", "reference", "query", "targets", "base_sha", "snapshot_sha256")
            changed = [key for key in fields if row.get(key) != old.get(key)]
            if row.get("status") != "evaluated" or old.get("status") != "evaluated":
                changed.append("status")
            if not changed:
                for mode in ("keyword", "hybrid"):
                    try:
                        model, files, functions = evidence(row["modes"][mode], row["targets"])
                        old_model, old_files, old_functions = evidence(old["modes"][mode], row["targets"])
                    except (KeyError, AttributeError, TypeError, ValueError):
                        changed.append(f"{mode}.evidence")
                        continue
                    if model != old_model or (mode == "hybrid" and not model[2]):
                        changed.append(f"{mode}.retrieval")
                        continue
                    lost_files = sorted(old_files - files)
                    lost_functions = [{"path": path, "function": function}
                                      for path, function in sorted(old_functions - functions)]
                    lost_context = {}
                    prior = old["modes"][mode].get("covered_symbols", {})
                    latest = row["modes"][mode].get("covered_symbols", {})
                    for strategy in CONTEXTS:
                        missing = [item for item in prior.get(strategy, []) if item not in latest.get(strategy, [])]
                        if missing:
                            lost_context[strategy] = missing
                    if lost_files or lost_functions or lost_context:
                        failed.add(name)
                        regressions.append({"case": name, "mode": mode, "lost_files": lost_files,
                                            "lost_functions": lost_functions,
                                            **({"lost_context": lost_context} if lost_context else {})})
            if changed:
                failed.add(name)
                incompatible.append({"case": name, "fields": changed})

    status = "incomparable" if incompatible else "regressed" if regressions else "passed"
    return {"status": status, "regressions": regressions, "failed_cases": sorted(failed),
            "incompatible": incompatible}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history-root", type=Path, default=Path(".state/history"))
    parser.add_argument("--index-dir", type=Path, default=Path(".state/retrieval-eval-index"))
    parser.add_argument("--embedding-model", default="hash")
    parser.add_argument("--model-cache", type=Path)
    parser.add_argument("--split", choices=SPLITS, default="all")
    parser.add_argument("--case", action="append", default=[])
    parser.add_argument("--top-k", default=3, type=int)
    parser.add_argument("--repeats", default=3, type=int)
    parser.add_argument("--baseline", type=Path, help="fail if either arm loses a target from this frozen report")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    from .vector_search import VectorSearch

    try:
        vector = VectorSearch(args.index_dir, embedding_model=args.embedding_model, model_cache=args.model_cache)
        report = evaluate(args.history_root, vector, split=args.split,
                          case_names=args.case, limit=args.top_k, repeats=args.repeats)
    except (AgentError, OSError, zipfile.BadZipFile) as exc:
        parser.exit(2, f"Retrieval evaluation failed: {exc}\n")
    baseline_failed = False
    if args.baseline:
        try:
            baseline = json.loads(args.baseline.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            baseline = None
        result = compare_baseline(report, baseline)
        report["baseline"] = result
        baseline_failed = result["status"] != "passed"
        if baseline_failed:
            print(f"Retrieval baseline {result['status']}: {', '.join(result['failed_cases'])}", file=sys.stderr)
    content = json.dumps(report, indent=2, ensure_ascii=True) + "\n"
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(content, encoding="utf-8")
    else:
        print(content, end="")
    return int(not report["evaluated"] or report["missing_snapshots"] > 0 or baseline_failed)


if __name__ == "__main__":
    raise SystemExit(main())
