import base64

from issue_agent.adapters import GitHub
from issue_agent.core import Blob
from issue_agent.outcomes import read_merge_outcome


def test_merge_overlap_uses_first_parent_and_approved_diff():
    path = "src/sample.py"
    original = b"a = 1\nb = 2\n"
    approved = "a = 4\nb = 5\n"
    landed = b"a = 4\nb = 7\n"
    merge, parent, second, before_tree, after_tree, before_blob, after_blob = [
        str(n) * 40 for n in range(1, 8)
    ]

    def tree(oid):
        return {"truncated": False, "tree": [{"path": path, "type": "blob", "mode": "100644", "sha": oid}]}

    def blob(raw):
        return {"encoding": "base64", "size": len(raw), "content": base64.b64encode(raw).decode()}

    replies = {
        "/pulls/3": {"merged": True, "merge_commit_sha": merge},
        "/git/commits/" + merge: {"parents": [{"sha": parent}, {"sha": second}], "tree": {"sha": after_tree}},
        "/git/commits/" + parent: {"tree": {"sha": before_tree}},
        "/git/trees/" + before_tree + "?recursive=1": tree(before_blob),
        "/git/trees/" + after_tree + "?recursive=1": tree(after_blob),
        "/git/blobs/" + before_blob: blob(original),
        "/git/blobs/" + after_blob: blob(landed),
    }
    github = GitHub("owner/demo")
    github.request = replies.__getitem__
    task = {"publication": {"number": 3}, "candidate": {"changes": {path: approved}}}
    result = read_merge_outcome(github, task, {path: Blob("100644", original)})
    assert result["first_parent"] == parent
    assert result["approved_lines"] == 4
    assert result["landed_approved_lines"] == 3
    assert result["merged_pr_diff_line_ratio"] == 0.75
    replies["/pulls/3"]["merged"] = False
    assert read_merge_outcome(github, task, {})["merged_pr_diff_line_ratio"] is None
