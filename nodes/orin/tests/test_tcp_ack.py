#!/usr/bin/env python3
"""Hardware-independent tests for Pi command acknowledgements."""

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tcp_client import DriveClient


def client_with_response(response):
    client = DriveClient.__new__(DriveClient)
    client._send_recv = lambda _obj: response
    return client


def test_acknowledged_command():
    assert client_with_response({"status": "ok"})._send({"cmd": "stop"})
    print("PASS: acknowledged command returns True")


def test_rejected_command():
    assert not client_with_response({"status": "error"})._send({"cmd": "stop"})
    print("PASS: rejected command returns False")


def test_missing_response():
    assert not client_with_response(None)._send({"cmd": "estop"})
    print("PASS: missing response returns False")


def test_rate_limited_drive_is_not_acknowledged():
    client = DriveClient.__new__(DriveClient)
    client._last_send = time.monotonic()
    client._send = lambda _obj: (_ for _ in ()).throw(
        AssertionError("rate-limited command must not be sent")
    )
    assert not client.drive(throttle=0.2, steering=0.0)
    print("PASS: rate-limited drive is not reported as acknowledged")


if __name__ == "__main__":
    test_acknowledged_command()
    test_rejected_command()
    test_missing_response()
    test_rate_limited_drive_is_not_acknowledged()
