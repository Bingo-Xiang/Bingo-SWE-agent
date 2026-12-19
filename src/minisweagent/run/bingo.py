import os
from contextlib import ExitStack
from pathlib import Path

import typer

from minisweagent.agents.interactive import InteractiveAgent
from minisweagent.bingo.context import ContextConfig
from minisweagent.bingo.delegation import EDIT_PROMPT, PROMPT, MultiAgentConfig
from minisweagent.bingo.evaluation import compare_cases
from minisweagent.bingo.tools import BingoModel, create_environment
from minisweagent.config import builtin_config_dir, get_config_from_spec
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
    compression: bool | None = typer.Option(None, "--compression/--no-compression"),
    resume_run: str | None = typer.Option(None, "--resume-run", help="Resume a checkpointed delegation run by ID."),
) -> None:
    """Run a repair task with Bingo's tools."""
    config = load_config(config_spec, model)
    context = ContextConfig.model_validate(config.get("bingo", {}).get("context", {}))
    if compression is not None:
        context.enabled = compression
    options = dict(config.get("bingo", {}).get("multi_agent", {}))
    if resume_run:
        options.update(enabled=True, resume_id=resume_run)
    multi = MultiAgentConfig.model_validate(options)
    if multi.resume_id and not multi.enabled:
        raise typer.BadParameter("Recovery needs multi_agent.enabled=true")
    config["agent"].update(output_path=output)
    if yolo:
        config["agent"].update(mode="yolo", confirm_exit=False)
    with ExitStack() as stack:
        env = create_environment(config, stack)
        if multi.enabled:
            from minisweagent.bingo.scheduler import RunScheduler
            from minisweagent.bingo.supervisor import SupervisorEnvironment, SupervisorModel

            if config.get("environment", {}).get("environment_class") not in {
                None,
                "local",
                "windows_bash",
                "git_bash",
            }:
                raise typer.BadParameter("Delegation requires a local workspace.")
            settings = config["agent"]
            scheduler = RunScheduler(
                multi,
                Path(env.config.cwd or "."),
                task,
                config["model"],
                context.model_dump(),
                settings.get("cost_limit", 3),
                settings.get("wall_time_limit_seconds", 0),
            )
            stack.push(scheduler.on_exit)
            typer.echo(f"Delegation events: {scheduler.events}")
            settings["system_template"] += PROMPT
            if multi.resume_id:
                settings["system_template"] += (
                    "\nRecovering an interrupted run. Call task_status first. Inspect the checkout before acting. Do not blindly repeat commands."
                )
            if multi.write_roots:
                settings["system_template"] += EDIT_PROMPT + "\nAllowed write roots: {{ write_roots }}"
            env = SupervisorEnvironment(env, scheduler)
            model_instance = SupervisorModel(scheduler, context=context, **config["model"])
        else:
            model_instance = BingoModel(context=context, **config["model"])
        agent = InteractiveAgent(model_instance, env, **config["agent"])
        result = agent.run(task, **({"write_roots": multi.write_roots} if multi.enabled and multi.write_roots else {}))
    typer.echo(f"{result['exit_status']} | trajectory: {output}")
    if result["exit_status"] != "Submitted":
        raise typer.Exit(1)


@app.command()
def compare(
    manifest: Path = typer.Argument(..., exists=True, dir_okay=False),
    model: str | None = typer.Option(None, "--model", "-m"),
    config_spec: list[str] = typer.Option([], "--config", "-c"),
    output: Path = typer.Option(Path(".bingo/comparison"), "--output", "-o"),
) -> None:
    """Grade both compression settings on the same trusted repair tasks."""
    try:
        report = compare_cases(manifest, load_config(config_spec, model), output)
    except (FileExistsError, ValueError) as error:
        raise typer.BadParameter(str(error)) from error
    typer.echo(f"{report['cases']} cases | report: {output / 'report.json'}")


if __name__ == "__main__":
    app()
