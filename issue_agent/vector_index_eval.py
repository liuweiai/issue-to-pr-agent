"""Measure cross-commit embedding reuse on pinned public Python repository snapshots."""

from __future__ import annotations

import argparse
from dataclasses import replace
from importlib.metadata import version
import json
from pathlib import Path
from tempfile import mkdtemp
import time
from zipfile import BadZipFile

from .core import AgentError
from .history_cases import BOLTONS, HUMANIZE, PACKAGING
from .retrieval_eval import cached_snapshot
from .vector_search import VectorSearch


UPSTREAMS = {item.repository.split("/")[-1]: item for item in (BOLTONS, HUMANIZE, PACKAGING)}


def measure(searcher, repo, revision, snapshot, query):
    source, tests, _ = snapshot
    started = time.perf_counter()
    result = searcher.find(repo, revision, source, tests, query)
    elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
    evidence = {key: result[key] for key in ("results", "source", "tests")}
    return evidence, {"elapsed_ms": elapsed_ms, **result["timing"], **result["retrieval"]}


def evaluate(upstream, history_root, work_root, query, *, embedding_model, model_cache=None, reverse=False):
    before = cached_snapshot(history_root, upstream)
    after = cached_snapshot(history_root, replace(upstream, before=upstream.fixed))
    work = Path(mkdtemp(prefix="cross-commit-", dir=work_root))
    repo = work / "repo"
    baseline = VectorSearch(work / "baseline", embedding_model=embedding_model,
                            model_cache=model_cache, reuse_embeddings=False)
    optimized = VectorSearch(work / "reuse", embedding_model=embedding_model, model_cache=model_cache)
    _, initial = measure(optimized, repo, upstream.before, before, query)
    # Both engines have initialized the model before we time the new commit.
    baseline.find(repo, upstream.before, {}, {}, query)
    modes = (("baseline", baseline), ("reuse", optimized))
    if reverse:
        modes = tuple(reversed(modes))
    candidate = {key: measure(searcher, repo, upstream.fixed, after, query) for key, searcher in modes}
    standard, clean = candidate["baseline"]
    incremental, reused = candidate["reuse"]
    warm, warm_stats = measure(optimized, repo, upstream.fixed, after, query)
    return {
        "repository": upstream.repository, "query": query,
        "before": {"sha": upstream.before, "archive_sha256": before[2]},
        "after": {"sha": upstream.fixed, "archive_sha256": after[2]},
        "package_versions": {name: version(name) for name in (
            ("sqlite-vec", "fastembed") if embedding_model.startswith("fastembed:") else ("sqlite-vec",)
        )},
        "timing_method": "One observed query per target arm after loading both models. Both target commit indexes "
                         "start empty, with only the reuse arm seeded by the prior commit. Target timings exclude "
                         "archive extraction and model loading. The previous-commit build includes model loading.",
        "order": [key for key, _ in modes],
        "previous_commit": initial,
        "target_commit": {"baseline": clean, "reuse": reused, "warm": warm_stats},
        "same_ranked_evidence": standard == incremental == warm,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", choices=tuple(UPSTREAMS), default="boltons")
    parser.add_argument("--history-root", type=Path, default=Path(".state/history"))
    parser.add_argument("--work-root", type=Path, default=Path(".state/vector-index-eval"))
    parser.add_argument("--embedding-model", default="hash")
    parser.add_argument("--model-cache", type=Path)
    parser.add_argument("--query", default="update an ordered set from multiple iterables without changing the order")
    parser.add_argument("--report", type=Path)
    parser.add_argument("--reverse", action="store_true", help="time the reuse arm first")
    args = parser.parse_args()
    try:
        args.work_root.mkdir(parents=True, exist_ok=True)
        report = evaluate(UPSTREAMS[args.repo], args.history_root, args.work_root, args.query,
                          embedding_model=args.embedding_model, model_cache=args.model_cache, reverse=args.reverse)
    except (AgentError, OSError, BadZipFile) as exc:
        parser.exit(2, f"Vector index benchmark failed: {exc}\n")
    output = json.dumps(report, indent=2, ensure_ascii=True) + "\n"
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(output, encoding="utf-8")
    else:
        print(output, end="")
    return int(not report["same_ranked_evidence"])


if __name__ == "__main__":
    raise SystemExit(main())
