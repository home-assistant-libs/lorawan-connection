---
title: Connecting to The Things Stack
description: Read devices and live traffic through The Things Stack gRPC APIs.
---

The Things Stack backend supplies device inventory, live events, and downlinks
over gRPC. Register devices in the selected applications before connecting.

Install its optional dependencies:

```sh
pip install "lorawan-connection[tts]"
```

## The Things Network regions

`TTN_REGIONS` lists the hosted [The Things Network regions](https://www.thethingsindustries.com/docs/concepts/ttn/):
`eu1`, `nam1`, and `au1`.

```python
from lorawan_connection.backend.tts import TTN_REGIONS

endpoints = {
    region: f"https://{region}.cloud.thethings.network:8884" for region in TTN_REGIONS
}
```

The Identity Server endpoint is `https://eu1.cloud.thethings.network:8884` for all
three regions. Self-hosted deployments use their own endpoints.

## Connect a device library

Use the [SenseCAP example library](/lorawan-connection/getting-started/quickstart/#example-library)
as `sensecap_lorawan.py`. Set `TTS_API_KEY` and `TTS_APPLICATION_ID`, then run:

```python
import asyncio
import os

from lorawan_connection import DeviceCollection
from lorawan_connection.backend.tts import TTSConnection
from sensecap_lorawan import S2101


async def main() -> None:
    connection = TTSConnection(
        "https://application-server.example.com:8884",
        os.environ["TTS_API_KEY"],
        identity_server="https://identity-server.example.com:8884",
        application_ids=[os.environ["TTS_APPLICATION_ID"]],
        network_id="my-tts-network",
    )
    devices = DeviceCollection(connection, [S2101])
    disconnected = asyncio.Event()
    unsubscribe = connection.on_disconnect(disconnected.set)

    def added(device: S2101) -> None:
        device.add_update_listener(lambda: print(device.temperature, device.humidity))

    unsubscribe_added = devices.subscribe_device_added(added)
    try:
        await connection.async_connect()
        await devices.async_setup()
        await disconnected.wait()
        raise connection.error or RuntimeError("Disconnected")
    finally:
        unsubscribe_added()
        unsubscribe()
        devices.close()
        await connection.close()


asyncio.run(main())
```

Use the gRPC endpoints supplied by your deployment. Omit `identity_server` when
both services use the same endpoint. `https` verifies certificates with system
trust roots. `http` explicitly enables plaintext for a trusted local server.

Select application IDs explicitly. Application-scoped API keys do not need user
or administrator access. The key needs `RIGHT_APPLICATION_DEVICES_READ` and
`RIGHT_APPLICATION_TRAFFIC_READ`. Add `RIGHT_APPLICATION_TRAFFIC_DOWN_WRITE` for
commands. A key must cover every selected application.

Device `version_ids.brand_id` and `version_ids.model_id` select models in the
`tts` catalog namespace. Devices without a DevEUI are skipped. Devices without
catalog identity remain in inventory but do not select a vendor model.

## Find applications

Call `applications()` to validate the API key and fetch application IDs and names.
An application-scoped key returns its application ID as both the key and label.
User and organization keys list their applications and require the corresponding
application-list permission. An empty result means no applications are available.

```python
connection = TTSConnection(
    "https://eu1.cloud.thethings.network:8884",
    api_key,
    application_ids=[],
    network_id="discovery",
)
try:
    applications = await connection.applications()
finally:
    await connection.close()
```

Pass the selected IDs to a new connection. An empty `application_ids` list is
allowed for discovery; `inventory()` and `async_connect()` require a selection.
Connecting verifies device and traffic read permissions for the selected applications.

## Lifecycle and recovery

The adapter reads complete inventory snapshots and starts application and device
lifecycle streams. It reconciles inventory after the lifecycle subscription starts.
It also refreshes every 30 seconds to catch missed lifecycle events. An incomplete
read does not replace the previous inventory.

An unknown-device uplink triggers inventory refresh before delivery. Raw uplinks,
join events, locations, positive and negative acknowledgements, and command failures
map to shared library events. Encrypted application payloads are rejected because
device libraries need plaintext bytes. Unsupported application messages are ignored.
The adapter does not deliver live status, gateway transmission, or general log events.

A failed stream withdraws availability and notifies disconnect listeners once.
The application owns reconnection: close the failed adapter and create a replacement.
`AuthenticationError` reports rejected credentials or missing read permissions.
`ConnectionUnavailable` reports connection failures. Closing the adapter cancels
its tasks and closes both gRPC channels without notifying disconnect listeners.

The TTS application stream has no readiness acknowledgement before its first
message. Setup checks application read rights and the lifecycle stream. Device
readings can remain unknown until the first uplink. Missed telemetry is not replayed.

During startup, the adapter reads each device from the Network Server with
`NsEndDeviceRegistry.Get`. It delivers the last join, the last data uplink, and the
last status report as events with `historical=True`. The historical uplink has the
gateway receptions and the port, but empty `data`, because the Network Server keeps
the application payload encrypted. The status battery level is a percentage. A
device that the Network Server cannot read gets no historical events.

## Commands and expiry

Commands use `AppAs.DownlinkQueuePush`. A generated correlation ID connects an
ACK, NACK, or downlink failure to the waiting model. A read-only write fails with
`DownlinkError` and leaves the connection available. Commands are never retried.

TTS has no queue-expiry field. The adapter rejects a downlink with `expires_at`
before enqueueing it. The Dragino relay and digital-output methods default to no
expiry and can run through TTS. A local timeout stops waiting but does not remove
a queued command. It may be delivered later.

Queue clearing is a separate operation that needs a live server connection. It
cannot undo a command already sent and can remove other pending commands. The
backend does not clear queues automatically when a command times out.

## CLI

Select `--backend tts` in a device library's CLI:

```sh
python -m my_sensors --backend tts \
  --server https://application-server.example.com:8884 \
  --identity-server https://identity-server.example.com:8884 \
  --application my-application --api-key-file /path/to/key --json
```

The wheel bundles descriptors from the TTS 3.36.2 API, so no protobuf compiler is
needed at runtime. It uses a private descriptor pool and leaves the `ttn` namespace free.

References: [application API](https://www.thethingsindustries.com/docs/api/reference/grpc/application_server/)
and [events API](https://www.thethingsindustries.com/docs/api/reference/grpc/events/).
