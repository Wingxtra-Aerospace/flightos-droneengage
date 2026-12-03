import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

import main  # noqa: E402  pylint: disable=wrong-import-position

COMM_TEMPLATE = """{
    /* comment */
    "module_id" : "MT_1",
    "auth_ip" : "cloud.ardupilot.org", // trailing comment
    "userName" : "", "accessCode" : "",
    "led_pins_enabled" : true,
}"""
MAVLINK_TEMPLATE = '{"module_id": "FCB_CTRL", "fcb_connection_uri": {"type": "tcp", "ip": "0.0.0.0", "port": 7600}}'
CAMERA_TEMPLATE = '{"module_id": "HorusEye", "streaming": {"capture_width": 1024, "capture_fps": 30}}'


class StripCommentsTest(unittest.TestCase):
    def test_keeps_comment_markers_inside_strings(self) -> None:
        text = '{"url": "turn://x/*y*/", // c\n "list": [1, 2,], /* z */ "q": "a\\"//",}'
        self.assertEqual(json.loads(main.strip_json_comments(text)), {"url": "turn://x/*y*/", "list": [1, 2], "q": 'a"//'})


class ModuleConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        root = Path(self.temp.name)
        for name, template in (
            ("de_comm", COMM_TEMPLATE),
            ("de_mavlink", MAVLINK_TEMPLATE),
            ("de_camera", CAMERA_TEMPLATE),
        ):
            (root / "home" / name).mkdir(parents=True)
            (root / "home" / name / f"{name}.config.module.json").write_text(template, encoding="utf-8")
        self.patches = {
            "DE_HOME": root / "home",
            "DATA_DIR": root / "data",
            "SETTINGS_FILE": root / "data" / "settings.json",
            "GENERATED_DIR": root / "data" / "generated",
        }
        self.saved = {key: getattr(main, key) for key in self.patches}
        for key, value in self.patches.items():
            setattr(main, key, value)

    def tearDown(self) -> None:
        for key, value in self.saved.items():
            setattr(main, key, value)
        self.temp.cleanup()

    def generated(self, name: str) -> dict:
        return json.loads((main.GENERATED_DIR / f"{name}.config.module.json").read_text(encoding="utf-8"))

    def test_settings_reach_module_configs(self) -> None:
        settings = dict(main.DEFAULT_SETTINGS, userName="pilot@example.com", accessCode="code", unitID="Platform_1")
        main.write_module_configs(settings)

        comm = self.generated("de_comm")
        self.assertEqual(comm["auth_ip"], "auth.bridge.wingxtra.com")
        self.assertEqual(comm["unitID"], "Platform_1")
        self.assertEqual(comm["unitDescription"], "Platform_1")
        self.assertFalse(comm["led_pins_enabled"])
        self.assertEqual(
            self.generated("de_mavlink")["fcb_connection_uri"], {"type": "udp", "ip": "127.0.0.1", "port": 14570}
        )
        self.assertEqual(self.generated("de_camera")["media_folder"], str(main.DATA_DIR / "media"))

    def test_overrides_are_merged(self) -> None:
        main.DATA_DIR.mkdir(parents=True)
        (main.DATA_DIR / "de_camera.override.json").write_text('{"streaming": {"capture_fps": 15}}', encoding="utf-8")
        main.write_module_configs(dict(main.DEFAULT_SETTINGS, userName="a", accessCode="b", unitID="c"))

        self.assertEqual(self.generated("de_camera")["streaming"], {"capture_width": 1024, "capture_fps": 15})

    def test_settings_file_is_private(self) -> None:
        main.save_settings(dict(main.DEFAULT_SETTINGS, accessCode="secret"))

        self.assertEqual(main.load_settings()["accessCode"], "secret")
        if os.name == "posix":
            self.assertEqual(main.SETTINGS_FILE.stat().st_mode & 0o777, 0o600)

    def test_unconfigured_until_credentials_are_set(self) -> None:
        self.assertFalse(main.is_configured(main.DEFAULT_SETTINGS))
        self.assertTrue(main.is_configured(dict(main.DEFAULT_SETTINGS, userName="a", accessCode="b", unitID="c")))


if __name__ == "__main__":
    unittest.main()
