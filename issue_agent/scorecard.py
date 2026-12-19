"""Cost and paired outcomes for historical repair trials, including unsuccessful attempts."""
from __future__ import annotations

import math
from collections import Counter

from .core import AgentError


def validate_prices(prices):
    if prices == (None, None):
        return
    if not all(type(price) in (int, float) and math.isfinite(price) and price >= 0 for price in prices):
        raise AgentError("provide both USD prices per million tokens as finite nonnegative values")


def outcome(trial):
    if trial["passed"]:
        return "resolved"
    if trial.get("original_tests_passed"):
        return "independent_check_failed"
    if trial.get("clarification") or trial.get("status") == "awaiting_input":
        return "clarification"
    return trial.get("stop") or trial.get("status") or "unresolved"


def score(run, baseline, candidate, prices=(None, None)):
    """Recompute from individual trials. Never infer dollars from missing usage or prices."""
    validate_prices(prices)
    groups = (baseline, candidate)
    if baseline == candidate:
        raise AgentError("expected two distinct modes")
    pairs = {}
    for row in run["cases"]:
        for trial in row["trials"]:
            key = row["case"], trial["repeat"]
            pair = pairs.setdefault(key, {})
            mode = trial["mode"]
            if (mode in pair or mode not in groups or type(trial["passed"]) is not bool
                    or type(key[1]) is not int or key[1] < 1 or not row.get("eligible", True)):
                raise AgentError("invalid or duplicate trial")
            if any(type(trial.get(k)) is not int or trial[k] < 0 for k in ("input_tokens", "output_tokens")):
                raise AgentError("invalid token counts")
            pair[mode] = trial
    if not pairs or any(len(pair) != 2 for pair in pairs.values()):
        raise AgentError("each case and repeat must have both strategies")
    k = run.get("k") or max(repeat for _, repeat in pairs)
    eligible = [r["case"] for r in run["cases"] if r.get("eligible", True)]
    if (type(k) is not int or not 1 <= k <= 10 or len(eligible) != len(set(eligible))
            or pairs.keys() != {(case, i) for case in eligible for i in range(1, k + 1)}):
        raise AgentError("missing paired trial")
    outcomes = {"both": 0, "neither": 0, "candidate_only": 0, "baseline_only": 0}
    rows = []
    for (case, repeat), pair in pairs.items():
        first, second = (pair[m]["passed"] for m in groups)
        label = ("both" if first and second else "neither" if not first and not second
                 else "candidate_only" if second else "baseline_only")
        outcomes[label] += 1
        rows.append({"case": case, "repeat": repeat, "outcome": label,
                     "results": {m: outcome(pair[m]) for m in groups}})
    modes = {}
    for m in groups:
        trials = [pair[m] for pair in pairs.values()]
        used_in = sum(t["input_tokens"] for t in trials)
        used_out = sum(t["output_tokens"] for t in trials)
        total = used_in + used_out
        resolved = sum(t["passed"] for t in trials)
        complete = all(t.get("usage_complete", True) for t in trials)
        cost = None if prices[0] is None or not complete else round((used_in*prices[0] + used_out*prices[1]) / 1e6, 12)
        modes[m] = {
            "trials": len(trials), "resolved": resolved, "input_tokens": used_in, "output_tokens": used_out,
            "usage_complete": complete, "total_tokens": total,
            "tokens_per_resolved": round(total/resolved) if resolved and complete else None,
            "estimated_usd": cost, "usd_per_resolved": round(cost/resolved, 12) if cost is not None and resolved else None,
            "breakdown": dict(Counter(map(outcome, trials))),
        }
    a, b = modes.values()
    delta = {k: round(b[k]-a[k], 12) if a[k] is not None and b[k] is not None else None for k in (
        "resolved", "total_tokens", "tokens_per_resolved", "estimated_usd", "usd_per_resolved")}
    if not a["usage_complete"] or not b["usage_complete"]:
        delta["total_tokens"] = None
    return {"baseline": baseline, "candidate": candidate, "pairs": len(pairs), "outcomes": outcomes,
            "modes": modes, "delta": delta, "rows": rows,
            "prices_usd_per_million": {"input": prices[0], "output": prices[1]}}


def score_report(report, prices=(None, None)):
    results = {}
    for name, run in report.get("runs", {"history": report}).items():
        if sample := report.get("sample"):
            if len(run["cases"]) != sample["cases"]:
                raise AgentError("missing paired case")
            run = {**run, "k": sample["repeats_per_strategy"]}
        modes = list(run["modes"])
        if len(modes) != 2:
            raise AgentError("score requires a paired repair report, not controls alone")
        candidate = run.get("candidate_mode") or ("focused-ast" if "focused-ast" in modes else modes[-1])
        if candidate not in modes:
            raise AgentError("candidate mode does not match report")
        results[name] = score(run, next(m for m in modes if m != candidate), candidate, prices)
    if not results:
        raise AgentError("missing paired runs")
    return {"model": report["model"], "split": report["split"], "runs": results}


def gate_history(report, *, cases, modes, repeats, minimum, prices):
    """Gate live repairs on complete pairs. An explicit controls-only run has no repair minimum."""
    rows = report["cases"]
    controls = (bool(cases) and len(rows) == len(cases) == report["eligible"]
                and {r.get("case") for r in rows} == set(cases) and all(r.get("eligible") is True for r in rows))
    gate = {"controls_valid": controls, "usage_complete": None if minimum is None else False,
            "min_resolved": minimum, "passed": False}
    if not controls:
        return {**gate, "reason": "incomplete_or_invalid_controls"}
    if minimum is None:
        return {**gate, "passed": True}
    baseline, candidate = modes
    if (report.get("k") != repeats or report.get("candidate_mode") != candidate
            or set(report["modes"]) != set(modes)):
        return {**gate, "reason": "unexpected_experiment"}
    try:
        comparison = score(report, baseline, candidate, prices)
    except (AgentError, ValueError, TypeError, KeyError):
        return {**gate, "reason": "invalid_or_unpaired_trials"}
    report["comparison"] = comparison
    # Archived reports predate usage_complete. A new live run must prove it recorded every call.
    if not all(t.get("usage_complete") is True and t["input_tokens"] > 0 for r in rows for t in r["trials"]):
        return {**gate, "reason": "incomplete_token_usage"}
    gate["usage_complete"] = True
    totals = comparison["modes"]
    if any(report["modes"][name].get("resolved") != totals[name]["resolved"] for name in modes):
        return {**gate, "reason": "summary_mismatch"}
    if totals[candidate]["resolved"] < minimum:
        return {**gate, "reason": "below_min_resolved"}
    return {**gate, "passed": True}
