"""ACP-11: the opt-in dump has to show what the model actually received and said.

Without it, "the model never wrote a tool call" and "the call was dropped somewhere" look identical
from the outside — which is exactly the loop the acptest profile ended up in.
"""

from __future__ import annotations

import json

import pytest

pytestmark = pytest.mark.usefixtures("hermes_root")

MODEL = "claude-opus-medium"


def test_nothing_is_written_without_the_variable(plugin_module, tmp_path, monkeypatch):
    monkeypatch.delenv("HERMES_DEVIN_ACP_DUMP", raising=False)
    plugin_module.dump_turn("prompt", "response", model=MODEL, tools=[])
    assert not list(tmp_path.iterdir())


def test_the_prompt_and_response_are_written(plugin_module, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_DEVIN_ACP_DUMP", str(tmp_path / "dump"))
    plugin_module.dump_turn("the prompt", "the response", model=MODEL,
                            tools=[{"type": "function", "function": {"name": "terminal"}}])

    dump = tmp_path / "dump"
    prompts = list(dump.glob("prompt-*.txt"))
    assert [path.read_text(encoding="utf-8") for path in prompts] == ["the prompt"]
    rows = [json.loads(line) for line in (dump / "turns.jsonl").read_text(encoding="utf-8").splitlines()]
    assert rows[0]["response"] == "the response"
    assert rows[0]["tool_count"] == 1
    assert rows[0]["has_tool_call_block"] is False


def test_a_block_is_recorded_as_present(plugin_module, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_DEVIN_ACP_DUMP", str(tmp_path / "dump"))
    plugin_module.dump_turn("p", "<tool_call>{}</tool_call>", model=MODEL, tools=[])
    rows = [json.loads(line) for line in (tmp_path / "dump" / "turns.jsonl").read_text(encoding="utf-8").splitlines()]
    assert rows[0]["has_tool_call_block"] is True


def test_every_turn_is_appended(plugin_module, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_DEVIN_ACP_DUMP", str(tmp_path / "dump"))
    plugin_module.dump_turn("p1", "r1", model=MODEL, tools=[])
    plugin_module.dump_turn("p2", "r2", model=MODEL, tools=[])
    rows = (tmp_path / "dump" / "turns.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["response"] for line in rows] == ["r1", "r2"]
    assert len(list((tmp_path / "dump").glob("prompt-*.txt"))) == 2


def test_a_turn_through_the_client_is_dumped(devin, fake_devin, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_DEVIN_ACP_DUMP", str(tmp_path / "dump"))
    client = devin()
    client.chat.completions.create(model=MODEL, messages=[{"role": "user", "content": "hi"}], timeout=60)

    rows = [json.loads(line) for line in (tmp_path / "dump" / "turns.jsonl").read_text(encoding="utf-8").splitlines()]
    assert rows and rows[0]["prompt_chars"] > 0
    assert rows[0]["response"].startswith("pong from")
