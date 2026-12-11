from dataclasses import asdict

import pytest

from issue_agent import retrieval_repair_eval as repair
from issue_agent.control import ControlPolicy
from issue_agent.core import Blob
from issue_agent.history_cases import HistoricalCase, Upstream
from issue_agent.store import Store


UPSTREAM = Upstream("example/package", "a" * 40, "b" * 40, "src/example/", ("test_groups.py",))
PATH = "src/example/groups.py"
CASE = HistoricalCase("empty-group", UPSTREAM, 1, "Handle empty groups", "An empty group is invalid.",
                      (PATH,), "oracle", ((PATH, "normalize"),))
FILES = {PATH: Blob("100644", b"def normalize():\n    return 0\n")}
IMAGE = "sha256:" + "e" * 64
BASE = "f" * 40


def test_pair_order_is_seeded_and_balances_repeated_trials():
    other = HistoricalCase("other", UPSTREAM, 2, "Another behavior", "Details",
                           CASE.files, CASE.oracle, CASE.symbols)
    pairs = repair.pair_order([CASE, other], 3, seed=14)
    assert pairs == repair.pair_order([CASE, other], 3, seed=14)
    assert len(pairs) == 6
    assert sum(order[0] == "lexical" for _, _, order in pairs) == 3
    for case in (CASE, other):
        starts = [order[0] for item, _, order in pairs if item == case]
        assert starts[0] != starts[1] and starts[1] != starts[2]


def fixture_trial(path, profile, arm, *, fallback=False, approved=False, tokens_available=True,
                  status="pending_approval", model_error=None, response_issue=None, pytest_error=None):
    state = Store(path)
    task = {
        "id": "1" * 32 if arm == "lexical" else "2" * 32,
        "status": status, "target": "local",
        "issue": {"title": CASE.title, "body": CASE.body, "number": None},
        "base_sha": BASE, "image": IMAGE, "profile": profile.binding(),
        "planner": "deepseek", "runner": "docker", "adaptive": True, "context_strategy": repair.CONTEXT_STRATEGY,
        "control_policy": asdict(ControlPolicy()), "attempts": 1,
    }
    if approved:
        task["approval"] = {"decision": "approve"}
    result = {
        "strategy": "lexical_fallback" if fallback else arm, "fallback_reason": "unavailable" if fallback else "",
        "embedding_model": repair.EMBEDDING_MODEL, "embedding_kind": "pretrained_local", "vector_store": "sqlite-vec",
    }
    state.save(task, "locate", {
        "base_sha": BASE, "transport": "mcp_stdio", "retrieval": result,
        "matches": [{"path": PATH, "matches": [{"line": 1, "text": "def normalize():"}]}],
    })
    model_result = {"tool": "model", "status": "ok", "params": {"attempt": 1}}
    if model_error:
        model_result.update(status="failed", error_type=model_error)
    state.save(task, "tool.result", model_result)
    usage = {"provider": "deepseek", "model": profile.model, "input_tokens": 80, "output_tokens": 20}
    model_span = {"attempt": 1, "usage": usage} if tokens_available else {}
    if response_issue:
        model_span["response_issue"] = response_issue
    state.save(task, "model", model_span)
    if pytest_error:
        state.save(task, "tool.result", {"tool": "pytest", "status": "failed", "error_type": pytest_error})
    return {"trace_id": task["id"], "passed": status == "pending_approval",
            "function_coverage": {"shown": 1, "targets": 1}}


def test_audit_counts_actual_target_anchor_and_tokens(tmp_path):
    profile = repair.Profile(tmp_path, tmp_path / "trial.sqlite3", retrieval_mode="lexical")
    trial = fixture_trial(profile.state, profile, "lexical")
    audited = repair.audit_trial(CASE, profile, IMAGE, BASE, FILES, trial)
    assert audited["violations"] == []
    assert audited["first_source"]["file_hits"] == 1
    assert audited["first_source"]["function_anchor_hits"] == 1
    assert (audited["input_tokens"], audited["output_tokens"]) == (80, 20)
    assert audited["model_response_ids"] == [profile.model]


def test_audit_flags_fallback_and_approval_in_the_actual_trace(tmp_path):
    profile = repair.Profile(tmp_path, tmp_path / "trial.sqlite3", model_cache=tmp_path,
                             embedding_model=repair.EMBEDDING_MODEL)
    trial = fixture_trial(profile.state, profile, "hybrid", fallback=True, approved=True, tokens_available=False)
    audited = repair.audit_trial(CASE, profile, IMAGE, BASE, FILES, trial)
    assert "retrieval_fallback" in audited["violations"]
    assert "approval_or_publication" in audited["violations"]
    assert audited["retrieval"][0]["fallback_reason"] == "unavailable"
    assert audited["input_tokens"] is None and audited["output_tokens"] is None


def test_audit_accepts_real_minilm_backend_identity(tmp_path):
    profile = repair.hybrid_profile(repair.Profile(tmp_path, tmp_path / "trial.sqlite3"), tmp_path)
    audited = repair.audit_trial(CASE, profile, IMAGE, BASE, FILES, fixture_trial(profile.state, profile, "hybrid"))
    assert not audited["violations"]
    assert audited["retrieval"][0]["embedding_model"] == repair.EMBEDDING_MODEL


@pytest.mark.parametrize(("status", "run_error"), [
    ("located", None),
    ("needs_human", "workflow interrupted"),
])
def test_audit_rejects_early_exit_after_retrieval(tmp_path, status, run_error):
    profile = repair.Profile(tmp_path, tmp_path / "trial.sqlite3", retrieval_mode="lexical")
    trial = fixture_trial(profile.state, profile, "lexical", status=status)
    audited = repair.audit_trial(CASE, profile, IMAGE, BASE, FILES, {**trial, "error": run_error})
    assert audited["violations"] == ["workflow_incomplete"]


@pytest.mark.parametrize(("error", "expected"), [
    ("ToolUnavailable", ["sandbox_tool_failed"]),
    ("TestFailed", []),
    ("Timeout", []),
])
def test_audit_separates_sandbox_errors_from_candidate_results(tmp_path, error, expected):
    profile = repair.Profile(tmp_path, tmp_path / "trial.sqlite3", retrieval_mode="lexical")
    trial = fixture_trial(profile.state, profile, "lexical", status="needs_human", pytest_error=error)
    audited = repair.audit_trial(CASE, profile, IMAGE, BASE, FILES, trial)
    assert audited["violations"] == expected


@pytest.mark.parametrize(("response_issue", "expected"), [
    ("invalid_json", []),
    ("incomplete_completion", []),
    (None, ["repair_model_transport_failed"]),
])
def test_audit_separates_billable_bad_proposal_from_service_failure(tmp_path, response_issue, expected):
    profile = repair.Profile(tmp_path, tmp_path / "trial.sqlite3", retrieval_mode="lexical")
    trial = fixture_trial(profile.state, profile, "lexical", status="needs_human", model_error="ToolUnavailable",
                          response_issue=response_issue, tokens_available=bool(response_issue))
    audited = repair.audit_trial(CASE, profile, IMAGE, BASE, FILES, trial)
    assert audited["violations"] == expected
    assert audited["input_tokens"] == (80 if response_issue else None)


def test_pair_summary_requires_both_arms_and_charges_tokens_on_failed_trials():
    coverage = {"shown": 1, "targets": 1}
    first = {"file_hits": 1, "function_anchor_hits": 1, "file_targets": 1, "function_targets": 1}

    def trial(passed, tokens):
        return {"passed": passed, "input_tokens": tokens, "output_tokens": 0,
                "function_coverage": coverage, "first_source": first}

    pairs = [
        {"case": "same", "valid": True, "trials": {"lexical": trial(False, 30), "hybrid": trial(True, 40)}},
        {"case": "same", "valid": True, "trials": {"lexical": trial(True, 50), "hybrid": trial(True, 60)}},
        {"case": "invalid", "valid": False, "trials": {"lexical": trial(True, 900), "hybrid": trial(False, 900)}},
    ]
    summary = repair.summarize_pairs(pairs)
    assert summary["outcomes"] == {"both_pass": 1, "lexical_only": 0, "hybrid_only": 1, "both_fail": 0}
    assert summary["valid_pairs"] == 2 and summary["invalid_pairs"] == 1
    assert summary["modes"]["lexical"]["total_tokens_per_success"] == 80
    assert summary["modes"]["hybrid"]["total_tokens_per_success"] == 50
    assert summary["modes"]["lexical"]["cases_repaired"] == summary["modes"]["hybrid"]["cases_repaired"] == 1
    assert summary["modes"]["hybrid"]["first_function_anchor_recall_at_3"] == 1


def test_evaluate_verifies_oracles_and_isolates_warmed_trials(tmp_path, monkeypatch):
    fixed = {PATH: Blob("100644", b"def normalize():\n    return 1\n")}
    original = {"status": "passed", "pytest": {"pytest_exit": 0, "tests": 1}, "duration_ms": 1}
    old = {"status": "failed", "pytest": {"pytest_exit": 1, "failures": 1}, "duration_ms": 1}
    calls = []
    monkeypatch.setattr(repair, "HOLDOUT", (CASE,))

    class Runner:
        name = "docker"

        def identify(self, profile):
            calls.append("identify")
            return IMAGE

    def prepare(root, directory, upstream, runner, model, *, fetch_archives):
        assert not fetch_archives
        assert runner.identify(None) == IMAGE
        profile = repair.Profile(directory, directory / "unused.sqlite3", retrieval_mode="lexical", model=model)
        return profile, BASE, FILES, fixed, "a" * 64, "b" * 64, original

    def oracle(case, runner, profile, image, files, changes):
        assert not changes and image == IMAGE
        calls.append("oracle")
        return old if files is FILES else original

    def warm(profile, base):
        assert profile.embedding_model == repair.EMBEDDING_MODEL and base == BASE
        calls.append("warm")
        return {"strategy": "hybrid"}

    def replay(case, profile, image, base, files, runner, state, arm, adaptive, context_strategy):
        assert image == IMAGE and base == BASE and files is FILES and adaptive
        assert context_strategy == repair.CONTEXT_STRATEGY and profile.state == state and not profile.github
        calls.append(arm)
        trial = fixture_trial(state, profile, arm)
        return {**trial, "passed": arm == "hybrid", "state_file": str(state)}

    monkeypatch.setattr(repair, "prepare_upstream", prepare)
    monkeypatch.setattr(repair, "warm_index", warm)
    monkeypatch.setattr(repair.history, "oracle_report", oracle)
    monkeypatch.setattr(repair.history, "replay_case", replay)
    report = repair.evaluate(tmp_path, split="holdout", model_cache=tmp_path, runner=Runner())
    assert calls[:4] == ["identify", "oracle", "oracle", "warm"]
    assert set(calls[4:]) == set(repair.ARMS)
    row, = report["cases"]
    pair, = row["pairs"]
    states = {trial["state_file"] for trial in pair["trials"].values()}
    assert len(states) == 2 and all((tmp_path / path).is_file() for path in states)
    assert report["index_warmup_errors"] == 0 and row["eligible"] and pair["valid"]
    assert report["summary"]["outcomes"]["hybrid_only"] == 1


def test_upstream_fetch_requires_explicit_opt_in(tmp_path, monkeypatch):
    def fetched(root, upstream, revision):
        raise RuntimeError(f"would fetch {revision}")

    monkeypatch.setattr(repair.history, "upstream_files", fetched)
    with pytest.raises(FileNotFoundError, match="cached source archive is missing"):
        repair.prepare_upstream(tmp_path, tmp_path / "run", UPSTREAM, None, "model")
    with pytest.raises(RuntimeError, match=f"would fetch {UPSTREAM.before}"):
        repair.prepare_upstream(tmp_path, tmp_path / "run", UPSTREAM, None, "model", fetch_archives=True)
