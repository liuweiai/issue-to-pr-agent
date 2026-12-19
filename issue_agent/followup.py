"""Read-only, bounded evidence collection for a pinned draft PR."""
from __future__ import annotations

import re

from .core import PolicyError, digest

ERROR_KIND = re.compile(r"\b(?:Assertion|Type|Value|Index|Key|Attribute|Syntax|Name|Import)Error\b")
SUMMARY_LINE = re.compile(r"^\s*(?:\./)?([A-Za-z0-9_./-]{1,240}):([1-9][0-9]{0,6}):(.{0,500})$", re.M)


def failure_evidence(check, annotations, paths):
    """Only emit known filenames, integer line numbers and a fixed exception vocabulary."""
    output = check.get("output") or {}
    for field in ("summary", "text"):
        for match in SUMMARY_LINE.finditer((output.get(field) or "")[:8000]):
            if match[1] in paths and (kind := ERROR_KIND.search(match[3])):
                yield match[1], int(match[2]), kind[0]
    for ann in annotations:
        if ann.get("path") in paths and ann.get("annotation_level") == "failure":
            kind = ERROR_KIND.search((ann.get("message") or "")[:2000])
            line = ann.get("start_line")
            if kind and type(line) is int and 0 < line <= 9_999_999:
                yield ann["path"], line, kind[0]


def current_reviews(entries, sha):
    """Reviews arrive in chronological order. A later decision can withdraw an earlier request."""
    decided = set()
    active = []
    for item in reversed(entries):
        if (item.get("commit_id") != sha or item.get("author_association") not in
                {"OWNER", "MEMBER", "COLLABORATOR"}):
            continue
        author = (item.get("user") or {}).get("id")
        state = item.get("state")
        if author and author in decided:
            continue
        if author and state in {"APPROVED", "CHANGES_REQUESTED"}:
            decided.add(author)
        if state not in {"APPROVED", "DISMISSED", "PENDING"}:
            active.append(item)
    return reversed(active)


def verify_draft(profile, pull, number, task_id, approval, base):
    branch = "issue-agent/" + task_id
    if not (type(number) is int and number > 0 and type(pull["number"]) is int and pull["number"] == number
            and pull["state"] == "open" and pull["draft"] is True
            and pull["base"]["ref"] == profile.base and pull["base"]["sha"] == base
            and pull["head"]["ref"] == branch
            and all((pull[key].get("repo") or {}).get("full_name", "").casefold() == profile.github.casefold()
                    for key in ("head", "base"))
            and f"<!-- issue-agent: {approval} -->" in (pull.get("body") or "")):
        raise PolicyError("草稿 PR 的归属、审批标记、状态或基线已变化，请人工复核。")
    return branch


def revision_target(task):
    if "revision" in task:
        rev = task["revision"]
        return rev["parent"], rev["digest"]
    return task["id"], task["review_digest"]


def inspect_pr(github, profile, task):
    number = task["publication"]["number"]
    sha = task["publication"]["head_sha"]
    pull = github.request(f"/pulls/{number}")
    if pull["state"] == "closed":
        return {"state": "merged" if pull.get("merged") else "closed", "head": sha, "actionable": False}
    verify_draft(profile, pull, number, *revision_target(task), task["base_sha"])
    if github.sha(pull["head"]) != sha:
        raise PolicyError("草稿 PR 已有新提交，请检查最新版本。")
    paths = task["candidate"]["changes"]
    runs = github.request(f"/commits/{sha}/check-runs?per_page=100")
    checks = runs["check_runs"]
    incomplete = runs["total_count"] != len(checks)
    failed, pending, findings, reviews = [], [], set(), []
    for check in checks:
        if check["head_sha"] != sha:
            raise PolicyError("CI evidence is for a different commit")
        if check["status"] != "completed":
            pending.append(check["id"])
        elif check["conclusion"] not in ("success", "skipped", "neutral"):
            failed.append(check["id"])
            if check["conclusion"] != "failure" or len(failed) > 3:
                continue
            annotations = github.request(f"/check-runs/{int(check['id'])}/annotations?per_page=20")
            incomplete |= len(annotations) >= 20
            findings.update(failure_evidence(check, annotations, paths))
    for source in ("reviews", "comments"):
        entries = github.request(f"/pulls/{number}/{source}?per_page=100")
        incomplete |= len(entries) >= 100
        for item in current_reviews(entries, sha):
            text = (item.get("body") or "").strip()
            if not text or (item.get("state") != "CHANGES_REQUESTED" and not text.startswith("/agent fix ")):
                continue
            if re.search(r"(?i)(?:token|secret|password|authorization|api[_-]?key|gh[pousr]_|github_pat_|sk-)", text):
                continue
            entry = {"id": int(item["id"]), "source": source, "request": text[:600]}
            if item.get("path") in paths and type(item.get("line")) is int:
                entry.update(path=item["path"], line=item["line"])
            reviews.append(entry)
    incomplete |= len(failed) > 3 or len(findings) > 6 or len(reviews) > 3
    annotations = [{"path": p, "line": n, "error": k} for p, n, k in sorted(findings)[:6]]
    state = ("incomplete" if incomplete else "failed" if failed else "pending" if pending
             else "passed" if any(c["conclusion"] == "success" for c in checks) else "unknown")
    report = {"state": state, "head": sha, "checks": len(checks), "failed": sorted(failed), "pending": sorted(pending),
              "annotations": annotations, "reviews": reviews[-3:],
              "actionable": bool((findings or reviews) and not incomplete and not pending and not task.get("revision"))}
    report["digest"] = digest(report)
    return report
