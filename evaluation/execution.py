"""One prediction process and one official grading process per case."""

import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path
from threading import Event

from common import HERE, harness, invoke, path, read, save, scrub, write


def child(cmd: list, folder: Path, seconds: int, stop: Event, payload: dict | None = None) -> int:
    env = dict(
        os.environ,
        PYTHONUTF8="1",
        PYTHONIOENCODING="utf-8",
        HF_HOME=str(folder / "hf"),
        LITELLM_LOCAL_MODEL_COST_MAP="True",
    )
    with subprocess.Popen(
        cmd, stdin=subprocess.PIPE, cwd=folder, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env
    ) as proc:
        try:
            deadline = time.monotonic() + seconds
            data = json.dumps(payload).encode() if payload else None
            while True:
                if stop.is_set():
                    raise InterruptedError("Cancelled")
                if time.monotonic() >= deadline:
                    raise TimeoutError("Deadline exceeded")
                try:
                    _, error = proc.communicate(input=data, timeout=0.25)
                    if proc.returncode and error:
                        write(folder / "error.log", scrub(error.decode("utf8", "replace"))[-1200:])
                    return proc.returncode
                except subprocess.TimeoutExpired:
                    data = None
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()


def events(folder: Path) -> list:
    file = folder / "events.jsonl"
    if not file.exists():
        return []
    records = []
    for line in file.read_bytes().splitlines():
        try:
            records.append(json.loads(line))
        except ValueError:
            break  # interrupted last write
    return records


def remove(name: str) -> None:
    try:
        invoke(["docker", "rm", "-f", name])
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        pass


def prediction(task: dict, cfg: dict, folder: Path, stop: Event) -> dict:
    name = "bingo-eval-" + uuid.uuid4().hex
    save(folder / "container.json", name)
    image = task["image"]
    if stop.is_set():
        raise InterruptedError
    try:
        invoke(["docker", "image", "inspect", image])
    except RuntimeError:
        if child(["docker", "pull", image], folder, 900, stop):
            raise RuntimeError("Docker pull failed for " + image)
    digest = invoke(["docker", "image", "inspect", "-f", "{{.Id}}", image]).strip()
    try:
        invoke(
            [
                "docker",
                "run",
                "--rm",
                "-d",
                "--network",
                "none",
                "--label",
                "bingo.eval=1",
                "--name",
                name,
                "--memory=5g",
                "--cpus=2",
                "--pids-limit=512",
                "--security-opt=no-new-privileges",
                "-w",
                "/testbed",
                digest,
                "sleep",
                "7200",
            ],
            90,
        )
        shell = ["docker", "exec", "-w", "/testbed", name, "bash", "-ec"]
        commit = task["base_commit"]
        # Keep just the base tree. Upstream branches and future commits must not be visible.
        baseline = (
            invoke(
                shell
                + [
                    f"""
git checkout -q --detach -f {commit}
git clean -fdq
test "$(git rev-parse HEAD)" = {commit}
git ls-files -z > /tmp/bingo-paths
rm -rf /testbed/.git
git init -q
git update-index --add -z --stdin < /tmp/bingo-paths
git -c user.name=Bingo -c user.email=bench@example.invalid commit -qm baseline
git rev-parse HEAD
"""
                ],
                120,
            )
            .strip()
            .splitlines()[-1]
        )
        start = time.monotonic()
        try:
            child(
                [sys.executable, str(HERE / "agent_adapter.py")],
                folder,
                cfg["agent"]["timeout"],
                stop,
                dict(
                    task_id=task["instance_id"],
                    problem_statement=task["problem_statement"],
                    workspace=name,
                    agent=cfg["agent"],
                ),
            )
            result = (
                read(folder / "exit.json")
                if (folder / "exit.json").exists()
                else dict(exit="Crash", error="Agent process failed")
            )
        except TimeoutError:
            result = dict(exit="Timeout")
        result.update(duration=round(time.monotonic() - start, 3), image_id=digest)
        patch = invoke(shell + [f"git add -A && git diff --cached --binary --no-ext-diff {baseline} --"], 90)
        if scrub(patch) != patch:
            raise RuntimeError("Sensitive diff quarantined; no prediction published")
        write(folder / "change.patch", patch)
        return result
    finally:
        remove(name)


def official(folder: Path, iid: str) -> dict:
    for report in folder.glob("Bingo.*.json"):
        if iid in read(report).get("empty_patch_ids", []):
            return {"resolved": False, "empty": True}
    reports = list(folder.glob("logs/run_evaluation/*/*/" + iid + "/report.json"))
    if reports:
        item = read(reports[0])[iid]
        summary = next(folder.glob("*.bingo*.json"), None)
        if summary and iid in read(summary).get("infra_failure_ids", []):
            item["infra_failure"] = True
        if not isinstance(item.get("resolved"), bool):
            raise ValueError("Incomplete report")
        return item
    logs = list(folder.glob("logs/run_evaluation/*/*/" + iid + "/run_instance.log"))
    if logs:
        log = logs[0].read_text(encoding="utf8", errors="replace")
        if ">>>>> Patch Apply Failed" in log:
            return {"resolved": False, "patch_successfully_applied": False, "reason": "Patch rejected"}
        raise RuntimeError("Harness: " + scrub(log[-450:]))
    raise RuntimeError("Missing official report; check Docker and Harness installation")


def grade(task: dict, cfg: dict, folder: Path, stop: Event, gold: bool) -> dict:
    iid = task["instance_id"]
    rid = "bingo" + uuid.uuid4().hex
    work = folder / rid
    # Only the trusted harness sees the full record. No host volumes are mounted.
    save(work / "instance.json", [task])
    save(folder / "grading.json", rid)
    command = [
        harness(path(cfg["root"])),
        str(HERE / "official.py"),
        "--dataset_name",
        "instance.json",
        "--instance_ids",
        iid,
        "--predictions_path",
        "gold" if gold else "../prediction.jsonl",
        "--max_workers",
        "1",
        "--run_id",
        rid,
        "--timeout",
        str(cfg["harness_timeout"]),
    ]
    try:
        code = child(command, work, cfg["harness_timeout"] + 900, stop)
        if code:
            raise RuntimeError(f"Official Harness exited {code}")
        return official(work, iid)
    finally:
        (work / "instance.json").unlink(missing_ok=True)
        remove(f"sweb.eval.{iid.lower()}.{rid}")
