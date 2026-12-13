"""ACP-09: a ``<tool_call>`` block in a near-miss shape must not vanish silently.

Hermes' ``extract_tool_calls_from_text`` only accepts ``{"function": {"name": ...}}``. Anything else
parses to zero calls with no error, so the tool never runs and the model — seeing nothing happen —
reports its own calls as "skipped". These pin the tolerant fallback and its warning.
"""

from __future__ import annotations

import json
import logging

import pytest

pytestmark = pytest.mark.usefixtures("hermes_root")

MODEL = "claude-opus-medium"
BLOCK = "<tool_call>{}</tool_call>"


def block(payload: str) -> str:
    return BLOCK.format(payload)


# -- the tolerant parser --------------------------------------------------

def test_a_bare_name_and_arguments_is_parsed(plugin_module):
    text = "確認します。" + block('{"name": "terminal", "arguments": {"command": "ls"}}') + "続けます。"
    calls, cleaned, unparsed = plugin_module.tolerant_tool_calls(text)

    assert [(call.function.name, call.function.arguments) for call in calls] == [
        ("terminal", json.dumps({"command": "ls"}, ensure_ascii=False))
    ]
    assert "<tool_call>" not in cleaned and "確認します。" in cleaned and "続けます。" in cleaned
    assert unparsed == 0


def test_two_bare_calls_are_both_parsed(plugin_module):
    text = block('{"name": "terminal", "arguments": {"command": "ls"}}') + block(
        '{"name": "read_file", "arguments": {"path": "a.txt"}}')
    calls, _cleaned, _unparsed = plugin_module.tolerant_tool_calls(text)
    assert [call.function.name for call in calls] == ["terminal", "read_file"]


@pytest.mark.parametrize(
    "payload, expected_name, expected_arguments",
    [
        ('{"tool": "terminal", "parameters": {"command": "ls"}}', "terminal", {"command": "ls"}),
        ('{"name": "terminal", "args": {"command": "ls"}}', "terminal", {"command": "ls"}),
        ('{"tool": "terminal", "args": {"command": "ls"}}', "terminal", {"command": "ls"}),
        ('{"name": "terminal", "arguments": "{\\"command\\": \\"ls\\"}"}', "terminal", {"command": "ls"}),
    ],
)
def test_other_near_miss_shapes_are_parsed(plugin_module, payload, expected_name, expected_arguments):
    calls, _cleaned, _unparsed = plugin_module.tolerant_tool_calls(block(payload))
    assert len(calls) == 1
    assert calls[0].function.name == expected_name
    assert json.loads(calls[0].function.arguments) == expected_arguments


def test_a_name_then_json_body_is_parsed(plugin_module):
    calls, _cleaned, _unparsed = plugin_module.tolerant_tool_calls(block('terminal {"command": "ls"}'))
    assert len(calls) == 1
    assert calls[0].function.name == "terminal"
    assert json.loads(calls[0].function.arguments) == {"command": "ls"}


def test_the_function_shape_still_parses(plugin_module):
    calls, _cleaned, _unparsed = plugin_module.tolerant_tool_calls(
        block('{"function": {"name": "terminal", "arguments": {"command": "ls"}}}'))
    assert len(calls) == 1
    assert calls[0].function.name == "terminal"


def test_an_unparseable_block_is_counted_and_kept(plugin_module):
    text = block("this is not json at all")
    calls, cleaned, unparsed = plugin_module.tolerant_tool_calls(text)
    assert calls == []
    assert unparsed == 1
    assert cleaned == text, "an unparseable block is evidence; it is not hidden from the user"


# -- the completion-level repair ------------------------------------------

def test_a_bare_tool_call_reaches_the_completion(devin, fake_devin, tmp_path, monkeypatch):
    """The fake returns ``{"name": …, "arguments": …}`` verbatim, which Hermes' parser ignores."""
    control = tmp_path / "control.json"
    control.write_text(json.dumps({
        "tool_call": json.dumps({"name": "shell", "arguments": {"command": "ls"}}),
    }), encoding="utf-8")
    monkeypatch.setenv("FAKE_DEVIN_CONTROL", str(control))
    client = devin()
    completion = client.chat.completions.create(
        model=MODEL, messages=[{"role": "user", "content": "ls"}], timeout=60)
    message = completion.choices[0].message
    assert [call.function.name for call in (message.tool_calls or [])] == ["shell"]
    assert json.loads(message.tool_calls[0].function.arguments) == {"command": "ls"}
    assert "<tool_call>" not in (message.content or "")
    assert completion.choices[0].finish_reason == "tool_calls"


def test_a_bare_tool_call_reaches_a_streamed_turn(devin, fake_devin, tmp_path, monkeypatch):
    control = tmp_path / "control.json"
    control.write_text(json.dumps({
        "tool_call": json.dumps({"name": "shell", "arguments": {"command": "ls"}}),
    }), encoding="utf-8")
    monkeypatch.setenv("FAKE_DEVIN_CONTROL", str(control))
    client = devin()

    chunks = list(client.chat.completions.create(
        model=MODEL, messages=[{"role": "user", "content": "ls"}], timeout=60, stream=True))
    final = [c for c in chunks if c.choices][-1]
    assert [call.function.name for call in (final.choices[0].delta.tool_calls or [])] == ["shell"]
    assert final.choices[0].finish_reason == "tool_calls"
    streamed = "".join(c.choices[0].delta.content or "" for c in chunks if c.choices)
    assert "<tool_call>" not in streamed, "the raw block must not be streamed as text"


def test_an_unparseable_block_raises_a_warning(devin, fake_devin, tmp_path, monkeypatch, caplog):
    control = tmp_path / "control.json"
    control.write_text(json.dumps({"tool_call": "not json"}), encoding="utf-8")
    monkeypatch.setenv("FAKE_DEVIN_CONTROL", str(control))
    client = devin()

    with caplog.at_level(logging.WARNING):
        completion = client.chat.completions.create(
            model=MODEL, messages=[{"role": "user", "content": "ls"}], timeout=60)

    assert not (completion.choices[0].message.tool_calls or [])
    assert any("tool_call" in record.getMessage().lower() for record in caplog.records), \
        "a dropped tool call must be visible in the log"
