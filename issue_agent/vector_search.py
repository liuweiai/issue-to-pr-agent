"""Local SQLite vector retrieval over a caller's authorized, pinned Git snapshot."""

from __future__ import annotations

import hashlib
import math
import os
import re
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from threading import Lock

from .context import function_ranges
from .core import CAMEL, SHA, STOP, AgentError, Blob, digest, keyword_search, safe_path

_INDEX_VERSION = 2
_PASSAGE_CACHE_VERSION = 1
_CHUNK_CHARS = 1_800
_CHUNK_LINES = 48
_MAX_CHUNKS = 8_192
_BATCH_SIZE = 64
_WORDS = re.compile(r"[^\W_]+")
_HAN = re.compile(r"[\u3400-\u9fff]{2,}")
_MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,70}/[A-Za-z0-9][A-Za-z0-9._-]{0,140}")
_MODEL_ARTIFACTS = {".json", ".model", ".onnx", ".onnx_data", ".spm", ".txt"}


class VectorSearchError(AgentError):
    """Vector search was unavailable. A caller can explicitly fall back to keyword search."""


@dataclass(frozen=True)
class Chunk:
    path: str
    section: str
    symbol: str
    first: int
    last: int
    text: str

    def passage(self):
        return f"{self.path}\n{self.symbol}\n{self.text}"


@dataclass(frozen=True)
class _IndexBuild:
    cache_hit: bool
    indexed: int
    embedded: int = 0
    reused: int = 0
    embedding_ms: int = 0


def _searchable(files):
    return {path: blob for path, blob in files.items()
            if safe_path(path) and path.endswith(".py")
            and not any(part.startswith(".") for part in path.split("/"))
            and blob.mode in {"100644", "100755"} and blob.text() is not None}


def _split_range(path, section, symbol, lines, first, last):
    index = first
    while index <= last:
        start = index
        fragments = []
        size = 0
        while index <= last and len(fragments) < _CHUNK_LINES:
            line = lines[index - 1][:_CHUNK_CHARS]
            if fragments and size + len(line) + 1 > _CHUNK_CHARS:
                break
            fragments.append(line)
            size += len(line) + 1
            index += 1
        while fragments and not fragments[0].strip():
            fragments.pop(0)
            start += 1
        if fragments:
            yield Chunk(path, section, symbol, start, index - 1, "\n".join(fragments))


def _file_chunks(path, section, blob):
    content = blob.text()
    lines = content.split("\n")
    uncovered = 1
    # Git readers and keyword anchors use LF offsets. A lone CR is a newline to
    # the Python parser, so use fixed windows if those coordinate systems differ.
    functions = [] if "\r" in content.replace("\r\n", "") else function_ranges(content)
    for symbol, first, last in sorted(functions, key=lambda item: (item[1], item[2])):
        yield from _split_range(path, section, "", lines, uncovered, first - 1)
        yield from _split_range(path, section, symbol, lines, first, last)
        uncovered = max(uncovered, last + 1)
    yield from _split_range(path, section, "", lines, uncovered, len(lines))


def _index_chunks(source, tests):
    chunks = []
    for section, files in (("source", source), ("tests", tests)):
        for path, blob in sorted(files.items()):
            for chunk in _file_chunks(path, section, blob):
                if len(chunks) == _MAX_CHUNKS:
                    raise VectorSearchError("committed Python content exceeds the vector chunk limit")
                chunks.append(chunk)
    return chunks


@lru_cache(maxsize=8_192)
def _feature_hash(term):
    return int.from_bytes(hashlib.blake2s(term.encode(), digest_size=4).digest(), "little")


class _HashEmbedder:
    name = "hashed-token-512-v1"
    index_identity = name
    kind = "hashed_tokens"
    dimensions = 512
    max_distance = 0.86

    def embed(self, text):
        # Include whole identifiers, camel-case parts, and bigrams from Han text.
        terms = {part[:96].casefold() for word in _WORDS.findall(text)
                 for part in (word, *CAMEL.split(word)) if len(part) >= 2 and not part.isdecimal()}
        for word in _HAN.findall(text):
            terms.update(word[index:index + 2] for index in range(len(word) - 1))
        result = [0.0] * self.dimensions
        for term in terms - STOP:
            code = _feature_hash(term)
            result[code % self.dimensions] += 1.0 if code & (1 << 31) else -1.0
        return result

    def passages(self, texts):
        return map(self.embed, texts)

    def query(self, text):
        return self.embed(text)


class _FastEmbedder:
    kind = "pretrained_local"
    max_distance = 0.6

    def __init__(self, name, cache):
        if cache is None or not cache.is_dir():
            raise VectorSearchError("configure an existing local FastEmbed cache directory")
        try:
            import fastembed

            self.model = fastembed.TextEmbedding(model_name=name, cache_dir=str(cache), threads=2,
                                                 local_files_only=True)
            self.dimensions = self.model.embedding_size
            if type(self.dimensions) is not int or not 1 <= self.dimensions <= 4096:
                raise ValueError("unsupported vector dimension")
            # FastEmbed exposes the selected snapshot on its concrete implementation.
            # Its path also captures Hugging Face's immutable revision when present.
            implementation = getattr(self.model, "model", None)
            directory = Path(getattr(implementation, "_model_dir", cache)).resolve()
            artifacts = []
            for path in directory.rglob("*"):
                if path.suffix.lower() in _MODEL_ARTIFACTS and path.is_file():
                    stat = path.stat()
                    artifacts.append((path.relative_to(directory).as_posix(), stat.st_size, stat.st_mtime_ns))
                    if len(artifacts) > 256:
                        raise ValueError("local model directory contains too many artifacts")
            self.index_identity = [name, getattr(fastembed, "__version__", "unknown"), str(directory), sorted(artifacts)]
        except Exception as error:
            raise VectorSearchError("could not load the configured local FastEmbed model") from error
        self.name = "fastembed:" + name

    def passages(self, texts):
        try:
            yield from self.model.passage_embed(texts)
        except Exception as error:
            raise VectorSearchError("local FastEmbed passage embedding failed") from error

    def query(self, text):
        try:
            return next(iter(self.model.query_embed(text)))
        except Exception as error:
            raise VectorSearchError("local FastEmbed query embedding failed") from error


def _encode(sqlite_vec, embedding, dimensions):
    values = [float(value) for value in embedding]
    if len(values) != dimensions or any(not math.isfinite(value) or abs(value) > 1e10 for value in values):
        raise VectorSearchError("embedding vector has invalid dimensions or values")
    return sqlite_vec.serialize_float32(values) if any(values) else None


def _chunk_count(connection):
    if connection.execute("SELECT 1 FROM sqlite_schema WHERE name = 'index_metadata'").fetchone():
        row = connection.execute("SELECT chunk_count FROM index_metadata").fetchone()
        if row is not None and 0 <= row[0] <= _MAX_CHUNKS:
            return row[0]
        raise VectorSearchError("invalid vector index metadata")
    return None


def _embed_passages(passages, embedder, sqlite_vec):
    if not passages:
        return [], 0.0
    started = time.monotonic()
    vectors = [_encode(sqlite_vec, vector, embedder.dimensions)
               for _, vector in zip(passages, embedder.passages(passages), strict=True)]
    return vectors, time.monotonic() - started


def _batch_vectors(connection, passages, embedder, sqlite_vec, reuse):
    if not reuse:
        vectors, elapsed = _embed_passages(passages, embedder, sqlite_vec)
        return vectors, len(passages), elapsed

    hashes = [hashlib.sha256(passage.encode()).digest() for passage in passages]
    parameters = ", ".join("?" for _ in hashes)
    cached = dict(connection.execute(
        f"SELECT passage_hash, embedding FROM passage_cache.embeddings WHERE passage_hash IN ({parameters})", hashes
    ))
    missing = {key: passage for key, passage in zip(hashes, passages, strict=True) if key not in cached}
    vectors, elapsed = _embed_passages(list(missing.values()), embedder, sqlite_vec)
    new = dict(zip(missing, vectors, strict=True))
    connection.executemany("INSERT INTO passage_cache.embeddings VALUES (?, ?)", new.items())
    cached.update(new)
    return [cached[key] for key in hashes], len(new), elapsed


def _create_index(connection, source, tests, embedder, sqlite_vec, passage_database):
    cached = _chunk_count(connection)
    if cached is not None:
        return _IndexBuild(True, cached)
    if passage_database is not None:
        passage_database.parent.mkdir(parents=True, exist_ok=True)
        connection.execute("ATTACH DATABASE ? AS passage_cache", (str(passage_database),))

    # Both files use SQLite's rollback journal. BEGIN IMMEDIATE serializes
    # writers sharing a model cache, and commits the cache and snapshot together.
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        cached = _chunk_count(connection)
        if cached is not None:
            return _IndexBuild(True, cached)
        if passage_database is not None:
            connection.execute(f"""
                CREATE TABLE IF NOT EXISTS passage_cache.embeddings(
                    passage_hash BLOB PRIMARY KEY CHECK(length(passage_hash) = 32),
                    embedding BLOB CHECK(embedding IS NULL OR length(embedding) = {4 * embedder.dimensions})
                ) WITHOUT ROWID
            """)
        connection.execute("""
            CREATE TABLE chunks(id INTEGER PRIMARY KEY, path TEXT NOT NULL,
                                first_line INTEGER NOT NULL, last_line INTEGER NOT NULL)
        """)
        connection.execute(f"""
            CREATE VIRTUAL TABLE chunk_vectors USING vec0(
                chunk_id integer primary key, embedding float[{embedder.dimensions}] distance_metric=cosine, section text
            )
        """)
        chunks = _index_chunks(source, tests)
        inserted = embedded = reused = 0
        embedding_seconds = 0.0
        for start in range(0, len(chunks), _BATCH_SIZE):
            batch = chunks[start:start + _BATCH_SIZE]
            vectors, computed, elapsed = _batch_vectors(connection, [chunk.passage() for chunk in batch],
                                                         embedder, sqlite_vec, passage_database is not None)
            embedded += computed
            reused += len(batch) - computed
            embedding_seconds += elapsed
            rows, locations = [], []
            for chunk, encoded in zip(batch, vectors, strict=True):
                if encoded is None:
                    continue
                inserted += 1
                rows.append((inserted, encoded, chunk.section))
                locations.append((inserted, chunk.path, chunk.first, chunk.last))
            connection.executemany("INSERT INTO chunks VALUES (?, ?, ?, ?)", locations)
            connection.executemany("INSERT INTO chunk_vectors VALUES (?, ?, ?)", rows)
        connection.execute("CREATE TABLE index_metadata(chunk_count INTEGER NOT NULL)")
        connection.execute("INSERT INTO index_metadata VALUES (?)", (inserted,))
    return _IndexBuild(False, inserted, embedded, reused, round(embedding_seconds * 1000))


def _vector_hits(connection, embedding, files, limit, max_distance, section):
    if embedding is None or not files:
        return {}
    conditions = "AND section = ?" if section else ""
    params = (embedding, max(48, limit * 12), section) if section else (embedding, max(48, limit * 12))
    rows = connection.execute(f"""
        WITH nearest AS (
            SELECT chunk_id, distance FROM chunk_vectors
            WHERE embedding MATCH ? AND k = ? {conditions}
        )
        SELECT path, first_line, distance FROM nearest JOIN chunks ON id = chunk_id
        ORDER BY distance, path, first_line
    """, params)
    hits = {}
    for path, line, distance in rows:
        if path in files and path not in hits and distance is not None and distance <= max_distance:
            content = files[path].text().split("\n")
            if 1 <= line <= len(content):
                hits[path] = {"line": line, "text": content[line - 1][:250]}
    return hits


def _fuse(keyword, vector, limit):
    results = {result["path"]: {"path": result["path"], "score": round(10_000 / (60 + rank)),
                               "matches": list(result["matches"])}
               for rank, result in enumerate(keyword, 1)}
    for rank, (path, anchor) in enumerate(vector.items(), 1):
        hit = results.setdefault(path, {"path": path, "score": 0, "matches": []})
        hit["score"] += round(10_000 / (60 + rank))
        if not any(match["line"] == anchor["line"] for match in hit["matches"]):
            hit["matches"] = sorted([anchor, *hit["matches"][:4]], key=lambda match: match["line"])
    return sorted(results.values(), key=lambda hit: (-hit["score"], hit["path"]))[:limit]


class VectorSearch:
    def __init__(self, index_dir: Path, *, embedding_model: str = "hash", model_cache: Path | None = None,
                 reuse_embeddings: bool = True):
        self.index_dir = Path(index_dir)
        self.embedding_model = embedding_model
        self.model_cache = Path(model_cache) if model_cache is not None else None
        self.reuse_embeddings = reuse_embeddings
        self._embedder = None
        self._embedder_lock = Lock()

    def _load_embedder(self):
        with self._embedder_lock:
            if self._embedder is None:
                prefix, _, name = self.embedding_model.partition(":")
                if self.embedding_model == "hash":
                    self._embedder = _HashEmbedder()
                elif prefix == "fastembed" and _MODEL_NAME.fullmatch(name):
                    self._embedder = _FastEmbedder(name, self.model_cache)
                else:
                    raise VectorSearchError("embedding model must be hash or fastembed:vendor/model")
            return self._embedder

    def find(self, repo: Path, revision: str, source: dict[str, Blob], tests: dict[str, Blob],
             query: str, limit: int = 6) -> dict:
        """Fuse sqlite-vec and keyword hits, using the existing MCP result shape."""
        if not SHA.fullmatch(revision):
            raise VectorSearchError("vector search needs a pinned Git commit SHA")
        if not query.strip() or len(query) > 6_000 or not 1 <= limit <= 12:
            raise VectorSearchError("provide a nonempty query of up to 6000 characters and 1–12 results")
        index_started = time.monotonic()
        source, tests = _searchable(source), _searchable(tests)
        if source.keys() & tests.keys():
            raise VectorSearchError("source and test retrieval scopes overlap")
        try:
            import sqlite_vec

            embedder = self._load_embedder()
            model_scope = {"repo": os.path.normcase(str(Path(repo).resolve())),
                           "model": embedder.index_identity, "dimensions": embedder.dimensions}
            index_id = digest({**model_scope, "schema": _INDEX_VERSION, "reuse_embeddings": self.reuse_embeddings,
                               "revision": revision, "source": sorted(source), "tests": sorted(tests),
                               })
            self.index_dir.mkdir(parents=True, exist_ok=True)
            database = self.index_dir / f"{index_id}.sqlite3"
            passage_database = None
            if self.reuse_embeddings:
                cache_id = digest({**model_scope, "schema": _PASSAGE_CACHE_VERSION})
                passage_database = self.index_dir / "passages" / f"{cache_id}.sqlite3"
            with closing(sqlite3.connect(database, timeout=8)) as connection:
                connection.enable_load_extension(True)
                try:
                    sqlite_vec.load(connection)
                finally:
                    connection.enable_load_extension(False)
                index = _create_index(connection, source, tests, embedder, sqlite_vec, passage_database)
                index_ms = round((time.monotonic() - index_started) * 1000)
                search_started = time.monotonic()
                encoded = _encode(sqlite_vec, embedder.query(query), embedder.dimensions) if index.indexed else None
                sections = (("results", "", {**source, **tests}, limit),
                            ("source", "source", source, limit), ("tests", "tests", tests, min(3, limit)))
                vector_hits = {key: _vector_hits(connection, encoded, files, count_limit, embedder.max_distance, section)
                               for key, section, files, count_limit in sections}
        except (ImportError, OSError, sqlite3.Error, AttributeError, RecursionError, TypeError, ValueError) as error:
            if isinstance(error, sqlite3.Error):
                primary_code = getattr(error, "sqlite_errorcode", 0) & 0xFF
                if primary_code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                    raise VectorSearchError("local vector index is busy") from error
            raise VectorSearchError(f"local sqlite-vec retrieval failed ({type(error).__name__})") from error
        vector_ms = round((time.monotonic() - search_started) * 1000)
        keywords = keyword_search(source, tests, query, max(12, limit * 2), test_limit=12)
        ranked = {key: _fuse(keywords[key], vector_hits[key], count_limit) for key, _, _, count_limit in sections}
        return {**ranked, "retrieval": {"strategy": "hybrid", "vector_store": "sqlite-vec",
                                       "embedding_model": embedder.name, "embedding_kind": embedder.kind,
                                       "index_cache_hit": index.cache_hit, "indexed_chunks": index.indexed,
                                       "embedded_chunks": index.embedded, "reused_chunks": index.reused},
                "timing": {"index_ms": index_ms, "embedding_ms": index.embedding_ms, "vector_search_ms": vector_ms}}
