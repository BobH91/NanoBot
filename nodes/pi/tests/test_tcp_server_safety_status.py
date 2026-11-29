import importlib
import logging
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


class TestTcpServerSafetyStatus(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pi_dir = str(Path("nodes/pi").resolve())
        sys.path.insert(0, pi_dir)

        fake_drive = types.ModuleType("drive")
        fake_drive.get_driver = lambda: None
        fake_drive.shutdown_driver = lambda: None

        with patch.dict(sys.modules, {"drive": fake_drive}):
            with patch(
                "logging.FileHandler",
                return_value=logging.NullHandler(),
            ):
                cls.server = importlib.import_module("tcp_server")

    @classmethod
    def tearDownClass(cls):
        sys.modules.pop("tcp_server", None)
        sys.path.remove(str(Path("nodes/pi").resolve()))

    def check_status_without_driver(self, latched):
        with patch.object(
            self.server,
            "MOTOR_SAFETY",
            SimpleNamespace(estop_latched=latched),
        ):
            with patch.object(
                self.server,
                "get_driver",
                side_effect=AssertionError(
                    "safety_status must not access the motor driver"
                ),
            ) as get_driver:
                response = self.server.dispatch(
                    {"cmd": "safety_status"}
                )

        self.assertEqual(
            response,
            {"status": "ok", "estop_latched": latched},
        )
        get_driver.assert_not_called()

    def test_reports_latched_without_driver_access(self):
        self.check_status_without_driver(True)

    def test_reports_cleared_without_driver_access(self):
        self.check_status_without_driver(False)


if __name__ == "__main__":
    unittest.main()
