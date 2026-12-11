import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest

from issue_agent.core import Blob, keyword_search, search
from issue_agent.vector_search import VectorSearch, VectorSearchError

SHA = "a" * 40


def python(text):
    return Blob("100644", text.encode())


def test_vector_search_persists_real_index_and_adds_source_anchor(tmp_path):
    repo = tmp_path / "repo"
    cache = tmp_path / "vectors"
    corpus = {"src/calendar.py": python("\ndef format_date(value):\n    '''解析日期。'''\n    return value\n")}
    assert search(corpus, "解析日期") == []

    first = VectorSearch(cache).find(repo, SHA, corpus, {}, "解析日期")
    second = VectorSearch(cache).find(repo, SHA, corpus, {}, "解析日期")

    assert first["source"] == second["source"]
    assert first["source"][0]["path"] == "src/calendar.py"
    assert first["source"][0]["matches"] == [{"line": 2, "text": "def format_date(value):"}]
    assert first["retrieval"]["index_cache_hit"] is False
    assert second["retrieval"]["index_cache_hit"] is True
    assert first["retrieval"]["embedded_chunks"] == 1
    assert second["retrieval"]["embedded_chunks"] == second["retrieval"]["reused_chunks"] == 0
    assert second["timing"]["embedding_ms"] == 0
    assert second["retrieval"]["vector_store"] == "sqlite-vec"
    assert second["retrieval"]["embedding_model"] == "hashed-token-512-v1"
    (index,) = cache.glob("*.sqlite3")
    with sqlite3.connect(index) as database:
        ddl = database.execute("SELECT sql FROM sqlite_schema WHERE name = 'chunk_vectors'").fetchone()[0]
        assert "USING vec0(" in ddl


def test_repo_revision_and_allowed_paths_isolate_indexes_and_results(tmp_path):
    repo = tmp_path / "repo"
    cache = VectorSearch(tmp_path / "vectors")
    application = {"src/app.py": python("def stock_levels():\n    return 2\n")}
    tests = {"tests/test_stock.py": python("def test_stock_levels():\n    assert stock_levels() == 2\n"),
             "tests/.hidden.py": python("def hidden_stock_levels():\n    return 3\n"),
             "tests/notes.txt": python("stock levels notes")}
    original = cache.find(repo, SHA, application, tests, "stock levels")
    assert {result["path"] for result in original["results"]} == {"src/app.py", "tests/test_stock.py"}
    assert [result["path"] for result in original["tests"]] == ["tests/test_stock.py"]
    assert original["retrieval"]["indexed_chunks"] == 2

    changed_scope = cache.find(repo, SHA, application, {}, "stock levels")
    assert changed_scope["retrieval"]["index_cache_hit"] is False
    assert changed_scope["tests"] == []
    assert [result["path"] for result in changed_scope["results"]] == ["src/app.py"]

    changed_revision = cache.find(repo, "b" * 40, {"src/app.py": python("def greeting():\n    return 'hi'\n")},
                                  {}, "stock levels")
    assert changed_revision["results"] == []
    assert changed_revision["retrieval"]["index_cache_hit"] is False
    changed_repo = cache.find(tmp_path / "other", SHA, application, tests, "stock levels")
    assert changed_repo["retrieval"]["index_cache_hit"] is False
    assert changed_repo["retrieval"]["embedded_chunks"] == 2
    assert changed_repo["retrieval"]["reused_chunks"] == 0


def test_cross_revision_reuses_exact_passages_without_reusing_old_coordinates(tmp_path):
    repo, cache = tmp_path / "repo", tmp_path / "vectors"
    unchanged = "def calculate_discount():\n    return 1\n"
    first_source = {"src/pricing.py": python(unchanged + "\ndef apply_credit():\n    return 2\n"),
                    "src/legacy.py": python("def legacy_total():\n    return 3\n")}
    second_source = {"src/pricing.py": python("def apply_credit():\n    return 4\n\n" + unchanged)}

    first = VectorSearch(cache).find(repo, SHA, first_source, {}, "discount credit legacy total")
    incremental = VectorSearch(cache).find(repo, "b" * 40, second_source, {}, "discount credit legacy total")
    baseline = VectorSearch(cache, reuse_embeddings=False).find(
        repo, "b" * 40, second_source, {}, "discount credit legacy total"
    )

    assert first["retrieval"]["embedded_chunks"] == 3
    assert {result["path"] for result in first["results"]} == {"src/pricing.py", "src/legacy.py"}
    assert incremental["retrieval"]["index_cache_hit"] is False
    assert incremental["retrieval"]["indexed_chunks"] == 2
    assert incremental["retrieval"]["embedded_chunks"] == 1
    assert incremental["retrieval"]["reused_chunks"] == 1
    assert baseline["retrieval"]["index_cache_hit"] is False
    assert baseline["retrieval"]["embedded_chunks"] == 2
    assert baseline["retrieval"]["reused_chunks"] == 0
    assert incremental["results"] == baseline["results"]
    assert incremental["source"] == baseline["source"]
    assert [result["path"] for result in incremental["results"]] == ["src/pricing.py"]
    assert {match["line"] for match in incremental["source"][0]["matches"]} == {1, 4}


def test_concurrent_cold_revisions_compute_shared_passage_once(tmp_path):
    repo, cache = tmp_path / "repo", tmp_path / "vectors"
    source = {"src/config.py": python("def merge_config():\n    return {}\n")}
    barrier = Barrier(2)

    def search_revision(revision):
        barrier.wait(timeout=5)
        return VectorSearch(cache).find(repo, revision, source, {}, "merge config")

    with ThreadPoolExecutor(2) as executor:
        first, second = executor.map(search_revision, [SHA, "b" * 40])

    assert first["results"] == second["results"]
    assert all(not result["retrieval"]["index_cache_hit"] for result in (first, second))
    assert {(result["retrieval"]["embedded_chunks"], result["retrieval"]["reused_chunks"])
            for result in (first, second)} == {(1, 0), (0, 1)}


def test_busy_embedding_cache_leaves_warm_snapshot_available(tmp_path, monkeypatch):
    from issue_agent import vector_search

    repo, cache = tmp_path / "repo", tmp_path / "vectors"
    source = {"src/config.py": python("def merge_config():\n    return {}\n")}
    searcher = VectorSearch(cache)
    searcher.find(repo, SHA, source, {}, "merge config")
    (passage_database,) = (cache / "passages").glob("*.sqlite3")

    connect = sqlite3.connect

    def bounded_connect(database, **kwargs):
        kwargs["timeout"] = 0.05
        return connect(database, **kwargs)

    monkeypatch.setattr(vector_search.sqlite3, "connect", bounded_connect)
    connection = connect(passage_database)
    try:
        connection.execute("BEGIN IMMEDIATE")
        assert searcher.find(repo, SHA, source, {}, "merge config")["retrieval"]["index_cache_hit"] is True
        with pytest.raises(VectorSearchError, match="local vector index is busy"):
            searcher.find(repo, "b" * 40, source, {}, "merge config")
    finally:
        connection.close()

    assert searcher.find(repo, "b" * 40, source, {}, "merge config")["retrieval"]["reused_chunks"] == 1


def test_concurrent_first_queries_publish_exactly_one_index(tmp_path):
    barrier = Barrier(2)
    source = {"src/config.py": python("def merge_config():\n    return {}\n")}

    def cold_query():
        barrier.wait(timeout=5)
        return VectorSearch(tmp_path / "vectors").find(tmp_path / "repo", SHA, source, {}, "merge config")

    with ThreadPoolExecutor(2) as executor:
        futures = [executor.submit(cold_query) for _ in range(2)]
        first, second = [future.result(timeout=10) for future in futures]

    assert first["results"] == second["results"]
    assert {first["retrieval"]["index_cache_hit"], second["retrieval"]["index_cache_hit"]} == {True, False}


def test_hybrid_keyword_shortlist_preserves_existing_rank_and_ties():
    source = {f"src/item_{i}.py": python("def stock_levels():\n    return 2\n") for i in range(30)}
    tests = {f"tests/test_item_{i}.py": python("def test_stock_levels():\n    assert stock_levels() == 2\n")
             for i in range(30)}
    rankings = keyword_search(source, tests, "stock levels", 24, test_limit=12)
    assert rankings["results"] == search({**source, **tests}, "stock levels", 24)
    assert rankings["source"] == search(source, "stock levels", 24)
    assert rankings["tests"] == search(tests, "stock levels", 12)


def test_legacy_newlines_do_not_invalidate_source_anchors(tmp_path):
    source = {"src/geometry.py": python("def polygon_area(vertices):\r    return 0\r")}
    ranked = VectorSearch(tmp_path / "vectors").find(tmp_path / "repo", SHA, source, {}, "polygon area")
    assert ranked["source"][0]["matches"][0]["line"] == 1


def test_fastembed_is_explicit_and_only_uses_local_model_files(tmp_path, monkeypatch):
    model = "fastembed:BAAI/bge-small-en-v1.5"
    source = {"src/geometry.py": python("def polygon_area(vertices):\n    return 0\n")}
    cache = tmp_path / "models"
    searcher = VectorSearch(tmp_path / "vectors", embedding_model=model, model_cache=cache)
    with pytest.raises(VectorSearchError, match="local FastEmbed cache"):
        searcher.find(tmp_path / "repo", SHA, source, {}, "square surface")
    assert not cache.exists()

    class LocalModel:
        embedding_size = 3

        def __init__(self, **kwargs):
            assert kwargs["cache_dir"] == str(cache)
            assert kwargs["local_files_only"] is True

        def passage_embed(self, passages):
            return ([1.0, 0.0, 0.0] for _ in passages)

        def query_embed(self, query):
            return iter(([1.0, 0.0, 0.0],))

    cache.mkdir()
    monkeypatch.setitem(sys.modules, "fastembed", SimpleNamespace(TextEmbedding=LocalModel))
    weights = cache / "weights.onnx"
    weights.write_bytes(b"local model v1")
    result = searcher.find(tmp_path / "repo", SHA, source, {}, "square surface")
    assert result["source"][0]["path"] == "src/geometry.py"
    assert result["retrieval"]["embedding_model"] == model
    assert result["retrieval"]["embedding_kind"] == "pretrained_local"
    assert result["retrieval"]["embedded_chunks"] == 1

    next_revision = searcher.find(tmp_path / "repo", "b" * 40, source, {}, "square surface")
    assert next_revision["retrieval"]["reused_chunks"] == 1

    weights.write_bytes(b"updated local model v2")
    refreshed = VectorSearch(tmp_path / "vectors", embedding_model=model, model_cache=cache)
    result = refreshed.find(tmp_path / "repo", SHA, source, {}, "square surface")
    assert result["retrieval"]["index_cache_hit"] is False
    assert result["retrieval"]["embedded_chunks"] == 1
    assert result["retrieval"]["reused_chunks"] == 0


def test_failed_first_index_does_not_publish_incomplete_cache(tmp_path, monkeypatch):
    from issue_agent import vector_search

    passages = vector_search._HashEmbedder.passages

    def fail_second_batch(embedder, texts):
        if "triangle_area" in texts[0]:
            raise VectorSearchError("embedding interrupted")
        return passages(embedder, texts)

    cache = tmp_path / "vectors"
    source = {"src/geometry.py": python("def polygon_area(vertices):\n    return 0\n\n"
                                        "def triangle_area(vertices):\n    return 0\n")}
    query = (tmp_path / "repo", SHA, source, {}, "polygon area")
    with monkeypatch.context() as patch:
        patch.setattr(vector_search, "_BATCH_SIZE", 1)
        patch.setattr(vector_search._HashEmbedder, "passages", fail_second_batch)
        with pytest.raises(VectorSearchError, match="embedding interrupted"):
            VectorSearch(cache).find(*query)

    result = VectorSearch(cache).find(*query)
    assert result["retrieval"]["index_cache_hit"] is False
    assert result["retrieval"]["indexed_chunks"] == 2
    assert result["retrieval"]["embedded_chunks"] == 2
    assert result["retrieval"]["reused_chunks"] == 0
