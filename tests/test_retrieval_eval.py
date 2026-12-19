import json
import sys
import zipfile
from copy import deepcopy

import pytest

from issue_agent import retrieval_eval
from issue_agent.core import Blob
from issue_agent.history_cases import HistoricalCase, Upstream


SOURCE = b"def wrong():\n    return 0\n\ndef actual_target():\n    return 1\n"
PATH = "src/example/normalize.py"
QUERY = "Keep parenthesized groups\nAn empty group is invalid.\n"
UPSTREAM = Upstream("example/package", "a" * 40, "b" * 40, "src/example/", ("test_groups.py",))
CASE = HistoricalCase("empty-group", UPSTREAM, 4, "Keep parenthesized groups", "An empty group is invalid.",
                      (PATH,), "hidden oracle", ((PATH, "actual_target"),))


@pytest.fixture
def history(tmp_path, monkeypatch):
    monkeypatch.setattr(retrieval_eval, "HOLDOUT", (CASE,))
    return tmp_path


def write_archive(root, *, revision=UPSTREAM.before, prefix="example", compression=zipfile.ZIP_STORED,
                  test_source="def test_groups(): pass"):
    directory = root / "archives"
    directory.mkdir()
    path = directory / f"{UPSTREAM.before}.zip"
    with zipfile.ZipFile(path, "w", compression=compression) as archive:
        archive.comment = revision.encode()
        archive.writestr(f"{prefix}/{PATH}", SOURCE)
        archive.writestr(f"{prefix}/tests/test_groups.py", test_source)
        archive.writestr(f"{prefix}/tests/test_unselected.py", "ignored")
        archive.writestr(f"{prefix}/docs/target.py", "ignored")
    return path


class Hybrid:
    def __init__(self):
        self.calls = 0

    def find(self, repo, revision, source, tests, query, limit):
        self.calls += 1
        assert revision == UPSTREAM.before
        assert source == {PATH: Blob("100644", SOURCE)}
        assert list(tests) == ["tests/test_groups.py"]
        assert query == QUERY
        assert limit == 3
        hit = {"path": PATH, "score": 1, "matches": [{"line": 4, "text": "def actual_target():"}]}
        return {"results": [hit], "source": [hit], "tests": [],
                "retrieval": {"strategy": "hybrid", "embedding_model": "test-hash",
                              "index_cache_hit": self.calls > 1}}


def test_evaluates_pinned_snapshot_without_query_labels(history):
    write_archive(history)
    hybrid = Hybrid()
    report = retrieval_eval.evaluate(history, hybrid, split="holdout", limit=3, repeats=2)
    assert hybrid.calls == 2
    assert report["evaluated"] == 1
    assert report["missing_snapshots"] == 0
    row, = report["cases"]
    assert (row["case"], row["corpus"], row["base_sha"], row["query"]) == (
        CASE.name, "holdout", UPSTREAM.before, QUERY)
    assert len(row["archive_sha256"]) == 64
    assert row["targets"] == {"files": [PATH], "functions": [{"path": PATH, "function": "actual_target"}]}
    trial = row["modes"]["hybrid"]
    assert trial["file_hits"] == trial["function_anchor_hits"] == 1
    assert len(trial["query_ms"]) == 2
    assert trial["query_ms"][0] >= 0
    assert trial["retrieval"]["index_cache_hit"]
    assert trial["index_cache_hits"] == [False, True]
    assert report["summary"]["holdout"]["hybrid"]["function_anchor_recall_at_k"] == 1
    assert report["summary"]["holdout"]["hybrid"]["cache_hit_queries"] == 1
    assert "keyword" in row["modes"]


def test_function_anchor_requires_a_match_inside_its_definition():
    files = {PATH: Blob("100644", SOURCE)}
    ranked = [{"path": PATH, "matches": [{"line": 2, "text": "return 0"}]}]
    scores = retrieval_eval.score(CASE, files, ranked, limit=3)
    assert scores["file_hits"] == 1
    assert scores["function_anchor_hits"] == 0


def test_public_split_does_not_relabel_old_holdouts(history, monkeypatch):
    monkeypatch.setattr(retrieval_eval, "PUBLIC_CASES", (CASE,), raising=False)
    write_archive(history)
    report = retrieval_eval.evaluate(history, Hybrid(), split="public", limit=3, repeats=1)
    assert report["cases"][0]["corpus"] == "public"
    assert report["summary"]["public"]["hybrid"]["complete_functions"] == {"window": 1, "ast": 1, "linked-ast": 1}
    assert report["summary"]["public"]["hybrid"]["context_bytes"]["linked-ast"] == len(SOURCE)
    assert "holdout" not in report["summary"]


def test_identical_anchors_only_ast_contains_whole_target():
    long_source = (b"def actual_target():\n" + b"    value = 123\n" * 50 + b"    return value\n"
                   + b"#irrelevant\n"*1600)
    files = {PATH: Blob("100644", long_source)}
    matches = [{"path": PATH, "matches": [{"line": 1}]}]
    result = retrieval_eval.score(CASE, files, matches, limit=3)
    assert result["function_anchor_hits"] == 1
    assert result["complete_functions"] == {"window": 0, "ast": 1, "linked-ast": 1}
    assert not any(retrieval_eval.score(CASE, files, [], limit=3)["complete_functions"].values())


@pytest.mark.parametrize(("split", "count"), [("context-holdout", 4), ("broad_holdout", 6)])
def test_existing_repair_splits_are_also_available_to_offline_context_scoring(tmp_path, split, count):
    report = retrieval_eval.evaluate(tmp_path, Hybrid(), split=split, repeats=1)
    assert report["missing_snapshots"] == count
    assert {r["corpus"] for r in report["cases"]} == {split}
    assert not set(r["case"] for r in report["cases"]).intersection(c.name for c in retrieval_eval.PUBLIC_CASES)


def test_offline_context_uses_the_same_test_directory_mapping_as_repairs(tmp_path):
    from dataclasses import replace
    write_archive(tmp_path)
    with zipfile.ZipFile(tmp_path / "archives" / (UPSTREAM.before + ".zip"), "a") as z:
        z.writestr("example/testing/test_groups.py", b"def test_pinned(): pass")
    _, tests, _ = retrieval_eval.cached_snapshot(tmp_path, replace(UPSTREAM, test_directory="testing"))
    assert tests["tests/test_groups.py"].raw == b"def test_pinned(): pass"


def test_lost_complete_functions_fail_a_frozen_context_baseline(baseline):
    trial = baseline["cases"][0]["modes"]["hybrid"]
    trial["covered_symbols"] = {"window": list(trial["matched_functions"]), "ast": list(trial["matched_functions"])}
    candidate = deepcopy(baseline)
    candidate["cases"][0]["modes"]["hybrid"]["covered_symbols"]["ast"].clear()
    result = retrieval_eval.compare_baseline(candidate, baseline)
    assert result["status"] == "regressed" and result["failed_cases"] == [CASE.name]
    assert result["regressions"][0]["lost_context"]["ast"][0]["function"] == "actual_target"


def test_offline_missing_snapshot_is_reported_without_retrieval(history):
    hybrid = Hybrid()
    report = retrieval_eval.evaluate(history, hybrid, split="holdout")
    assert report["evaluated"] == 0
    assert report["missing_snapshots"] == 1
    assert report["summary"] == {}
    assert report["cases"][0]["status"] == "missing_snapshot"
    assert UPSTREAM.before in report["cases"][0]["reason"]
    assert hybrid.calls == 0


def test_rejects_local_archive_with_a_different_pinned_revision(history):
    write_archive(history, revision=UPSTREAM.fixed)
    with pytest.raises(retrieval_eval.AgentError, match="pinned commit"):
        retrieval_eval.evaluate(history, Hybrid(), split="holdout")


@pytest.fixture
def baseline(history):
    write_archive(history)
    report = retrieval_eval.evaluate(history, Hybrid(), split="holdout", repeats=1)
    # The control also hit the target file. Each arm protects its own prior matches.
    report["cases"][0]["modes"]["keyword"]["matched_files"] = [PATH]
    return report


def test_baseline_gate_uses_case_targets_in_both_arms(baseline):
    candidate = deepcopy(baseline)
    case = candidate["cases"][0]
    case["modes"]["keyword"]["matched_files"].clear()
    case["modes"]["hybrid"]["matched_functions"].clear()
    result = retrieval_eval.compare_baseline(candidate, baseline)
    assert result["status"] == "regressed"
    assert result["failed_cases"] == [CASE.name]
    assert result["regressions"] == [
        {"case": CASE.name, "mode": "keyword", "lost_files": [PATH], "lost_functions": []},
        {"case": CASE.name, "mode": "hybrid", "lost_files": [],
         "lost_functions": [{"path": PATH, "function": "actual_target"}]},
    ]


def test_baseline_gate_ignores_latency_and_repeat_count(baseline):
    candidate = deepcopy(baseline)
    candidate["repeats"] = 2
    candidate["cases"][0]["modes"]["hybrid"]["query_ms"] = [10000, 20000]
    candidate["cases"][0]["modes"]["hybrid"]["retrieval"]["index_cache_hit"] = True
    result = retrieval_eval.compare_baseline(candidate, baseline)
    assert result["status"] == "passed"
    assert result["failed_cases"] == []


def test_baseline_gate_accepts_equivalent_revision_archives(history):
    tag_root = history / "tag"
    sha_root = history / "sha"
    tag_root.mkdir()
    sha_root.mkdir()
    write_archive(tag_root, prefix="example-1.0")
    write_archive(sha_root, prefix=f"example-{UPSTREAM.before}", compression=zipfile.ZIP_DEFLATED)

    baseline = retrieval_eval.evaluate(tag_root, Hybrid(), split="holdout", repeats=1)
    current = retrieval_eval.evaluate(sha_root, Hybrid(), split="holdout", repeats=1)
    assert current["cases"][0]["archive_sha256"] != baseline["cases"][0]["archive_sha256"]
    assert retrieval_eval.compare_baseline(current, baseline)["status"] == "passed"


def test_baseline_gate_rejects_modified_snapshot_under_same_revision(history):
    write_archive(history)
    changed = history / "changed"
    changed.mkdir()
    write_archive(changed, test_source="def test_groups(): assert False")

    baseline = retrieval_eval.evaluate(history, Hybrid(), split="holdout", repeats=1)
    current = retrieval_eval.evaluate(changed, Hybrid(), split="holdout", repeats=1)
    result = retrieval_eval.compare_baseline(current, baseline)
    assert result["status"] == "incomparable"
    assert result["incompatible"] == [{"case": CASE.name, "fields": ["snapshot_sha256"]}]


@pytest.mark.parametrize(("field", "value"), [
    ("query", "a different evaluation input"), ("base_sha", "b" * 40), ("snapshot_sha256", "c" * 64),
    ("targets", {"files": [], "functions": []}),
])
def test_baseline_gate_rejects_changed_case_inputs(baseline, field, value):
    candidate = deepcopy(baseline)
    candidate["cases"][0][field] = value
    result = retrieval_eval.compare_baseline(candidate, baseline)
    assert result["status"] == "incomparable"
    assert result["failed_cases"] == [CASE.name]
    assert field in result["incompatible"][0]["fields"]


def test_baseline_gate_requires_the_same_case_ids(baseline):
    candidate = deepcopy(baseline)
    candidate["cases"][0]["case"] = "different-case"
    result = retrieval_eval.compare_baseline(candidate, baseline)
    assert result["status"] == "incomparable"
    assert result["failed_cases"] == sorted([CASE.name, "different-case"])
    assert result["incompatible"] == [
        {"fields": ["cases"], "missing_cases": [CASE.name], "unexpected_cases": ["different-case"]},
    ]


def test_baseline_gate_rejects_incompatible_schema_cutoff_and_model(baseline):
    candidate = deepcopy(baseline)
    candidate.update(schema_version=baseline["schema_version"] + 1, top_k=5)
    result = retrieval_eval.compare_baseline(candidate, baseline)
    assert result["status"] == "incomparable"
    assert set(result["incompatible"][0]["fields"]) == {"schema_version", "top_k"}

    candidate = deepcopy(baseline)
    candidate["cases"][0]["modes"]["hybrid"]["retrieval"]["embedding_model"] = "other-model"
    result = retrieval_eval.compare_baseline(candidate, baseline)
    assert result["status"] == "incomparable"
    assert result["failed_cases"] == [CASE.name]
    assert "hybrid.retrieval" in result["incompatible"][0]["fields"]


@pytest.mark.parametrize("missing_snapshot", [True, False])
def test_baseline_cli_fails_and_writes_report(history, baseline, monkeypatch, missing_snapshot):
    prior = history / "baseline.json"
    prior.write_text(json.dumps(baseline), encoding="utf-8")
    output = history / "candidate.json"
    root = history / "empty" if missing_snapshot else history
    monkeypatch.setattr(sys, "argv", [
        "retrieval_eval", "--history-root", str(root), "--split", "holdout",
        "--baseline", str(prior), "--report", str(output), "--repeats", "1",
    ])
    if not missing_snapshot:
        candidate = deepcopy(baseline)
        candidate["cases"][0]["modes"]["hybrid"]["matched_functions"].clear()
        monkeypatch.setattr(retrieval_eval, "evaluate", lambda *a, **kw: candidate)
    assert retrieval_eval.main() == 1
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["baseline"]["status"] == ("incomparable" if missing_snapshot else "regressed")
    assert report["baseline"]["failed_cases"] == [CASE.name]
    assert report["missing_snapshots"] == int(missing_snapshot)
