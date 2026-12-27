import asyncio
import importlib.util
import sys
import types
from pathlib import Path
from unittest import mock

from aiohttp import web
import pytest

from test_sip_tks_handshake import sip


@pytest.fixture
def camera(monkeypatch):
    class Camera:
        stream = None

        def __init__(self):
            self.remove_callbacks = []

        async def async_added_to_hass(self):
            pass

        def async_on_remove(self, callback):
            self.remove_callbacks.append(callback)

    class NoURLAvailableError(Exception):
        pass

    exports = {
        "homeassistant": {},
        "homeassistant.components": {},
        "homeassistant.components.camera": {
            "Camera": Camera,
            "CameraEntityFeature": types.SimpleNamespace(STREAM=2),
        },
        "homeassistant.config_entries": {"ConfigEntry": object},
        "homeassistant.core": {"HomeAssistant": object, "callback": lambda fn: fn},
        "homeassistant.helpers": {},
        "homeassistant.helpers.device_registry": {"DeviceInfo": dict},
        "homeassistant.helpers.dispatcher": {"async_dispatcher_connect": mock.Mock()},
        "homeassistant.helpers.entity_platform": {"AddEntitiesCallback": object},
        "homeassistant.helpers.event": {"async_call_later": mock.Mock()},
        "homeassistant.helpers.network": {
            "NoURLAvailableError": NoURLAvailableError,
            "get_url": mock.Mock(return_value="http://ha.example:8123/"),
        },
    }
    for name, attributes in exports.items():
        module = types.ModuleType(name)
        module.__dict__.update(attributes)
        monkeypatch.setitem(sys.modules, name, module)

    path = Path(__file__).resolve().parents[1] / "custom_components/gira_tks/camera.py"
    spec = importlib.util.spec_from_file_location("gira_tks_test.camera", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


TOKEN = "synthetic-run-token"


def _entity(camera, name, hass=None, **sip_attrs):
    entry = types.SimpleNamespace(entry_id="entry", title="Gateway")
    sip_client = mock.Mock(**{"stream_token": TOKEN, "rtsp": None, **sip_attrs})
    return getattr(camera, name)(hass or mock.Mock(), entry, sip_client)


@pytest.mark.parametrize("name,filename", [
    ("GiraTksCamera", "live.ts"),
    ("SipPreviewCamera", "preview.ts"),
])
def test_camera_source_carries_run_token_and_stays_stable(camera, name, filename):
    entity = _entity(camera, name)
    first = asyncio.run(entity.stream_source())
    assert first == f"http://ha.example:8123/api/gira_tks/entry/{filename}?auth={TOKEN}"
    # The stream worker (HA 2026.12: _WorkerControl) and go2rtc keep the first URL for every
    # reconnect, so it must not carry anything that expires (issue #7).
    assert "authSig" not in first
    assert asyncio.run(entity.stream_source()) == first


def test_talk_uses_rtsp_for_webrtc_but_not_for_the_stream_worker(camera, monkeypatch):
    seen = []

    async def create_stream(self):
        seen.append(await self.stream_source())

    monkeypatch.setattr(camera.Camera, "async_create_stream", create_stream, raising=False)
    rtsp = types.SimpleNamespace(url="rtsp://gira:key@127.0.0.1:5000/door")
    door = _entity(camera, "GiraTksCamera", rtsp=rtsp)
    assert asyncio.run(door.stream_source()) == "rtsp://gira:key@127.0.0.1:5000/door#keyframe=play"
    asyncio.run(door.async_create_stream())
    assert seen == [f"http://ha.example:8123/api/gira_tks/entry/live.ts?auth={TOKEN}"]
    # The preview has no call to talk in.
    preview = _entity(camera, "SipPreviewCamera", rtsp=rtsp)
    assert asyncio.run(preview.stream_source()).startswith("http://")


def test_talk_button_only_with_the_talk_option(camera, monkeypatch):
    monkeypatch.setattr(camera, "CameraEntityCapabilities", dict)
    rtsp = types.SimpleNamespace(url="rtsp://gira:key@127.0.0.1:5000/door")
    door = _entity(camera, "GiraTksCamera", rtsp=rtsp)
    assert door.camera_entity_capabilities == {"two_way_audio": True}
    rtsp.url = ""  # the endpoint could not be started
    assert door.camera_entity_capabilities == {"two_way_audio": False}
    assert asyncio.run(door.stream_source()).startswith("http://")
    assert _entity(camera, "GiraTksCamera").camera_entity_capabilities == {"two_way_audio": False}
    assert not hasattr(_entity(camera, "SipPreviewCamera", rtsp=rtsp), "camera_entity_capabilities")


def test_talk_works_without_the_capability_class(camera):
    assert camera.CameraEntityCapabilities is None  # Home Assistant before 2026.11
    rtsp = types.SimpleNamespace(url="rtsp://gira:key@127.0.0.1:5000/door")
    door = _entity(camera, "GiraTksCamera", rtsp=rtsp)
    assert door.camera_entity_capabilities is None
    assert asyncio.run(door.stream_source()).startswith("rtsp://")


@pytest.mark.parametrize("ssl,port,expected", [
    (None, 8123, "http://127.0.0.1:8123"),
    ("certificate.pem", 8443, "https://127.0.0.1:8443"),
])
def test_fallback_url_also_carries_token(camera, ssl, port, expected):
    camera.get_url.side_effect = camera.NoURLAvailableError
    hass = types.SimpleNamespace(http=types.SimpleNamespace(server_port=port, ssl_certificate=ssl))
    assert camera._local_stream_url(hass, "entry", "live.ts", TOKEN) == (
        expected + f"/api/gira_tks/entry/live.ts?auth={TOKEN}"
    )


def test_no_renewal_timer_is_registered(camera):
    entity = _entity(camera, "GiraTksCamera")
    asyncio.run(entity.async_added_to_hass())
    assert not hasattr(entity, "_refresh_stream_url")
    camera.async_call_later.assert_not_called()


def _preview(camera, hass=None):
    entity = _entity(camera, "SipPreviewCamera", hass, media_active=True)
    entity.sip.runtime.call_state = "preview_active"
    entity.entity_id = "camera.preview"
    entity.async_write_ha_state = mock.Mock()
    entity.stream = mock.Mock()
    entity.stream.dynamic_stream_settings.preload_stream = False
    return entity


def test_preview_stream_stops_after_grace_period(camera):
    hass = mock.Mock()
    entity = _preview(camera, hass)
    entity._handle_sip_update()
    camera.async_call_later.assert_not_called()
    entity.sip.media_active = False
    entity._handle_sip_update()
    camera.async_call_later.assert_called_once_with(
        hass, camera.IDLE_STREAM_STOP_DELAY, entity._stop_idle_stream
    )
    entity.stream.stop.assert_not_called()  # nothing stops before the grace period
    entity._stop_idle_stream(None)
    entity.stream.stop.assert_called_once_with()
    hass.async_create_task.assert_called_once()
    assert hass.async_create_task.call_args.args[0] is entity.stream.stop.return_value


def test_preview_turning_into_call_keeps_stream(camera):
    # An incoming call aborts the preview: media goes off and on again within milliseconds.
    entity = _preview(camera)
    cancel = mock.Mock()
    camera.async_call_later.return_value = cancel
    entity._handle_sip_update()
    entity.sip.media_active = False
    entity._handle_sip_update()
    entity.sip.media_active = True
    entity._handle_sip_update()
    cancel.assert_called_once_with()
    entity.stream.stop.assert_not_called()


def test_pending_stop_is_cancelled_on_removal(camera):
    entity = _preview(camera)
    cancel = mock.Mock()
    camera.async_call_later.return_value = cancel
    asyncio.run(entity.async_added_to_hass())
    entity._handle_sip_update()
    entity.sip.media_active = False
    entity._handle_sip_update()
    for callback in entity.remove_callbacks:
        if callable(callback):
            callback()
    cancel.assert_called_once_with()


def test_preloaded_preview_stream_is_left_running(camera):
    entity = _preview(camera)
    entity.stream.dynamic_stream_settings.preload_stream = True
    entity._stop_idle_stream(None)
    entity.stream.stop.assert_not_called()


def test_door_camera_stream_is_left_to_ha_idle_timeout(camera):
    # A live card left open must get the picture back on the next call.
    entity = _entity(camera, "GiraTksCamera", media_active=True)
    entity.async_write_ha_state = mock.Mock()
    entity.stream = mock.Mock()
    entity._handle_sip_update()
    entity.sip.media_active = False
    entity._handle_sip_update()
    camera.async_call_later.assert_not_called()
    entity.stream.stop.assert_not_called()


def test_stills_start_stream_only_during_media(camera):
    entity = _entity(camera, "GiraTksCamera", media_active=True)
    stream = mock.Mock()
    stream.async_get_image = mock.AsyncMock(return_value=b"jpeg-1")
    entity.async_create_stream = mock.AsyncMock(return_value=stream)
    # HA default (False) applies: with True, HA would start the worker for every still.
    assert "use_stream_for_stills" not in vars(camera.GiraTksCamera)
    assert asyncio.run(entity.async_camera_image(640, 360)) == b"jpeg-1"
    entity.sip.media_active = False
    entity.async_create_stream.reset_mock()
    assert asyncio.run(entity.async_camera_image()) == b"jpeg-1"  # last picture, no worker
    entity.async_create_stream.assert_not_called()


def test_stills_without_any_call_return_nothing(camera):
    entity = _entity(camera, "GiraTksCamera", media_active=False)
    entity.async_create_stream = mock.AsyncMock()
    assert asyncio.run(entity.async_camera_image()) is None
    entity.async_create_stream.assert_not_called()


def test_stream_url_is_internal_only(camera):
    _entity(camera, "GiraTksCamera")
    camera._local_stream_url(mock.Mock(), "entry", "live.ts", TOKEN)
    kwargs = camera.get_url.call_args.kwargs
    assert kwargs["allow_external"] is False and kwargs["allow_cloud"] is False


@pytest.mark.parametrize("view,filename", [
    (sip.LiveTsView, "live.ts"),
    (sip.PreviewTsView, "preview.ts"),
])
def test_routes_check_auth_themselves(view, filename):
    # HA's own 401 would be counted by the ban middleware; the view answers 403 instead.
    assert view.requires_auth is False
    assert view.url == f"/api/gira_tks/{{entry_id}}/{filename}"


class _Request(dict):
    def __init__(self, manager, query=None, authenticated=False):
        super().__init__()
        self[sip.KEY_AUTHENTICATED] = authenticated
        self.query = query or {}
        data = {sip.DOMAIN: {"entry": {"sip": manager}}} if manager is not None else {}
        self.app = {sip.KEY_HASS: types.SimpleNamespace(data=data)}


@pytest.mark.parametrize("query,authenticated,allowed", [
    ({"auth": "run-token"}, False, True),
    ({}, True, True),
    ({"auth": "wrong"}, False, False),
    ({"auth": ""}, False, False),
    ({"authSig": "expired"}, False, False),
    ({}, False, False),
])
def test_stream_access_needs_login_or_run_token(monkeypatch, query, authenticated, allowed):
    monkeypatch.setattr(sip, "web", web)
    manager = mock.Mock(stream_token="run-token")
    request = _Request(manager, query, authenticated)
    if allowed:
        assert sip._stream_manager(request, "entry") is manager
    else:
        with pytest.raises(web.HTTPForbidden):
            sip._stream_manager(request, "entry")


def test_preview_is_not_started_for_rejected_request(monkeypatch):
    monkeypatch.setattr(sip, "web", web)
    manager = mock.Mock(stream_token="run-token")
    manager.ensure_preview_for_viewer = mock.AsyncMock(return_value=True)
    with pytest.raises(web.HTTPForbidden):
        asyncio.run(sip.PreviewTsView().get(_Request(manager, {"auth": "wrong"}), "entry"))
    manager.ensure_preview_for_viewer.assert_not_called()


def test_unknown_entry_is_forbidden_without_login(monkeypatch):
    monkeypatch.setattr(sip, "web", web)
    with pytest.raises(web.HTTPForbidden):
        sip._stream_manager(_Request(None, {"auth": "anything"}), "missing")


def test_each_client_gets_its_own_random_token():
    def client():
        return sip.SipClient(mock.Mock(), "entry", "192.0.2.10", "user", "pw", 5070, 5072, False, "198.51.100.2")
    first, second = client().stream_token, client().stream_token
    assert first != second
    assert len(first) >= 40


def test_missing_gateway_returns_not_found(monkeypatch):
    monkeypatch.setattr(sip, "web", web)
    request = _Request(None, authenticated=True)
    with pytest.raises(web.HTTPNotFound):
        sip._stream_manager(request, "missing")


@pytest.mark.parametrize("view", [sip.LiveTsView, sip.PreviewTsView])
def test_inactive_stream_returns_service_unavailable(monkeypatch, view):
    monkeypatch.setattr(sip, "web", web)
    manager = mock.Mock(media_active=False)
    manager.runtime.stream_inactive_requests = 0
    manager.ensure_preview_for_viewer = mock.AsyncMock(return_value=False)
    request = _Request(manager, authenticated=True)
    with pytest.raises(web.HTTPServiceUnavailable):
        asyncio.run(view().get(request, "entry"))
    assert manager.runtime.stream_inactive_requests == 1


@pytest.mark.parametrize("view", [sip.LiveTsView, sip.PreviewTsView])
def test_active_stream_reaches_existing_video_pipeline(monkeypatch, view):
    manager = mock.Mock(media_active=True)
    manager.ensure_preview_for_viewer = mock.AsyncMock(return_value=True)
    request = _Request(manager, authenticated=True)
    serve = mock.AsyncMock(return_value=object())
    monkeypatch.setattr(sip, "_serve_ts", serve)
    assert asyncio.run(view().get(request, "entry")) is serve.return_value
    serve.assert_awaited_once_with(manager, request)
