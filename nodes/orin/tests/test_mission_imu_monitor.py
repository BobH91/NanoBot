import ast
import asyncio
import logging
import threading
from pathlib import Path
from types import SimpleNamespace

SOURCE = Path(__file__).resolve().parents[1] / "webrtc_server.py"
TREE = ast.parse(SOURCE.read_text())

WANTED = {"_mission_tick", "_mission_imu_loop"}
FUNCTIONS = [
    node for node in TREE.body
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    and node.name in WANTED
]
assert {node.name for node in FUNCTIONS} == WANTED

env = {
    "__builtins__": __builtins__,
    "asyncio": asyncio,
    "threading": threading,
    "logging": logging,
    "log": logging.getLogger("mission-test"),
    "web": SimpleNamespace(Application=object),
    "_motion_lock": threading.RLock(),
    "_mission_coordinator": None,
    "IMU_POLL_INTERVAL_S": 0.001,
    "IMU_PI_URL": "http://pi/imu",
}
exec(compile(ast.fix_missing_locations(ast.Module(
    body=[
        ast.ImportFrom(
            module="__future__",
            names=[ast.alias(name="annotations")],
            level=0,
        )
    ] + FUNCTIONS,
    type_ignores=[],
)), str(SOURCE), "exec"), env)


class Coordinator:
    def __init__(self):
        self.mission = SimpleNamespace(state="searching")
        self.interrupts = []

    def interrupt(self, reason):
        self.interrupts.append(reason)
        self.mission.state = "fault"


class Client:
    def __init__(self, stop_result=True, stop_error=None):
        self.stop_result = stop_result
        self.stop_error = stop_error
        self.stop_calls = 0

    def is_connected(self):
        return True

    def get_pi_estop_status(self):
        return False

    def stop(self):
        self.stop_calls += 1
        if self.stop_error:
            raise self.stop_error
        return self.stop_result


class Tracker:
    def __init__(self, results):
        self.results = iter(results)
        self.reports = []

    def update(self, report):
        self.reports.append(report)
        return next(self.results)


class Response:
    def __init__(self, payload=None, status=200):
        self.payload = payload
        self.status = status

    async def json(self, content_type=None):
        return self.payload


class RequestContext:
    def __init__(self, response):
        self.response = response

    async def __aenter__(self):
        return self.response

    async def __aexit__(self, *args):
        return False


class Session:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = 0

    def get(self, url):
        self.calls += 1
        item = next(self.responses)
        if isinstance(item, Exception):
            raise item
        return RequestContext(item)


def accepted(reason="baseline"):
    return SimpleNamespace(accepted=True, reason=reason)


def rejected(reason):
    return SimpleNamespace(accepted=False, reason=reason)


def test_search_tick_requires_stop_acknowledgement():
    for result, expected_fault in ((True, []), (False, [
        "search_stop_not_acknowledged"
    ])):
        coordinator = Coordinator()
        client = Client(stop_result=result)
        env.update(
            _mission_coordinator=coordinator,
            get_client=lambda client=client: client,
            estop_is_active=lambda: False,
        )
        env["_mission_tick"]({"scan_runner": object()})
        assert client.stop_calls == 1
        assert coordinator.interrupts == expected_fault


def test_search_tick_faults_if_stop_raises():
    coordinator = Coordinator()
    client = Client(stop_error=OSError("stop transport failed"))
    env.update(
        _mission_coordinator=coordinator,
        get_client=lambda: client,
        estop_is_active=lambda: False,
    )
    env["_mission_tick"]({"scan_runner": object()})
    assert client.stop_calls == 1
    assert coordinator.interrupts == ["search_stop_not_acknowledged"]


async def cancel_loop(task):
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        return
    raise AssertionError("IMU monitor did not propagate cancellation")


async def wait_for_calls(session, count):
    for _ in range(100):
        if session.calls >= count:
            await asyncio.sleep(0.01)
            return
        await asyncio.sleep(0.001)
    raise AssertionError(f"IMU poll count did not reach {count}")


def test_imu_loop_does_not_poll_outside_search():
    async def run():
        session = Session([])
        env["_mission_coordinator"] = None
        task = asyncio.create_task(
            env["_mission_imu_loop"]({"imu_session": session})
        )
        await asyncio.sleep(0.01)
        await cancel_loop(task)
        assert session.calls == 0

    asyncio.run(run())


def test_imu_loop_accepts_baseline_and_ignores_duplicate():
    async def run():
        coordinator = Coordinator()
        client = Client()
        tracker = Tracker([accepted(), rejected("duplicate_sample")])
        session = Session([
            Response({"sample": 1}),
            Response({"sample": 2}),
        ])
        env.update(
            _mission_coordinator=coordinator,
            get_client=lambda: client,
            YawTracker=lambda: tracker,
        )
        task = asyncio.create_task(
            env["_mission_imu_loop"]({"imu_session": session})
        )
        for _ in range(100):
            if len(tracker.reports) == 2:
                break
            await asyncio.sleep(0.001)
        assert len(tracker.reports) == 2
        await cancel_loop(task)

        assert client.stop_calls == 0
        assert coordinator.interrupts == []

    asyncio.run(run())


def test_imu_validation_failure_stops_and_faults():
    async def run():
        coordinator = Coordinator()
        client = Client()
        tracker = Tracker([rejected("imu_unhealthy")])
        session = Session([Response({"healthy": False})])
        env.update(
            _mission_coordinator=coordinator,
            get_client=lambda: client,
            YawTracker=lambda: tracker,
        )
        task = asyncio.create_task(
            env["_mission_imu_loop"]({"imu_session": session})
        )
        for _ in range(100):
            if coordinator.interrupts:
                break
            await asyncio.sleep(0.001)
        await cancel_loop(task)

        assert client.stop_calls == 1
        assert coordinator.interrupts == ["imu_imu_unhealthy"]

    asyncio.run(run())


def test_imu_validation_failure_reports_unacknowledged_stop():
    async def run():
        coordinator = Coordinator()
        client = Client(stop_result=False)
        tracker = Tracker([rejected("stale_sample")])
        session = Session([Response({"healthy": True})])
        env.update(
            _mission_coordinator=coordinator,
            get_client=lambda: client,
            YawTracker=lambda: tracker,
        )
        task = asyncio.create_task(
            env["_mission_imu_loop"]({"imu_session": session})
        )
        for _ in range(100):
            if coordinator.interrupts:
                break
            await asyncio.sleep(0.001)
        await cancel_loop(task)

        assert client.stop_calls == 1
        assert coordinator.interrupts == [
            "imu_stale_sample_stop_not_acknowledged"
        ]

    asyncio.run(run())


def test_imu_http_failure_stops_and_faults():
    async def run():
        coordinator = Coordinator()
        client = Client()
        session = Session([OSError("IMU unavailable")])
        env.update(
            _mission_coordinator=coordinator,
            get_client=lambda: client,
        )
        task = asyncio.create_task(
            env["_mission_imu_loop"]({"imu_session": session})
        )
        for _ in range(100):
            if coordinator.interrupts:
                break
            await asyncio.sleep(0.001)
        await cancel_loop(task)

        assert client.stop_calls == 1
        assert coordinator.interrupts == ["imu_poll_failed"]

    asyncio.run(run())


def test_imu_http_failure_reports_unacknowledged_stop():
    async def run():
        coordinator = Coordinator()
        client = Client(stop_result=False)
        session = Session([OSError("IMU unavailable")])
        env.update(
            _mission_coordinator=coordinator,
            get_client=lambda: client,
        )
        task = asyncio.create_task(
            env["_mission_imu_loop"]({"imu_session": session})
        )
        for _ in range(100):
            if coordinator.interrupts:
                break
            await asyncio.sleep(0.001)
        await cancel_loop(task)

        assert client.stop_calls == 1
        assert coordinator.interrupts == [
            "imu_poll_failed_stop_not_acknowledged"
        ]

    asyncio.run(run())
