"""Thread-safe Pi-side motor command authorization and E-stop latch."""

import threading


RESET_ALLOWED_IP = "192.168.4.90"


class MotorSafety:
    """Serialize motion commands and enforce a persistent E-stop latch."""

    def __init__(self):
        self._lock = threading.Lock()
        self._estop_latched = True

    @property
    def estop_latched(self):
        with self._lock:
            return self._estop_latched

    def dispatch(self, cmd, obj, driver, peer_ip=None):
        """
        Handle safety-sensitive commands.

        Returns a response dictionary for handled commands, or None when
        the command is not handled here.
        """
        cmd = cmd.lower()

        if cmd == "estop_reset" and peer_ip != RESET_ALLOWED_IP:
            return {
                "status": "error",
                "msg": "E-stop reset rejected; unauthorized client",
            }

        if cmd not in ("drive", "stop", "estop", "estop_reset", "quit"):
            return None

        with self._lock:
            if cmd == "estop":
                # Latch first so a hardware exception cannot permit motion.
                self._estop_latched = True
                driver.estop()
                return {"status": "ok"}

            if cmd == "estop_reset":
                # Keep outputs at zero before permitting future drive.
                driver.estop()
                self._estop_latched = False
                return {"status": "ok"}

            if cmd == "drive":
                if self._estop_latched:
                    return {
                        "status": "error",
                        "msg": "E-stop active; drive rejected",
                    }

                throttle = float(obj.get("throttle", 0.0))
                steering = float(obj.get("steering", 0.0))
                driver.set(throttle=throttle, steering=steering)
                return {"status": "ok"}

            # Stop and quit remain permitted while E-stop is latched.
            driver.stop()
            return {"status": "ok"}
