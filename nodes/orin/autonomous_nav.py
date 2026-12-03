"""Hardware-independent first-stage AprilTag approach controller.

Produces motion intents only. No motor, servo, network-client, or WebRTC calls.
"""
from dataclasses import dataclass
from datetime import datetime
import math
import time
from typing import Optional

STOP_DISTANCE_M = 0.3048
MAX_FRAME_AGE_S = 0.50
MAX_FUTURE_SKEW_S = 0.02
REQUIRED_DETECTIONS = 3
MAX_THROTTLE = 0.08
MAX_STEERING = 0.12
STEERING_GAIN = 0.80
ALIGNMENT_ONLY_RAD = 0.35


@dataclass(frozen=True)
class MotionIntent:
    state: str
    throttle: float
    steering: float
    reason: str
    target_id: Optional[int] = None
    forward_m: Optional[float] = None
    lateral_m: Optional[float] = None

    @property
    def stopped(self):
        return self.throttle == 0.0 and self.steering == 0.0


class FrameDispatchGate:
    """Authorize one dispatch per fresh frame and stop on frame timeout."""

    def __init__(self, max_frame_age_s=MAX_FRAME_AGE_S):
        self.max_frame_age_s = float(max_frame_age_s)
        self._last_seen_frame_time = None
        self._last_fresh_frame_time = None
        self._timeout_stopped = False

    def reset(self):
        self._last_seen_frame_time = None
        self._last_fresh_frame_time = None
        self._timeout_stopped = False

    def _stop_once(self):
        if self._timeout_stopped:
            return "none"
        self._timeout_stopped = True
        return "stop"

    def _timeout_action(self, now):
        if (self._last_fresh_frame_time is not None
                and now - self._last_fresh_frame_time > self.max_frame_age_s):
            return self._stop_once()
        return "none"

    def observe(self, frame_time, *, now=None):
        """Return dispatch, stop, or none for the integration scheduler.

        A new fresh frame authorizes one controller-intent dispatch.
        Duplicate frames authorize nothing.
        Invalid, stale, or out-of-order frames require a stop.
        Missing frames trigger one stop after the freshness deadline.
        """
        now = time.monotonic() if now is None else float(now)

        if frame_time is None:
            return self._timeout_action(now)

        if (not isinstance(frame_time, (int, float))
                or not math.isfinite(frame_time)):
            return self._stop_once()

        frame_time = float(frame_time)

        if self._last_seen_frame_time is not None:
            if frame_time == self._last_seen_frame_time:
                return self._timeout_action(now)
            if frame_time < self._last_seen_frame_time:
                return self._stop_once()

        self._last_seen_frame_time = frame_time
        age = now - frame_time

        if age < -MAX_FUTURE_SKEW_S or age > self.max_frame_age_s:
            return self._stop_once()

        self._last_fresh_frame_time = frame_time
        self._timeout_stopped = False
        return "dispatch"


class Tag0ApproachController:
    """Generate bounded approach intents from fresh Tag 0 pose results."""

    def __init__(self, target_id=0):
        if (not isinstance(target_id, int)
                or isinstance(target_id, bool) or target_id < 0):
            raise ValueError("target_id must be a nonnegative integer")
        self.target_id = target_id
        self._last_frame_time = None
        self._confirmations = 0
        self._reached = False
        self._last_intent = self._stop("waiting_for_target")

    @staticmethod
    def _stop(reason, state="waiting"):
        return MotionIntent(state, 0.0, 0.0, reason)

    def _clear_acquisition(self):
        """Require new distinct frames after an interruption."""
        self._last_frame_time = None
        self._confirmations = 0

    def reset(self):
        """Clear acquisition and reached state; caller owns safety gating."""
        self._clear_acquisition()
        self._reached = False
        self._last_intent = self._stop("reset")

    def interrupt(self, reason="frame_dispatch_interrupted"):
        """Clear target acquisition after an interruption; preserve reached."""
        self._clear_acquisition()
        if self._reached:
            self._last_intent = self._stop(
                "target_distance_reached", "reached")
        else:
            self._last_intent = self._stop(reason, "safety_stop")
        return self._last_intent

    def step(self, result, *, now=None, estop_active=False,
             scan_running=False, pi_connected=True):
        """Evaluate one result using its monotonic camera frame timestamp."""
        if self._reached:
            self._last_intent = self._stop(
                "target_distance_reached", "reached")
            return self._last_intent
        if estop_active:
            self._clear_acquisition()
            self._last_intent = self._stop("estop_active", "safety_stop")
            return self._last_intent
        if scan_running:
            self._clear_acquisition()
            self._last_intent = self._stop(
                "camera_scan_active", "safety_stop")
            return self._last_intent
        if not pi_connected:
            self._clear_acquisition()
            self._last_intent = self._stop(
                "pi_disconnected", "safety_stop")
            return self._last_intent

        now = time.monotonic() if now is None else float(now)
        if result is None:
            self._confirmations = 0
            self._last_intent = self._stop("no_apriltag_result")
            return self._last_intent

        frame_time = getattr(result, "frame_time", None)
        if (not isinstance(frame_time, (int, float))
                or not math.isfinite(frame_time)):
            self._confirmations = 0
            self._last_intent = self._stop(
                "missing_or_invalid_frame_timestamp")
            return self._last_intent

        age = now - float(frame_time)
        if age < -MAX_FUTURE_SKEW_S or age > MAX_FRAME_AGE_S:
            self._confirmations = 0
            self._last_intent = self._stop("stale_or_future_frame")
            return self._last_intent

        # A duplicate frame cannot renew motion authorization.
        # Preserve acquisition count, but explicitly return a stop.
        if self._last_frame_time is not None:
            if frame_time == self._last_frame_time:
                self._last_intent = self._stop("duplicate_frame", "acquiring")
                return self._last_intent
            if frame_time < self._last_frame_time:
                self._confirmations = 0
                self._last_intent = self._stop("out_of_order_frame")
                return self._last_intent
        self._last_frame_time = float(frame_time)

        if getattr(result, "error", None):
            self._confirmations = 0
            self._last_intent = self._stop("apriltag_worker_error")
            return self._last_intent
        # Prefer the complete detection list so any selected tag can
        # be approached. Retain primary-field compatibility for Tag 0.
        detection = next(
            (tag for tag in getattr(result, "tags", ())
             if getattr(tag, "tag_id", None) == self.target_id),
            None,
        )

        if detection is None and self.target_id == 0:
            if (getattr(result, "detected", False)
                    and getattr(result, "tag_id", None) == 0):
                detection = result

        if detection is None:
            self._confirmations = 0
            reason = (
                "tag_0_not_detected" if self.target_id == 0
                else "target_%d_not_detected" % self.target_id
            )
            self._last_intent = self._stop(reason)
            return self._last_intent

        hamming = getattr(detection, "hamming", None)
        x_m = getattr(detection, "x_m", None)
        z_m = getattr(detection, "z_m", None)
        if hamming != 0:
            self._confirmations = 0
            self._last_intent = self._stop("tag_detection_hamming_error")
            return self._last_intent
        if not all(isinstance(v, (int, float)) and math.isfinite(v)
                   for v in (x_m, z_m)):
            self._confirmations = 0
            self._last_intent = self._stop("invalid_tag_pose")
            return self._last_intent
        if z_m <= 0.0:
            self._confirmations = 0
            self._last_intent = self._stop("tag_not_in_front_of_camera")
            return self._last_intent

        self._confirmations += 1
        if self._confirmations < REQUIRED_DETECTIONS:
            self._last_intent = MotionIntent(
                "acquiring", 0.0, 0.0, "confirming_target",
                target_id=self.target_id, forward_m=float(z_m), lateral_m=float(x_m))
            return self._last_intent

        if z_m <= STOP_DISTANCE_M:
            self._reached = True
            self._last_intent = MotionIntent(
                "reached", 0.0, 0.0, "target_distance_reached",
                target_id=self.target_id, forward_m=float(z_m), lateral_m=float(x_m))
            return self._last_intent

        angle_rad = math.atan2(float(x_m), float(z_m))
        steering = max(
            -MAX_STEERING,
            min(MAX_STEERING, STEERING_GAIN * angle_rad))
        # Correct large heading errors before allowing forward creep.
        throttle = (0.0 if abs(angle_rad) > ALIGNMENT_ONLY_RAD
                    else MAX_THROTTLE)

        self._last_intent = MotionIntent(
            "approaching", throttle, steering, "approach_tag_%d" % self.target_id,
            target_id=self.target_id, forward_m=float(z_m), lateral_m=float(x_m))
        return self._last_intent


@dataclass(frozen=True)
class YawUpdate:
    """Result of processing one IMU report."""
    accepted: bool
    reason: str
    yaw_deg: Optional[float] = None
    delta_deg: Optional[float] = None
    total_signed_deg: Optional[float] = None
    timestamp_utc: Optional[str] = None


class YawTracker:
    """Hardware-independent tracker for fresh, timestamped IMU yaw samples.

    UTC timestamps identify and order Pi serial samples. The caller's
    monotonic clock measures the interval between newly observed samples.
    No physical turn direction is assumed.
    """

    def __init__(self, max_age_ms=250.0, max_sample_gap_s=1.0,
                 max_delta_deg=90.0):
        values = (max_age_ms, max_sample_gap_s, max_delta_deg)
        if not all(isinstance(v, (int, float))
                   and not isinstance(v, bool)
                   and math.isfinite(v) and v > 0 for v in values):
            raise ValueError("YawTracker limits must be finite and positive")
        if max_delta_deg >= 180.0:
            raise ValueError("max_delta_deg must be less than 180")

        self.max_age_ms = float(max_age_ms)
        self.max_sample_gap_s = float(max_sample_gap_s)
        self.max_delta_deg = float(max_delta_deg)
        self.reset()

    def reset(self):
        """Clear the baseline and accumulated signed rotation."""
        self._last_timestamp = None
        self._last_monotonic = None
        self._last_yaw = None
        self._total_signed_deg = 0.0

    @property
    def total_signed_deg(self):
        return self._total_signed_deg

    @property
    def last_yaw_deg(self):
        return self._last_yaw

    @staticmethod
    def _rejected(reason):
        return YawUpdate(False, reason)

    @staticmethod
    def _parse_timestamp(value):
        if not isinstance(value, str) or not value:
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed

    def update(self, report, *, now=None):
        """Accept one fresh IMU report or return a rejection reason.

        Rejected samples do not change the accepted baseline.
        """
        if not isinstance(report, dict):
            return self._rejected("invalid_report")

        if report.get("healthy") is not True:
            return self._rejected("imu_unhealthy")

        yaw = report.get("yaw")
        age_ms = report.get("age_ms")
        if (not isinstance(yaw, (int, float))
                or isinstance(yaw, bool) or not math.isfinite(yaw)):
            return self._rejected("invalid_yaw")
        if (not isinstance(age_ms, (int, float))
                or isinstance(age_ms, bool) or not math.isfinite(age_ms)):
            return self._rejected("invalid_age")
        if age_ms < 0 or age_ms > self.max_age_ms:
            return self._rejected("stale_sample")

        timestamp_text = report.get("timestamp_utc")
        timestamp = self._parse_timestamp(timestamp_text)
        if timestamp is None:
            return self._rejected("invalid_timestamp")

        now = time.monotonic() if now is None else now
        if (not isinstance(now, (int, float))
                or isinstance(now, bool) or not math.isfinite(now)):
            return self._rejected("invalid_monotonic_time")
        now = float(now)

        yaw_deg = float(yaw) % 360.0

        # First valid sample establishes a baseline, not a rotation.
        if self._last_timestamp is None:
            self._last_timestamp = timestamp
            self._last_monotonic = now
            self._last_yaw = yaw_deg
            return YawUpdate(
                True, "baseline", yaw_deg, 0.0,
                self._total_signed_deg, timestamp_text
            )

        if timestamp == self._last_timestamp:
            return self._rejected("duplicate_sample")
        if timestamp < self._last_timestamp:
            return self._rejected("out_of_order_sample")
        if now <= self._last_monotonic:
            return self._rejected("non_increasing_monotonic_time")

        elapsed = now - self._last_monotonic
        if elapsed > self.max_sample_gap_s:
            return self._rejected("sample_gap_too_large")

        # Shortest signed angular difference, including 359 -> 0 wrap.
        delta = (yaw_deg - self._last_yaw + 180.0) % 360.0 - 180.0

        # An exact half-turn has no unambiguous shortest direction.
        if math.isclose(abs(delta), 180.0, abs_tol=1e-9):
            return self._rejected("ambiguous_half_turn")
        if abs(delta) > self.max_delta_deg:
            return self._rejected("yaw_jump_too_large")

        self._last_timestamp = timestamp
        self._last_monotonic = now
        self._last_yaw = yaw_deg
        self._total_signed_deg += delta

        return YawUpdate(
            True, "accepted", yaw_deg, delta,
            self._total_signed_deg, timestamp_text
        )

    def right_rotation_deg(self, sign):
        """Convert signed rotation to right-turn progress using verified sign.

        sign=+1 means increasing yaw is a right turn.
        sign=-1 means decreasing yaw is a right turn.
        The sign must be established independently by a controlled test.
        """
        if (not isinstance(sign, int) or isinstance(sign, bool)
                or sign not in (-1, 1)):
            raise ValueError("sign must be +1 or -1")
        return self._total_signed_deg * sign


@dataclass(frozen=True)
class MissionIntent:
    """Hardware-independent instruction for the multi-tag mission."""
    state: str
    action: str
    reason: str
    target_id: Optional[int] = None
    visited_ids: tuple = ()


class MissionController:
    """Coordinate visiting a requested number of unique AprilTags.

    Sequence:
      approach Tag 0 -> scan -> approach a new tag -> repeat.
      If a scan finds no new tag, search by turning right.
      A full 360-degree search without finding a new tag faults safely.

    right_rotation_deg must be measured progress in the right-turn
    direction. This class deliberately does not assume the IMU yaw sign.
    """

    def __init__(self, target_count=6, initial_tag_id=0):
        self.initial_tag_id = initial_tag_id
        self.start(target_count)

    @property
    def visited_ids(self):
        return tuple(sorted(self._visited_ids))

    def _intent(self, reason):
        return MissionIntent(
            self.state, self.action, reason,
            self.target_id, tuple(sorted(self._visited_ids))
        )

    def _fault(self, reason):
        self.state = "fault"
        self.action = "stop"
        self.target_id = None
        return self._intent(reason)

    @staticmethod
    def _valid_tag_id(tag_id):
        return (isinstance(tag_id, int)
                and not isinstance(tag_id, bool)
                and tag_id >= 0)

    def _new_tag(self, tag_ids):
        valid = {
            tag_id for tag_id in tag_ids
            if self._valid_tag_id(tag_id)
            and tag_id not in self._visited_ids
        }
        return min(valid) if valid else None

    def start(self, target_count=6):
        if (not isinstance(target_count, int)
                or isinstance(target_count, bool)
                or target_count < 1):
            raise ValueError("target_count must be a positive integer")
        if not self._valid_tag_id(self.initial_tag_id):
            raise ValueError("initial_tag_id must be a nonnegative integer")

        self.target_count = target_count
        self._visited_ids = set()
        self.target_id = self.initial_tag_id
        self.state = "approaching"
        self.action = "approach"
        self._last_right_rotation_deg = 0.0
        return self._intent("mission_started")

    def target_reached(self, tag_id):
        if self.state != "approaching" or tag_id != self.target_id:
            return self._fault("unexpected_target_reached")

        self._visited_ids.add(tag_id)
        self.target_id = None

        if len(self._visited_ids) >= self.target_count:
            self.state = "complete"
            self.action = "stop"
            return self._intent("all_requested_tags_visited")

        self.state = "scanning"
        self.action = "scan"
        return self._intent("target_reached_scan_for_next_tag")

    @staticmethod
    def _valid_tag_collection(tag_ids):
        if tag_ids is None or isinstance(tag_ids, (str, bytes)):
            return False
        try:
            iter(tag_ids)
            return True
        except TypeError:
            return False

    def scan_complete(self, detected_tag_ids):
        if self.state != "scanning":
            return self._fault("scan_completed_in_wrong_state")
        if not self._valid_tag_collection(detected_tag_ids):
            return self._fault("invalid_scan_results")

        candidate = self._new_tag(detected_tag_ids)
        if candidate is not None:
            self.target_id = candidate
            self.state = "approaching"
            self.action = "approach"
            return self._intent("new_unvisited_tag_found")

        self.state = "searching"
        self.action = "turn_right"
        self._last_right_rotation_deg = 0.0
        return self._intent("no_new_tag_turn_right_to_search")

    def search_progress(self, right_rotation_deg, visible_tag_ids=()):
        if self.state != "searching":
            return self._fault("search_progress_in_wrong_state")

        if not self._valid_tag_collection(visible_tag_ids):
            return self._fault("invalid_search_detections")

        candidate = self._new_tag(visible_tag_ids)
        if candidate is not None:
            self.target_id = candidate
            self.state = "approaching"
            self.action = "approach"
            return self._intent("new_unvisited_tag_found_during_search")

        if (not isinstance(right_rotation_deg, (int, float))
                or not math.isfinite(right_rotation_deg)
                or right_rotation_deg < self._last_right_rotation_deg):
            return self._fault("invalid_right_turn_progress")

        self._last_right_rotation_deg = float(right_rotation_deg)
        if self._last_right_rotation_deg >= 360.0:
            return self._fault("full_rotation_no_new_tag")

        return self._intent("searching_for_new_tag")

    def interrupt(self, reason="mission_interrupted"):
        return self._fault(reason)


@dataclass(frozen=True)
class MissionStep:
    """Combined mission and approach output; never sends hardware commands."""
    mission: MissionIntent
    approach: Optional[MotionIntent] = None


class MissionCoordinator:
    """Connect tag approach, scan completion, and mission state transitions."""

    def __init__(self, target_count=6, initial_tag_id=0):
        self.mission = MissionController(target_count, initial_tag_id)
        self.approach = Tag0ApproachController(initial_tag_id)

    def start(self, target_count=None):
        if target_count is None:
            target_count = self.mission.target_count
        intent = self.mission.start(target_count)
        self.approach = Tag0ApproachController(self.mission.target_id)
        return MissionStep(intent)

    def approach_step(self, result, **safety_checks):
        if self.mission.state != "approaching":
            intent = self.mission._intent("approach_not_active")
            return MissionStep(intent)

        motion = self.approach.step(result, **safety_checks)

        if motion.state == "reached":
            mission_intent = self.mission.target_reached(motion.target_id)
            return MissionStep(mission_intent, motion)

        # A missing target is normal while searching for it.
        # Other stop reasons are safety/data faults and end the mission.
        if motion.stopped and not motion.reason.endswith("_not_detected"):
            mission_intent = self.mission.interrupt(
                "approach_stopped:" + motion.reason
            )
            return MissionStep(mission_intent, motion)

        return MissionStep(
            self.mission._intent(motion.reason), motion
        )

    def scan_complete(self, scan_status):
        if not isinstance(scan_status, dict):
            return self.mission.interrupt("invalid_scan_status")

        if scan_status.get("state") != "done":
            return self.mission.interrupt(
                "scan_not_completed:" + str(scan_status.get("state"))
            )

        rows = scan_status.get("tags")
        if not isinstance(rows, list):
            return self.mission.interrupt("invalid_scan_tags")

        tag_ids = []
        for row in rows:
            if not isinstance(row, dict) or "tag_id" not in row:
                return self.mission.interrupt("invalid_scan_tag_entry")
            tag_ids.append(row["tag_id"])

        intent = self.mission.scan_complete(tag_ids)
        if intent.action == "approach":
            self.approach = Tag0ApproachController(intent.target_id)
        return intent

    def search_progress(self, right_rotation_deg, visible_tag_ids=()):
        intent = self.mission.search_progress(
            right_rotation_deg, visible_tag_ids
        )
        if intent.action == "approach":
            self.approach = Tag0ApproachController(intent.target_id)
        return intent

    def interrupt(self, reason="mission_interrupted"):
        return self.mission.interrupt(reason)


class MissionYawSearch:
    """Connect validated IMU yaw measurements to mission search progress.

    This component produces mission intents only. It never commands hardware.
    Stationary tag discovery works without a configured turn sign.
    IMU-guided right rotation requires an explicitly verified turn sign.
    """

    def __init__(self, right_turn_sign=None):
        if right_turn_sign is not None and (
            not isinstance(right_turn_sign, int)
            or isinstance(right_turn_sign, bool)
            or right_turn_sign not in (-1, 1)
        ):
            raise ValueError("right_turn_sign must be None, +1, or -1")

        self.right_turn_sign = right_turn_sign
        self.yaw_tracker = YawTracker()
        self.active = False

    def start(self, coordinator):
        """Start a fresh yaw measurement baseline for an active search."""
        if coordinator.mission.state != "searching":
            raise ValueError("mission must be searching before yaw tracking")

        self.yaw_tracker.reset()
        self.active = True

    def update(self, coordinator, report, visible_tag_ids=(), *, now=None):
        """Update search progress from one new IMU report."""
        if not self.active:
            return coordinator.interrupt("yaw_search_not_started")

        if coordinator.mission.state != "searching":
            self.active = False
            return coordinator.interrupt("yaw_search_mission_not_searching")

        sample = self.yaw_tracker.update(report, now=now)
        if not sample.accepted and sample.reason != "duplicate_sample":
            self.active = False
            return coordinator.interrupt("imu_" + sample.reason)

        # Stage 1 is stationary: without a configured turn sign, report zero
        # turn progress while still allowing fresh detections to be selected.
        # A duplicate IMU sample may still carry a newly visible camera tag.
        right_rotation = (
            0.0 if self.right_turn_sign is None
            else self.yaw_tracker.right_rotation_deg(self.right_turn_sign)
        )
        intent = coordinator.search_progress(
            right_rotation, visible_tag_ids
        )

        if intent.state != "searching":
            self.active = False

        return intent
