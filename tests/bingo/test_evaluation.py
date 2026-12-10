import json
import subprocess
import sys
import threading
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from minisweagent.bingo.evaluation import compare_cases
from minisweagent.run.bingo import load_config


class ProviderFixture(BaseHTTPRequestHandler):
    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        messages = payload["messages"]
        last_tool = next((message for message in reversed(messages) if message.get("role") == "tool"), None)
        turns = int(last_tool["tool_call_id"].removeprefix("call_")) + 1 if last_tool else 0
        if turns == 0:
            tool, args = "web_search", {"query": "fixture API"}
        elif turns == 1:
            tool, args = "web_read", {"url": "https://fixture.example/reference"}
        elif turns == 2:
            tool, args = "bash", {"command": "printf '42' > answer.txt"}
        else:
            tool, args = "bash", {"command": "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"}

        response = json.dumps(
            {
                "id": "fixture-completion",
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
                                    "id": f"call_{turns}",
                                    "type": "function",
                                    "function": {
                                        "name": tool,
                                        "arguments": json.dumps(args),
                                    },
                                }
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": len(json.dumps(messages)) // 4, "completion_tokens": 20},
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)


def test_pair_runs_same_case_with_only_compression_changed(tmp_path):
    repo = tmp_path / "fixture"
    repo.mkdir()
    (repo / "answer.txt").write_text("0", encoding="utf-8")
    subprocess.run(["git", "init", "--quiet", repo], check=True)
    subprocess.run(["git", "-C", repo, "add", "answer.txt"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            repo,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "--quiet",
            "-m",
            "fixture",
        ],
        check=True,
    )
    snapshot = tmp_path / "docs.json"
    snapshot.write_text(
        json.dumps(
            [
                {
                    "url": "https://fixture.example/reference",
                    "title": "Fixture API",
                    "text": "The expected answer is 42. " + "Reference table entry. " * 220,
                }
            ]
        ),
        encoding="utf-8",
    )
    manifest = tmp_path / "tasks.json"
    manifest.write_text(
        json.dumps(
            [
                {
                    "id": "sample",
                    "repo": "fixture",
                    "revision": "HEAD",
                    "task": "Set the answer using the fixture API docs.",
                    "grade": [
                        sys.executable,
                        "-c",
                        "from pathlib import Path; assert Path('answer.txt').read_text() == '42'",
                    ],
                }
            ]
        ),
        encoding="utf-8",
    )

    with ThreadingHTTPServer(("127.0.0.1", 0), ProviderFixture) as server, ExitStack() as stack:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        stack.callback(thread.join, 5)
        stack.callback(server.shutdown)
        config = load_config([], "openai/gpt-4o-mini")
        config["model"]["model_kwargs"] = {
            "api_base": f"http://127.0.0.1:{server.server_port}",
            "api_key": "fixture-only",
        }
        config["agent"]["step_limit"] = 6
        config["bingo"] = {"web": {"snapshot": snapshot}, "context": {"trigger_tokens": 900, "keep_recent_turns": 1}}
        report = compare_cases(manifest, config, tmp_path / "comparison")

    [pair] = report["pairs"]
    assert pair["off"]["passed"] and pair["on"]["passed"], pair
    assert pair["on"]["context"]["compactions"] > 0 and pair["off"]["context"]["compactions"] == 0, pair
    assert pair["on"]["input_tokens"] < pair["off"]["input_tokens"]
    assert pair["on"]["steps"] == pair["off"]["steps"] == 4
    assert (repo / "answer.txt").read_text(encoding="utf-8") == "0"
    trace = (tmp_path / "comparison/sample/on/run.traj.json").read_text(encoding="utf-8")
    assert "Reference table entry" in trace and "fixture-only" not in trace
