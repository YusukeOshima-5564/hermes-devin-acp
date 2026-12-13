"""ACP-10: the tool section must show the shape the model has to emit.

Hermes renders ``[{"name": …, "description": …, "parameters": …}]`` while the instruction above it
demands ``id/type/function{name,arguments}``. A model copying what it reads writes
``{"name": …, "arguments": …}`` — which the parser reads as zero calls and strips anyway. On the
acptest profile that produced an invented tool name (``skill``) instead of ``terminal``; with the
section re-rendered in the output shape the same conversation calls ``terminal``.
"""

from __future__ import annotations

import json

import pytest

from tests.acp_measure import read_events

pytestmark = pytest.mark.usefixtures("hermes_root")

MODEL = "claude-opus-medium"
SPECS = [
    {"name": "terminal", "description": "Run a shell command.",
     "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}},
    {"name": "read_file", "description": "Read a file.",
     "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
]
PROMPT = (
    "Available tools (OpenAI function schema). When using a tool, emit ONLY <tool_call>{...}</tool_call> "
    "with one JSON object containing id/type/function{name,arguments}. arguments must be a JSON string.\n"
    + json.dumps(SPECS, ensure_ascii=False)
    + "\n\nConversation transcript:\n\nUser:\nhi\n"
)


def test_the_specs_are_rewritten_in_the_output_shape(plugin_module):
    aligned = plugin_module.align_tool_instruction(PROMPT)

    body = aligned.split("so copy it:\n", 1)[1].split("\nExample:", 1)[0]
    wrapped = json.loads(body)
    assert [entry["type"] for entry in wrapped] == ["function", "function"]
    assert [entry["function"]["name"] for entry in wrapped] == ["terminal", "read_file"]
    assert wrapped[0]["function"]["parameters"]["required"] == ["command"]


def test_the_exact_names_are_spelled_out(plugin_module):
    aligned = plugin_module.align_tool_instruction(PROMPT)
    assert "call exactly one of these, spelled exactly as written: terminal, read_file" in aligned


def test_a_copyable_example_is_included(plugin_module):
    aligned = plugin_module.align_tool_instruction(PROMPT)
    assert '<tool_call>{"function": {"name": "terminal"' in aligned


def test_the_transcript_is_untouched(plugin_module):
    aligned = plugin_module.align_tool_instruction(PROMPT)
    assert aligned.endswith("Conversation transcript:\n\nUser:\nhi\n")
    assert "id/type/function{name,arguments}" in aligned, "the instruction itself is kept"


def test_a_prompt_without_tools_is_returned_unchanged(plugin_module):
    plain = "Conversation transcript:\n\nUser:\nhi\n"
    assert plugin_module.align_tool_instruction(plain) == plain


def test_a_malformed_section_is_left_alone(plugin_module):
    broken = '[{"name": "terminal", }]\nConversation transcript:\n'
    assert plugin_module.align_tool_instruction(broken) == broken


def test_the_cli_receives_the_aligned_prompt(devin, fake_devin):
    client = devin()
    tools = [{"type": "function", "function": spec} for spec in SPECS]
    client.chat.completions.create(
        model=MODEL, messages=[{"role": "user", "content": "ls"}], tools=tools, timeout=60)

    prompts = [event["prompt_head"] for event in read_events(fake_devin.log)
               if event.get("method") == "session/prompt" and event.get("prompt_head")]
    assert prompts, "the fake CLI must have received the prompt"
    assert "call exactly one of these, spelled exactly as written: terminal, read_file" in prompts[0]
