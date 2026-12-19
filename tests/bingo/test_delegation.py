import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from typer.testing import CliRunner

from minisweagent.bingo.checkpoint import LeaseLost, RunStore
from minisweagent.bingo.delegation import DelegateRequest, MultiAgentConfig, Replan, Review, snapshot
from minisweagent.bingo.scheduler import RunScheduler
from minisweagent.bingo.worker import ReadOnlyEnvironment
from minisweagent.bingo.workspace import Workspace, git, oid
from minisweagent.run.bingo import app


def request(key, **kwargs):
    return DelegateRequest(request_id=key, goal=key, acceptance=["cite source"], read_paths=["a.py"], **kwargs)


def test_reader_rejects_writes_escape_and_fabricated_evidence(tmp_path):
    (tmp_path / "a.py").write_text("line", encoding="utf-8")
    reader = ReadOnlyEnvironment(snapshot(tmp_path, [tmp_path], ["a.py"]))
    for name in ("../a.py", ".git/test.py", "secrets.txt", "a.py:stream", "/a.py"):
        with pytest.raises(ValueError):
            snapshot(tmp_path, [tmp_path], [name])
    for action in [
        {"command": "echo unsafe"},
        {"name": "browser"},
        {"name": "read_file", "arguments": {"path": "b.py"}},
        {"name": "submit_result", "arguments": {"summary": "fake", "evidence": [{"path": "a.py", "line": 1}]}},
    ]:
        with pytest.raises(ValueError):
            reader.execute(action)


def test_dedup_queue_timeout_and_cancel(tmp_path):
    (tmp_path / "a.py").write_text("x", encoding="utf-8")
    config = MultiAgentConfig(workers=1, calls=8)
    with closing(RunScheduler(config, tmp_path, "goal", {}, {})) as run:
        req = request("first", budget={"seconds": 0.05})
        with ThreadPoolExecutor(4) as pool:
            ids = {item["task_id"] for item in pool.map(run.submit, [req] * 8)}
        assert len(ids) == 1
        with pytest.raises(ValueError, match="CONFLICT"):
            run.submit(request("first"))
        for invalid in [
            request("x", write_paths=["a.py"]),
            request("y", capabilities=["edit"]),
            request("z", depends_on=["root"]),
        ]:
            with pytest.raises(ValueError):
                run.submit(invalid)
        second = run.submit(request("second"))["task_id"]
        assert run.wait(ids.pop(), 10)["state"] == "timed_out"
        with run.condition:
            assert run.condition.wait_for(lambda: run.status(second)["state"] == "running", 10)
        assert run.cancel(second)["state"] == "cancelled"
        assert run.cancel(second)["state"] == "cancelled"
    assert run.status()["running"] == 0
    assert run.status(second)["result"] is None
    with pytest.raises(ValueError, match="closed"):
        run.submit(request("late"))


class Provider(BaseHTTPRequestHandler):
    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        messages = payload["messages"]
        tools = {tool["function"]["name"] for tool in payload["tools"]}
        seen = [m for m in messages if m["role"] == "tool"]
        if "plan_project" in tools:
            name = "plan_project"
            args = {
                "stack": ["Python"],
                "rationale": "No external dependencies",
                "decisions": ["Keep pure functions"],
                "rounds": [
                    {
                        "tasks": [
                            {
                                "key": key,
                                "goal": "create module",
                                "write": ["app/" + key + ".py"],
                                "acceptance": ["valid"],
                            }
                            for key in ["a", "b"]
                        ]
                    },
                    {
                        "tasks": [
                            {
                                "key": "main",
                                "goal": "connect functions",
                                "read": ["app/a.py", "app/b.py"],
                                "write": ["app/main.py"],
                                "acceptance": ["import both"],
                            }
                        ]
                    },
                ],
            }
            goal = json.loads(messages[1]["content"])["goal"]
            feedback = messages[-1]["content"] if len(messages) > 2 else ""
            if goal == "invalid" or (goal == "correct" and "rounds.0.tasks.0.key" not in feedback):
                args["rounds"][0]["tasks"][0]["key"] = "invalid key"
                args["fixture-only"] = "private"
            elif goal == "conflict" and "Overlapping task scopes" not in feedback:
                args["rounds"][0]["tasks"][0]["write"] = ["app/b.py"]
        elif "review_round" in tools:
            assert "diff --git" in json.loads(messages[1]["content"])["patch"]
            name, args = "review_round", {"accepted": True, "feedback": "ok"}
            if len(messages) == 2:
                del args["accepted"]
        elif "write_file" in tools:
            task = json.loads(messages[1]["content"])
            path = task["write_paths"][0]
            text = "def value(): return 42\n"
            if path == "app/main.py":
                text = "from . import a, b\n" if json.loads(task["objective"])["repair_feedback"] else "def invalid(:\n"
            name, args = [
                ("write_file", {"path": path, "content": text}),
                ("run_tests", {}),
                ("read_file", {"path": path}),
                ("submit_result", {"summary": "changed", "evidence": [{"path": path, "line": 1}]}),
            ][len(seen)]
        elif "integrate_tasks" in tools:
            replies = [json.loads(m["content"].split("\n", 1)[1]) for m in seen]
            step = len(replies)
            if step < 2:
                name, args = "delegate_task", edit(str(step), ["a.py", "b.py"][step]).model_dump()
            elif step in (2, 4):
                name, args = "wait_task", {"task_id": replies[step // 2 - 1]["task_id"], "seconds": 60}
            elif step in (3, 5):
                name, args = "review_task", {k: replies[-1][k] for k in ("task_id", "attempt_id", "input_version")}
                args["accept"] = True
            elif step == 6:
                name, args = "integrate_tasks", {}
            elif step == 7:
                assert replies[-1]["verified"]
                name, args = "apply_integration", {"commit": replies[-1]["commit"], "reviewed": True}
            else:
                name, args = "bash", {"command": "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"}
        elif "delegate_task" in tools:
            if not seen:
                name, args = "delegate_task", request("inspect").model_dump()
            elif len(seen) == 1:
                task = json.loads(seen[-1]["content"].split("\n", 1)[1])
                name, args = "wait_task", {"task_id": task["task_id"], "seconds": 60}
            elif len(seen) == 2:
                task = json.loads(seen[-1]["content"].split("\n", 1)[1])
                assert task["result"]["summary"] == "inspect"
                name, args = (
                    "review_task",
                    dict(
                        task_id=task["task_id"],
                        attempt_id=task["attempt_id"],
                        input_version=task["input_version"],
                        accept=True,
                    ),
                )
            else:
                name, args = "bash", {"command": "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"}
        elif "replace_text" in tools:
            assert tools == {"read_file", "replace_text", "submit_result"}
            task = json.loads(messages[1]["content"])
            path = task["write_paths"][0]
            if len(seen) in (0, 2):
                name, args = "read_file", {"path": path}
            elif len(seen) == 1:
                name, args = "replace_text", {"path": path, "old": "return 1", "new": "return 42"}
            else:
                assert "return 42" in seen[-1]["content"]
                name, args = "submit_result", {"summary": path, "evidence": [{"path": path, "line": 2}]}
        elif "bash" in tools:
            assert tools == {"bash", "web_read", "web_search", "browser"}
            name, args = "bash", {"command": "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"}
        else:
            assert tools == {"read_file", "submit_result"}
            task = json.loads(messages[1]["content"])
            if not seen:
                name, args = "read_file", {"path": "a.py"}
            else:
                assert "line one" in seen[-1]["content"]
                name, args = "submit_result", {"summary": task["goal"], "evidence": [{"path": "a.py", "line": 1}]}
                if task["goal"] == "probe":
                    if "revised" in seen[-1]["content"]:
                        args["summary"] = "updated finding"
                    args["proposal"] = {"operation": "split", "goals": ["one", "two"], "reason": "independent"}
                    assert task["role"]["name"] == "auditor"
                if task["goal"] == "consumer":
                    assert len(task["inbox"]) == len(task["dependencies"]) == 1
                    assert task["inbox"][0]["task_id"] == task["task_id"]
        body = json.dumps(
            {
                "id": "test",
                "model": "gpt-4o-mini",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": f"call_{len(seen)}",
                                    "type": "function",
                                    "function": {"name": name, "arguments": json.dumps(args)},
                                }
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def provider():
    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server, ExitStack() as stack:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        stack.callback(thread.join, 5)
        stack.callback(server.shutdown)
        yield {
            "model_name": "openai/gpt-4o-mini",
            "model_kwargs": {"api_base": f"http://127.0.0.1:{server.server_port}", "api_key": "fixture-only"},
        }


@pytest.mark.parametrize(("enabled", "expected_calls"), [(True, 4), (False, 1)])
def test_cli_delegation_at_one_worker(tmp_path, provider, enabled, expected_calls):
    (tmp_path / "a.py").write_text("line one", encoding="utf-8")
    output = tmp_path / "out.json"
    result = CliRunner().invoke(
        app,
        [
            "run",
            "--yolo",
            "-t",
            "check",
            "-m",
            provider["model_name"],
            *(["-c", "bingo.multi_agent.enabled=true", "-c", "bingo.multi_agent.workers=1"] if enabled else []),
            "-c",
            "environment.environment_class=local",
            "-c",
            f"environment.cwd={tmp_path}",
            "-c",
            "model.model_kwargs=" + json.dumps(provider["model_kwargs"]),
            "-o",
            str(output),
        ],
    )
    assert result.exit_code == 0, (result.output, result.exception)
    assert json.loads(output.read_text(encoding="utf-8"))["info"]["model_stats"]["api_calls"] == expected_calls
    if not enabled:
        assert not (tmp_path / ".bingo" / "runs").exists()
        assert json.loads(output.read_text(encoding="utf-8"))["info"]["exit_status"] == "Submitted"
        return
    events = next(tmp_path.glob(".bingo/runs/*/events.jsonl")).read_text(encoding="utf-8")
    assert json.loads(events.splitlines()[-1])["state"] == "accepted"
    assert "fixture-only" not in events + output.read_text(encoding="utf-8")


def test_dependencies_parallel_isolation_stale_review(tmp_path, provider):
    source = tmp_path / "a.py"
    source.write_text("line one", encoding="utf-8")
    with closing(RunScheduler(MultiAgentConfig(workers=2), tmp_path, "goal", provider, {})) as run:
        a, b = [run.submit(request(key))["task_id"] for key in ("A", "B")]
        c = run.submit(request("C", depends_on=[a]))["task_id"]
        with run.condition:
            assert run.condition.wait_for(lambda: run.status()["running"] == 2, 10)
        first, second = run.wait(a, 60), run.wait(b, 60)
        assert first["agent_id"] != second["agent_id"]
        assert [t["result"]["summary"] for t in (first, second)] == ["A", "B"]
        assert run.status(c)["state"] == "waiting"

        def review(task, attempt):
            return run.review(
                Review(task_id=task["task_id"], attempt_id=attempt, input_version=task["input_version"], accept=True)
            )

        with pytest.raises(ValueError):
            review(first, 0)
        assert review(first, 1)["state"] == "accepted"
        assert run.wait(c, 60)["state"] == "pending_review"
        source.write_text("new", encoding="utf-8")
        assert review(second, 1)["state"] == "stale"


def test_failed_start_reclaims_budget_retry_and_late_review(tmp_path, provider):
    (tmp_path / "a.py").write_text("line one", encoding="utf-8")
    with closing(RunScheduler(MultiAgentConfig(workers=1, calls=4), tmp_path, "goal", {}, {})) as run:
        task = run.submit(request("broken"))["task_id"]
        failed = run.wait(task, 60)
        assert failed["reason"] == "InitializationFailed"
        assert run.status()["calls_available"] == 4
        run.model = provider
        assert run.retry(task, 1)["attempt_id"] == 2
        result = run.wait(task, 60)
        assert result["state"] == "pending_review"
        assert result["agent_id"] != failed["agent_id"]
        with pytest.raises(ValueError):
            run.review(Review(task_id=task, attempt_id=1, input_version=failed["input_version"], accept=True))
        assert run.status(task)["result"]["summary"] == "broken"
        assert run.submit(request("too-many"))["reason"] == "BUDGET_EXHAUSTED"


def test_parent_close_cancels_active_and_waiting(tmp_path):
    (tmp_path / "a.py").write_text("line one", encoding="utf-8")
    run = RunScheduler(MultiAgentConfig(workers=1), tmp_path, "goal", {}, {})
    with closing(run):
        a = run.submit(request("A"))["task_id"]
        b = run.submit(request("B", depends_on=[a]))["task_id"]
        with run.condition:
            assert run.condition.wait_for(lambda: run.status()["running"] == 1, 10)
    assert run.status(a)["state"] == run.status(b)["state"] == "cancelled"
    assert run.status()["running"] == 0


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    git(root, "init", "-q")
    for name in ("a", "b"):
        (root / f"{name}.py").write_text(f"def {name}():\n    return 1\n", encoding="utf-8", newline="\n")
    (root / "test_a.py").write_text("from a import a\n", encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-qm", "base")
    return root


def edit(key, path):
    return DelegateRequest(
        request_id=key,
        goal="return 42",
        acceptance=["42"],
        read_paths=[path],
        write_paths=[path],
        capabilities=["edit_code"],
    )


def test_two_editors_and_verified_apply(repo, provider):
    base = oid(repo)
    with closing(RunScheduler(MultiAgentConfig(write_roots=["."]), repo, "two edits", provider, {})) as run:
        first = run.submit(edit("a", "a.py"))["task_id"]
        second = run.submit(edit("b", "b.py"))["task_id"]
        with run.condition:
            assert run.condition.wait_for(lambda: run.status()["running"] == 2, 10)
        for path in ["a.py", "test_a.py"]:
            with pytest.raises(ValueError, match="dependency"):
                run.submit(edit("conflict", path))
        with pytest.raises(ValueError):
            run.integrate()
        results = [run.wait(key, 90) for key in (first, second)]
        assert [item["state"] for item in results] == ["pending_review"] * 2, results
        artifacts = [item["result"]["artifact"] for item in results]
        assert len({a["worktree"] for a in artifacts}) == 2
        assert "test_a.py" in artifacts[0]["affected"]
        for item in results:
            run.review(Review(task_id=item["task_id"], attempt_id=1, input_version=item["input_version"], accept=True))
        report = run.integrate()
        assert report["verified"] and report["changed"] == ["a.py", "b.py"]
        assert b"return 1" in (repo / "a.py").read_bytes()
        with pytest.raises(ValueError):
            run.apply(base, True)
        with pytest.raises(ValueError):
            run.apply(report["commit"], False)
        run.apply(report["commit"], True)
        assert oid(repo) == base and not git(repo, "diff", "--cached")
        assert all("return 42" in (repo / p).read_text() for p in report["changed"])
        assert Path(report["patch"]).exists()
        with pytest.raises(ValueError):
            run.apply(report["commit"], True)


def test_dirty_workspace_and_scope(repo):
    config = MultiAgentConfig(write_roots=["a.py"])
    (repo / "local.txt").write_text("untracked")
    with closing(RunScheduler(config, repo, "goal", {}, {})) as run:
        with pytest.raises(ValueError, match="dirty"):
            run.submit(edit("a", "a.py"))
        assert (repo / "local.txt").read_text() == "untracked"


def test_worktree_diff_checks_conflict_and_drift(repo):
    directory = repo / ".bingo" / "scratch"
    directory.mkdir(parents=True)
    space = Workspace(repo, directory, MultiAgentConfig(write_roots=["a.py"]))
    with pytest.raises(ValueError):
        space.authorize(["b.py"])
    work = space.tree("first")
    before = {"a.py": (repo / "a.py").read_text()}
    with pytest.raises(SyntaxError):
        space.collect("first", before, ["a.py"], {"a.py": "def ("}, {})
    (work / "b.py").write_text("extra=1\n")
    with pytest.raises(ValueError, match="Unexpected"):
        space.collect("first", before, ["a.py"], {"a.py": "x=2\n"}, {})
    space.tree("other")
    artifact = space.collect("other", before, ["a.py"], {"a.py": "def a(arg): return arg\n"}, {})
    assert artifact["impact"]["a.py"]["interfaces"] == ["a"]
    with pytest.raises(ValueError, match="Conflicting"):
        space.integrate({"left": artifact, "right": artifact})
    assert list(directory.glob("merge-*.json"))
    report = space.integrate({"valid": artifact})
    (repo / "b.py").write_text("user=3\n")
    with pytest.raises(ValueError, match="dirty"):
        space.apply(report["commit"], True)
    assert (repo / "b.py").read_text() == "user=3\n"
    assert (repo / "a.py").read_text() == before["a.py"]


def test_edit_cli(repo, provider):
    result = CliRunner().invoke(
        app,
        [
            "run",
            "--yolo",
            "-m",
            provider["model_name"],
            "-t",
            "edit both",
            "-c",
            "bingo.multi_agent.enabled=true",
            "-c",
            'bingo.multi_agent.write_roots=["."]',
            "-c",
            "environment.environment_class=local",
            "-c",
            f"environment.cwd={repo}",
            "-c",
            "model.model_kwargs=" + json.dumps(provider["model_kwargs"]),
            "-o",
            str(repo / ".bingo" / "out.json"),
        ],
    )
    assert result.exit_code == 0, (result.output, result.exception)
    assert all("return 42" in (repo / p).read_text() for p in ("a.py", "b.py"))
    assert len(list(repo.glob(".bingo/runs/*/edit-*.patch"))) == 2


def test_new_import_and_failed_container_check_block_apply(repo):
    directory = repo / ".bingo" / "checks"
    directory.mkdir(parents=True)
    config = MultiAgentConfig(
        write_roots=["."], check_image="bingo-missing-check-image:unavailable", checks=[["/bin/false"]]
    )
    space = Workspace(repo, directory, config)
    artifacts = {}
    for key, text in (("left", "from b import b\n"), ("right", "def b(): return 42\n")):
        path = "a.py" if key == "left" else "b.py"
        space.tree(key)
        artifacts[key] = space.collect(key, {path: (repo / path).read_text()}, [path], {path: text}, {})
    with pytest.raises(ValueError, match="cross-task"):
        space.integrate(artifacts)
    with pytest.raises(ValueError, match="Integration failed"):
        space.integrate({"right": artifacts["right"]})
    assert space.verified is None
    assert not git(repo, "diff")
    assert len(list(directory.glob("merge-*.json"))) == 2


def accept(run, task_id):
    result = run.wait(task_id, 90)
    assert result["state"] == "pending_review", result
    run.review(
        Review(task_id=task_id, attempt_id=result["attempt_id"], input_version=result["input_version"], accept=True)
    )
    return result


def test_graph_atomic_changes_limits_and_roles(tmp_path):
    (tmp_path / "a.py").write_text("line one")
    with closing(RunScheduler(MultiAgentConfig(max_no_progress=3), tmp_path, "goal", {}, {})) as run, run.condition:
        a = run.submit(request("A"))["task_id"]
        b = run.submit(request("B", depends_on=[a]))["task_id"]
        invalid = Replan(change_id="cycle", graph_version=2, operation="dependencies", targets=[a], depends_on=[b])
        with pytest.raises(ValueError, match="cycle"):
            run.replan(invalid)
        bad = request(
            "privileged",
            role=dict(name="writer", instructions="edit", tools=["read_file", "replace_text", "submit_result"]),
        )
        with pytest.raises(ValueError, match="role"):
            run.replan(
                Replan(change_id="bad", graph_version=2, operation="split", targets=[a], additions=[request("x"), bad])
            )
        assert run.graph_version == 2 and len(run.tasks) == 2
        split = Replan(
            change_id="split", graph_version=2, operation="split", targets=[a], additions=[request("x"), request("y")]
        )
        parts = run.replan(split)
        assert run.replan(split) == parts
        assert run.status(a)["state"] == "retired"
        assert run.tasks[b].request.depends_on == parts["added"]
        with pytest.raises(ValueError, match="STALE_GRAPH"):
            run.replan(invalid)
        merged = run.replan(
            Replan(
                change_id="join", graph_version=3, operation="merge", targets=parts["added"], additions=[request("z")]
            )
        )
        assert run.tasks[b].request.depends_on == merged["added"]
        run.replan(Replan(change_id="unlink", graph_version=4, operation="dependencies", targets=[b]))
        assert run.status(b)["state"] == "queued"
        with pytest.raises(ValueError, match="REPLAN_LIMIT"):
            run.replan(Replan(change_id="loop", graph_version=5, operation="refresh", targets=[b]))


def test_selective_refresh_and_recovery(tmp_path, provider):
    (tmp_path / "a.py").write_text("line one")
    cfg = MultiAgentConfig(checkpoint=True, workers=2)
    run = RunScheduler(cfg, tmp_path, "goal", provider, {})
    resume = cfg.model_copy(update={"resume_id": run.run_id})
    try:
        with pytest.raises(ValueError, match="leased"):
            RunScheduler(resume, tmp_path, "goal", provider, {})
        a = run.submit(
            request("probe", role=dict(name="auditor", instructions="inspect", tools=["read_file", "submit_result"]))
        )["task_id"]
        b = run.submit(request("consumer", depends_on=[a]))["task_id"]
        c = run.submit(request("other"))["task_id"]
        first = accept(run, a)
        assert first["result"]["proposal"]["operation"] == "split"
        original = accept(run, b)
        independent = accept(run, c)
        report = run.replan(Replan(change_id="r", graph_version=3, operation="refresh", targets=[a]))
        assert set(report["affected"]) == {a, b}
        assert accept(run, a)["attempt_id"] == 2
        assert run.wait(b, 10)["state"] == "accepted"
        assert run.status(b)["agent_id"] == original["agent_id"]
        assert run.status(c)["agent_id"] == independent["agent_id"]
    finally:
        run.close(suspend=True)
    assert b"fixture-only" not in (run.events.parent / "scheduler.sqlite3").read_bytes()
    with pytest.raises(ValueError, match="same workspace"):
        RunScheduler(resume, tmp_path, "changed", provider, {})
    with closing(RunScheduler(resume, tmp_path, "goal", provider, {})) as restored:
        assert restored.status(b)["inbox"] == original["inbox"]
        assert restored.status(c)["agent_id"] == independent["agent_id"]
        assert restored.status()["running"] == 0
        assert restored.graph_version == 4
        (tmp_path / "a.py").write_text("line one revised")
        restored.replan(Replan(change_id="changed", graph_version=4, operation="refresh", targets=[a]))
        changed = accept(restored, a)
        result = accept(restored, b)
        assert result["consumed"][a] == changed["output_version"] != first["output_version"]
        assert result["agent_id"] != original["agent_id"] and result["attempt_id"] == 2
        assert restored.status(c)["agent_id"] == independent["agent_id"]
    with pytest.raises(ValueError, match="closed"):
        RunScheduler(resume, tmp_path, "goal", provider, {})


def test_resume_interrupted_worker_and_reject_old_owner(tmp_path, provider):
    (tmp_path / "a.py").write_text("line one")
    cfg = MultiAgentConfig(checkpoint=True, workers=1)
    run = RunScheduler(cfg, tmp_path, "goal", provider, {})
    try:
        task = run.submit(request("A"))["task_id"]
        with run.condition:
            assert run.condition.wait_for(lambda: run.status(task)["state"] == "running", 10)
            old = run.status(task)
    finally:
        run.close(suspend=True)
    with closing(
        RunScheduler(cfg.model_copy(update={"resume_id": run.run_id}), tmp_path, "goal", provider, {})
    ) as recovered:
        result = recovered.wait(task, 60)
        assert result["attempt_id"] == 2 and result["agent_id"] != old["agent_id"]
        with pytest.raises(ValueError, match="current"):
            recovered.review(Review(task_id=task, attempt_id=1, input_version=old["input_version"], accept=True))
        accept(recovered, task)


def test_expired_owner_cannot_overwrite_checkpoint(tmp_path):
    store = RunStore(tmp_path, 3, False)
    try:
        store.save({"closed": False, "state": "first"})
        time.sleep(3.2)
        store.check()
        store.stop.set()
        store.thread.join()
        time.sleep(3.2)
        successor = RunStore(tmp_path, 3, True)
        try:
            assert successor.saved["state"] == "first"
            successor.save({"closed": False, "state": "second"})
            with pytest.raises(LeaseLost):
                store.save({"closed": False, "state": "stale"})
        finally:
            successor.release()
    finally:
        store.release()


def test_concurrent_graph_versions(tmp_path):
    (tmp_path / "a.py").write_text("line one")
    with closing(RunScheduler(MultiAgentConfig(), tmp_path, "goal", {}, {})) as run:

        def publish(key):
            return run.replan(Replan(graph_version=0, change_id=key, operation="add", additions=[request(key)]))

        with ThreadPoolExecutor(2) as pool:
            attempts = [pool.submit(publish, key) for key in ("one", "two")]
        assert sum(a.exception() is None for a in attempts) == 1
        assert [str(a.exception()) for a in attempts if a.exception()] == ["STALE_GRAPH"]
        assert run.graph_version == len(run.tasks) == 1


def test_resume_editor_reverify_and_apply_once(repo, provider):
    cfg = MultiAgentConfig(checkpoint=True, write_roots=["."])
    run = RunScheduler(cfg, repo, "edit", provider, {})
    resume = cfg.model_copy(update={"resume_id": run.run_id})
    try:
        key = run.submit(edit("once", "a.py"))["task_id"]
        accepted = accept(run, key)
        run.integrate()
    finally:
        run.close(suspend=True)
    restored = RunScheduler(resume, repo, "edit", provider, {})
    try:
        assert restored.status(key)["output_version"] == accepted["output_version"]
        assert restored.workspace.verified is None
        commit = restored.integrate()["commit"]
        result = restored.apply(commit, True)
        assert result == restored.apply(commit, True)
        assert (repo / "a.py").read_text().count("return 42") == 1
    finally:
        restored.close(suspend=True)
    with pytest.raises(ValueError, match="Reconcile"):
        RunScheduler(resume, repo, "edit", provider, {})


@pytest.mark.parametrize("goal", ["correct", "conflict"])
def test_plan_corrects_invalid_response(tmp_path, provider, goal):
    from minisweagent.bingo.development import Development

    build = Development(tmp_path, goal, {"model": provider, "agent": {}})
    assert build.plan().rounds[0].tasks[0].key == "a"
    assert build.calls == build.policy.calls - 2
    assert build.spent > 0


@pytest.mark.parametrize(("limit", "attempts"), [(10, 4), (2, 2)])
def test_invalid_plan_stops_without_delivery(tmp_path, provider, limit, attempts):
    from minisweagent.bingo.development import Development

    config = {"model": provider, "agent": {}, "bingo": {"multi_agent": {"calls": limit}}}
    build = Development(tmp_path, "invalid", config)
    with pytest.raises(ValueError, match="rounds.0.tasks.0.key") as failure:
        build.plan()
    assert "fixture-only" not in str(failure.value)
    assert build.calls == limit - attempts
    assert build.spent > 0
    assert not build.project.plan_file.exists()


def test_plan_cli_reports_fields_without_response(tmp_path, provider):
    result = CliRunner().invoke(
        app,
        [
            "develop",
            "--root",
            str(tmp_path),
            "-t",
            "invalid",
            "--plan-only",
            "-m",
            provider["model_name"],
            "-c",
            "model.model_kwargs=" + json.dumps(provider["model_kwargs"]),
        ],
    )
    assert result.exit_code == 2
    assert "plan_project" in result.output and "rounds.0.tasks.0.key" in result.output
    assert "fixture-only" not in result.output and "Traceback" not in result.output


def test_develop_from_empty_and_recall(tmp_path, provider):
    result = CliRunner().invoke(
        app,
        [
            "develop",
            "--root",
            str(tmp_path),
            "-t",
            "write modules",
            "-m",
            provider["model_name"],
            "-c",
            "model.model_kwargs=" + json.dumps(provider["model_kwargs"]),
            "--apply",
        ],
    )
    assert result.exit_code == 0, (result.output, result.exception)
    assert (tmp_path / "app" / "main.py").read_text() == "from . import a, b\n"
    assert not (tmp_path / ".git").exists()
    history = json.loads(next(tmp_path.glob(".bingo/build-*/rounds.json")).read_text())
    assert len(history) == 3 and "failure" in history[1] and history[-1]["attempt"] == 2
    memory = CliRunner().invoke(app, ["memory", "--root", str(tmp_path)])
    assert "Keep pure functions" in memory.output and "fixture-only" not in memory.output
