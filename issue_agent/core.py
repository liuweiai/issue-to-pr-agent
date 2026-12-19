from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import subprocess
import threading
import tomllib
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

MAX_REPO_BYTES = 8 * 1024 * 1024
MAX_FILE_BYTES = 256 * 1024
MAX_FILES = 800
SHA = re.compile(r"[0-9a-f]{40}")
SEGMENT = re.compile(r"[A-Za-z0-9_.-]{1,120}")
RESERVED = {
    "con", "prn", "aux", "nul",
    *(f"{prefix}{number}" for prefix in ("com", "lpt") for number in range(1, 10)),
}


class AgentError(Exception):
    """An operational error suitable for the local audit log."""


class PolicyError(AgentError):
    """An input or patch outside the allowed maintenance scope."""


def canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()


def digest(value) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def safe_path(path: str) -> bool:
    return isinstance(path, str) and 0 < len(path) <= 240 and all(
        SEGMENT.fullmatch(part)
        and not part.endswith(".")
        and part.split(".")[0].casefold() not in RESERVED
        and part.casefold() != ".git"
        for part in path.split("/")
    )


@dataclass(frozen=True)
class Profile:
    repo: Path
    state: Path
    github: str = ""
    base: str = "main"
    editable: tuple[str, ...] = ("src/",)
    tests: str = "tests"
    image: str = "issue-agent-sandbox:0.1"
    test_timeout: int = 35
    model: str = "deepseek-flash"
    input_usd_per_million: float | None = None
    output_usd_per_million: float | None = None
    retrieval_mode: str = "hybrid"
    embedding_model: str = "hash"
    model_cache: Path | None = None
    recall_merged: bool = False
    context_strategy: str = "focused-ast"

    def __post_init__(self):
        if type(self.recall_merged) is not bool:
            raise PolicyError("recall_merged must be a boolean")
        if self.context_strategy not in ("window", "ast", "focused-ast", "linked-ast"):
            raise PolicyError("unsupported source context strategy")
        if self.github and not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", self.github):
            raise PolicyError("github must be OWNER/REPO")
        if not safe_path(self.base) or self.base.startswith("-"):
            raise PolicyError("base must be a simple Git branch name")
        if not safe_path(self.tests) or self.tests.startswith(("-", ".")):
            raise PolicyError("tests must name a repository-relative directory")
        if not self.editable or any(
            not prefix.endswith("/") or not safe_path(prefix[:-1]) for prefix in self.editable
        ):
            raise PolicyError("editable must list explicit repository directories ending in /")
        if type(self.test_timeout) is not int or not 1 <= self.test_timeout <= 180:
            raise PolicyError("test_timeout must be 1–180 seconds")
        if not re.fullmatch(r"[a-z0-9][a-z0-9._:/-]{0,199}", self.image):
            raise PolicyError("invalid sandbox image name")
        if self.retrieval_mode not in {"hybrid", "lexical"}:
            raise PolicyError("retrieval_mode must be hybrid or lexical")
        if self.embedding_model != "hash":
            if not re.fullmatch(r"fastembed:[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", self.embedding_model):
                raise PolicyError("embedding_model must be hash or fastembed:OWNER/MODEL")
            if self.model_cache is None:
                raise PolicyError("configure model_cache for local FastEmbed inference")
        for price in (self.input_usd_per_million, self.output_usd_per_million):
            if price is not None and (
                type(price) not in (int, float) or not 0 <= price < 10000
            ):
                raise PolicyError("token prices must be nonnegative numbers below 10000")

    @classmethod
    def load(cls, path: Path):
        with path.open("rb") as handle:
            data = tomllib.load(handle)["agent"]
        data["repo"] = (path.parent / data["repo"]).resolve()
        data["state"] = (path.parent / data.get("state", ".state/live.sqlite3")).resolve()
        if "model_cache" in data:
            data["model_cache"] = (path.parent / data["model_cache"]).resolve()
        if "editable" in data:
            data["editable"] = tuple(data["editable"])
        return cls(**data)

    def binding(self, *, include_retrieval=True):
        binding = {
            "repo": str(self.repo.resolve()), "github": self.github.casefold(),
            "base": self.base, "editable": list(self.editable), "tests": self.tests,
            "image": self.image, "test_timeout": self.test_timeout, "model": self.model,
            "input_usd_per_million": self.input_usd_per_million,
            "output_usd_per_million": self.output_usd_per_million,
        }
        if include_retrieval:
            binding.update(retrieval_mode=self.retrieval_mode, embedding_model=self.embedding_model)
        return binding

    def writable(self, path: str) -> bool:
        parts = path.casefold().split("/")
        filename = parts[-1]
        return (
            safe_path(path)
            and any(path.startswith(prefix) for prefix in self.editable)
            and filename.endswith(".py")
            and not any(part.startswith(".") or part in {"tests", "test"} for part in parts)
            and not filename.startswith("test_")
            and not filename.endswith("_test.py")
            and filename not in {"conftest.py", "setup.py", "sitecustomize.py", "usercustomize.py"}
            and path.casefold() != self.tests.casefold()
            and not path.casefold().startswith(self.tests.casefold() + "/")
        )


@dataclass(frozen=True)
class ProcessResult:
    code: int
    output: bytes
    timed_out: bool
    truncated: bool


def capture(args, *, timeout, limit, input_data=b"", cwd=None, env=None) -> ProcessResult:
    """Drain one combined stream while retaining a bounded prefix."""
    with subprocess.Popen(
        args, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, shell=False,
    ) as process:
        output = bytearray()
        truncated = False

        def read():
            nonlocal truncated
            while chunk := process.stdout.read1(8192):
                kept = min(len(chunk), limit - len(output))
                output.extend(chunk[:kept])
                truncated |= kept != len(chunk)

        def feed():
            with contextlib.suppress(BrokenPipeError, OSError):
                with process.stdin:
                    process.stdin.write(input_data)

        reader = threading.Thread(target=read, daemon=True)
        writer = threading.Thread(target=feed, daemon=True)
        reader.start()
        writer.start()
        timed_out = False
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            process.kill()
            process.wait()
        writer.join()
        reader.join()
        return ProcessResult(process.returncode, bytes(output), timed_out, truncated)


@dataclass(frozen=True)
class Blob:
    mode: str
    raw: bytes

    def text(self) -> str | None:
        if len(self.raw) > MAX_FILE_BYTES or b"\0" in self.raw:
            return None
        try:
            return self.raw.decode("utf-8")
        except UnicodeDecodeError:
            return None


class Repository:
    def __init__(self, path: Path):
        self.path = path

    def git(self, *args, input_data=b"", limit=MAX_REPO_BYTES + 256_000) -> bytes:
        env = {key: val for key, val in os.environ.items()
               if not key.upper().startswith("GIT_")
               and key.upper() not in {"GITHUB_TOKEN", "GITHUB_READ_TOKEN", "DEEPSEEK_API_KEY",
                                       "ISSUE_AGENT_WEBHOOK_SECRET"}}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_REPLACE_OBJECTS="1",
                   GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
        result = capture(["git", "-C", str(self.path), *args], timeout=20, limit=limit,
                         input_data=input_data, env=env)
        if result.code or result.timed_out or result.truncated:
            raise AgentError(f"Git {args[0]} failed or exceeded the snapshot limits")
        return result.output

    def resolve(self, ref: str) -> str:
        sha = self.git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
        if not SHA.fullmatch(sha):
            raise AgentError("a SHA-1 Git repository is required")
        return sha

    def snapshot(self, sha: str) -> dict[str, Blob]:
        if not SHA.fullmatch(sha):
            raise PolicyError("invalid base SHA")
        by_path = {}
        normalized = set()
        for entry in self.git("ls-tree", "-r", "-z", sha, limit=256_000).split(b"\x00")[:-1]:
            header, raw_path = entry.split(b"\t", 1)
            mode, kind, oid = header.decode("ascii").split()
            path = raw_path.decode("utf-8", errors="replace")
            if (
                kind != "blob" or mode not in {"100644", "100755"} or not safe_path(path)
                or path.casefold() in normalized
            ):
                raise PolicyError(f"snapshot contains an unsupported tracked entry: {path[:160]!r}")
            normalized.add(path.casefold())
            by_path[path] = (mode, oid)
        if len(by_path) > MAX_FILES:
            raise PolicyError(f"repository exceeds {MAX_FILES} tracked files")

        object_ids = list(dict.fromkeys(oid for _, oid in by_path.values()))
        data = io.BytesIO(self.git("cat-file", "--batch", input_data="".join(
            oid + "\n" for oid in object_ids
        ).encode()))
        blobs = {}
        for oid in object_ids:
            parts = data.readline().decode("ascii").split()
            if len(parts) != 3 or parts[:2] != [oid, "blob"] or not parts[2].isdigit():
                raise AgentError("Git returned invalid blob metadata")
            size = int(parts[2])
            raw = data.read(size)
            if len(raw) != size or data.read(1) != b"\n":
                raise AgentError("Git returned an incomplete snapshot")
            blobs[oid] = raw
        if sum(len(blobs[oid]) for _, oid in by_path.values()) > MAX_REPO_BYTES:
            raise PolicyError("repository exceeds the snapshot byte limit")
        return {path: Blob(mode, blobs[oid]) for path, (mode, oid) in by_path.items()}


def archive(files: dict[str, Blob], edits: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as bundle:
        for path, blob in files.items():
            raw = edits[path].encode("utf-8") if path in edits else blob.raw
            bundle.writestr(zipfile.ZipInfo(path), raw, compress_type=zipfile.ZIP_DEFLATED)
    return buffer.getvalue()


WORDS = re.compile(r"[A-Za-z_][A-Za-z_0-9]{2,}")
STOP = set("please should would could when with from this that expected actual issue test tests code failing returns return fix error does after before change using true false".split())
CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def search_terms(text):
    terms = set()
    for word in WORDS.findall(text):
        terms.add(word.lower())
        for part in CAMEL.split(word.replace("_", " ")):
            terms.update(w.lower() for w in part.split() if len(w) >= 3)
    return terms


def search(files: dict[str, Blob], query: str, limit: int = 6) -> list[dict]:
    tokens = search_terms(query[:6000]) - STOP
    candidates = []
    for path, blob in files.items():
        parts = PurePosixPath(path).parts
        if not path.endswith(".py") or any(part.startswith(".") for part in parts):
            continue
        content = blob.text()
        if content is None:
            continue
        filename = {part.lower() for part in re.split(r"[^a-zA-Z0-9]+", path)}
        stem = PurePosixPath(path).stem.lower()
        filename.update(search_terms(PurePosixPath(path).stem))
        if stem.endswith("utils") and len(stem) >= 8:
            filename.add(stem.removesuffix("utils"))
        ranked_lines = []
        for number, line in enumerate(content.split("\n"), 1):
            matches = tokens.intersection(search_terms(line))
            if matches:
                definition = re.match(r"\s*(?:async\s+def|def|class)\s+(\w+)", line)
                symbol_bonus = 6 if definition and matches.intersection(search_terms(definition[1])) else 0
                ranked_lines.append((len(matches) + symbol_bonus, number, line[:250]))
        score = 4 * len(filename & tokens) + 8 * (stem in tokens)
        score += sum(item[0] for item in sorted(ranked_lines, reverse=True)[:4])
        if score:
            lines = sorted(sorted(ranked_lines, key=lambda item: (-item[0], item[1]))[:5],
                           key=lambda item: item[1])
            candidates.append((score, path, [{"line": n, "text": line} for _, n, line in lines]))
    return [
        {"path": path, "score": score, "matches": matches}
        for score, path, matches in sorted(candidates, key=lambda item: (-item[0], item[1]))[:limit]
    ]


def keyword_search(source, tests, query, limit=6, *, test_limit=3):
    """Score each scope once, retaining the same ordering for the global shortlist."""
    source_hits = search(source, query, limit)
    test_hits = search(tests, query, limit)
    combined = sorted(source_hits + test_hits, key=lambda hit: (-hit["score"], hit["path"]))
    return {"results": combined[:limit], "source": source_hits, "tests": test_hits[:test_limit]}
