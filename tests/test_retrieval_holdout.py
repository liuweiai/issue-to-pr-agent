import stat
import zipfile
from collections import Counter

import pytest

from issue_agent.core import AgentError
from issue_agent.history import upstream_files
from issue_agent.history_cases import CASES, HOLDOUT
from issue_agent.retrieval_holdout import RETRIEVAL_HOLDOUT, SEMVER


def test_retrieval_holdout_repositories_are_unseen_in_previous_splits():
    original_repositories = {case.upstream.repository for case in CASES + HOLDOUT}
    counts = Counter(case.upstream.repository for case in RETRIEVAL_HOLDOUT)
    assert original_repositories.isdisjoint(counts)
    assert set(counts.values()) == {2}
    assert len(counts) == 3
    assert len({case.name for case in RETRIEVAL_HOLDOUT}) == len(RETRIEVAL_HOLDOUT)
    for case in RETRIEVAL_HOLDOUT:
        assert case.upstream.before != case.upstream.fixed
        assert all(path.startswith(case.upstream.source) for path in case.files)
        assert all(path in case.files for path, _ in case.symbols)


def semver_archive(root, *, coerce_alias="../docs/advanced/coerce.py", coerce_mode=stat.S_IFREG):
    path = root / "archives" / (SEMVER.before + ".zip")
    path.parent.mkdir()
    with zipfile.ZipFile(path, "w") as archive:
        archive.comment = SEMVER.before.encode("ascii")
        for name in ("coerce.py", "semverwithvprefix.py"):
            alias = coerce_alias if name == "coerce.py" else f"../docs/advanced/{name}"
            link = zipfile.ZipInfo(f"root/tests/{name}")
            link.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(link, alias)
            target = zipfile.ZipInfo(f"root/docs/advanced/{name}")
            mode = coerce_mode if name == "coerce.py" else stat.S_IFREG
            target.external_attr = (mode | 0o644) << 16
            archive.writestr(target, "# archived example for " + name)


def test_semver_archived_doc_fixtures_are_materialized_as_regular_files(tmp_path):
    semver_archive(tmp_path)
    files, _ = upstream_files(tmp_path, SEMVER, SEMVER.before)
    assert set(files) == {"tests/coerce.py", "tests/semverwithvprefix.py"}
    assert files["tests/coerce.py"].mode == "100644"
    assert files["tests/coerce.py"].raw == b"# archived example for coerce.py"
    from issue_agent.retrieval_eval import cached_snapshot
    assert cached_snapshot(tmp_path, SEMVER)[1] == files


def test_semver_doc_fixture_archive_rejects_redirected_aliases(tmp_path):
    semver_archive(tmp_path, coerce_alias="../docs/advanced/another.py")
    with pytest.raises(AgentError, match="unexpected link"):
        upstream_files(tmp_path, SEMVER, SEMVER.before)


def test_semver_doc_fixture_archive_rejects_link_targets(tmp_path):
    semver_archive(tmp_path, coerce_mode=stat.S_IFLNK)
    with pytest.raises(AgentError, match="ordinary file"):
        upstream_files(tmp_path, SEMVER, SEMVER.before)
