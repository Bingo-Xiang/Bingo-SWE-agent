import json

from minisweagent.bingo.context import ContextConfig, ContextManager


def test_context_shortens_long_history_without_mutating_trajectory_or_splitting_tool_pairs():
    messages = [{"role": "system", "content": "Stay in the repository."}, {"role": "user", "content": "Fix a bug."}]
    for index in range(4):
        call_id = f"read-{index}"
        messages.extend(
            [
                {"role": "assistant", "tool_calls": [{"id": call_id}], "content": "Read documentation."},
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": f"https://docs.example/{index}\n" + "evidence " * 200,
                },
            ]
        )
    original = json.dumps(messages)

    def token_estimate(items: list[dict]) -> int:
        return len(json.dumps(items)) // 4

    config = ContextConfig(trigger_tokens=300, keep_recent_turns=1, summary_chars=1800)
    enabled = ContextManager(config)
    disabled = ContextManager(config.model_copy(update={"enabled": False}))
    assert disabled.prepare(messages, token_estimate) is messages
    compressed = enabled.prepare(messages, token_estimate)
    assert compressed[:2] == messages[:2] and compressed[-2:] == messages[-2:]
    assert "https://docs.example/2" in compressed[2]["content"]
    assert json.dumps(messages) == original
    assert enabled.metrics()["compactions"] == 1
    assert enabled.metrics()["peak_input_estimate"] < disabled.metrics()["peak_input_estimate"]
