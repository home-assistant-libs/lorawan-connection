"""The Things Stack registry, application traffic and lifecycle over gRPC."""

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import grpc
from google.protobuf.empty_pb2 import Empty

from lorawan_connection import (
    AckEvent,
    AddedEvent,
    ConnectionUnavailable,
    DeviceDescriptor,
    DeviceEvent,
    Downlink,
    DownlinkError,
    GatewayReception,
    JoinEvent,
    LocationEvent,
    RemovedEvent,
    StatusEvent,
    Unsubscribe,
    UpdatedEvent,
    UplinkEvent,
    notify,
    subscribe,
)
from lorawan_connection._subscribers import Subscribers

from ._tts_api import Service, message

_LOGGER = logging.getLogger(__name__)
TTN_REGIONS = ("eu1", "nam1", "au1")
_HISTORY_PATHS = [
    "mac_state.recent_uplinks",
    "session.dev_addr",
    "session.started_at",
    "last_dev_status_received_at",
    "battery_percentage",
    "power_state",
    "downlink_margin",
]


class AuthenticationError(Exception):
    """The key lacks required device or application-traffic read access."""


def _connection_error(error: Exception) -> Exception:
    if isinstance(error, grpc.RpcError):
        code = error.code()
        if code in (grpc.StatusCode.UNAUTHENTICATED, grpc.StatusCode.PERMISSION_DENIED):
            return AuthenticationError(
                "TTS rejected the API key or its read permissions"
            )
        return ConnectionUnavailable(f"TTS RPC {code.name}")
    return error


def _target(endpoint: str) -> tuple[str, bool]:
    url = urlsplit(endpoint)
    if (
        url.scheme not in ("http", "https")
        or not url.hostname
        or url.username
        or url.password
        or url.path not in ("", "/")
        or url.query
        or url.fragment
    ):
        raise ValueError("Endpoint must be http(s)://host:port")
    # Accessing port also rejects malformed or out-of-range ports.
    port = url.port or (443 if url.scheme == "https" else 80)
    host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
    return f"{host}:{port}", url.scheme == "https"


class TTSConnection:
    """Own independently configured Identity and Application Server connections."""

    stack_type = "tts"

    def __init__(
        self,
        endpoint: str,
        api_key: str,
        *,
        application_ids: list[str],
        network_id: str,
        identity_server: str | None = None,
        poll_interval: float = 30,
    ) -> None:
        targets = [_target(endpoint), _target(identity_server or endpoint)]
        if any(not app.strip() for app in application_ids):
            raise ValueError("Select at least one TTS application")
        if len(set(application_ids)) != len(application_ids):
            raise ValueError("Application IDs must be unique")
        if poll_interval <= 0:
            raise ValueError("poll_interval must be positive")
        channels = {
            (target, secure): (
                grpc.aio.secure_channel(target, grpc.ssl_channel_credentials())
                if secure
                else grpc.aio.insecure_channel(target)
            )
            for target, secure in dict.fromkeys(targets)
        }
        self._channels = list(channels.values())
        self.channel, self._identity_channel = (channels[target] for target in targets)
        self.metadata = (("authorization", f"Bearer {api_key}"),)
        self.application_ids = list(application_ids)
        self.network_id = network_id
        self.poll_interval = poll_interval
        self.devices: dict[str, DeviceDescriptor] = {}
        self._ids: dict[str, Any] = {}
        self._subscribers = Subscribers()
        self._disconnect: list[Callable[[None], None]] = []
        self._tasks: list[asyncio.Task[None]] = []
        self._lock = asyncio.Lock()
        self._refresh_generation = 0
        self._completed_refresh = 0
        self._ready = asyncio.Event()
        self._closed = False
        self._started = False
        self.available = False
        self.error: Exception | None = None
        self._registry = Service(self._identity_channel, "EndDeviceRegistry")
        self._access = Service(self._identity_channel, "ApplicationAccess")
        self._application = Service(self.channel, "AppAs")
        self._events = Service(self._identity_channel, "Events")
        self._network = Service(self.channel, "NsEndDeviceRegistry")

    async def applications(self) -> dict[str, str]:
        """Validate the key and return accessible application IDs and names."""
        access = Service(self._identity_channel, "EntityAccess")
        registry = Service(self._identity_channel, "ApplicationRegistry")
        try:
            auth = await access.AuthInfo(Empty(), metadata=self.metadata, timeout=15)
            application_id = auth.api_key.entity_ids.application_ids.application_id
            if application_id:
                return {application_id: application_id}
            applications: dict[str, str] = {}
            page = 1
            while True:
                response = await registry.List(
                    message(
                        "ListApplicationsRequest",
                        field_mask={"paths": ["name"]},
                        limit=100,
                        page=page,
                    ),
                    metadata=self.metadata,
                    timeout=15,
                )
                applications.update(
                    (app.ids.application_id, app.name or app.ids.application_id)
                    for app in response.applications
                )
                if len(response.applications) < 100:
                    return applications
                page += 1
        except grpc.RpcError as error:
            raise _connection_error(error) from error

    async def inventory(self) -> list[DeviceDescriptor]:
        """Read a complete inventory and validate the key's traffic-read right."""
        if not self.application_ids:
            raise ValueError("Select at least one TTS application")
        try:
            for app in self.application_ids:
                rights = await self._access.ListRights(
                    message("ApplicationIdentifiers", application_id=app),
                    metadata=self.metadata,
                    timeout=15,
                )
                names = rights.DESCRIPTOR.fields_by_name[
                    "rights"
                ].enum_type.values_by_number
                if "RIGHT_APPLICATION_TRAFFIC_READ" not in {
                    names[value].name for value in rights.rights
                }:
                    raise AuthenticationError(
                        "TTS key needs application traffic read access"
                    )
            await self.refresh()
        except grpc.RpcError as error:
            raise _connection_error(error) from error
        return list(self.devices.values())

    async def async_connect(self) -> None:
        """Read inventory, start streams, then reconcile registrations again."""
        if self._closed or self._started:
            raise ConnectionUnavailable("TTS connection is closed or already started")
        self._started = True
        try:
            async with asyncio.timeout(15):
                await asyncio.gather(
                    *(channel.channel_ready() for channel in self._channels)
                )
            await self.inventory()
            self._tasks.append(asyncio.create_task(self._lifecycle()))
            self._tasks.extend(
                asyncio.create_task(self._traffic(app)) for app in self.application_ids
            )
            async with asyncio.timeout(15):
                await self._ready.wait()
            if self.error is not None:
                raise self.error
            await self.refresh()
            if self.error is not None:
                raise self.error
            await asyncio.gather(*(self._load_history(eui) for eui in self.devices))
            self.available = True
            self._tasks.append(asyncio.create_task(self._poll()))
        except BaseException as error:
            await self.close()
            if isinstance(error, grpc.RpcError):
                raise _connection_error(error) from error
            if isinstance(error, TimeoutError):
                raise ConnectionUnavailable("TTS connection timed out") from error
            raise

    def _emit(
        self, event: DeviceEvent, previous: DeviceDescriptor | None = None
    ) -> None:
        self._subscribers.deliver(
            event, event.descriptor or self.devices.get(event.dev_eui), previous
        )

    async def refresh(self) -> None:
        """Replace the device list from one complete registry scan and emit changes."""
        generation = self._refresh_generation
        async with self._lock:
            if self._completed_refresh > generation:
                return
            # Requests arriving during this scan require one subsequent scan.
            self._refresh_generation += 1
            devices = {}
            identifiers = {}
            for app in self.application_ids:
                page = 1
                while True:
                    result = await self._registry.List(
                        message(
                            "ListEndDevicesRequest",
                            application_ids={"application_id": app},
                            limit=100,
                            page=page,
                            field_mask={"paths": ["name", "version_ids"]},
                        ),
                        metadata=self.metadata,
                        timeout=15,
                    )
                    for device in result.end_devices:
                        if not device.ids.dev_eui:
                            continue
                        eui = device.ids.dev_eui.hex()
                        if eui in devices:
                            raise ConnectionUnavailable(
                                "Duplicate DevEUI in selected applications"
                            )
                        devices[eui] = DeviceDescriptor(
                            network_id=self.network_id,
                            stack=self.stack_type,
                            dev_eui=eui,
                            application_id=app,
                            name=device.name or device.ids.device_id,
                            profile_id="",
                            brand_id=device.version_ids.brand_id or None,
                            model_id=device.version_ids.model_id,
                        )
                        identifiers[eui] = device.ids
                    if len(result.end_devices) < 100:
                        break
                    page += 1
            previous, self.devices = self.devices, devices
            self._ids = identifiers
            for eui, descriptor in previous.items():
                if eui not in devices:
                    self._emit(RemovedEvent(descriptor=descriptor))
            for eui, descriptor in devices.items():
                if eui not in previous:
                    self._emit(AddedEvent(descriptor=descriptor))
                elif descriptor != previous[eui]:
                    self._emit(UpdatedEvent(descriptor=descriptor), previous[eui])
            self._completed_refresh = self._refresh_generation

    async def _load_history(self, eui: str) -> None:
        """Emit the last uplink, join and status that the Network Server keeps."""
        try:
            device = await self._network.Get(
                message(
                    "GetEndDeviceRequest",
                    end_device_ids=self._ids[eui],
                    field_mask={"paths": _HISTORY_PATHS},
                ),
                metadata=self.metadata,
                timeout=15,
            )
        except grpc.RpcError as error:
            _LOGGER.debug("No TTS history for %s: %s", eui, error.code().name)
            return
        descriptor = self.devices.get(eui)
        if descriptor is None:
            return
        events: list[DeviceEvent] = []
        if device.session.HasField("started_at"):
            events.append(
                JoinEvent(
                    descriptor=descriptor,
                    received_at=device.session.started_at.ToDatetime(tzinfo=UTC),
                    dev_addr=device.session.dev_addr.hex(),
                    historical=True,
                )
            )
        uplinks = [
            up
            for up in device.mac_state.recent_uplinks
            if up.payload.m_hdr.m_type in (2, 4)  # UNCONFIRMED_UP, CONFIRMED_UP
            and up.HasField("received_at")
        ]
        if uplinks:
            # The Network Server keeps the application payload encrypted.
            events.append(
                UplinkEvent(
                    descriptor=descriptor,
                    received_at=uplinks[-1].received_at.ToDatetime(tzinfo=UTC),
                    data=b"",
                    f_port=uplinks[-1].payload.mac_payload.f_port,
                    receptions=tuple(
                        GatewayReception(
                            rx.gateway_ids.gateway_id or rx.gateway_ids.eui.hex(),
                            rx.channel_rssi,
                            rx.snr,
                        )
                        for rx in uplinks[-1].rx_metadata
                    ),
                    historical=True,
                )
            )
        if device.HasField("last_dev_status_received_at"):
            events.append(
                StatusEvent(
                    descriptor=descriptor,
                    received_at=device.last_dev_status_received_at.ToDatetime(
                        tzinfo=UTC
                    ),
                    margin=device.downlink_margin,
                    external_power_source=device.power_state == 2,  # POWER_EXTERNAL
                    battery_level_unavailable=not device.HasField("battery_percentage"),
                    battery_level=device.battery_percentage.value * 100,
                    historical=True,
                )
            )
        for event in sorted(events, key=lambda event: event.received_at):
            self._emit(event)

    async def _lifecycle(self) -> None:
        try:
            call = self._events.Stream(
                message(
                    "StreamEventsRequest",
                    identifiers=[
                        {"application_ids": {"application_id": app}}
                        for app in self.application_ids
                    ],
                    names=[
                        "end_device.create",
                        "end_device.update",
                        "end_device.delete",
                        "end_device.batch.delete",
                    ],
                ),
                metadata=self.metadata,
            )
            await call.initial_metadata()
            # Events sends an explicit start event after authorization/subscription.
            async for event in call:
                if event.name == "events.stream.start":
                    self._ready.set()
                else:
                    await self.refresh()
            raise ConnectionUnavailable("TTS lifecycle stream ended")
        except Exception as error:
            self._failed(error)

    async def _traffic(self, app: str) -> None:
        try:
            async for up in self._application.Subscribe(
                message("ApplicationIdentifiers", application_id=app),
                metadata=self.metadata,
            ):
                await self.handle_message(up)
            raise ConnectionUnavailable("TTS application stream ended")
        except Exception as error:
            self._failed(error)

    async def _poll(self) -> None:
        try:
            while True:
                await asyncio.sleep(self.poll_interval)
                await self.refresh()
        except Exception as error:
            self._failed(error)

    async def handle_message(self, up: Any) -> None:
        """Translate upstream traffic to immutable typed events."""
        app = up.end_device_ids.application_ids.application_id
        if app not in self.application_ids:
            return
        eui = up.end_device_ids.dev_eui.hex()
        if not eui:
            return
        if eui not in self.devices:
            await self.refresh()
        if eui not in self.devices:
            return
        if (
            self._ids[eui].device_id != up.end_device_ids.device_id
            or self.devices[eui].application_id != app
        ):
            return
        fields: dict[str, Any]
        event_class: type[UplinkEvent | JoinEvent | LocationEvent | AckEvent]
        if up.HasField("uplink_message"):
            uplink = up.uplink_message
            if uplink.HasField("app_s_key"):
                raise ConnectionUnavailable(
                    "TTS supplied an encrypted application payload"
                )
            event_class = UplinkEvent
            fields = {
                "data": bytes(uplink.frm_payload),
                "f_port": uplink.f_port,
                "receptions": tuple(
                    GatewayReception(
                        rx.gateway_ids.gateway_id or rx.gateway_ids.eui.hex(),
                        rx.rssi,
                        rx.snr,
                    )
                    for rx in uplink.rx_metadata
                ),
            }
        elif up.HasField("join_accept"):
            event_class = JoinEvent
            fields = {"dev_addr": up.end_device_ids.dev_addr.hex()}
        elif up.HasField("location_solved"):
            if not up.location_solved.HasField("location"):
                return
            location = up.location_solved.location
            event_class = LocationEvent
            fields = {
                "latitude": location.latitude,
                "longitude": location.longitude,
                "altitude": location.altitude,
            }
        elif any(
            up.HasField(name)
            for name in ("downlink_ack", "downlink_nack", "downlink_failed")
        ):
            confirmed = up.HasField("downlink_ack")
            downlink = (
                up.downlink_ack
                if confirmed
                else up.downlink_nack
                if up.HasField("downlink_nack")
                else up.downlink_failed.downlink
            )
            correlation = next(
                (
                    cid
                    for cid in downlink.correlation_ids
                    if cid.startswith("lorawan-connection:")
                ),
                None,
            )
            if correlation is None:
                return
            event_class = AckEvent
            fields = {"queue_item_id": correlation, "acknowledged": confirmed}
        else:
            return
        self._emit(
            event_class(
                descriptor=self.devices[eui],
                **fields,
                received_at=up.received_at.ToDatetime(tzinfo=UTC)
                if up.HasField("received_at")
                else datetime.now(UTC),
            )
        )

    async def async_subscribe(
        self,
        *,
        brands: frozenset[tuple[str, int | str]] | None = None,
        listener: Callable[[DeviceEvent], None],
    ) -> Unsubscribe:
        """Deliver matching inventory, then live events. None selects all vendors."""
        self._check_available()
        return self._subscribers.add(
            brands, listener, replay=tuple(self.devices.values())
        )

    def on_disconnect(self, listener: Callable[[], None]) -> Unsubscribe:
        """Notify after connection loss. Callers own recovery."""
        if self._closed:
            raise ConnectionUnavailable("TTS connection is closed")
        return subscribe(self._disconnect, lambda _: listener())

    async def async_send_downlink(self, downlink: Downlink) -> str:
        """Queue once and retain a correlation ID for application acknowledgements."""
        if not self.available or self._closed:
            raise DownlinkError("TTS connection is unavailable")
        if downlink.expires_at is not None:
            raise DownlinkError("TTS does not support downlink queue expiry")
        if downlink.dev_eui not in self._ids:
            raise DownlinkError("Device no longer exists")
        correlation = f"lorawan-connection:{uuid4()}"
        try:
            await self._application.DownlinkQueuePush(
                message(
                    "DownlinkQueueRequest",
                    end_device_ids=self._ids[downlink.dev_eui],
                    downlinks=[
                        {
                            "f_port": downlink.f_port,
                            "frm_payload": downlink.data,
                            "confirmed": downlink.confirmed,
                            "correlation_ids": [correlation],
                            "priority": "NORMAL",
                        }
                    ],
                ),
                metadata=self.metadata,
                timeout=15,
            )
        except grpc.RpcError as error:
            raise DownlinkError(
                f"TTS rejected the downlink ({error.code().name})"
            ) from error
        return correlation

    def _check_available(self) -> None:
        if not self.available or self._closed:
            raise ConnectionUnavailable("TTS connection is unavailable")

    def _failed(self, error: Exception) -> None:
        if self._closed or self.error is not None:
            return
        self.available = False
        self.error = _connection_error(error)
        self._ready.set()
        notify(self._disconnect, None)
        for task in self._tasks:
            if task is not asyncio.current_task():
                task.cancel()

    async def close(self) -> None:
        """Release streams and both channels. Do not trigger reconnect callbacks."""
        self._closed = True
        self.available = False
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        self._subscribers.clear()
        self._disconnect.clear()
        await asyncio.gather(*(channel.close() for channel in self._channels))
