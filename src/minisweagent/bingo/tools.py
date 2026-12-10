import json
import os
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

import litellm
from urllib3.exceptions import HTTPError

from minisweagent import Environment
from minisweagent.bingo.browser import BrowserAction, BrowserConfig, BrowserTool
from minisweagent.bingo.context import ContextConfig, ContextManager
from minisweagent.bingo.web import WebConfig, WebRead, WebSearch, WebTools
from minisweagent.environments import get_environment
from minisweagent.models.litellm_model import LitellmModel


class BingoModel(LitellmModel):
    additional_tools = {"web_search": WebSearch, "web_read": WebRead, "browser": BrowserAction}

    def __init__(self, *, context: ContextConfig, **kwargs):
        super().__init__(**kwargs)
        self.context = ContextManager(context)

    def _count_tokens(self, messages: list[dict]) -> int:
        wire = [{key: value for key, value in message.items() if key != "extra"} for message in messages]
        try:
            return litellm.token_counter(model=self.config.model_name, messages=wire, tools=self.tools)
        except (ValueError, TypeError):
            return (len(json.dumps([wire, self.tools], ensure_ascii=False).encode("utf-8")) + 2) // 3

    def query(self, messages: list[dict], **kwargs) -> dict:
        return super().query(self.context.prepare(messages, self._count_tokens), **kwargs)

    def serialize(self) -> dict:
        data = super().serialize()
        # Provider options can include credentials passed by the caller.
        data["info"]["config"]["model"].pop("model_kwargs", None)
        data["info"]["config"]["context"] = self.context.config.model_dump()
        data["info"]["context_metrics"] = self.context.metrics()
        return data


@dataclass
class BingoEnvironment:
    shell: Environment
    web: WebTools
    browser: BrowserTool

    @property
    def config(self):
        return self.shell.config

    def get_template_vars(self, **kwargs) -> dict:
        return self.shell.get_template_vars(**kwargs)

    def serialize(self) -> dict:
        data = self.shell.serialize()
        data["info"]["config"]["environment"].pop("env", None)
        return data

    def execute(self, action: dict, cwd: str = "") -> dict:
        if "command" in action:
            return self.shell.execute(action, cwd=cwd)
        name, args = action["name"], action["arguments"]
        try:
            output = self.execute_tool(name, args)
            return {"output": json.dumps(output, ensure_ascii=False), "returncode": 0, "exception_info": ""}
        except ValueError as error:
            return {"output": "", "returncode": 1, "exception_info": str(error)}
        except (OSError, HTTPError) as error:
            return {"output": "", "returncode": 1, "exception_info": f"{name} failed ({type(error).__name__})."}

    def execute_tool(self, name: str, args: dict):
        if name == "web_search":
            return self.web.search(**args)
        if name == "web_read":
            return self.web.read(**args)
        if name == "browser":
            return self.browser.execute(**args)
        raise ValueError(f"Unknown tool: {name}")


def create_environment(config: dict, stack: ExitStack, cwd: Path | None = None) -> BingoEnvironment:
    tools = config.get("bingo", {})
    web = WebTools(WebConfig.model_validate(tools.get("web", {})))
    browser = BrowserTool(BrowserConfig.model_validate(tools.get("browser", {})), stack)
    shell_config = dict(config.get("environment", {}))
    if cwd is not None:
        shell_config["cwd"] = str(cwd)
    shell = get_environment(shell_config, default_type="windows_bash" if os.name == "nt" else "local")
    if cleanup := getattr(shell, "cleanup", None):
        stack.callback(cleanup)
    return BingoEnvironment(shell, web, browser)
