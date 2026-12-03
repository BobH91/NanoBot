import math
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from autonomous_nav import (
    MAX_STEERING,
    MAX_THROTTLE,
    STOP_DISTANCE_M,
    FrameDispatchGate,
    Tag0ApproachController,
    MissionCoordinator,
    MissionYawSearch,
    YawTracker,
)


def result(frame_time, *, tag_id=0, detected=True, x=0.0, z=1.0,
           hamming=0, error=None):
    return SimpleNamespace(
        frame_time=frame_time,
        detected=detected,
        tag_id=tag_id,
        x_m=x,
        z_m=z,
        hamming=hamming,
        error=error,
    )


def feed_three(controller, *, x=0.0, z=1.0, start=10.0):
    intent = None
    for frame_time in (start, start + 0.1, start + 0.2):
        intent = controller.step(
            result(frame_time, x=x, z=z), now=frame_time + 0.01
        )
    return intent


def test_requires_three_distinct_fresh_frames():
    controller = Tag0ApproachController()
    first = result(10.0)

    one = controller.step(first, now=10.01)
    duplicate = controller.step(first, now=10.02)
    two = controller.step(result(10.1), now=10.11)
    three = controller.step(result(10.2), now=10.21)

    assert one.state == "acquiring" and one.stopped
    assert duplicate.state == "acquiring" and duplicate.stopped
    assert two.state == "acquiring" and two.stopped
    assert three.state == "approaching"
    assert three.throttle == MAX_THROTTLE
    print("PASS: requires three distinct fresh frames")


def test_tag_right_produces_right_steering():
    controller = Tag0ApproachController()
    intent = feed_three(controller, x=0.25, z=1.0)

    assert intent.state == "approaching"
    assert intent.steering > 0.0
    assert intent.steering <= MAX_STEERING
    assert intent.throttle == MAX_THROTTLE
    print("PASS: right-side target produces bounded right steering")


def test_large_alignment_error_suppresses_forward_throttle():
    controller = Tag0ApproachController()
    intent = feed_three(controller, x=0.8, z=1.0)

    assert intent.state == "approaching"
    assert intent.throttle == 0.0
    assert 0.0 < intent.steering <= MAX_STEERING
    print("PASS: large alignment error suppresses forward throttle")


def test_stops_at_twelve_inches():
    controller = Tag0ApproachController()
    intent = feed_three(controller, z=STOP_DISTANCE_M)

    assert intent.state == "reached"
    assert intent.stopped
    assert intent.reason == "target_distance_reached"

    # Reached state remains stopped even if a later frame reports a distant tag.
    later = controller.step(result(10.5, z=2.0), now=10.51)
    assert later.state == "reached" and later.stopped
    print("PASS: stops and latches reached state at 12 inches")


def test_stale_frame_stops_and_resets_confirmation():
    controller = Tag0ApproachController()
    controller.step(result(10.0), now=10.01)
    stale = controller.step(result(10.1), now=10.8)

    assert stale.stopped
    assert stale.reason == "stale_or_future_frame"

    next_frame = controller.step(result(10.9), now=10.91)
    assert next_frame.state == "acquiring"
    assert next_frame.stopped
    print("PASS: stale frame stops and clears acquisition count")


def test_lost_tag_stops():
    controller = Tag0ApproachController()
    feed_three(controller)

    lost = controller.step(
        result(10.3, detected=False, tag_id=None, x=None, z=None),
        now=10.31,
    )
    assert lost.stopped
    assert lost.reason == "tag_0_not_detected"
    print("PASS: target loss produces stop intent")


def test_wrong_tag_and_bad_pose_stop():
    controller = Tag0ApproachController()
    wrong = controller.step(result(10.0, tag_id=3), now=10.01)
    assert wrong.stopped

    bad_pose = controller.step(result(10.1, z=float("nan")), now=10.11)
    assert bad_pose.stopped
    assert bad_pose.reason == "invalid_tag_pose"

    behind = controller.step(result(10.2, z=-0.5), now=10.21)
    assert behind.stopped
    assert behind.reason == "tag_not_in_front_of_camera"
    print("PASS: wrong target and invalid poses stop")


def test_safety_interlocks_produce_stop_intents():
    cases = (
        {"estop_active": True, "reason": "estop_active"},
        {"scan_running": True, "reason": "camera_scan_active"},
        {"pi_connected": False, "reason": "pi_disconnected"},
    )
    for kwargs in cases:
        expected = kwargs.pop("reason")
        controller = Tag0ApproachController()
        intent = controller.step(result(10.0), now=10.01, **kwargs)
        assert intent.stopped
        assert intent.reason == expected
    print("PASS: E-stop, scan, and Pi-disconnect interlocks")


def test_out_of_order_and_future_frames_stop():
    controller = Tag0ApproachController()
    controller.step(result(10.0), now=10.01)

    old = controller.step(result(9.9), now=10.02)
    future = controller.step(result(11.0), now=10.02)

    assert old.stopped and old.reason == "out_of_order_frame"
    assert future.stopped and future.reason == "stale_or_future_frame"
    print("PASS: out-of-order and future timestamps stop")


def test_reset_clears_reached_latch():
    controller = Tag0ApproachController()
    feed_three(controller, z=STOP_DISTANCE_M)
    assert controller.step(result(10.3), now=10.31).state == "reached"

    controller.reset()
    intent = controller.step(result(20.0), now=20.01)
    assert intent.state == "acquiring"
    assert intent.stopped
    print("PASS: explicit reset clears reached latch")


def test_safety_interruption_requires_fresh_acquisition():
    safety_cases = (
        {"estop_active": True},
        {"scan_running": True},
        {"pi_connected": False},
    )

    for safety in safety_cases:
        controller = Tag0ApproachController()

        first = controller.step(result(10.0), now=10.01)
        second = controller.step(result(10.1), now=10.11)
        assert first.state == "acquiring"
        assert second.state == "acquiring"

        interrupted = controller.step(
            result(10.15), now=10.16, **safety
        )
        assert interrupted.stopped

        resumed = controller.step(result(10.2), now=10.21)
        assert resumed.state == "acquiring"
        assert resumed.stopped

    print("PASS: safety interruptions require fresh target acquisition")


def test_duplicate_frame_stops_motion_until_new_frame():
    controller = Tag0ApproachController()

    feed_three(controller, start=10.0)
    assert controller._last_intent.state == "approaching"

    duplicate = controller.step(
        result(10.2), now=10.25
    )
    assert duplicate.stopped
    assert duplicate.reason == "duplicate_frame"

    # A distinct fresh frame can renew motion authorization.
    renewed = controller.step(
        result(10.3), now=10.31
    )
    assert renewed.state == "approaching"
    assert renewed.throttle == MAX_THROTTLE

    print("PASS: duplicate frames stop motion; new frames renew authorization")


def test_frame_gate_dispatches_only_distinct_fresh_frames():
    gate = FrameDispatchGate()
    assert gate.observe(10.0, now=10.01) == "dispatch"
    assert gate.observe(10.0, now=10.02) == "none"
    assert gate.observe(10.1, now=10.11) == "dispatch"
    assert gate.observe(10.1, now=10.12) == "none"


def test_frame_gate_stops_once_after_freshness_timeout():
    gate = FrameDispatchGate()
    assert gate.observe(10.0, now=10.01) == "dispatch"
    assert gate.observe(None, now=10.49) == "none"
    assert gate.observe(10.0, now=10.501) == "stop"
    assert gate.observe(None, now=10.60) == "none"


def test_frame_gate_new_frame_resets_timeout():
    gate = FrameDispatchGate()
    assert gate.observe(10.0, now=10.01) == "dispatch"
    assert gate.observe(None, now=10.51) == "stop"
    assert gate.observe(10.6, now=10.61) == "dispatch"
    assert gate.observe(10.6, now=10.62) == "none"


def test_frame_gate_rejects_bad_frames_with_one_stop():
    gate = FrameDispatchGate()
    assert gate.observe(10.0, now=10.01) == "dispatch"
    assert gate.observe(10.1, now=10.7) == "stop"
    assert gate.observe(10.1, now=10.71) == "none"
    assert gate.observe(10.2, now=10.0) == "none"
    assert gate.observe(9.9, now=10.0) == "none"
    assert gate.observe(10.8, now=10.81) == "dispatch"


def test_frame_timeout_interruption_requires_three_new_detections():
    controller = Tag0ApproachController()
    feed_three(controller, start=10.0)
    assert controller._last_intent.state == "approaching"

    stopped = controller.interrupt("frame_timeout")
    assert stopped.stopped
    assert stopped.reason == "frame_timeout"

    first = controller.step(result(20.0), now=20.01)
    second = controller.step(result(20.1), now=20.11)
    assert first.state == "acquiring" and first.stopped
    assert second.state == "acquiring" and second.stopped

    third = controller.step(result(20.2), now=20.21)
    assert third.state == "approaching"
    assert third.throttle == MAX_THROTTLE


def test_interrupt_preserves_reached_latch():
    controller = Tag0ApproachController()
    feed_three(controller, z=STOP_DISTANCE_M)
    assert controller._last_intent.state == "reached"

    stopped = controller.interrupt("frame_timeout")
    assert stopped.state == "reached"
    assert stopped.stopped

    later = controller.step(result(20.0), now=20.01)
    assert later.state == "reached"
    assert later.stopped


def test_mission_starts_by_approaching_tag_zero():
    from autonomous_nav import MissionController

    mission = MissionController(target_count=6)
    intent = mission.start()

    assert intent.state == "approaching"
    assert intent.action == "approach"
    assert intent.target_id == 0
    assert intent.visited_ids == ()


def test_mission_scans_after_reaching_tag_zero():
    from autonomous_nav import MissionController

    mission = MissionController()
    mission.target_reached(0)

    assert mission.state == "scanning"
    assert mission.action == "scan"
    assert mission.visited_ids == (0,)


def test_scan_selects_new_unvisited_tag_without_requiring_all_tags_visible():
    from autonomous_nav import MissionController

    mission = MissionController(target_count=6)
    mission.target_reached(0)

    intent = mission.scan_complete([0, 3])

    assert intent.state == "approaching"
    assert intent.target_id == 3
    assert intent.visited_ids == (0,)


def test_mission_completes_after_requested_unique_tags_are_reached():
    from autonomous_nav import MissionController

    mission = MissionController(target_count=2)
    mission.target_reached(0)
    mission.scan_complete([0, 4])
    intent = mission.target_reached(4)

    assert intent.state == "complete"
    assert intent.action == "stop"
    assert intent.target_id is None
    assert intent.visited_ids == (0, 4)


def test_empty_scan_requests_right_turn_search_and_finds_new_tag():
    from autonomous_nav import MissionController

    mission = MissionController()
    mission.target_reached(0)

    searching = mission.scan_complete([])
    assert searching.state == "searching"
    assert searching.action == "turn_right"

    found = mission.search_progress(35.0, visible_tag_ids=[0, 2])
    assert found.state == "approaching"
    assert found.target_id == 2
    assert found.action == "approach"


def test_search_faults_after_full_rotation_without_new_tag():
    from autonomous_nav import MissionController

    mission = MissionController()
    mission.target_reached(0)
    mission.scan_complete([])

    intent = mission.search_progress(360.0)

    assert intent.state == "fault"
    assert intent.action == "stop"
    assert intent.target_id is None


def test_search_rejects_invalid_or_reversing_rotation_progress():
    from autonomous_nav import MissionController

    mission = MissionController()
    mission.target_reached(0)
    mission.scan_complete([])
    mission.search_progress(40.0)

    intent = mission.search_progress(35.0)
    assert intent.state == "fault"
    assert intent.action == "stop"


def test_mission_interrupt_stops_safely():
    from autonomous_nav import MissionController

    mission = MissionController()
    intent = mission.interrupt("estop_active")

    assert intent.state == "fault"
    assert intent.action == "stop"
    assert intent.reason == "estop_active"


def test_mission_ignores_duplicate_and_invalid_tag_ids():
    from autonomous_nav import MissionController

    mission = MissionController(target_count=2)
    mission.target_reached(0)
    intent = mission.scan_complete([0, 0, -1, True, "2", 4, 4])

    assert intent.state == "approaching"
    assert intent.target_id == 4
    assert intent.visited_ids == (0,)


def test_mission_faults_on_invalid_scan_results():
    from autonomous_nav import MissionController

    mission = MissionController()
    mission.target_reached(0)
    intent = mission.scan_complete(None)

    assert intent.state == "fault"
    assert intent.action == "stop"
    assert intent.reason == "invalid_scan_results"


def test_mission_faults_on_invalid_search_detections():
    from autonomous_nav import MissionController

    mission = MissionController()
    mission.target_reached(0)
    mission.scan_complete([])
    intent = mission.search_progress(20.0, visible_tag_ids=None)

    assert intent.state == "fault"
    assert intent.action == "stop"
    assert intent.reason == "invalid_search_detections"


def test_mission_rejects_unexpected_target_arrival():
    from autonomous_nav import MissionController

    mission = MissionController()
    intent = mission.target_reached(3)

    assert intent.state == "fault"
    assert intent.action == "stop"
    assert intent.reason == "unexpected_target_reached"


if __name__ == "__main__":
    tests = [
        value for name, value in globals().copy().items()
        if name.startswith("test_") and callable(value)
    ]
    for test in tests:
        test()
    print(f"PASS: {len(tests)} autonomous navigation tests")


def test_approach_controller_targets_nonzero_tag():
    tag = SimpleNamespace(tag_id=4, hamming=0, x_m=0.0, z_m=1.0)
    controller = Tag0ApproachController(target_id=4)
    intent = None

    for frame_time in (30.0, 30.1, 30.2):
        frame = SimpleNamespace(
            frame_time=frame_time, detected=False, tag_id=None,
            tags=(tag,), error=None,
        )
        intent = controller.step(frame, now=frame_time + 0.01)

    assert intent.state == "approaching"
    assert intent.target_id == 4
    assert intent.reason == "approach_tag_4"
    assert intent.throttle == MAX_THROTTLE


def test_approach_controller_ignores_other_tags():
    tag = SimpleNamespace(tag_id=3, hamming=0, x_m=0.0, z_m=1.0)
    controller = Tag0ApproachController(target_id=4)
    frame = SimpleNamespace(
        frame_time=40.0, detected=False, tag_id=None,
        tags=(tag,), error=None,
    )

    intent = controller.step(frame, now=40.01)
    assert intent.stopped
    assert intent.reason == "target_4_not_detected"


def test_nonzero_target_stops_at_twelve_inches():
    tag = SimpleNamespace(
        tag_id=2, hamming=0, x_m=0.0, z_m=STOP_DISTANCE_M
    )
    controller = Tag0ApproachController(target_id=2)
    intent = None

    for frame_time in (50.0, 50.1, 50.2):
        frame = SimpleNamespace(
            frame_time=frame_time, detected=False, tag_id=None,
            tags=(tag,), error=None,
        )
        intent = controller.step(frame, now=frame_time + 0.01)

    assert intent.state == "reached"
    assert intent.stopped
    assert intent.target_id == 2


def test_approach_controller_targets_nonzero_tag():
    tag = SimpleNamespace(tag_id=4, hamming=0, x_m=0.0, z_m=1.0)
    controller = Tag0ApproachController(target_id=4)
    intent = None

    for frame_time in (30.0, 30.1, 30.2):
        frame = SimpleNamespace(
            frame_time=frame_time, detected=False, tag_id=None,
            tags=(tag,), error=None,
        )
        intent = controller.step(frame, now=frame_time + 0.01)

    assert intent.state == "approaching"
    assert intent.target_id == 4
    assert intent.reason == "approach_tag_4"
    assert intent.throttle == MAX_THROTTLE


def test_approach_controller_ignores_other_tags():
    tag = SimpleNamespace(tag_id=3, hamming=0, x_m=0.0, z_m=1.0)
    controller = Tag0ApproachController(target_id=4)
    frame = SimpleNamespace(
        frame_time=40.0, detected=False, tag_id=None,
        tags=(tag,), error=None,
    )

    intent = controller.step(frame, now=40.01)
    assert intent.stopped
    assert intent.reason == "target_4_not_detected"


def test_nonzero_target_stops_at_twelve_inches():
    tag = SimpleNamespace(
        tag_id=2, hamming=0, x_m=0.0, z_m=STOP_DISTANCE_M
    )
    controller = Tag0ApproachController(target_id=2)
    intent = None

    for frame_time in (50.0, 50.1, 50.2):
        frame = SimpleNamespace(
            frame_time=frame_time, detected=False, tag_id=None,
            tags=(tag,), error=None,
        )
        intent = controller.step(frame, now=frame_time + 0.01)

    assert intent.state == "reached"
    assert intent.stopped
    assert intent.target_id == 2


def test_mission_coordinator_scan_selects_next_unique_tag():
    coordinator = MissionCoordinator(target_count=3)
    started = coordinator.start()
    assert started.mission.action == "approach"
    assert started.mission.target_id == 0

    reached = coordinator.mission.target_reached(0)
    assert reached.action == "scan"

    next_intent = coordinator.scan_complete({
        "state": "done",
        "tags": [
            {"tag_id": 0, "n": 4},
            {"tag_id": 5, "n": 2},
            {"tag_id": 3, "n": 1},
        ],
    })
    assert next_intent.action == "approach"
    assert next_intent.target_id == 3
    assert coordinator.approach.target_id == 3


def test_mission_coordinator_completes_after_requested_unique_tags():
    coordinator = MissionCoordinator(target_count=2)
    coordinator.start()
    coordinator.mission.target_reached(0)

    next_intent = coordinator.scan_complete({
        "state": "done",
        "tags": [{"tag_id": 7, "n": 3}],
    })
    assert next_intent.target_id == 7

    complete = coordinator.mission.target_reached(7)
    assert complete.state == "complete"
    assert complete.action == "stop"
    assert complete.visited_ids == (0, 7)


def test_mission_coordinator_faults_if_scan_did_not_finish():
    coordinator = MissionCoordinator()
    coordinator.start()
    coordinator.mission.target_reached(0)

    intent = coordinator.scan_complete({
        "state": "error",
        "tags": [],
    })
    assert intent.state == "fault"
    assert intent.action == "stop"


def test_mission_coordinator_search_requests_right_turn_without_moving():
    coordinator = MissionCoordinator(target_count=2)
    coordinator.start()
    coordinator.mission.target_reached(0)
    coordinator.scan_complete({"state": "done", "tags": []})

    intent = coordinator.search_progress(30.0, visible_tag_ids=[9])
    assert intent.action == "approach"
    assert intent.target_id == 9
    assert coordinator.approach.target_id == 9


def _imu_report(yaw, timestamp, age_ms=10.0, healthy=True):
    return {
        "healthy": healthy,
        "yaw": yaw,
        "age_ms": age_ms,
        "timestamp_utc": timestamp,
    }


def test_yaw_tracker_establishes_baseline_without_rotation():
    tracker = YawTracker()
    update = tracker.update(
        _imu_report(10.0, "2026-12-02T12:00:00.000+00:00"),
        now=1.0,
    )
    assert update.accepted and update.reason == "baseline"
    assert update.delta_deg == 0.0
    assert tracker.total_signed_deg == 0.0


def test_yaw_tracker_handles_wraparound_in_both_directions():
    tracker = YawTracker()
    tracker.update(_imu_report(359.0, "2026-12-02T12:00:00.000+00:00"),
                   now=1.0)
    forward = tracker.update(
        _imu_report(1.0, "2026-12-02T12:00:00.100+00:00"), now=1.1
    )
    assert forward.accepted and forward.delta_deg == 2.0

    tracker.reset()
    tracker.update(_imu_report(1.0, "2026-12-02T12:00:00.000+00:00"),
                   now=1.0)
    reverse = tracker.update(
        _imu_report(359.0, "2026-12-02T12:00:00.100+00:00"), now=1.1
    )
    assert reverse.accepted and reverse.delta_deg == -2.0


def test_yaw_tracker_rejects_unhealthy_and_stale_samples():
    tracker = YawTracker()
    unhealthy = tracker.update(
        _imu_report(10, "2026-12-02T12:00:00.000+00:00", healthy=False),
        now=1.0,
    )
    stale = tracker.update(
        _imu_report(10, "2026-12-02T12:00:00.000+00:00", age_ms=251),
        now=1.0,
    )
    assert not unhealthy.accepted and unhealthy.reason == "imu_unhealthy"
    assert not stale.accepted and stale.reason == "stale_sample"
    assert tracker.last_yaw_deg is None


def test_yaw_tracker_rejects_duplicate_and_out_of_order_samples():
    tracker = YawTracker()
    first = "2026-12-02T12:00:00.000+00:00"
    tracker.update(_imu_report(10, first), now=1.0)

    duplicate = tracker.update(_imu_report(11, first), now=1.1)
    older = tracker.update(
        _imu_report(11, "2026-12-01T12:00:00.000+00:00"), now=1.2
    )
    assert duplicate.reason == "duplicate_sample"
    assert older.reason == "out_of_order_sample"
    assert tracker.last_yaw_deg == 10.0


def test_yaw_tracker_rejects_large_gaps_and_jumps():
    tracker = YawTracker(max_delta_deg=45.0, max_sample_gap_s=0.5)
    tracker.update(_imu_report(10, "2026-12-02T12:00:00.000+00:00"),
                   now=1.0)

    gap = tracker.update(
        _imu_report(11, "2026-12-02T12:00:00.100+00:00"), now=1.6
    )
    assert gap.reason == "sample_gap_too_large"

    jump = tracker.update(
        _imu_report(80, "2026-12-02T12:00:00.100+00:00"), now=1.1
    )
    assert jump.reason == "yaw_jump_too_large"
    assert tracker.last_yaw_deg == 10.0


def test_yaw_tracker_rejects_ambiguous_half_turn():
    tracker = YawTracker()
    tracker.update(_imu_report(0, "2026-12-02T12:00:00.000+00:00"),
                   now=1.0)
    update = tracker.update(
        _imu_report(180, "2026-12-02T12:00:00.100+00:00"), now=1.1
    )
    assert not update.accepted
    assert update.reason == "ambiguous_half_turn"


def test_yaw_tracker_requires_explicit_right_turn_sign():
    tracker = YawTracker()
    tracker.update(_imu_report(10, "2026-12-02T12:00:00.000+00:00"),
                   now=1.0)
    tracker.update(
        _imu_report(20, "2026-12-02T12:00:00.100+00:00"), now=1.1
    )
    assert tracker.right_rotation_deg(+1) == 10.0
    assert tracker.right_rotation_deg(-1) == -10.0

    try:
        tracker.right_rotation_deg(0)
    except ValueError:
        pass
    else:
        raise AssertionError("invalid sign should raise ValueError")


def test_yaw_tracker_reset_clears_baseline_and_accumulation():
    tracker = YawTracker()
    tracker.update(_imu_report(10, "2026-12-02T12:00:00.000+00:00"),
                   now=1.0)
    tracker.update(
        _imu_report(20, "2026-12-02T12:00:00.100+00:00"), now=1.1
    )
    tracker.reset()
    assert tracker.last_yaw_deg is None
    assert tracker.total_signed_deg == 0.0

    baseline = tracker.update(
        _imu_report(200, "2026-12-02T12:00:01.000+00:00"), now=2.0
    )
    assert baseline.accepted and baseline.reason == "baseline"
    assert baseline.delta_deg == 0.0

def test_yaw_tracker_gap_requires_explicit_reset():
    tracker = YawTracker(max_sample_gap_s=0.5)
    tracker.update(
        _imu_report(10, "2026-12-02T12:00:00.000+00:00"),
        now=1.0,
    )

    gap = tracker.update(
        _imu_report(11, "2026-12-02T12:00:00.600+00:00"),
        now=1.6,
    )
    assert gap.reason == "sample_gap_too_large"

    still_blocked = tracker.update(
        _imu_report(12, "2026-12-02T12:00:00.700+00:00"),
        now=1.7,
    )
    assert still_blocked.reason == "sample_gap_too_large"

    tracker.reset()
    baseline = tracker.update(
        _imu_report(12, "2026-12-02T12:00:00.800+00:00"),
        now=1.8,
    )
    assert baseline.accepted and baseline.reason == "baseline"
    assert tracker.total_signed_deg == 0.0

def _searching_coordinator():
    coordinator = MissionCoordinator(target_count=2)
    coordinator.start()
    coordinator.mission.target_reached(0)
    coordinator.scan_complete({"state": "done", "tags": []})
    assert coordinator.mission.state == "searching"
    return coordinator


def test_mission_yaw_search_rejects_invalid_turn_signs():
    for sign in (True, False, 0, 2, -2, "1"):
        try:
            MissionYawSearch(right_turn_sign=sign)
        except ValueError:
            pass
        else:
            raise AssertionError(f"invalid right-turn sign accepted: {sign!r}")


def test_mission_yaw_search_can_only_start_while_searching():
    coordinator = MissionCoordinator(target_count=2)
    coordinator.start()
    search = MissionYawSearch(right_turn_sign=1)

    try:
        search.start(coordinator)
    except ValueError as exc:
        assert "searching" in str(exc)
    else:
        raise AssertionError("yaw search started before mission entered search")


def test_mission_yaw_search_tracks_both_verified_turn_directions():
    for sign, first_yaw, second_yaw in (
        (1, 10.0, 25.0),
        (-1, 25.0, 10.0),
    ):
        coordinator = _searching_coordinator()
        search = MissionYawSearch(right_turn_sign=sign)
        search.start(coordinator)

        baseline = search.update(
            coordinator,
            _imu_report(first_yaw, "2026-12-02T12:00:00.000+00:00"),
            now=1.0,
        )
        progress = search.update(
            coordinator,
            _imu_report(second_yaw, "2026-12-02T12:00:00.100+00:00"),
            now=1.1,
        )

        assert baseline.state == "searching"
        assert progress.state == "searching"
        assert search.yaw_tracker.right_rotation_deg(sign) == 15.0


def test_mission_yaw_search_without_turn_sign_stays_stationary():
    coordinator = _searching_coordinator()
    search = MissionYawSearch()
    search.start(coordinator)

    intent = search.update(
        coordinator,
        _imu_report(10, "2026-12-02T12:00:00.000+00:00"),
        now=1.0,
    )

    assert intent.state == "searching"
    assert intent.action == "turn_right"
    assert search.active
    assert search.yaw_tracker.total_signed_deg == 0.0


def test_mission_yaw_search_duplicate_imu_can_process_new_tag():
    coordinator = _searching_coordinator()
    search = MissionYawSearch()
    search.start(coordinator)
    report = _imu_report(10, "2026-12-02T12:00:00.000+00:00")

    baseline = search.update(coordinator, report, now=1.0)
    found = search.update(
        coordinator, report, visible_tag_ids=[8], now=1.1
    )

    assert baseline.state == "searching"
    assert found.state == "approaching"
    assert found.target_id == 8
    assert coordinator.approach.target_id == 8
    assert not search.active


def test_mission_yaw_search_faults_on_stale_imu_sample():
    coordinator = _searching_coordinator()
    search = MissionYawSearch(right_turn_sign=1)
    search.start(coordinator)

    intent = search.update(
        coordinator,
        _imu_report(10, "2026-12-02T12:00:00.000+00:00", age_ms=251),
        now=1.0,
    )

    assert intent.state == "fault"
    assert intent.reason == "imu_stale_sample"
    assert not search.active


def test_mission_yaw_search_transitions_to_approach_when_new_tag_appears():
    coordinator = _searching_coordinator()
    search = MissionYawSearch(right_turn_sign=1)
    search.start(coordinator)
    search.update(
        coordinator,
        _imu_report(10, "2026-12-02T12:00:00.000+00:00"),
        now=1.0,
    )

    intent = search.update(
        coordinator,
        _imu_report(20, "2026-12-02T12:00:00.100+00:00"),
        visible_tag_ids=[9],
        now=1.1,
    )

    assert intent.state == "approaching"
    assert intent.action == "approach"
    assert intent.target_id == 9
    assert not search.active


def test_mission_yaw_search_faults_after_full_rotation_without_new_tag():
    coordinator = _searching_coordinator()
    search = MissionYawSearch(right_turn_sign=1)
    search.start(coordinator)

    intent = None
    yaws = (0, 80, 160, 240, 320, 0)
    for index, yaw in enumerate(yaws):
        timestamp = f"2026-12-02T12:00:00.{index * 100:03d}+00:00"
        intent = search.update(
            coordinator,
            _imu_report(yaw, timestamp),
            now=1.0 + index * 0.1,
        )

    assert intent.state == "fault"
    assert intent.reason == "full_rotation_no_new_tag"
    assert not search.active
