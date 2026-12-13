# Changelog

All notable changes to this project are documented here. This project follows
[Semantic Versioning](https://semver.org/).

## [0.4.0] - 2026-12-09

Everything below is opt-in: with no environment variable and no setting, the
provider behaves exactly as 0.3.2 did.

### Added

- Opt-in resident transport (`HERMES_DEVIN_ACP_RESIDENT=1`): one `devin acp`
  process, initialized once, reused across turns. Measured against the fake CLI,
  three turns drop from three spawns and three handshakes to one each.
- Opt-in session reuse (`HERMES_DEVIN_ACP_SESSION_REUSE=1`): a conversation keeps
  its ACP session, and a continued turn sends only the messages the session has
  not seen — the assistant reply it produced is never re-sent. Model, workspace,
  tool schema, system instruction, edited or compressed history, failed turns and
  restarted processes all open a fresh session with the full history.
- Bounded resources: `HERMES_DEVIN_ACP_IDLE_TIMEOUT` (default 900 s) and
  `HERMES_DEVIN_ACP_MAX_PROCESSES` (default 4, least recently used closed).
- `diagnostics()` on the plugin module: recovery state per process and session,
  with no prompt text and no credentials.
- A `permission_mode` setting (and `HERMES_DEVIN_ACP_PERMISSION_MODE`) that is
  passed as `devin --permission-mode <mode> acp`, so tool calls stop being refused
  when the user asks for it. `normal` stays the default and passes no flag at all;
  `dangerous` and `autonomous` are documented as unsafe and never defaulted.
- True streaming when a caller asks for `stream=True`: `agent_message_chunk` and
  `agent_thought_chunk` are yielded as they arrive (the thought as
  `reasoning_content`), the final chunk carries the tool calls and no repeated
  text, and `last_stream_timings` records the first message, first thought and
  completion. Hermes' own `_should_stream()` still refuses `acp://`, so this is
  opt-in by the caller, not a change to the Desktop surface.
- An `auto_approve_permissions` setting (and `HERMES_DEVIN_ACP_AUTO_APPROVE`) that
  lets Hermes answer `session/request_permission` with `selected` for the listed
  kinds (`execute`, `edit`, `read`). Empty by default, so every request is still
  answered `cancelled`, and an approval is decided per request — it is never
  remembered across sessions.

### Fixed

- The tool section of the prompt now shows the schemas in the shape the model has
  to emit. Hermes renders `[{"name": …, "description": …, "parameters": …}]` while
  its own instruction two lines above demands `id/type/function{name,arguments}`; a
  model copying what it reads wrote `{"name": …, "arguments": …}`, which the parser
  read as zero calls. The list is re-rendered inside a `function` wrapper, the exact
  tool names are spelled out, and a copyable example is included — measured on the
  acptest profile, where the same conversation called an invented `skill` tool
  before this and `terminal` after.
- A `<tool_call>` block whose body is not shaped `{"function": {"name": …}}` used to
  be stripped from the response with no call and no message, so the tool never ran
  and the model reported its own call as skipped. The near-miss shapes
  (`{"name", "arguments"}`, `{"tool", "parameters"}`, `{"name", "args"}`, a JSON
  string of arguments, `name {json}`) are now read, and a block that still cannot
  be parsed is logged as a warning instead of vanishing. The buffered and streamed
  paths both go through it.
- A turn whose outcome is unknown (timeout, crash, cancellation) is never retried:
  the turn is cancelled, its session invalidated and the process retired, so the
  next turn starts clean and an old session id is never reused.
- The fake CLI used by the tests resolves on Windows (it was an extension-less
  bash shim, so the tests silently ran a real, authenticated `devin.EXE`), and CI
  now runs a Windows job.

## [0.3.2] - 2026-12-05

### Fixed

- `devin auth status` and `devin models list` now run with the same environment
  as model turns, so Hermes strips bot, GitHub and infrastructure secrets from
  them too. Before, these two calls inherited Hermes' full environment.

## [0.3.1] - 2026-12-04

### Fixed

- Read Devin's current JSON catalog, which nests selectable models under each
  family's `variants` with a `model_uid`, so the picker lists one entry per model
  instead of one per thinking level, keeps dotted family names such as `swe-2.1`,
  and no longer warns that the CLI "does not offer" a listed model.
- Hermes' thinking selector now picks the matching Devin variant (for example
  `--reasoning high` on `claude-opus` runs `claude-opus-high`). Explicit variant
  IDs keep their own level, and CLI aliases such as `opus` keep Hermes' own
  effort handling.
- A failed `devin models list` is cached for five minutes, so a turn no longer
  re-runs the listing before each request while the CLI is logged out or offline.

## [0.3.0] - 2026-12-04

Breaking: requires Hermes Agent >= v0.23.2. The installer refuses older checkouts.

### Fixed

- Build the client on Hermes' public `agent.acp_client.ACPClient` instead of the
  deprecated `agent.copilot_acp_client.CopilotACPClient` alias, which emitted a
  `DeprecationWarning` on every load and is scheduled for removal.
- Errors now name the provider and its remedies: they read `Devin ACP ... failed`
  instead of `Copilot ACP ... failed`, a missing CLI points to the Devin installer
  instead of GitHub Copilot CLI, and an expired login appends
  ``Run `devin auth login`, then retry.``
- Declare `login_args` on the profile, so Hermes' sign-in hints name
  `devin auth login` instead of `hermes model`.

### Added

- `plugin.yaml` declares `requires_hermes: ">=0.23.2"`, so Hermes skips the
  plugin on older releases instead of failing on first use.
- The README lists what the plugin runs, which servers the CLI talks to, how
  credentials, files and approvals are handled, and what stays up to Devin's own
  permission settings.

### Changed

- The client passes Hermes' reasoning effort through to `ACPClient`. On a Hermes
  release that applies it over ACP (the `thought_level` config option, proposed in
  NousResearch/hermes-agent#77147), `/reasoning` sets Devin's thought level; older
  releases never send it, so nothing changes there.
- The installer checks the Hermes contract (`ACPClient` and `login_args`) instead
  of the package version, which Hermes releases since v0.22.0 report as 0.0.0.
- CI pins the supported Hermes release to v0.23.2.

## [0.2.0] - 2026-09-27

Requires Hermes Agent >= v2026.9.24. Earlier plugin releases targeted a provider
contract that never shipped in Hermes and fail to load on every published version.

### Changed

- Port the provider to the upstream `external_process` contract (`process_command`,
  `process_args`, `process_command_env_vars`, `process_args_env_var`) with the
  `create_client`, `setup_status`, `discover_models`, and `fetch_models` hooks.
- Reuse Hermes' own stdio ACP client instead of shipping a transport; the plugin
  only binds `--model` per request through thread-local state.
- Read the model catalog from `devin models list --format json`, keeping the
  plain-text listing and the built-in list as fallbacks.
- Extend CI to Python 3.10–3.13 and add an integration job that loads
  the plugin through a real Hermes checkout, pinned to the supported release.

### Fixed

- Treat `devin auth status` output as the login verdict; the command exits 0
  when logged out, so the previous check never failed.
- Stop the installer from rejecting compatible Hermes versions; it now checks the
  real contract and the Hermes package version, and warns instead of failing when
  the CLI is installed but not logged in.
- Replace the permissive `ProviderProfile` test stub that hid the contract break.

### Removed

- `install_compat.py` and all in-place patching of Hermes core.

## [0.1.5] - 2026-08-03

- Make the installer detect and repair affected Hermes provider resolvers.
- Keep installation idempotent and avoid requiring manual `config.yaml` edits.
- Validate exact external ACP provider selection through regression tests.

## [0.1.4] - 2026-08-02

### Fixed

- Bind the model selected in Hermes to each Devin ACP process with
  `devin acp --model <selected-model>`.
- Use the provider-neutral external ACP client contract so Hermes can identify
  the integration as Devin instead of Copilot.

## [0.1.3] - 2026-08-02

### Changed

- Pin the documented remote install and uninstall commands to an immutable
  release tag.
- Make the remote installer's default source the current tagged release.
- Document every local validation command used by CI.

## [0.1.2] - 2026-08-02

### Fixed

- Isolate the Hermes provider contract in tests so the full CI matrix can run
  independently of a Hermes installation.

## [0.1.1] - 2026-08-02

### Fixed

- Make formatting and shell checks portable across local and CI environments.

## [0.1.0] - 2026-08-02

### Added

- Initial public release of the Devin ACP model provider for Hermes Agent.
- Installer, uninstaller, tests, CI, release automation, and OSS community
  documentation.

[0.3.2]: https://github.com/raffr85/hermes-devin-acp/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/raffr85/hermes-devin-acp/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/raffr85/hermes-devin-acp/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/raffr85/hermes-devin-acp/compare/v0.1.5...v0.2.0
[0.1.5]: https://github.com/raffr85/hermes-devin-acp/compare/v0.1.4...v0.1.5
[0.1.4]: https://github.com/raffr85/hermes-devin-acp/compare/v0.1.3...v0.1.4
[0.1.3]: https://github.com/raffr85/hermes-devin-acp/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/raffr85/hermes-devin-acp/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/raffr85/hermes-devin-acp/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/raffr85/hermes-devin-acp/releases/tag/v0.1.0
