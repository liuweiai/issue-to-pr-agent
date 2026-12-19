import json
from pathlib import Path

import pytest

from issue_agent import __main__ as cli
from issue_agent.core import AgentError


def test_public_split_has_new_bugs_and_labels_reused_projects():
    from issue_agent.public_cases import PUBLIC_CASES
    from issue_agent.history_cases import CASES, HOLDOUT
    from issue_agent.context_holdout import CONTEXT_HOLDOUT
    from issue_agent.retrieval_holdout import RETRIEVAL_HOLDOUT
    old = CASES + HOLDOUT + CONTEXT_HOLDOUT + RETRIEVAL_HOLDOUT
    assert not {c.name for c in old}.intersection(c.name for c in PUBLIC_CASES)
    assert len({c.upstream.repository for c in PUBLIC_CASES} - {c.upstream.repository for c in old}) == 2
    assert len(PUBLIC_CASES) == len({c.name for c in PUBLIC_CASES}) == 5
    assert cli.parser().parse_args(["history", "--split", "public", "--verify-only"]).split == "public"


def test_paired_costs_count_failed_trials_and_zero_success_is_undefined():
    from issue_agent.scorecard import score
    report = json.loads(Path("evidence/context-holdout-replay.json").read_text(encoding="utf-8"))
    natural = score(report["runs"]["natural"], "window", "focused-ast")
    assert natural["pairs"] == 8 and natural["modes"]["window"]["total_tokens"] == 189409
    assert natural["modes"]["window"]["estimated_usd"] is None
    assert natural["modes"]["focused-ast"]["resolved"] == 1
    fixed = score(report["runs"]["fixed"], "window", "focused-ast", (1, 2))
    a, b = fixed["modes"].values()
    assert a["usd_per_resolved"] is None and a["tokens_per_resolved"] is None
    assert a["estimated_usd"] > 0 and b["usd_per_resolved"] == pytest.approx(
        (b["input_tokens"] + 2*b["output_tokens"])/4e6)
    assert fixed["outcomes"] == {"both": 0, "neither": 4, "candidate_only": 4, "baseline_only": 0}
    assert fixed["delta"]["resolved"] == 4 and fixed["delta"]["usd_per_resolved"] is None
    report["runs"]["fixed"]["cases"][0]["trials"].pop()
    with pytest.raises(AgentError):
        score(report["runs"]["fixed"], "window", "focused-ast")


@pytest.mark.parametrize("prices", [(None, 1), (-1, 2), (float("inf"), 0), (1, float("nan"))])
def test_prices_must_be_complete_nonnegative_finite_and_checked_before_requests(prices, monkeypatch):
    monkeypatch.setattr("issue_agent.history.replay_history", lambda *a, **k: pytest.fail("started benchmark"))
    args = cli.parser().parse_args(["history"])
    args.input_usd_per_million, args.output_usd_per_million = prices
    with pytest.raises(AgentError):
        cli.execute(args)


def test_can_score_a_prior_report_without_model_credentials_or_docker(monkeypatch, tmp_path):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    report = tmp_path / "score.json"
    args = cli.parser().parse_args(["score", "evidence/context-holdout-replay.json", "--report", str(report)])
    assert cli.execute(args) == 0
    result = json.loads(report.read_text())
    assert result["runs"]["fixed"]["modes"]["focused-ast"]["resolved"] == 4
    assert result["runs"]["natural"]["pairs"] == 8
    assert "state_file" not in report.read_text()


def test_missing_pairs_and_missing_usage_cannot_fake_savings():
    from issue_agent.scorecard import score_report
    report = json.loads(Path("evidence/context-holdout-replay.json").read_text(encoding="utf-8"))
    trials = report["runs"]["natural"]["cases"][0]["trials"]
    trials[0]["usage_complete"] = False
    result = score_report(report, (1, 2))["runs"]["natural"]
    assert result["modes"][trials[0]["mode"]]["estimated_usd"] is None
    assert result["delta"]["total_tokens"] is None
    trials[:] = [t for t in trials if t["repeat"] != 1]
    with pytest.raises(AgentError, match="paired"):
        score_report(report)


def test_public_evidence_is_reproducible_with_only_red_green_controls():
    from issue_agent.public_cases import PUBLIC_CASES
    from issue_agent.scorecard import score_report
    base = Path("evidence")
    result = json.loads((base / "public-controls.json").read_text(encoding="utf-8"))
    assert result["eligible"] == len(PUBLIC_CASES) and result["gate"]["passed"]
    assert result["modes"] == {}
    for c, row in zip(PUBLIC_CASES, result["cases"], strict=True):
        assert row["case"] == c.name and row["reference"] == c.url
        assert row["old_sha"] == c.upstream.before and row["fixed_sha"] == c.upstream.fixed
        assert row["old_original_tests"]["status"] == row["fixed_oracle"]["status"] == "passed"
        assert row["old_oracle"]["pytest"]["failures"] > 0 and not row["trials"]
    original = json.loads((base / "context-holdout-replay.json").read_text(encoding="utf-8"))
    assert score_report(original, (0.30, 1.20)) == json.loads(
        (base / "context-paired-cost.json").read_text(encoding="utf-8"))


def test_live_gate_fails_incomplete_measurement_even_with_minimum_zero(monkeypatch, tmp_path):
    import issue_agent.history
    name = issue_agent.history.PUBLIC_CASES[0].name
    row = {"case": name, "eligible": True, "trials": [
        {"mode": mode, "repeat": 1, "passed": False, "usage_complete": False,
         "input_tokens": 0, "output_tokens": 0, "model_calls": 1}
        for mode in ("window", "focused-ast")]}
    fake = {"model": "fixture", "split": "public", "eligible": 1, "k": 1, "cases": [row],
            "modes": {"window": {}, "focused-ast": {"resolved": 0}}, "candidate_mode": "focused-ast"}
    monkeypatch.setattr(issue_agent.history, "replay_history", lambda *a, **k: fake)
    args = cli.parser().parse_args(["history", "--split", "public", "--compare-context",
                                    "--case", name,
                                    "--report", str(tmp_path/"incomplete.json"), "--min-resolved", "0"])
    assert cli.execute(args) == 1 and not fake["gate"]["usage_complete"]
    assert fake["gate"]["reason"] == "incomplete_token_usage"


def test_asts_can_be_paired_without_changing_the_existing_window_default(monkeypatch, tmp_path):
    from issue_agent import history
    args = cli.parser().parse_args(["history", "--split", "public", "--compare-context",
                                    "--baseline-context", "ast", "--candidate-context", "linked-ast",
                                    "--verify-only", "--report", str(tmp_path/"linked.json")])
    assert args.baseline_context == "ast" and args.candidate_context == "linked-ast"
    assert cli.parser().parse_args(["history"]).baseline_context == "window"
    with pytest.raises(AgentError, match="different"):
        history.replay_history(tmp_path, split="public", compare_context=True, baseline_context="ast",
                               candidate_context="ast")
    with pytest.raises(AgentError, match="fixed"):
        history.replay_history(tmp_path, split="context-holdout", compare_context=True, fixed_followup=True,
                               baseline_context="ast")


@pytest.mark.parametrize("filename", [
    "public-retrieval", "public-retrieval-minilm", "context-retrieval-existing",
    "context-retrieval-broad", "context-retrieval-broad-minilm",
    "context-retrieval-holdout", "context-retrieval-holdout-minilm",
])
def test_offline_context_reports_reconcile_at_symbol_level(filename):
    data = json.loads(Path(f"evidence/{filename}.json").read_text(encoding="utf-8"))
    assert data["missing_snapshots"] == 0
    assert data["top_k"] == 3 and data["evaluated"] == len(data["cases"])
    for method, totals in data["summary"]["all"].items():
        rows = [r["modes"][method] for r in data["cases"]]
        for mode in ("window", "ast", "linked-ast"):
            assert totals["complete_functions"][mode] == sum(len(r["covered_symbols"][mode]) for r in rows)
            assert totals["context_bytes"][mode] == sum(r["context_bytes"][mode] for r in rows)
            assert all(row["context_bytes"][mode] <= 3 * 14000 for row in rows)
        for case, row in zip(data["cases"], rows, strict=True):
            assert all(item in case["targets"]["functions"] for covered in row["covered_symbols"].values()
                       for item in covered)
            if filename.startswith("public-") or filename == "context-retrieval-existing":
                assert all(item in row["covered_symbols"]["linked-ast"] for item in row["covered_symbols"]["ast"])


@pytest.mark.parametrize("suite", ["broad", "holdout"])
def test_cross_repository_evaluation_uses_identical_inputs_for_hash_and_minilm(suite):
    from issue_agent.retrieval_holdout import RETRIEVAL_HOLDOUT
    from issue_agent.context_holdout import CONTEXT_HOLDOUT
    cases = RETRIEVAL_HOLDOUT if suite == "broad" else CONTEXT_HOLDOUT
    def load(suffix):
        return json.loads(Path(f"evidence/context-retrieval-{suite}{suffix}.json").read_text(encoding="utf-8"))
    hashed, mini = load(""), load("-minilm")
    assert mini["split"] == hashed["split"] == ("broad_holdout" if suite == "broad" else "context-holdout")
    for case, a, b in zip(cases, hashed["cases"], mini["cases"], strict=True):
        assert a["case"] == b["case"] == case.name and a["base_sha"] == b["base_sha"] == case.upstream.before
        assert a["query"] == b["query"] == case.title + "\n" + case.body[:4000] + "\n"
        assert a["snapshot_sha256"] == b["snapshot_sha256"]
        assert a["targets"] == b["targets"]
        assert b["modes"]["hybrid"]["retrieval"]["embedding_kind"] == "pretrained_local"
        assert a["modes"]["keyword"]["covered_symbols"] == b["modes"]["keyword"]["covered_symbols"]
