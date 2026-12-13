"""Devin subscription provider for Hermes Agent via ACP.

Hermes spawns ``devin acp`` over stdio for every turn through the upstream
``external_process`` provider contract (``process_command``/``process_args`` on
``ProviderProfile`` plus ``create_client``/``discover_models``/``setup_status``).
Authentication stays inside the official Devin CLI.
"""

from __future__ import annotations

import atexit
import collections
import contextlib
import datetime
import hashlib
import itertools
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from providers import register_provider
from providers.base import ProviderProfile

PROVIDER_ID = "devin-acp"
logger = logging.getLogger(__name__)
DEFAULT_COMMAND = "devin"
DEFAULT_ARGS: tuple[str, ...] = ("acp",)
COMMAND_ENV_VARS: tuple[str, ...] = ("HERMES_DEVIN_ACP_COMMAND", "DEVIN_CLI_PATH")
ARGS_ENV_VAR = "HERMES_DEVIN_ACP_ARGS"
LOGIN_ARGS: tuple[str, ...] = ("auth", "login")
PERMISSION_MODE_ENV_VAR = "HERMES_DEVIN_ACP_PERMISSION_MODE"
PERMISSION_MODE_SETTING = "permission_mode"
PERMISSION_MODES: tuple[str, ...] = ("normal", "accept-edits", "smart", "dangerous", "autonomous")
DEFAULT_PERMISSION_MODE = "normal"
#: Modes that let the agent act without asking — documented as dangerous, never a default.
UNSAFE_PERMISSION_MODES: tuple[str, ...] = ("dangerous", "autonomous")
AUTO_APPROVE_ENV_VAR = "HERMES_DEVIN_ACP_AUTO_APPROVE"
AUTO_APPROVE_SETTING = "auto_approve_permissions"
#: Permission request kinds Hermes may approve on Devin's behalf.
PERMISSION_KINDS: tuple[str, ...] = ("execute", "edit", "read")
#: ``plugins.entries.<id>.settings`` — the loader keys the entry by manifest key or name.
# How Hermes keys this plugin's ``plugins.entries`` block depends on how it was installed:
# ``model-providers/devin-acp`` is the install-path form a profile ends up with, the bare names are
# what the manifest and ``hermes plugins config`` use. All of them are read, in this order.
PLUGIN_SETTING_IDS: tuple[str, ...] = (
    "devin-acp", "hermes-devin-acp", "model-providers/devin-acp",
)
CLI_TIMEOUT_SECONDS = 8.0
CATALOG_TTL_SECONDS = 300.0

_TEXT_MODEL_LINE = re.compile(r"^ {2}(\S+)(?: {2,}(.*\S))?\s*$")
_TEXT_FAMILY_HEADER = re.compile(r"^\S.* \(([^\s()]+)\)\s*$")
_LOGGED_OUT_MARKERS = ("not logged in", "not authenticated", "auth login")
_ID_KEYS = ("model_uid", "id", "slug", "model_id", "model", "name")
_LABEL_KEYS = ("display_name", "displayName", "label", "title", "name")
_NOTE_KEYS = ("note", "description", "aliases")
_EFFORT_SUFFIX = re.compile(r"-(none|minimal|low|medium|high|xhigh|max|thinking)((?:-(?:fast|priority|lightning|1m))*)$")
_EFFORT_LABEL = re.compile(
    r"\s+(?:No Thinking|(?:Minimal|Low|Medium|High|XHigh|Max)(?: Thinking)?|Thinking)\b",
    re.IGNORECASE,
)


def resolve_command() -> str:
    """Executable name or path, honoring the override environment variables."""
    for var in COMMAND_ENV_VARS:
        value = os.getenv(var, "").strip()
        if value:
            return value
    return DEFAULT_COMMAND


def plugin_setting(key: str, default: Any = None) -> Any:
    """One value under ``plugins.entries.<id>.settings``, from the active profile's config.

    Read on every call, so ``hermes plugins config devin-acp`` applies to the next spawn without a
    restart. Unreadable config, a missing entry and a missing key all mean "not set".
    """
    try:
        from collections.abc import Mapping

        from hermes_cli.config import load_config_readonly

        value: Any = load_config_readonly()
    except Exception:  # noqa: BLE001 - an unreadable config means "not set", never a failed spawn
        return default
    for plugin_id in PLUGIN_SETTING_IDS:
        candidate: Any = value
        for segment in ("plugins", "entries", plugin_id, "settings", key):
            if not isinstance(candidate, Mapping) or segment not in candidate:
                candidate = None
                break
            candidate = candidate[segment]
        if candidate is not None:
            return candidate
    return default


def permission_mode() -> str:
    """``devin --permission-mode`` value: explicit environment, then plugin setting, then normal.

    An unknown value falls back to ``normal`` rather than reaching the CLI, and ``normal`` means the
    flag is not passed at all — existing users keep byte-identical launch arguments.
    """
    for raw in (os.getenv(PERMISSION_MODE_ENV_VAR, ""), plugin_setting(PERMISSION_MODE_SETTING, "")):
        mode = str(raw or "").strip().lower()
        if mode:
            return mode if mode in PERMISSION_MODES else DEFAULT_PERMISSION_MODE
    return DEFAULT_PERMISSION_MODE


def auto_approve_kinds() -> frozenset[str]:
    """Permission request kinds Hermes answers ``selected`` for; empty means deny (the default)."""
    raw = os.getenv(AUTO_APPROVE_ENV_VAR, "")
    if not str(raw or "").strip():
        raw = plugin_setting(AUTO_APPROVE_SETTING, "")
    kinds = {part.strip().lower() for part in str(raw or "").replace(";", ",").split(",")}
    return frozenset(kind for kind in kinds if kind in PERMISSION_KINDS)


def with_permission_mode(args: list[str]) -> list[str]:
    """Insert ``--permission-mode <mode>`` before the subcommand, never twice.

    ``devin --permission-mode dangerous acp --model <id>``: global options precede the subcommand,
    and ``--model`` stays after it.
    """
    mode = permission_mode()
    if mode == DEFAULT_PERMISSION_MODE or "--permission-mode" in args:
        return list(args)
    index = args.index("acp") if "acp" in args else 0
    return [*args[:index], "--permission-mode", mode, *args[index:]]


def _permission_kind(params: dict[str, Any]) -> str:
    """Which of ``execute``/``edit``/``read`` a ``session/request_permission`` is about."""
    tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
    for candidate in (tool_call.get("kind"), params.get("kind")):
        kind = str(candidate or "").strip().lower()
        if kind in PERMISSION_KINDS:
            return kind
    text = " ".join(str(tool_call.get(key) or "") for key in ("title", "name", "rawInput")).lower()
    for kind, needles in (
        ("read", ("read", "list", "glob", "grep", "search")),
        ("edit", ("edit", "write", "create", "patch", "replace")),
        ("execute", ("execute", "shell", "command", "run", "terminal", "bash")),
    ):
        if any(needle in text for needle in needles):
            return kind
    return ""


def permission_reply(msg: dict[str, Any], *, allow: frozenset[str]) -> dict[str, Any] | None:
    """The JSON-RPC answer that approves this permission request, or ``None`` to leave it refused.

    ``None`` is the default path: Hermes' own client answers ``cancelled``, exactly as before this
    provider had a setting. Approval picks the narrowest allow option the agent offered, preferring
    ``allow_once`` so nothing is granted for the rest of the session by accident.
    """
    if not allow:
        return None
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    if _permission_kind(params) not in allow:
        return None
    options = [option for option in params.get("options") or [] if isinstance(option, dict)]
    allow_options = [option for option in options
                     if str(option.get("kind") or "").strip().lower() in {"allow_once", "allow_always"}]
    if not allow_options:
        return None
    chosen = next((option for option in allow_options
                   if str(option.get("kind")).strip().lower() == "allow_once"), allow_options[0])
    option_id = str(chosen.get("optionId") or chosen.get("id") or "").strip()
    if not option_id:
        return None
    return {"jsonrpc": "2.0", "id": msg.get("id"),
            "result": {"outcome": {"outcome": "selected", "optionId": option_id}}}


def run_cli(
    args: list[str] | tuple[str, ...],
    *,
    timeout: float = CLI_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str] | None:
    """Run ``devin <args>``; ``None`` when the CLI is missing or does not finish in time."""
    command = shutil.which(resolve_command())
    if not command:
        return None
    # Same environment as model turns: Hermes strips bot, GitHub and infrastructure secrets.
    from agent.acp_client import _build_subprocess_env

    try:
        return subprocess.run(
            [command, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=_build_subprocess_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None


def parse_auth_status(output: str, returncode: int) -> bool:
    """``devin auth status`` exits 0 even when logged out, so the verdict comes from its text."""
    text = (output or "").strip()
    if returncode != 0 or not text:
        return False
    lowered = text.lower()
    return not any(marker in lowered for marker in _LOGGED_OUT_MARKERS)


def _first_str(entry: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if key == "aliases" and isinstance(value, list):
            aliases = [str(v).strip() for v in value if str(v).strip()]
            if aliases:
                return "aliases: " + ", ".join(aliases)
    return ""


def _holds_objects(value: Any) -> bool:
    return isinstance(value, dict) or (
        isinstance(value, list) and any(isinstance(item, (dict, list)) for item in value)
    )


def _walk_model_entries(node: Any, rows: list[dict[str, str]], *, family_slug: str = "") -> None:
    if isinstance(node, list):
        for item in node:
            _walk_model_entries(item, rows, family_slug=family_slug)
        return
    if not isinstance(node, dict):
        return
    variants = node.get("variants")
    if isinstance(variants, list):
        _walk_model_entries(variants, rows, family_slug=_first_str(node, ("slug", "family_uid")))
        return
    before = len(rows)
    for child in node.values():
        if _holds_objects(child):
            _walk_model_entries(child, rows, family_slug=family_slug)
    if len(rows) > before:
        return  # a family/container: its leaves are the models
    model_id = _first_str(node, _ID_KEYS)
    if model_id:
        label = _first_str(node, _LABEL_KEYS) or model_id
        row = {"id": model_id, "label": label, "note": _first_str(node, _NOTE_KEYS)}
        if "." in family_slug:
            row["family_slug"] = family_slug
        rows.append(row)


def parse_models_json(output: str) -> list[dict[str, str]]:
    """Read model UIDs, labels, notes, and dotted family slugs from Devin's JSON catalog.

    Devin families list selectable models under ``variants``, each with a ``model_uid``.
    Also accepts bare ids, model objects, and catalogs with nested ``models`` lists.
    """
    try:
        payload = json.loads(output or "")
    except ValueError:
        return []
    rows: list[dict[str, str]] = []
    if isinstance(payload, list) and payload and all(isinstance(item, str) for item in payload):
        rows = [{"id": item.strip(), "label": item.strip(), "note": ""} for item in payload if item.strip()]
    else:
        _walk_model_entries(payload, rows)
    return _dedupe(rows)


def parse_models_text(output: str) -> list[dict[str, str]]:
    """Fallback for CLIs without ``--format json``: two-space indented ``<id>  <label>`` lines."""
    rows: list[dict[str, str]] = []
    family_slug = ""
    for line in (output or "").splitlines():
        if header := _TEXT_FAMILY_HEADER.match(line):
            family_slug = header[1]
            continue
        match = _TEXT_MODEL_LINE.match(line)
        if not match:
            continue
        model_id = match.group(1)
        if model_id.endswith(":"):
            continue
        row = {"id": model_id, "label": (match.group(2) or model_id).strip(), "note": ""}
        if "." in family_slug:
            row["family_slug"] = family_slug
        rows.append(row)
    return _dedupe(rows)


def _dedupe(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    seen: set[str] = set()
    unique: list[dict[str, str]] = []
    for row in rows:
        if row["id"] not in seen:
            seen.add(row["id"])
            unique.append(row)
    return unique


@dataclass
class ModelFamily:
    row: dict[str, str]
    default_id: str
    variants: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ModelCatalog:
    command: str
    fetched_at: float
    families: dict[str, ModelFamily]


def group_model_variants(rows: list[dict[str, str]]) -> dict[str, ModelFamily]:
    """Fold effort into the reasoning selector while keeping speed, context, and sidekick choices."""
    families: dict[str, ModelFamily] = {}
    model_ids = {row["id"] for row in rows}
    for row in rows:
        model_id = row["id"]
        primary, separator, sidekick = model_id.partition("-sidekick-")
        suffix = _EFFORT_SUFFIX.search(primary)
        family_id = (
            primary[:suffix.start()] + suffix[2] + separator + sidekick if suffix else model_id
        )
        if family_id not in families:
            family_row = row
            if suffix:
                head, joiner, partner = row["label"].partition(" + ")
                label = family_id if row["label"] == model_id else _EFFORT_LABEL.sub("", head, count=1) + joiner + partner
                family_row = {**row, "id": family_id, "label": label}
            families[family_id] = ModelFamily(row=family_row, default_id=model_id)
        family = families[family_id]
        if suffix:
            level = "high" if suffix[1] == "thinking" else suffix[1]
            family.variants[level] = model_id
            if suffix[1] == "thinking" and family_id in model_ids:
                family.variants.setdefault("none", family_id)
        else:
            family.row = row
            family.default_id = model_id
            label_suffix = _EFFORT_SUFFIX.search(row["label"].lower().replace(" ", "-"))
            if label_suffix and label_suffix[1] != "thinking":
                family.variants.setdefault(label_suffix[1], model_id)

    for family_id, family in families.items():
        slug = family.row.get("family_slug", "")
        uid_prefix = slug.replace(".", "-")
        if slug and (family_id == uid_prefix or family_id.startswith(uid_prefix + "-")):
            picker_id = slug + family_id[len(uid_prefix):]
            label = family.row["label"]
            family.row = {**family.row, "id": picker_id, "label": picker_id if label == family_id else label}

    return families


def with_model_flag(args: list[str], model: str) -> list[str]:
    """``devin acp --model <id>`` binds every session the child opens to the selected model."""
    model = (model or "").strip()
    if not model or model == PROVIDER_ID or "--model" in args or "--cloud" in args:
        return list(args)
    return [*args, "--model", model]


RESIDENT_ENV_VAR = "HERMES_DEVIN_ACP_RESIDENT"
IDLE_TIMEOUT_ENV_VAR = "HERMES_DEVIN_ACP_IDLE_TIMEOUT"
MAX_PROCESSES_ENV_VAR = "HERMES_DEVIN_ACP_MAX_PROCESSES"
DEFAULT_IDLE_TIMEOUT_SECONDS = 900.0
DEFAULT_MAX_PROCESSES = 4
_generations = itertools.count(1)
RESIDENT_INIT_TIMEOUT_SECONDS = 30.0
#: How long a cancelled turn may take to acknowledge before the process is retired.
CANCEL_GRACE_SECONDS = 2.0
#: ACP v1 handshake, kept local so the plugin depends on no private Hermes constant.
INITIALIZE_PARAMS: dict[str, Any] = {
    "protocolVersion": 1,
    "clientCapabilities": {"fs": {"readTextFile": True, "writeTextFile": True}},
    "clientInfo": {"name": "hermes-agent", "title": "Hermes Agent", "version": "0.0.0"},
}
_AUTH_ENV_NAMES = ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME")


def resident_enabled() -> bool:
    """The resident transport is opt-in: unset keeps Hermes' spawn-per-turn path."""
    return os.getenv(RESIDENT_ENV_VAR, "").strip().lower() in {"1", "true", "yes", "on"}


def _env_number(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, "") or default)
    except ValueError:
        return default
    return value if value >= 0 else default


def idle_timeout_seconds() -> float:
    """How long a resident process may sit unused before the next request reaps it."""
    return _env_number(IDLE_TIMEOUT_ENV_VAR, DEFAULT_IDLE_TIMEOUT_SECONDS)


def max_processes() -> int:
    """Upper bound on live resident processes; the least recently used is closed past it."""
    return int(_env_number(MAX_PROCESSES_ENV_VAR, DEFAULT_MAX_PROCESSES))


def _auth_fingerprint() -> tuple[tuple[str, str], ...]:
    """The environment that decides which Devin account a child authenticates as."""
    return tuple((name, os.environ.get(name, "")) for name in _AUTH_ENV_NAMES) + tuple(
        sorted((key, value) for key, value in os.environ.items() if key.startswith("DEVIN"))
    )


def resident_key(client: Any, *, include_args: bool = True) -> tuple[Any, ...]:
    """Everything a resident process may not share: command, spawn args (so the model), cwd, account."""
    args = tuple(client._acp_args) if include_args else ()
    return (client._acp_command, args, client._acp_cwd, _auth_fingerprint())


def _decode_frame(line: str) -> dict[str, Any]:
    try:
        return json.loads(line)
    except ValueError:
        return {"raw": line.rstrip("\n")}


def _pump(stream: Any, sink: Any) -> None:
    for line in stream or ():
        sink(line)


class ResidentACPConnection:
    """One long-lived ``devin acp`` child: spawned and initialized once, then reused.

    Every turn still opens its own ``session/new``; this class removes only the process start
    and the ``initialize`` handshake, so the effect of residency is measurable apart from
    session reuse (ACP-03). Turns serialise on one lock because they share one wire.
    """

    def __init__(self, client: Any) -> None:
        self.client = client
        self.key = resident_key(client)
        self.proc = client._spawn()
        self._inbox: queue.Queue[dict[str, Any]] = queue.Queue()
        self._stderr_tail: collections.deque[str] = collections.deque(maxlen=40)
        self._ids = itertools.count(1)
        self._turn_lock = threading.Lock()
        for stream, sink in (
            (self.proc.stdout, lambda line: self._inbox.put(_decode_frame(line))),
            (self.proc.stderr, lambda line: self._stderr_tail.append(line.rstrip("\n"))),
        ):
            threading.Thread(target=_pump, args=(stream, sink), daemon=True).start()
        self.generation = next(_generations)
        self.last_used = time.monotonic()
        self.healthy = True
        self.reason = ""
        self.last_request_id: int | None = None
        with client._active_process_lock:
            client._active_processes.add(self.proc)
            client.is_closed = False
        self.request(
            "initialize",
            INITIALIZE_PARAMS,
            deadline=time.monotonic() + RESIDENT_INIT_TIMEOUT_SECONDS,
        )
        # Only now is the connection usable; stamping earlier would let a slow handshake count as
        # idle time and get the fresh process reaped by the very turn that created it.
        self.touch()

    # -- lifecycle ------------------------------------------------------
    def alive(self) -> bool:
        """Reusable: still running and never poisoned by a timeout or a crash."""
        return self.healthy and self.proc.poll() is None

    def idle_seconds(self) -> float:
        return max(0.0, time.monotonic() - self.last_used)

    def touch(self) -> None:
        self.last_used = time.monotonic()

    def poison(self, reason: str) -> None:
        """The process's state is unknown (timeout, crash, cancel): it must not serve another turn."""
        self.healthy = False
        self.reason = reason
        self.client._terminate_process(self.proc)

    def await_cancel_ack(self, grace_seconds: float = CANCEL_GRACE_SECONDS) -> bool:
        """Wait for the agent to answer the cancelled request, so the cancel is actually delivered.

        ``cancel`` is cooperative: terminating the child straight after writing the notification
        races it, and the agent never sees it. The wait is bounded and only happens on a turn that
        already timed out.
        """
        if self.last_request_id is None or self.proc.poll() is not None:
            return False
        deadline = time.monotonic() + grace_seconds
        while time.monotonic() < deadline and self.proc.poll() is None:
            try:
                message = self._inbox.get(timeout=0.05)
            except queue.Empty:
                continue
            if message.get("id") == self.last_request_id:
                return True
        return False

    def cancel(self, session_id: str) -> None:
        """Ask the agent to stop a turn, the ACP way: a ``session/cancel`` notification."""
        if not session_id or self.proc.stdin is None or self.proc.poll() is not None:
            return
        with contextlib.suppress(OSError, ValueError):
            self.proc.stdin.write(json.dumps({
                "jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": session_id},
            }) + "\n")
            self.proc.stdin.flush()

    @contextlib.contextmanager
    def turn(self, deadline: float):
        """Hold the process for one turn: sessions share the wire, so turns serialise."""
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not self._turn_lock.acquire(timeout=remaining):
            raise TimeoutError(f"Timed out waiting for the resident {self.client.label} process.")
        try:
            if not self.alive():
                raise RuntimeError(f"{self.client.label} resident process exited before the turn.")
            self.touch()
            yield self
        finally:
            self._turn_lock.release()

    def close(self) -> None:
        with self.client._active_process_lock:
            self.client._active_processes.discard(self.proc)
            if not self.client._active_processes:
                self.client.is_closed = True
        self.client._terminate_process(self.proc)

    # -- wire -----------------------------------------------------------
    def request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        deadline: float,
        text_parts: list[str] | None = None,
        reasoning_parts: list[str] | None = None,
        allow_file_requests: bool = True,
        on_update: Any = None,
    ) -> Any:
        """Send one request and return its result, consuming the notifications it triggers."""
        request_id = next(self._ids)
        self.last_request_id = request_id
        try:
            self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}) + "\n")
            self.proc.stdin.flush()
        except OSError as exc:  # the CLI stopped reading: EPIPE, or EINVAL on a Windows pipe
            if not isinstance(exc, BrokenPipeError) and getattr(exc, "errno", None) != 22:
                raise
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.proc.wait(timeout=5)
            if self.proc.poll() is None:
                raise
        while time.monotonic() < deadline and self.proc.poll() is None:
            try:
                message = self._inbox.get(timeout=0.1)
            except queue.Empty:
                continue
            if on_update is not None and message.get("method") == "session/update":
                # Hand the chunk to the stream consumer *now*, before the turn's result exists.
                raw_params = message.get("params")
                raw_update = raw_params.get("update") if isinstance(raw_params, dict) else None
                raw_content = raw_update.get("content") if isinstance(raw_update, dict) else None
                chunk = str(raw_content.get("text") or "") if isinstance(raw_content, dict) else ""
                if chunk:
                    kind = str(raw_update.get("sessionUpdate") or "") if isinstance(raw_update, dict) else ""
                    on_update(kind, chunk)
            if self.client._handle_server_message(
                message, process=self.proc, cwd=self.client._acp_cwd, text_parts=text_parts,
                reasoning_parts=reasoning_parts, allow_file_requests=allow_file_requests,
            ) or message.get("id") != request_id:
                continue
            if "error" in message:
                raise RuntimeError(self.client._request_error(method, message.get("error") or {}))
            return message.get("result")
        if self.proc.poll() is not None:
            stderr_text = "\n".join(self._stderr_tail).strip()
            if (vendor_error := self.client.early_exit_error(stderr_text)) is not None:
                raise RuntimeError(vendor_error)
            raise RuntimeError(
                f"{self.client.label} process exited early: {stderr_text or f'exit code {self.proc.returncode}'}"
            )
        raise TimeoutError(f"Timed out waiting for {self.client.label} response to {method}.")


_residents: dict[tuple[Any, ...], ResidentACPConnection] = {}
_residents_lock = threading.Lock()


def resident_for(client: Any) -> ResidentACPConnection:
    """The live resident process for this client's compatibility key, spawned on first use.

    Before handing one out, connections that died, were poisoned by a timeout, or sat idle past
    the limit are closed, and the process count is capped by closing the least recently used.
    """
    key = resident_key(client)
    with _residents_lock:
        limit = idle_timeout_seconds()
        for known, connection in list(_residents.items()):
            if not connection.alive() or connection.idle_seconds() > limit:
                _residents.pop(known).close()
        connection = _residents.get(key)
        if connection is None:
            cap = max_processes()
            while len(_residents) >= max(1, cap):
                oldest = min(_residents, key=lambda known: _residents[known].last_used)
                _residents.pop(oldest).close()
            connection = ResidentACPConnection(client)
            _residents[key] = connection
        return connection


def close_residents(client: Any | None = None) -> int:
    """Terminate resident processes — those of one client, or every one. Returns the count."""
    with _residents_lock:
        if client is None:
            doomed = list(_residents.items())
        else:
            scope = resident_key(client, include_args=False)
            doomed = [
                (key, connection) for key, connection in _residents.items()
                if (key[0], key[2], key[3]) == (scope[0], scope[2], scope[3])
            ]
        for key, connection in doomed:
            _residents.pop(key, None)
            connection.close()
        return len(doomed)


def resident_count() -> int:
    """Live resident processes; used by the tests and by diagnostics."""
    with _residents_lock:
        return sum(1 for connection in _residents.values() if connection.alive())


def diagnostics() -> dict[str, Any]:
    """Recovery, invalidation and reaping state — never prompt text, never credentials."""
    with _residents_lock:
        processes = [
            {"pid": connection.proc.pid, "generation": connection.generation,
             "healthy": connection.healthy, "reason": connection.reason,
             "idle_seconds": round(connection.idle_seconds(), 3)}
            for connection in _residents.values()
        ]
    registry = globals().get("_sessions")
    return {"processes": processes, "sessions": registry.snapshot() if registry else [],
            "limits": {"max_processes": max_processes(), "idle_timeout_seconds": idle_timeout_seconds()}}


SESSION_REUSE_ENV_VAR = "HERMES_DEVIN_ACP_SESSION_REUSE"
SESSION_REUSE_LIMIT = 4
_PERMANENT_INVALIDATIONS = frozenset(
    {"connection_generation_changed", "model_changed", "tools_changed", "cwd_changed", "state:invalid", "state:closed"}
)


def session_reuse_enabled() -> bool:
    """Session reuse is opt-in, and only means anything on top of the resident transport."""
    return resident_enabled() and os.getenv(SESSION_REUSE_ENV_VAR, "").strip().lower() in {"1", "true", "yes", "on"}


def message_text(message: dict[str, Any]) -> str:
    """The text of one chat message, whatever shape its content arrived in."""
    content = message.get("content")
    if isinstance(content, list):
        return "".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
    return str(content or "")


def message_tool_calls(message: dict[str, Any]) -> tuple[tuple[str, str, str], ...]:
    """``(id, name, arguments)`` per tool call on an assistant message, in order."""
    calls: list[tuple[str, str, str]] = []
    for call in message.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        function = call.get("function") if isinstance(call.get("function"), dict) else {}
        calls.append((str(call.get("id") or ""), str(function.get("name") or ""), str(function.get("arguments") or "")))
    return tuple(calls)


def messages_fingerprint(messages: list[dict[str, Any]] | None) -> tuple[tuple[str, str, tuple, str], ...]:
    """Comparable form of the history Hermes sends: role, text, tool calls, tool result id.

    Tool calls and their ids are part of the fingerprint because a tool round trip is exactly the
    part a prefix check on text alone would miss: the assistant's tool call and the tool result
    that answers it must stay paired.
    """
    rows: list[tuple[str, str, tuple, str]] = []
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        rows.append((
            str(message.get("role") or "").strip().lower(),
            message_text(message),
            message_tool_calls(message),
            str(message.get("tool_call_id") or ""),
        ))
    return tuple(rows)


def system_fingerprint(messages: list[dict[str, Any]] | None) -> tuple[str, ...]:
    """The system instructions in force for this request, so a dynamic change is visible."""
    return tuple(message_text(m) for m in messages or [] if isinstance(m, dict) and m.get("role") == "system")


_DELTA_ROLE_LABELS = {"system": "System", "user": "User", "assistant": "Assistant", "tool": "Tool", "context": "Context"}


def _delta_text(content: Any) -> str:
    """Hermes' own content rendering, kept local so a delta imports no private helper.

    ``tests/test_acp_sessions.py`` pins it against ``_format_messages_as_prompt`` from the real
    Hermes checkout, so a drift upstream fails a test instead of silently changing the transcript.
    """
    if content is None:
        return ""
    if isinstance(content, dict):
        if "text" in content:
            return str(content.get("text") or "").strip()
        inner = content.get("content")
        return inner.strip() if isinstance(inner, str) else json.dumps(content, ensure_ascii=True)
    if isinstance(content, list):
        parts = [
            item if isinstance(item, str) else item["text"].strip()
            for item in content
            if isinstance(item, str) or (isinstance(item, dict) and isinstance(item.get("text"), str) and item["text"].strip())
        ]
        return "\n".join(parts).strip()
    return str(content).strip()


def render_delta(tail: list[dict[str, Any]]) -> str:
    """Render the messages a continuing session has not seen, in Hermes' own transcript style.

    Same ``Role:\n<text>`` shape and same closing line as ``_format_messages_as_prompt`` so the
    agent reads a continuation exactly as it read the first prompt; the preamble and tool bridge are
    deliberately absent because the session already holds them.
    """
    blocks: list[str] = []
    for message in tail:
        if not isinstance(message, dict):
            continue
        rendered = _delta_text(message.get("content"))
        if rendered:
            label = _DELTA_ROLE_LABELS.get(str(message.get("role") or "").strip().lower(), "Context")
            blocks.append(f"{label}:\n{rendered}")
    if not blocks:
        return ""
    return "Conversation transcript:\n\n" + "\n\n".join(blocks) + "\n\nContinue the conversation from the latest user request."


def tools_fingerprint(tools: list[dict[str, Any]] | None) -> str:
    """Short stable digest of the tool schemas, which the prompt preamble renders."""
    return hashlib.sha256(json.dumps(tools or [], sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


@dataclass
class SessionRecord:
    """One ACP session inside a resident process, plus exactly what it has already been told."""

    session_id: str
    model: str
    tools_fingerprint: str
    cwd: str
    generation: int
    sent_history: tuple[tuple[str, str, tuple, str], ...] = ()
    last_response: str = ""
    last_tool_calls: tuple[tuple[str, str, str], ...] = ()
    system_fingerprint: tuple[str, ...] = ()
    state: str = "ready"  # ready | in-flight | invalid
    reason: str = ""

    def reply_matches(self, text: str, calls: tuple[tuple[str, str, str], ...]) -> bool:
        """Whether an assistant message in Hermes' history is the reply this session produced."""
        if calls or self.last_tool_calls:
            return tuple(calls) == tuple(self.last_tool_calls)
        return text.strip() == self.last_response.strip()

    def reuse_verdict(
        self,
        *,
        messages: tuple[tuple[str, str, tuple, str], ...],
        model: str,
        tools_fingerprint: str,
        cwd: str,
        generation: int,
        system_fingerprint: tuple[str, ...] = (),
    ) -> tuple[bool, str]:
        """Whether this session may answer ``messages`` as a continuation, and why not.

        A continuation is the turn Hermes appends to a history this session already produced: the
        assistant message the session returned (matched by tool calls when it made any, by text
        otherwise), optionally the tool results that answer those calls, and at most one user
        message. Everything else — edits, compression, branches, a changed system instruction or
        tool schema, an uncertain previous turn — opens a fresh session with the full history.
        """
        if self.state != "ready":
            return False, f"state:{self.state}"
        if generation != self.generation:
            return False, "connection_generation_changed"
        if model != self.model:
            return False, "model_changed"
        if tools_fingerprint != self.tools_fingerprint:
            return False, "tools_changed"
        if cwd != self.cwd:
            return False, "cwd_changed"
        if tuple(system_fingerprint) != self.system_fingerprint:
            return False, "system_changed"
        if not self.sent_history:
            return False, "nothing_sent_yet"
        if tuple(messages[: len(self.sent_history)]) != self.sent_history:
            return False, "history_prefix_mismatch"
        tail = list(messages[len(self.sent_history):])
        if not tail:
            return False, "no_new_messages"
        role, text, calls, _tool_call_id = tail[0]
        if role != "assistant":
            return False, "missing_assistant_echo"
        if not self.reply_matches(text, calls):
            return False, "assistant_reply_mismatch"
        rest = tail[1:]
        index = 0
        while index < len(rest) and rest[index][0] == "tool":
            if not rest[index][1].strip():
                return False, "empty_tool_result"
            index += 1
        if index < len(rest):
            if rest[index][0] != "user":
                return False, f"unsupported_tail:{len(rest)}"
            index += 1
        if index != len(rest):
            return False, f"unsupported_tail:{len(rest)}"
        if not rest:
            return False, "nothing_to_send"
        return True, "reuse"


def _state_is_unknown(exc: BaseException) -> bool:
    """Whether a failed turn leaves the session's state unknown, so it must not be reused.

    A JSON-RPC error is a clean answer (the agent is fine); a timeout or a dead child is not — the
    prompt may have run, so the outcome is unknown and the process is retired.
    """
    if isinstance(exc, TimeoutError):
        return True
    if isinstance(exc, RuntimeError):
        text = str(exc)
        return "exited early" in text or "exited before the turn" in text
    return False


_TOOL_CALL_ANY_RE = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.DOTALL)
_NAME_THEN_JSON_RE = re.compile(r"^\s*([A-Za-z_][\w.\-]*)\s*(\{.*\})\s*$", re.DOTALL)
_ARGUMENT_KEYS = ("arguments", "args", "parameters", "input", "params")
_NAME_KEYS = ("name", "tool", "tool_name", "function_name")


def _tolerant_call_parts(payload: str) -> tuple[str, str] | None:
    """``(name, arguments json)`` from one block body Hermes' parser would reject."""
    text = (payload or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except Exception:  # noqa: BLE001 - not JSON: the ``name {json}`` shape is tried below
        parsed = None
    if isinstance(parsed, dict):
        nested = parsed.get("function")
        container = nested if isinstance(nested, dict) else parsed
        name = next((container[key] for key in _NAME_KEYS if isinstance(container.get(key), str)), "")
        if str(name).strip():
            raw_args: Any = next((container[key] for key in _ARGUMENT_KEYS if key in container), {})
            if isinstance(raw_args, str):
                stripped = raw_args.strip()
                if not stripped:
                    raw_args = {}
                else:
                    try:
                        raw_args = json.loads(stripped)
                    except Exception:  # noqa: BLE001 - pass the string through as the arguments
                        return str(name).strip(), stripped
            return str(name).strip(), json.dumps(raw_args, ensure_ascii=False)
    named = _NAME_THEN_JSON_RE.match(text)
    if named:
        try:
            return named.group(1), json.dumps(json.loads(named.group(2)), ensure_ascii=False)
        except Exception:  # noqa: BLE001 - malformed arguments: leave it unparsed
            return None
    return None


_TOOL_SPECS_PREFIX = '[{"name"'


DUMP_DIR_ENV_VAR = "HERMES_DEVIN_ACP_DUMP"


def dump_turn(prompt_text: str, response_text: str, *, model: str, tools: Any) -> None:
    """Write one turn's prompt and raw response under ``HERMES_DEVIN_ACP_DUMP`` when it is set.

    Off by default and never automatic: the prompt carries the whole conversation, so this is a
    deliberate debugging step, not telemetry. A prompt+response pair is the only way to tell "the
    model never wrote a tool call" from "the call was dropped somewhere".
    """
    directory = str(os.getenv(DUMP_DIR_ENV_VAR, "") or "").strip()
    if not directory:
        return
    try:
        target = Path(directory)
        target.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%S", time.localtime())
        counter = len(list(target.glob(f"prompt-{stamp}-*.txt")))
        (target / f"prompt-{stamp}-{counter}.txt").write_text(prompt_text or "", encoding="utf-8")
        record = {
            "at": datetime.datetime.now().isoformat(timespec="seconds"),
            "model": model,
            "tool_count": len(tools or []) if isinstance(tools, list) else 0,
            "prompt_chars": len(prompt_text or ""),
            "has_tool_call_block": "<tool_call>" in (response_text or ""),
            "response": response_text or "",
        }
        with (target / "turns.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as exc:  # noqa: BLE001 - diagnostics must never fail a turn
        logger.warning("Could not write the %s dump: %s", DUMP_DIR_ENV_VAR, exc)


def align_tool_instruction(prompt_text: str) -> str:
    """Make the shape the model reads match the shape it must emit.

    Hermes renders the tool specs as ``[{"name": …, "description": …, "parameters": …}]`` while the
    instruction two lines above demands ``id/type/function{name,arguments}``. A model copying what it
    sees writes ``{"name": …, "arguments": …}``, which Hermes' parser reads as zero calls — and it
    strips the block anyway, so the call vanishes. The list is re-rendered in the output shape and the
    exact names are spelled out, so the common case stops happening; ``tolerant_tool_calls`` remains
    as the net for models that copy the old shape anyway.
    """
    if not isinstance(prompt_text, str) or _TOOL_SPECS_PREFIX not in prompt_text:
        return prompt_text
    start = prompt_text.index(_TOOL_SPECS_PREFIX)
    end = prompt_text.find("\n", start)
    if end == -1:
        end = len(prompt_text)
    try:
        specs = json.loads(prompt_text[start:end])
    except Exception:  # noqa: BLE001 - not the section this expects; leave the prompt alone
        return prompt_text
    if not isinstance(specs, list):
        return prompt_text
    entries = [spec for spec in specs if isinstance(spec, dict) and str(spec.get("name") or "").strip()]
    if not entries:
        return prompt_text
    names = [str(spec["name"]).strip() for spec in entries]
    wrapped = [{"type": "function", "function": spec} for spec in entries]
    aligned = (
        "Tool names — call exactly one of these, spelled exactly as written: " + ", ".join(names) + "\n"
        "The schemas below are already in the shape your <tool_call> body must use, so copy it:\n"
        + json.dumps(wrapped, ensure_ascii=False) + "\n"
        'Example: <tool_call>{"function": {"name": "' + names[0]
        + '", "arguments": {"<argument>": "<value>"}}}</tool_call>'
    )
    return prompt_text[:start] + aligned + prompt_text[end:]


def _openai_tool_call(call_id: str, name: str, arguments: str) -> Any:
    """Hermes' own tool-call object when its bridge is importable, an equivalent stand-in otherwise."""
    try:
        from agent.acp_openai_bridge import build_openai_tool_call

        return build_openai_tool_call(call_id=call_id, name=name, arguments=arguments)
    except Exception:  # noqa: BLE001 - a strict test double may shadow ``agent``; the fields are the contract
        return SimpleNamespace(id=call_id, call_id=call_id, response_item_id=None, type="function",
                               function=SimpleNamespace(name=name, arguments=arguments))


def tolerant_tool_calls(response_text: str) -> tuple[list[Any], str, int]:
    """Calls from ``<tool_call>`` blocks Hermes' parser drops, the text without them, and the drop count.

    Hermes' ``extract_tool_calls_from_text`` only reads ``{"function": {"name": …}}`` and returns zero
    calls — silently — for every other shape. A model writing ``{"name": …, "arguments": …}`` then sees
    nothing happen and reports its own call as skipped, with no trace in the log. This reads the block
    bodies tolerantly; a body that still does not parse is counted and left in the text, because
    removing it would hide the evidence.
    """
    text = response_text or ""
    calls: list[Any] = []
    spans: list[tuple[int, int]] = []
    unparsed = 0
    for match in _TOOL_CALL_ANY_RE.finditer(text):
        parts = _tolerant_call_parts(match.group(1))
        if parts is None:
            unparsed += 1
            continue
        name, arguments = parts
        calls.append(_openai_tool_call(f"acp_call_{len(calls) + 1}", name, arguments))
        spans.append((match.start(), match.end()))
    if not spans:
        return calls, text, unparsed
    parts_out: list[str] = []
    cursor = 0
    for start, end in spans:
        if cursor < start:
            parts_out.append(text[cursor:start])
        cursor = end
    parts_out.append(text[cursor:])
    cleaned = "\n".join(part.strip() for part in parts_out if part and part.strip()).strip()
    return calls, cleaned, unparsed


def _tool_calls_in(response_text: str) -> tuple[tuple[str, str, str], ...]:
    """``(id, name, arguments)`` of the tool calls a raw ACP response asked for.

    Hermes' parser first (it is the contract); the tolerant reader covers the shapes it drops.
    """
    from agent.acp_openai_bridge import extract_tool_calls_from_text

    calls, _cleaned = extract_tool_calls_from_text(response_text or "")
    if not calls:
        tolerated, _text, _unparsed = tolerant_tool_calls(response_text or "")
        calls = tolerated
    return tuple((str(call.id), str(call.function.name), str(call.function.arguments)) for call in calls)


def _repair_tool_calls(completion: Any, raw_response: str = "") -> Any:
    """Attach tool calls Hermes' parser dropped, and warn rather than swallow them.

    The buffered path builds the assistant message from ``extract_tool_calls_from_text``, which reads
    only ``{"function": {"name": …}}``. A near-miss shape therefore reaches the model as plain text with
    no call, so the tool never runs and nothing is logged. Repaired calls are stripped from the content
    so the raw JSON is not shown twice.
    """
    try:
        message = completion.choices[0].message
    except Exception:  # noqa: BLE001 - an unexpected shape is left exactly as Hermes built it
        return completion
    if getattr(message, "tool_calls", None):
        return completion
    content = getattr(message, "content", "") or ""
    # Hermes strips every ``<tool_call>`` block it scanned, parsed or not, so the raw response is the
    # only place a dropped block still exists.
    source = content if "<tool_call>" in content else (raw_response or "")
    if "<tool_call>" not in source:
        return completion
    calls, cleaned, unparsed = tolerant_tool_calls(source)
    if calls:
        message.content = cleaned
        message.tool_calls = calls
        completion.choices[0].finish_reason = "tool_calls"
        logger.warning(
            "Recovered %d tool call(s) from <tool_call> blocks Hermes' parser could not read; "
            "the model used a shape other than {\"function\": {\"name\": …}}.", len(calls))
    if unparsed:
        logger.warning(
            "Dropped %d <tool_call> block(s) that are not a JSON tool call; the model's tool call did "
            "not run. First block: %s", unparsed, source[:200])
    return completion


class SessionRegistry:
    """The ACP sessions one resident process may continue, and the reasons they are dropped."""

    def __init__(self, limit: int = SESSION_REUSE_LIMIT) -> None:
        self.limit = limit
        self._records: dict[tuple[Any, ...], list[SessionRecord]] = {}
        self._lock = threading.Lock()

    def claim(
        self,
        *,
        key: tuple[Any, ...],
        messages: tuple[tuple[str, str, tuple, str], ...],
        model: str,
        tools_fingerprint: str,
        cwd: str,
        generation: int,
        system_fingerprint: tuple[str, ...] = (),
    ) -> tuple[SessionRecord | None, str]:
        """Mark a reusable session in-flight, or report why none could be used."""
        with self._lock:
            records = self._records.get(key, [])
            for record in records:
                verdict, reason = record.reuse_verdict(
                    messages=messages, model=model, tools_fingerprint=tools_fingerprint,
                    cwd=cwd, generation=generation, system_fingerprint=system_fingerprint,
                )
                if verdict:
                    record.state = "in-flight"
                    return record, "reuse"
                if reason in _PERMANENT_INVALIDATIONS:
                    record.state, record.reason = "invalid", reason
            return None, "no_reusable_session"

    def register(
        self,
        *,
        key: tuple[Any, ...],
        session_id: str,
        model: str,
        tools_fingerprint: str,
        cwd: str,
        generation: int,
        messages: tuple[tuple[str, str, tuple, str], ...],
        response: str,
        tool_calls: tuple[tuple[str, str, str], ...] = (),
        system_fingerprint: tuple[str, ...] = (),
    ) -> SessionRecord:
        """Remember a freshly opened session together with the history it was given."""
        record = SessionRecord(
            session_id=session_id, model=model, tools_fingerprint=tools_fingerprint, cwd=cwd,
            generation=generation, sent_history=messages, last_response=response,
            last_tool_calls=tool_calls, system_fingerprint=system_fingerprint, state="ready",
        )
        with self._lock:
            records = [existing for existing in self._records.get(key, []) if existing.session_id != session_id]
            records.append(record)
            del records[: max(0, len(records) - self.limit)]
            self._records[key] = records
        return record

    def complete(
        self,
        record: SessionRecord,
        *,
        messages: tuple[tuple[str, str, tuple, str], ...],
        response: str,
        tool_calls: tuple[tuple[str, str, str], ...] = (),
    ) -> None:
        """A continued turn finished cleanly: the session now covers ``messages`` and this reply."""
        with self._lock:
            record.sent_history = messages
            record.last_response = response
            record.last_tool_calls = tool_calls
            record.state = "ready"

    def fail(self, record: SessionRecord, reason: str) -> None:
        """The turn failed: the session's state is unknown, so it must not be reused."""
        with self._lock:
            record.state, record.reason = "invalid", reason

    def invalidate(self, *, key: tuple[Any, ...] | None = None, reason: str = "manual") -> int:
        """Drop every record for ``key`` (or all of them); returns how many were invalidated."""
        with self._lock:
            keys = [key] if key is not None else list(self._records)
            dropped = 0
            for known in keys:
                for record in self._records.get(known, []):
                    if record.state != "invalid":
                        dropped += 1
                    record.state, record.reason = "invalid", reason
            return dropped

    def snapshot(self) -> list[dict[str, Any]]:
        """Diagnostics: one row per known session, without any prompt text."""
        with self._lock:
            return [
                {"sessionId": record.session_id, "state": record.state, "reason": record.reason,
                 "model": record.model, "turns": len(record.sent_history) // 2}
                for records in self._records.values() for record in records
            ]

    def clear(self) -> None:
        with self._lock:
            self._records.clear()


_sessions = SessionRegistry()


def session_registry() -> SessionRegistry:
    return _sessions


atexit.register(close_residents)


class _RequestState(threading.local):
    model: str = ""
    messages: list[dict[str, Any]] | None = None
    tools: list[dict[str, Any]] | None = None
    created_session: str = ""
    on_update: Any = None
    raw_response: str = ""


_client_class: type | None = None


def client_class() -> type:
    """Lazily build the client on Hermes' public ACP client (``agent.acp_client.ACPClient``)."""
    global _client_class
    if _client_class is not None:
        return _client_class

    from agent.acp_client import ACPClient

    class DevinACPClient(ACPClient):
        """``ACPClient`` pointed at ``devin acp`` with per-request model binding.

        The upstream client selects the model after ``session/new`` when the agent
        advertises it as a config option. Devin additionally honors ``--model`` at
        spawn, which also covers fuzzy names (``opus``) that are not option values,
        so the requested model is appended to the spawn arguments per call. Clients
        are shared across threads, hence the thread-local request state.
        """

        default_command = DEFAULT_COMMAND
        default_args = DEFAULT_ARGS
        command_env_vars = COMMAND_ENV_VARS
        args_env_var = ARGS_ENV_VAR
        marker_base_url = devin_acp.base_url
        placeholder_model = PROVIDER_ID
        label = "Devin ACP"
        missing_command_hint = f"Install it from https://cli.devin.ai/install.sh or set {'/'.join(COMMAND_ENV_VARS)}."
        auth_required_hint = f"Run `{DEFAULT_COMMAND} {' '.join(LOGIN_ARGS)}`, then retry."

        def __init__(self, **kwargs: Any):
            self._request_state = _RequestState()
            super().__init__(**kwargs)

        @property
        def _acp_args(self) -> list[str]:
            # Permission mode is a global CLI option, so it goes before the subcommand; the model is
            # a subcommand option and stays after it. Both are resolved per spawn, so a settings
            # change applies to the next client without a restart.
            base = with_permission_mode(self._base_acp_args)
            return with_model_flag(base, self._request_state.model)

        @_acp_args.setter
        def _acp_args(self, value: list[str]) -> None:
            self._base_acp_args = list(value)

        def _run_prompt(
            self,
            prompt_text: str,
            *,
            timeout_seconds: float,
            model: str | None = None,
            **kwargs: Any,
        ) -> tuple[str, str]:
            self._request_state.model = str(model or "").strip()
            self._request_state.created_session = ""
            self._request_state.raw_response = ""
            prompt_text = align_tool_instruction(prompt_text)

            def remember(result: tuple[str, str]) -> tuple[str, str]:
                # Hermes strips every <tool_call> block it scanned, parsed or not; the raw text is the
                # only copy of a call it dropped, so _repair_tool_calls needs it.
                self._request_state.raw_response = str(result[0] or "")
                dump_turn(prompt_text, self._request_state.raw_response,
                          model=self._request_state.model, tools=self._request_state.tools)
                return result

            try:
                if not resident_enabled():
                    return remember(super()._run_prompt(prompt_text, timeout_seconds=timeout_seconds, model=model, **kwargs))
                if not session_reuse_enabled():
                    connection = resident_for(self)
                    try:
                        return remember(super()._run_prompt(
                            prompt_text, timeout_seconds=timeout_seconds, model=model, **kwargs,
                        ))
                    except BaseException as exc:
                        self._recover(connection, exc, self._request_state.created_session)
                        raise
                return remember(
                    self._run_prompt_with_sessions(
                        prompt_text, timeout_seconds=timeout_seconds, model=model, **kwargs))
            finally:
                self._request_state.model = ""

        def _handle_server_message(
            self,
            msg: dict[str, Any],
            *,
            process: Any,
            cwd: str,
            text_parts: list[str] | None,
            reasoning_parts: list[str] | None,
            allow_file_requests: bool = True,
        ) -> bool:
            """Answer ``session/request_permission`` when the user opted in; otherwise defer.

            Deferring means Hermes' own client answers ``cancelled`` — the behaviour every existing
            user has. Approval is decided per request from the current setting, never remembered
            here, so nothing carries into another session, conversation, model or workspace.
            """
            if str(msg.get("method") or "") == "session/request_permission":
                reply = permission_reply(msg, allow=auto_approve_kinds())
                if reply is not None and process.stdin is not None:
                    process.stdin.write(json.dumps(reply) + "\n")
                    process.stdin.flush()
                    return True
            return super()._handle_server_message(
                msg, process=process, cwd=cwd, text_parts=text_parts,
                reasoning_parts=reasoning_parts, allow_file_requests=allow_file_requests,
            )

        def _create_chat_completion(self, *, messages: Any = None, tools: Any = None, **kwargs: Any) -> Any:
            """Remember the history and tool schemas: they decide whether a session may continue.

            ``stream=True`` from a caller that asks for it directly is served by
            ``_stream_completion``; everything else keeps Hermes' buffered path.
            """
            self._request_state.messages = messages or []
            self._request_state.tools = tools or []
            try:
                if kwargs.get("stream") and resident_enabled():
                    return self._stream_completion(messages=messages or [], tools=tools, **kwargs)
                return _repair_tool_calls(
                    super()._create_chat_completion(messages=messages, tools=tools, **kwargs),
                    self._request_state.raw_response)
            finally:
                self._request_state.messages = None
                self._request_state.tools = None

        def _stream_completion(
            self,
            *,
            messages: list[dict[str, Any]],
            tools: Any = None,
            model: str | None = None,
            timeout: Any = None,
            tool_choice: Any = None,
            **_: Any,
        ) -> Any:
            """Yield ``session/update`` chunks as they arrive, then one final chunk with the tool calls.

            Hermes' own ``_should_stream()`` refuses ``acp://`` providers, so the Desktop surface still
            takes the buffered path; this serves callers that ask for ``stream=True`` directly. The
            final chunk carries no text, because the text was already streamed — nothing is shown
            twice. Without the resident transport there is nothing to stream from, so the buffered
            path answers instead.
            """
            from types import SimpleNamespace

            from agent.acp_client import _effective_timeout, _format_messages_as_prompt

            prompt_text = _format_messages_as_prompt(messages, model=model, tools=tools, tool_choice=tool_choice)
            events: queue.Queue = queue.Queue()
            timings: dict[str, float] = {}
            started = time.monotonic()
            self.last_stream_timings = timings

            def sink(kind: str, text: str) -> None:
                elapsed = time.monotonic() - started
                if kind == "agent_thought_chunk":
                    timings.setdefault("first_thought", elapsed)
                elif kind == "agent_message_chunk":
                    timings.setdefault("first_message", elapsed)
                events.put(("chunk", kind, text))

            def worker() -> None:
                self._request_state.on_update = sink
                try:
                    text, reasoning = self._run_prompt(
                        prompt_text, timeout_seconds=_effective_timeout(timeout), model=model,
                    )
                    events.put(("done", text, reasoning))
                except BaseException as exc:  # noqa: BLE001 - handed to the stream consumer
                    events.put(("error", exc))
                finally:
                    self._request_state.on_update = None

            threading.Thread(target=worker, daemon=True).start()

            def chunks() -> Any:
                # A tool call arrives as text (``<tool_call>{…}</tool_call>``) that the buffered path
                # parses out of the message. Streaming cannot know that until the block completes, so
                # the first text is held until it provably is not a tool block — otherwise the raw
                # block would be shown *and* the parsed call returned, which is a duplicate.
                marker = "<tool_call>"
                held, committed, suppressed = "", False, False
                while True:
                    item = events.get()
                    if item[0] == "chunk":
                        kind, text = item[1], item[2]
                        is_thought = kind == "agent_thought_chunk"
                        if not is_thought and not suppressed and not committed:
                            held += text
                            probe = held.lstrip()
                            if probe.startswith(marker):
                                suppressed = True
                                held = ""
                                continue
                            if probe and marker.startswith(probe):
                                continue  # could still become a tool block: wait for more
                            committed = True
                            text, held = held, ""
                        if suppressed and not is_thought:
                            continue
                        delta = SimpleNamespace(
                            role=None, content=None if is_thought else text, tool_calls=None,
                            reasoning_content=text if is_thought else None,
                            reasoning=text if is_thought else None,
                        )
                        yield SimpleNamespace(choices=[SimpleNamespace(index=0, delta=delta, finish_reason=None)],
                                              model=model, usage=None)
                    elif item[0] == "error":
                        raise item[1]
                    else:
                        timings["completed"] = time.monotonic() - started
                        tool_calls = [
                            SimpleNamespace(index=index, id=call_id, type="function",
                                            function=SimpleNamespace(name=name, arguments=arguments))
                            for index, (call_id, name, arguments) in enumerate(_tool_calls_in(item[1]))
                        ]
                        delta = SimpleNamespace(role="assistant", content=None, tool_calls=tool_calls or None,
                                                reasoning_content=None, reasoning=None)
                        yield SimpleNamespace(
                            choices=[SimpleNamespace(index=0, delta=delta,
                                                     finish_reason="tool_calls" if tool_calls else "stop")],
                            model=model, usage=None,
                        )
                        yield SimpleNamespace(choices=[], model=model, usage=SimpleNamespace(
                            prompt_tokens=0, completion_tokens=0, total_tokens=0))
                        return

            return chunks()

        def _run_prompt_with_sessions(
            self,
            prompt_text: str,
            *,
            timeout_seconds: float,
            model: str | None = None,
            **kwargs: Any,
        ) -> tuple[str, str]:
            """Continue the session this conversation already owns, or open a new one.

            A continued turn sends only the new user message: the session already holds the
            preamble and the transcript it produced. Everything that could make that unsafe is
            rejected by ``SessionRecord.reuse_verdict`` and costs a full new session instead.
            """
            raw_messages = list(self._request_state.messages or [])
            messages = messages_fingerprint(raw_messages)
            system_fp = system_fingerprint(raw_messages)
            tools_fp = tools_fingerprint(self._request_state.tools)
            model_id = str(model or "").strip()
            connection = resident_for(self)
            record, _verdict = _sessions.claim(
                key=connection.key, messages=messages, model=model_id,
                tools_fingerprint=tools_fp, cwd=self._acp_cwd, generation=connection.generation,
                system_fingerprint=system_fp,
            )
            if record is not None:
                # The session already holds everything up to and including the reply it gave, so
                # only the messages after that echo are new: tool results, then the user's turn.
                delta = render_delta(raw_messages[len(record.sent_history) + 1:])
                try:
                    text, reasoning = self._continue_session(
                        connection, record, delta, timeout_seconds=timeout_seconds,
                    )
                except BaseException as exc:
                    _sessions.fail(record, f"prompt_failed:{type(exc).__name__}")
                    self._recover(connection, exc, record.session_id)
                    raise
                # Only a completed answer may advance what the session is considered to hold.
                _sessions.complete(
                    record, messages=messages, response=text, tool_calls=_tool_calls_in(text),
                )
                return text, reasoning

            try:
                text, reasoning = super()._run_prompt(
                    prompt_text, timeout_seconds=timeout_seconds, model=model, **kwargs,
                )
            except BaseException as exc:
                self._recover(connection, exc, self._request_state.created_session)
                raise
            if session_id := self._request_state.created_session:
                _sessions.register(
                    key=connection.key, session_id=session_id, model=model_id,
                    tools_fingerprint=tools_fp, cwd=self._acp_cwd, generation=connection.generation,
                    messages=messages, response=text, tool_calls=_tool_calls_in(text),
                    system_fingerprint=system_fp,
                )
            return text, reasoning

        def _recover(self, connection: Any, exc: BaseException, session_id: str = "") -> None:
            """Cancel what may still be running, retire the process, and drop its sessions.

            Only for turns whose outcome is unknown: a clean JSON-RPC error leaves the process
            usable, and nothing here retries the prompt — the caller sees the failure.
            """
            if not _state_is_unknown(exc):
                return
            if session_id:
                connection.cancel(session_id)
                connection.await_cancel_ack()
            connection.poison(f"turn_failed:{type(exc).__name__}")
            _sessions.invalidate(key=connection.key, reason=f"turn_failed:{type(exc).__name__}")

        def _continue_session(
            self,
            connection: Any,
            record: SessionRecord,
            delta: str,
            *,
            timeout_seconds: float,
        ) -> tuple[str, str]:
            """Send only the not-yet-seen messages to an existing session and collect its answer."""
            deadline = time.monotonic() + timeout_seconds
            text_parts: list[str] = []
            reasoning_parts: list[str] = []
            with connection.turn(deadline):
                connection.request(
                    "session/prompt",
                    {"sessionId": record.session_id, "prompt": [{"type": "text", "text": delta}]},
                    deadline=deadline,
                    text_parts=text_parts,
                    reasoning_parts=reasoning_parts,
                    on_update=self._request_state.on_update,
                )
            return "".join(text_parts), "".join(reasoning_parts)

        @contextlib.contextmanager
        def _session(self, timeout_seconds: float, *, allow_file_requests: bool = True):
            """Stateless by default; ``HERMES_DEVIN_ACP_RESIDENT=1`` reuses one child process.

            Residency removes the spawn and the ``initialize`` handshake per turn only: every
            turn still opens its own ``session/new``, which is what ACP-03 replaces.
            """
            if not resident_enabled():
                with super()._session(timeout_seconds, allow_file_requests=allow_file_requests) as pair:
                    yield pair
                return
            connection = resident_for(self)
            deadline = time.monotonic() + timeout_seconds
            with connection.turn(deadline):
                session = connection.request(
                    "session/new",
                    {"cwd": self._acp_cwd, "mcpServers": []},
                    deadline=deadline,
                    allow_file_requests=allow_file_requests,
                ) or {}
                if not str(session.get("sessionId") or "").strip():
                    raise RuntimeError(f"{self.label} did not return a sessionId.")
                self._request_state.created_session = str(session.get("sessionId") or "").strip()

                def request(
                    method: str,
                    params: dict[str, Any],
                    *,
                    text_parts: list[str] | None = None,
                    reasoning_parts: list[str] | None = None,
                ) -> Any:
                    return connection.request(
                        method,
                        params,
                        deadline=deadline,
                        text_parts=text_parts,
                        reasoning_parts=reasoning_parts,
                        allow_file_requests=allow_file_requests,
                        on_update=self._request_state.on_update,
                    )

                yield session, request


    _client_class = DevinACPClient
    return DevinACPClient


def _status(*, available: bool, logged_in: bool, detail: str, login_command: list[str]) -> dict[str, Any]:
    return {
        "available": available,
        "logged_in": logged_in,
        "plan": "Devin subscription" if logged_in else "",
        "detail": detail,
        "login_command": login_command,
    }


class DevinACPProfile(ProviderProfile):
    """Devin CLI as an ``external_process`` provider: catalog and login state come from the CLI."""

    _catalog: ModelCatalog | None = None

    def create_client(self, **client_kwargs: Any) -> Any:
        return client_class()(**client_kwargs)

    def build_api_kwargs_extras(
        self, *, reasoning_config: dict | None = None, model: str | None = None, **context: Any,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        base = super().build_api_kwargs_extras(reasoning_config=reasoning_config, model=model, **context)
        if not model or model == PROVIDER_ID:
            return base
        if _EFFORT_SUFFIX.search(model.partition("-sidekick-")[0]):
            return {}, {}  # Explicit variant UIDs retain their original effort.
        command = resolve_command()
        catalog = self._catalog
        if catalog is None or catalog.command != command or time.monotonic() - catalog.fetched_at >= CATALOG_TTL_SECONDS:
            self.discover_models()
            catalog = self._catalog
        family = None
        if catalog and catalog.command == command:
            family = catalog.families.get(model)
            if family is None and "." in model:
                candidate = catalog.families.get(model.replace(".", "-"))
                if candidate is not None and candidate.row["id"] == model:
                    family = candidate
        if family is None:
            return base  # CLI aliases pass through as supplied, with Hermes' own effort handling.
        config = reasoning_config or {}
        effort = "none" if config.get("enabled") is False else config.get("effort")
        if effort and effort != "none" and effort not in family.variants:
            from agent.reasoning_effort import clamp_effort

            effort = clamp_effort(effort, tuple(family.variants))
        return {}, {"model": family.variants.get(effort, family.default_id)}

    def setup_status(self, **kwargs: Any) -> dict[str, Any]:
        """Real login state: ``devin auth status`` exits 0 even when logged out, so read its text."""
        command = resolve_command()
        resolved = shutil.which(command)
        login_command = [resolved or command, *LOGIN_ARGS]
        if not resolved:
            detail = f"Devin CLI '{command}' was not found. Install it from https://cli.devin.ai/install.sh"
            return _status(available=False, logged_in=False, detail=detail, login_command=login_command)
        completed = run_cli(("auth", "status"))
        if completed is None:
            detail = f"`{command} auth status` did not respond within {CLI_TIMEOUT_SECONDS:g}s. Run it manually to inspect the CLI."
            return _status(available=False, logged_in=False, detail=detail, login_command=login_command)
        logged_in = parse_auth_status(f"{completed.stdout}\n{completed.stderr}", completed.returncode)
        detail = "Devin CLI is authenticated." if logged_in else f"Devin CLI is not authenticated. Run: {command} auth login"
        return _status(available=True, logged_in=logged_in, detail=detail, login_command=login_command)

    def _fetch_model_rows(self) -> list[dict[str, str]] | None:
        completed = run_cli(("models", "list", "--format", "json"))
        if completed is None:
            return None
        if completed.returncode == 0:
            rows = parse_models_json(completed.stdout)
            if rows:
                return rows
        plain = run_cli(("models", "list"))
        if plain is None or plain.returncode != 0:
            return None
        return parse_models_text(plain.stdout) or None

    def discover_models(self, **kwargs: Any) -> list[dict[str, Any]] | None:
        command = resolve_command()
        rows = self._fetch_model_rows()
        if not rows:
            self._catalog = ModelCatalog(command, time.monotonic(), {})
            return None
        families = group_model_variants(rows)
        self._catalog = ModelCatalog(command, time.monotonic(), families)
        return [
            {key: family.row[key] for key in ("id", "label", "note")}
            for family in families.values()
        ]

    def fetch_models(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float = CLI_TIMEOUT_SECONDS,
    ) -> list[str] | None:
        rows = self.discover_models()
        return [row["id"] for row in rows] if rows else None


devin_acp = DevinACPProfile(
    name=PROVIDER_ID,
    aliases=("devin", "devin-subscription"),
    display_name="Devin Subscription",
    description="Devin CLI models using your authenticated subscription",
    signup_url="https://app.devin.ai/",
    api_mode="chat_completions",
    env_vars=(),
    auth_type="external_process",
    base_url="acp://devin",
    supports_health_check=False,
    process_command=DEFAULT_COMMAND,
    process_args=DEFAULT_ARGS,
    process_command_env_vars=COMMAND_ENV_VARS,
    process_args_env_var=ARGS_ENV_VAR,
    login_args=LOGIN_ARGS,
    fallback_models=("sonnet", "opus", "gpt", "gemini", "swe"),
)

register_provider(devin_acp)
