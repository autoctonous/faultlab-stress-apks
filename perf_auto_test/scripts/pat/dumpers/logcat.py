"""Bounded, PID-scoped logcat snapshots for performance incidents.

Read existing buffers without clearing them. Never fall back to device-wide
logs: a failure to filter by PID must not expose unrelated application logs.
"""

from pathlib import Path
from typing import Dict

from ..adb import Adb, AdbError
from ..utils import utc_now_iso

MAX_LOG_BYTES = 256 * 1024
MAX_LOG_LINES = 500


def capture(adb: Adb, pid: int, path: Path) -> Dict:
    captured_at = utc_now_iso()
    evidence = {
        "logcat_file": None,
        "logcat_status": "failed",
        "logcat_error": None,
        "logcat_captured_at": captured_at,
        "logcat_truncated": False,
    }
    try:
        result = adb.shell(
            f"logcat -d -v threadtime --pid={int(pid)} "
            f"-b main -b system -b crash -t {MAX_LOG_LINES}",
            check=False, timeout=8.0, retries=0,
        )
        if result.returncode != 0:
            evidence["logcat_error"] = f"logcat rc={result.returncode}"
            return evidence
        raw = (result.stdout or "").encode("utf-8")
        truncated = len(raw) > MAX_LOG_BYTES
        # Keep the most recent complete UTF-8 suffix within a fixed size budget.
        body = raw[-MAX_LOG_BYTES:].decode("utf-8", errors="replace")
        has_records = any(
            line.strip() and not line.startswith("---------")
            for line in body.splitlines()
        )
        status = "ok" if has_records else "empty"
        header = (
            f"# perf_auto_test incident logcat · pid={pid}\n"
            f"# captured_at={captured_at} UTC · buffered snapshot\n"
            f"# status={status} · max_lines={MAX_LOG_LINES} · truncated={truncated}\n"
        )
        path.write_text(header + body, encoding="utf-8")
        evidence.update(logcat_file=path.name, logcat_status=status,
                        logcat_truncated=truncated)
    except (AdbError, OSError) as exc:
        evidence["logcat_error"] = f"logcat capture failed: {type(exc).__name__}"
    return evidence
