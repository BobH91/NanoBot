import ast
import asyncio
import logging
import threading
import time
import math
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
    "time": time,
    "math": math,
    "logging": logging,
    "log": logging.getLogger("mission-test"),
    "web": SimpleNamespace(Application=object),
    "_motion_lock": threading.RLock(),
    "_mission_coordinator": None,
    "estop_is_active": lambda: False,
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
    def __init__(self, stop_result=True, stop_error=None,
                 stop_results=None):
        self.stop_result = stop_result
        self.stop_error = stop_error
        self.stop_results = iter(stop_results) if stop_results is not None else None
        self.stop_calls = 0

    def is_connected(self):
        return True

    def get_pi_estop_status(self):
        return False

    def stop(self):
        self.stop_calls += 1
        if self.stop_error:
            raise self.stop_error
        if self.stop_results is not None:
            return next(self.stop_results)
        return self.stop_result


class Tracker:
    def __init__(self, results):
        self.results = iter(results)
        self.reports = []

    def update(self, report):
        self.reports.append(report)
        return next(self.results)


class FakeMissionYawSearch:
    def __init__(self):
        factory = env.get("YawTracker", lambda: Tracker([]))
        self.tracker = factory()

    def start(self, coordinator):
        assert coordinator.mission.state == "searching"

    def update(self, coordinator, report, visible_tag_ids=(), now=None):
        result = self.tracker.update(report)
        if not result.accepted and result.reason != "duplicate_sample":
            coordinator.interrupt("imu_" + result.reason)
        return SimpleNamespace(
            state=coordinator.mission.state,
            reason=result.reason,
        )


env["MissionYawSearch"] = FakeMissionYawSearch


class IdleScanRunner:
    def is_running(self):
        return False


def mission_app(session):
    return {
        "imu_session": session,
        "scan_runner": IdleScanRunner(),
        "apriltag_worker": SimpleNamespace(latest_result=lambda: None),
    }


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


def test_search_tick_does_not_issue_stationary_search_stop():
    coordinator = Coordinator()
    client = Client()
    env.update(
        _mission_coordinator=coordinator,
        get_client=lambda: client,
        estop_is_active=lambda: False,
    )
    env["_mission_tick"]({"scan_runner": object()})
    assert client.stop_calls == 0
    assert coordinator.interrupts == []


def test_search_tick_faults_if_stop_raises():
    coordinator = Coordinator()
    client = Client(stop_error=OSError("stop transport failed"))
    env.update(
        _mission_coordinator=coordinator,
        get_client=lambda: client,
        estop_is_active=lambda: False,
    )
    env["_mission_tick"]({"scan_runner": object()})
    assert client.stop_calls == 0
    assert coordinator.interrupts == []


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
            env["_mission_imu_loop"](mission_app(session))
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
            env["_mission_imu_loop"](mission_app(session))
        )
        for _ in range(100):
            if len(tracker.reports) == 2:
                break
            await asyncio.sleep(0.001)
        assert len(tracker.reports) == 2
        await cancel_loop(task)

        assert client.stop_calls == 1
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
            env["_mission_imu_loop"](mission_app(session))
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
        client = Client(stop_results=[True])
        tracker = Tracker([rejected("stale_sample")])
        session = Session([Response({"healthy": True})])
        env.update(
            _mission_coordinator=coordinator,
            get_client=lambda: client,
            YawTracker=lambda: tracker,
        )
        task = asyncio.create_task(
            env["_mission_imu_loop"](mission_app(session))
        )
        for _ in range(100):
            if coordinator.interrupts:
                break
            await asyncio.sleep(0.001)
        await cancel_loop(task)

        assert client.stop_calls == 1
        assert coordinator.interrupts == ["imu_stale_sample"]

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
            env["_mission_imu_loop"](mission_app(session))
        )
        for _ in range(100):
            if coordinator.interrupts:
                break
            await asyncio.sleep(0.001)
        await cancel_loop(task)

        assert client.stop_calls == 2
        assert coordinator.interrupts == ["imu_poll_failed"]

    asyncio.run(run())


def test_imu_http_failure_reports_unacknowledged_stop():
    async def run():
        coordinator = Coordinator()
        client = Client(stop_results=[True, False])
        session = Session([OSError("IMU unavailable")])
        env.update(
            _mission_coordinator=coordinator,
            get_client=lambda: client,
        )
        task = asyncio.create_task(
            env["_mission_imu_loop"](mission_app(session))
        )
        for _ in range(100):
            if coordinator.interrupts:
                break
            await asyncio.sleep(0.001)
        await cancel_loop(task)

        assert client.stop_calls == 2
        assert coordinator.interrupts == [
            "imu_poll_failed_stop_not_acknowledged"
        ]

    asyncio.run(run())


# Integration coverage: exercise the production IMU loop with the real
# MissionCoordinator and MissionYawSearch, while keeping hardware mocked.
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from autonomous_nav import (
    MAX_FRAME_AGE_S,
    MAX_FUTURE_SKEW_S,
    MissionCoordinator,
    MissionYawSearch,
)

env.update(
    MAX_FRAME_AGE_S=MAX_FRAME_AGE_S,
    MAX_FUTURE_SKEW_S=MAX_FUTURE_SKEW_S,
)


class ContinuousSession:
    """Return valid, uniquely timestamped IMU reports without exhausting."""

    def __init__(self):
        self.calls = 0

    def get(self, url):
        self.calls += 1
        timestamp = (
            datetime.now(timezone.utc)
            + timedelta(microseconds=self.calls)
        ).isoformat()
        return RequestContext(Response({
            "healthy": True,
            "yaw": 30.0,
            "age_ms": 10.0,
            "timestamp_utc": timestamp,
        }))


class LatestTagFrame:
    def __init__(self, frame_time):
        self.frame_time = frame_time
        self.calls = 0

    def latest_result(self):
        self.calls += 1
        frame_time = (
            self.frame_time()
            if callable(self.frame_time)
            else self.frame_time
        )
        return SimpleNamespace(
            frame_time=frame_time,
            error=None,
            detected=False,
            tag_id=None,
            hamming=None,
            tags=(SimpleNamespace(tag_id=8, hamming=0),),
        )


def real_search_coordinator():
    coordinator = MissionCoordinator(target_count=2)
    coordinator.start()
    coordinator.mission.target_reached(0)
    coordinator.scan_complete({"state": "done", "tags": []})
    assert coordinator.mission.state == "searching"
    return coordinator


async def run_real_search_frame_test(frame_time, expected_state):
    coordinator = real_search_coordinator()
    client = Client()
    session = ContinuousSession()
    worker = LatestTagFrame(frame_time)
    app = mission_app(session)
    app["apriltag_worker"] = worker

    env.update(
        _mission_coordinator=coordinator,
        get_client=lambda: client,
        estop_is_active=lambda: False,
        MissionYawSearch=MissionYawSearch,
    )

    task = asyncio.create_task(env["_mission_imu_loop"](app))

    try:
        for _ in range(200):
            if expected_state == "approaching":
                if coordinator.mission.state != "searching":
                    break
            elif worker.calls:
                # latest_result() and search.update() execute in the same
                # synchronous loop section.
                await asyncio.sleep(0)
                break
            await asyncio.sleep(0.001)

        assert worker.calls > 0
        assert coordinator.mission.state == expected_state
        assert coordinator.mission.target_id == (
            8 if expected_state == "approaching" else None
        )
        assert client.stop_calls == 1
    finally:
        await cancel_loop(task)


def test_real_search_accepts_fresh_tag_frame_after_search_starts():
    async def run():
        await run_real_search_frame_test(
            lambda: time.monotonic(), "approaching"
        )

    asyncio.run(run())


def test_real_search_ignores_stale_tag_frame():
    async def run():
        await run_real_search_frame_test(
            lambda: time.monotonic() - 1.0, "searching"
        )

    asyncio.run(run())


def test_real_search_ignores_frame_captured_before_search_starts():
    async def run():
        captured_before_search = time.monotonic()
        await run_real_search_frame_test(
            captured_before_search, "searching"
        )

    asyncio.run(run())
