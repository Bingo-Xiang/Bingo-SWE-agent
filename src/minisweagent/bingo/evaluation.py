import hashlib
import json
import os
import signal
import socket
import subprocess
import tempfile
import time
from contextlib import ExitStack, contextmanager, suppress
from copy import deepcopy
from pathlib import Path

from pydantic import Field, TypeAdapter

from minisweagent.agents.default import DefaultAgent
from minisweagent.bingo.browser import _local_origin
from minisweagent.bingo.context import ContextConfig
from minisweagent.bingo.tools import BingoModel, create_environment
from minisweagent.bingo.web import ToolArguments


class RepairCase(ToolArguments):
    id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
    repo: Path
    revision: str
    task: str = Field(min_length=1)
    grade: list[str] = Field(min_length=1)
    grade_timeout: int = Field(default=120, gt=0)
    server: list[str] | None = Field(default=None, min_length=1)


def compare_cases(manifest: Path, config: dict, output: Path) -> dict:
    manifest_content = manifest.read_bytes()
    cases = TypeAdapter(list[RepairCase]).validate_json(manifest_content)
    if not cases or len({case.id.lower() for case in cases}) != len(cases):
        raise ValueError("The manifest must contain cases with unique IDs.")
    tools = config.get("bingo", {})
    if not tools.get("web", {}).get("snapshot"):
        raise ValueError("Set bingo.web.snapshot for a repeatable comparison.")
    snapshot = Path(tools["web"]["snapshot"]).read_bytes()
    origin = tools.get("browser", {}).get("origin")
    if any(case.server for case in cases):
        _local_origin(origin or "")
    if config.get("environment", {}).get("environment_class") not in {None, "local", "windows_bash", "git_bash"}:
        raise ValueError("This comparison runner copies local Git workspaces and requires a local shell environment.")
    commits = []
    for case in cases:
        case.repo = (manifest.parent / case.repo).resolve()
        commit = subprocess.run(
            ["git", "-C", str(case.repo), "rev-parse", "--verify", "--end-of-options", f"{case.revision}^{{commit}}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
        if commit.returncode:
            raise ValueError(f"{case.id}: unable to resolve the requested Git revision.")
        commits.append(commit.stdout.strip())

    output = output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    frozen_snapshot = output / "web-snapshot.json"
    frozen_snapshot.write_bytes(snapshot)
    config = deepcopy(config)
    config["bingo"]["web"]["snapshot"] = str(frozen_snapshot)
    context = ContextConfig.model_validate(tools.get("context", {}))
    report = {
        "model": config["model"]["model_name"],
        "manifest_sha256": hashlib.sha256(manifest_content).hexdigest(),
        "web_snapshot_sha256": hashlib.sha256(snapshot).hexdigest(),
        "context": context.model_dump(exclude={"enabled"}),
        "cases": len(cases),
        "pairs": [],
    }
    for index, (case, commit) in enumerate(zip(cases, commits, strict=True)):
        pair = {"id": case.id, "commit": commit}
        for enabled in (bool(index % 2), not bool(index % 2)):
            label = "on" if enabled else "off"
            trial_context = context.model_copy(update={"enabled": enabled})
            try:
                pair[label] = run_trial(case, commit, config, trial_context, output / case.id / label)
            except (ValueError, OSError, subprocess.SubprocessError) as error:
                pair[label] = {
                    "passed": False,
                    "error": type(error).__name__,
                    "steps": None,
                    "input_tokens": None,
                    "output_tokens": None,
                    "cost_usd": None,
                    "duration_seconds": None,
                    "context": {"enabled": enabled, "compactions": 0},
                }
        report["pairs"].append(pair)
        report["summary"] = _summarize(report["pairs"])
        new_report = output / "report.tmp"
        new_report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        new_report.replace(output / "report.json")
    return report


def run_trial(case: RepairCase, commit: str, config: dict, context: ContextConfig, output: Path) -> dict:
    output.mkdir(parents=True)
    metrics = {"passed": False, "error": None}
    with ExitStack() as stack:
        folder = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=output)))
        subprocess.run(
            ["git", "clone", "--quiet", "--no-local", "--no-checkout", str(case.repo), str(folder)],
            check=True,
            capture_output=True,
            timeout=60,
        )
        subprocess.run(
            ["git", "-C", str(folder), "checkout", "--quiet", "--detach", commit],
            check=True,
            capture_output=True,
            timeout=60,
        )
        if case.server:
            origin = config["bingo"]["browser"]["origin"]
            stack.enter_context(_serve(case.server, origin, folder, output / "server.log"))
        model = BingoModel(context=context, **config["model"])
        shell = create_environment(config, stack, folder)
        agent = DefaultAgent(model, shell, **(config["agent"] | {"output_path": output / "run.traj.json"}))
        start = time.monotonic()
        try:
            result = agent.run(case.task)
            metrics["exit_status"] = result.get("exit_status")
        except Exception as error:
            metrics["error"] = type(error).__name__
        metrics["duration_seconds"] = round(time.monotonic() - start, 3)
        metrics.update(_run_metrics(agent, model))
        if metrics.get("exit_status") == "Submitted":
            with (output / "grade.log").open("wb") as log:
                try:
                    grade = subprocess.run(
                        case.grade,
                        cwd=folder,
                        env=_child_env(),
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        timeout=case.grade_timeout,
                        check=False,
                    )
                    metrics["passed"] = grade.returncode == 0
                except (OSError, subprocess.TimeoutExpired) as error:
                    metrics["error"] = type(error).__name__
    return metrics


def _run_metrics(agent: DefaultAgent, model: BingoModel) -> dict:
    actions = [action for item in agent.messages for action in item.get("extra", {}).get("actions", [])]
    usages = []
    for item in agent.messages:
        response = item.get("extra", {}).get("response")
        if isinstance(response, dict) and isinstance(response.get("usage"), dict):
            usages.append(response["usage"])
    totals = {}
    for output, source in {"input_tokens": "prompt_tokens", "output_tokens": "completion_tokens"}.items():
        totals[output] = (
            sum(usage[source] for usage in usages)
            if usages and all(isinstance(usage.get(source), int) for usage in usages)
            else None
        )
    return {
        "steps": agent.n_calls,
        "tool_calls": len(actions),
        "calls_with_usage": len(usages),
        **totals,
        "cost_usd": round(agent.cost, 8),
        "context": model.context.metrics(),
    }


def _summarize(pairs: list[dict]) -> dict:
    summary = {}
    for mode in ("off", "on"):
        items = [pair[mode] for pair in pairs]
        summary[mode] = {
            "passed": sum(item["passed"] for item in items),
            "success_rate": sum(item["passed"] for item in items) / len(items),
            "compactions": sum(item["context"]["compactions"] for item in items),
        }
        for field in ("steps", "input_tokens", "output_tokens", "cost_usd", "duration_seconds"):
            values = [item[field] for item in items if item[field] is not None]
            summary[mode][field] = {"sum": sum(values) if values else None, "cases_with_data": len(values)}
    summary["only_off"] = sum(pair["off"]["passed"] and not pair["on"]["passed"] for pair in pairs)
    summary["only_on"] = sum(pair["on"]["passed"] and not pair["off"]["passed"] for pair in pairs)
    return summary


def _child_env() -> dict:
    allowed = {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "HOME",
        "USERPROFILE",
        "TEMP",
        "TMP",
        "LANG",
        "VIRTUAL_ENV",
    }
    return {name: value for name, value in os.environ.items() if name.upper() in allowed}


@contextmanager
def _serve(command: list[str], origin: str, folder: Path, log_file: Path):
    _, host, port = _local_origin(origin)
    with suppress(OSError), socket.create_connection((host, port), timeout=0.3):
        raise ValueError("The comparison browser port is already in use.")
    with log_file.open("wb") as log:
        server = subprocess.Popen(
            command,
            cwd=folder,
            env=_child_env(),
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=os.name != "nt",
        )
        try:
            for _ in range(80):
                if server.poll() is not None:
                    raise ValueError("The comparison server exited before it was ready.")
                with suppress(OSError), socket.create_connection((host, port), timeout=0.3):
                    break
                time.sleep(0.25)
            else:
                raise ValueError("The comparison server did not open the configured port.")
            yield
        finally:
            if os.name == "nt" and server.poll() is None:
                subprocess.run(["taskkill", "/PID", str(server.pid), "/T", "/F"], capture_output=True, timeout=10)
            elif os.name != "nt":
                with suppress(ProcessLookupError):
                    os.killpg(server.pid, signal.SIGKILL)
            server.kill()
            server.wait(timeout=10)
