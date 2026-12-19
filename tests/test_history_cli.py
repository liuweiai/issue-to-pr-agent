import json

import pytest

from issue_agent.__main__ import execute, parser
from issue_agent.adapters import APIError
from issue_agent.context_holdout import CONTEXT_HOLDOUT
from issue_agent.history_cases import CASES


def paired_report(resolved=0, *, context=False, verify=False):
    corpus = CONTEXT_HOLDOUT if context else CASES
    baseline, candidate = ("window", "focused-ast") if context else ("fixed", "adaptive")
    rows = []
    for index, case in enumerate(corpus):
        trials = [{"mode": mode, "case": case.name, "repeat": 1, "passed": success,
                   "input_tokens": 10, "output_tokens": 1, "usage_complete": True}
                  for mode, success in ((baseline, False), (candidate, index < resolved))]
        rows.append({"case": case.name, "eligible": True, "trials": [] if verify else trials})
    return {"model": "fixture", "split": "context-holdout" if context else "dev", "k": 1,
            "eligible": len(rows), "cases": rows, "candidate_mode": candidate,
            "modes": {} if verify else {baseline: {"resolved": 0}, candidate: {"resolved": resolved}}}


def test_public_history_only_includes_publishable_measurements(monkeypatch, tmp_path):
    from issue_agent.scorecard import score_report
    report = paired_report(2)
    report["local_note"] = "not-for-sharing"
    row = report["cases"][0]
    row["private_input"] = "not-for-sharing"
    row["trials"][0].update(state_file="not-for-sharing.db", trace_id="not-for-sharing",
                             error="not-for-sharing", unexpected_text="not-for-sharing")
    monkeypatch.setattr("issue_agent.history.replay_history", lambda *a, **kw: report)
    target = tmp_path / "history.json"
    for public in (True, False):
        extra = ["--public-report"] if public else []
        assert execute(parser().parse_args(["history", *extra, "--report", str(target)])) == 0
        raw = target.read_text(encoding="utf-8")
        assert ("not-for-sharing" in raw) is not public
        data = json.loads(raw)
        assert score_report(data)["runs"]["history"] == data["comparison"]
        assert data["gate"]["passed"]


def test_history_context_holdout_is_a_separate_split(monkeypatch, tmp_path):
    def replay(*args, split, **kwargs):
        assert split == "context-holdout"
        return paired_report(context=True, verify=True)

    monkeypatch.setattr("issue_agent.history.replay_history", replay)
    args = parser().parse_args([
        "history", "--split", "context-holdout", "--verify-only",
        "--report", str(tmp_path / "controls.json"),
    ])
    assert execute(args) == 0


def test_history_fixed_followup_is_forwarded_to_replay(monkeypatch, tmp_path):
    def replay(*args, fixed_followup, **kwargs):
        assert fixed_followup is True
        return paired_report(1, context=True)

    monkeypatch.setattr("issue_agent.history.replay_history", replay)
    args = parser().parse_args([
        "history", "--split", "context-holdout", "--compare-context", "--fixed-followup",
        "--report", str(tmp_path / "fixed.json"),
    ])
    assert execute(args) == 0


@pytest.mark.parametrize(("extra", "resolved", "expected"), [
    ([], 0, 1), (["--min-resolved", "2"], 1, 1), (["--min-resolved", "2"], 2, 0),
    (["--verify-only"], 0, 0),
    (["--verify-only", "--model-preflight"], 0, 0),
])
def test_history_ci_gate_uses_repair_outcomes(monkeypatch, tmp_path, extra, resolved, expected):
    report = paired_report(resolved, verify="--verify-only" in extra)
    monkeypatch.setattr("issue_agent.history.replay_history", lambda *args, **kwargs: report)
    path = tmp_path / "history.json"
    args = parser().parse_args(["history", "--report", str(path), *extra])
    assert execute(args) == expected
    assert path.exists() and report["gate"]["passed"] is (expected == 0)


@pytest.mark.parametrize(("status", "reason"), [(None, "missing_credentials"), (401, "credential_rejected"),
                                              (402, "billing_unavailable")])
def test_model_preflight_reports_blocker_before_benchmark(monkeypatch, tmp_path, status, reason):
    key = "synthetic-test-credential"
    if status is None:
        monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    else:
        monkeypatch.setenv("DEEPSEEK_API_KEY", key)

    def probe(*args, **kwargs):
        assert status is not None
        assert kwargs["data"]["max_tokens"] == 1
        raise APIError("DeepSeek", status)

    monkeypatch.setattr("issue_agent.adapters.api_json", probe)
    monkeypatch.setattr("issue_agent.history.replay_history", lambda *a, **k: pytest.fail("benchmark started"))
    path = tmp_path / "history.json"
    args = parser().parse_args(["history", "--model-preflight", "--report", str(path)])
    assert execute(args) == 1
    raw = path.read_text(encoding="utf-8")
    assert key not in raw
    report = json.loads(raw)
    assert report["cases"] == []
    assert report["model_preflight"]["reason"] == reason
    assert report["model_preflight"].get("http_status") == status
    assert report["gate"]["passed"] is False


def test_model_preflight_success_runs_normal_quality_gate(monkeypatch, tmp_path):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "synthetic-test-credential")
    monkeypatch.setattr("issue_agent.adapters.api_json", lambda *a, **k: {"choices": [{"message": {"content": "OK"}}]})
    benchmark = paired_report()
    monkeypatch.setattr("issue_agent.history.replay_history", lambda *a, **k: benchmark)
    path = tmp_path / "history.json"
    args = parser().parse_args(["history", "--model-preflight", "--report", str(path)])
    assert execute(args) == 1
    report = json.loads(path.read_text(encoding="utf-8"))
    assert report["model_preflight"]["status"] == "passed"
    assert report["gate"]["controls_valid"] is True
    assert report["gate"]["passed"] is False


@pytest.mark.parametrize("gap", ["empty", "omitted_case", "missing_arm", "missing_trial", "missing_usage",
                                  "wrong_repeat", "counter_disagrees", "not_eligible"])
def test_history_gate_rejects_incomplete_runs_and_preserves_diagnostics(monkeypatch, tmp_path, gap):
    data = paired_report(1)
    extra = ["--min-resolved", "0"]
    if gap == "empty":
        data.update(eligible=0, cases=[], modes={})
        extra.append("--verify-only")
    elif gap == "omitted_case":
        data["cases"].pop()
        data["eligible"] -= 1
    elif gap == "missing_arm":
        data["modes"].pop("fixed")
    elif gap == "missing_trial":
        data["cases"][0]["trials"].pop()
    elif gap == "missing_usage":
        data["cases"][0]["trials"][0].pop("usage_complete")
    elif gap == "wrong_repeat":
        extra.extend(["--k", "2"])
    elif gap == "counter_disagrees":
        data["modes"]["adaptive"]["resolved"] = 3
    elif gap == "not_eligible":
        data["cases"][-1].update(eligible=False, trials=[])
    monkeypatch.setattr("issue_agent.history.replay_history", lambda *a, **k: data)
    path = tmp_path / "invalid.json"
    args = parser().parse_args(["history", "--report", str(path), *extra])
    assert execute(args) == 1
    gate = json.loads(path.read_text(encoding="utf-8"))["gate"]
    assert gate["passed"] is False and gate["reason"]
