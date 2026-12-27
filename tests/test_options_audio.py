"""Audio options that cannot work together are rejected in the options dialog."""

import importlib.util
import sys
import types
from pathlib import Path
from unittest import mock

import pytest

from test_sip_tks_handshake import sip

PACKAGE = sip.__name__.rpartition(".")[0]


@pytest.fixture
def config_flow(monkeypatch):
    class Flow:
        def __init_subclass__(cls, **kwargs):
            pass

    entries = types.ModuleType("homeassistant.config_entries")
    entries.ConfigFlow = entries.OptionsFlow = Flow
    entries.ConfigEntry = entries.ConfigFlowResult = object
    root = types.ModuleType("homeassistant")
    root.config_entries = entries
    core = types.ModuleType("homeassistant.core")
    core.callback = lambda function: function
    for name, module in {
        "voluptuous": mock.MagicMock(), "homeassistant": root, "homeassistant.config_entries": entries,
        "homeassistant.core": core, "homeassistant.helpers": types.ModuleType("homeassistant.helpers"),
        "homeassistant.helpers.device_registry": mock.MagicMock(), "homeassistant.helpers.selector": mock.MagicMock(),
        f"{PACKAGE}.discovery": mock.MagicMock(),
    }.items():
        monkeypatch.setitem(sys.modules, name, module)
    path = Path(__file__).resolve().parents[1] / "custom_components/gira_tks/config_flow.py"
    spec = importlib.util.spec_from_file_location(f"{PACKAGE}.config_flow", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("changed,error", [
    ({}, None),
    ({"audio_enabled": True, "talk_enabled": True}, None),
    ({"talk_enabled": True}, "audio_option_required"),
    ({"audio_enabled": True, "media_port": 65533}, None),
    ({"audio_enabled": True, "media_port": 65534}, "invalid_audio_port"),
    ({"audio_enabled": True, "media_port": 5060}, "invalid_audio_port"),
    ({"media_port": 5060}, None),
])
def test_audio_options(config_flow, changed, error):
    options = {"sip_port": 5062, "media_port": 8282, "audio_enabled": False, "talk_enabled": False, **changed}
    assert config_flow._audio_error(options) == error
