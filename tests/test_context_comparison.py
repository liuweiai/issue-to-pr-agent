import json
from copy import deepcopy
from pathlib import Path

import pytest

from issue_agent.context_comparison import compare


@pytest.fixture
def reports():
    baseline = json.loads((Path(__file__).parents[1] / "evidence/context-holdout-replay.json").read_text(encoding="utf-8"))
    cloud = {
        protocol: {
            **deepcopy(local),
            "model": baseline["model"],
            "split": baseline["split"],
            "action_budget": baseline["budget"]["total_attempts_per_trial"],
            "k": baseline["sample"]["repeats_per_strategy"],
        }
        for protocol, local in baseline["runs"].items()
    }
    return baseline, cloud


def test_comparison_records_zero_repairs_with_undefined_cost(reports):
    result = compare(*reports)
    assert "| Fixed query | window | 0/8 | 0/8 |" in result
    assert "—" in result
    assert "attrs-generator-field-transformer" in result


def test_comparison_rejects_missing_model_usage(reports):
    baseline, cloud = reports
    trial = cloud["natural"]["cases"][0]["trials"][0]
    trial.update(input_tokens=0, output_tokens=0)
    with pytest.raises(ValueError, match="no recorded DeepSeek input"):
        compare(baseline, cloud)


def test_comparison_requires_real_fixed_followup(reports):
    baseline, cloud = reports
    cloud["fixed"]["cases"][0]["trials"][0]["focused_context"] = None
    with pytest.raises(ValueError, match="fixed follow-up did not complete"):
        compare(baseline, cloud)
