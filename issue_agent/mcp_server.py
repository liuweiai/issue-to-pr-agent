"""Read-only repository search over MCP stdio, used by the workflow and external clients."""

import argparse
import asyncio
import json
import os
import queue
import sys
import threading
import time
from concurrent.futures import Future
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from importlib import import_module
from pathlib import Path

from .core import AgentError, Profile, Repository, keyword_search
from .vector_search import VectorSearch, VectorSearchError


def search_scope(snapshot, profile):
    files = {path: blob for path, blob in snapshot.items()
             if path.endswith(".py") and not any(part.startswith(".") for part in path.split("/"))}
    return ({p: b for p, b in files.items() if profile.writable(p)},
            {p: b for p, b in files.items() if p.startswith(profile.tests + "/")})


def search_snapshot(profile, revision, source, tests, index, query, limit):
    if not query.strip() or len(query) > 6000 or not 1 <= limit <= 12:
        raise ValueError("provide a nonempty query of up to 6000 characters and 1–12 results")
    started = time.monotonic()
    result = None
    metadata = {"strategy": "lexical"}
    if index is not None:
        try:
            result = index.find(profile.repo, revision, source, tests, query, limit)
        except VectorSearchError as exc:
            metadata.update(strategy="lexical_fallback", embedding_model=profile.embedding_model,
                            fallback_reason=str(exc)[:240])
    if result is None:
        result = {**keyword_search(source, tests, query, limit), "retrieval": metadata}
    result.setdefault("timing", {})["search_ms"] = round((time.monotonic() - started) * 1000)
    return {"base_sha": revision, **result}


def serve(profile, revision=None, *, index_dir=None):
    # Import native numerical modules before stdio starts its blocking stdin reader.
    # On Windows a first NumPy import during a tool call can stall until stdin closes.
    if profile.retrieval_mode == "hybrid":
        with suppress(ImportError, OSError):
            import_module("sqlite_vec")
            if profile.embedding_model.startswith("fastembed:"):
                import_module("fastembed")
    from mcp.server.fastmcp import FastMCP
    from mcp.types import ToolAnnotations
    from pydantic import BaseModel

    class Match(BaseModel):
        line: int
        text: str

    class Result(BaseModel):
        path: str
        score: int
        matches: list[Match]

    class SearchResponse(BaseModel):
        base_sha: str
        results: list[Result]
        source: list[Result]
        tests: list[Result]
        timing: dict[str, int]
        retrieval: dict[str, str | int | bool]

    repository = Repository(profile.repo)
    pinned = revision or repository.resolve(profile.base)
    started = time.monotonic()
    snapshot = repository.snapshot(pinned)
    snapshot_ms = round((time.monotonic() - started) * 1000)
    source, tests = search_scope(snapshot, profile)
    index = None
    if profile.retrieval_mode == "hybrid":
        index = VectorSearch(index_dir or profile.state.parent / "vector-index",
                             embedding_model=profile.embedding_model, model_cache=profile.model_cache)
    server = FastMCP("Issue Agent Repository Search")

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
    def search_repository(query: str, limit: int = 6) -> SearchResponse:
        """Search committed Python sources and tests from the configured repository."""
        result = search_snapshot(profile, pinned, source, tests, index, query, limit)
        result["timing"]["snapshot_ms"] = snapshot_ms
        return SearchResponse.model_validate(result)

    server.run(transport="stdio")


class MCPRepositorySearch:
    name = "mcp_stdio"

    def __init__(self, *, reuse=True):
        self.reuse = reuse
        self.current = ContextVar("mcp_repository_session", default=None)

    @contextmanager
    def scope(self, profile, revision):
        if not getattr(self, "reuse", False):
            yield
            return
        with _SearchSession(profile, revision) as session:
            token = self.current.set(session)
            try:
                yield
            finally:
                self.current.reset(token)

    def find(self, profile, revision, query, limit=6):
        current = getattr(self, "current", None)
        session = current.get() if current else None
        if session and session.profile == profile and session.revision == revision:
            return session.find(query, limit)
        with _SearchSession(profile, revision) as cold:
            return cold.find(query, limit)


class _SearchSession:
    def __init__(self, profile, revision):
        self.profile, self.revision = profile, revision
        self.lookup_timeout = 90 if profile.embedding_model.startswith("fastembed:") else 18
        self.commands = queue.Queue()
        self.thread = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if self.thread:
            self.commands.put(None)
            self.thread.join(timeout=self.lookup_timeout + 6)

    def find(self, query, limit):
        if self.thread is None:
            self.thread = threading.Thread(target=self.run, daemon=True)
            self.thread.start()
        future = Future()
        self.commands.put((query, limit, future))
        return future.result(timeout=self.lookup_timeout + 24)

    def run(self):
        while (command := self.commands.get()) is not None:
            try:
                if asyncio.run(self.exchange(command)):
                    break
            except Exception as exc:
                if not command[2].done():
                    command[2].set_exception(AgentError(f"MCP session failed ({type(exc).__name__})"))

    async def exchange(self, command):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        profile, revision = self.profile, self.revision
        args = [
            "-m", "issue_agent.mcp_server", "--repo", str(profile.repo), "--revision", revision,
            "--tests", profile.tests, "--editable", json.dumps(profile.editable),
            "--retrieval-mode", profile.retrieval_mode, "--embedding-model", profile.embedding_model,
            "--index-dir", str((profile.state.parent / "vector-index").resolve()),
        ]
        if profile.model_cache:
            args += ["--model-cache", str(profile.model_cache.resolve())]
        params = StdioServerParameters(command=sys.executable, args=args)
        with open(os.devnull, "w", encoding="utf-8") as stderr:
            stopping = False
            try:
                started = time.monotonic()
                async with stdio_client(params, errlog=stderr) as (reader, writer):
                    async with ClientSession(reader, writer) as session:
                        async with asyncio.timeout(18):
                            await session.initialize()
                        connection_ms = round((time.monotonic() - started) * 1000)
                        fresh = True
                        while command is not None:
                            query, limit, future = command
                            async with asyncio.timeout(self.lookup_timeout):
                                result = await session.call_tool("search_repository", {"query": query, "limit": limit})
                            data = result.structuredContent
                            if (result.isError or not isinstance(data, dict) or data.get("base_sha") != revision
                                    or not isinstance(data.get("timing"), dict)):
                                raise AgentError("MCP search response did not match the pinned Git snapshot")
                            timing = data["timing"]
                            timing["connection_ms"] = connection_ms
                            timing["reused"] = int(not fresh)
                            if not fresh:
                                timing["snapshot_ms"] = 0
                            future.set_result(data)
                            connection_ms = 0
                            fresh = False
                            command = await asyncio.to_thread(self.commands.get)
                        stopping = True
            except Exception as exc:
                cause = exc
                while isinstance(cause, ExceptionGroup):
                    cause = cause.exceptions[0]
                if command is not None and not command[2].done():
                    error = cause if isinstance(cause, (TimeoutError, AgentError)) else AgentError(
                        f"MCP stdio search failed ({type(cause).__name__})"
                    )
                    command[2].set_exception(error)
            return stopping


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--tests", required=True)
    parser.add_argument("--editable", required=True)
    parser.add_argument("--retrieval-mode", choices=("lexical", "hybrid"), required=True)
    parser.add_argument("--index-dir", required=True, type=Path)
    parser.add_argument("--embedding-model", default="hash")
    parser.add_argument("--model-cache", type=Path)
    args = parser.parse_args()
    serve(Profile(args.repo, Path(os.devnull), tests=args.tests, editable=tuple(json.loads(args.editable)),
                  retrieval_mode=args.retrieval_mode, embedding_model=args.embedding_model,
                  model_cache=args.model_cache), args.revision, index_dir=args.index_dir)
