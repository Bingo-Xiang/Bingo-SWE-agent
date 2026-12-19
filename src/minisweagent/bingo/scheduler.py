"""Run-local DAG. Only the supervisor may add leaves or accept their results."""

import json
import logging
import sqlite3
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from threading import BoundedSemaphore, Condition, Thread
from uuid import uuid4

from minisweagent.bingo.checkpoint import LeaseLost, RunStore
from minisweagent.bingo.delegation import (
    DelegateRequest,
    MultiAgentConfig,
    Replan,
    Review,
    TaskResult,
    snapshot,
    version,
)
from minisweagent.bingo.planning import draft
from minisweagent.bingo.worker import WorkerHandle
from minisweagent.bingo.workspace import Workspace, oid

_CAPACITY = BoundedSemaphore(4)
ACTIVE = {"waiting", "queued", "running"}
FAILED = {"cancelled", "failed", "timed_out", "stale", "rejected", "blocked", "retired"}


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
    consumed: dict[str, str] = field(default_factory=dict)
    reusable: bool = False

    @property
    def output_version(self) -> str:
        return version(self.result) if self.result else ""

    def reset_attempt(self) -> None:
        self.attempt_id += 1
        self.agent_id = None
        self.result = self.artifact = None
        self.input_version = ""
        self.consumed = {}
        self.usage = {}
        self.reusable = False

    def inbox(self, run_id: str) -> list[dict]:
        return [
            dict(
                run_id=run_id,
                sender_task_id=k,
                task_id=self.task_id,
                correlation_id=self.request.request_id,
                artifact_version=v,
                message_id=version(dict(run=run_id, source=k, target=self.task_id, artifact=v)),
            )
            for k, v in self.consumed.items()
        ]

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
            "output_version": self.output_version,
            "consumed": self.consumed.copy(),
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
        self.run_id = config.resume_id or uuid4().hex
        self.events = self.root / ".bingo" / "runs" / self.run_id / "events.jsonl"
        if not self.events.resolve().is_relative_to(self.root):
            raise ValueError("Invalid event directory")
        if not config.resume_id:
            self.events.parent.mkdir(parents=True)
        self.tasks: dict[str, Task] = {}
        self.workspace: Workspace | None = None
        self.requests: dict[str, Task] = {}
        self.original: dict[str, str] = {}
        self.changes: dict[str, dict] = {}
        self.graph_version = 0
        self.no_progress = 0
        self.accepted_versions: dict[str, str] = {}
        self.effect: dict = {}
        self.condition = Condition()
        self.available = config.calls
        self.cost_limit = cost_limit
        self.spent = 0.0
        duration = min(config.run_seconds, seconds) if seconds else config.run_seconds
        self.expires = time.time() + duration
        self.deadline = time.monotonic() + duration
        self.closed = False
        self.store = None
        if config.checkpoint or config.resume_id:
            self.store = RunStore(self.events.parent, config.lease_seconds, bool(config.resume_id))
            try:
                if self.store.saved:
                    self._restore(self.store.saved)
                self.checkpoint()
            except (ValueError, OSError, KeyError, TypeError, sqlite3.Error):
                self.store.release()
                raise
        self.pool = ThreadPoolExecutor(max_workers=config.workers)
        self.thread = Thread(target=self._monitor, daemon=True)
        self.thread.start()

    def _scope(self) -> str:
        return version(
            dict(
                root=str(self.root),
                run=self.run_id,
                goal=self.goal,
                config=self.config.model_dump(exclude={"resume_id", "checkpoint"}),
                model=self.model.get("model_name"),
                endpoint=self.model.get("model_kwargs", {}).get("api_base"),
                context=self.context,
                cost_limit=self.cost_limit,
            )
        )

    def checkpoint(self) -> None:
        if not self.store:
            return
        rows = []
        for task in self.tasks.values():
            rows.append(
                dict(
                    **task.summary(),
                    request=task.request.model_dump(),
                    files_version=version(task.files),
                    reusable=task.reusable,
                    result=task.result,
                    reserved_cost=task.reserved_cost,
                    unsettled=task.future is not None or task.state == "running",
                )
            )
        self.store.save(
            dict(
                schema=1,
                scope=self._scope(),
                closed=self.closed,
                expires=self.expires,
                available=self.available,
                spent=self.spent,
                graph_version=self.graph_version,
                changes=self.changes,
                original=self.original,
                no_progress=self.no_progress,
                accepted_versions=self.accepted_versions,
                effect=self.effect,
                tasks=rows,
                base=self.workspace.base if self.workspace else None,
            )
        )

    def _restore(self, saved: dict) -> None:
        if saved["schema"] != 1 or saved["scope"] != self._scope():
            raise ValueError("Recovery requires the same workspace, goal, model and policy")
        if saved["effect"]:
            raise ValueError(
                "Apply already attempted. Reconcile the checkout with the integration report before starting a new run."
            )
        self.expires = min(saved["expires"], self.expires)
        self.deadline = time.monotonic() + self.expires - time.time()
        self.ensure_open()
        self.available = saved["available"]
        self.spent = saved["spent"]
        self.graph_version = saved["graph_version"]
        self.changes = saved["changes"]
        self.original = saved["original"]
        self.no_progress = saved["no_progress"]
        self.accepted_versions = saved["accepted_versions"]
        if saved["base"]:
            self.workspace = Workspace(self.root, self.events.parent, self.config, resume_base=saved["base"])
        for row in saved["tasks"]:
            request = DelegateRequest.model_validate(row["request"])
            files = {} if row["state"] == "retired" else self._files(request)
            task = Task(
                request,
                files,
                task_id=row["task_id"],
                state=row["state"],
                attempt_id=row["attempt_id"],
                agent_id=row["agent_id"],
                input_version=row["input_version"],
                reason=row["reason"],
                usage=row["usage"],
                result=row["result"],
                consumed=row["consumed"],
                reusable=row["reusable"],
            )
            if task.output_version != row["output_version"]:
                raise ValueError("Corrupt checkpoint artifact")
            if task.result:
                task.artifact = task.result.get("artifact")
            if row["unsettled"]:
                self.spent += row["reserved_cost"]
            if task.state not in FAILED:
                self._validate_request(request)
                if any(not set(self.tasks[d].files) <= set(files) for d in request.depends_on):
                    raise ValueError("Recovery scope mismatch")
                if task.artifact:
                    head = task.artifact["head_commit"]
                    if not self.workspace or oid(self.workspace.repo, head) != head:
                        raise ValueError("Missing checkpoint commit")
                changed = version(files) != row["files_version"]
                if changed or task.state == "running":
                    task.reset_attempt()
                    task.state = "waiting"
                    task.reason = "Input changed" if changed else "Recovered interrupted attempt"
                elif not self._valid_inputs(task):
                    task.reusable = task.state == "accepted" or task.reusable
                    if not task.reusable:
                        task.reset_attempt()
                    task.state = "waiting"
            self.tasks[task.task_id] = self.requests[request.request_id] = task

    def _change(self, task: Task, state: str, reason: str = "") -> None:
        previous = task.state
        task.state, task.reason = state, reason
        event = {
            **task.summary(),
            "run_id": self.run_id,
            "parent_task_id": "root",
            "previous": previous,
            "graph_version": self.graph_version,
            "time": time.time(),
            "elapsed": time.monotonic() - task.created,
            "role": task.request.role.name
            if task.request.role
            else ("editor-v1" if task.request.write_paths else "reader-v1"),
            "head_commit": task.artifact["head_commit"] if task.artifact else None,
        }
        self.checkpoint()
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
        return snapshot(
            self.root,
            self.roots,
            request.read_paths,
            create=tuple(request.create_paths),
            development=self.config.development,
        )

    def ensure_open(self) -> None:
        if self.closed or time.monotonic() >= self.deadline:
            raise ValueError("Run closed or deadline exceeded")
        if self.store:
            self.store.check()

    def submit(self, request: DelegateRequest) -> dict:
        with self.condition:
            self.ensure_open()
            if existing := self.requests.get(request.request_id):
                if self.original[request.request_id] != version(request.model_dump()):
                    raise ValueError("REQUEST_CONFLICT")
                return existing.summary()
            change = Replan(
                change_id=uuid4().hex, graph_version=self.graph_version, operation="add", additions=[request]
            )
            self._publish(change, initial=True)
            return self.requests[request.request_id].summary()

    def replan(self, change: Replan) -> dict:
        with self.condition:
            self.ensure_open()
            if previous := self.changes.get(change.change_id):
                if previous["digest"] != version(change.model_dump()):
                    raise ValueError("CHANGE_CONFLICT")
                return previous.copy()
            if change.graph_version != self.graph_version:
                raise ValueError("STALE_GRAPH")
            if len(self.changes) >= self.config.max_replans or self.no_progress >= self.config.max_no_progress:
                raise ValueError("REPLAN_LIMIT")
            return self._publish(change, initial=False)

    def _validate_request(self, request: DelegateRequest) -> None:
        editing = bool(request.write_paths)
        if (request.create_paths or request.peers) and (not self.config.development or not editing or request.role):
            raise ValueError("Creation and peer channels require a development editor")
        if not set(request.create_paths) <= set(request.write_paths):
            raise ValueError("New paths must be writable")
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
        if role := request.role:
            allowed = {"read_file", "submit_result"} | ({"replace_text"} if editing else set())
            if set(role.tools) != allowed or len(role.tools) != len(allowed) or request.budget.calls > role.max_calls:
                raise ValueError("Invalid role tools or budget")
        if editing:
            if self.workspace is None:
                self.workspace = Workspace(self.root, self.events.parent, self.config)
            self.workspace.require_clean()
            self.workspace.authorize(request.write_paths, request.create_paths)
            if not (set(request.read_paths) - set(request.create_paths)).issubset(self.workspace.tracked):
                raise ValueError("Editor inputs must be tracked")

    def _publish(self, change: Replan, initial: bool) -> dict:
        if self.effect:
            raise ValueError("Application already started")
        if len(self.tasks) + len(change.additions) > self.config.max_tasks:
            raise ValueError("TASK_LIMIT")
        ids = [req.request_id for req in change.additions]
        if len(set(ids)) != len(ids) or self.requests.keys() & set(ids):
            raise ValueError("REQUEST_CONFLICT")
        plan = draft({k: t.request for k, t in self.tasks.items() if t.state != "retired"}, change)
        candidates = {}
        for key, req in plan.nodes.items():
            if key not in plan.affected:
                candidates[key] = self.tasks[key]
                continue
            self._validate_request(req)
            if any(not set(plan.nodes[d].read_paths) <= set(req.read_paths) for d in req.depends_on):
                raise ValueError("Dependency evidence outside requested scope")
            candidates[key] = Task(req, self._files(req), task_id=key)
        if self.workspace:
            for key in plan.affected:
                self._check_overlap(candidates[key], candidates)
        self.ensure_open()
        for key in plan.retired:
            task = self.tasks[key]
            if task.handle:
                task.handle.stop()
            task.state = "retired"
        for key in plan.affected - set(plan.added):
            old = self.tasks[key]
            if old.handle:
                old.handle.stop()
            old.reusable = old.state == "accepted" and key not in change.targets
            old.request = candidates[key].request
            old.files = candidates[key].files
            if not old.reusable:
                old.reset_attempt()
            old.state = "waiting"
            candidates[key] = old
        self.tasks = {**{k: t for k, t in self.tasks.items() if t.state == "retired"}, **candidates}
        for key in plan.added:
            task = self.tasks[key]
            self.requests[task.request.request_id] = task
            self.original[task.request.request_id] = version(task.request.model_dump())
        self.graph_version += 1
        report = dict(
            graph_version=self.graph_version,
            added=plan.added,
            retired=sorted(plan.retired),
            affected=sorted(plan.affected),
            digest=version(change.model_dump()),
        )
        if not initial:
            self.changes[change.change_id] = report
            self.no_progress += 1
        if self.workspace:
            self.workspace.verified = None
        # The graph, retired execution rights and deduplication keys are one checkpoint.
        self.checkpoint()
        for key in plan.retired:
            self._change(self.tasks[key], "retired", "Replaced by replan")
        for key in plan.nodes:
            if key in plan.affected:
                task = self.tasks[key]
                self._change(task, "waiting")
                self._ready(task)
        return report.copy()

    def _check_overlap(self, task: Task, candidates: dict | None = None) -> None:
        index = self.workspace.index
        reads = index.reads(task.request.read_paths)
        writes = set(task.request.write_paths)
        for other in (self.tasks if candidates is None else candidates).values():
            if other is task or other.state in FAILED or (other.state == "accepted" and not other.request.write_paths):
                continue
            if writes & index.reads(other.request.read_paths) or set(other.request.write_paths) & reads:
                raise ValueError(f"Read/write dependency with {other.task_id}. Split into separate batches.")

    def _ready(self, task: Task) -> None:
        if task.future:
            return
        deps = [self.tasks[k] for k in task.request.depends_on]
        if any(d.state in FAILED for d in deps):
            self._change(task, "blocked", "Dependency failed")
            return
        if not all(d.state == "accepted" for d in deps):
            return
        if any(task.files[k] != v for d in deps for k, v in d.files.items()):
            self._change(task, "stale", "Dependency input changed")
            return
        consumed = {d.task_id: d.output_version for d in deps}
        fingerprint = version(
            dict(
                files=task.files,
                deps=consumed,
                goal=self.goal,
                request=task.request.model_dump(),
                base_commit=self.workspace.base if task.request.write_paths else None,
            )
        )
        if task.reusable:
            if fingerprint == task.input_version:
                task.reusable = False
                self._change(task, "accepted", "Unchanged inputs")
                return
            task.reset_attempt()
        task.consumed = consumed
        task.input_version = fingerprint
        if task.request.budget.calls > self.available + sum(
            t.request.budget.calls for t in self.tasks.values() if t.future
        ):
            self._change(task, "failed", "BUDGET_EXHAUSTED")
        else:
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
            "development": self.config.development and bool(task.request.write_paths) and not task.request.role,
            "mailbox": str(self.events.parent / "messages.sqlite3"),
            "identity": task.identity(),
            "files": task.files,
            "model": self.model,
            "context": self.context,
            "calls": calls,
            "cost_limit": task.reserved_cost,
            "task": {
                "objective": self.goal,
                "task_id": task.task_id,
                "request_id": task.request.request_id,
                "peers": task.request.peers,
                "create_paths": task.request.create_paths,
                "graph_version": self.graph_version,
                "inbox": task.inbox(self.run_id),
                "role": task.request.role.model_dump() if task.request.role else None,
                "goal": task.request.goal,
                "files": list(task.files),
                "write_paths": task.request.write_paths,
                "acceptance": task.request.acceptance,
                "dependencies": {k: self.tasks[k].result for k in task.request.depends_on},
            },
        }
        try:
            self._change(task, "running")
            if task.request.write_paths:
                versions = task.consumed.copy()
                task.future = self.pool.submit(self._edit, task.handle, payload, versions)
            else:
                task.future = self.pool.submit(task.handle.run, payload)
        except RuntimeError:
            _CAPACITY.release()
            self.available += calls
            task.handle = None
            self._change(task, "failed", "Worker creation failed")
            return
        except (ValueError, sqlite3.Error):
            _CAPACITY.release()
            raise

    def _edit(self, handle: WorkerHandle, payload: dict, versions: dict) -> dict:
        label = "edit-" + payload["identity"]["agent_id"][:12]
        response = {"calls": 0, "cost": 0}
        try:
            self.workspace.tree(label)
            response = handle.run(payload)
            if response.get("status") == "Submitted" and not handle.stopped:
                response["artifact"] = self.workspace.collect(
                    label,
                    payload["files"],
                    payload["task"]["write_paths"],
                    response["edits"],
                    versions,
                    payload["task"]["create_paths"],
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
        elif (
            any(response.get(k) != v for k, v in task.identity().items())
            or not self._current(task)
            or not self._valid_inputs(task)
        ):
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
            task.result = result.model_dump(exclude_none=True)
            task.artifact = response.get("artifact")
            if task.artifact:
                task.result["artifact"] = task.artifact
            self._change(task, "pending_review")

    def _valid_inputs(self, task: Task) -> bool:
        return all(
            self.tasks[k].state == "accepted" and self.tasks[k].output_version == v for k, v in task.consumed.items()
        )

    def _stop(self, task: Task, state: str) -> None:
        if task.state in ACTIVE or task.state == "pending_review":
            self._change(task, state)
            if task.handle:
                task.handle.stop()

    def _monitor(self) -> None:
        try:
            self._schedule()
        except (LeaseLost, sqlite3.Error):
            logging.getLogger(__name__).error("Checkpoint unavailable. Revoking local workers.")
            with self.condition:
                self.closed = True
                for task in self.tasks.values():
                    if task.handle:
                        task.handle.stop()
                    if task.future:
                        task.future.add_done_callback(lambda _: _CAPACITY.release())
                        task.future = None
                    if task.state in ACTIVE or task.state == "pending_review":
                        task.state = "cancelled"
                self.condition.notify_all()
            self.pool.shutdown()
            if self.store:
                self.store.release()

    def _schedule(self) -> None:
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
                    "inbox": task.inbox(self.run_id),
                    "graph_version": self.graph_version,
                }
            tasks = list(self.tasks.values())
            return dict(
                run_id=self.run_id,
                graph_version=self.graph_version,
                replans=len(self.changes),
                no_progress=self.no_progress,
                calls_available=self.available,
                agents=sum(bool(t.agent_id) for t in tasks),
                running=sum(t.future is not None for t in tasks),
                queued=sum(t.state == "queued" for t in tasks),
                tasks=[
                    dict(
                        task_id=t.task_id,
                        request_id=t.request.request_id,
                        state=t.state,
                        depends_on=t.request.depends_on.copy(),
                    )
                    for t in tasks
                ],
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
            self.ensure_open()
            task = self._get(request.task_id)
            if (
                self.closed
                or time.monotonic() >= self.deadline
                or task.state != "pending_review"
                or request.attempt_id != task.attempt_id
                or request.input_version != task.input_version
            ):
                raise ValueError("Not the current pending attempt")
            if not self._current(task) or not self._valid_inputs(task):
                self._change(task, "stale", "Source changed before acceptance")
            else:
                if request.accept and self.accepted_versions.get(task.task_id) != task.output_version:
                    self.no_progress = 0
                    self.accepted_versions[task.task_id] = task.output_version
                self._change(task, "accepted" if request.accept else "rejected")
            return task.summary()

    def _accepted(self) -> dict:
        self.ensure_open()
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
            self.ensure_open()
            if self.effect:
                if self.store and self.effect["commit"] == commit and self.effect.get("result") and reviewed:
                    return self.effect["result"]
                raise ValueError("Application already attempted")
            accepted = self._accepted()
            if not self.workspace.verified or self.workspace.verified["inputs"] != {
                k: v["head_commit"] for k, v in accepted.items()
            }:
                raise ValueError("Reintegrate current edits before applying")
            if not reviewed or commit != self.workspace.verified["commit"]:
                raise ValueError("Review the verified commit first")
            self.effect = dict(
                commit=commit,
                key=version(dict(run=self.run_id, base=self.workspace.base, tasks=sorted(accepted), action="apply")),
            )
            self.checkpoint()
            result = self.workspace.apply(commit, reviewed)
            self.effect["result"] = result
            self.checkpoint()
            return result

    def retry(self, task_id: str, attempt_id: int) -> dict:
        with self.condition:
            self.ensure_open()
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
                    self.workspace.authorize(task.request.write_paths, task.request.create_paths)
                    self.workspace.verified = None
            task.reset_attempt()
            self._change(task, "waiting")
            self._ready(task)
            return task.summary()

    def cancel(self, task_id: str) -> dict:
        with self.condition:
            self.ensure_open()
            task = self._get(task_id)
            self._stop(task, "cancelled")
            return task.summary()

    def cancel_children(self) -> None:
        with self.condition:
            for task in self.tasks.values():
                self._stop(task, "cancelled")

    def on_exit(self, exc_type, exc_value, traceback) -> None:
        self.close(suspend=bool(self.store and exc_type and not issubclass(exc_type, KeyboardInterrupt)))

    def close(self, *, suspend: bool = False) -> None:
        with self.condition:
            if self.closed:
                return
            store = self.store
            self.closed = True
            if store and not suspend:
                try:
                    self.checkpoint()
                except (LeaseLost, sqlite3.Error):
                    logging.getLogger(__name__).error("Unable to close checkpoint. Shutting down locally.")
            self.store = None
            self.cancel_children()
            self.condition.notify_all()
        self.thread.join()
        self.pool.shutdown()
        if store:
            store.release()
