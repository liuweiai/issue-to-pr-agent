from __future__ import annotations

import html
import json
import re
import secrets
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode

from .control import trace_timing
from .core import AgentError
from .workflow import ACTIVE, MAX_ATTEMPTS, reviewer

LABELS = {
    "intake": "等待获取 Issue", "submitted": "已提交", "located": "已定位文件", "patched": "补丁待测", "pending_approval": "等待人工审批",
    "approved": "已批准", "publishing": "待确认发布", "pr_created": "已发布", "rejected": "已拒绝",
    "reviewed": "本地审批完成", "needs_human": "需要人工接管",
}
TASK_FILTERS = {
    "all": ("全部", frozenset(LABELS)),
    "pending_approval": ("待审批", {"pending_approval"}),
    "needs_human": ("需人工接管", {"needs_human"}),
    "completed": ("已完成", {"reviewed", "pr_created"}),
}
DIFF_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
TRACE_STEPS = {
    "issue": "接收 Issue", "issue_resolved": "确认 Issue 与基线", "queue": "等待执行",
    "snapshot": "读取仓库快照", "locate": "定位代码", "model": "模型响应",
    "tool.dispatch": "调用工具", "tool.result": "工具结果", "tool.retry": "重试工具",
    "tool.backoff": "等待重试", "loop_detected": "检测到重复候选",
    "reflection": "修正方案", "circuit_breaker": "触发熔断", "interrupted": "执行中断",
    "issue_check.baseline": "验证基线行为", "issue_check.candidate": "验证候选行为",
    "test": "测试报告", "review": "人工审批", "publish_started": "开始发布",
    "publish": "生成 PR 收据", "merge_observed": "读取合并状态",
}
STYLE = """
:root {
  color-scheme:dark; --canvas:#101419; --surface:#171d24; --sunken:#0d1218; --line:#343f4a;
  --text:#edf2f6; --muted:#abb9c6; --accent:#a0e9d7; --warn:#f3d190; --danger:#ffb9bb;
  --mono:"IBM Plex Mono",Consolas,monospace;
}
* { box-sizing:border-box }
body { margin:0; background:var(--canvas); color:var(--text); font:15px/1.6 Geist,system-ui,"Microsoft YaHei",sans-serif }
::selection { background:#305d57; color:#fff }
a { color:var(--accent); text-underline-offset:4px }
a:focus-visible,button:focus-visible,summary:focus-visible,textarea:focus-visible,input:focus-visible,[tabindex]:focus-visible {
  outline:2px solid var(--accent); outline-offset:4px;
}
.wrap { width:min(1200px,100% - clamp(32px,7vw,96px)); margin-inline:auto }
.masthead { border-bottom:1px solid var(--line); background:var(--surface) }
.masthead .wrap { display:flex; align-items:center; min-height:62px }
.brand { display:inline-flex; align-items:center; gap:12px; color:var(--text); text-decoration:none; font-weight:720 }
.brand-mark { width:29px; height:29px; display:grid; place-items:center; color:var(--accent); background:#20372f; border-radius:7px }
.brand-mark svg { width:17px; height:17px }
.brand-area { color:var(--muted); font-size:.83rem; padding-left:12px; border-left:1px solid var(--line); font-weight:500 }
main { padding:32px 0 64px }
h1 { margin:0; font-size:clamp(1.65rem,3.1vw,2.5rem); line-height:1.16; letter-spacing:-.026em; overflow-wrap:anywhere }
h2 { margin:0; font-size:1rem; letter-spacing:-.012em }
p { margin:0 }
pre,code { font-family:var(--mono) }
pre { white-space:pre-wrap; overflow-wrap:anywhere; font-size:.81rem; line-height:1.65; margin:0; tab-size:4 }
small,.muted { color:var(--muted) }
.error { color:var(--danger) }
.page-intro { margin-bottom:24px }
.page-intro p { margin-top:8px }
.crumb { display:inline-block; margin-bottom:16px; min-height:24px; font-size:.86rem }
.title-line,.panel-heading,.meta,.buttons,.test-summary,.section-links { display:flex; align-items:center; flex-wrap:wrap; gap:10px 14px }
.title-line { justify-content:space-between }
.meta { margin-top:13px; color:var(--muted); font-size:.84rem }
.meta code,.table-meta { color:var(--text) }
.section-links { margin:20px 0 24px; border-block:1px solid var(--line); gap:4px 22px }
.section-links a { display:inline-block; padding:10px 0; color:var(--muted); text-decoration:none; font-size:.85rem }
.section-links a:hover,.crumb:hover { color:var(--accent); text-decoration:underline }
.status { display:inline-flex; align-items:center; gap:7px; border:1px solid var(--line);
  border-radius:20px; background:#222c35; color:#d1e2ef; width:max-content; padding:2px 10px; font-size:.78rem; font-weight:680 }
.status:before { content:""; width:6px; height:6px; border-radius:50%; background:currentColor }
.status-pending,.status-attention { background:#382c1b; border-color:#695435; color:var(--warn) }
.status-good { background:#1d372d; border-color:#3b6454; color:var(--accent) }
.status-bad { background:#3b282d; border-color:#6f464d; color:var(--danger) }
.panel { min-width:0; background:var(--surface); border:1px solid var(--line); border-radius:12px;
  padding:18px 20px; scroll-margin-top:16px }
.panel-heading { justify-content:space-between; margin-bottom:13px }
.stack { min-width:0; display:grid; align-content:start; gap:14px }
.review-grid { display:grid; grid-template-columns:minmax(0,1fr) minmax(250px,290px); gap:18px; align-items:start }
.decision { border-color:#54766c }
.decision p { margin:8px 0 14px }
.decision-proof { display:flex; align-items:baseline; gap:8px; flex-wrap:wrap; font-size:.78rem; color:var(--muted) }
.decision-proof code { color:var(--text) }
.decision label { display:block; font-size:.87rem; font-weight:600 }
textarea { display:block; width:100%; min-height:74px; margin-top:6px; padding:8px 10px; resize:vertical;
  background:var(--sunken); border:1px solid #54616c; border-radius:7px; font:inherit; color:inherit }
.buttons { gap:8px; margin-top:12px }
button,.button { min-height:42px; display:inline-flex; align-items:center; justify-content:center;
  padding:7px 13px; border:1px solid transparent; background:var(--accent); color:#102e27; border-radius:7px;
  font:inherit; font-weight:680; text-decoration:none; cursor:pointer }
button:hover,.button:hover { background:#c4f5e8 }
button[value=reject] { background:transparent; border-color:#70545a; color:var(--danger) }
button[value=reject]:hover { background:#38282d }
.task-table { padding:0; overflow:hidden }
.queue-controls { padding:16px 20px; display:flex; align-items:center; flex-wrap:wrap; gap:12px 20px; justify-content:space-between }
.queue-filters,.queue-search { display:flex; align-items:center; flex-wrap:wrap; gap:6px }
.queue-filter { display:inline-flex; align-items:center; justify-content:center; gap:7px; min-height:38px;
  padding:4px 9px; border:1px solid transparent; border-radius:7px; color:var(--muted); text-decoration:none; font-size:.86rem }
.queue-filter:hover { background:#202b35; color:var(--text) }
.queue-filter[aria-current] { background:#21352f; border-color:#3b6454; color:var(--accent); font-weight:680 }
.queue-filter span { min-width:19px; padding:0 4px; color:inherit; background:#2a3a40;
  border-radius:5px; text-align:center; font: .76rem/1.6 var(--mono) }
.queue-search input[type=search] { width:clamp(150px,20vw,232px); min-height:38px; border:1px solid #54616c;
  border-radius:7px; padding:6px 10px; background:var(--sunken); color:var(--text); font:inherit; font-size:.86rem }
.queue-search input::placeholder { color:var(--muted); opacity:1 }
.queue-search button { min-height:38px; padding:5px 12px; border-color:var(--line);
  background:#242f38; color:var(--text); font-size:.86rem }
.queue-search button:hover { background:#30434b }
.queue-meta { padding:10px 20px; border-top:1px solid var(--line); color:var(--muted); font-size:.8rem }
.queue-meta a { margin-left:12px }
.task-grid { display:grid; grid-template-columns:minmax(0,1fr) minmax(125px,155px) minmax(140px,175px);
  align-items:center; gap:12px 20px; padding:12px 20px }
.table-head { background:#1c252e; color:var(--muted); font-size:.78rem }
.task { min-height:61px; border-top:1px solid var(--line); color:var(--text); text-decoration:none }
.task:hover { background:#202b35 }
.task:hover strong { color:var(--accent); text-decoration:underline; text-underline-offset:4px }
.task:focus-visible { outline-offset:-3px }
.task strong { overflow-wrap:anywhere; font-size:.94rem }
.task-id { display:block; margin-top:3px; color:var(--muted); font-size:.75rem }
.table-meta { font-size:.79rem; color:var(--muted); font-variant-numeric:tabular-nums }
.empty { padding:17px 20px; color:var(--muted); border-top:1px solid var(--line) }
.file-index { display:flex; flex-direction:column; gap:2px; background:var(--sunken);
  border:1px solid var(--line); border-radius:8px; padding:4px; margin-bottom:14px }
.file-link,.file-heading-inner { display:flex; align-items:baseline; gap:8px 16px; justify-content:space-between }
.file-link { padding:7px 9px; text-decoration:none; border-radius:4px; font-size:.82rem }
.file-link:hover { background:#202b35; text-decoration:underline }
.file-path { min-width:0; overflow-wrap:anywhere }
.file-stats { white-space:nowrap; font: .77rem/1.4 var(--mono); color:var(--muted) }
.diff-file { border:1px solid var(--line); border-radius:8px; margin-top:9px; scroll-margin-top:12px }
.diff-file:has(> .diff:target) { border-color:#7ca89d }
.file-heading { background:#202832; border-radius:7px; padding:9px 12px; font-size:.84rem }
.file-heading-inner { display:inline-flex; width:calc(100% - 18px); vertical-align:top }
.diff-file[open]>.file-heading { border-bottom:1px solid var(--line); border-radius:7px 7px 0 0; margin:0 }
.diff { white-space:normal; background:var(--sunken); border-radius:0 0 7px 7px; padding:5px 0; scroll-margin-top:52px;
  max-height:440px; overflow:auto; scrollbar-color:#526474 var(--sunken) }
.diff:focus-visible { outline-offset:-2px }
.diff-line { display:grid; grid-template-columns:4.8ch 4.8ch minmax(0,1fr); min-height:1.65em }
.line-number { color:#adbac8; text-align:right; padding-right:.7ch; background:rgba(0,0,0,.13); user-select:none }
.line-content { padding:0 9px; white-space:pre-wrap; overflow-wrap:anywhere }
.add { background:#19372f; color:#b5f4d6 }
.del { background:#3b282e; color:#ffced1 }
.hunk { background:#202e40; color:#bfd9ff }
.diff-meta { color:var(--muted) }
.prose,.expected,.verdict { overflow-wrap:anywhere }
.prose { white-space:pre-wrap; max-width:75ch }
.test-summary { margin-top:8px; color:var(--muted); font-size:.87rem }
.test-summary strong { color:var(--text); font-variant-numeric:tabular-nums }
table { width:100%; border-collapse:collapse; table-layout:fixed; margin-top:10px }
th,td { text-align:left; padding:8px 9px; border-bottom:1px solid var(--line); overflow-wrap:anywhere }
thead { color:var(--muted); font-size:.78rem }
thead th:first-child { width:24% }
thead th:last-child { width:29% }
tbody tr:last-child>* { border-bottom:0 }
.expected { margin-top:8px }
.verdict { font-size:.84rem }
.matched { color:var(--accent) }
.mismatch { color:var(--warn) }
summary { cursor:pointer; font-weight:650; padding-block:5px }
summary:hover { color:var(--accent) }
details[open]>summary { margin-bottom:8px }
.trace { margin-top:20px }
.trace-times { display:flex; flex-wrap:wrap; gap:8px 18px; margin:0 0 12px; color:var(--muted); font-size:.81rem }
.trace-list { padding:0; margin:0; list-style:none; border-top:1px solid var(--line) }
.trace-list li+li { border-top:1px solid var(--line) }
.trace-list summary { padding:10px 2px; overflow-wrap:anywhere }
.trace-summary { display:inline-flex; justify-content:space-between; align-items:baseline; gap:3px 14px;
  width:calc(100% - 24px); flex-wrap:wrap; vertical-align:top }
.trace-title,.trace-meta { display:inline-flex; align-items:baseline; gap:2px 10px; flex-wrap:wrap; min-width:0 }
.trace-meta,.trace-tool { font-size:.78rem; color:var(--muted); font-weight:400 }
.trace-list pre { background:var(--sunken); padding:10px 12px; border-radius:6px; margin-bottom:8px }
.trace-step { display:block; margin-bottom:4px; color:var(--muted) }
.message { margin-top:12px }
@media(max-width:820px) {
  .review-grid { grid-template-columns:minmax(0,1fr) }
}
@media(max-width:600px) {
  main { padding-top:22px }
  .panel { padding:14px }
  .queue-controls { padding:12px 14px }
  .queue-search { flex-wrap:nowrap; width:100% }
  .queue-search input[type=search] { width:auto; min-width:0; flex:1 }
  .queue-meta { padding-inline:14px }
  .task-grid { grid-template-columns:minmax(0,1fr) auto; gap:4px 8px; padding:12px 14px }
  .task-table { padding:0 }
  .task .table-meta { grid-column:1/-1 }
  .table-head span:last-child { display:none }
  .section-links { gap:5px 17px }
  .diff { max-height:360px }
  .diff-line { grid-template-columns:3.8ch 3.8ch minmax(0,1fr) }
  .line-content { padding-inline:6px }
  th,td { padding:7px 4px }
}
"""


def page(title, body):
    return (
        f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" '
        f'content="width=device-width, initial-scale=1"><title>{html.escape(title)} · Issue-to-PR</title>'
        f'<style>{STYLE}</style></head><body><header class="masthead"><nav class="wrap" aria-label="主导航">'
        '<a class="brand" href="/"><span class="brand-mark" aria-hidden="true">'
        '<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.6">'
        '<circle cx="5" cy="4" r="2"/><circle cx="5" cy="16" r="2"/><circle cx="15" cy="5" r="2"/>'
        '<path d="M5 6v8m10-7c0 4-5 4-10 5"/></svg></span>'
        'Issue-to-PR<span class="brand-area">审批台</span></a></nav></header>'
        f'<main class="wrap">{body}</main></body></html>'
    )


def status_view(status):
    tone = {
        "pending_approval": "pending", "needs_human": "attention", "rejected": "bad",
        "approved": "good", "reviewed": "good", "pr_created": "good",
    }.get(status, "active")
    return f'<span class="status status-{tone}">{LABELS[status]}</span>'


def task_list_view(tasks, *, query="", status="all"):
    esc = html.escape
    status = status if status in TASK_FILTERS else "all"
    statuses = TASK_FILTERS[status][1]
    keyword = query.casefold()
    visible = []
    for task in tasks:
        issue = task["issue"]
        issue_ref = f'#{issue["number"]}' if issue.get("number") else ""
        searchable = (issue["title"], issue_ref, task["id"])
        if task["status"] in statuses and any(keyword in value.casefold() for value in searchable):
            visible.append(task)

    filters = []
    for key, (label, states) in TASK_FILTERS.items():
        params = {"status": key} if key != "all" else {}
        if query:
            params["q"] = query
        url = "/?" + urlencode(params) if params else "/"
        count = sum(task["status"] in states for task in tasks)
        current = ' aria-current="true"' if key == status else ""
        filters.append(f'<a class="queue-filter" href="{esc(url)}"{current}>{label} <span>{count}</span></a>')
    controls = (
        '<div class="queue-controls"><nav class="queue-filters" aria-label="按任务状态筛选">'
        + "".join(filters) + '</nav><form class="queue-search" action="/" method="get" role="search">'
        + (field("status", status) if status != "all" else "")
        + f'<input type="search" name="q" maxlength="120" aria-label="搜索 Issue 或任务编号" value="{esc(query)}" '
        'placeholder="搜索 Issue 或任务编号"><button type="submit">搜索</button></form></div>'
    )
    reset = '<a href="/">清除筛选</a>' if query or status != "all" else ""
    result = f'<p class="queue-meta">显示 {len(visible)} / {len(tasks)} 项{reset}</p>'
    if visible:
        rows = ['<div class="task-grid table-head"><span>Issue</span><span>状态</span><span>提交时间</span></div>']
        for task in visible:
            issue = task["issue"]
            title = esc(issue["title"])
            reference = f'Issue #{issue["number"]}' if issue.get("number") else f'任务 {task["id"][:8]}'
            created = esc(task["created"])
            time = created.partition(".")[0].removesuffix("+00:00").replace("T", " ")
            rows.append(
                f'<a class="task task-grid" href="/tasks/{esc(task["id"])}"><span><strong>{title}</strong>'
                f'<code class="task-id">{esc(reference)}</code></span>'
                f'{status_view(task["status"])}<time class="table-meta" datetime="{created}">{time} UTC</time></a>'
            )
        items = "".join(rows)
    elif tasks:
        items = '<p class="empty">没有匹配的任务。</p>'
    else:
        items = '<p class="empty">暂无任务。提交 Issue 后，验证和审批进度会在这里显示。</p>'
    return page(
        "维护任务",
        '<div class="page-intro"><h1>维护任务</h1><p class="muted">查看最近更新的 Issue、验证结果与审批状态。</p></div>'
        f'<section class="panel task-table" aria-label="最近任务">{controls}{result}{items}</section>',
    )


def field(name, value):
    return f'<input type="hidden" name="{name}" value="{html.escape(value)}">'


def issue_check_view(task):
    heading = '<section class="panel" id="verification"><h2>Issue 专项验证</h2>'
    if "reproduction" not in task:
        return heading + '<p class="muted expected">待人工验证 · 未提供复现样例</p></section>'
    spec = task["reproduction"]["spec"]
    evidence = task.get("issue_check", {})
    esc = html.escape
    labels = {"mismatch": "与预期不同", "matched": "符合预期", "unverified": "无法观测"}
    rows = []
    for key, label in (("baseline", "基线"), ("candidate", "候选")):
        result = evidence.get(key, {})
        if key == "candidate" and evidence.get("attempt"):
            label += f'（第 {evidence["attempt"]} 次）'
        actual = esc(json.dumps(result["actual"], ensure_ascii=False)) if "actual" in result else "—"
        verdict = result.get("verdict")
        tone = verdict if verdict in labels else ""
        rows.append(f'<tr><th scope="row">{label}</th><td><code>{actual}</code></td>'
                    f'<td class="verdict {tone}">{labels.get(verdict, "待验证")}</td></tr>')
    call = esc(f'{spec["module"]}.{spec["function"]}')
    inputs = esc(json.dumps({"args": spec["args"], "kwargs": spec["kwargs"]}, ensure_ascii=False))
    expected = esc(json.dumps(spec["expected"], ensure_ascii=False))
    return (heading + f'<p class="expected"><code>{call}</code> · 输入 <code>{inputs}</code></p>'
            f'<p class="expected">期望 <code>{expected}</code></p><table><thead><tr><th scope="col">版本</th>'
            '<th scope="col">实际输出</th><th scope="col">结果</th></tr></thead><tbody>'
            + "".join(rows) + "</tbody></table></section>")


def diff_files(diff):
    files = []
    for line in diff.removesuffix("\n").split("\n"):
        if line.startswith("diff --git "):
            paths = line.removeprefix("diff --git ")
            _, _, path = paths.partition(" b/")
            files.append((path or paths, []))
        elif diff:
            if not files:
                files.append(("补丁", []))
            files[-1][1].append(line)
    return files


def diff_rows(lines):
    rows = []
    added = removed = 0
    old = new = None
    for line in lines:
        tone = "diff-meta"
        before = after = ""
        if hunk := DIFF_HUNK.match(line):
            old, new = map(int, hunk.groups())
            tone = "hunk"
        elif old is not None and line.startswith("+"):
            added += 1
            after = str(new)
            new += 1
            tone = "add"
        elif old is not None and line.startswith("-"):
            removed += 1
            before = str(old)
            old += 1
            tone = "del"
        elif old is not None and line.startswith(" "):
            before, after = str(old), str(new)
            old += 1
            new += 1
            tone = "context"
        rows.append(f'<span class="diff-line {tone}"><span class="line-number" aria-hidden="true">{before}</span>'
                    f'<span class="line-number" aria-hidden="true">{after}</span>'
                    f'<span class="line-content">{html.escape(line)}</span></span>')
    return "\n".join(rows), added, removed


def change_counts(added, removed):
    return (f'<span class="file-stats"><span class="matched" aria-label="新增 {added} 行">+{added}</span> / '
            f'<span class="error" aria-label="删除 {removed} 行">−{removed}</span></span>')


def patch_view(candidate, historical):
    title = "最近一次补丁" if historical else "补丁差异"
    files = diff_files(candidate["diff"])
    links = []
    sections = []
    for index, (path, lines) in enumerate(files, 1):
        anchor = f"diff-file-{index}"
        path = html.escape(path)
        code, added, removed = diff_rows(lines)
        label = f'<code class="file-path">{path}</code>{change_counts(added, removed)}'
        links.append(f'<a class="file-link" href="#{anchor}">{label}</a>')
        sections.append(
            f'<details class="diff-file" open><summary class="file-heading"><span class="file-heading-inner">{label}'
            f'</span></summary><pre id="{anchor}" class="diff" tabindex="0" aria-label="{path} 的变更">{code}</pre></details>'
        )
    heading = f'<div class="panel-heading"><h2>{title}</h2><small>{len(files)} 个文件</small></div>'
    contents = '<p class="muted">无代码变更。</p>'
    if files:
        contents = '<nav class="file-index" aria-label="变更文件">' + "".join(links) + '</nav>' + "".join(sections)
    return f'<section class="panel change" id="changes">{heading}{contents}</section>'


def test_view(report):
    label = {"passed": "通过", "failed": "未通过", "timeout": "超时"}.get(report.get("status"), "待测试")
    tone = "matched" if label == "通过" else "mismatch" if report else "muted"
    counts = report.get("pytest") or {}
    summary = ""
    if "tests" in counts:
        failed = counts.get("failures", 0) + counts.get("errors", 0)
        summary = f'<span><strong>{counts["tests"]}</strong> 项测试</span><span><strong>{failed}</strong> 项失败</span>'
    if duration := report.get("duration_ms"):
        summary += f'<span>{duration} ms</span>'
    output = report.get("output")
    logs = f'<details><summary>pytest 输出</summary><pre>{html.escape(output)}</pre></details>' if output else ""
    return (f'<section class="panel" id="tests"><div class="panel-heading"><h2>测试报告</h2>'
            f'<strong class="{tone}">{label}</strong></div><div class="test-summary">{summary}</div>{logs}</section>')


def action_view(task, csrf):
    if task["status"] == "pending_approval":
        digest = task["review_digest"]
        return (
            '<section class="panel decision" id="decision"><h2>人工审批</h2>'
            '<p class="muted">核对当前补丁与验证结果，再提交审批决定。</p>'
            f'<p class="decision-proof">审阅指纹 <code title="{html.escape(digest)}">{html.escape(digest[:12])}</code></p>'
            '<form method="post">' + field("csrf", csrf) + field("digest", digest)
            + '<label>审批备注 <small>选填</small><textarea name="note" maxlength="1000" rows="2"></textarea></label>'
            '<div class="buttons"><button name="decision" value="approve">批准</button>'
            '<button name="decision" value="reject">拒绝</button></div></form></section>'
        )
    if task["status"] in ACTIVE | {"approved", "publishing"}:
        return ('<section class="panel"><h2>任务操作</h2><form method="post">' + field("csrf", csrf)
                + '<div class="buttons"><button name="decision" value="resume">恢复任务</button></div></form></section>')
    return ""


def trace_view(task, trace):
    esc = html.escape
    body = f'<section class="panel trace" id="trace"><div class="panel-heading"><h2>Trace 回放</h2><small>{len(trace)} 条事件</small></div>'
    if not trace:
        return body + '<p class="muted">暂无执行记录。</p></section>'
    if task.get("control"):
        timing = trace_timing(trace)
        measures = (("排队", "queue_ms", "ms"), ("检索", "retrieval_ms", "ms"), ("模型", "model_ms", "ms"),
                    ("测试", "validation_ms", "ms"), ("反思", "reflections", "次"), ("熔断", "breakers", "次"))
        body += '<div class="trace-times">' + "".join(
            f'<span>{label} {timing[key]} {unit}</span>' for label, key, unit in measures
        ) + '</div>'
    body += '<ol class="trace-list">'
    for span in trace:
        step, data = span["step"], span["data"]
        tool = f'<code class="trace-tool">{esc(data["tool"])}</code>' if data.get("tool") else ""
        outcome = ""
        if step == "tool.result":
            if data.get("status") == "ok":
                outcome = '<span class="matched">成功</span>'
            elif data.get("status") == "failed":
                outcome = '<span class="error">失败</span>'
        if step == "circuit_breaker":
            outcome = '<span class="error">已停止</span>'
        body += (f'<li><details><summary><span class="trace-summary"><span class="trace-title">'
                 f'<span>{esc(TRACE_STEPS.get(step, step))}</span>{tool}</span><span class="trace-meta">'
                 f'{outcome}<span>{span["duration_ms"]} ms</span>'
                 f'<time datetime="{esc(span["at"])}">{esc(span["at"][11:23])} UTC</time></span></span></summary>'
                 f'<pre><code class="trace-step">{esc(step)}</code>{esc(json.dumps(data, ensure_ascii=False, indent=2))}</pre>'
                 '</details></li>')
    return body + '</ol></section>'


def task_view(task, trace, csrf):
    esc = html.escape
    title = task["issue"]["title"]
    status = task["status"]
    candidate = task.get("candidate")
    historical = candidate is None
    if historical:
        candidate = next((row["data"] for row in reversed(trace)
                          if row["step"] == "model" and row["data"].get("diff")), None)
    body = ('<a class="crumb" href="/">维护任务</a><div class="title-line">'
            f'<h1>{esc(title)}</h1>{status_view(status)}</div><div class="meta">'
            f'<span>尝试 <strong>{task["attempts"]} / {MAX_ATTEMPTS}</strong></span>'
            f'<span>基线 <code>{esc((task["base_sha"] or "待定位")[:12])}</code></span></div>')
    body += '<nav class="section-links" aria-label="任务详情目录">'
    if "reproduction" in task:
        body += '<a href="#verification">专项验证</a>'
    if candidate:
        body += '<a href="#changes">补丁差异</a>'
    if "reproduction" not in task:
        body += '<a href="#verification">专项验证</a>'
    body += '<a href="#tests">测试报告</a>'
    if status == "pending_approval":
        body += '<a href="#decision">人工审批</a>'
    body += '<a href="#trace">执行记录</a></nav>'

    main = ""
    if question := task.get("clarification"):
        main += f'<section class="panel"><h2>待澄清</h2><p class="prose expected">{esc(question)}</p></section>'
    elif stop := task.get("stop"):
        main += f'<details class="panel" open><summary class="error">熔断原因</summary><pre>{esc(json.dumps(stop, ensure_ascii=False, indent=2))}</pre></details>'
    if "reproduction" in task:
        main += issue_check_view(task)
    if candidate:
        main += patch_view(candidate, historical)
    if "reproduction" not in task:
        main += issue_check_view(task)
    main += f'<details class="panel"><summary>Issue 内容</summary><pre>{esc(task["issue"]["body"])}</pre></details>'
    if candidate:
        main += f'<details class="panel"><summary>修改理由</summary><p class="prose">{esc(candidate["reason"])}</p></details>'

    side = test_view(task.get("test", {})) + action_view(task, csrf)
    if publication := task.get("publication"):
        url = publication.get("url", "")
        if re.fullmatch(r"https://github\.com/[A-Za-z0-9-]+/[A-Za-z0-9_.-]+/pull/[1-9][0-9]*", url):
            side += (f'<section class="panel"><h2>发布结果</h2><p class="expected">'
                     f'<a href="{esc(url)}">打开 GitHub PR #{esc(str(publication["number"]))}</a></p></section>')
        elif publication["kind"] == "demo":
            side += '<section class="panel"><h2>发布结果</h2><p class="expected">本地模拟发布收据已生成。</p></section>'
    if approval := task.get("approval"):
        side += (f'<details class="panel"><summary>审批记录</summary>'
                 f'<pre>{esc(json.dumps(approval, ensure_ascii=False, indent=2))}</pre></details>')
    body += f'<div class="review-grid"><div class="stack">{main}</div><aside class="stack" aria-label="测试与审批">{side}</aside></div>'
    return page(title, body + trace_view(task, trace))


def serve(workflow, port):
    csrf = secrets.token_urlsafe(32)

    class Handler(BaseHTTPRequestHandler):
        def send_page(self, body, status=200):
            raw = body.encode("utf-8", errors="replace")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(raw)

        def host_ok(self):
            return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

        def task_id(self):
            match = re.fullmatch(r"/tasks/([0-9a-f]{32})", self.path)
            return match[1] if match else None

        def do_GET(self):
            if not self.host_ok():
                self.send_page(page("无法访问", "<h1>请使用本机回环地址</h1>"), 403)
                return
            path, _, params = self.path.partition("?")
            if path == "/":
                try:
                    filters = parse_qs(params, max_num_fields=8)
                except ValueError:
                    self.send_page(page("请求无效", '<h1>无法读取筛选条件</h1><a href="/">返回维护任务</a>'), 400)
                    return
                query = filters.get("q", [""])[0][:120].strip()
                status = filters.get("status", ["all"])[0]
                self.send_page(task_list_view(workflow.store.list(), query=query, status=status))
                return
            task_id = self.task_id()
            if task_id:
                try:
                    task = workflow.store.get(task_id)
                    self.send_page(task_view(task, workflow.store.trace(task_id), csrf))
                    return
                except AgentError:
                    pass
            self.send_page(page("任务不存在", "<h1>任务不存在</h1>"), 404)

        def do_POST(self):
            origin = f"http://127.0.0.1:{self.server.server_port}"
            length = self.headers.get("Content-Length", "")
            task_id = self.task_id()
            if (
                not self.host_ok() or self.headers.get("Origin", origin) != origin or not task_id
                or self.headers.get_content_type() != "application/x-www-form-urlencoded"
                or not re.fullmatch(r"[0-9]{1,5}", length) or int(length) > 12_000
            ):
                self.send_page(page("请求被拒绝", "<h1>请求被拒绝</h1>"), 403)
                return
            try:
                parsed = parse_qs(self.rfile.read(int(length)).decode("utf-8"), max_num_fields=6)
                form = {key: values[0] for key, values in parsed.items()}
                if not secrets.compare_digest(form.get("csrf", "").encode(), csrf.encode()):
                    raise AgentError("审批表单已过期，请重新打开任务页面。")
                decision = form.get("decision")
                if decision == "resume":
                    workflow.resume(task_id)
                else:
                    task = workflow.decide(task_id, decision, form.get("digest", ""),
                                           reviewer(), form.get("note", ""))
                    if task["status"] == "approved":
                        workflow.resume(task_id)
            except (AgentError, ValueError) as exc:
                self.send_page(page("操作未完成", f'<h1>操作未完成</h1><p class="error">{html.escape(str(exc))}</p>'
                                    f'<a href="/tasks/{task_id}">返回任务</a>'), 409)
                return
            self.send_response(303)
            self.send_header("Location", "/tasks/" + task_id)
            self.send_header("Content-Length", "0")
            self.end_headers()

    class ReviewServer(ThreadingHTTPServer):
        def server_bind(self):
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                self.allow_reuse_address = False
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()

    with ReviewServer(("127.0.0.1", port), Handler) as server:
        print(f"Review console http://127.0.0.1:{server.server_port}", flush=True)
        server.serve_forever()
