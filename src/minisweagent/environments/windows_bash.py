"""Execute Bash commands through Git Bash on Windows.

This environment is intended for local development when WSL or Docker is not
available. It does not provide filesystem isolation and must not be used as a
sandbox for untrusted code.
"""

import os
import platform
import shutil
import subprocess
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from minisweagent.exceptions import Submitted
from minisweagent.utils.serialize import recursive_merge


def _find_bash() -> str:
    git = shutil.which("git.exe")
    candidates = [
        os.getenv("MSWEA_BASH_EXECUTABLE", ""),
        str(Path(git).parent.parent / "bin" / "bash.exe") if git else "",
        r"D:\git\Git\bin\bash.exe",
        r"C:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files\Git\usr\bin\bash.exe",
        shutil.which("bash.exe") or "",
        shutil.which("bash") or "",
    ]
    wsl_launcher = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "bash.exe"
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and Path(candidate).resolve() != wsl_launcher.resolve():
            return candidate
    raise RuntimeError(
        "Git Bash was not found. Install Git for Windows or set MSWEA_BASH_EXECUTABLE "
        "to the absolute path of bash.exe."
    )


class WindowsBashEnvironmentConfig(BaseModel):
    cwd: str = ""
    """Working directory for commands. Empty means the current process directory."""
    env: dict[str, str] = {}
    """Additional environment variables."""
    timeout: int = 30
    """Timeout for one command in seconds."""
    bash_executable: str = ""
    """Git Bash executable. Empty enables auto-discovery."""


class WindowsBashEnvironment:
    """A non-isolated Windows adapter for Bash-based mini-SWE-agent development."""

    def __init__(self, *, config_class: type = WindowsBashEnvironmentConfig, **kwargs):
        self.config = config_class(**kwargs)
        self.bash_executable = self.config.bash_executable or _find_bash()

    def execute(self, action: dict, cwd: str = "", *, timeout: int | None = None) -> dict[str, Any]:
        command = action.get("command", "")
        working_directory = cwd or self.config.cwd or os.getcwd()
        process_env = os.environ | self.config.env

        process = subprocess.Popen(
            [self.bash_executable, "-lc", command],
            cwd=working_directory,
            env=process_env,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )

        try:
            stdout, _ = process.communicate(timeout=timeout or self.config.timeout)
            output = {"output": stdout, "returncode": process.returncode, "exception_info": ""}
        except subprocess.TimeoutExpired:
            self._kill_process_tree(process.pid)
            stdout, _ = process.communicate()
            output = {
                "output": stdout or "",
                "returncode": -1,
                "exception_info": f"Command timed out after {timeout or self.config.timeout} seconds",
                "extra": {"exception_type": "TimeoutExpired"},
            }
        except Exception as error:
            output = {
                "output": "",
                "returncode": -1,
                "exception_info": f"An error occurred while executing the command: {error}",
                "extra": {"exception_type": type(error).__name__, "exception": str(error)},
            }

        self._check_finished(output)
        return output

    @staticmethod
    def _kill_process_tree(process_id: int) -> None:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(process_id), "/T", "/F"],
                capture_output=True,
                check=False,
            )
        else:
            os.kill(process_id, 9)

    def _check_finished(self, output: dict) -> None:
        lines = output.get("output", "").lstrip().splitlines(keepends=True)
        if lines and lines[0].strip() == "COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT" and output["returncode"] == 0:
            submission = "".join(lines[1:])
            raise Submitted(
                {
                    "role": "exit",
                    "content": submission,
                    "extra": {"exit_status": "Submitted", "submission": submission},
                }
            )

    def get_template_vars(self, **kwargs) -> dict[str, Any]:
        return recursive_merge(
            self.config.model_dump(),
            platform.uname()._asdict(),
            {"is_windows_bash": True},
            kwargs,
        )

    def serialize(self) -> dict:
        return {
            "info": {
                "config": {
                    "environment": self.config.model_dump(mode="json"),
                    "environment_type": f"{self.__class__.__module__}.{self.__class__.__name__}",
                    "bash_executable": self.bash_executable,
                }
            }
        }
