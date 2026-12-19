"""LangGraph execution with a checkpoint thread for each locked business task."""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing, nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING, TypedDict

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import Command, interrupt

from .control import ControlStop
from .core import AgentError, Blob

if TYPE_CHECKING:
    from .workflow import Workflow


WORK_STAGES = {"submitted": "locate", "located": "patch", "patched": "test"}
PUBLISHABLE = {"approved", "publishing"}
DECIDED = PUBLISHABLE | {"reviewed", "rejected"}


class GraphState(TypedDict, total=False):
    task_id: str
    phase: str
    next_step: str


@dataclass
class RunContext:
    workflow: Workflow
    task: dict
    allow_publish: bool
    files: dict[str, Blob] | None = None
    paused: bool = False

    def prepare(self):
        if self.files is None:
            self.files = self.workflow.prepare(self.task)
        return self.files

    def run_node(self, operation=None, *args):
        try:
            if operation is not None:
                operation(*args)
        except ControlStop:
            self.paused = True
        return self.next_step()

    def next_step(self):
        status = self.task["status"]
        if self.paused:
            return {"next_step": END}
        if status == "awaiting_input":
            return {"next_step": "clarify"}
        if status == "pending_approval" or status in DECIDED:
            return {"next_step": "review"}
        return {"next_step": WORK_STAGES.get(status, END)}


def prepare(state: GraphState, runtime: Runtime[RunContext]):
    context = runtime.context
    if state["phase"] == "publish":
        return {"next_step": "publish"}

    operation = context.prepare if context.task["status"] in WORK_STAGES else None
    return context.run_node(operation)


def step(status, method):
    def perform(_state: GraphState, runtime: Runtime[RunContext]):
        context = runtime.context

        def operation():
            # Store may have committed the transition before the graph checkpoint.
            if context.task["status"] == status:
                getattr(context.workflow, method)(context.task, context.prepare(), time.monotonic())

        return context.run_node(operation)

    return perform


def clarify(_state: GraphState, runtime: Runtime[RunContext]):
    context = runtime.context
    task = context.task
    if task["status"] == "awaiting_input":
        interrupt({"task_id": task["id"], "question_id": task["question_id"]})
        raise AgentError("answer must be recorded before resuming the task")
    # A committed answer may precede the interrupt checkpoint.
    return context.next_step()


def review(_state: GraphState, runtime: Runtime[RunContext]):
    task = runtime.context.task
    if task["status"] == "pending_approval" or task["status"] in DECIDED:
        submitted = interrupt({"task_id": task["id"], "review_digest": task["review_digest"]})
        # The checkpoint signals readiness only. The locked, validated approval lives in Store.
        receipt = task.get("approval", {})
        if (task["status"] not in DECIDED or submitted != receipt.get("decision")
                or receipt.get("digest") != task["review_digest"]):
            raise AgentError("graph resume requires a recorded decision on this exact candidate")
    return {"next_step": END}


def publish(_state: GraphState, runtime: Runtime[RunContext]):
    context = runtime.context
    if context.allow_publish and context.task["status"] in PUBLISHABLE:
        context.run_node(context.workflow.publish, context.task)
    return {"next_step": END}


def compile_graph(connection):
    serde = JsonPlusSerializer(allowed_json_modules=(), allowed_msgpack_modules=[("langgraph.types", "Interrupt")])
    graph = StateGraph(GraphState, context_schema=RunContext)
    graph.add_node("prepare", prepare)
    for status, method in WORK_STAGES.items():
        graph.add_node(method, step(status, method))
    graph.add_node("review", review)
    graph.add_node("clarify", clarify)
    graph.add_node("publish", publish)
    graph.add_edge(START, "prepare")
    routes = [*WORK_STAGES.values(), "clarify", "review", END]
    graph.add_conditional_edges("prepare", read_next, [*routes, "publish"])
    for name in (*WORK_STAGES.values(), "clarify"):
        graph.add_conditional_edges(name, read_next, routes)
    graph.add_edge("review", END)
    graph.add_edge("publish", END)
    return graph.compile(checkpointer=SqliteSaver(connection, serde=serde))


def read_next(state: GraphState):
    return state["next_step"]


def advance(workflow, task, *, allow_publish):
    """Resume a stored node or bootstrap tasks created before graph checkpoints existed."""
    config = {"configurable": {"thread_id": task["id"]}, "recursion_limit": 32}
    scope = getattr(workflow.searcher, "scope", None)
    search_context = scope(workflow.profile, task["base_sha"]) if scope and task["status"] in WORK_STAGES else nullcontext()
    # Enter in the calling context so LangGraph's worker threads share the scoped MCP session.
    with closing(sqlite3.connect(workflow.store.path, timeout=10, check_same_thread=False)) as database, search_context:
        graph = compile_graph(database)
        context = RunContext(workflow, task, allow_publish)

        def run(source):
            graph.invoke(source, config, context=context, durability="sync")

        snapshot = graph.get_state(config)
        if snapshot.next and not snapshot.interrupts:
            run(None)
        elif not snapshot.next and (
            task["status"] in WORK_STAGES or task["status"] in {"pending_approval", "awaiting_input"}
            or (task["status"] in DECIDED and task.get("approval") and not snapshot.values)
        ):
            run({"task_id": task["id"], "phase": "work"})
        if context.paused:
            return

        snapshot = graph.get_state(config)
        if snapshot.interrupts and task["status"] in WORK_STAGES:
            if len(snapshot.interrupts) != 1 or not task.get("answers"):
                raise AgentError("missing clarification receipt")
            pending = snapshot.interrupts[0]
            answer_id = task["answers"][-1]["id"]
            if pending.value != {"task_id": task["id"], "question_id": answer_id}:
                raise AgentError("clarification changed before resume")
            run(Command(resume={pending.id: answer_id}))
            snapshot = graph.get_state(config)
        if snapshot.interrupts and task["status"] in DECIDED:
            if len(snapshot.interrupts) != 1:
                raise AgentError("task has ambiguous graph interrupts")
            pending = snapshot.interrupts[0]
            if pending.value != {"task_id": task["id"], "review_digest": task["review_digest"]}:
                raise AgentError("graph interrupt does not match the approval fingerprint")
            run(Command(resume={pending.id: task["approval"]["decision"]}))

        if allow_publish and task["status"] in PUBLISHABLE:
            run({"task_id": task["id"], "phase": "publish"})
