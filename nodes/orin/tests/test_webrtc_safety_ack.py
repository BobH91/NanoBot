#!/usr/bin/env python3
"""Hardware-independent tests of Orin E-stop and scan acknowledgements."""

import ast
import asyncio
import json
import logging
import threading
from pathlib import Path
from types import SimpleNamespace

SOURCE = Path(__file__).resolve().parents[1] / "webrtc_server.py"
tree = ast.parse(SOURCE.read_text())

wanted = {
    "estop_trigger", "estop_reset", "estop_is_active",
    "handle_command", "_send", "scan_start_handler",
}
functions = [
    node for node in tree.body
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    and node.name in wanted
]
assert {node.name for node in functions} == wanted

class Response:
    def __init__(self, payload, status):
        self.payload, self.status = payload, status

env = {
    "__builtins__": __builtins__,
    "json": json,
    "threading": threading,
    "logging": logging,
    "log": logging.getLogger("test"),
    "web": SimpleNamespace(
        Request=object,
        json_response=lambda payload, status=200: Response(payload, status),
    ),
    "_estop_active": False,
    "_estop_lock": threading.Lock(),
    "_motion_lock": threading.RLock(),
    "_scan_runner": None,
    "_mission_coordinator": None,
}
exec(compile(
    ast.fix_missing_locations(ast.Module(
        body=[ast.ImportFrom(
            module="__future__", names=[ast.alias(name="annotations")],
            level=0
        )] + functions,
        type_ignores=[],
    )),
    str(SOURCE), "exec",
), env)

class Client:
    def __init__(self, estop=True, stop=True, estop_reset=True, drive=True):
        self.estop_result = estop
        self.stop_result = stop
        self.estop_reset_result = estop_reset
        self.drive_result = drive
        self.estop_calls = self.stop_calls = self.estop_reset_calls = 0
        self.drive_calls = 0

    def estop(self):
        self.estop_calls += 1
        return self.estop_result

    def stop(self):
        self.stop_calls += 1
        return self.stop_result

    def estop_reset(self):
        self.estop_reset_calls += 1
        return self.estop_reset_result

    def drive(self, throttle, steering):
        self.drive_calls += 1
        return self.drive_result

class Servos:
    def __init__(self):
        self.holds = 0
        self.calls = []
        self.error = None

    def _record(self, name, *args, **kwargs):
        if self.error is not None:
            raise self.error
        self.calls.append((name, args, kwargs))

    def hold(self):
        self.holds += 1

    def set_pan(self, value):
        self._record("pan", value)

    def set_tilt(self, value):
        self._record("tilt", value)

    def set(self, pan, tilt):
        self._record("servo", pan=pan, tilt=tilt)

    def nudge_pan(self, value):
        self._record("nudge_pan", value)

    def nudge_tilt(self, value):
        self._record("nudge_tilt", value)

class Runner:
    def __init__(self, running=False):
        self.estops = self.starts = 0
        self.running = running

    def is_running(self):
        return self.running

    def estop(self):
        self.estops += 1

    def start(self):
        self.starts += 1
        return True, "started"

class Channel:
    def __init__(self):
        self.messages = []

    def send(self, message):
        self.messages.append(json.loads(message))

def reset():
    with env["_estop_lock"]:
        env["_estop_active"] = False
    env["_scan_runner"] = None
    env["_mission_coordinator"] = None

def test_estop_failure_latches():
    reset()
    client, servos, runner = Client(estop=False), Servos(), Runner()
    env.update(get_client=lambda: client, get_servos=lambda: servos,
               _scan_runner=runner)
    assert env["estop_trigger"]() is False
    assert env["estop_is_active"]()
    assert client.estop_calls == servos.holds == runner.estops == 1
    print("PASS: failed Pi E-stop acknowledgement preserves local latch")

def test_reset_failure_preserves_latch():
    reset()
    env["_estop_active"] = True
    client = Client(estop_reset=False)
    env["get_client"] = lambda: client
    assert env["estop_reset"]() is False
    assert env["estop_is_active"]()
    assert client.estop_reset_calls == 1
    assert client.stop_calls == 0
    print("PASS: failed reset acknowledgement preserves local latch")

def test_reset_success_clears_latch():
    reset()
    env["_estop_active"] = True
    client = Client(estop_reset=True)
    env["get_client"] = lambda: client
    assert env["estop_reset"]() is True
    assert not env["estop_is_active"]()
    assert client.estop_reset_calls == 1
    assert client.stop_calls == 0
    print("PASS: acknowledged reset clears local latch")

def test_browser_event_reports_failed_ack():
    reset()
    client, servos, channel = Client(estop=False), Servos(), Channel()
    env.update(get_client=lambda: client, get_servos=lambda: servos)
    env["handle_command"]('{"cmd":"estop"}', channel)
    assert channel.messages == [{
        "event": "estop", "active": True, "pi_acknowledged": False
    }]
    print("PASS: browser event reports failed Pi acknowledgement")

def test_scan_refused_without_stop_ack():
    reset()
    client, runner = Client(stop=False), Runner()
    env["get_client"] = lambda: client
    request = SimpleNamespace(app={"scan_runner": runner})
    response = asyncio.run(env["scan_start_handler"](request))
    assert response.status == 503
    assert response.payload["ok"] is False
    assert runner.starts == 0
    print("PASS: scan refused when Pi does not acknowledge stop")

def test_scan_allowed_with_stop_ack():
    reset()
    client, runner = Client(stop=True), Runner()
    env["get_client"] = lambda: client
    request = SimpleNamespace(app={"scan_runner": runner})
    response = asyncio.run(env["scan_start_handler"](request))
    assert response.status == 200
    assert runner.starts == 1
    print("PASS: scan starts after acknowledged Pi stop")



def test_stop_attempted_when_mission_interruption_raises():
    reset()

    class RaisingCoordinator:
        mission = SimpleNamespace(state="approaching")

        def interrupt(self, reason):
            raise RuntimeError("simulated mission interruption failure")

    client, channel = Client(stop=True), Channel()
    env.update(
        get_client=lambda: client,
        _mission_coordinator=RaisingCoordinator(),
    )

    env["handle_command"]('{"cmd":"stop"}', channel)

    assert client.stop_calls == 1
    assert channel.messages[0]["event"] == "command_ack"
    assert channel.messages[0]["cmd"] == "stop"
    assert channel.messages[0]["ok"] is False
    assert "Mission interruption failed" in channel.messages[0]["message"]
    assert "Pi acknowledged stop" in channel.messages[0]["message"]
    print("PASS: Pi stop attempted despite mission interruption failure")


def test_drive_acknowledged_by_pi():
    reset()
    client, channel = Client(drive=True), Channel()
    env["get_client"] = lambda: client
    env["handle_command"]('{"cmd":"drive","throttle":0.2,"steering":0.0}', channel)
    assert client.drive_calls == 1
    assert channel.messages == [{
        "event": "command_ack", "cmd": "drive",
        "ok": True, "message": "Pi acknowledged drive",
    }]
    print("PASS: successful Pi drive acknowledgement reaches browser")


def test_drive_rejected_by_pi():
    reset()
    client, channel = Client(drive=False), Channel()
    env["get_client"] = lambda: client
    env["handle_command"]('{"cmd":"drive","throttle":0.2,"steering":0.0}', channel)
    assert client.drive_calls == 1
    assert channel.messages[0]["ok"] is False
    assert channel.messages[0]["cmd"] == "drive"
    print("PASS: failed Pi drive acknowledgement reaches browser")


def test_drive_blocked_by_estop_reports_failure():
    reset()
    env["_estop_active"] = True
    client, channel = Client(), Channel()
    env["get_client"] = lambda: client
    env["handle_command"]('{"cmd":"drive","throttle":0.2,"steering":0.0}', channel)
    assert client.drive_calls == 0
    assert channel.messages[0]["ok"] is False
    assert "E-STOP" in channel.messages[0]["message"]
    print("PASS: E-STOP drive lockout is reported to browser")


def test_drive_blocked_by_scan_reports_failure():
    reset()
    client, channel, runner = Client(), Channel(), Runner(running=True)
    env.update(get_client=lambda: client, _scan_runner=runner)
    env["handle_command"]('{"cmd":"drive","throttle":0.2,"steering":0.0}', channel)
    assert client.drive_calls == 0
    assert channel.messages[0]["ok"] is False
    assert "Scan" in channel.messages[0]["message"]
    print("PASS: scan drive lockout is reported to browser")


def test_stop_acknowledgement_reaches_browser():
    reset()
    client, channel = Client(stop=True), Channel()
    env["get_client"] = lambda: client
    env["handle_command"]('{"cmd":"stop"}', channel)
    assert client.stop_calls == 1
    assert channel.messages[0]["event"] == "command_ack"
    assert channel.messages[0]["cmd"] == "stop"
    assert channel.messages[0]["ok"] is True
    print("PASS: Pi stop acknowledgement reaches browser")




def make_active_mission_coordinator():
    coordinator = SimpleNamespace(
        mission=SimpleNamespace(state="approaching"),
        interrupts=[],
    )

    def interrupt(reason):
        coordinator.interrupts.append(reason)
        coordinator.mission.state = "fault"

    coordinator.interrupt = interrupt
    return coordinator


def test_manual_drive_blocked_when_mission_stop_not_acknowledged():
    reset()
    client, channel = Client(stop=False), Channel()
    coordinator = make_active_mission_coordinator()
    env.update(
        get_client=lambda: client,
        _mission_coordinator=coordinator,
    )

    env["handle_command"](
        '{"cmd":"drive","throttle":0.2,"steering":0.0}', channel
    )

    assert coordinator.interrupts == ["manual_motion_command"]
    assert client.stop_calls == 1
    assert client.drive_calls == 0
    assert channel.messages[0]["cmd"] == "drive"
    assert channel.messages[0]["ok"] is False
    assert "manual motion blocked" in channel.messages[0]["message"]
    print("PASS: manual drive blocked when mission stop is not acknowledged")


def test_manual_drive_blocked_when_mission_stop_raises():
    reset()

    class RaisingStopClient(Client):
        def stop(self):
            self.stop_calls += 1
            raise OSError("simulated stop transport failure")

    client, channel = RaisingStopClient(), Channel()
    coordinator = make_active_mission_coordinator()
    env.update(
        get_client=lambda: client,
        _mission_coordinator=coordinator,
    )

    env["handle_command"](
        '{"cmd":"drive","throttle":0.2,"steering":0.0}', channel
    )

    assert coordinator.interrupts == ["manual_motion_command"]
    assert client.stop_calls == 1
    assert client.drive_calls == 0
    assert channel.messages[0]["ok"] is False
    assert "simulated stop transport failure" in channel.messages[0]["message"]
    print("PASS: manual drive blocked when mission stop raises")


def test_manual_drive_allowed_after_mission_stop_acknowledged():
    reset()
    client, channel = Client(stop=True, drive=True), Channel()
    coordinator = make_active_mission_coordinator()
    env.update(
        get_client=lambda: client,
        _mission_coordinator=coordinator,
    )

    env["handle_command"](
        '{"cmd":"drive","throttle":0.2,"steering":0.0}', channel
    )

    assert coordinator.interrupts == ["manual_motion_command"]
    assert client.stop_calls == 1
    assert client.drive_calls == 1
    assert channel.messages[0]["ok"] is True
    print("PASS: manual drive follows acknowledged mission stop")


def test_manual_servo_blocked_when_mission_stop_not_acknowledged():
    reset()
    client, servos, channel = Client(stop=False), Servos(), Channel()
    coordinator = make_active_mission_coordinator()
    env.update(
        get_client=lambda: client,
        get_servos=lambda: servos,
        _mission_coordinator=coordinator,
    )

    env["handle_command"]('{"cmd":"pan","value":12}', channel)

    assert coordinator.interrupts == ["manual_motion_command"]
    assert client.stop_calls == 1
    assert servos.calls == []
    assert channel.messages[0]["cmd"] == "pan"
    assert channel.messages[0]["ok"] is False
    assert "manual motion blocked" in channel.messages[0]["message"]
    print("PASS: manual servo blocked when mission stop is not acknowledged")



def test_servo_commands_acknowledged():
    commands = [
        ('{"cmd":"pan","value":12}', "pan", (12.0,), {}),
        ('{"cmd":"tilt","value":-5}', "tilt", (-5.0,), {}),
        ('{"cmd":"servo","pan":10,"tilt":-5}',
         "servo", (), {"pan": 10.0, "tilt": -5.0}),
        ('{"cmd":"nudge_pan","value":2}', "nudge_pan", (2.0,), {}),
        ('{"cmd":"nudge_tilt","value":-2}', "nudge_tilt", (-2.0,), {}),
    ]

    for payload, name, args, kwargs in commands:
        reset()
        servos, channel = Servos(), Channel()
        env["get_servos"] = lambda servos=servos: servos
        env["handle_command"](payload, channel)

        assert servos.calls == [(name, args, kwargs)]
        assert channel.messages[0]["event"] == "command_ack"
        assert channel.messages[0]["cmd"] == name
        assert channel.messages[0]["ok"] is True

    print("PASS: all servo commands receive success acknowledgements")


def test_servo_commands_blocked_by_estop_and_scan():
    commands = [
        '{"cmd":"pan","value":12}',
        '{"cmd":"tilt","value":-5}',
        '{"cmd":"servo","pan":10,"tilt":-5}',
        '{"cmd":"nudge_pan","value":2}',
        '{"cmd":"nudge_tilt","value":-2}',
    ]

    for payload in commands:
        for lockout in ("estop", "scan"):
            reset()
            servos, channel = Servos(), Channel()
            env["get_servos"] = lambda servos=servos: servos

            if lockout == "estop":
                env["_estop_active"] = True
            else:
                env["_scan_runner"] = Runner(running=True)

            env["handle_command"](payload, channel)

            assert servos.calls == []
            assert channel.messages[0]["event"] == "command_ack"
            assert channel.messages[0]["cmd"] == json.loads(payload)["cmd"]
            assert channel.messages[0]["ok"] is False
            expected = "E-STOP" if lockout == "estop" else "SCAN"
            assert expected in channel.messages[0]["message"].upper()

    print("PASS: all servo commands report E-STOP and scan lockouts")


def test_servo_exception_reports_failure():
    reset()
    servos, channel = Servos(), Channel()
    servos.error = RuntimeError("simulated servo controller failure")
    env["get_servos"] = lambda: servos

    env["handle_command"]('{"cmd":"pan","value":12}', channel)

    assert channel.messages[0]["event"] == "command_ack"
    assert channel.messages[0]["cmd"] == "pan"
    assert channel.messages[0]["ok"] is False
    assert "simulated servo controller failure" in channel.messages[0]["message"]
    print("PASS: servo controller exception reaches browser as failure")


if __name__ == "__main__":
    test_estop_failure_latches()
    test_reset_failure_preserves_latch()
    test_reset_success_clears_latch()
    test_browser_event_reports_failed_ack()
    test_scan_refused_without_stop_ack()
    test_scan_allowed_with_stop_ack()
    test_drive_acknowledged_by_pi()
    test_drive_rejected_by_pi()
    test_drive_blocked_by_estop_reports_failure()
    test_drive_blocked_by_scan_reports_failure()
    test_stop_acknowledgement_reaches_browser()
    test_manual_drive_blocked_when_mission_stop_not_acknowledged()
    test_manual_drive_blocked_when_mission_stop_raises()
    test_manual_drive_allowed_after_mission_stop_acknowledged()
    test_manual_servo_blocked_when_mission_stop_not_acknowledged()
    test_servo_commands_acknowledged()
    test_servo_commands_blocked_by_estop_and_scan()
    test_servo_exception_reports_failure()
    test_stop_attempted_when_mission_interruption_raises()
    print("ALL PASS (19 tests)")
