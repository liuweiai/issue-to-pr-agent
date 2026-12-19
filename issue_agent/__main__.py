from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from .core import AgentError, Profile, Repository
from .control import trace_timing
from .evaluation import evaluate, loop_experiment
from .fixtures import CASES, DemoPlanner, FixturePublisher, fixture
from .store import Store
from .workflow import Workflow, reviewer


def print_json(value):
    # ASCII escaping keeps JSON replayable and prevents terminal control characters.
    print(json.dumps(value, ensure_ascii=True, indent=2))


def description(task):
    values = {key: task[key] for key in ("id", "status", "issue", "base_sha", "attempts")}
    for key in ("review_digest", "approval", "publication", "stop", "clarification", "question_id", "retry_not_before"):
        if key in task:
            values[key] = task[key]
    return values


def demo_workflow():
    root = Path(".state/demo").resolve()
    repo = root / "repo"
    case = next(case for case in CASES if case.name == "test_retry")
    if not repo.exists():
        fixture(case, repo)
    profile = Profile(repo, root / "state.sqlite3")
    return Workflow(profile, planner=DemoPlanner(case), publisher=FixturePublisher(root / "receipts")), case


def parser():
    root = argparse.ArgumentParser(description="Run approval-gated Python maintenance tasks.")
    root.add_argument("--config", type=Path, default=Path("agent.local.toml"))
    root.add_argument("--demo", action="store_true", help="use the local demo database and publisher")
    commands = root.add_subparsers(dest="action", required=True)
    commands.add_parser("demo", help="run the synthetic Git + Docker example up to human review")
    run = commands.add_parser("run", help="submit a GitHub Issue or local Issue JSON")
    sources = run.add_mutually_exclusive_group(required=True)
    sources.add_argument("--issue", help="GitHub Issue URL")
    sources.add_argument("--file", type=Path, help="local JSON containing title and body")
    run.add_argument("--repro", type=Path, help="maintainer-confirmed JSON reproduction example")
    run.add_argument("--enqueue", action="store_true")
    for name in ("show", "trace", "resume", "approve", "reject", "observe-merge", "cancel", "answer",
                 "check-pr", "revise"):
        command = commands.add_parser(name)
        command.add_argument("id")
        if name == "answer":
            command.add_argument("--question-id", required=True)
            command.add_argument("--answer", required=True)
        if name == "revise":
            command.add_argument("--digest", required=True, help="feedback digest returned by check-pr")
        if name in {"approve", "reject"}:
            command.add_argument("--digest", required=True, help="review fingerprint shown by the task")
            command.add_argument("--note", default="")
        if name == "trace":
            command.add_argument("--summary", action="store_true", help="include phase timings alongside spans")
            command.add_argument("--state", type=Path, help="inspect an evaluation's existing state_file")
    commands.add_parser("list")
    serve = commands.add_parser("serve", help="open the loopback review console")
    serve.add_argument("--port", type=int, default=18765)
    worker = commands.add_parser("worker", help="process persistent queued jobs")
    worker.add_argument("--once", action="store_true")
    for cmd in (serve, worker):
        cmd.add_argument("--workers", type=int, default=2)
        cmd.add_argument("--timeout", type=int, default=600)
        cmd.add_argument("--watch-pr", action="store_true", help="poll published draft PRs every two minutes")
        cmd.add_argument("--auto-repair", action="store_true",
                         help="queue one unapproved correction for actionable PR feedback (requires --watch-pr)")
    hook = commands.add_parser("webhook", help="isolated, signed GitHub issue label receiver")
    hook.add_argument("--port", type=int, default=18767)
    hook.add_argument("--sender", action="append", required=True)
    find = commands.add_parser("search", help="read-only search of committed Python code")
    find.add_argument("query")
    commands.add_parser("mcp", help="serve the read-only search tool over MCP stdio")
    harness = commands.add_parser("eval", help="run the synthetic Issue-level golden cases")
    harness.add_argument("--k", type=int, default=2)
    harness.add_argument("--planner", choices=("fixture", "deepseek"), default="fixture")
    harness.add_argument("--split", choices=("all", "dev", "holdout"), default="all")
    harness.add_argument("--jobs", type=int, default=1)
    harness.add_argument("--case", action="append", default=[])
    harness.add_argument("--report", type=Path, default=Path(".state/eval-report.json"))
    harness.add_argument("--compare", type=Path, help="prior JSON report with the same planner and case selection")
    harness.add_argument("--input-usd-per-million", type=float)
    harness.add_argument("--output-usd-per-million", type=float)
    experiment = commands.add_parser("experiment", help="repeat the bounded duplicate-candidate ablation")
    experiment.add_argument("--k", type=int, default=2)
    experiment.add_argument("--report", type=Path, default=Path(".state/loop-experiment.json"))
    history = commands.add_parser("history", help="compare fixed and adaptive repair on public historical bugs")
    history.add_argument("--case", action="append", default=[])
    history.add_argument("--jobs", type=int, default=2)
    history.add_argument("--split", choices=("dev", "holdout", "context-holdout", "public", "all"), default="dev")
    history.add_argument("--k", type=int, default=1, help="paired trials per case")
    history.add_argument("--compare-context", action="store_true", help="compare context strategies with adaptive planning in both arms")
    history.add_argument("--baseline-context", choices=("window", "ast", "focused-ast"), default="window")
    history.add_argument("--candidate-context", choices=("ast", "focused-ast", "linked-ast"), default="focused-ast")
    history.add_argument("--fixed-followup", action="store_true",
                         help="use the same first-attempt search query in both context holdout strategies")
    history.add_argument("--min-resolved", type=int, default=1, help="minimum passing trials in the candidate arm")
    history.add_argument("--verify-only", action="store_true", help="check the upstream red/green controls")
    history.add_argument("--public-report", action="store_true",
                         help="omit machine paths, trace IDs, image IDs and raw errors from the JSON report")
    history.add_argument("--model-preflight", action="store_true", help="verify live model access before running repair trials")
    history.add_argument("--report", type=Path, default=Path(".state/history-report.json"))
    score = commands.add_parser("score", help="recompute paired outcomes and costs offline")
    score.add_argument("source", type=Path)
    score.add_argument("--report", type=Path, default=Path(".state/paired-score.json"))
    for cmd in (history, score):
        cmd.add_argument("--input-usd-per-million", type=float)
        cmd.add_argument("--output-usd-per-million", type=float)
    sessions = commands.add_parser("compare-mcp", help="compare fresh versus reused MCP sessions")
    sessions.add_argument("queries", nargs="+")
    sessions.add_argument("--pairs", type=int, default=5)
    sessions.add_argument("--report", type=Path, default=Path(".state/mcp-comparison.json"))
    return root


def run_eval(args):
    if not 1 <= args.k <= 10 or not 1 <= args.jobs <= 4:
        raise AgentError("k must be 1–10 and jobs 1–4")
    previous = json.loads(args.compare.read_text(encoding="utf-8")) if args.compare else None
    if previous and previous.get("schema_version") != 2:
        raise AgentError("baseline report uses a different metric schema")
    report = evaluate(
        Path(".state/evals"), args.k, planner=args.planner, case_names=args.case, split=args.split, jobs=args.jobs,
        prices=(args.input_usd_per_million, args.output_usd_per_million),
        progress=lambda name, n, k: print(f"{name}: {n}/{k}", file=sys.stderr, flush=True),
    )
    if previous:
        names = {row["case"] for row in report["trials"]}
        if (previous["planner"] != report["planner"]
                or names != {row["case"] for row in previous["trials"]}
                or previous["metrics"]["k"] != args.k or previous["jobs"] != args.jobs):
            raise AgentError("baseline must use the same planner, case set, k and jobs")
        report["delta"] = {
            key: val - previous["metrics"][key] for key, val in report["metrics"].items()
            if key not in {"cases", "trials", "k", "expected_failures"}
            and val is not None and previous["metrics"].get(key) is not None
        }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")
    print_json({"report": str(args.report.resolve()), **report["metrics"], "delta": report.get("delta")})
    return 0 if all(row["passed"] for row in report["trials"]) else 1


def execute(args):
    if args.action in {"serve", "worker"} and args.auto_repair and not args.watch_pr:
        raise AgentError("--auto-repair requires --watch-pr")
    if args.action == "trace" and args.state:
        if not args.state.is_file():
            raise AgentError("trace database does not exist")
        replay(Store(args.state).trace(args.id), args.summary)
        return 0
    if args.action == "eval":
        return run_eval(args)
    if args.action in {"history", "score"}:
        from .scorecard import score_report, validate_prices

        prices = (args.input_usd_per_million, args.output_usd_per_million)
        validate_prices(prices)
        if args.action == "score":
            if args.report.resolve() == args.source.resolve():
                raise AgentError("choose a different output path to preserve the original report")
            result = score_report(json.loads(args.source.read_text(encoding="utf-8")), prices)
            write_report(args.report, result)
            print_json({"report": str(args.report), "deltas": {
                name: run["delta"] for name, run in result["runs"].items()}})
            return 0
    if args.action == "history":
        from .adapters import check_deepseek_availability
        from .history import public_report, replay_history, select_cases
        from .scorecard import gate_history

        if not 1 <= args.jobs <= 4 or not 1 <= args.k <= 10 or args.min_resolved < 0:
            raise AgentError("history requires 1–4 jobs, 1–10 pairs and a nonnegative minimum")
        cases = [case.name for case in select_cases(args.split, args.case)]
        modes = (args.baseline_context, args.candidate_context) if args.compare_context else ("fixed", "adaptive")
        preflight = None
        if args.model_preflight and not args.verify_only:
            preflight = check_deepseek_availability(Profile.model)
            if preflight["status"] == "failed":
                write_report(args.report, {
                    "schema_version": 2, "model": Profile.model, "split": args.split, "k": args.k,
                    "eligible": 0, "cases": [], "modes": {}, "model_preflight": preflight,
                    "gate": {"controls_valid": None, "min_resolved": args.min_resolved, "passed": False},
                })
                print(f"DeepSeek preflight failed ({preflight['reason']}): {json.dumps(preflight)}", file=sys.stderr)
                return 1
        report = replay_history(Path(".state/history"), args.case, args.jobs, args.verify_only,
                                lambda name, status: print(f"{name}: {status}", file=sys.stderr, flush=True),
                                split=args.split, k=args.k, compare_context=args.compare_context,
                                baseline_context=args.baseline_context, candidate_context=args.candidate_context,
                                fixed_followup=args.fixed_followup)
        if preflight is not None:
            report["model_preflight"] = preflight
        report["gate"] = gate_history(report, cases=cases, modes=modes, repeats=args.k, prices=prices,
                                      minimum=None if args.verify_only else args.min_resolved)
        write_report(args.report, public_report(report) if args.public_report else report)
        print_json({"report": str(args.report), "eligible": report["eligible"],
                    "modes": report["modes"], "gate": report["gate"]})
        return 0 if report["gate"]["passed"] else 1
    if args.action == "experiment":
        if not 1 <= args.k <= 10:
            raise AgentError("k must be 1–10")
        report = loop_experiment(
            Path(".state/experiments"), args.k,
            progress=lambda name, n, k: print(f"{name}: {n}/{k}", file=sys.stderr, flush=True),
        )
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")
        print_json({"report": str(args.report.resolve()), "delta": report["delta"]})
        return 0
    if args.action == "demo" or args.demo:
        workflow, case = demo_workflow()
        profile = workflow.profile
    else:
        profile = Profile.load(args.config.resolve())
        workflow = None
    if args.action == "compare-mcp":
        from .history import compare_sessions

        if not 1 <= args.pairs <= 10 or not 2 <= len(args.queries) <= 10:
            raise AgentError("provide 2–10 queries and 1–10 paired trials")
        report = compare_sessions(profile, args.queries, args.pairs)
        write_report(args.report, report)
        print_json({"report": str(args.report), "identical_evidence": report["identical_evidence"]})
        return 0
    if args.action == "mcp":
        from .mcp_server import serve
        serve(profile)
        return 0
    if args.action == "search":
        from .mcp_server import MCPRepositorySearch

        base = Repository(profile.repo).resolve(profile.base)
        print_json(MCPRepositorySearch().find(profile, base, args.query))
        return 0
    workflow = workflow or Workflow(profile)
    if args.action == "demo":
        task = workflow.submit(case.issue(), target="demo")
        print_json(description(workflow.resume(task["id"])))
    elif args.action == "run":
        if args.demo:
            raise AgentError("use the demo command for the synthetic repository")
        spec = None
        if args.repro:
            from .reproduction import LIMIT, validate

            with args.repro.open("rb") as handle:
                raw = handle.read(LIMIT + 1)
            if len(raw) > LIMIT:
                raise AgentError("reproduction file is too large")
            spec = validate(json.loads(raw))
        if args.issue:
            task = workflow.submit_github(args.issue, repro=spec, enqueue=args.enqueue)
        else:
            with args.file.open("rb") as handle:
                raw = handle.read(80_001)
            if len(raw) > 80_000:
                raise AgentError("local Issue file is too large")
            task = workflow.submit(json.loads(raw), repro=spec, enqueue=args.enqueue)
        print_json(description(task if args.enqueue else workflow.resume(task["id"])))
    elif args.action == "answer":
        workflow.answer(args.id, args.question_id, args.answer, reviewer())
        print_json(description(workflow.resume(args.id)))
    elif args.action == "cancel":
        print_json(description(workflow.cancel(args.id, reviewer())))
    elif args.action == "worker":
        from .service import Worker, poll_prs

        worker = Worker(workflow, args.workers, args.timeout)
        if args.once:
            if args.watch_pr:
                poll_prs(workflow, auto_repair=args.auto_repair)
            print_json({"claimed": worker.once()})
        else:
            with worker.running(watch=args.watch_pr, auto_repair=args.auto_repair):
                while True:
                    time.sleep(10)
    elif args.action == "webhook":
        from .service import webhook_server

        with webhook_server(workflow, args.port, os.getenv("ISSUE_AGENT_WEBHOOK_SECRET"), args.sender) as server:
            server.serve_forever()
    elif args.action == "list":
        print_json([description(task) for task in workflow.store.list()])
    elif args.action == "show":
        print_json(workflow.store.get(args.id))
    elif args.action == "trace":
        replay(workflow.store.trace(args.id), args.summary)
    elif args.action == "resume":
        print_json(description(workflow.resume(args.id)))
    elif args.action == "check-pr":
        print_json(workflow.check_pr(args.id))
    elif args.action == "revise":
        print_json(description(workflow.revise(args.id, args.digest)))
    elif args.action == "observe-merge":
        outcome = workflow.observe_merge(args.id)
        print_json(outcome)
        return 2 if outcome["status"] == "failed" else 0
    elif args.action in {"approve", "reject"}:
        task = workflow.decide(args.id, args.action, args.digest, reviewer(), args.note)
        if task["status"] == "approved":
            task = workflow.resume(args.id)
        print_json(description(task))
    elif args.action == "serve":
        from .review_web import serve
        serve(workflow, args.port, workers=args.workers, timeout=args.timeout,
              watch=args.watch_pr, auto_repair=args.auto_repair)
    return 0


def replay(spans, summary):
    print_json({"timing": trace_timing(spans), "spans": spans} if summary else spans)


def write_report(path, report):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")


def main():
    args = parser().parse_args()
    try:
        return execute(args)
    except (AgentError, OSError, ValueError, KeyError, TypeError, ImportError) as exc:
        print(f"issue-agent: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
