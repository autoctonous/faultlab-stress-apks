"""Real-device fixtures for the Fault Lab performance test matrix."""

from __future__ import annotations

import json
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import pytest

FAULT_PACKAGE = "com.example.faultlab"
FAULT_RECEIVER = f"{FAULT_PACKAGE}/.FaultReceiver"
TRIGGER_ACTION = f"{FAULT_PACKAGE}.TRIGGER"
RESET_ACTION = f"{FAULT_PACKAGE}.RESET"


def pytest_addoption(parser):
    parser.addoption("--device", default=None, help="ADB serial for perf device tests")
    parser.addoption("--fault-apk", default=None, help="Fault Lab debug APK path")


@dataclass
class Device:
    serial: str

    def adb(self, *args: str, timeout: float = 60.0) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["adb", "-s", self.serial, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def shell(self, *args: str, timeout: float = 60.0) -> subprocess.CompletedProcess:
        return self.adb("shell", *args, timeout=timeout)


@pytest.fixture(scope="session")
def device(request) -> Device:
    serial = request.config.getoption("--device")
    if not serial:
        pytest.skip("--device is required for perf device tests")
    result = subprocess.run(
        ["adb", "-s", serial, "get-state"], capture_output=True, text=True,
    )
    if result.returncode != 0 or result.stdout.strip() != "device":
        pytest.skip(f"device {serial} is not online")
    return Device(serial)


@pytest.fixture(scope="session")
def fault_lab(device: Device, request):
    apk_arg = request.config.getoption("--fault-apk")
    if not apk_arg or not Path(apk_arg).is_file():
        pytest.skip("--fault-apk must point to the Fault Lab debug APK")
    installed = device.adb("install", "-r", "-t", str(Path(apk_arg).resolve()), timeout=180)
    assert installed.returncode == 0, installed.stdout + installed.stderr
    device.shell("am", "force-stop", FAULT_PACKAGE)
    device.shell("pm", "clear", FAULT_PACKAGE)
    started = device.shell(
        "am", "start", "-W", "-n", f"{FAULT_PACKAGE}/.MainActivity", timeout=60,
    )
    assert started.returncode == 0, started.stdout + started.stderr
    reset(device)
    yield
    reset(device)
    device.shell("am", "force-stop", FAULT_PACKAGE)


@pytest.fixture(autouse=True)
def clean_loads(device: Device, fault_lab):
    reset(device)
    device.shell("am", "start", "-n", f"{FAULT_PACKAGE}/.MainActivity")
    yield
    reset(device)


def reset(device: Device) -> None:
    device.shell(
        "am", "broadcast", "-n", FAULT_RECEIVER, "-a", RESET_ACTION,
        timeout=90,
    )


def trigger(
    device: Device,
    fault: str,
    *,
    duration_sec: Optional[int] = None,
    size_mb: Optional[int] = None,
    workers: Optional[int] = None,
    rate_mb_s: Optional[int] = None,
) -> str:
    fault_id = f"{fault.lower()}-{uuid.uuid4().hex[:8]}"
    args = [
        "am", "broadcast", "-n", FAULT_RECEIVER, "-a", TRIGGER_ACTION,
        "--es", "fault", fault, "--es", "fault_id", fault_id,
    ]
    for name, value in (
        ("duration_sec", duration_sec),
        ("size_mb", size_mb),
        ("workers", workers),
        ("rate_mb_s", rate_mb_s),
    ):
        if value is not None:
            args.extend(("--ei", name, str(value)))
    result = device.shell(*args, timeout=90)
    assert result.returncode == 0, result.stdout + result.stderr
    return fault_id


def wait_json(path: Path, predicate, *, timeout: float = 30.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        try:
            last = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            time.sleep(0.25)
            continue
        if predicate(last):
            return last
        time.sleep(0.25)
    raise TimeoutError(f"timed out waiting for {path}; last={last}")
