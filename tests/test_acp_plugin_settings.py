"""ACP-12: a setting must be found however Hermes keyed the plugin's entry.

The profile stores the entry as ``model-providers/devin-acp`` (its install path) while the manifest and
``hermes plugins config`` use the bare name. Reading only one of them meant a setting the user saved
was silently ignored — the permission mode stayed ``normal`` and the CLI kept skipping its own tool
calls.
"""

from __future__ import annotations

import sys
import types

import pytest


def _install_config(plugin_module, monkeypatch, entries):
    fake = types.ModuleType("hermes_cli.config")
    fake.load_config_readonly = lambda: {"plugins": {"entries": entries}}
    monkeypatch.setitem(sys.modules, "hermes_cli.config", fake)
    return fake


@pytest.mark.parametrize("plugin_id", ["devin-acp", "hermes-devin-acp", "model-providers/devin-acp"])
def test_every_entry_key_is_read(monkeypatch, plugin_module, plugin_id):
    _install_config(plugin_module, monkeypatch, {
        plugin_id: {"settings": {"permission_mode": "dangerous"}}})
    assert plugin_module.plugin_setting("permission_mode") == "dangerous"
    assert plugin_module.permission_mode() == "dangerous"


def test_the_install_path_entry_wins_when_it_is_the_one_present(monkeypatch, plugin_module):
    _install_config(plugin_module, monkeypatch, {
        "model-providers/devin-acp": {"settings": {"auto_approve_permissions": "execute"}}})
    assert plugin_module.auto_approve_kinds() == frozenset({"execute"})


def test_a_missing_setting_still_falls_back(monkeypatch, plugin_module):
    _install_config(plugin_module, monkeypatch, {"model-providers/devin-acp": {"settings": {}}})
    assert plugin_module.plugin_setting("permission_mode") is None
