import threading
import unittest

from nodes.pi.motor_safety import MotorSafety


class FakeDriver:
    def __init__(self):
        self.calls = []
        self.estop_entered = threading.Event()
        self.estop_release = threading.Event()
        self.block_estop = False
        self.fail_estop = False

    def set(self, throttle, steering):
        self.calls.append(("drive", throttle, steering))

    def stop(self):
        self.calls.append(("stop",))

    def estop(self):
        self.calls.append(("estop",))
        self.estop_entered.set()
        if self.block_estop:
            if not self.estop_release.wait(timeout=2):
                raise RuntimeError("E-stop test timed out")
        if self.fail_estop:
            raise RuntimeError("simulated E-stop hardware failure")


class TestMotorSafety(unittest.TestCase):
    def test_startup_latched_requires_reset_before_drive(self):
        safety = MotorSafety()
        driver = FakeDriver()

        self.assertTrue(safety.estop_latched)
        response = safety.dispatch(
            "drive", {"throttle": 0.2, "steering": 0.1}, driver
        )
        self.assertEqual(response["status"], "error")
        self.assertEqual(driver.calls, [])

        self.assertEqual(
            safety.dispatch(
                "estop_reset", {}, driver, peer_ip="192.168.4.90"
            ), {"status": "ok"}
        )
        self.assertFalse(safety.estop_latched)

        self.assertEqual(
            safety.dispatch(
                "drive", {"throttle": 0.2, "steering": 0.1}, driver
            ),
            {"status": "ok"},
        )
        self.assertEqual(
            driver.calls,
            [("estop",), ("drive", 0.2, 0.1)],
        )

    def test_reset_rejects_unauthorized_peer(self):
        safety = MotorSafety()
        driver = FakeDriver()

        response = safety.dispatch(
            "estop_reset", {}, driver, peer_ip="192.168.4.99"
        )
        self.assertEqual(response["status"], "error")
        self.assertIn("unauthorized", response["msg"])
        self.assertTrue(safety.estop_latched)
        self.assertEqual(driver.calls, [])

    def test_reset_rejects_missing_peer(self):
        safety = MotorSafety()
        driver = FakeDriver()

        response = safety.dispatch("estop_reset", {}, driver)
        self.assertEqual(response["status"], "error")
        self.assertTrue(safety.estop_latched)
        self.assertEqual(driver.calls, [])

    def test_estop_latches_and_rejects_drive(self):
        safety = MotorSafety()
        driver = FakeDriver()

        self.assertEqual(safety.dispatch("estop", {}, driver), {"status": "ok"})
        self.assertTrue(safety.estop_latched)

        response = safety.dispatch("drive", {"throttle": 0.3}, driver)
        self.assertEqual(response["status"], "error")
        self.assertIn("E-stop active", response["msg"])
        self.assertEqual(driver.calls, [("estop",)])

    def test_stop_allowed_while_latched(self):
        safety = MotorSafety()
        driver = FakeDriver()
        safety.dispatch("estop", {}, driver)

        self.assertEqual(safety.dispatch("stop", {}, driver), {"status": "ok"})
        self.assertTrue(safety.estop_latched)
        self.assertEqual(driver.calls, [("estop",), ("stop",)])

    def test_reset_zeros_outputs_before_allowing_drive(self):
        safety = MotorSafety()
        driver = FakeDriver()
        safety.dispatch("estop", {}, driver)

        self.assertEqual(
            safety.dispatch(
                "estop_reset", {}, driver, peer_ip="192.168.4.90"
            ), {"status": "ok"}
        )
        self.assertFalse(safety.estop_latched)

        self.assertEqual(
            safety.dispatch("drive", {"throttle": 0.1}, driver), {"status": "ok"}
        )
        self.assertEqual(
            driver.calls,
            [("estop",), ("estop",), ("drive", 0.1, 0.0)],
        )

    def test_failed_estop_remains_latched(self):
        safety = MotorSafety()
        driver = FakeDriver()
        driver.fail_estop = True

        with self.assertRaises(RuntimeError):
            safety.dispatch("estop", {}, driver)

        self.assertTrue(safety.estop_latched)
        self.assertEqual(
            safety.dispatch("drive", {"throttle": 0.2}, driver)["status"],
            "error",
        )

    def test_failed_reset_does_not_clear_latch(self):
        safety = MotorSafety()
        driver = FakeDriver()
        safety.dispatch("estop", {}, driver)
        driver.fail_estop = True

        with self.assertRaises(RuntimeError):
            safety.dispatch(
                "estop_reset", {}, driver, peer_ip="192.168.4.90"
            )

        self.assertTrue(safety.estop_latched)

    def test_estop_serializes_against_drive(self):
        safety = MotorSafety()
        driver = FakeDriver()
        driver.block_estop = True
        results = {}

        estop_thread = threading.Thread(
            target=lambda: results.setdefault(
                "estop", safety.dispatch("estop", {}, driver)
            )
        )
        estop_thread.start()
        self.assertTrue(driver.estop_entered.wait(timeout=2))

        drive_thread = threading.Thread(
            target=lambda: results.setdefault(
                "drive", safety.dispatch("drive", {"throttle": 0.2}, driver)
            )
        )
        drive_thread.start()

        driver.estop_release.set()
        estop_thread.join(timeout=2)
        drive_thread.join(timeout=2)

        self.assertFalse(estop_thread.is_alive())
        self.assertFalse(drive_thread.is_alive())
        self.assertEqual(results["estop"], {"status": "ok"})
        self.assertEqual(results["drive"]["status"], "error")
        self.assertEqual(driver.calls, [("estop",)])
        self.assertTrue(safety.estop_latched)


if __name__ == "__main__":
    unittest.main(verbosity=2)
