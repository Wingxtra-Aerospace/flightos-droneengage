"""FlightOS DroneEngage extension: runs the DroneEngage modules and serves their settings page."""

import html
import json
import os
import signal
import subprocess
import threading
import time
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional
from urllib.parse import parse_qs

DATA_DIR = Path(os.environ.get("DE_DATA_DIR", "/data"))
DE_HOME = Path(os.environ.get("DE_HOME", "/opt/droneengage"))
WEB_PORT = int(os.environ.get("DE_WEB_PORT", "8078"))
VERSION = os.environ.get("DE_EXTENSION_VERSION", "dev")
SETTINGS_FILE = DATA_DIR / "settings.json"
GENERATED_DIR = DATA_DIR / "generated"
VIDEO4LINUX = Path("/sys/class/video4linux")
ENDPOINTS_URL = "http://127.0.0.1/ardupilot-manager/v1.0/endpoints/"
ENDPOINT_NAME = "DroneEngage"

DEFAULT_SETTINGS: Dict[str, Any] = {
    "auth_ip": "auth.bridge.wingxtra.com",
    "auth_port": 443,
    "auth_verify_ssl": False,
    "userName": "",
    "accessCode": "",
    "unitID": "",
    "groupID": "1",
    "unitDescription": "",
    "mavlink_port": 14570,
    "camera_enabled": True,
}


def strip_json_comments(text: str) -> str:
    """DroneEngage configs are JSON with // and /* */ comments, which may also appear inside strings."""
    result: List[str] = []
    index, length = 0, len(text)
    in_string = False
    while index < length:
        char = text[index]
        if in_string:
            result.append(char)
            if char == "\\" and index + 1 < length:
                result.append(text[index + 1])
                index += 1
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
            result.append(char)
        elif text.startswith("//", index):
            end = text.find("\n", index)
            index = length if end == -1 else end
            continue
        elif text.startswith("/*", index):
            end = text.find("*/", index + 2)
            index = length if end == -1 else end + 2
            continue
        else:
            if char in "}]":
                # Upstream files sometimes leave a trailing comma before a closing brace
                position = len(result) - 1
                while position >= 0 and result[position].isspace():
                    position -= 1
                if position >= 0 and result[position] == ",":
                    del result[position]
            result.append(char)
        index += 1
    return "".join(result)


def load_commented_json(path: Path) -> Dict[str, Any]:
    return dict(json.loads(strip_json_comments(path.read_text(encoding="utf-8"))))


def deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def load_settings() -> Dict[str, Any]:
    settings = dict(DEFAULT_SETTINGS)
    if SETTINGS_FILE.exists():
        settings.update(json.loads(SETTINGS_FILE.read_text(encoding="utf-8")))
    return settings


def save_settings(settings: Dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    temporary = SETTINGS_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(SETTINGS_FILE)


def is_configured(settings: Dict[str, Any]) -> bool:
    return all(str(settings.get(key, "")).strip() for key in ("auth_ip", "userName", "accessCode", "unitID"))


def module_override(name: str) -> Dict[str, Any]:
    """Optional per-drone overrides, e.g. /data/de_camera.override.json for ICE servers or capture size."""
    path = DATA_DIR / f"{name}.override.json"
    return load_commented_json(path) if path.exists() else {}


def usb_cameras() -> List[Dict[str, Any]]:
    """Capture nodes of USB cameras, as de_camera camera_list entries."""
    cameras: List[Dict[str, Any]] = []
    nodes = [node for node in VIDEO4LINUX.glob("video*") if node.name[len("video") :].isdigit()]
    for node in sorted(nodes, key=lambda node: int(node.name[len("video") :])):
        try:
            # Index 0 is the capture node, UVC cameras add a metadata node with index 1
            if "/usb" not in os.path.realpath(node / "device") or (node / "index").read_text().strip() != "0":
                continue
            name = (node / "name").read_text().strip() or node.name
        except OSError:
            continue
        taken = {camera["name"] for camera in cameras}
        unique, suffix = name, 2
        while unique in taken:
            unique, suffix = f"{name} {suffix}", suffix + 1
        cameras.append({"name": unique, "device_num": int(node.name[len("video") :])})
    return cameras


def write_module_configs(settings: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    comm = load_commented_json(DE_HOME / "de_comm" / "de_comm.config.module.json")
    comm.update(
        {
            "auth_ip": settings["auth_ip"],
            "auth_port": int(settings["auth_port"]),
            "auth_verify_ssl": bool(settings["auth_verify_ssl"]),
            "root_certificate_path": str(DE_HOME / "de_comm" / "root.crt"),
            "userName": settings["userName"],
            "accessCode": settings["accessCode"],
            "unitID": settings["unitID"],
            "groupID": str(settings["groupID"]),
            "unitDescription": settings["unitDescription"] or settings["unitID"],
            # No GPIO inside the container
            "led_pins_enabled": False,
            "buzzer_pins_enabled": False,
        }
    )
    mavlink = load_commented_json(DE_HOME / "de_mavlink" / "de_mavlink.config.module.json")
    # FlightOS owns the flight controller link: de_mavlink listens for a router endpoint instead of a serial port
    mavlink["fcb_connection_uri"] = {"type": "udp", "ip": "127.0.0.1", "port": int(settings["mavlink_port"])}
    configs = {"de_comm": comm, "de_mavlink": mavlink}
    camera_template = DE_HOME / "de_camera" / "de_camera.config.module.json"
    if camera_template.exists():
        camera = load_commented_json(camera_template)
        camera["media_folder"] = str(DATA_DIR / "media")
        # Above 640x480 WebRTC captures MJPEG, which arrives garbled from common UVC cameras such as the C310
        camera.setdefault("streaming", {}).update({"capture_width": 640, "capture_height": 480})
        if "camera" not in module_override("de_camera"):
            # The default /dev/video scan also opens the Pi's codec and ISP nodes, which the GCS lists as cameras
            camera["camera"] = {"camera_list": usb_cameras()}
        configs["de_camera"] = camera
    written: Dict[str, Dict[str, Any]] = {}
    for name, config in configs.items():
        # The pinned de_comm and newer modules disagree on the unix socket path; UDP works across versions
        config["use_unix_socket"] = False
        written[name] = deep_merge(config, module_override(name))
        path = GENERATED_DIR / f"{name}.config.module.json"
        path.write_text(json.dumps(written[name], indent=2), encoding="utf-8")
        os.chmod(path, 0o600)
    return written


def register_mavlink_endpoint(port: int) -> str:
    try:
        with urllib.request.urlopen(ENDPOINTS_URL, timeout=10) as response:
            endpoints = json.load(response)
        existing = next((endpoint for endpoint in endpoints if endpoint["name"] == ENDPOINT_NAME), None)
        wanted = {
            "name": ENDPOINT_NAME,
            "owner": "wingxtra.droneengage",
            "connection_type": "udpout",
            "place": "127.0.0.1",
            "argument": port,
            "persistent": True,
            "protected": False,
            "enabled": True,
            "overwrite_settings": False,
        }
        if existing is not None:
            if all(existing.get(key) == wanted[key] for key in ("connection_type", "place", "argument", "enabled")):
                return "ok"
            method = "PUT"
        else:
            method = "POST"
        request = urllib.request.Request(
            ENDPOINTS_URL,
            data=json.dumps([wanted]).encode(),
            headers={"Content-Type": "application/json"},
            method=method,
        )
        with urllib.request.urlopen(request, timeout=10):
            return "ok"
    except Exception as error:  # pylint: disable=broad-except
        return f"failed: {error}"


class Module:
    def __init__(self, name: str, binary: str) -> None:
        self.name = name
        self.binary = DE_HOME / name / binary
        self.process: Optional[subprocess.Popen[bytes]] = None
        self.log: Deque[str] = deque(maxlen=200)
        self.restarts = 0
        self.started_at = 0.0
        self.wanted = False
        self.lock = threading.Lock()

    def available(self) -> bool:
        return self.binary.exists()

    def start(self) -> None:
        with self.lock:
            self.wanted = True
            if self.process is not None and self.process.poll() is None:
                return
            config = GENERATED_DIR / f"{self.name}.config.module.json"
            self.process = subprocess.Popen(  # pylint: disable=consider-using-with
                [str(self.binary), "-c", str(config)],
                cwd=str(self.binary.parent),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
            self.started_at = time.monotonic()
            threading.Thread(target=self._read_output, args=(self.process,), daemon=True).start()

    def _read_output(self, process: "subprocess.Popen[bytes]") -> None:
        assert process.stdout is not None
        for raw in process.stdout:
            line = raw.decode(errors="replace").rstrip()
            self.log.append(line)
            print(f"[{self.name}] {line}", flush=True)

    def stop(self) -> None:
        with self.lock:
            self.wanted = False
            process, self.process = self.process, None
        if process is not None and process.poll() is None:
            process.send_signal(signal.SIGTERM)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()

    def supervise(self) -> None:
        with self.lock:
            exited = self.wanted and self.process is not None and self.process.poll() is not None
        if exited:
            # Back off when a module keeps crashing right after start
            if time.monotonic() - self.started_at < 10:
                time.sleep(5)
            self.restarts += 1
            self.log.append(f"--- restarting (exit code {self.process.returncode if self.process else '?'}) ---")
            self.start()

    def status(self) -> str:
        if not self.available():
            return "not included for this architecture"
        if not self.wanted:
            return "stopped"
        if self.process is not None and self.process.poll() is None:
            return "running"
        return "restarting"


class Manager:
    def __init__(self) -> None:
        self.modules = {
            "de_comm": Module("de_comm", "de_comm"),
            "de_mavlink": Module("de_mavlink", "de_ardupilot"),
            "de_camera": Module("de_camera", "de_camera"),
        }
        self.endpoint_status = "not registered"
        self.lock = threading.Lock()

    def apply(self) -> None:
        with self.lock:
            settings = load_settings()
            for module in self.modules.values():
                module.stop()
            if not is_configured(settings):
                return
            configs = write_module_configs(settings)
            self.endpoint_status = register_mavlink_endpoint(int(settings["mavlink_port"]))
            for name, module in self.modules.items():
                if name == "de_camera" and not settings["camera_enabled"]:
                    continue
                if name == "de_camera" and configs.get(name, {}).get("camera", {}).get("camera_list") == []:
                    module.log.append("--- no USB camera found, plug one in and save the settings again ---")
                    continue
                if module.available():
                    module.start()

    def run(self) -> None:
        self.apply()
        while True:
            for module in self.modules.values():
                module.supervise()
            time.sleep(1)


MANAGER = Manager()

PAGE = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>DroneEngage</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
body{{font-family:system-ui,sans-serif;margin:0;background:#0f1720;color:#e6edf3}}
main{{max-width:760px;margin:0 auto;padding:24px}}
h1{{font-size:22px;margin:0 0 4px}} h2{{font-size:16px;margin:28px 0 10px}}
p.sub{{color:#8b98a5;margin:0 0 20px}}
label{{display:block;margin:12px 0 4px;color:#c9d4df;font-size:14px}}
input[type=text],input[type=password],input[type=number]{{width:100%;box-sizing:border-box;padding:8px 10px;
border:1px solid #2d3b4a;border-radius:6px;background:#16212c;color:#e6edf3;font-size:14px}}
.row{{display:grid;grid-template-columns:1fr 1fr;gap:12px}}
.check{{display:flex;gap:8px;align-items:center;margin-top:14px}}
button{{margin-top:20px;padding:9px 18px;border:0;border-radius:6px;background:#2f81f7;color:#fff;font-size:14px;cursor:pointer}}
table{{width:100%;border-collapse:collapse;font-size:14px}} td{{padding:6px 4px;border-bottom:1px solid #22303d}}
.ok{{color:#3fb950}} .warn{{color:#d29922}} .note{{background:#16212c;border:1px solid #2d3b4a;border-radius:6px;padding:10px 12px}}
details{{margin-top:8px}} pre{{background:#0a1118;padding:10px;overflow:auto;max-height:260px;font-size:12px}}
</style></head><body><main>
<h1>DroneEngage</h1><p class="sub">Cloud link, telemetry and video for this drone &middot; extension {version}</p>
{message}
<h2>Status</h2><table>{status_rows}
<tr><td>MAVLink endpoint (UDP 127.0.0.1:{mavlink_port})</td><td>{endpoint_status}</td></tr></table>
<h2>Connection</h2>
<form method="post" action="save">
<div class="row"><div><label>Server</label><input type="text" name="auth_ip" value="{auth_ip}" required></div>
<div><label>Port</label><input type="number" name="auth_port" value="{auth_port}" required></div></div>
<label>Account (email)</label><input type="text" name="userName" value="{userName}" autocomplete="off">
<label>Access code {access_code_note}</label>
<input type="password" name="accessCode" value="" placeholder="{access_code_placeholder}" autocomplete="new-password">
<div class="row"><div><label>Unit ID</label><input type="text" name="unitID" value="{unitID}"></div>
<div><label>Group ID</label><input type="text" name="groupID" value="{groupID}"></div></div>
<label>Description</label><input type="text" name="unitDescription" value="{unitDescription}">
<label>MAVLink port</label><input type="number" name="mavlink_port" value="{mavlink_port}">
<div class="check"><input type="checkbox" id="cam" name="camera_enabled" {camera_checked}>
<label for="cam" style="margin:0">Stream cameras (de_camera)</label></div>
<div class="check"><input type="checkbox" id="ssl" name="auth_verify_ssl" {ssl_checked}>
<label for="ssl" style="margin:0">Verify the server's TLS certificate</label></div>
<button type="submit">Save and restart DroneEngage</button>
</form>
<h2>Logs</h2>{logs}
</main></body></html>"""


def render_page(message: str = "") -> bytes:
    settings = load_settings()
    rows = []
    for name, module in MANAGER.modules.items():
        state = module.status()
        css = "ok" if state == "running" else "warn"
        restarts = f" &middot; {module.restarts} restarts" if module.restarts else ""
        rows.append(f'<tr><td>{name}</td><td class="{css}">{html.escape(state)}{restarts}</td></tr>')
    logs = "".join(
        f"<details><summary>{name}</summary><pre>{html.escape(chr(10).join(module.log))}</pre></details>"
        for name, module in MANAGER.modules.items()
    )
    if not is_configured(settings) and not message:
        message = '<p class="note warn">Enter the server, account, access code and unit ID to connect this drone.</p>'
    has_code = bool(settings["accessCode"])
    values = {key: html.escape(str(settings[key]), quote=True) for key in DEFAULT_SETTINGS if key != "accessCode"}
    return PAGE.format(
        version=html.escape(VERSION),
        message=message,
        status_rows="".join(rows),
        endpoint_status=html.escape(MANAGER.endpoint_status),
        access_code_note="(saved; leave empty to keep it)" if has_code else "",
        access_code_placeholder="••••••••" if has_code else "",
        camera_checked="checked" if settings["camera_enabled"] else "",
        ssl_checked="checked" if settings["auth_verify_ssl"] else "",
        logs=logs,
        **{key: value for key, value in values.items() if key not in ("camera_enabled", "auth_verify_ssl")},
    ).encode()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # pylint: disable=redefined-builtin
        return

    def _send(self, body: bytes, content_type: str = "text/html; charset=utf-8", code: int = 200) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # pylint: disable=invalid-name
        path = self.path.split("?")[0]
        if path == "/health":
            self._send(b'{"alive":true}', "application/json")
        elif path == "/register_service":
            service = {
                "name": "DroneEngage",
                "description": "DroneEngage cloud link, telemetry and video",
                "icon": "mdi-cloud-sync",
                "company": "Wingxtra Aerospace",
                "version": VERSION,
                "webpage": "https://github.com/Wingxtra-Aerospace/flightos-droneengage",
                "api": "",
            }
            self._send(json.dumps(service).encode(), "application/json")
        elif path in ("/", "/index.html"):
            self._send(render_page())
        else:
            self._send(b"not found", "text/plain", 404)

    def do_POST(self) -> None:  # pylint: disable=invalid-name
        if self.path.split("?")[0].rstrip("/").split("/")[-1] != "save":
            self._send(b"not found", "text/plain", 404)
            return
        length = int(self.headers.get("Content-Length", "0"))
        form = {key: values[0] for key, values in parse_qs(self.rfile.read(length).decode()).items()}
        settings = load_settings()
        for key in ("auth_ip", "userName", "unitID", "groupID", "unitDescription"):
            settings[key] = form.get(key, "").strip()
        if form.get("accessCode", "").strip():
            settings["accessCode"] = form["accessCode"].strip()
        try:
            settings["auth_port"] = int(form.get("auth_port", settings["auth_port"]))
            settings["mavlink_port"] = int(form.get("mavlink_port", settings["mavlink_port"]))
        except ValueError:
            self._send(render_page('<p class="note warn">Ports must be numbers.</p>'))
            return
        settings["camera_enabled"] = "camera_enabled" in form
        settings["auth_verify_ssl"] = "auth_verify_ssl" in form
        save_settings(settings)
        threading.Thread(target=MANAGER.apply, daemon=True).start()
        self._send(render_page('<p class="note ok">Saved. DroneEngage is restarting with the new settings.</p>'))


def main() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    threading.Thread(target=MANAGER.run, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", WEB_PORT), Handler)

    def shutdown(*_args: Any) -> None:
        for module in MANAGER.modules.values():
            module.stop()
        os._exit(0)  # pylint: disable=protected-access

    signal.signal(signal.SIGTERM, shutdown)
    server.serve_forever()


if __name__ == "__main__":
    main()
