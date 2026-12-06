"""Read-only attribution of approved line edits to the GitHub merge commit."""

from __future__ import annotations

import base64
import binascii
from collections import Counter
from difflib import SequenceMatcher

from .core import AgentError, MAX_FILE_BYTES


def line_edits(path, before, after):
    original, landed = before.splitlines(keepends=True), after.splitlines(keepends=True)
    edits = Counter()
    for tag, i, j, k, l in SequenceMatcher(None, original, landed, autojunk=False).get_opcodes():
        if tag in {"replace", "delete"}:
            edits.update((path, "-", line) for line in original[i:j])
        if tag in {"replace", "insert"}:
            edits.update((path, "+", line) for line in landed[k:l])
    return edits


def read_merge_outcome(github, task, original):
    number = task["publication"]["number"]
    pull = github.request(f"/pulls/{number}")
    if not pull.get("merged"):
        return {"status": "not_merged", "pr": number, "merged_pr_diff_line_ratio": None}
    merge_sha = github.sha({"sha": pull.get("merge_commit_sha")})
    merge_commit = github.request("/git/commits/" + merge_sha)
    parents = merge_commit["parents"]
    if len(parents) != 2 and not (len(parents) == 1 and pull.get("commits") == 1):
        return {"status": "merge_parent_ambiguous", "pr": number, "merge_sha": merge_sha,
                "merged_pr_diff_line_ratio": None}
    first_parent = github.sha(parents[0])
    parent_commit = github.request("/git/commits/" + first_parent)
    changes = task["candidate"]["changes"]

    def selected(tree):
        oid = github.sha(tree)
        result = github.request("/git/trees/" + oid + "?recursive=1")
        if result["truncated"]:
            raise AgentError("the GitHub tree exceeds the merge observer limit")
        return {item["path"]: item for item in result["tree"] if item["path"] in changes}

    before_tree = selected(parent_commit["tree"])
    after_tree = selected(merge_commit["tree"])

    def text(entry):
        if not entry:
            return ""
        if entry["type"] != "blob" or entry["mode"] not in {"100644", "100755"}:
            raise AgentError("merged path is no longer a regular UTF-8 file")
        response = github.request("/git/blobs/" + github.sha(entry))
        if response["encoding"] != "base64" or response["size"] > MAX_FILE_BYTES:
            raise AgentError("merged blob exceeds the text measurement limits")
        try:
            raw = base64.b64decode("".join(response["content"].split()), validate=True)
            if len(raw) != response["size"]:
                raise ValueError("blob size mismatch")
            return raw.decode("utf-8")
        except (ValueError, binascii.Error) as exc:
            raise AgentError("merged blob has invalid UTF-8 or base64") from exc

    approved_lines = landed_lines = 0
    per_path = {}
    for path, candidate in changes.items():
        approved = line_edits(path, original[path].text(), candidate)
        old, new = before_tree.get(path), after_tree.get(path)
        actual = line_edits(path, text(old), text(new)) if old != new else Counter()
        approved_count = approved.total()
        overlap = (approved & actual).total()
        approved_lines += approved_count
        landed_lines += overlap
        per_path[path] = {"approved_lines": approved_count, "landed_approved_lines": overlap}
    return {"status": "merged", "pr": number, "merge_sha": merge_sha, "first_parent": first_parent,
            "approved_lines": approved_lines, "landed_approved_lines": landed_lines, "files": per_path,
            "merged_pr_diff_line_ratio": landed_lines / approved_lines if approved_lines else None}
