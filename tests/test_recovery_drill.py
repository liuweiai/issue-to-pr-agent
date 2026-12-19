"""Exercise the same local failure drill used for the published recovery evidence."""
import json
from pathlib import Path

import pytest

from test_eval import sandbox


@pytest.mark.docker
def test_concurrent_deliveries_and_process_loss_recover_one_task(tmp_path, sandbox):
    from tools.queue_recovery import run_drill

    report = run_drill(tmp_path)
    assert report["webhook"] == {"requests": 24, "accepted": 24, "deliveries": 8, "tasks": 1, "jobs": 1}
    assert report["crash"]["exit_code"] == 17
    assert report["crash"]["budget_used"] == 1 and report["crash"]["model_results"] == 0
    assert report["recovery"]["early_claims"] == 0
    assert report["recovery"]["same_deadline"] and report["recovery"]["new_lease"]
    assert report["recovery"]["budget_used"] == 2
    assert report["recovery"]["model_dispatches"] == [1, 2]
    assert report["recovery"]["status"] == "pending_approval"
    assert report["recovery"]["publication_attempts"] == 0 and report["recovery"]["jobs"] == 0
    assert str(tmp_path) not in json.dumps(report, ensure_ascii=False)
    published = json.loads(Path("evidence/queue-recovery.json").read_text(encoding="utf-8"))
    for result in (report, published):
        assert result["recovery"].pop("wait_for_expiry_seconds") > 0
    assert report == published
