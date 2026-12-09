import os
from pathlib import Path

import pytest

from minisweagent.environments.windows_bash import WindowsBashEnvironment, _find_bash

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows Git Bash only")


def test_find_bash():
    assert Path(_find_bash()).is_file()


def test_execute_bash_command():
    result = WindowsBashEnvironment().execute({"command": "printf 'hello\\n'"})
    assert result["returncode"] == 0
    assert result["output"] == "hello\n"


def test_execute_bash_environment_and_pipe():
    env = WindowsBashEnvironment(env={"MINI_TEST_VALUE": "visible"})
    result = env.execute({"command": "printf '%s\\n' \"$MINI_TEST_VALUE\" | grep visible"})
    assert result["returncode"] == 0
    assert result["output"] == "visible\n"


def test_execute_timeout():
    env = WindowsBashEnvironment(timeout=1)
    result = env.execute({"command": "sleep 5"})
    assert result["returncode"] == -1
    assert result["extra"]["exception_type"] == "TimeoutExpired"
