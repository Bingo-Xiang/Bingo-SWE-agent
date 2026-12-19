"""Run-local DAG. Only the supervisor may add leaves or accept their results."""

import json
import logging
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from threading import BoundedSemaphore, Condition, Thread
from uuid import uuid4

from minisweagent.bingo.delegation import DelegateRequest, MultiAgentConfig, Review, TaskResult, snapshot, version
from minisweagent.bingo.worker import WorkerHandle
from minisweagent.bingo.workspace import Workspace

_CAPACITY = BoundedSemaphore(4)
ACTIVE = {"waiting", "queued", "running"}
FAILED = {"cancelled", "failed", "timed_out", "stale", "rejected", "blocked"}


@dataclass
class Task:
    request: DelegateRequest
    files: dict[str, str]
    task_id: str = field(default_factory=lambda: uuid4().hex)
    state: str = "waiting"
    attempt_id: int = 1
    agent_id: str | None = None
    input_version: str = ""
    reason: str = ""
    result: dict | None = None
    created: float = field(default_factory=time.monotonic)
    started: float = 0
    usage: dict = field(default_factory=dict)
    handle: WorkerHandle | None = None
    future: Future | None = None
    reserved_cost: float = 0
    artifact: dict | None = None

    def identity(self) -> dict:
        return dict(
            task_id=self.task_id, attempt_id=self.attempt_id, agent_id=self.agent_id, input_version=self.input_version
        )

    def summary(self) -> dict:
        return {
            **self.identity(),
            "request_id": self.request.request_id,
            "state": self.state,
            "reason": self.reason,
            "usage": self.usage,
        }


class RunScheduler:
    def __init__(
        self,
        config: MultiAgentConfig,
        root: Path,
        goal: str,
        model: dict,
        context: dict,
        cost_limit: float = 3,
        seconds: float = 0,
    ):
        self.config = config
        self.root = root.resolve(strict=True)
        self.roots = [(self.root / name).resolve() for name in config.read_roots]
        if not all(p.is_relative_to(self.root) for p in self.roots):
            raise ValueError("read_roots must stay inside the workspace")
        self.goal = goal
        self.model = model
        self.context = context
        self.run_id = uuid4().hex
        self.events = self.root / ".bingo" / "runs" / self.run_id / "events.jsonl"
        if not self.events.resolve().is_relative_to(self.root):
            raise ValueError("Invalid event directory")
        self.events.parent.mkdir(parents=True)
        self.tasks: dict[str, Task] = {}
        self.workspace: Workspace | None = None
        self.requests: dict[str, Task] = {}
        self.condition = Condition()
        self.available = config.calls
        self.cost_limit = cost_limit
        self.spent = 0.0
        self.deadline = time.monotonic() + seconds if seconds else float("inf")
        self.closed = False
        self.pool = ThreadPoolExecutor(max_workers=config.workers)
        self.thread = Thread(target=self._monitor, daemon=True)
        self.thread.start()

    def _change(self, task: Task, state: str, reason: str = "") -> None:
        previous = task.state
        task.state, task.reason = state, reason
        event = {
            **task.summary(),
            "run_id": self.run_id,
            "parent_task_id": "root",
            "previous": previous,
            "time": time.time(),
            "elapsed": time.monotonic() - task.created,
            "role": "editor-v1" if task.request.write_paths else "reader-v1",
            "head_commit": task.artifact["head_commit"] if task.artifact else None,
        }
        try:
            with self.events.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(event) + "\n")
        except OSError as error:
            logging.getLogger(__name__).warning("Cannot append delegation event: %s", type(error).__name__)
        self.condition.notify_all()

    def _get(self, task_id: str) -> Task:
        if task_id not in self.tasks:
            raise ValueError("Unknown task in this run")
        return self.tasks[task_id]

    def _files(self, request: DelegateRequest) -> dict:
        return snapshot(self.root, self.roots, request.read_paths)

    def submit(self, request: DelegateRequest) -> dict:
        with self.condition:
            if self.closed or time.monotonic() >= self.deadline:
                raise ValueError("Run closed")
            if existing := self.requests.get(request.request_id):
                if existing.request != request:
                    raise ValueError("REQUEST_CONFLICT")
                return existing.summary()
            if len(self.tasks) >= self.config.max_tasks:
                raise ValueError("TASK_LIMIT")
            editing = bool(request.write_paths)
            if editing:
                if (
                    not self.config.write_roots
                    or "edit_code" not in request.capabilities
                    or not set(request.capabilities) <= {"read_code", "edit_code"}
                    or not set(request.write_paths) <= set(request.read_paths)
                ):
                    raise ValueError("Editing needs edit_code and authorized read/write paths")
            elif set(request.capabilities) != {"read_code"}:
                raise ValueError("Only read_code with no writes is authorized")
            # Edges can only point to earlier leaves in this run, so cycles are impossible.
            for dep in request.depends_on:
                parent = self._get(dep)
                if not set(parent.files).issubset(request.read_paths):
                    raise ValueError("Dependency evidence outside requested scope")
            task = Task(request.model_copy(deep=True), self._files(request))
            if editing:
                if self.workspace is None:
                    self.workspace = Workspace(self.root, self.events.parent, self.config)
                self.workspace.require_clean()
                self.workspace.authorize(request.write_paths)
                if not set(request.read_paths).issubset(self.workspace.tracked):
                    raise ValueError("Editor inputs must be tracked")
            if self.workspace and not self.workspace.applied:
                self._check_overlap(task)
                if editing:
                    self.workspace.verified = None
            self.tasks[task.task_id] = self.requests[request.request_id] = task
            self._change(task, "waiting")
            self._ready(task)
            return task.summary()

    def _check_overlap(self, task: Task) -> None:
        index = self.workspace.index
        reads = index.reads(task.request.read_paths)
        writes = set(task.request.write_paths)
        for other in self.tasks.values():
            if other is task or other.state in FAILED or (other.state == "accepted" and not other.request.write_paths):
                continue
            if writes & index.reads(other.request.read_paths) or set(other.request.write_paths) & reads:
                raise ValueError(f"Read/write dependency with {other.task_id}. Split into separate batches.")

    def _ready(self, task: Task) -> None:
        deps = [self.tasks[key] for key in task.request.depends_on]
        if any(d.state in FAILED for d in deps):
            self._change(task, "blocked", "Dependency failed")
        elif all(d.state == "accepted" for d in deps):
            if any(task.files[k] != v for d in deps for k, v in d.files.items()):
                self._change(task, "stale", "Dependency input changed")
            elif task.request.budget.calls > self.available + sum(
                t.request.budget.calls for t in self.tasks.values() if t.future
            ):
                self._change(task, "failed", "BUDGET_EXHAUSTED")
            else:
                task.input_version = version(
                    {
                        "files": task.files,
                        "deps": [d.result for d in deps],
                        "goal": self.goal,
                        "request": task.request.model_dump(),
                        "base_commit": self.workspace.base if task.request.write_paths else None,
                    }
                )
                self._change(task, "queued")

    def _current(self, task: Task) -> bool:
        try:
            return task.files == self._files(task.request)
        except (OSError, ValueError):
            return False

    def _dispatch(self, task: Task) -> None:
        running = [t for t in self.tasks.values() if t.future]
        if len(running) >= self.config.workers:
            return
        calls = task.request.budget.calls
        remaining = self.cost_limit - self.spent - sum(t.reserved_cost for t in running)
        if calls > self.available or (self.cost_limit and remaining <= 0):
            if not running:
                self._change(task, "failed", "BUDGET_EXHAUSTED")
            return
        if not self._current(task):
            self._change(task, "stale", "Source changed before dispatch")
            return
        if not _CAPACITY.acquire(blocking=False):
            return
        self.available -= calls
        task.reserved_cost = min(self.cost_limit / (self.config.workers + 1), remaining) if self.cost_limit else 0
        task.agent_id = uuid4().hex
        task.started = time.monotonic()
        task.handle = WorkerHandle()
        payload = {
            "identity": task.identity(),
            "files": task.files,
            "model": self.model,
            "context": self.context,
            "calls": calls,
            "cost_limit": task.reserved_cost,
            "task": {
                "objective": self.goal,
                "goal": task.request.goal,
                "files": list(task.files),
                "write_paths": task.request.write_paths,
                "acceptance": task.request.acceptance,
                "dependencies": {k: self.tasks[k].result for k in task.request.depends_on},
            },
        }
        try:
            if task.request.write_paths:
                versions = {k: self.tasks[k].input_version for k in task.request.depends_on}
                task.future = self.pool.submit(self._edit, task.handle, payload, versions)
            else:
                task.future = self.pool.submit(task.handle.run, payload)
        except RuntimeError:
            _CAPACITY.release()
            self.available += calls
            task.handle = None
            self._change(task, "failed", "Worker creation failed")
            return
        self._change(task, "running")

    def _edit(self, handle: WorkerHandle, payload: dict, versions: dict) -> dict:
        label = "edit-" + payload["identity"]["agent_id"][:12]
        response = {"calls": 0, "cost": 0}
        try:
            self.workspace.tree(label)
            response = handle.run(payload)
            if response.get("status") == "Submitted" and not handle.stopped:
                response["artifact"] = self.workspace.collect(
                    label, payload["files"], payload["task"]["write_paths"], response["edits"], versions
                )
        except (OSError, ValueError, SyntaxError, RecursionError) as error:
            response.update(status=f"{label}: {error}", **payload["identity"])
        return response

    def _finish(self, task: Task) -> None:
        future = task.future
        task.future = task.handle = None
        _CAPACITY.release()
        response = {"status": "InitializationFailed", "calls": 0, "cost": 0} if future.exception() else future.result()
        reserved = task.request.budget.calls
        calls = response.get("calls", reserved)
        cost = response.get("cost", task.reserved_cost)
        self.available += reserved - calls
        self.spent += cost
        task.usage = dict(calls=calls, cost=cost, tokens=response.get("tokens"), estimated=not bool(response))
        if task.state != "running":
            self._change(task, task.state, task.reason)
            return
        if time.monotonic() >= min(self.deadline, task.started + min(task.request.budget.seconds, self.config.seconds)):
            self._change(task, "timed_out")
            return
        if not response or response.get("status") in {"InitializationFailed", "NotStarted"}:
            self._change(task, "failed", response.get("status", "Worker execution failed"))
        elif any(response.get(k) != v for k, v in task.identity().items()) or not self._current(task):
            self._change(task, "stale", "Attempt or source changed")
        elif response["status"] != "Submitted":
            self._change(task, "failed", response["status"])
        else:
            try:
                result = TaskResult.model_validate(response["result"])
                result.check(task.files | response.get("edits", {}))
            except ValueError:
                self._change(task, "failed", "Invalid evidence")
                return
            task.result = result.model_dump()
            task.artifact = response.get("artifact")
            if task.artifact:
                task.result["artifact"] = task.artifact
            self._change(task, "pending_review")

    def _stop(self, task: Task, state: str) -> None:
        if task.state in ACTIVE or task.state == "pending_review":
            self._change(task, state)
            if task.handle:
                task.handle.stop()

    def _monitor(self) -> None:
        with self.condition:
            while True:
                now = time.monotonic()
                for task in self.tasks.values():
                    if now >= self.deadline:
                        self._stop(task, "timed_out")
                    if task.future:
                        if now - task.started >= min(task.request.budget.seconds, self.config.seconds):
                            self._stop(task, "timed_out")
                        if task.future.done():
                            self._finish(task)
                    if task.state == "waiting":
                        self._ready(task)
                    if task.state == "queued":
                        self._dispatch(task)
                if self.closed and not any(t.future for t in self.tasks.values()):
                    return
                timeout = 0.05 if any(t.future or t.state == "queued" for t in self.tasks.values()) else None
                if timeout is None and now < self.deadline < float("inf"):
                    timeout = self.deadline - now
                self.condition.wait(timeout)

    def status(self, task_id: str | None = None) -> dict:
        with self.condition:
            if task_id:
                task = self._get(task_id)
                return {
                    **task.summary(),
                    "result": task.result if task.state in {"pending_review", "accepted"} else None,
                }
            tasks = list(self.tasks.values())
            return dict(
                run_id=self.run_id,
                calls_available=self.available,
                agents=sum(bool(t.agent_id) for t in tasks),
                running=sum(t.future is not None for t in tasks),
                queued=sum(t.state == "queued" for t in tasks),
                tasks=[dict(task_id=t.task_id, request_id=t.request.request_id, state=t.state) for t in tasks],
            )

    def wait(self, task_id: str | None, seconds: float) -> dict:
        with self.condition:

            def ready() -> bool:
                if task_id:
                    return self._get(task_id).state not in ACTIVE
                return any(t.state == "pending_review" for t in self.tasks.values()) or not any(
                    t.state in ACTIVE for t in self.tasks.values()
                )

            self.condition.wait_for(ready, timeout=min(seconds, max(0, self.deadline - time.monotonic())))
            return self.status(task_id)

    def review(self, request: Review) -> dict:
        with self.condition:
            task = self._get(request.task_id)
            if (
                self.closed
                or time.monotonic() >= self.deadline
                or task.state != "pending_review"
                or request.attempt_id != task.attempt_id
                or request.input_version != task.input_version
            ):
                raise ValueError("Not the current pending attempt")
            if not self._current(task):
                self._change(task, "stale", "Source changed before acceptance")
            else:
                self._change(task, "accepted" if request.accept else "rejected")
            return task.summary()

    def _accepted(self) -> dict:
        if not self.workspace or self.closed or time.monotonic() >= self.deadline:
            raise ValueError("No open edit batch")
        if any(t.future or t.state in ACTIVE or t.state == "pending_review" for t in self.tasks.values()):
            raise ValueError("Finish reviewing tasks first")
        accepted = {t.task_id: t.artifact for t in self.tasks.values() if t.artifact and t.state == "accepted"}
        if not accepted:
            raise ValueError("No accepted edits")
        if any(not self._current(self.tasks[key]) for key in accepted):
            raise ValueError("Editor inputs changed")
        return accepted

    def integrate(self) -> dict:
        with self.condition:
            accepted = self._accepted()
            return self.workspace.integrate(accepted)

    def apply(self, commit: str, reviewed: bool) -> dict:
        with self.condition:
            accepted = self._accepted()
            if not self.workspace.verified or self.workspace.verified["inputs"] != {
                k: v["head_commit"] for k, v in accepted.items()
            }:
                raise ValueError("Reintegrate current edits before applying")
            return self.workspace.apply(commit, reviewed)

    def retry(self, task_id: str, attempt_id: int) -> dict:
        with self.condition:
            task = self._get(task_id)
            if (
                self.closed
                or time.monotonic() >= self.deadline
                or task.future is not None
                or task.state not in {"failed", "timed_out"}
                or task.attempt_id != attempt_id
                or attempt_id != 1
                or not self._current(task)
            ):
                raise ValueError("Attempt not eligible for retry")
            if self.workspace:
                self._check_overlap(task)
                if task.request.write_paths:
                    self.workspace.require_clean()
                    self.workspace.authorize(task.request.write_paths)
                    self.workspace.verified = None
            task.attempt_id += 1
            task.agent_id = None
            task.usage = {}
            self._change(task, "waiting")
            self._ready(task)
            return task.summary()

    def cancel(self, task_id: str) -> dict:
        with self.condition:
            task = self._get(task_id)
            self._stop(task, "cancelled")
            return task.summary()

    def cancel_children(self) -> None:
        with self.condition:
            for task in self.tasks.values():
                self._stop(task, "cancelled")

    def close(self) -> None:
        with self.condition:
            self.closed = True
            self.cancel_children()
            self.condition.notify_all()
        self.thread.join()
        self.pool.shutdown()
