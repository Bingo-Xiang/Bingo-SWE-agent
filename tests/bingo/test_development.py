import json

import pytest

from minisweagent.bingo.delegation import MultiAgentConfig, snapshot
from minisweagent.bingo.impact import ImpactIndex, changes
from minisweagent.bingo.project import Project, ProjectMemory
from minisweagent.bingo.worker import DeveloperEnvironment
from minisweagent.bingo.workspace import Workspace, git, oid


def test_scoped_files_and_active_messages(tmp_path):
    target = "src/new/component.ts"
    assert snapshot(tmp_path, [tmp_path / "src"], [target], create=(target,)) == {target: ""}
    for invalid in ["src/../bad.ts", "src/.env.json", "src/.git/keys.py", "src/x.py:stream", "outside/file.ts"]:
        with pytest.raises(ValueError):
            snapshot(tmp_path, [tmp_path / "src"], [invalid], create=(invalid,), development=True)
    channel = tmp_path / "mail.db"
    one = DeveloperEnvironment(
        {"a.py": ""}, writable=["a.py"], create=["a.py"], peers=["two"], sender="one", channel=channel
    )
    two = DeveloperEnvironment({}, peers=["one"], sender="two", channel=channel)

    def call(env, tool, **args):
        return json.loads(env.execute({"name": tool, "arguments": args})["output"])

    with pytest.raises(ValueError):
        call(one, "write_file", path="other.py", content="x=1")
    call(one, "write_file", path="a.py", content="def invalid(")
    assert call(one, "run_tests")["errors"]
    call(one, "write_file", path="a.py", content="x=1")
    assert call(one, "run_tests", contains={"a.py": ["wrong"]})["errors"]
    assert one.execute({"name": "submit_result", "arguments": {}})["returncode"] == 1
    assert not call(one, "run_tests", contains={"a.py": ["x=1"]})["errors"]
    for _ in range(2):
        call(one, "send_message", recipient="two", message_id="m1", text="use integer")
    received = call(two, "read_messages")["messages"]
    assert len(received) == 1 and received[0]["text"] == "use integer"
    assert not call(two, "read_messages", after=received[0]["cursor"])["messages"]
    with pytest.raises(ValueError):
        call(one, "send_message", recipient="three", message_id="m2", text="no")
    with pytest.raises(ValueError):
        call(one, "send_message", recipient="two", message_id="m1", text="different")


def test_cross_language_dependency_index(tmp_path):
    files = {
        "src/lib/index.ts": "export interface Dish {name: string}",
        "src/store.ts": "import type { Dish } from '@/lib'; export function meal(d: Dish) {return d.name}",
        "src/Card.vue": "<script setup lang='ts'>import {meal} from './store.js'; defineProps<{x:string}>();</script>",
        "src/Card.spec.ts": "const Card = import('./Card.vue')",
        "server/a.py": "def serve(): pass",
        "server/b.py": "from a import serve as call\ncall()",
    }
    for name, content in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    graph = ImpactIndex(tmp_path, list(files))
    assert graph.affected(["src/lib/index.ts"]) == ["src/Card.spec.ts", "src/Card.vue", "src/store.ts"]
    assert graph.symbol_users("src/store.ts", ["meal"]) == {"meal": ["src/Card.vue"]}
    assert graph.symbol_users("server/a.py", ["serve"]) == {"serve": ["server/b.py"]}
    for name, symbol in [("src/lib/index.ts", "Dish"), ("src/Card.vue", "defineProps")]:
        assert symbol in changes(name, files[name], files[name].replace("string", "number"))["interfaces"]


def test_generated_project_memory_and_drift(tmp_path):
    cfg = MultiAgentConfig(development=True, write_roots=["src"])
    first = Project(tmp_path, cfg)
    path = "src/main.py"
    (first.work / "src").mkdir()
    (first.work / path).write_text("x=1\n")
    first.advance([path])
    first.prepare()
    assert not (tmp_path / path).exists()
    first.deliver(["Python"], ["keep functions", "api_key hidden"])
    second = Project(tmp_path, cfg)
    assert second.inventory()["memory"][0]["decisions"] == ["keep functions"]
    assert (second.work / path).read_text() == "x=1\n"
    (second.work / path).write_text("x=2\n")
    second.advance([path])
    second.prepare()
    (tmp_path / path).write_text("user=3\n")
    with pytest.raises(ValueError, match="changed"):
        second.deliver([], [])
    assert not ProjectMemory(tmp_path).recall([tmp_path])
    assert (tmp_path / path).read_text() == "user=3\n"


def test_empty_git_and_worker_checks_fail_closed(tmp_path):
    git(tmp_path, "init", "-q")
    config = MultiAgentConfig(
        development=True,
        write_roots=["src"],
        worker_checks=[["/bin/false"]],
        check_image="bingo-missing-check-image:unavailable",
    )
    project = Project(tmp_path, config)
    folder = project.work / ".bingo" / "checks"
    folder.mkdir(parents=True)
    space = Workspace(project.work, folder, config)
    space.tree("job")
    with pytest.raises((ValueError, FileNotFoundError)):
        space.collect("job", {"src/main.py": ""}, ["src/main.py"], {"src/main.py": "x=1\n"}, {}, ["src/main.py"])
    assert oid(folder / "job") == space.base
    assert not (tmp_path / "src").exists()


def test_clean_checkout_delivery_preserves_index(tmp_path):
    git(tmp_path, "init", "-q")
    (tmp_path / "main.py").write_bytes(b"x=1\n")
    git(tmp_path, "add", "main.py")
    git(tmp_path, "commit", "-qm", "initial")
    head = oid(tmp_path)
    project = Project(tmp_path, MultiAgentConfig(development=True, write_roots=["."]))
    (project.work / "main.py").write_bytes(b"x=2\n")
    (project.work / "new.py").write_bytes(b"y=1\n")
    project.advance(["main.py", "new.py"])
    project.prepare()
    project.deliver(["Python"], ["pure functions"])
    assert (tmp_path / "main.py").read_text() == "x=2\n"
    assert (tmp_path / "new.py").read_text() == "y=1\n"
    assert not git(tmp_path, "diff", "--cached") and oid(tmp_path) == head
    assert b".bingo" not in git(tmp_path, "status", "--porcelain")
    with pytest.raises(ValueError):
        project.deliver([], [])
