#!/usr/bin/env python3
"""
webrtc_server.py - Nanobot WebRTC server (Orin Nano)
Serves:
  - HTTP signalling endpoint  POST /offer  (SDP exchange)
  - HTTP status endpoint      GET  /status
  - WebRTC video track        (camera frames -> browser)
  - WebRTC DataChannel        (browser -> drive / pan/tilt commands)

DataChannel JSON protocol (browser -> Nano):
  {"cmd": "drive",  "throttle": 0.5, "steering": 0.0}
  {"cmd": "pan",    "value": 30.0}
  {"cmd": "tilt",   "value": -15.0}
  {"cmd": "servo",  "pan": 0.0, "tilt": 0.0}
  {"cmd": "estop"}
  {"cmd": "estop_reset"}
  {"cmd": "ping"}

DataChannel JSON protocol (Nano -> browser):
  {"event": "pong"}
  {"event": "estop", "active": true|false}
  {"event": "status", "pan": 0.0, "tilt": 0.0, "fps": 14.9, "connected": true}
"""

import asyncio
import fractions
import json
import logging
import math
import os
import signal
import sys
import time
import threading
from typing import Set

from aiohttp import ClientError, ClientSession, ClientTimeout, web
from av import VideoFrame
from aiortc import RTCPeerConnection, RTCSessionDescription, VideoStreamTrack
from aiortc.contrib.media import MediaRelay

from camera import get_grabber, shutdown_grabber
from apriltag_worker import AprilTagWorker
from servo import get_servos, shutdown_servos
from scan_map import ScanRunner
from autonomous_nav import (
    MAX_FRAME_AGE_S, MAX_FUTURE_SKEW_S,
    MissionCoordinator, MissionYawSearch,
)
from tcp_client import get_client, shutdown_client

# ----------------------------------------------
# Configuration
# ----------------------------------------------
HTTP_HOST       = "0.0.0.0"
HTTP_PORT       = 8080
IMU_PI_URL      = "http://192.168.4.153:9001/imu"
IMU_TIMEOUT_S   = 2.0
IMU_POLL_INTERVAL_S = 0.1
VIDEO_CLOCKRATE = 90000
VIDEO_FPS       = 30
LOG_LEVEL       = logging.INFO

UI_DIR          = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui")
MJPEG_BOUNDARY  = "nanobotframe"

# ----------------------------------------------
# Logging
# ----------------------------------------------
os.makedirs("/home/bob/NanoBot/nodes/orin/logs", exist_ok=True)
logging.basicConfig(
    level=LOG_LEVEL,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("/home/bob/NanoBot/nodes/orin/logs/webrtc_server.log"),
    ],
)
log = logging.getLogger("webrtc_server")

# ----------------------------------------------
# E-STOP state (global, latching)
# ----------------------------------------------
_estop_active = False
_estop_lock   = threading.Lock()
_motion_lock  = threading.RLock()

# Scan runner (created in on_startup); handle_command checks it for lockout
_scan_runner = None

# Autonomous mission state. A mission is created only by an explicit command.
_mission_coordinator = None


def _set_scan_runner(runner) -> None:
    global _scan_runner
    _scan_runner = runner


def estop_trigger() -> bool:
    global _estop_active
    # Latch locally, then attempt the Pi hardware stop before auxiliary work.
    with _motion_lock:
        with _estop_lock:
            _estop_active = True

        try:
            pi_acknowledged = bool(get_client().estop())
        except Exception:
            pi_acknowledged = False
            log.exception("Pi E-stop command failed")

        if _scan_runner is not None:
            try:
                _scan_runner.estop()
            except Exception:
                log.exception("Failed to abort scan after E-stop")

        try:
            get_servos().hold()
        except Exception:
            log.exception("Failed to hold servos after E-stop")

    if pi_acknowledged:
        log.warning("E-STOP LATCHED; Pi acknowledged hardware stop")
    else:
        log.critical(
            "E-STOP LATCHED LOCALLY, BUT PI DID NOT ACKNOWLEDGE "
            "THE HARDWARE STOP"
        )
    return pi_acknowledged


def estop_reset() -> bool:
    global _estop_active
    # Keep the local latch active unless the Pi acknowledges the reset.
    with _motion_lock:
        pi_acknowledged = get_client().estop_reset()
        if not pi_acknowledged:
            log.critical("E-STOP RESET REFUSED: Pi did not acknowledge reset")
            return False
        with _estop_lock:
            _estop_active = False

    log.info("E-STOP reset; Pi acknowledged latch release")
    return True


def estop_is_active() -> bool:
    with _estop_lock:
        return _estop_active


# ----------------------------------------------
# Camera video track
# ----------------------------------------------
class CameraTrack(VideoStreamTrack):
    """
    Pulls frames from FrameGrabber and feeds them into the WebRTC pipeline.
    """
    kind = "video"

    def __init__(self):
        super().__init__()
        self._grabber   = get_grabber()
        self._pts       = 0
        self._time_base = fractions.Fraction(1, VIDEO_CLOCKRATE)
        self._frame_dur = VIDEO_CLOCKRATE // VIDEO_FPS

    async def recv(self) -> VideoFrame:
        # Pace output to VIDEO_FPS
        await asyncio.sleep(1 / VIDEO_FPS)

        frame_bgr = self._grabber.get_frame()

        if frame_bgr is None:
            # Send a black frame if camera not ready
            import numpy as np
            frame_bgr = __import__("numpy").zeros((720, 1280, 3), dtype="uint8")

        # BGR -> VideoFrame (aiortc expects RGB or YUV; we give BGR, av handles it)
        vf = VideoFrame.from_ndarray(frame_bgr, format="bgr24")
        vf.pts      = self._pts
        vf.time_base = self._time_base
        self._pts  += self._frame_dur
        return vf


# ----------------------------------------------
# DataChannel command handler
# ----------------------------------------------
def handle_command(raw: str, channel) -> None:
    """Parse and dispatch a DataChannel message from the browser."""
    log.info("COMMAND RECEIVED: %s", raw)
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        log.warning("Bad JSON on DataChannel: %r", raw)
        return

    cmd = obj.get("cmd", "").lower()

    if cmd == "mission_start":
        global _mission_coordinator
        try:
            target_count = obj.get("target_count", 6)
            with _motion_lock:
                client = get_client()
                runner = _scan_runner
                if estop_is_active():
                    message = "E-STOP active"
                    ok = False
                elif not client.is_connected():
                    message = "Pi disconnected"
                    ok = False
                elif client.get_pi_estop_status() is not False:
                    message = "Pi E-STOP status is not confirmed clear"
                    ok = False
                elif runner is not None and runner.is_running():
                    message = "Scan already running"
                    ok = False
                elif (_mission_coordinator is not None
                      and _mission_coordinator.mission.state
                      not in ("complete", "fault")):
                    message = "Mission already active"
                    ok = False
                elif not client.stop():
                    message = "Pi did not acknowledge stop"
                    ok = False
                else:
                    _mission_coordinator = MissionCoordinator(target_count)
                    message = "Mission started"
                    ok = True
            _send(channel, {
                "event": "mission",
                "ok": ok,
                "message": message,
                "target_count": target_count,
            })
        except (TypeError, ValueError) as exc:
            _send(channel, {
                "event": "mission", "ok": False, "message": str(exc)
            })
        return

    if cmd == "mission_stop":
        with _motion_lock:
            if _mission_coordinator is not None:
                _mission_coordinator.interrupt("user_requested_stop")
            try:
                acknowledged = bool(get_client().stop())
            except Exception:
                acknowledged = False
        _send(channel, {
            "event": "mission",
            "ok": acknowledged,
            "message": "Mission stopped" if acknowledged
                       else "Stop acknowledgement failed",
        })
        return

    if cmd == "estop":
        pi_acknowledged = estop_trigger()
        _send(channel, {
            "event": "estop",
            "active": True,
            "pi_acknowledged": pi_acknowledged,
        })
        return

    if cmd == "estop_reset":
        reset_ok = estop_reset()
        _send(channel, {
            "event": "estop",
            "active": not reset_ok,
            "pi_acknowledged": reset_ok,
        })
        return

    if cmd == "ping":
        _send(channel, {"event": "pong"})
        return

    if cmd == "stop":
        with _motion_lock:
            interrupt_error = None
            stop_error = None

            if _mission_coordinator is not None:
                try:
                    _mission_coordinator.interrupt("manual_stop_command")
                except Exception as exc:
                    interrupt_error = exc

            try:
                acknowledged = bool(get_client().stop())
            except Exception as exc:
                acknowledged = False
                stop_error = exc

        if interrupt_error is not None:
            message = f"Mission interruption failed: {interrupt_error}"
            message += (
                "; Pi acknowledged stop" if acknowledged
                else f"; Pi stop failed: {stop_error}" if stop_error
                else "; Pi did not acknowledge stop"
            )
        else:
            message = (
                "Pi acknowledged stop" if acknowledged
                else f"Pi stop failed: {stop_error}" if stop_error
                else "Pi did not acknowledge stop"
            )

        _send(channel, {
            "event": "command_ack",
            "cmd": "stop",
            "ok": acknowledged and interrupt_error is None,
            "message": message,
        })
        return

    motion_commands = (
        "drive", "pan", "tilt", "servo", "nudge_pan", "nudge_tilt",
    )
    if cmd not in motion_commands:
        log.warning("Unknown DataChannel cmd: %r", cmd)
        return

    # E-stop and motion dispatch share this lock. A command cannot
    # pass the latch check and execute after E-stop has been asserted.
    with _motion_lock:
        if estop_is_active():
            _send(channel, {
                "event": "command_ack", "cmd": cmd,
                "ok": False, "message": "Orin E-STOP is active",
            })
            return

        if _scan_runner is not None and _scan_runner.is_running():
            _send(channel, {
                "event": "command_ack", "cmd": cmd,
                "ok": False, "message": "Scan is active",
            })
            return

        client = get_client()
        if _mission_coordinator is not None:
            if _mission_coordinator.mission.state not in ("complete", "fault"):
                interrupt_error = None
                stop_error = None

                try:
                    _mission_coordinator.interrupt("manual_motion_command")
                except Exception as exc:
                    interrupt_error = exc

                try:
                    stop_acknowledged = bool(client.stop())
                except Exception as exc:
                    stop_acknowledged = False
                    stop_error = exc

                if interrupt_error is not None or not stop_acknowledged:
                    if interrupt_error is not None:
                        message = f"Mission interruption failed: {interrupt_error}"
                    elif stop_error is not None:
                        message = f"Pi stop failed before manual motion: {stop_error}"
                    else:
                        message = "Pi did not acknowledge stop; manual motion blocked"

                    _send(channel, {
                        "event": "command_ack",
                        "cmd": cmd,
                        "ok": False,
                        "message": message,
                    })
                    return

        if cmd == "drive":
            try:
                acknowledged = bool(client.drive(
                    throttle=float(obj.get("throttle", 0.0)),
                    steering=float(obj.get("steering", 0.0)),
                ))
                message = (
                    "Pi acknowledged drive" if acknowledged
                    else "Pi did not acknowledge drive"
                )
            except (TypeError, ValueError, OSError) as exc:
                acknowledged = False
                message = f"Drive command failed: {exc}"
            _send(channel, {
                "event": "command_ack",
                "cmd": "drive",
                "ok": acknowledged,
                "message": message,
            })
        else:
            try:
                servos = get_servos()
                if cmd == "pan":
                    servos.set_pan(float(obj.get("value", 0.0)))
                elif cmd == "tilt":
                    servos.set_tilt(float(obj.get("value", 0.0)))
                elif cmd == "servo":
                    servos.set(
                        pan=float(obj.get("pan", 0.0)),
                        tilt=float(obj.get("tilt", 0.0)),
                    )
                elif cmd == "nudge_pan":
                    servos.nudge_pan(float(obj.get("value", 0.0)))
                elif cmd == "nudge_tilt":
                    servos.nudge_tilt(float(obj.get("value", 0.0)))

                _send(channel, {
                    "event": "command_ack",
                    "cmd": cmd,
                    "ok": True,
                    "message": f"Servo controller accepted {cmd}",
                })
            except Exception as exc:
                _send(channel, {
                    "event": "command_ack",
                    "cmd": cmd,
                    "ok": False,
                    "message": f"Servo command failed: {exc}",
                })


def _send(channel, obj: dict) -> None:
    try:
        channel.send(json.dumps(obj))
    except Exception as exc:
        log.debug("DataChannel send error: %s", exc)


# ----------------------------------------------
# Peer connection manager
# ----------------------------------------------
pcs: Set[RTCPeerConnection] = set()
relay = MediaRelay()


async def offer_handler(request: web.Request) -> web.Response:
    """Handle SDP offer from browser, return SDP answer."""

    try:
        log.info("OFFER REQUEST RECEIVED")

        params = await request.json()

        offer = RTCSessionDescription(
            sdp=params["sdp"],
            type=params["type"]
        )

        log.info("SDP OFFER PARSED")

        pc = RTCPeerConnection()
        pcs.add(pc)

        log.info(
            "New peer connection (total: %d)",
            len(pcs)
        )

        camera_track = CameraTrack()
        pc.addTrack(relay.subscribe(camera_track))
        for t in pc.getTransceivers():
            log.info(
                "TRANSCEIVER AFTER ADD: kind=%s direction=%s currentDirection=%s",
                t.kind,
                t.direction,
                t.currentDirection
            )


        status_channel = None

        @pc.on("datachannel")
        def on_datachannel(channel):
            nonlocal status_channel

            log.info(
                "DataChannel opened: %s",
                channel.label
            )

            if channel.label == "control":
                status_channel = channel

                asyncio.ensure_future(
                    _status_loop(channel)
                )

                @channel.on("message")
                def on_message(message):
                    handle_command(
                        message,
                        channel
                    )

            elif channel.label == "estop":

                @channel.on("message")
                def on_estop_message(message):
                    handle_command(
                        message,
                        channel
                    )

        @pc.on("connectionstatechange")
        async def on_connectionstatechange():

            log.info(
                "Connection state: %s",
                pc.connectionState
            )

            if pc.connectionState in (
                "failed",
                "closed",
                "disconnected"
            ):

                if not estop_is_active():
                    get_client().stop()

                pcs.discard(pc)

                await pc.close()

        log.info("SETTING REMOTE DESCRIPTION")

        await pc.setRemoteDescription(
            offer
        )

        log.info("CREATING ANSWER")

        answer = await pc.createAnswer()

        log.info("SETTING LOCAL DESCRIPTION")

        await pc.setLocalDescription(
            answer
        )

        log.info(
            "WEBRTC ANSWER CREATED SUCCESSFULLY"
        )

        return web.Response(
            content_type="application/json",
            text=json.dumps(
                {
                    "sdp":
                        pc.localDescription.sdp,

                    "type":
                        pc.localDescription.type,
                }
            ),
        )

    except Exception:

        log.exception(
            "WEBRTC OFFER FAILURE"
        )

        raise

async def _status_loop(channel) -> None:
    """Push status to browser every second."""
    grabber = get_grabber()
    servos  = get_servos()
    client  = get_client()

    while True:
        await asyncio.sleep(1.0)
        try:
            if channel.readyState != "open":
                break
            pos   = servos.get_position()
            stats = grabber.get_stats()
            _send(channel, {
                "event":     "status",
                "pan":       round(pos["pan"], 1),
                "tilt":      round(pos["tilt"], 1),
                "fps":       stats["fps_measured"],
                "connected": client.is_connected(),
                "estop":     estop_is_active(),
            })
        except Exception as exc:
            log.debug("Status loop error: %s", exc)
            break

async def ui_handler(request: web.Request) -> web.Response:
    """Serve NanoBot operator interface."""
    return web.FileResponse("nodes/orin/ui/index.html")

async def index_handler(request: web.Request) -> web.Response:
    """Serve the control-panel page."""
    return web.FileResponse(os.path.join(UI_DIR, "index.html"))


async def stream_handler(request: web.Request) -> web.StreamResponse:
    """
    MJPEG fallback stream for browsers where the WebRTC video track is
    unreliable (notably iPad Safari). Not used for control - only for
    the live camera image. Control still goes over the DataChannel.
    """
    grabber = get_grabber()
    response = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": f"multipart/x-mixed-replace; boundary={MJPEG_BOUNDARY}",
            "Cache-Control": "no-cache",
            "Connection": "close",
        },
    )
    await response.prepare(request)

    try:
        while True:
            jpeg = grabber.get_jpeg()
            if jpeg is not None:
                await response.write(
                    f"--{MJPEG_BOUNDARY}\r\n"
                    "Content-Type: image/jpeg\r\n"
                    f"Content-Length: {len(jpeg)}\r\n\r\n".encode()
                    + jpeg
                    + b"\r\n"
                )
            await asyncio.sleep(1 / VIDEO_FPS)
    except (asyncio.CancelledError, ConnectionResetError):
        pass
    return response


async def snapshot_handler(request: web.Request) -> web.Response:
    """Return one current camera JPEG from the existing FrameGrabber."""
    jpeg = get_grabber().get_jpeg()

    if jpeg is None:
        return web.Response(
            status=503,
            text="Camera frame unavailable",
        )

    return web.Response(
        status=200,
        body=jpeg,
        content_type="image/jpeg",
        headers={"Cache-Control": "no-cache"},
    )


async def imu_handler(request: web.Request) -> web.Response:
    """Proxy the Pi IMU report to browsers through the Orin same-origin API."""
    session = request.app.get("imu_session")
    if session is None or session.closed:
        return web.json_response(
            {
                "healthy": False,
                "reason": "proxy_unavailable",
                "yaw": None,
                "pitch": None,
                "roll": None,
                "age_ms": None,
            },
            status=503,
            headers={"Cache-Control": "no-store"},
        )

    try:
        async with session.get(IMU_PI_URL) as response:
            payload = await response.json(content_type=None)
            return web.json_response(
                payload,
                status=response.status,
                headers={"Cache-Control": "no-store"},
            )
    except (ClientError, asyncio.TimeoutError, ValueError) as exc:
        log.warning("IMU Pi request failed: %s", exc)
        return web.json_response(
            {
                "healthy": False,
                "reason": "pi_unreachable",
                "yaw": None,
                "pitch": None,
                "roll": None,
                "age_ms": None,
            },
            status=503,
            headers={"Cache-Control": "no-store"},
        )


async def status_handler(request: web.Request) -> web.Response:
    """Simple HTTP status endpoint for health checks."""
    grabber = get_grabber()
    servos  = get_servos()
    client  = get_client()

    apriltag_worker = request.app.get("apriltag_worker")
    apriltag_result = (
        apriltag_worker.latest_result()
        if apriltag_worker is not None
        else None
    )

    apriltag_status = {
        "worker_alive": (
            apriltag_worker.is_alive()
            if apriltag_worker is not None
            else False
        ),
        "result_available": apriltag_result is not None,
    }

    if apriltag_result is not None:
        apriltag_status.update({
            "timestamp": apriltag_result.timestamp,
            "frame_time": apriltag_result.frame_time,
            "detector_runtime_ms": apriltag_result.detector_runtime_ms,
            "detected": apriltag_result.detected,
            "tag_id": apriltag_result.tag_id,
            "hamming": apriltag_result.hamming,
            "decision_margin": apriltag_result.decision_margin,
            "x_m": apriltag_result.x_m,
            "y_m": apriltag_result.y_m,
            "z_m": apriltag_result.z_m,
            "distance_m": apriltag_result.distance_m,
            "error": apriltag_result.error,
            "tags": [
                {
                    "tag_id": t.tag_id,
                    "hamming": t.hamming,
                    "decision_margin": t.decision_margin,
                    "x_m": t.x_m,
                    "y_m": t.y_m,
                    "z_m": t.z_m,
                    "distance_m": t.distance_m,
                }
                for t in apriltag_result.tags
            ],
        })

    return web.Response(
        content_type="application/json",
        text=json.dumps({
            "camera":    grabber.get_stats(),
            "servo":     servos.get_position(),
            "rpi":       client.is_connected(),
            "estop":     estop_is_active(),
            "pi_estop_latched": client.safety_status(),
            "mission": (
                {
                    "state": _mission_coordinator.mission.state,
                    "action": _mission_coordinator.mission.action,
                    "target_id": _mission_coordinator.mission.target_id,
                    "visited_ids": list(
                        _mission_coordinator.mission.visited_ids
                    ),
                    "target_count": _mission_coordinator.mission.target_count,
                }
                if _mission_coordinator is not None else None
            ),
            "peers":     len(pcs),
            "apriltag":  apriltag_status,
        }),
    )


# ----------------------------------------------
# Startup / shutdown
# ----------------------------------------------

# ----------------------------------------------
# AprilTag scan-and-map endpoints
# ----------------------------------------------

async def scan_start_handler(request: web.Request) -> web.Response:
    runner = request.app["scan_runner"]
    with _motion_lock:
        if estop_is_active():
            return web.json_response(
                {"ok": False, "message": "e-stop active"}, status=409)
        if not get_client().stop():
            message = "Pi did not acknowledge stop; scan not started"
            log.error("SCAN START REFUSED: %s", message)
            return web.json_response(
                {"ok": False, "message": message}, status=503)
        ok, message = runner.start()
    log.info("SCAN START: ok=%s message=%s", ok, message)
    return web.json_response(
        {"ok": ok, "message": message}, status=200 if ok else 409)


async def scan_stop_handler(request: web.Request) -> web.Response:
    request.app["scan_runner"].stop()
    log.info("SCAN STOP requested")
    return web.json_response({"ok": True, "message": "stop requested"})


async def scan_status_handler(request: web.Request) -> web.Response:
    return web.json_response(request.app["scan_runner"].status())


def _mission_tick(app: web.Application) -> None:
    """Advance one autonomous mission step; all hardware dispatch is guarded."""
    coordinator = _mission_coordinator
    if coordinator is None:
        return

    with _motion_lock:
        mission = coordinator.mission
        if mission.state in ("complete", "fault"):
            return

        client = get_client()
        runner = app.get("scan_runner")

        # Require confirmed live safety state before every mission action.
        if estop_is_active():
            coordinator.interrupt("local_estop_active")
            return
        if not client.is_connected():
            coordinator.interrupt("pi_disconnected")
            return
        if client.get_pi_estop_status() is not False:
            coordinator.interrupt("pi_estop_not_confirmed_clear")
            try:
                client.stop()
            except Exception:
                log.exception("Mission safety stop failed")
            return
        if runner is None:
            coordinator.interrupt("scan_runner_unavailable")
            client.stop()
            return

        if mission.state == "scanning":
            if runner.is_running():
                return
            scan_status = runner.status()
            if scan_status.get("state") != "done":
                coordinator.interrupt(
                    "scan_failed:" + str(scan_status.get("state"))
                )
                client.stop()
                return

            next_intent = coordinator.scan_complete(scan_status)
            if next_intent.action == "turn_right":
                # Monitor IMU health, but never rotate until the yaw sign
                # has been independently verified and configured.
                if not client.stop():
                    coordinator.interrupt("pre_search_stop_not_acknowledged")
                    return
                log.warning(
                    "MISSION SEARCH: robot remains stopped; "
                    "right-turn direction has not been verified"
                )
            return

        if mission.state == "searching":
            # The IMU loop exclusively owns stationary search processing.
            # No search-turn motor command is permitted in this stage.
            return

        if mission.state != "approaching":
            coordinator.interrupt("unexpected_mission_state")
            client.stop()
            return

        result = app["apriltag_worker"].latest_result()
        step = coordinator.approach_step(
            result,
            estop_active=estop_is_active(),
            scan_running=runner.is_running(),
            pi_connected=client.is_connected(),
        )
        motion = step.approach

        if motion is not None and motion.state == "approaching":
            if not client.drive(
                throttle=motion.throttle,
                steering=motion.steering,
            ):
                coordinator.interrupt("drive_dispatch_failed")
                client.stop()
                return
        else:
            # No fresh confirmed approach intent means no continued drive.
            client.stop()

        if step.mission.action == "scan":
            if not client.stop():
                coordinator.interrupt("pre_scan_stop_not_acknowledged")
                return
            ok, message = runner.start()
            if not ok:
                coordinator.interrupt("scan_start_failed:" + str(message))
                client.stop()
                return
            log.info("MISSION: scan started after reaching tag")


async def _mission_imu_loop(app: web.Application) -> None:
    """Monitor IMU and fresh tag detections during stationary search."""
    active_coordinator = None
    search = None
    search_started_at = None
    session = app["imu_session"]

    try:
        while True:
            with _motion_lock:
                coordinator = _mission_coordinator
                searching = (
                    coordinator is not None
                    and coordinator.mission.state == "searching"
                )

            if not searching:
                active_coordinator = None
                search = None
                search_started_at = None
                await asyncio.sleep(IMU_POLL_INTERVAL_S)
                continue

            if coordinator is not active_coordinator:
                active_coordinator = coordinator
                search = MissionYawSearch()

                try:
                    search.start(coordinator)
                    # Search is stationary. Confirm the drive stop before
                    # accepting detections. No turn command is issued here.
                    with _motion_lock:
                        if (
                            _mission_coordinator is not coordinator
                            or coordinator.mission.state != "searching"
                        ):
                            continue
                        acknowledged = bool(get_client().stop())
                        if not acknowledged:
                            coordinator.interrupt(
                                "search_stop_not_acknowledged"
                            )
                            continue

                    search_started_at = time.monotonic()
                    log.info(
                        "MISSION SEARCH: stationary tag discovery started; "
                        "robot rotation disabled"
                    )

                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("Could not start stationary mission search")
                    with _motion_lock:
                        if (
                            _mission_coordinator is coordinator
                            and coordinator.mission.state == "searching"
                        ):
                            try:
                                acknowledged = bool(get_client().stop())
                            except Exception:
                                acknowledged = False
                            reason = "yaw_search_start_failed"
                            if not acknowledged:
                                reason += "_stop_not_acknowledged"
                            coordinator.interrupt(reason)
                    await asyncio.sleep(IMU_POLL_INTERVAL_S)
                    continue

            try:
                async with session.get(IMU_PI_URL) as response:
                    if response.status != 200:
                        raise RuntimeError(
                            f"IMU endpoint returned HTTP {response.status}"
                        )
                    report = await response.json(content_type=None)

            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Mission IMU poll failed: %s", exc)
                with _motion_lock:
                    if (
                        _mission_coordinator is coordinator
                        and coordinator.mission.state == "searching"
                    ):
                        try:
                            acknowledged = bool(get_client().stop())
                        except Exception:
                            log.exception("Stop after IMU poll failure failed")
                            acknowledged = False
                        reason = "imu_poll_failed"
                        if not acknowledged:
                            reason += "_stop_not_acknowledged"
                        coordinator.interrupt(reason)
                await asyncio.sleep(IMU_POLL_INTERVAL_S)
                continue

            with _motion_lock:
                if (
                    _mission_coordinator is not coordinator
                    or coordinator.mission.state != "searching"
                ):
                    pass
                else:
                    client = get_client()
                    runner = app.get("scan_runner")
                    safety_reason = None

                    if estop_is_active():
                        safety_reason = "local_estop_active"
                    elif not client.is_connected():
                        safety_reason = "pi_disconnected"
                    elif client.get_pi_estop_status() is not False:
                        safety_reason = "pi_estop_not_confirmed_clear"
                    elif runner is None or runner.is_running():
                        safety_reason = "scan_active_during_search"

                    if safety_reason is not None:
                        try:
                            acknowledged = bool(client.stop())
                        except Exception:
                            log.exception("Mission safety stop failed")
                            acknowledged = False

                        if not acknowledged:
                            safety_reason += "_stop_not_acknowledged"
                        coordinator.interrupt(safety_reason)

                    else:
                        result = app["apriltag_worker"].latest_result()
                        visible_tag_ids = []
                        now = time.monotonic()
                        frame_time = getattr(result, "frame_time", None)

                        if (
                            result is not None
                            and not getattr(result, "error", None)
                            and isinstance(frame_time, (int, float))
                            and not isinstance(frame_time, bool)
                            and math.isfinite(frame_time)
                            and frame_time > search_started_at
                        ):
                            age = now - float(frame_time)

                            if -MAX_FUTURE_SKEW_S <= age <= MAX_FRAME_AGE_S:
                                tags = getattr(result, "tags", ())

                                if isinstance(tags, (tuple, list)):
                                    visible_tag_ids = [
                                        tag.tag_id for tag in tags
                                        if (
                                            isinstance(
                                                getattr(tag, "tag_id", None),
                                                int,
                                            )
                                            and not isinstance(tag.tag_id, bool)
                                            and tag.tag_id >= 0
                                            and getattr(tag, "hamming", None) == 0
                                        )
                                    ]

                                if (
                                    not visible_tag_ids
                                    and getattr(result, "detected", False)
                                    and isinstance(
                                        getattr(result, "tag_id", None), int
                                    )
                                    and not isinstance(result.tag_id, bool)
                                    and result.tag_id >= 0
                                    and getattr(result, "hamming", None) == 0
                                ):
                                    visible_tag_ids = [result.tag_id]

                        intent = search.update(
                            coordinator,
                            report,
                            visible_tag_ids=visible_tag_ids,
                            now=now,
                        )

                        if intent.state == "fault":
                            log.error(
                                "MISSION SEARCH fault: %s", intent.reason
                            )
                        elif intent.state == "approaching":
                            log.info(
                                "MISSION SEARCH found tag %s; "
                                "robot remains stopped",
                                intent.target_id,
                            )

            await asyncio.sleep(IMU_POLL_INTERVAL_S)

    except asyncio.CancelledError:
        raise


async def _apriltag_loop(app: web.Application) -> None:
    worker = app["apriltag_worker"]
    grabber = get_grabber()

    try:
        while True:
            frame, frame_time = grabber.get_frame_with_timestamp()

            if frame is not None:
                worker.submit_frame(frame, frame_time)

            await asyncio.to_thread(_mission_tick, app)
            await asyncio.sleep(0.1)
    except asyncio.CancelledError:
        raise



async def on_startup(app: web.Application) -> None:
    app["imu_session"] = ClientSession(
        timeout=ClientTimeout(total=IMU_TIMEOUT_S)
    )
    log.info("Starting subsystems ...")
    get_grabber()   # starts camera capture thread
    get_servos()    # centres servos

    app["apriltag_worker"] = AprilTagWorker()
    app["apriltag_worker"].start()
    app["apriltag_task"] = asyncio.create_task(
        _apriltag_loop(app)
    )
    app["mission_imu_task"] = asyncio.create_task(
        _mission_imu_loop(app)
    )
    app["scan_runner"] = ScanRunner(
        get_servos(),
        app["apriltag_worker"].latest_result,
        estop_is_active,
        motion_lock=_motion_lock,
    )
    _set_scan_runner(app["scan_runner"])
    get_client()    # connects to RPi TCP server
    log.info("All subsystems ready.")


async def on_shutdown(app: web.Application) -> None:
    global _estop_active
    scan_runner = app.get("scan_runner")
    with _motion_lock:
        with _estop_lock:
            _estop_active = True

        # Attempt the Pi hardware stop before scan or servo cleanup.
        try:
            shutdown_pi_acknowledged = bool(get_client().estop())
        except Exception:
            shutdown_pi_acknowledged = False
            log.exception("Shutdown Pi E-stop command failed")

        if not shutdown_pi_acknowledged:
            log.critical(
                "SHUTDOWN: Pi did not acknowledge hardware E-stop; "
                "robot stop is unconfirmed"
            )

        if scan_runner is not None:
            try:
                scan_runner.estop()
            except Exception:
                log.exception("Shutdown: failed to abort scan")

        try:
            get_servos().hold()
        except Exception:
            log.exception("Shutdown: failed to hold servos")

    scan_stopped = True
    if scan_runner is not None:
        scan_stopped = scan_runner.shutdown()
        if not scan_stopped:
            log.critical(
                "Scan thread did not stop; leaving servo driver open "
                "to avoid concurrent hardware access."
            )
    for task_name in ("mission_imu_task", "apriltag_task"):
        task = app.get(task_name)
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    imu_session = app.get("imu_session")
    if imu_session is not None and not imu_session.closed:
        await imu_session.close()

    apriltag_worker = app.get("apriltag_worker")
    if apriltag_worker is not None:
        apriltag_worker.stop()

    log.info("Shutting down ...")
    # Close all peer connections
    coros = [pc.close() for pc in pcs]
    await asyncio.gather(*coros)
    pcs.clear()
    shutdown_client()
    if scan_stopped:
        servo_stopped = shutdown_servos(center=False)
        if not servo_stopped:
            log.critical(
                "Servo slew thread did not stop; PCA driver left open "
                "to avoid concurrent hardware access."
            )
    shutdown_grabber()
    log.info("Shutdown complete.")


# ----------------------------------------------
# Main
# ----------------------------------------------
def main() -> None:
    app = web.Application()
    app.router.add_get("/",       ui_handler)

    app.router.add_post("/offer",  offer_handler)
    app.router.add_get("/status",  status_handler)
    app.router.add_get("/imu",     imu_handler)
    app.router.add_get("/snapshot", snapshot_handler)
    app.router.add_get("/stream",  stream_handler)
    app.router.add_post("/scan/start", scan_start_handler)
    app.router.add_post("/scan/stop",  scan_stop_handler)
    app.router.add_get("/scan/status", scan_status_handler)
    app.router.add_static("/ui/",  UI_DIR)
    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)

    # Graceful SIGINT / SIGTERM
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    runner = web.AppRunner(app)
    loop.run_until_complete(runner.setup())
    site = web.TCPSite(runner, HTTP_HOST, HTTP_PORT)
    loop.run_until_complete(site.start())
    log.info("WebRTC server listening on http://%s:%d", HTTP_HOST, HTTP_PORT)
    log.info("Offer endpoint: POST http://192.168.4.90:%d/offer", HTTP_PORT)

    def _stop(sig, _):
        log.info("Signal %d received - stopping.", sig)
        loop.call_soon_threadsafe(loop.stop)

    signal.signal(signal.SIGINT,  _stop)
    signal.signal(signal.SIGTERM, _stop)

    try:
        loop.run_forever()
    finally:
        loop.run_until_complete(runner.cleanup())
        loop.close()


if __name__ == "__main__":
    main()
