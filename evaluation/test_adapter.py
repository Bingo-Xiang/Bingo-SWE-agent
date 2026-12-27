"""Opt-in: real Docker + Bingo loop with a loopback-only completion fixture."""

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread

import pytest
import yaml
from common import HERE, dataset, path, read, write
from execution import events, grade, prediction


class Provider(BaseHTTPRequestHandler):
    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert [t["function"]["name"] for t in data["tools"]] == ["bash"]
        assert "private-marker" not in str(data)
        command = (
            "python -m pytest --version && echo hello > bingo-fixture.txt"
            if len(data["messages"]) == 2
            else "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"
        )
        call = {
            "id": "test",
            "type": "function",
            "function": {"name": "bash", "arguments": json.dumps({"command": command})},
        }
        msg = {"role": "assistant", "content": None, "tool_calls": [call]}
        body = json.dumps(
            {
                "id": "fixture",
                "model": "gpt-4o-mini",
                "object": "chat.completion",
                "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls"}],
                "usage": {"prompt_tokens": 40, "completion_tokens": 10, "total_tokens": 50},
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.mark.skipif(os.getenv("BINGO_DOCKER_TEST") != "1", reason="requires smoke Docker image")
def test_docker_adapter(tmp_path: Path):
    task = read(HERE / "smoke.json")[0] | {
        "problem_statement": "Create a file",
        "patch": "private-marker",
        "test_patch": "private-marker",
    }
    cfg = yaml.safe_load((HERE / "config.yaml").read_bytes())
    cfg["agent"].update(model="openai/gpt-4o-mini", timeout=60)
    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        t = Thread(target=server.serve_forever, daemon=True)
        t.start()
        previous = os.environ.copy()
        try:
            url = f"http://127.0.0.1:{server.server_port}/v1"
            os.environ.update(
                OPENAI_API_BASE=url,
                OPENAI_BASE_URL=url,
                OPENAI_API_KEY="fixture-only",
                NO_PROXY="127.0.0.1",
                MSWEA_GLOBAL_CONFIG_DIR=str(tmp_path),
            )
            state = prediction(task, cfg, tmp_path, Event())
        finally:
            os.environ.clear()
            os.environ.update(previous)
            server.shutdown()
            t.join(5)
    assert state["exit"] == "Submitted", state
    assert "new file mode" in (tmp_path / "change.patch").read_text()
    assert sum(e["kind"] == "call" for e in events(tmp_path)) == 2
    if os.getenv("BINGO_HARNESS_TEST") == "1":
        root = path(os.environ.get("BINGO_TEST_ROOT", cfg["root"]))
        cfg["root"] = str(root)
        issue = dataset(root, "smoke")[0]
        write(
            tmp_path / "prediction.jsonl",
            json.dumps(
                dict(
                    instance_id=issue["instance_id"],
                    model_name_or_path="Bingo",
                    model_patch=(tmp_path / "change.patch").read_text(),
                )
            )
            + "\n",
        )
        result = grade(issue, cfg, tmp_path, Event(), False)
        assert result["patch_successfully_applied"] and not result["resolved"]
        assert result["tests_status"]["FAIL_TO_PASS"]["failure"]
