import json
from types import SimpleNamespace

import pytest

from minisweagent.bingo.context import ContextConfig
from minisweagent.bingo.tools import BingoModel
from minisweagent.bingo.web import WebConfig, WebTools, _page_text, _public_address
from minisweagent.exceptions import FormatError
from minisweagent.models.utils.actions_toolcall import parse_toolcall_actions


def test_web_actions_use_the_same_tool_call_ids_and_validate_before_execution():
    model = BingoModel(model_name="openai/gpt-4o-mini", context=ContextConfig())
    assert [tool["function"]["name"] for tool in model.tools] == ["bash", "web_search", "web_read", "browser"]
    call = SimpleNamespace(id="web-1", function=SimpleNamespace(name="web_search", arguments='{"query":"pathlib"}'))

    actions = parse_toolcall_actions(
        [call], format_error_template="{{ error }}", additional_tools=model.additional_tools
    )
    assert actions == [{"name": "web_search", "arguments": {"query": "pathlib", "limit": 5}, "tool_call_id": "web-1"}]
    [result] = model.format_observation_messages(
        {"extra": {"actions": actions}}, [{"output": "sample", "returncode": 0, "exception_info": ""}]
    )
    assert result["role"] == "tool" and result["tool_call_id"] == "web-1"

    call.function.arguments = json.dumps({"query": "pathlib", "limit": 100})
    with pytest.raises(FormatError):
        parse_toolcall_actions([call], format_error_template="{{ error }}", additional_tools=model.additional_tools)


def test_web_read_rejects_urls_outside_configured_https_origins():
    tools = WebTools(WebConfig())
    for url in (
        "https://unknown.example",
        "http://docs.python.org",
        "https://username@docs.python.org",
        "https://docs.python.org:8080",
    ):
        with pytest.raises(ValueError, match="Only HTTPS"):
            tools.read(url)


def test_web_reader_keeps_visible_text_and_rejects_loopback_addresses():
    assert _page_text(
        "<nav>menu</nav><h1>Title</h1><p>Hello <b>world</b>.</p><script>ignore</script>", "text/html"
    ) == ("Title\nHello world.")
    with pytest.raises(ValueError, match="public addresses"):
        _public_address("127.0.0.1")
