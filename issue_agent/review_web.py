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
from .store import QueueFull
from .workflow import ACTIVE, CANCELLABLE, MAX_ATTEMPTS, reviewer

LABELS = {
    "paused": "执行已暂停", "followup": "PR 待处理", "simulated": "已生成模拟收据",
    "awaiting_input": "等待补充信息", "cancelled": "已取消",
    "intake": "等待获取 Issue", "submitted": "已提交", "located": "已定位文件", "patched": "补丁待测", "pending_approval": "等待人工审批",
    "approved": "已批准", "publishing": "待确认发布", "pr_created": "已发布", "rejected": "已拒绝",
    "reviewed": "本地审批完成", "needs_human": "需要人工接管",
}
TASK_FILTERS = {
    "all": ("全部", frozenset(LABELS)),
    "waiting": ("待澄清", {"awaiting_input"}),
    "active": ("处理中", ACTIVE | {"approved", "publishing"}),
    "pending_approval": ("待审批", {"pending_approval"}),
    "attention": ("需处理", {"needs_human", "paused", "followup"}),
    "completed": ("已完成", {"reviewed", "pr_created", "simulated"}),
    "stopped": ("已终止", {"rejected", "cancelled"}),
}
DIFF_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
TRACE_STEPS = {
    "answer": "补充说明", "cancel": "取消任务", "ci": "拉取 PR 检查", "revision": "创建修订任务",
    "experience": "检索已合入的修复", "watch": "更新跟进设置",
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
.masthead .reports { margin-left:auto; font-size:.9rem; text-decoration:none }
.masthead .reports:hover { text-decoration:underline }
.evidence { font-size:.91rem }
.evidence .queue-filters { margin-bottom:12px }
.observations,.comparison,.control-row { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:14px; margin-top:18px }
.control-row { margin-top:10px; padding-top:10px; border-top:1px solid var(--line); overflow-wrap:anywhere }
.control-row span { text-align:right }
.observations>div,.comparison article { padding:14px 16px; background:var(--sunken); border-radius:9px }
.observations>div { display:grid; grid-template-columns:1fr auto; align-items:center }
.observations span { grid-column:1/-1; color:var(--muted) }
.observations strong,.metric strong { font:600 1.42rem var(--mono); overflow-wrap:anywhere }
.comparison { grid-template-columns:repeat(2,minmax(0,1fr)) }
.comparison h3 { margin:0; font-size:.98rem }
.metric { margin:8px 0; color:var(--accent); display:flex; align-items:baseline; gap:10px; flex-wrap:wrap }
.evidence dl { display:grid; margin:0; grid-template-columns:1fr auto; gap:3px 8px }
.evidence dt { color:var(--muted) }
.evidence dd { margin:0; text-align:right; font-variant-numeric:tabular-nums }
.pair-breakdown { padding-block:14px 5px }
.trial { border-top:1px solid var(--line); margin-top:12px; padding-top:6px; overflow-wrap:anywhere }
.trial thead th:first-child { width:12% }
.trial thead th:last-child { width:44% }
.brand { display:inline-flex; align-items:center; gap:12px; color:var(--text); text-decoration:none; font-weight:720 }
.brand-mark { width:29px; height:29px; display:grid; place-items:center; color:var(--accent); background:#20372f; border-radius:7px }
.brand-mark svg { width:17px; height:17px }
.brand-area { color:var(--muted); font-size:.83rem; padding-left:12px; border-left:1px solid var(--line); font-weight:500 }
main { padding:32px 0 64px }
h1 { margin:0; font-size:1.9rem; line-height:1.25; letter-spacing:-.018em; overflow-wrap:anywhere }
input,textarea { caret-color:var(--accent) }
input::placeholder,textarea::placeholder { color:var(--muted); opacity:1 }
.panel-heading a,.task strong {overflow-wrap:anywhere}
.meta,.test-summary,.queue-filter span { font-variant-numeric:tabular-nums }
.task-note { font-size:.86rem; margin-top:10px; color:var(--muted) }
.advice p { margin-block:8px }
.advice summary { color:var(--muted); font-size:.87rem }
.progress-line { display:flex; flex-wrap:wrap; gap:4px 14px; align-items:center; font-size:.84rem }
.progress-line code { color:var(--accent); overflow-wrap:anywhere }
.progress-line + .task-note { margin-top:8px }
h2 { margin:0; font-size:1rem; letter-spacing:-.012em }
p { margin:0 }
pre,code { font-family:var(--mono) }
pre { white-space:pre-wrap; overflow-wrap:anywhere; font-size:.81rem; line-height:1.65; margin:0; tab-size:4 }
small,.muted { color:var(--muted) }
.error { color:var(--danger) }
.page-intro { margin-bottom:24px }
.page-intro p { margin-top:8px }
.submission { margin-bottom:20px; border-color:#3b5555; background:linear-gradient(105deg,#182629,var(--surface)) }
.submission details { margin-top:10px; font-size:.87rem }
.submission summary { color:var(--muted); cursor:pointer }
.submission-row { margin-top:14px; display:flex; flex-wrap:wrap; align-items:center; gap:10px }
.submission-row input[type=url] { font:inherit; color:inherit; flex:1 1 280px; min-width:0; padding:9px 12px;
  background:var(--sunken); border:1px solid #54616c; border-radius:7px }
.submission-row button { flex-shrink:0 }
.mode {font-size:.84rem; color:var(--accent); overflow-wrap:anywhere}
.stack .panel p {overflow-wrap:anywhere}
.stack .panel a {overflow-wrap:anywhere}
button[value=cancel],button.secondary { background:transparent; border-color:var(--line); color:var(--text) }
button[value=cancel]:hover,button.secondary:hover { background:var(--line) }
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
#verification code { white-space:pre-wrap; overflow-wrap:anywhere }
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
  .observations,.comparison,.control-row { grid-template-columns:minmax(0,1fr); gap:6px }
  .observations>div { grid-template-columns:1fr 1fr auto }
  .observations span { grid-column:auto }
  .observations strong { font-size:1.02rem }
  .control-row span { text-align:left }
}
@media(max-width:600px) {
  .brand-area { display:none }
  h1 { font-size:1.45rem }
  .submission-row button { flex:1 1 auto }
  .queue-filter { padding-inline:6px }
  .queue-controls .queue-filters { gap:5px 1px; width:100% }
  .queue-controls .queue-filter { min-height:40px; font-size:.8rem }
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
        'Issue-to-PR<span class="brand-area">审批台</span></a><a class="reports" href="/evidence">评测与案例</a></nav></header>'
        f'<main class="wrap">{body}</main></body></html>'
    )


def visible_status(task, paused=False):
    if paused:
        return "paused"
    if task["status"] == "pr_created":
        if task.get("target") == "demo":
            return "simulated"
        ci = task.get("ci", {})
        if not task.get("followup") and (ci.get("actionable") or ci.get("state") in {
                "unavailable", "failed", "incomplete"}):
            return "followup"
    return task["status"]


def status_view(status):
    tone = {
        "paused": "attention", "followup": "attention", "simulated": "good", "cancelled": "bad",
        "pending_approval": "pending", "awaiting_input": "attention", "needs_human": "attention", "rejected": "bad",
        "approved": "good", "reviewed": "good", "pr_created": "good",
    }.get(status, "active")
    return f'<span class="status status-{tone}">{LABELS[status]}</span>'


def submission(workflow, csrf):
    if not workflow:
        return ""
    if workflow.publisher.name == "demo":
        controls = ('<div class="panel-heading"><h2>体验修复流程</h2><span class="mode">离线演示</span></div>'
                    '<p class="muted">固定补丁 · 真实 Docker 测试 · 本地模拟发布。演示不会写入 GitHub。</p>'
                    '<div class="submission-row"><button name="example" value="ask">体验提问与回答</button>'
                    '<button class="secondary" name="example" value="retry">演示重试与专项验证</button></div>')
    elif workflow.profile.github:
        repo = html.escape(workflow.profile.github)
        controls = (f'<div class="panel-heading"><h2>提交 GitHub Issue</h2><span class="mode">{repo}</span></div>'
                    '<p class="muted">将问题描述和相关源码片段发送给模型。测试通过后等待你审阅变更。</p>'
                    '<div class="submission-row"><input type="url" name="issue" aria-label="GitHub Issue 地址" '
                    f'maxlength="350" placeholder="https://github.com/{repo}/issues/123" required>'
                    '<button type="submit">加入队列</button></div>'
                    '<details><summary>添加复现样例（选填）</summary>'
                    '<label>输入和期望输出 · JSON<textarea name="repro" maxlength="4096" '
                    'placeholder=\'{"module":"utils","function":"slug","args":["A B"],"expected":"a-b"}\'></textarea>'
                    '</label></details>')
    else:
        return '<p class="panel submission">本地模式 · 配置 github 仓库后可在此提交 Issue。</p>'
    return ('<section class="panel submission"><form method="post" action="/tasks">'
            + field("csrf", csrf) + controls + '</form></section>')


def task_list_view(tasks, *, query="", status="all", workflow=None, csrf=""):
    esc = html.escape
    if status == "needs_human":
        status = "attention"
    status = status if status in TASK_FILTERS else "all"
    statuses = TASK_FILTERS[status][1]
    paused = workflow.store.paused() if workflow else set()
    labels = {t["id"]: visible_status(t, t["id"] in paused) for t in tasks}
    keyword = query.casefold()
    visible = []
    for task in tasks:
        issue = task["issue"]
        issue_ref = f'#{issue["number"]}' if issue.get("number") else ""
        searchable = (issue["title"], issue_ref, task["id"])
        if labels[task["id"]] in statuses and any(keyword in value.casefold() for value in searchable):
            visible.append(task)

    filters = []
    for key, (label, states) in TASK_FILTERS.items():
        params = {"status": key} if key != "all" else {}
        if query:
            params["q"] = query
        url = "/?" + urlencode(params) if params else "/"
        count = sum(label in states for label in labels.values())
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
            if task.get("target") == "demo":
                reference = f'离线演示 · {task["id"][:8]}'
            elif task.get("revision"):
                reference = f'修订 PR #{task["revision"]["pr"]} · {task["id"][:8]}'
            elif task.get("target") == "github":
                reference = f'Issue #{issue["number"]} · {task["id"][:8]}'
            else:
                reference = f'本地任务 · {task["id"][:8]}'
            created = esc(task["created"])
            time = created.partition(".")[0].removesuffix("+00:00").replace("T", " ")
            rows.append(
                f'<a class="task task-grid" href="/tasks/{esc(task["id"])}"><span><strong>{title}</strong>'
                f'<code class="task-id">{esc(reference)}</code></span>'
                f'{status_view(labels[task["id"]])}<time class="table-meta" datetime="{created}">{time} UTC</time></a>'
            )
        items = "".join(rows)
    elif tasks:
        items = '<p class="empty">没有匹配的任务。</p>'
    else:
        items = '<p class="empty">暂无任务。提交 Issue 后，验证和审批进度会在这里显示。</p>'
    return page(
        "维护任务",
        '<div class="page-intro"><h1>维护任务</h1><p class="muted">查看最近更新的 Issue、验证结果与审批状态。</p></div>'
        + submission(workflow, csrf)
        + f'<section class="panel task-table" aria-label="最近任务">{controls}{result}{items}</section>',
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


def patch_view(candidate, historical, *, revision=False):
    title = "最近一次补丁" if historical else "补丁差异"
    if revision:
        title = "最近一次修订" if historical else "本次修订 · 相对草稿提交"
    section = "revision" if revision else "changes"
    files = diff_files(candidate["revision_diff" if revision else "diff"])
    links = []
    sections = []
    for index, (path, lines) in enumerate(files, 1):
        anchor = f"revision-file-{index}" if revision else f"diff-file-{index}"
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
    return f'<section class="panel change" id="{section}">{heading}{contents}</section>'


def test_view(report):
    label = {"passed": "通过", "failed": "未通过", "timeout": "超时"}.get(report.get("status"), "待测试")
    tone = "matched" if label == "通过" else "mismatch" if report else "muted"
    counts = report.get("pytest") or {}
    summary = ""
    if "tests" in counts:
        failed = counts.get("failures", 0) + counts.get("errors", 0)
        summary = f'<span><strong>{counts["tests"]}</strong> 项测试</span><span><strong>{failed}</strong> 项失败</span>'
        if counts.get("skipped"):
            summary += f'<span><strong>{counts["skipped"]}</strong> 项跳过</span>'
    if duration := report.get("duration_ms"):
        summary += f'<span>{duration} ms</span>'
    output = report.get("output")
    logs = f'<details><summary>pytest 输出</summary><pre>{html.escape(output)}</pre></details>' if output else ""
    return (f'<section class="panel" id="tests"><div class="panel-heading"><h2>测试报告</h2>'
            f'<strong class="{tone}">{label}</strong></div><div class="test-summary">{summary}</div>{logs}</section>')


def action_view(task, csrf):
    if task["status"] == "awaiting_input":
        return ('<section class="panel decision"><h2>补充说明</h2><form method="post">'
                + field("csrf", csrf) + field("question_id", task["question_id"])
                + '<label>给 Agent 的回答<textarea name="answer" maxlength="2000" required></textarea></label>'
                '<div class="buttons"><button name="decision" value="answer">回答并继续</button></div></form></section>')
    if task["status"] == "pending_approval":
        digest = task["review_digest"]
        approve = {"demo": "批准模拟发布", "github": "批准创建草稿 PR", "local": "确认本地审批"}.get(
            task.get("target"), "批准")
        if task.get("revision"):
            approve = "批准更新原草稿"
        return (
            '<section class="panel decision" id="decision"><h2>人工审批</h2>'
            '<p class="muted">核对当前补丁与验证结果，再提交审批决定。</p>'
            f'<p class="decision-proof">审阅指纹 <code title="{html.escape(digest)}">{html.escape(digest[:12])}</code></p>'
            '<form method="post">' + field("csrf", csrf) + field("digest", digest)
            + '<label>审批备注 <small>选填</small><textarea name="note" maxlength="1000" rows="2"></textarea></label>'
            f'<div class="buttons"><button name="decision" value="approve">{approve}</button>'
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


def pr_view(task, csrf, followup=None):
    esc = html.escape
    related = ""
    if child := task.get("followup"):
        related = (f'<section class="panel"><h2>已发起修订</h2><p><a href="/tasks/{esc(child)}">'
                   '查看修订任务与最新进度 →</a></p></section>')
        if followup and followup["status"] == "pr_created":
            return related
    ci = task.get("ci", {})
    can_revise = ci.get("actionable") and not child
    state = ci.get("state")
    title = {None: "尚未检查", "passed": "检查通过", "pending": "检查中", "failed": "检查未通过",
             "unknown": "暂无有效检查", "incomplete": "反馈超出读取上限", "closed": "已关闭",
             "merged": "已合并", "unavailable": "无法确认 PR 当前状态"}
    body = related + (f'<section class="panel"><div class="panel-heading"><h2>PR 跟进</h2>'
            f'<span class="mode">{title[state]}</span></div>')
    if "checks" in ci:
        body += (f'<p class="muted">提交 <code>{esc(ci["head"][:12])}</code> · {ci["checks"]} 项检查'
                 f' · {len(ci["failed"])} 项失败 · {len(ci["pending"])} 项等待</p>')
        for item in ci["annotations"]:
            body += f'<p class="error">{esc(item["path"])}:{item["line"]} · {esc(item["error"])}</p>'
        for item in ci["reviews"]:
            body += f'<pre>{esc(item["request"])}</pre>'
    if child and state not in {"closed", "merged"}:
        body += '<p class="muted">修订尚未发布，仍跟进原草稿。本 PR 已使用一次修订机会。</p>'
    elif can_revise:
        body += '<p>根据以上反馈生成一次修订。重新跑测试并再次审批后，才会更新原草稿 PR。</p>'
    elif state in {"failed", "unavailable", "incomplete"} or ci.get("reviews"):
        body += '<p class="muted">当前不满足自动修订条件，请到 GitHub 核对该提交的检查结果和评审意见。</p>'
    if outcome := task.get("merge_outcome"):
        ratio = outcome.get("merged_pr_diff_line_ratio")
        if ratio is not None:
            body += f'<p>合入差异行占比 {ratio:.1%}</p>'
    body += '<form method="post">' + field("csrf", csrf) + field("digest", ci.get("digest", ""))
    body += '<div class="submission-row"><button class="secondary" name="decision" value="check-pr">检查 PR 反馈</button>'
    if can_revise:
        body += '<button name="decision" value="revise">发起修订</button>'
    if state == "merged":
        body += '<button name="decision" value="observe-merge">核验合入结果</button>'
    return body + '</div></form></section>'


STOP_HELP = {
    "ModelAttemptLimit": "模型调用次数已用完。把已确认的输入、输出和剩余问题写进 Issue 后再提交。",
    "ReflectionLimit": "有限重试已经用完。先查看最后一次验证结果，再缩小修改范围或补充复现样例。",
    "MaxIterationLimit": "工具调用次数已用完。展开执行记录，检查是哪一步反复执行。",
    "ExecutionTimeout": "执行超时。查看检索与测试耗时，确认镜像及测试命令可用。",
    "RepeatedFailedCandidate": "候选补丁重复失败。请核对已有测试证据并调整修复思路。",
    "ConsecutiveToolFailures": "同一个工具连续失败。请先定位最近一次工具错误，再重新提交任务。",
    "IssueNotReproduced": "基线已经符合期望。请核实基线版本和输入能否复现问题。",
    "IssueCheckUnavailable": "没有得到有效的复现输出。检查模块名、函数名和 JSON 参数。",
    "PatchPolicyViolation": "补丁不符合允许的文件或修改范围。请检查模型返回的补丁和编辑白名单。",
    "PermissionDenied": "上游服务拒绝了请求。请核对当前进程的凭据和目标仓库权限。",
    "ModelDeferred": "当前描述不足以生成安全的补丁。请补充可复现的输入和期望结果。",
}


def task_context(task, trace):
    control = task.get("control", {})
    budget = task.get("control_policy", {})
    target = task.get("target")
    if target == "demo":
        source = "离线演示 · 使用固定方案，批准后只生成本地收据，不会写入 GitHub。"
    elif target == "github":
        source = f'GitHub · {html.escape(task["profile"]["github"])} · Issue #{task["issue"]["number"]}'
        url = task.get("issue_url", "")
        if url and re.fullmatch(r"https://github\.com/[A-Za-z0-9-]+/[A-Za-z0-9_.-]+/issues/[1-9][0-9]*", url):
            source = f'<a href="{html.escape(url)}" rel="noreferrer">{source}</a>'
    else:
        source = "本地任务 · 审批结果只写入本机。"
    parts = [f'任务 <code>{html.escape(task["id"][:8])}</code>',
             f'尝试 {task["attempts"]} / {MAX_ATTEMPTS}',
             f'基线 <code>{html.escape((task["base_sha"] or "待定位")[:12])}</code>']
    if budget:
        parts.append(f'工具调用 {control.get("iterations", 0)} / {budget["max_iterations"]}')
        parts.append(f'反思 {control.get("reflections", 0)} / {budget["reflection_limit"]}')
    usages = [s["data"].get("usage") or {} for s in trace if s["step"] == "model"]
    if usages and all(isinstance(item.get(key), int) for item in usages for key in ("input_tokens", "output_tokens")):
        parts.append(f'{sum(u["input_tokens"] + u["output_tokens"] for u in usages):,} token')
        if all(u.get("cost_usd_estimate") is not None for u in usages):
            parts.append(f'估算费用 USD {sum(u["cost_usd_estimate"] for u in usages):.4f}')
    return ('<div class="meta progress-line">' + "".join(f'<span>{part}</span>' for part in parts)
            + f'</div><p class="task-note">{source}</p>')


def task_view(task, trace, csrf, job=None, *, followup=None):
    esc = html.escape
    title = task["issue"]["title"]
    status = task["status"]
    candidate = task.get("candidate")
    historical = candidate is None
    if historical:
        candidate = next((row["data"] for row in reversed(trace)
                          if row["step"] == "model" and row["data"].get("diff")), None)
    body = ('<a class="crumb" href="/">维护任务</a><div class="title-line">'
            f'<h1>{esc(title)}</h1>{status_view(visible_status(task, job and job["error"]))}</div>'
            + task_context(task, trace))
    body += '<nav class="section-links" aria-label="任务详情目录">'
    if "reproduction" in task:
        body += '<a href="#verification">专项验证</a>'
    if candidate:
        if candidate.get("revision_diff"):
            body += '<a href="#revision">本次修订</a>'
        body += '<a href="#changes">补丁差异</a>'
    if "reproduction" not in task:
        body += '<a href="#verification">专项验证</a>'
    body += '<a href="#tests">测试报告</a>'
    if status == "pending_approval":
        body += '<a href="#decision">人工审批</a>'
    body += '<a href="#trace">执行记录</a></nav>'

    main = ""
    if task.get("target") == "github" and status == "pr_created" and task.get("publication", {}).get("head_sha"):
        main += pr_view(task, csrf, followup)
    if revision := task.get("revision"):
        main += (f'<section class="panel"><h2>修订草稿 PR #{revision["pr"]}</h2>'
                 f'<p>原提交 <code>{esc(revision["head"][:12])}</code> · '
                 f'<a href="/tasks/{esc(revision["parent"])}">查看原任务</a></p>'
                 '<p>先核对相对草稿的新改动，再检查相对原始基线的完整补丁。审批只授权向原分支追加提交。</p>'
                 '<details><summary>修订依据与上一版补丁</summary>'
                 f'<pre>{esc(json.dumps(revision["feedback"], ensure_ascii=False, indent=2))}</pre>'
                 f'<pre>{esc(revision["diff"])}</pre></details></section>')
    if task.get("experience"):
        main += '<section class="panel"><h2>已合入的相似修复</h2>'
        for hint in task["experience"]:
            main += f'<p>PR #{hint["pr"]} · <code>{esc(", ".join(hint["paths"]))}</code></p>'
        main += '</section>'
    for pair in task.get("answers", []):
        main += (f'<section class="panel"><h2>已澄清 · {esc(pair["actor"])}</h2>'
                 f'<p>{esc(pair["question"])}</p><pre>{esc(pair["answer"])}</pre></section>')
    if question := task.get("clarification"):
        main += f'<section class="panel"><h2>待澄清</h2><p class="prose expected">{esc(question)}</p></section>'
    elif stop := task.get("stop"):
        reason = stop.get("reason", "")
        advice = STOP_HELP.get(reason, "请检查失败记录，确认问题和执行环境后再重新提交。")
        main += (f'<section class="panel advice"><h2 class="error">任务已停止 · {esc(reason)}</h2>'
                 f'<p>{advice}</p><details><summary>查看结构化错误</summary>'
                 f'<pre>{esc(json.dumps(stop, ensure_ascii=False, indent=2))}</pre></details></section>')
    if "reproduction" in task:
        main += issue_check_view(task)
    if candidate:
        if candidate.get("revision_diff"):
            main += patch_view(candidate, historical, revision=True)
        main += patch_view(candidate, historical)
    if "reproduction" not in task:
        main += issue_check_view(task)
    main += f'<details class="panel"><summary>Issue 内容</summary><pre>{esc(task["issue"]["body"])}</pre></details>'
    if candidate:
        main += f'<details class="panel"><summary>修改理由</summary><p class="prose">{esc(candidate["reason"])}</p></details>'

    queued = job and not job["error"]
    side = test_view(task.get("test", {}))
    if queued:
        progress = "执行中" if job["lease"] else "已加入队列"
        if task.get("retry_not_before"):
            progress = "等待工具重试"
        side += f'<section class="panel decision"><h2>{progress}</h2><p class="muted">页面将自动刷新</p></section>'
    else:
        if job and job["error"]:
            side += ('<section class="panel advice"><h2 class="error">执行已暂停</h2>'
                     f'<p>{esc(job["error"])}</p><p class="muted">请核对执行记录与外部状态，再恢复任务。</p></section>')
        side += action_view(task, csrf)
    if status in CANCELLABLE:
        side += ('<form method="post">' + field("csrf", csrf)
                 + '<button name="decision" value="cancel">取消任务</button></form>')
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


def server_for(workflow, port):
    csrf = secrets.token_urlsafe(32)

    class Handler(BaseHTTPRequestHandler):
        timeout = 12

        def send_page(self, body, status=200, *, refresh=False):
            raw = body.encode("utf-8", errors="replace")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            if refresh:
                self.send_header("Refresh", "3")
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
            if path == "/evidence":
                from .evidence_view import VIEWS, evidence
                try:
                    options = parse_qs(params, max_num_fields=1)
                    view = options.get("view", ["natural"])[0]
                    if view not in VIEWS or options.keys() - {"view"}:
                        raise ValueError
                except ValueError:
                    return self.send_page(page("未知实验", '<a href="/evidence">返回评测与案例</a>'), 400)
                try:
                    return self.send_page(page("评测与案例", '<a class="crumb" href="/">维护任务</a>' + evidence(view)))
                except (OSError, KeyError, TypeError, ValueError, AgentError):
                    return self.send_page(page("报告不可用", '<h1>请从包含 evidence 目录的完整仓库启动</h1>'), 503)
            if path == "/":
                try:
                    filters = parse_qs(params, max_num_fields=8)
                except ValueError:
                    self.send_page(page("请求无效", '<h1>无法读取筛选条件</h1><a href="/">返回维护任务</a>'), 400)
                    return
                query = filters.get("q", [""])[0][:120].strip()
                status = filters.get("status", ["all"])[0]
                self.send_page(task_list_view(workflow.store.list(), query=query, status=status,
                                              workflow=workflow, csrf=csrf))
                return
            task_id = self.task_id()
            if task_id:
                try:
                    task = workflow.store.get(task_id)
                    job = workflow.store.job(task_id)
                    followup = workflow.store.get(task["followup"]) if task.get("followup") else None
                    self.send_page(task_view(task, workflow.store.trace(task_id), csrf, job, followup=followup),
                                   refresh=bool(job and not job["error"]))
                    return
                except AgentError:
                    pass
            self.send_page(page("任务不存在", "<h1>任务不存在</h1>"), 404)

        def do_POST(self):
            origin = f"http://127.0.0.1:{self.server.server_port}"
            length = self.headers.get("Content-Length", "")
            task_id = self.task_id()
            if (
                not self.host_ok() or self.headers.get("Origin", origin) != origin
                or (not task_id and self.path != "/tasks") or self.headers.get("Transfer-Encoding")
                or self.headers.get_content_type() != "application/x-www-form-urlencoded"
                or not re.fullmatch(r"[0-9]{1,5}", length) or int(length) > 40_000
            ):
                self.send_page(page("请求被拒绝", "<h1>请求被拒绝</h1>"), 403)
                return
            try:
                parsed = parse_qs(self.rfile.read(int(length)).decode("utf-8"), max_num_fields=8)
                form = {key: values[0] for key, values in parsed.items()}
                if not secrets.compare_digest(form.get("csrf", "").encode(), csrf.encode()):
                    raise AgentError("审批表单已过期，请重新打开任务页面。")
                decision = form.get("decision")
                if not task_id:
                    if workflow.publisher.name == "demo":
                        from .fixtures import DEMO_REPRO, demo_issue
                        example = form.get("example")
                        task = workflow.submit(demo_issue(example), target="demo", enqueue=True,
                                               repro=DEMO_REPRO if example == "retry" else None)
                    else:
                        repro = None
                        if form.get("repro", "").strip():
                            repro = json.loads(form["repro"])
                            if not isinstance(repro, dict):
                                raise AgentError("复现样例必须是 JSON 对象。")
                        task = workflow.submit_github(form.get("issue", "").strip(), repro=repro, enqueue=True)
                    task_id = task["id"]
                elif decision == "check-pr":
                    workflow.check_pr(task_id)
                elif decision == "observe-merge":
                    workflow.observe_merge(task_id)
                elif decision == "revise":
                    task_id = workflow.revise(task_id, form.get("digest", ""))["id"]
                elif decision == "cancel":
                    workflow.cancel(task_id, reviewer())
                elif decision == "answer":
                    workflow.answer(task_id, form.get("question_id"), form.get("answer"), reviewer(), enqueue=True)
                elif decision == "resume":
                    if workflow.checked(task_id)["status"] not in ACTIVE | {"approved", "publishing"}:
                        raise AgentError("当前状态不可恢复。")
                    workflow.store.enqueue(task_id)
                else:
                    task = workflow.decide(task_id, decision, form.get("digest", ""),
                                           reviewer(), form.get("note", ""), enqueue=True)
            except (AgentError, ValueError, RecursionError) as exc:
                back = f"/tasks/{task_id}" if task_id else "/"
                self.send_page(page("操作未完成", f'<h1>操作未完成</h1><p class="error">{html.escape(str(exc))}</p>'
                                    f'<a href="{back}">返回任务</a>'), 429 if isinstance(exc, QueueFull) else 409)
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

    return ReviewServer(("127.0.0.1", port), Handler)


def serve(workflow, port, *, workers=2, timeout=600, watch=False, auto_repair=False):
    from .service import Worker

    worker = Worker(workflow, workers, timeout)
    with server_for(workflow, port) as server, worker.running(watch=watch, auto_repair=auto_repair):
        print(f"Review console http://127.0.0.1:{server.server_port}", flush=True)
        server.serve_forever()
