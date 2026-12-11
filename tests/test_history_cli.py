import json

import pytest

from issue_agent.__main__ import execute, parser
from issue_agent.adapters import APIError


def test_history_context_holdout_is_a_separate_split(monkeypatch, tmp_path):
    def replay(*args, split, **kwargs):
        assert split == "context-holdout"
        return {"eligible": 1, "cases": [{}], "candidate_mode": "focused-ast", "modes": {}}

    monkeypatch.setattr("issue_agent.history.replay_history", replay)
    args = parser().parse_args([
        "history", "--split", "context-holdout", "--verify-only",
        "--report", str(tmp_path / "controls.json"),
    ])
    assert execute(args) == 0


def test_history_fixed_followup_is_forwarded_to_replay(monkeypatch, tmp_path):
    def replay(*args, fixed_followup, **kwargs):
        assert fixed_followup is True
        return {"eligible": 1, "cases": [{}], "candidate_mode": "focused-ast",
                "modes": {"focused-ast": {"resolved": 1}}}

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
    report = {"eligible": 2, "cases": [{}, {}], "candidate_mode": "ast",
              "modes": {"ast": {"resolved": resolved}}}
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
    benchmark = {"eligible": 1, "cases": [{}], "candidate_mode": "ast", "modes": {"ast": {"resolved": 0}}}
    monkeypatch.setattr("issue_agent.history.replay_history", lambda *a, **k: benchmark)
    path = tmp_path / "history.json"
    args = parser().parse_args(["history", "--model-preflight", "--report", str(path)])
    assert execute(args) == 1
    report = json.loads(path.read_text(encoding="utf-8"))
    assert report["model_preflight"]["status"] == "passed"
    assert report["gate"]["controls_valid"] is True
    assert report["gate"]["passed"] is False
