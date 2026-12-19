"""Only allowlisted case identifiers and numeric measurements may reach a public job summary."""
import json
from pathlib import Path

import pytest

from issue_agent.history import select_cases
from issue_agent.scorecard import gate_history
from tools.ci_summary import summarize


def put(root, filename, data):
    (root / filename).write_text(json.dumps(data), encoding="utf-8")


def regression_files(root):
    (root / "pytest.xml").write_text(
        '<testsuites><testsuite tests="211" errors="0" skipped="0" failures="0"/></testsuites>', encoding="utf-8")
    for reference, controls, retrieval in [
        ("context-retrieval-existing", "controls", "retrieval-comparison"),
        ("public-retrieval", "public-controls", "public-retrieval"),
        ("context-retrieval-holdout", "context-holdout-controls", "holdout-retrieval"),
        ("context-retrieval-broad", "broad-controls", "broad-retrieval"),
    ]:
        run = json.loads(Path(f"evidence/{reference}.json").read_text(encoding="utf-8"))
        cases = [{"case": r["case"], "eligible": True, "old_sha": r["base_sha"],
                  "old_original_tests": {"status": "passed"}, "old_oracle": {"status": "failed"},
                  "fixed_oracle": {"status": "passed"}} for r in run["cases"]]
        put(root, controls + ".json", {"cases": cases, "eligible": len(cases), "split": run["split"]})
        run["baseline"] = {"status": "passed"}
        put(root, retrieval + ".json", run)


def test_offline_summary_distinguishes_coverage_from_repairs_and_detects_lost_symbols(tmp_path):
    regression_files(tmp_path)
    md, valid = summarize(tmp_path, "regression")
    assert valid and "211" in md and "25/25" in md and "9/13" in md and "4/7" in md
    assert "修复率" in md
    path = tmp_path / "public-retrieval.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    row = next(c for c in data["cases"] if c["modes"]["hybrid"]["covered_symbols"]["linked-ast"])
    row["modes"]["hybrid"]["covered_symbols"]["linked-ast"].clear()
    row["query_copy"] = "<script>private</script>"
    put(tmp_path, path.name, data)
    md, valid = summarize(tmp_path, "regression")
    assert not valid and row["case"] in md and "检索退化" in md and "linked-ast" in md
    assert "private" not in md


def test_offline_summary_refuses_partial_reports_skips_and_broken_controls(tmp_path):
    regression_files(tmp_path)
    (tmp_path / "pytest.xml").write_text(
        '<testsuite tests="3" errors="0" skipped="1" failures="0"/>', encoding="utf-8")
    (tmp_path / "controls.json").unlink()
    (tmp_path / "holdout-retrieval.json").write_text('["sensitive"]', encoding="utf-8")
    doc = json.loads((tmp_path / "broad-controls.json").read_text(encoding="utf-8"))
    doc["cases"][1]["old_oracle"]["status"] = "passed"
    doc["cases"][2]["case"] = "[sensitive](https://untrusted.example)"
    put(tmp_path, "broad-controls.json", doc)
    md, valid = summarize(tmp_path, "regression")
    assert not valid and "跳过 1" in md and "缺失" in md and "无效" in md
    assert doc["cases"][1]["case"] in md and "旧版未复现" in md
    assert "sensitive" not in md and "untrusted" not in md and str(tmp_path) not in md


def public_run(passed=True):
    modes = ("ast", "linked-ast")
    names = [case.name for case in select_cases("public")]
    cases = [{"case": name, "eligible": True, "trials": [
        {"mode": mode, "repeat": 1, "passed": mode == "linked-ast" and index == 0 and passed,
         "usage_complete": True, "input_tokens": 120, "output_tokens": 30, "model_calls": 1,
         "stop": "sensitive-private-text", "original_tests_passed": index == 0}
        for mode in modes]} for index, name in enumerate(names)]
    report = {"split": "public", "k": 1, "eligible": len(names), "cases": cases,
              "model_preflight": {"status": "passed"}, "search_protocol": "model-selected",
              "candidate_mode": "linked-ast", "modes": {"ast": {"resolved": 0},
                                                         "linked-ast": {"resolved": int(passed)}}}
    report["gate"] = gate_history(report, cases=names, modes=modes, repeats=1, minimum=1, prices=(0.30, 1.20))
    return report


@pytest.mark.parametrize("passed", [False, True])
def test_live_summary_lists_real_denominators_cost_and_quality_gate(tmp_path, passed):
    report = public_run(passed)
    put(tmp_path, "public-paired.json", report)
    md, ok = summarize(tmp_path, "public")
    assert ok is passed and "0/5" in md and "750" in md and "—" in md
    assert "原测通过" in md and "sensitive-private-text" not in md
    assert ("1/5" in md and "$0.00036" in md) if passed else "未达到修复门槛" in md


def test_live_summary_does_not_score_failed_preflight_as_zero_repairs(tmp_path):
    put(tmp_path, "public-paired.json", {"model_preflight": {"status": "failed", "http_status": 402,
                                                              "reason": "billing_unavailable", "message": "private"}})
    md, ok = summarize(tmp_path, "public")
    assert not ok and "HTTP 402" in md and "计费" in md and "0/5" not in md and "private" not in md


def test_live_summary_rechecks_underlying_trials_and_each_protocol(tmp_path):
    report = public_run()
    report["cases"][1]["trials"][0]["usage_complete"] = False
    put(tmp_path, "public-paired.json", report)
    md, ok = summarize(tmp_path, "public")
    assert not ok and "用量不完整" in md and "$0.00036" not in md
    md, ok = summarize(tmp_path, "context-holdout")
    assert not ok and "自然回放" in md and "固定查询" in md and "缺失" in md


def test_expanded_holdout_summary_replays_both_archived_protocols_after_projection(tmp_path):
    from issue_agent.history import public_report
    from issue_agent.context_comparison import compare
    baseline = json.loads(Path("evidence/context-holdout-replay.json").read_text(encoding="utf-8"))
    runs = {}
    names = [c.name for c in select_cases("context-holdout")]
    for name, run in baseline["runs"].items():
        doc = dict(run, split="context-holdout", model=baseline["model"], k=2, eligible=len(names),
                   action_budget=baseline["budget"]["total_attempts_per_trial"], candidate_mode="focused-ast")
        for case in doc["cases"]:
            for trial in case["trials"]:
                trial["usage_complete"] = True
                trial["error"] = "private-content"
        doc["gate"] = gate_history(doc, cases=names, modes=("window", "focused-ast"), repeats=2,
                                   minimum=0, prices=(None, None))
        runs[name] = public_report(doc)
        assert "private-content" not in json.dumps(runs[name])
        put(tmp_path, f"context-holdout-{name}.json", runs[name])
    assert "4/8" in compare(baseline, runs)
    md, ok = summarize(tmp_path, "context-holdout")
    assert ok and "2/8" in md and "0/8" in md and "4/8" in md and "43,937" in md
    put(tmp_path, "context-holdout-fixed.json", runs["natural"])
    md, ok = summarize(tmp_path, "context-holdout")
    assert not ok and "不一致" in md


def test_holdout_summary_preserves_paired_results_from_early_report(tmp_path):
    doc = json.loads(Path("evidence/ci-live-eval-48724001149.json").read_text(encoding="utf-8"))
    # Adapt the old sample to the new report format for this fixture only.
    doc["search_protocol"] = "model-selected"
    for row in doc["cases"]:
        for trial in row["trials"]:
            trial["usage_complete"] = True
    doc["gate"] = gate_history(doc, cases=[c.name for c in select_cases("holdout")],
                               modes=("window", "focused-ast"), repeats=2, minimum=1, prices=(None, None))
    put(tmp_path, "model-eval.json", doc)
    md, ok = summarize(tmp_path, "holdout")
    assert ok and "2/4" in md and "3/4" in md and "$" not in md
    doc["cases"][0]["trials"].pop()
    put(tmp_path, "model-eval.json", doc)
    md, ok = summarize(tmp_path, "holdout")
    assert not ok and "配对缺失" in md
