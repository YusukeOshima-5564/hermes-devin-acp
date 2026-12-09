"""ACP-03: a conversation keeps its ACP session, and every unsafe continuation is refused.

Two layers are pinned here:

* ``SessionRecord.reuse_verdict`` as a table — the policy, with no process and no clock;
* the real client against the fake CLI — one ``session/new`` for three turns of one conversation,
  and a fresh session (with the full history) for a different conversation, model, edited history,
  or a turn that failed.

Reuse is opt-in (``HERMES_DEVIN_ACP_SESSION_REUSE=1``) and sits on the resident transport. The
default remains one session per turn, because continuing a session is only safe once ACP-04 can
prove the history it holds is the history Hermes means.
"""

from __future__ import annotations

import sys

import pytest

from tests.acp_measure import read_events, summarize

pytestmark = pytest.mark.usefixtures("hermes_root")

MODEL = "claude-opus-medium"
OTHER_MODEL = "claude-opus-high"
HISTORY = (("user", "first"),)
CONTINUATION = HISTORY + (("assistant", "pong"), ("user", "second"))


def make_record(module, **overrides):
    kwargs = {
        "session_id": "s-1", "model": MODEL, "tools_fingerprint": "tools", "cwd": "c:/w",
        "generation": 1, "sent_history": HISTORY, "last_response": "pong", "state": "ready",
    }
    kwargs.update(overrides)
    return module.SessionRecord(**kwargs)


@pytest.mark.parametrize(
    ("case", "messages", "overrides", "expected"),
    [
        ("plain continuation", CONTINUATION, {}, (True, "reuse")),
        ("model changed", CONTINUATION, {"model": OTHER_MODEL}, (False, "model_changed")),
        ("tools changed", CONTINUATION, {"tools_fingerprint": "other"}, (False, "tools_changed")),
        ("workspace changed", CONTINUATION, {"cwd": "c:/other"}, (False, "cwd_changed")),
        ("process restarted", CONTINUATION, {"generation": 2}, (False, "connection_generation_changed")),
        ("session busy", CONTINUATION, {"state": "in-flight"}, (False, "state:in-flight")),
        ("session invalidated", CONTINUATION, {"state": "invalid"}, (False, "state:invalid")),
        ("history edited", (("user", "first, edited"), ("assistant", "pong"), ("user", "x")), {},
         (False, "history_prefix_mismatch")),
        ("history compressed", (("user", "summary"), ("assistant", "pong"), ("user", "x")), {},
         (False, "history_prefix_mismatch")),
        ("assistant reply differs", HISTORY + (("assistant", "something else"), ("user", "x")), {},
         (False, "assistant_reply_mismatch")),
        ("tool round trip", HISTORY + (("assistant", "pong"), ("tool", "result"), ("user", "x")), {},
         (False, "unsupported_tail:3")),
        ("two new turns at once", HISTORY + (("assistant", "pong"), ("user", "a"), ("user", "b")), {},
         (False, "unsupported_tail:3")),
        ("nothing sent yet", HISTORY, {"sent_history": ()}, (False, "nothing_sent_yet")),
    ],
)
def test_reuse_policy_table(plugin_module, case, messages, overrides, expected):
    # ``state``/``sent_history`` describe the stored session; the rest describe the request that
    # arrives now, which is what the policy compares against the record.
    record = make_record(plugin_module, **{k: v for k, v in overrides.items() if k in {"state", "sent_history"}})
    got = record.reuse_verdict(
        messages=messages,
        model=overrides.get("model", MODEL),
        tools_fingerprint=overrides.get("tools_fingerprint", "tools"),
        cwd=overrides.get("cwd", "c:/w"),
        generation=overrides.get("generation", 1),
    )
    assert got == expected, case


@pytest.fixture
def session_client(devin, providers, monkeypatch):
    """A resident client with session reuse switched on, and a clean registry per test."""
    monkeypatch.setenv("HERMES_DEVIN_ACP_SESSION_REUSE", "1")
    module = sys.modules[type(providers.get_provider_profile("devin-acp")).__module__]
    module.session_registry().clear()
    client = devin()
    yield client, module
    module.session_registry().clear()


def ask(client, messages, model=MODEL):
    return client.chat.completions.create(model=model, messages=messages, timeout=60)


def prompts(fake_devin) -> list[str]:
    return [event["prompt"] for event in read_events(fake_devin.log) if "prompt" in event]


def test_a_continuing_conversation_opens_one_session(session_client, fake_devin):
    client, _ = session_client
    history: list[dict] = [{"role": "user", "content": "first"}]
    response = ask(client, list(history))
    for text in ("second", "third"):
        history.append({"role": "assistant", "content": response.choices[0].message.content})
        history.append({"role": "user", "content": text})
        response = ask(client, list(history))

    summary = summarize(read_events(fake_devin.log))
    assert summary["counts"]["session/new"] == 1, "one session answers the whole conversation"
    assert summary["counts"]["session/prompt"] == 3
    assert summary["counts"]["session/set_config_option"] == 1, "the model is bound once"
    assert len(summary["sessions"]) == 1

    sent = prompts(fake_devin)
    assert "first" in sent[0]
    assert sent[1].strip() == "second", "a continued turn sends only the new user message"
    assert sent[2].strip() == "third"


def test_a_different_conversation_gets_its_own_session(session_client, fake_devin):
    client, _ = session_client
    ask(client, [{"role": "user", "content": "conversation A"}])
    ask(client, [{"role": "user", "content": "conversation B"}])

    summary = summarize(read_events(fake_devin.log))
    assert summary["counts"]["session/new"] == 2
    assert len(summary["sessions"]) == 2


def test_a_different_model_gets_its_own_session(session_client, fake_devin):
    client, _ = session_client
    first = ask(client, [{"role": "user", "content": "hello"}])
    ask(
        client,
        [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": first.choices[0].message.content},
            {"role": "user", "content": "hello again"},
        ],
        model=OTHER_MODEL,
    )

    summary = summarize(read_events(fake_devin.log))
    assert summary["counts"]["session/new"] == 2
    assert summary["counts"]["session/set_config_option"] == 2


def test_an_edited_history_gets_a_fresh_session_with_the_whole_history(session_client, fake_devin):
    client, _ = session_client
    first = ask(client, [{"role": "user", "content": "first"}])
    reply = first.choices[0].message.content
    ask(client, [{"role": "user", "content": "first"}, {"role": "assistant", "content": reply},
                 {"role": "user", "content": "second"}])
    # Rewrite what the assistant said: the session's own history no longer matches Hermes'.
    ask(client, [{"role": "user", "content": "first"}, {"role": "assistant", "content": "edited"},
                 {"role": "user", "content": "third"}])

    summary = summarize(read_events(fake_devin.log))
    # Turn 1 opens a session, turn 2 continues it, turn 3 cannot (its history was rewritten).
    assert summary["counts"]["session/new"] == 2
    assert summary["counts"]["session/prompt"] == 3
    last_prompt = prompts(fake_devin)[-1]
    assert "first" in last_prompt and "edited" in last_prompt, "the new session receives the full history"


def test_a_failed_turn_is_not_continued(session_client, fake_devin, tmp_path, monkeypatch):
    import json

    # A running child cannot see env changes, so the fault is toggled through a control file.
    control = tmp_path / "control.json"
    monkeypatch.setenv("FAKE_DEVIN_CONTROL", str(control))
    control.write_text(json.dumps({"prompt_error": ""}), encoding="utf-8")

    client, module = session_client
    first = ask(client, [{"role": "user", "content": "first"}])
    history = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": first.choices[0].message.content},
        {"role": "user", "content": "second"},
    ]
    control.write_text(json.dumps({"prompt_error": "rpc"}), encoding="utf-8")
    with pytest.raises(RuntimeError):
        ask(client, history)  # a continuation whose outcome is unknown

    control.write_text(json.dumps({"prompt_error": ""}), encoding="utf-8")
    ask(client, history)  # the retry must not continue the failed session

    summary = summarize(read_events(fake_devin.log))
    assert summary["counts"]["session/new"] == 2, "the failed session is replaced, not reused"
    assert summary["counts"]["session/prompt"] == 3
    assert "invalid" in {row["state"] for row in module.session_registry().snapshot()}
    assert "first" in prompts(fake_devin)[-1], "the replacement session receives the full history"


def test_reuse_is_off_by_default(devin, fake_devin, monkeypatch):
    monkeypatch.delenv("HERMES_DEVIN_ACP_SESSION_REUSE", raising=False)
    client = devin()
    first = ask(client, [{"role": "user", "content": "one"}])
    ask(client, [{"role": "user", "content": "one"},
                 {"role": "assistant", "content": first.choices[0].message.content},
                 {"role": "user", "content": "two"}])

    summary = summarize(read_events(fake_devin.log))
    assert summary["counts"]["session/new"] == 2, "without the opt-in every turn opens a session"
