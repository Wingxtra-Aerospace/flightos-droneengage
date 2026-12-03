# DroneEngage for FlightOS

A [FlightOS](https://github.com/Wingxtra-Aerospace/FlightOS) extension that runs the
[DroneEngage](https://github.com/DroneEngage) modules on the drone's companion computer:

| Module | Source | Job |
|---|---|---|
| `de_comm` | [Wingxtra fork](https://github.com/Wingxtra-Aerospace/droneengage_communication), built here | Connects the drone to the DroneEngage server |
| `de_mavlink` | [Wingxtra fork](https://github.com/Wingxtra-Aerospace/droneengage_mavlink), built here | Telemetry and control through the FlightOS MAVLink router |
| `de_camera` | DroneEngage's arm64 release from `cloud.ardupilot.org` (checksum pinned) | WebRTC video from USB cameras |

The camera module needs a full WebRTC tree to build, so the image uses DroneEngage's own release of it.
It is only available on arm64 (Raspberry Pi 4 and newer); amd64 images run without video.
DroneEngage software is redistributed in this image with DroneEngage's permission.

`de_comm` is pinned to upstream `c18c07c` (4.0.0, 2026-08-01): later versions use a login protocol that
the Wingxtra DroneEngage servers do not support yet.

## Install

Install **DroneEngage** from the FlightOS extension store. Then open **DroneEngage** in the FlightOS
sidebar and enter:

- server and port (default `auth.bridge.wingxtra.com:443`)
- account email and access code
- unit ID, group ID and description

Saving writes the module configs and restarts the modules. The access code is stored only on the drone,
in `/usr/blueos/extensions/droneengage/settings.json` (readable by root only).

The extension adds a FlightOS MAVLink endpoint named **DroneEngage** (UDP client to `127.0.0.1:14570`),
so `de_mavlink` never opens the flight controller's serial port itself.

## Advanced settings

Each module's generated config is in `/usr/blueos/extensions/droneengage/generated/`. To change
anything else, put the keys to override in `<module>.override.json` next to `settings.json`, for example
`de_camera.override.json`:

```json
{ "streaming": { "capture_width": 1280, "capture_height": 720, "capture_fps": 15 } }
```

Overrides are merged into the module's default config every time the modules start.

`de_camera` streams the USB cameras that are plugged in when the modules start; the Raspberry Pi's own
codec and ISP devices are left out. Cameras are captured at 640x480: above that, `de_camera` switches the
camera to MJPEG, which arrives garbled from common USB cameras such as the Logitech C310. A camera with
clean MJPEG can be raised with `{ "streaming": { "capture_width": 1280, "capture_height": 720 } }`. After plugging in a camera, save the settings again to restart the
modules. To choose cameras yourself, set `camera` in `de_camera.override.json`, for example
`{ "camera": { "camera_list": [{ "name": "Front", "device_num": 0 }] } }`.

## Development

```bash
python -m unittest discover -s tests
docker build --build-arg VERSION=0.1.0-dev -t droneengage:dev .
```

The module sources are pinned in the `Dockerfile` (`DE_COMM_COMMIT`, `DE_MAVLINK_COMMIT`, `DE_CAMERA_URL`).
Pushing a `v*` tag publishes `ghcr.io/wingxtra-aerospace/flightos-droneengage:<version>` for the store.
