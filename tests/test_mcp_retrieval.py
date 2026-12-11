from dataclasses import replace

from issue_agent.core import Blob, Profile, search
from issue_agent.mcp_server import MCPRepositorySearch, keyword_search, search_scope, search_snapshot
from issue_agent.vector_search import VectorSearchError


def test_keyword_merge_and_scope(tmp_path):
    profile = Profile(tmp_path, tmp_path / "tasks.db")
    blob = Blob("100644", b"def format_total(value):\n    return round(value)\n")
    snapshot = {p: blob for p in ("src/money.py", "tests/test_money.py", "tools/money.py",
                                  "tests/.cache/data.py", "tests/note.txt")}
    source, tests = search_scope(snapshot, profile)
    assert set(source) == {"src/money.py"}
    assert set(tests) == {"tests/test_money.py"}
    assert keyword_search(source, tests, "format total", 1)["results"] == search(
        {**source, **tests}, "format total", 1
    )


def test_failed_vector_lookup_keeps_keyword_evidence(tmp_path):
    class UnavailableIndex:
        def find(self, *args):
            raise VectorSearchError("test index unavailable")

    profile = Profile(tmp_path, tmp_path / "tasks.db")
    source = {"src/money.py": Blob("100644", b"def format_total(): pass")}
    response = search_snapshot(profile, "a" * 40, source, {}, UnavailableIndex(), "total", 1)
    assert response["source"] == keyword_search(source, {}, "total", 1)["source"]
    assert response["retrieval"]["strategy"] == "lexical_fallback"
    assert response["retrieval"]["fallback_reason"] == "test index unavailable"


def test_default_mcp_uses_persistent_vectors_and_can_switch_to_keyword(tmp_path):
    from issue_agent.core import Repository
    from issue_agent.fixtures import CASES, fixture

    profile = Profile(tmp_path / "repo", tmp_path / "tasks.db")
    fixture(CASES[0], profile.repo)
    revision = Repository(profile.repo).resolve(profile.base)
    client = MCPRepositorySearch()
    first = client.find(profile, revision, "clamp lower bound")
    second = client.find(profile, revision, "clamp lower bound")
    assert first["base_sha"] == second["base_sha"] == revision
    assert first["retrieval"]["strategy"] == "hybrid"
    assert first["retrieval"]["index_cache_hit"] is False
    assert second["retrieval"]["index_cache_hit"] is True
    assert second["source"] == first["source"]
    lexical = client.find(replace(profile, retrieval_mode="lexical"), revision, "clamp lower bound")
    assert lexical["retrieval"]["strategy"] == "lexical"
