"""Present versioned public reports only. Never read local traces from this view."""
from __future__ import annotations

import json
import re
from html import escape
from pathlib import Path

from .scorecard import score

PACKAGE = Path(__file__).resolve().parent
REPORTS = PACKAGE / "_evidence" if (PACKAGE / "_evidence").is_dir() else PACKAGE.parent / "evidence"
VIEWS = {"natural": "自然回放", "fixed": "固定查询"}
REASONS = {
    "resolved": "独立断言通过", "independent_check_failed": "原测通过，独立断言失败",
    "clarification": "等待澄清", "ContextActionPolicyViolation": "补检索或澄清请求无效",
    "PatchPolicyViolation": "补丁不符合编辑约束", "ReflectionLimit": "反思次数耗尽",
    "RepeatedFailedCandidate": "重复失败候选",
}


def report(filename):
    return json.loads((REPORTS / filename).read_text(encoding="utf-8"))


def link(url, text):
    if not re.fullmatch(r"https://github\.com/[a-zA-Z0-9_./-]+", url):
        raise ValueError("unexpected upstream link")
    return f'<a href="{escape(url)}" rel="noreferrer">{escape(text)}</a>'


def reproduction_panel():
    replay = report("verification-results.json")["reproduction_replay"]
    old = replay["candidates"]["previous_candidate"]
    new = replay["candidates"]["regenerated_candidate"]
    tests = old["suite"]["tests"]
    rows = (("修复前", old["observed_on_base"], "已复现", "muted"),
            ("第一版补丁", old["observed_on_candidate"], "拦截", "error"),
            ("再次修复", new["observed_on_candidate"], "待审批", "matched"))
    body = ('<section class="panel case-study" id="behavior"><div class="panel-heading">'
            f'<h2>为什么 {tests} 项原测全过，补丁仍被拦截？</h2>'
            + link(replay["upstream"], "humanize · 上游记录 ↗") + '</div>'
            '<p class="muted">输入 <code>999.9 V</code>，单位进位后要保留三位有效数字，'
            f'期望 <code>{escape(old["expected"])}</code>。两版补丁的原有测试都通过了。</p>')
    body += '<div class="observations">'
    for label, value, status, tone in rows:
        body += (f'<div><span>{label}</span><strong>{escape(value)}</strong>'
                 f'<small class="{tone}">{status}</small></div>')
    return body + '</div></section>'


def pair_panel(run, prices):
    modes = ("window", "focused-ast")
    result = score(run, *modes, prices)
    body = '<div class="comparison">'
    for mode, title in zip(modes, ("行窗口", "补检索时展开 AST")):
        m = result["modes"][mode]
        unit = m["tokens_per_resolved"]
        tokens = f"{unit:,}" if unit is not None else "无通过轮次"
        usd = f'USD {m["usd_per_resolved"]:.4f}' if m["usd_per_resolved"] is not None else "—"
        body += (f'<article><h3>{title}</h3><div class="metric"><strong>{m["resolved"]} / {m["trials"]}</strong>'
                 '<span>轮独立断言通过</span></div>'
                 f'<dl><dt>消耗 token</dt><dd>{m["total_tokens"]:,}</dd>'
                 f'<dt>每通过一轮的 token</dt><dd>{tokens}</dd>'
                 f'<dt>每通过一轮的估算费用</dt><dd>{usd}</dd></dl></article>')
    o = result["outcomes"]
    body += (f'</div><p class="pair-breakdown">仅行窗口通过 {o["baseline_only"]} 轮 · '
             f'仅 AST 通过 {o["candidate_only"]} 轮 · 都通过 {o["both"]} 轮 · 都未通过 {o["neither"]} 轮</p>'
             f'<p class="muted">计入所有失败轮次。每百万 token 按输入 {prices[0]:.2f}、输出 {prices[1]:.2f} '
             '美元统一估算，实际账单受缓存和时段影响。</p>')
    for case in run["cases"]:
        name = case["case"]
        rows = [r for r in result["rows"] if r["case"] == name]
        body += (f'<details class="trial"><summary>{escape(name)} · {len(rows)} 对</summary>'
                 + link(case["reference"], "/".join(case["reference"].split("/")[3:5]) + " ↗")
                 + '<table><thead><tr><th>轮次</th><th>行窗口</th><th>AST</th></tr></thead><tbody>')
        for row in rows:
            body += f'<tr><td>{row["repeat"]}</td>'
            for mode in modes:
                reason = row["results"][mode]
                tone = "matched" if reason == "resolved" else "mismatch"
                trial = next(t for t in case["trials"] if t["mode"] == mode and t["repeat"] == row["repeat"])
                body += (f'<td><span class="{tone}">{escape(REASONS.get(reason, reason))}</span><br>'
                         f'<small>{trial["model_calls"]} 次调用 · '
                         f'{trial["input_tokens"]+trial["output_tokens"]:,} token</small></td>')
            body += '</tr>'
        body += '</tbody></table></details>'
    return body


def controls_panel():
    controls = report("public-controls.json")
    body = ('<section class="panel" id="controls"><div class="panel-heading"><h2>新增公开用例 · 基线校验</h2>'
            f'<span class="mode">{controls["eligible"]} / {len(controls["cases"])} 题有效</span></div>'
            '<p class="muted">只验证题目能复现。修复来自上游仓库，未计为 Agent 修复成绩。</p>')
    for case in controls["cases"]:
        suite = case["old_original_tests"]["pytest"]
        executed = suite["tests"] - suite["skipped"]
        validated = (case["eligible"] and case["old_oracle"]["status"] == "failed"
                     and case["fixed_oracle"]["status"] == "passed")
        state = "旧版失败 → 上游修复后通过" if validated else "未验证"
        body += ('<div class="control-row">' + link(case["reference"], case["case"] + " ↗") +
                 f'<small>{executed:,} 项原测执行 · {suite["skipped"]} 项跳过</small><span>{state}</span></div>')
    return body + '</section>'


def retrieval_panel():
    body = ('<section class="panel" id="coverage"><div class="panel-heading"><h2>完整函数覆盖</h2>'
            '<span class="mode">离线检索 · Top 3</span></div>'
            '<p class="muted">每题只取前三个源码文件。在相同命中行上，比较行窗口、展开完整函数的 AST、'
            '以及继续查找构造函数和本文件内调用的关联 AST。每个文件上限 14,000 字节。</p>')
    experiments = (("context-retrieval-existing.json", "原 10 题 · 哈希混合检索"),
                   ("public-retrieval.json", "新增 5 题 · 哈希混合检索"),
                   ("public-retrieval-minilm.json", "新增 5 题 · MiniLM 混合检索"),
                   ("context-retrieval-holdout.json", "补检索留出 4 题 · 哈希混合检索"),
                   ("context-retrieval-holdout-minilm.json", "补检索留出 4 题 · MiniLM 混合检索"),
                   ("context-retrieval-broad.json", "跨仓库留出 6 题 · 哈希混合检索"),
                   ("context-retrieval-broad-minilm.json", "跨仓库留出 6 题 · MiniLM 混合检索"))
    for filename, title in experiments:
        run = report(filename)
        summary = run["summary"]["all"]["hybrid"]
        targets = summary["target_functions"]
        body += (f'<details class="trial"{" open" if filename == "public-retrieval.json" else ""}>'
                 f'<summary>{title} · 关联 AST 覆盖 {summary["complete_functions"]["linked-ast"]} / {targets}</summary>'
                 '<table><thead><tr><th>策略</th><th>完整函数数</th><th>源码字节数</th></tr></thead><tbody>')
        for strategy, label in (("window", "行窗口"), ("ast", "AST"), ("linked-ast", "关联 AST")):
            body += (f'<tr><th scope="row">{label}</th><td>{summary["complete_functions"][strategy]} / {targets}</td>'
                     f'<td>{summary["context_bytes"][strategy]:,}</td></tr>')
        body += "</tbody></table>"
        for case in run["cases"]:
            symbols = case["modes"]["hybrid"]["covered_symbols"]
            for item in case["targets"]["functions"]:
                if item in symbols["ast"] and item in symbols["linked-ast"]:
                    continue
                if item in symbols["linked-ast"]:
                    tag = "新增覆盖"
                else:
                    tag = "丢失覆盖" if item in symbols["ast"] else "未覆盖"
                tone = "matched" if tag == "新增覆盖" else "mismatch"
                body += (f'<p class="task-note"><span class="{tone}">{tag}</span> · '
                         + link(case["reference"], case["case"])
                         + f' · <code>{escape(item["function"])}</code></p>')
        body += "</details>"
    return body + ('<p class="task-note">留出组沿用以往实验的 10 题。关联 AST 在这两组没有多覆盖目标函数，'
                   '但两种混合检索取回的源码字节数均减少约 7%。这里只统计可见代码，修复效果要看独立断言。</p></section>')


def recovery_panel():
    data = report("queue-recovery.json")
    hook, crash, result = data["webhook"], data["crash"], data["recovery"]
    attempts = " → ".join(str(int(i)) for i in result["model_dispatches"])
    deadline = "沿用原截止时间" if result["same_deadline"] else "截止时间已变化"
    status = "等待人工审批" if result["status"] == "pending_approval" else escape(result["status"])
    return (
        '<section class="panel" id="recovery"><div class="panel-heading">'
        '<h2>进程中断后，任务会重复执行吗？</h2><span class="mode">本机故障演练</span></div>'
        '<p class="muted">模拟 GitHub 与模型响应。使用真实 HTTP 请求、SQLite 租约、MCP 检索和 Docker 测试。</p>'
        '<table><thead><tr><th>阶段</th><th>发生了什么</th><th>记录</th></tr></thead><tbody>'
        f'<tr><th scope="row">并发提交</th><td>{hook["requests"]:d} 次签名请求，{hook["deliveries"]:d} 个投递 ID</td>'
        f'<td>{hook["tasks"]:d} 个任务，{hook["jobs"]:d} 条作业</td></tr>'
        f'<tr><th scope="row">进程退出</th><td>首次调用已经记账，结果尚未返回</td>'
        f'<td>已用 {crash["budget_used"]:d} 次，结果 {crash["model_results"]:d} 条</td></tr>'
        f'<tr><th scope="row">重新领取</th><td>等待租约过期 {result["wait_for_expiry_seconds"]:.3f} 秒，{deadline}</td>'
        f'<td>模型调用序号 {attempts}</td></tr>'
        f'<tr><th scope="row">恢复验证</th><td>pytest · {escape(result["pytest_status"])}，{status}</td>'
        f'<td>发布调用 {result["publication_attempts"]:d} 次</td></tr></tbody></table>'
        '<p class="task-note">演练验证本地去重与预算恢复。进程中断前的远端请求是否已计费，仍需由服务商确认。</p>'
        '</section>'
    )


def evidence(view):
    data = report("context-holdout-replay.json")
    scenario = report("context-paired-cost.json")["runs"][view]["prices_usd_per_million"]
    explanation = ("由模型决定是否补检索，观察实际工作流程。" if view == "natural" else
                   "给两组相同的首次补检索词，单独观察代码片段截取的影响。")
    body = ('<div class="page-intro"><h1>评测与案例</h1>'
            '<p class="muted">来自仓库已归档的公开实验。这里不读取本地维护任务。</p>'
            '<nav class="section-links" aria-label="实验目录"><a href="#behavior">错误补丁</a>'
            '<a href="#paired">逐轮对照</a><a href="#coverage">函数覆盖</a>'
            '<a href="#controls">基线校验</a><a href="#recovery">故障演练</a></nav></div>'
            '<div class="stack evidence">' + reproduction_panel() +
            '<section class="panel" id="paired"><div class="panel-heading"><h2>真实模型 · 逐轮对照</h2>'
            f'<span class="mode">{escape(data["model"])} · {escape(data["evaluated_on"])}</span></div>'
            '<nav class="queue-filters" aria-label="检索实验">')
    for name, label in VIEWS.items():
        current = ' aria-current="page"' if name == view else ""
        body += f'<a class="queue-filter" href="/evidence?view={name}"{current}>{label}</a>'
    sample = data["sample"]
    body += (f'</nav><p class="muted">{explanation}本地 {sample["cases"]} 题，每题每种策略 '
             f'{sample["repeats_per_strategy"]} 轮。样本有限，不能据此推断总体修复率。</p>')
    body += pair_panel(data["runs"][view], (scenario["input"], scenario["output"]))
    return body + '</section>' + retrieval_panel() + controls_panel() + recovery_panel() + '</div>'
