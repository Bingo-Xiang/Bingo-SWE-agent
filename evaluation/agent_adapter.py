"""Run the real Bingo repair loop. Only the issue and isolated container are exposed."""

import json
import os
import sys
import time
from copy import copy
from pathlib import Path

from common import HERE, save, scrub
from metrics import price_usage

os.environ.setdefault("MSWEA_GLOBAL_CONFIG_DIR", str(HERE.parent / ".mini-config"))
os.environ["MSWEA_SILENT_STARTUP"] = "1"
sys.path.insert(0, str(HERE.parent / "src"))

from minisweagent.agents.interactive import InteractiveAgent
from minisweagent.bingo.context import ContextConfig
from minisweagent.bingo.tools import BingoModel
from minisweagent.environments.docker import DockerEnvironment
from minisweagent.exceptions import FormatError, LimitsExceeded, Submitted
from minisweagent.run.bingo import load_config


class AttachedShell(DockerEnvironment):
    """Container lifecycle belongs to the supervising process, even on hard timeout."""

    def _start_container(self):
        self.container_id = self.config.image

    def cleanup(self):
        pass

    def execute(self, action: dict, cwd: str = "") -> dict:
        self.record("call", name=action.get("name", "bash"), args=action.get("command", "[disabled]"))
        try:
            if "command" not in action:
                result = dict(returncode=1, output="Network tools disabled", exception_info="")
            else:
                result = super().execute(action, cwd)
        except Submitted as exc:
            self.record("result", code=0, output=exc.messages[0].get("content", ""))
            raise
        self.record(
            "result", code=result["returncode"], output=result["output"][:12000], error=result["exception_info"]
        )
        return result


class ObservedModel(BingoModel):
    def query(self, messages: list[dict], **kwargs) -> dict:
        # Preview compression without double-counting a compaction.
        prompt = copy(self.context).prepare(messages, self._count_tokens)
        allowance = self.remaining - int(self._count_tokens(prompt) * 1.1)
        if allowance < 128:
            raise LimitsExceeded({"role": "exit", "content": "TokenLimit", "extra": {"exit_status": "TokenLimit"}})
        kwargs["max_tokens"] = min(8192, allowance)
        self.record("step")
        try:
            result = super().query(messages, **kwargs)
        except FormatError as exc:
            self.usage(exc.messages[0]["extra"], True)
            raise
        self.usage(result["extra"], False)
        # Record public content only, never provider reasoning blocks or raw responses.
        if isinstance(result.get("content"), str) and result["content"]:
            self.record("assistant", text=result["content"][:4000])
        return result

    def usage(self, extra: dict, invalid: bool) -> None:
        response = extra.get("response")
        u = (response.get("usage") or {}) if isinstance(response, dict) else {}
        tokens = u.get("total_tokens")
        if tokens is None and u.get("prompt_tokens") is not None and u.get("completion_tokens") is not None:
            tokens = u["prompt_tokens"] + u["completion_tokens"]
        event = dict(
            invalid=invalid,
            input=u.get("prompt_tokens"),
            output=u.get("completion_tokens"),
            cached=(u.get("prompt_tokens_details") or {}).get("cached_tokens"),
            tokens=tokens,
            cost=extra.get("cost") or None,
            compressions=self.context.compactions,
        )
        event["cost"] = price_usage(event, self.pricing)
        self.record("response", **event)
        if event["cost"] is not None:
            extra["cost"] = event["cost"]
        if tokens is not None:
            self.remaining -= tokens
        if tokens is None or self.remaining < 0:
            status = "UsageUnavailable" if tokens is None else "TokenLimit"
            raise LimitsExceeded({"role": "exit", "content": status, "extra": {"exit_status": status}})


class AgentAdapter:
    def run(self, task_id: str, problem_statement: str, workspace: str, agent: dict) -> dict:
        cfg = load_config([], agent["model"])

        def record(kind: str, **values):
            event = dict(time=time.time(), kind=kind, **values)
            with Path("events.jsonl").open("a", encoding="utf8") as f:
                f.write(
                    json.dumps({k: scrub(v) if isinstance(v, str) else v for k, v in event.items()}, ensure_ascii=False)
                    + "\n"
                )

        model = ObservedModel(context=ContextConfig(enabled=agent["compression"]), **cfg["model"])
        model.record = record
        model.pricing = agent["pricing"]
        model.remaining = agent["max_tokens"]
        model.tools = [t for t in model.tools if t["function"]["name"] == "bash"]
        shell = AttachedShell(
            image=workspace,
            cwd="/testbed",
            interpreter=["bash", "-c"],
            env={"BASH_ENV": "/root/.bashrc", "PAGER": "cat"},
            timeout=60,
        )
        shell.record = record
        cfg["agent"].update(
            mode="yolo",
            confirm_exit=False,
            step_limit=agent["max_steps"],
            cost_limit=agent["cost_limit"],
            wall_time_limit_seconds=agent["timeout"],
        )
        cfg["agent"]["system_template"] += (
            "\nOffline benchmark. Only bash is available. Never change the git baseline. Submit without printing a diff."
        )
        session = InteractiveAgent(model, shell, **cfg["agent"])
        record("start", task=task_id, model=model.config.model_name)
        result = session.run(problem_statement)
        record("exit", status=result["exit_status"])
        return {"exit": result["exit_status"]}


if __name__ == "__main__":
    try:
        save(Path("exit.json"), AgentAdapter().run(**json.load(sys.stdin)))
    except Exception as exc:
        status = "APIError" if type(exc).__module__.startswith(("litellm", "openai", "anthropic")) else "Crash"
        save(Path("exit.json"), {"exit": status, "error": type(exc).__name__})
        sys.exit(1)
