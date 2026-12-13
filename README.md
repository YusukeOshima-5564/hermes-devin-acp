# Hermes Devin ACP

Use the models available to your Devin account directly from
[Hermes Agent](https://github.com/NousResearch/hermes-agent). The provider runs
the official Devin CLI over ACP, keeps authentication in the CLI, and appears as
**Devin Subscription** in Hermes' `/model` picker.

> [!IMPORTANT]
> This project does not share a Devin subscription. Every user must authenticate
> with an account they are authorized to use. Usage and charges are controlled by
> that account's Devin plan.

## Quick start

You need Hermes Agent v0.23.2 or newer (`hermes update`). Then install the
official Devin CLI, authenticate, and install this provider:

```bash
curl -fsSL https://cli.devin.ai/install.sh | bash
devin auth login
curl -fsSL https://raw.githubusercontent.com/raffr85/hermes-devin-acp/v0.3.2/install.sh | bash
```

Restart Hermes, run `/model`, and select **Devin Subscription**.

To inspect the installer before running it:

```bash
git clone https://github.com/raffr85/hermes-devin-acp.git
cd hermes-devin-acp
./install.sh
```

## Requirements

- macOS or Linux
- `bash` and, for the one-line install, `curl`
- Hermes Agent >= v0.23.2 (the first release with the public ACP client
  `agent.acp_client.ACPClient` and the `login_args` provider field)
- the official `devin` CLI in `PATH`
- an authenticated Devin account (`devin auth login`)

The installer copies two files to
`${HERMES_HOME:-$HOME/.hermes}/plugins/model-providers/devin-acp` and never
modifies Hermes itself. It fails with an actionable message when the Devin CLI
is missing or the Hermes checkout at `${HERMES_AGENT_ROOT:-$HERMES_HOME/hermes-agent}`
is older than v0.23.2, and only warns when the CLI is installed but
not logged in (`devin auth status` exits 0 either way; the installer reads its
output). Re-running it updates the plugin in place.

## Usage

Select a Devin model through `/model` and use Hermes' thinking selector to
choose its reasoning level. For example:

```text
/model swe-2.1 --provider devin-acp --reasoning high
```

The catalog comes from `devin models list --format json` (falling back to the
plain-text listing, then to a small built-in list), so available models vary by
account and over time. The plugin groups thinking variants in the picker and
passes the corresponding Devin model ID to `devin acp --model`. Explicit Devin
variant IDs still work when entered directly. Selecting the bare `devin-acp`
entry lets the CLI pick its default model.

## Configuration

The defaults work for standard installations. These optional variables override
them:

```bash
export HERMES_DEVIN_ACP_COMMAND=/absolute/path/to/devin   # or DEVIN_CLI_PATH
export HERMES_DEVIN_ACP_ARGS='acp --cloud'                 # shell-split; default: acp
```

`--model` is only appended when the arguments do not already carry `--model`
or `--cloud`. Set `HERMES_HOME` if Hermes uses a non-default data directory and
`HERMES_AGENT_ROOT` if the Hermes checkout is not at `$HERMES_HOME/hermes-agent`.
To install a specific provider release through the remote installer, set
`HERMES_DEVIN_ACP_VERSION`, for example `v0.3.2`.

### Keeping the CLI warm (opt-in)

By default every model call starts its own `devin acp` process, which is simple
and stateless. Two opt-in transports cut that fixed cost; both are off unless you
ask for them, and either can be turned off again by unsetting the variable.

```bash
export HERMES_DEVIN_ACP_RESIDENT=1        # one process, initialized once, reused across turns
export HERMES_DEVIN_ACP_SESSION_REUSE=1   # also keep the ACP session for the same conversation
```

`SESSION_REUSE` needs `RESIDENT` and only continues a session when the history
Hermes sends is provably the continuation of what that session produced — the
assistant reply it gave, plus any tool results, plus one new user message. A
different model, workspace, tool schema, system instruction, edited or compressed
history, a failed turn, or a process that was restarted all open a fresh session
with the full history instead. A continued turn sends only the messages the
session has not seen.

Limits and knobs for the resident transport:

```bash
export HERMES_DEVIN_ACP_IDLE_TIMEOUT=900   # seconds unused before the process is closed
export HERMES_DEVIN_ACP_MAX_PROCESSES=4    # least recently used is closed past this
```

Rolling back is one variable: unset `HERMES_DEVIN_ACP_RESIDENT` (and
`HERMES_DEVIN_ACP_SESSION_REUSE`) to return to the stateless path. Nothing is
persisted between Hermes runs, and a turn whose outcome is unknown — timeout,
crash, cancellation — is never retried; the next turn starts clean.

### Tool permissions

Devin decides which tool calls it runs without asking, and this provider leaves
that decision to the CLI's own `--permission-mode`. The default adds no flag, so
nothing changes for existing users.

| Mode | What runs without asking | Notes |
|---|---|---|
| `normal` (default) | read-only | no flag is passed; edits and commands ask |
| `accept-edits` | edits as well | commands still ask |
| `smart` | whatever Devin judges safe | destructive actions still ask |
| `dangerous` | every tool | **no confirmation at all** |
| `autonomous` | every tool inside Devin's sandbox | pair with `--sandbox`; needs the CLI to support it |

Set it where you set the rest of the plugin's settings, or per environment:

```bash
hermes plugins config devin-acp          # "Devin permission mode: normal"
export HERMES_DEVIN_ACP_PERMISSION_MODE=dangerous   # overrides the setting
```

`HERMES_DEVIN_ACP_ARGS` remains the raw escape hatch; an explicit
`--permission-mode` there is never duplicated. **`dangerous` and `autonomous` let
the agent run commands and change files in the session's working directory with
no confirmation** — use them only in a directory you would hand to a shell. To
roll back, set the mode back to `normal` or unset the variable.

### Streaming and reasoning

Chunks are forwarded as the CLI sends them: `agent_message_chunk` becomes a
`content` delta, `agent_thought_chunk` becomes a `reasoning_content` delta, and
the last chunk carries the tool calls with no text — the text was already
streamed, so nothing is shown twice. A response that is a tool call arrives as
text (`<tool_call>{…}</tool_call>`), so the first text is held back until it is
clear it is not one; a tool turn streams nothing and returns the parsed call.

One limit belongs to Hermes, not to this provider: its `_should_stream()` treats
`acp://` providers as non-streaming, so the Desktop surface still receives the
whole answer at the end. This path serves callers that ask `stream=True`
directly, and is what a Hermes change would switch on. Reasoning is only visible
when the CLI sends `agent_thought_chunk`; when it does not, the answer simply has
no `reasoning_content`, which is the honest report rather than an empty pane.
`client.last_stream_timings` records the first message, the first thought and the
completion, in seconds from the request.

Hermes also has a say when Devin asks mid-turn (`session/request_permission`).
By default Hermes answers `cancelled`, which is what this provider did before the
setting existed. Opt in per kind, and the answer is `selected` only for those
requests — never remembered, so nothing carries into another session:

```bash
hermes plugins config devin-acp     # "Hermes-side permission requests to approve"
export HERMES_DEVIN_ACP_AUTO_APPROVE=execute   # or execute,edit,read
```

## Update and uninstall

Run the install command again to update. Remove only this provider with:

```bash
curl -fsSL https://raw.githubusercontent.com/raffr85/hermes-devin-acp/v0.3.2/uninstall.sh | bash
```

## Troubleshooting

**`Devin CLI was not found`** — install it and open a new shell so `devin` is in
`PATH`.

**`Devin CLI is not authenticated`** — run `devin auth login`, then retry.
Hermes' provider setup reports the same login state from `devin auth status`.

**`is older than v0.23.2`**
— run `hermes update`. If Hermes lives outside `$HERMES_HOME/hermes-agent`, set
`HERMES_AGENT_ROOT` before installing.

**The model calls a tool that does not exist, or calls nothing at all** — the tool
section used to show the schemas without the `function` wrapper its own instruction
demanded, so models copied the shape they saw. It is now rendered in the output
shape with the exact names listed. If a name still looks invented (`skill`,
`todo_write`, `webfetch`), it is not in the list the model was given: Hermes answers
`Tool '…' does not exist` and the call never runs.

**A tool call silently does not run, and the answer says it was skipped** — the
model wrote a `<tool_call>` body in a shape the parser does not read (anything but
`{"function": {"name": …}}`). The provider now reads the near-miss shapes and logs
a warning naming any block it still had to drop; look for `Recovered … tool call(s)`
or `Dropped … <tool_call> block(s)` in `agent.log`. A call to a tool name that does
not exist (`webfetch`, `skill`, `todo_write`) is a different problem: the model is
reaching for a name outside the tool list it was given.

**`Devin ACP does not offer model '<id>'; using the session default`** — the id
reached the CLI but the ACP server does not serve it. Family ids and slugs
(`swe-2-1`, `swe-2.1`) are rejected; a variant id works (`swe-2-1-medium`,
`swe-2-1-high`). Check `devin models list --format json` for the `model_uid`
values.

**`Devin ACP session/prompt failed: Please log in to use Devin`** — the CLI
session expired; run `devin auth login` again. Hermes' sign-in hints name the
same command.

**The provider is absent from `/model`** — restart Hermes after installation and
verify that `HERMES_HOME` points to the same Hermes installation you run.

**A turn timed out or the CLI crashed** — the plugin cancels the turn, retires the
process and drops the session; the next turn starts a new process and a new
session. Nothing is retried automatically, so a prompt that may already have run
is never run twice.

**Answers seem to ignore earlier turns with session reuse on** — the session was
dropped and a fresh one received the full history, which is the conservative
path. Check the reason with the diagnostics below before assuming a bug.

**Inspecting recovery state** — `devin_acp.diagnostics()` (the plugin module)
reports each resident process's `pid`, `generation`, `healthy`/`reason`,
`idle_seconds`, each session's `state`/`reason`, and the active limits. It never
contains prompt text or credentials.

## Measuring it yourself

`scripts/e2e_real.py` runs one conversation script through the three transports
and reports wall time, characters sent, process starts and ACP requests. It needs
an authenticated CLI and spends the account's plan, so it is never run in CI:

```bash
HERMES_AGENT_ROOT=/path/to/hermes-agent python scripts/e2e_real.py \
  --model swe-2-1-medium --turns 3 --json out.json
# or one turn, one transport, repeated:
python scripts/e2e_real.py --model swe-2-1-medium --only plain --configs resident
```

Results from one machine are in `docs/e2e-report.md`; the raw runs are in
`docs/e2e-real/`. Read the sample size before quoting a number: at n=3 the model's
own thinking time is larger than the transport difference.

## How it works

The plugin registers an `external_process` `ProviderProfile` named `devin-acp`
(aliases `devin`, `devin-subscription`). Hermes' public ACP client
(`agent.acp_client.ACPClient`) starts `devin acp` over stdio and adapts the
ACP conversation to its normal chat-completions transport; the plugin only adds
the `--model` flag, `devin auth status` parsing for the setup screen, and the
JSON model catalog. Authentication remains inside the official Devin CLI; this
plugin does not read, copy, log, or publish Devin credentials.

## What the plugin does on your machine

Read this before you install.

- **Processes.** The plugin runs the vendor `devin` CLI. It looks for the CLI on
  `PATH`, or at the path set in `HERMES_DEVIN_ACP_COMMAND` or `DEVIN_CLI_PATH`.
  Hermes also looks in `~/.local/bin`. Each model turn starts one
  `devin acp --model <model>` child process over stdio, which exits when the turn
  ends. The setup screen runs `devin auth status`, and the model picker runs
  `devin models list`. The plugin starts no other background process.
- **Network.** The Devin CLI talks to Cognition's servers under your Devin account.
  Turns consume your Devin plan's included quota or on-demand credits. The plugin
  itself makes no network calls and sends no telemetry.
- **Credentials.** The plugin stores no credentials and reads no credential files.
  The CLI uses its own login (`devin auth login`). Every CLI call (model turns,
  `devin auth status` and `devin models list`) gets Hermes' environment minus its
  always-stripped secrets (bot tokens, GitHub auth, infrastructure keys). Model-provider keys in that environment are passed to the
  CLI, as Hermes does for every ACP agent.
- **Files.** When Devin reads or writes a file through ACP, Hermes answers inside
  the working directory it gave the session and applies its own file-safety rules.
  Hermes refuses writes that need interactive approval.
- **Approvals.** Hermes answers every ACP permission request from Devin with
  "cancelled". The plugin never approves anything for you.
- **Commands.** Whatever the Devin CLI runs without asking for permission runs
  locally with your user's permissions. That depends on Devin's own permission
  settings. Review them before you use the provider in a repository with sensitive
  data.

See [SECURITY.md](SECURITY.md) for private vulnerability reporting.

## Contributing

Bug reports and pull requests are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md)
before submitting a change. This independent community project is not affiliated
with or endorsed by Cognition AI or Nous Research.

Released under the [MIT License](LICENSE).
