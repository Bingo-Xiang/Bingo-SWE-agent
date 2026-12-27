"""Offline fixtures; never report the simulated scores as SWE-bench results."""

import json
import sys
from pathlib import Path
from threading import Event

import pytest
import yaml
from common import HERE, read, scrub, write
from evaluate import create, execute
from execution import child, official
from metrics import measure
from report import compare


def fake(task, cfg, folder, stop):
    i = task["number"]
    if i == 4:
        raise RuntimeError("Test Docker failure")
    events = [
        dict(kind="step"),
        dict(kind="response", tokens=30, input=20, output=10, cached=0, cost=0.1, invalid=False, compressions=0),
        dict(kind="call"),
        dict(kind="result", code=int(i == 0)),
    ]
    write(folder / "events.jsonl", "".join(json.dumps(e) + "\n" for e in events))
    write(folder / "change.patch", "" if i == 2 else "fixture only")
    return dict(exit=["Submitted", "Submitted", "Timeout", "Crash"][i], duration=i + 1)


def fixture_score(task, cfg, folder, stop, gold):
    i = task["number"]
    if i == 2:
        return {"resolved": False, "empty": True}
    return dict(
        resolved=i == 0,
        patch_successfully_applied=i != 3,
        tests_status={
            "FAIL_TO_PASS": dict(success=["a"] if i == 0 else [], failure=[] if i == 0 else ["a"]),
            "PASS_TO_PASS": dict(success=["b"], failure=["c"] if i == 1 else []),
        }
        if i != 3
        else {},
    )


def demo(root: Path):
    cfg = yaml.safe_load((HERE / "config.yaml").read_bytes())
    cfg.update(root=str(root), kind="mock", min_free_gb=0, workers=2)
    tasks = [
        dict(
            number=i,
            instance_id=f"fixture-{i}",
            repo="mock/project",
            difficulty="模拟",
            problem_statement="</script><script>alert(1)</script>",
        )
        for i in range(5)
    ]
    run = create(root, cfg, tasks, "fixture")
    return run, cfg, tasks, execute(run, cfg, tasks, Event(), fake, fixture_score)


def test_flow(tmp_path):
    run, cfg, tasks, m = demo(tmp_path)
    assert m["resolved_rate"] == 0.2 and m["f2p_rate"] == 0.5 and m["p2p_rate"] == pytest.approx(2 / 3)
    assert m["regression_rate"] == 0.5 and m["patch_apply_rate"] == pytest.approx(2 / 3)
    assert m["timeout_rate"] == 0.25 and m["crash_rate"] == 0.25 and m["cost_per_success"] == 0.4
    assert m["infrastructure"] == 1 and m["tokens"] == 120 and m["pass_at_3"] is None
    assert len((run / "predictions.jsonl").read_text().splitlines()) == 4
    html = (run / "report.html").read_text(encoding="utf8")
    assert "模拟验证" in html and "<script>alert" not in html
    assert (run / "summary.csv").exists()
    executed = []

    def resume(task, *args):
        executed.append(task["number"])
        return fake(dict(task, number=0), *args)

    execute(run, cfg, tasks, Event(), resume, fixture_score)
    assert executed == [4]
    meta = read(run / "metadata.json")
    assert compare(meta, meta)["delta"]["resolved_rate"] == 0
    with pytest.raises(ValueError):
        compare(meta, dict(meta, budget={}))
    with pytest.raises(ValueError):
        compare(meta, dict(meta, ids=[]))


def test_retry_only_grading(tmp_path):
    run, cfg, tasks, _ = demo(tmp_path)
    run = create(tmp_path, cfg, tasks[:1], "fixture")

    def down(*args):
        raise RuntimeError("Docker offline")

    execute(run, cfg, tasks[:1], Event(), fake, down)
    m = execute(run, cfg, tasks[:1], Event(), lambda *_: pytest.fail("repeated prediction"), fixture_score)
    assert m["resolved"] == 1


def test_timeout_cancel(tmp_path):
    cmd = [sys.executable, "-c", "import time; time.sleep(10)"]
    with pytest.raises(TimeoutError):
        child(cmd, tmp_path, 0.2, Event())
    cancelled = Event()
    cancelled.set()
    with pytest.raises(InterruptedError):
        child(cmd, tmp_path, 30, cancelled)


def test_usage_and_logs(tmp_path):
    assert "abcdef123" not in scrub("Bearer abcdef123")
    assert "private" not in scrub("<think>private</think>")
    assert measure([{"kind": "step"}], {})["tokens"] is None
    e = [
        dict(kind="step"),
        dict(kind="response", tokens=100, input=80, cached=20, output=20, invalid=True, compressions=1),
    ]
    assert measure(e, dict(input=1, cached=0.5, output=2))["cost"] == pytest.approx(0.00011)
    file = tmp_path / "logs/run_evaluation/test/Bingo/fixture/report.json"
    write(file, json.dumps({"fixture": {"resolved": True}}))
    assert official(tmp_path, "fixture")["resolved"]
    with pytest.raises(RuntimeError):
        official(tmp_path, "absent")


def test_pinned_subsets_and_empty_harness_report(tmp_path):
    quick = read(HERE / "quick.json")
    assert read(HERE / "smoke.json") == quick[:1]
    assert len({r["repo"] for r in quick}) == len(quick) == 5
    assert len({r["difficulty"] for r in quick}) == 3
    write(tmp_path / "Bingo.test.json", json.dumps({"empty_patch_ids": ["fixture"]}))
    assert official(tmp_path, "fixture") == {"resolved": False, "empty": True}


if __name__ == "__main__":
    print(demo(Path(sys.argv[1]))[0])
