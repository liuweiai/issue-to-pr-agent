"""Compare the two CI context-holdout runs with the published local replay."""

import argparse
import json
from itertools import product
from pathlib import Path


PROTOCOLS = {"natural": "Model-selected search", "fixed": "Fixed query"}
STRATEGIES = {"window": "window", "focused-ast": "ast"}


def validate_run(baseline, protocol, report):
    local = baseline["runs"][protocol]
    repeats = baseline["sample"]["repeats_per_strategy"]
    budget = baseline["budget"]
    expected = {
        "split": baseline["split"], "model": baseline["model"], "k": repeats,
        "jobs": local["jobs"], "action_budget": budget["total_attempts_per_trial"],
        "search_protocol": local["search_protocol"],
    }
    if report.get("model_preflight", {}).get("status") != "passed":
        reason = report.get("model_preflight", {}).get("reason", "unavailable")
        raise ValueError(f"{protocol}: DeepSeek preflight failed ({reason})")
    if any(report.get(key) != value for key, value in expected.items()):
        raise ValueError(f"{protocol}: model, replay protocol or budgets differ from the local report")
    if not report["gate"]["controls_valid"]:
        raise ValueError(f"{protocol}: historical baselines failed")
    cases = {case["case"]: case for case in report["cases"]}
    local_cases = {case["case"]: case for case in local["cases"]}
    if cases.keys() != local_cases.keys() or len(report["cases"]) != len(local_cases):
        raise ValueError(f"{protocol}: unexpected holdout cases")
    pairs = set(product(STRATEGIES, range(1, repeats + 1)))
    max_calls = budget["fixed_followup_model_calls_at_most" if protocol == "fixed" else "natural_model_calls_at_most"]
    for name, case in cases.items():
        label = f"{protocol}/{name}"
        expected_case = local_cases[name]
        if not case["eligible"] or any(case[key] != expected_case[key] for key in ("old_sha", "fixed_sha")):
            raise ValueError(f"{label}: historical snapshots differ from the local report")
        if protocol == "fixed" and case["followup_query"] != expected_case["followup_query"]:
            raise ValueError(f"{label}: fixed query differs from the local report")
        trials = case["trials"]
        if len(trials) != len(pairs) or {(t["mode"], t["repeat"]) for t in trials} != pairs:
            raise ValueError(f"{label}: missing or duplicate paired trials")
        for trial in trials:
            trial_label = f"{label}/{trial['mode']}/{trial['repeat']}"
            if trial["input_tokens"] <= 0:
                raise ValueError(f"{trial_label}: no recorded DeepSeek input")
            if not 1 <= trial["model_calls"] <= max_calls:
                raise ValueError(f"{trial_label}: model attempts outside the budget")
            if trial["stop"] == "ConsecutiveToolFailures":
                raise ValueError(f"{trial_label}: runner or model tool failed repeatedly")
            focused = trial["focused_context"]
            if protocol == "fixed" and not focused:
                raise ValueError(f"{trial_label}: fixed follow-up did not complete")
            if focused and focused["strategy"] != STRATEGIES[trial["mode"]]:
                raise ValueError(f"{trial_label}: unexpected follow-up context strategy")
    return cases


def summarize(cases, mode):
    trials = [trial for case in cases.values() for trial in case["trials"] if trial["mode"] == mode]
    passed = sum(t["passed"] for t in trials)
    tokens = sum(t["input_tokens"] + t["output_tokens"] for t in trials)
    searches = sum(t["focused_context"] is not None for t in trials)
    return f"{passed}/{len(trials)}", f"{round(tokens / passed):,}" if passed else "—", f"{searches}/{len(trials)}"


def compare(baseline, reports):
    summary = [
        "## Expanded holdout evaluation",
        "",
        f"{baseline['model']} · {baseline['sample']['cases']} cases · {baseline['sample']['repeats_per_strategy']} paired repeats per protocol",
        "",
        "| Protocol | Strategy | Local passes | Actions passes | Local token per pass | Actions token per pass | Local follow-ups | Actions follow-ups |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    detail = [
        "", "### Independent acceptance by case", "",
        "| Protocol | Case | Local window | Actions window | Local AST | Actions AST |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for protocol, title in PROTOCOLS.items():
        cloud_cases = validate_run(baseline, protocol, reports[protocol])
        local_cases = {case["case"]: case for case in baseline["runs"][protocol]["cases"]}
        for mode in STRATEGIES:
            fields = [value for pair in zip(summarize(local_cases, mode), summarize(cloud_cases, mode)) for value in pair]
            summary.append("| " + " | ".join([title, mode, *fields]) + " |")
        for name in local_cases:
            counts = [summarize({name: cases[name]}, mode)[0] for mode in STRATEGIES
                      for cases in (local_cases, cloud_cases)]
            detail.append("| " + " | ".join([title, name, *counts]) + " |")
    return "\n".join([*summary, *detail, ""])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--natural", type=Path, required=True)
    parser.add_argument("--fixed", type=Path, required=True)
    args = parser.parse_args()
    try:
        baseline = json.loads(args.baseline.read_text(encoding="utf-8"))
        reports = {protocol: json.loads(getattr(args, protocol).read_text(encoding="utf-8")) for protocol in PROTOCOLS}
        print(compare(baseline, reports), end="")
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"Context holdout comparison failed: {error}\n")


if __name__ == "__main__":
    main()
