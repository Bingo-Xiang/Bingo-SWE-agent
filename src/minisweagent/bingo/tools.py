import json
from dataclasses import dataclass

from urllib3.exceptions import HTTPError

from minisweagent import Environment
from minisweagent.bingo.browser import BrowserAction, BrowserTool
from minisweagent.bingo.web import WebConfig, WebRead, WebSearch, WebTools
from minisweagent.models.litellm_model import LitellmModel


class BingoModel(LitellmModel):
    additional_tools = {"web_search": WebSearch, "web_read": WebRead, "browser": BrowserAction}

    def serialize(self) -> dict:
        data = super().serialize()
        # Provider options can include credentials passed by the caller.
        data["info"]["config"]["model"].pop("model_kwargs", None)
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


def web_tools(config: dict) -> WebTools:
    return WebTools(WebConfig.model_validate(config))
