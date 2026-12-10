import os
from contextlib import ExitStack
from pathlib import Path

import typer

from minisweagent.agents.interactive import InteractiveAgent
from minisweagent.bingo.browser import BrowserConfig, BrowserTool
from minisweagent.bingo.tools import BingoEnvironment, BingoModel, web_tools
from minisweagent.config import builtin_config_dir, get_config_from_spec
from minisweagent.environments import get_environment
from minisweagent.utils.serialize import recursive_merge

app = typer.Typer(help="Bingo SWE Agent", no_args_is_help=True, add_completion=False)


@app.callback()
def main() -> None:
    """Use Bingo's repair workflows."""


def load_config(specs: list[str], model: str | None) -> dict:
    config = recursive_merge(
        get_config_from_spec(builtin_config_dir / "bingo.yaml"), *(get_config_from_spec(spec) for spec in specs)
    )
    config["model"]["model_name"] = model or config["model"].get("model_name") or os.getenv("MSWEA_MODEL_NAME")
    if not config["model"]["model_name"]:
        raise typer.BadParameter("Set --model or MSWEA_MODEL_NAME.")
    return config


@app.command()
def run(
    task: str = typer.Option(..., "--task", "-t"),
    model: str | None = typer.Option(None, "--model", "-m"),
    config_spec: list[str] = typer.Option([], "--config", "-c"),
    output: Path = typer.Option(Path(".bingo/last.traj.json"), "--output", "-o"),
    yolo: bool = typer.Option(False, "--yolo", help="Execute actions without interactive confirmation."),
) -> None:
    """Run a repair task with Bingo's tools."""
    config = load_config(config_spec, model)
    model_instance = BingoModel(**config["model"])
    config["agent"].update(output_path=output)
    if yolo:
        config["agent"].update(mode="yolo", confirm_exit=False)
    tools_config = config.get("bingo", {})
    web = web_tools(tools_config.get("web", {}))
    with ExitStack() as stack:
        shell = get_environment(
            config.get("environment", {}), default_type="windows_bash" if os.name == "nt" else "local"
        )
        if cleanup := getattr(shell, "cleanup", None):
            stack.callback(cleanup)
        browser = BrowserTool(BrowserConfig.model_validate(tools_config.get("browser", {})), stack)
        agent = InteractiveAgent(model_instance, BingoEnvironment(shell, web, browser), **config["agent"])
        result = agent.run(task)
    typer.echo(f"{result['exit_status']} | trajectory: {output}")
    if result["exit_status"] != "Submitted":
        raise typer.Exit(1)


if __name__ == "__main__":
    app()
