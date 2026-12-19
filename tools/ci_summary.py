"""Produce a public GitHub job summary from numeric measurements and known case names."""
import argparse
import json
from pathlib import Path
from xml.etree import ElementTree

from issue_agent.history import select_cases
from issue_agent.retrieval_eval import cases_by_name, compare_baseline
from issue_agent.scorecard import gate_history

EVIDENCE = Path(__file__).resolve().parents[1] / "evidence"
REGRESSION = (
    ("原始组", "context-retrieval-existing", "controls", "retrieval-comparison"),
    ("公开回归", "public-retrieval", "public-controls", "public-retrieval"),
    ("补检索留出", "context-retrieval-holdout", "context-holdout-controls", "holdout-retrieval"),
    ("跨仓库留出", "context-retrieval-broad", "broad-controls", "broad-retrieval"),
)
LIVE = {
    "public": (("公开回归", "public-paired", "model-selected"),),
    "holdout": (("原始留出", "model-eval", "model-selected"),),
    "context-holdout": (("自然回放", "context-holdout-natural", "model-selected"),
                        ("固定查询", "context-holdout-fixed", "fixed-first")),
}


def read_result(path, check, *args):
    try:
        return check(json.loads(path.read_text(encoding="utf-8")), *args)
    except FileNotFoundError:
        return None, ["报告缺失"]
    except (OSError, KeyError, TypeError, ValueError, AttributeError, IndexError):
        return None, ["报告无效"]


def pytest_result(path):
    try:
        suites = list(ElementTree.parse(path).getroot().iter("testsuite"))
        total, failed, errors, skipped = (
            sum(int(s.attrib[field]) for s in suites) for field in ("tests", "failures", "errors", "skipped"))
    except FileNotFoundError:
        return "pytest 报告缺失", False
    except (OSError, ElementTree.ParseError, KeyError, ValueError):
        return "pytest 报告无效", False
    return (f"pytest 共 {total} 项，失败 {failed}，错误 {errors}，跳过 {skipped}",
            total > 0 and failed == errors == skipped == 0)


def controls(doc, reference):
    actual, expected = cases_by_name(doc), cases_by_name(reference)
    issues = []
    if doc["split"] != reference["split"] or actual.keys() - expected.keys():
        issues.append("清单不一致")
    count = 0
    for name, case in expected.items():
        row = actual.get(name)
        if not row:
            reason = "基线缺失"
        elif row.get("old_sha") != case["base_sha"]:
            reason = "旧版提交不一致"
        elif row.get("old_original_tests", {}).get("status") != "passed":
            reason = "原测未通过"
        elif row.get("old_oracle", {}).get("status") != "failed":
            reason = "旧版未复现"
        elif row.get("fixed_oracle", {}).get("status") != "passed":
            reason = "上游修复未通过"
        elif row.get("eligible") is not True:
            reason = "基线未通过"
        else:
            count += 1
            continue
        issues.append(f"{name} · {reason}")
    if count != doc.get("eligible"):
        issues.append("基线计数不一致")
    return count, issues


def retrieval(doc, reference):
    result = compare_baseline(doc, reference)
    if result["status"] == "incomparable":
        return None, ["检索输入不可比"]
    issues = []
    for lost in result["regressions"]:
        detail = list(lost.get("lost_context", {}))
        if lost["lost_files"]:
            detail.append("文件")
        if lost["lost_functions"]:
            detail.append("函数锚点")
        issues.append(f"检索退化 · {lost['case']} · {lost['mode']} · {', '.join(detail)}")
    if doc.get("baseline", {}).get("status") != "passed" and not issues:
        issues.append("未通过基准对照")
    if doc.get("missing_snapshots") != 0 or doc.get("evaluated") != len(reference["cases"]):
        issues.append("检索样本不完整")
    targets = sum(len(c["targets"]["functions"]) for c in reference["cases"])
    counts = []
    for mode in ("window", "ast", "linked-ast"):
        seen = 0
        for row in doc["cases"]:
            symbols = row["modes"]["hybrid"]["covered_symbols"][mode]
            if any(s not in row["targets"]["functions"] for s in symbols) or len(symbols) != len(
                    {(s["path"], s["function"]) for s in symbols}):
                raise ValueError("invalid covered symbol")
            seen += len(symbols)
        counts.append(f"{seen}/{targets}")
    return " → ".join(counts), issues


def regression(root):
    summary, valid = pytest_result(root / "pytest.xml")
    lines = ["## 历史缺陷回归", "", summary, "",
             "| 用例组 | 基线通过 | 混合检索完整函数数，行窗口 → AST → 关联 AST | 结论 |",
             "| --- | ---: | --- | --- |"]
    details = []
    total = eligible = 0
    for label, frozen, control_name, search_name in REGRESSION:
        reference = json.loads((EVIDENCE / (frozen + ".json")).read_text(encoding="utf-8"))
        size = len(reference["cases"])
        total += size
        count, problems = read_result(root / (control_name + ".json"), controls, reference)
        coverage, losses = read_result(root / (search_name + ".json"), retrieval, reference)
        eligible += count or 0
        passed = f"{count}/{size}" if count is not None else "—"
        status = "待排查" if problems or losses else "通过"
        lines.append(f"| {label} | {passed} | {coverage or '—'} | {status} |")
        for name, issues in ((control_name, problems), (search_name, losses)):
            details.extend(f"- {name}.json · {s}" for s in issues)
    lines += ["", f"已验证 {eligible}/{total} 个历史缺陷的基线。完整函数数衡量源码可见性，不能推算模型修复率。", ""]
    return lines + details, valid and not details


BLOCKERS = {
    "billing_unavailable": "模型计费不可用", "credential_rejected": "模型凭据被拒绝",
    "missing_credentials": "缺少模型凭据", "provider_timeout": "模型预检超时",
}
REASONS = {
    "incomplete_token_usage": "用量不完整", "incomplete_or_invalid_controls": "基线缺失或无效",
    "unexpected_experiment": "实验参数不一致", "invalid_or_unpaired_trials": "配对缺失或无效",
    "summary_mismatch": "汇总与逐轮记录不一致", "below_min_resolved": "未达到修复门槛",
}


def live_result(doc, suite, protocol):
    probe = doc.get("model_preflight", {})
    if probe.get("status") == "failed":
        code = probe.get("http_status")
        http = f" HTTP {code}" if type(code) is int and 100 <= code <= 599 else ""
        reason = BLOCKERS.get(probe.get("reason"), "模型预检失败")
        return False, [f"{reason}{http}。未开始修复评测。"]
    if doc["split"] != suite or doc["search_protocol"] != protocol or probe.get("status") != "passed":
        return False, ["实验参数或模型预检不一致。"]
    public = suite == "public"
    modes = ("ast", "linked-ast") if public else ("window", "focused-ast")
    minimum = 0 if suite == "context-holdout" else 1
    gate = gate_history(doc, cases=[c.name for c in select_cases(suite)], modes=modes,
                        repeats=1 if public else 2, minimum=minimum,
                        prices=(0.30, 1.20) if public else (None, None))
    reason = gate.get("reason")
    if reason and reason != "below_min_resolved":
        return False, [REASONS[reason]]
    if gate != doc.get("gate"):
        return False, ["验收结果与逐轮记录不一致。"]
    result = doc["comparison"]
    lines = ["| 策略 | 独立验收通过 | 原测通过但独立验收失败 | 总 token | token / 通过 | 估算美元 / 通过 |",
             "| --- | ---: | ---: | ---: | ---: | ---: |"]
    for mode in modes:
        m = result["modes"][mode]
        usd = m["usd_per_resolved"]
        price = "$" + f"{usd:.5f}" if usd is not None else "—"
        tokens = f"{m['tokens_per_resolved']:,}" if m["tokens_per_resolved"] is not None else "—"
        missed = m["breakdown"].get("independent_check_failed", 0)
        lines.append(f"| {mode} | {m['resolved']}/{m['trials']} | {missed} | {m['total_tokens']:,} | {tokens} | {price} |")
    lines.extend(["", f"候选组最低通过轮次为 {minimum}。{REASONS.get(reason, '验收通过')}。"])
    if public:
        lines.append("按输入 $0.30、输出 $1.20 每百万 token 估算，计入失败轮次。")
    labels = {"resolved": "通过", "independent_check_failed": "独立验收失败", "clarification": "需要澄清"}
    for row in sorted(result["rows"], key=lambda r: (r["case"], r["repeat"])):
        a, b = (labels.get(row["results"][m], "未通过") for m in modes)
        lines.append(f"- {row['case']} · 第 {row['repeat']} 轮 · {a} → {b}")
    return gate["passed"], lines


def summarize(root, suite):
    if suite == "regression":
        lines, valid = regression(root)
    else:
        lines, valid = ["## 真实模型验收"], True
        for label, name, protocol in LIVE[suite]:
            passed, output = read_result(root / (name + ".json"), live_result, suite, protocol)
            lines.extend(["", f"### {label} · {name}.json", "", *output])
            valid &= bool(passed)
    return "\n".join(lines) + "\n", valid


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", choices=["regression", *LIVE])
    parser.add_argument("--root", type=Path, default=Path(".state"))
    args = parser.parse_args()
    md, valid = summarize(args.root, args.suite)
    print(md, end="")
    return 0 if valid else 1


if __name__ == "__main__":
    raise SystemExit(main())
