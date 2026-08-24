"""Per-process storage I/O collector based on ``/proc/<pid>/io``.

``read_bytes``/``write_bytes`` are bytes that reached the storage layer, unlike
``rchar``/``wchar`` which also include cache-only and pseudo-file traffic.  The
collector keeps both counter families, but reports rates from the storage-byte
counters so the metric means the same thing across the CSV, alerts and report.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Dict, Optional

from ..adb import Adb, AdbError


@dataclass(frozen=True)
class IoSample:
    timestamp: float
    pid: int
    rchar: int
    wchar: int
    syscr: int
    syscw: int
    read_bytes: int
    write_bytes: int
    cancelled_write_bytes: int = 0


@dataclass(frozen=True)
class IoRate:
    timestamp: float
    pid: int
    read_mb_s: float
    write_mb_s: float
    total_mb_s: float
    read_ops_s: float
    write_ops_s: float


_REQUIRED = ("rchar", "wchar", "syscr", "syscw", "read_bytes", "write_bytes")


def parse_proc_io(
    text: str,
    *,
    pid: int = 0,
    timestamp: Optional[float] = None,
) -> Optional[IoSample]:
    """Parse ``/proc/<pid>/io`` into cumulative counters.

    Unknown future fields are ignored.  ``None`` means that a required field
    was absent or malformed, which lets the pool surface the sample as a data
    coverage failure instead of silently writing a misleading zero.
    """
    values: Dict[str, int] = {}
    for raw in text.splitlines():
        if ":" not in raw:
            continue
        key, value = raw.split(":", 1)
        key = key.strip()
        if key not in (*_REQUIRED, "cancelled_write_bytes"):
            continue
        try:
            parsed = int(value.strip())
        except ValueError:
            return None
        if parsed < 0 and key != "cancelled_write_bytes":
            return None
        values[key] = parsed
    if any(key not in values for key in _REQUIRED):
        return None
    return IoSample(
        timestamp=time.time() if timestamp is None else timestamp,
        pid=pid,
        rchar=values["rchar"],
        wchar=values["wchar"],
        syscr=values["syscr"],
        syscw=values["syscw"],
        read_bytes=values["read_bytes"],
        write_bytes=values["write_bytes"],
        cancelled_write_bytes=values.get("cancelled_write_bytes", 0),
    )


def sample(adb: Adb, pid: int, package: Optional[str] = None) -> Optional[IoSample]:
    """Capture one cumulative I/O snapshot, or ``None`` when inaccessible.

    Android normally makes ``/proc/<pid>/io`` owner-only.  ADB can read it on
    rooted/userdebug builds; for a debuggable application we transparently
    retry through ``run-as``.  Release apps on locked production devices are
    reported as I/O sample failures instead of emitting false zeroes.
    """
    try:
        result = adb.shell(f"cat /proc/{pid}/io 2>/dev/null", check=False, timeout=3.0)
    except AdbError:
        result = None
    if result is not None and result.returncode == 0 and result.stdout:
        return parse_proc_io(result.stdout, pid=pid)
    if not package:
        return None
    try:
        result = adb.shell(
            f"run-as {package} cat /proc/{pid}/io 2>/dev/null",
            check=False,
            timeout=3.0,
        )
    except AdbError:
        return None
    if result.returncode != 0 or not result.stdout:
        return None
    return parse_proc_io(result.stdout, pid=pid)


class IoRateCalculator:
    """Convert cumulative counters into per-second rates."""

    def __init__(self) -> None:
        self._prev: Optional[IoSample] = None

    def update(self, current: IoSample) -> Optional[IoRate]:
        previous = self._prev
        self._prev = current
        if previous is None or previous.pid != current.pid:
            return None
        elapsed = current.timestamp - previous.timestamp
        deltas = (
            current.read_bytes - previous.read_bytes,
            current.write_bytes - previous.write_bytes,
            current.syscr - previous.syscr,
            current.syscw - previous.syscw,
        )
        if elapsed <= 0 or any(value < 0 for value in deltas):
            return None
        read_mb_s = deltas[0] / elapsed / 1_048_576
        write_mb_s = deltas[1] / elapsed / 1_048_576
        return IoRate(
            timestamp=current.timestamp,
            pid=current.pid,
            read_mb_s=read_mb_s,
            write_mb_s=write_mb_s,
            total_mb_s=read_mb_s + write_mb_s,
            read_ops_s=deltas[2] / elapsed,
            write_ops_s=deltas[3] / elapsed,
        )

    def reset(self) -> None:
        self._prev = None
