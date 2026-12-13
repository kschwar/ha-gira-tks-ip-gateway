from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.network import NoURLAvailableError, get_url

from .const import DOMAIN, sip_updated_signal
from .sip import STREAM_TOKEN_PARAM, SipClient

# Grace period before an idle stream is stopped, so a preview that turns into a call (or a
# call that follows right after another) does not lose its stream.
IDLE_STREAM_STOP_DELAY = 15.0


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    sip: SipClient | None = hass.data[DOMAIN][entry.entry_id].get("sip")
    if sip is None:
        return
    async_add_entities([GiraTksCamera(hass, entry, sip), SipPreviewCamera(hass, entry, sip)])


class _SipCamera(Camera):

    _attr_has_entity_name = True
    _attr_supported_features = CameraEntityFeature.STREAM
    content_type = "image/jpeg"
    _stream_filename: str
    _stop_stream_when_idle = False

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, sip: SipClient, suffix: str) -> None:
        super().__init__()
        self.hass = hass
        self.entry = entry
        self.sip = sip
        self._attr_unique_id = f"{entry.entry_id}_{suffix}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)}, name=entry.title,
            manufacturer="Gira", model="TKS-IP Gateway",
        )
        # The MPEG-TS source carries smoothed presentation timestamps (see tks_video);
        # wallclock stamping would reintroduce the arrival jitter.
        self.stream_options = {}
        self._was_streaming = False
        self._cancel_idle_stop: Callable[[], None] | None = None

    @property
    def available(self) -> bool:
        return self.sip.runtime.status == "registered"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._cancel_pending_stop)
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, sip_updated_signal(self.entry.entry_id), self._handle_sip_update
            )
        )

    async def stream_source(self) -> str | None:
        # The stream worker and go2rtc keep this URL for the lifetime of the stream, so it
        # carries the per-run token instead of a short-lived signed path (issue #7).
        return _local_stream_url(
            self.hass, self.entry.entry_id, self._stream_filename, self.sip.stream_token
        )

    @callback
    def _handle_sip_update(self) -> None:
        streaming = self.is_streaming
        if streaming:
            self._cancel_pending_stop()
        elif self._was_streaming and self._stop_stream_when_idle:
            self._cancel_pending_stop()
            self._cancel_idle_stop = async_call_later(
                self.hass, IDLE_STREAM_STOP_DELAY, self._stop_idle_stream
            )
        self._was_streaming = streaming
        self.async_write_ha_state()

    @callback
    def _cancel_pending_stop(self) -> None:
        if self._cancel_idle_stop is not None:
            self._cancel_idle_stop()
            self._cancel_idle_stop = None

    @callback
    def _stop_idle_stream(self, _now: datetime) -> None:
        """Stop the stream worker some time after the preview ended.

        Otherwise it keeps reconnecting to a route that has nothing to serve, logs an error
        on every retry and starts a new preview each time.  Opening the view again starts
        the stream again.  A preloaded stream is the user's choice and stays.
        """
        self._cancel_idle_stop = None
        stream = self.stream
        if stream is None or self.is_streaming or stream.dynamic_stream_settings.preload_stream:
            return
        self.hass.async_create_task(stream.stop(), f"{DOMAIN} stop idle stream {self.entity_id}")

    async def async_camera_image(self, width: int | None = None, height: int | None = None) -> bytes | None:
        return None


class GiraTksCamera(_SipCamera):

    _stream_filename = "live.ts"
    _attr_translation_key = "door_station"
    _attr_icon = "mdi:doorbell-video"

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, sip: SipClient) -> None:
        super().__init__(hass, entry, sip, "camera")
        self._last_still: bytes | None = None

    async def async_camera_image(self, width: int | None = None, height: int | None = None) -> bytes | None:
        # Stills come from the stream only during a call.  Requesting one while idle would
        # start the stream worker against a route with nothing to serve on every dashboard
        # refresh (issue #7), so the last picture of the previous call is returned instead.
        # Home Assistant scales the JPEG to the requested size.
        if self.is_streaming and (stream := await self.async_create_stream()) is not None:
            if image := await stream.async_get_image():
                self._last_still = image
        return self._last_still

    @property
    def is_streaming(self) -> bool:
        return self.sip.media_active


class SipPreviewCamera(_SipCamera):

    _stream_filename = "preview.ts"
    _attr_translation_key = "camera_preview"
    _attr_icon = "mdi:camera-wireless"
    # Each reconnect of the stream worker would start a new gateway preview.
    _stop_stream_when_idle = True

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, sip: SipClient) -> None:
        super().__init__(hass, entry, sip, "sip_preview_camera")

    @property
    def is_streaming(self) -> bool:
        return self.sip.runtime.call_state == "preview_active" and self.sip.media_active


def _local_stream_url(hass: HomeAssistant, entry_id: str, name: str, token: str) -> str:
    try:
        # Internal only: the token is valid until unload and must not travel via external or cloud URLs.
        base = get_url(
            hass, allow_internal=True, allow_external=False, allow_cloud=False, prefer_external=False,
        )
    except NoURLAvailableError:
        http = getattr(hass, "http", None)
        port = getattr(http, "server_port", None) or 8123
        scheme = "https" if getattr(http, "ssl_certificate", None) else "http"
        base = f"{scheme}://127.0.0.1:{port}"
    return f"{base.rstrip('/')}/api/gira_tks/{entry_id}/{name}?{STREAM_TOKEN_PARAM}={token}"
