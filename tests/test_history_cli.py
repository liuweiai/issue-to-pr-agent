import pytest

from issue_agent.__main__ import execute, parser


@pytest.mark.parametrize(("extra", "resolved", "expected"), [
    ([], 0, 1), (["--min-resolved", "2"], 1, 1), (["--min-resolved", "2"], 2, 0),
    (["--verify-only"], 0, 0),
])
def test_history_ci_gate_uses_repair_outcomes(monkeypatch, tmp_path, extra, resolved, expected):
    report = {"eligible": 2, "cases": [{}, {}], "candidate_mode": "ast",
              "modes": {"ast": {"resolved": resolved}}}
    monkeypatch.setattr("issue_agent.history.replay_history", lambda *args, **kwargs: report)
    path = tmp_path / "history.json"
    args = parser().parse_args(["history", "--report", str(path), *extra])
    assert execute(args) == expected
    assert path.exists() and report["gate"]["passed"] is (expected == 0)
