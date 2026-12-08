from __future__ import annotations

import html
import json
import re
import secrets
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

from .control import trace_timing
from .core import AgentError
from .workflow import reviewer

LABELS = {
    "intake": "等待获取 Issue", "submitted": "已提交", "located": "已定位文件", "patched": "补丁待测", "pending_approval": "等待人工审批",
    "approved": "已批准", "publishing": "待确认发布", "pr_created": "已发布", "rejected": "已拒绝",
    "reviewed": "本地审批完成", "needs_human": "需要人工接管",
}
STYLE = """
*{box-sizing:border-box}body{margin:0;background:#101419;color:#e2e9ec;font:15px/1.6 system-ui,sans-serif}
header{border-bottom:1px solid #314048;background:#171e24}header a{color:#eef6f8}
main,nav{max-width:1080px;margin:auto;padding:20px clamp(16px,4vw,42px)}main{padding-top:32px}
h1{margin:0 0 8px;font-size:clamp(1.5rem,3vw,2.2rem);line-height:1.25}h2{font-size:1rem;margin:0 0 10px}
section,details,.task{background:#171e24;border:1px solid #314048;border-radius:9px;padding:18px;margin:14px 0}
a{color:#8fe6d5;text-decoration:none}a:hover{text-decoration:underline}small,.muted{color:#a5b7c0}
.meta{display:flex;flex-wrap:wrap;gap:12px 22px;margin:12px 0 22px}.status{color:#8fe6d5;font-weight:700}
.grid{display:grid;grid-template-columns:1.4fr 1fr;gap:14px}.grid section{margin:0}
pre{white-space:pre-wrap;overflow-wrap:anywhere;margin:0;font:13px/1.55 Consolas,monospace}
.diff{background:#0d1317;padding:12px;border-radius:6px;max-height:440px;overflow:auto}
.add,.del,.hunk{display:block;padding:0 4px}.add{background:#18382f;color:#a7f3cb}
.del{background:#40272c;color:#ffc1c1}.hunk{color:#accbff}
button{border:1px solid #79d3bf;border-radius:6px;background:#8fe6d5;color:#122724;padding:8px 14px;font:inherit;font-weight:650;cursor:pointer;margin:10px 8px 0 0}
button[value=reject]{background:transparent;color:#f4b0b5;border-color:#805258}
textarea{display:block;width:100%;margin-top:5px;background:#101419;color:inherit;border:1px solid #435662;border-radius:5px;padding:8px;font:inherit}
summary{cursor:pointer}ol{padding-left:22px}.task{display:block;color:inherit}.task small{display:block}.error{color:#ffc1c1}
table{width:100%;border-collapse:collapse}th,td{padding:6px 12px 6px 0;border-top:1px solid #314048;text-align:left}
td{overflow-wrap:anywhere}
@media(max-width:700px){.grid{grid-template-columns:1fr}}
"""


def page(title, body):
    return (
        f'<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" '
        f'content="width=device-width, initial-scale=1"><title>{html.escape(title)} · Issue-to-PR</title>'
        f'<style>{STYLE}</style><header><nav><a href="/">Issue-to-PR · 审批台</a></nav></header>'
        f'<main>{body}</main></html>'
    )


def field(name, value):
    return f'<input type="hidden" name="{name}" value="{html.escape(value)}">'


def issue_check_view(task):
    if "reproduction" not in task:
        return '<section><h2>Issue 专项验证</h2><p>待人工验证 · 未提供复现样例</p></section>'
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
        verdict = labels.get(result.get("verdict"), "待验证")
        rows.append(f'<tr><th scope="row">{label}</th><td><code>{actual}</code></td><td>{verdict}</td></tr>')
    call = esc(f'{spec["module"]}.{spec["function"]}')
    inputs = esc(json.dumps({"args": spec["args"], "kwargs": spec["kwargs"]}, ensure_ascii=False))
    expected = esc(json.dumps(spec["expected"], ensure_ascii=False))
    return (f'<section><h2>Issue 专项验证</h2><p><code>{call}</code> · 输入 <code>{inputs}</code></p>'
            f'<p>期望 <code>{expected}</code></p><table><thead><tr><th scope="col">版本</th>'
            '<th scope="col">实际输出</th><th scope="col">结果</th></tr></thead><tbody>'
            + "".join(rows) + "</tbody></table></section>")


def task_view(task, trace, csrf):
    esc = html.escape
    status = task["status"]
    title = task["issue"]["title"]
    body = f'<h1>{esc(title)}</h1><div class="meta"><span class="status">{LABELS[status]}</span>'
    body += f'<span>尝试 {task["attempts"]} / 3</span><span>基线 <code>{esc((task["base_sha"] or "待定位")[:12])}</code></span></div>'
    if question := task.get("clarification"):
        body += f'<section><h2>待澄清</h2><p>{esc(question)}</p></section>'
    elif stop := task.get("stop"):
        body += f'<section><h2>熔断原因</h2><pre>{esc(json.dumps(stop, ensure_ascii=False, indent=2))}</pre></section>'
    body += f'<details><summary>Issue 内容</summary><pre>{esc(task["issue"]["body"])}</pre></details>'
    body += issue_check_view(task)
    models = [item["data"] for item in trace if item["step"] == "model" and item["data"].get("diff")]
    candidate = task.get("candidate") or (models[-1] if models else None)
    report = task.get("test", {})
    if candidate:
        body += f'<div class="grid"><section><h2>修改理由</h2><pre>{esc(candidate["reason"])}</pre></section>'
        body += f'<section><h2>测试报告</h2><p>{esc(report.get("status", "待测"))}'
        counts = report.get("pytest") or {}
        if "tests" in counts:
            body += f' · {counts["tests"]} 项测试，{counts["failures"] + counts["errors"]} 项失败'
        body += f'</p><small>耗时 {report.get("duration_ms", 0)} ms</small></section></div>'
        diff = []
        for line in candidate["diff"].splitlines():
            style = "add" if line.startswith("+") else "del" if line.startswith("-") else "hunk" if line.startswith("@@") else ""
            diff.append(f'<span class="{style}">{esc(line)}</span>' if style else esc(line) + "\n")
        body += '<section><h2>补丁 diff</h2><pre class="diff">' + "".join(diff) + '</pre></section>'
    if report:
        body += f'<details><summary>pytest 输出</summary><pre>{esc(report["output"])}</pre></details>'
    if status == "pending_approval":
        body += '<section><h2>审批</h2><form method="post">' + field("csrf", csrf)
        body += field("digest", task["review_digest"])
        body += ('<label>审批备注<textarea name="note" maxlength="1000" rows="2"></textarea></label>'
                 '<button name="decision" value="approve">批准</button>'
                 '<button name="decision" value="reject">拒绝</button></form></section>')
    elif status in {"intake", "submitted", "located", "patched", "approved", "publishing"}:
        body += '<section><form method="post">' + field("csrf", csrf)
        body += '<button name="decision" value="resume">恢复任务</button></form></section>'
    if publication := task.get("publication"):
        url = publication.get("url", "")
        if re.fullmatch(r"https://github\.com/[A-Za-z0-9-]+/[A-Za-z0-9_.-]+/pull/[1-9][0-9]*", url):
            body += f'<section><a href="{esc(url)}">打开 GitHub PR #{publication["number"]}</a></section>'
        elif publication["kind"] == "demo":
            body += '<section>本地模拟发布收据已生成</section>'
    if approval := task.get("approval"):
        body += f'<section><h2>审批记录</h2><pre>{esc(json.dumps(approval, ensure_ascii=False, indent=2))}</pre></section>'
    body += '<section><h2>Trace 回放</h2>'
    if task.get("control"):
        timing = trace_timing(trace)
        body += (f'<p class="muted">排队 {timing["queue_ms"]} ms · 检索 {timing["retrieval_ms"]} ms · '
                 f'模型 {timing["model_ms"]} ms · 测试 {timing["validation_ms"]} ms · '
                 f'反思 {timing["reflections"]} 次 · 熔断 {timing["breakers"]} 次</p>')
    body += '<ol>'
    for span in trace:
        body += (f'<li><details><summary>{esc(span["step"])} · {span["duration_ms"]} ms · '
                 f'{esc(span["at"])}</summary><pre>{esc(json.dumps(span["data"], ensure_ascii=False, indent=2))}'
                 '</pre></details></li>')
    return page(title, body + '</ol></section>')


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
            if self.path == "/":
                tasks = workflow.store.list()
                items = [f'<a class="task" href="/tasks/{task["id"]}"><strong>{html.escape(task["issue"]["title"])}</strong>'
                         f'<small>{LABELS[task["status"]]} · {task["created"]}</small></a>' for task in tasks]
                self.send_page(page("维护任务", "<h1>维护任务</h1>" + ("".join(items) if items else "<p>暂无任务</p>")))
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
