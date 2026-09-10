#!/usr/bin/env python3
"""使用隔离的源代码副本构建本地 wheel。

PEP 517 后端可能会在传入的源目录中创建 ``build/``。本包装程序把这些文件
限制在运行输出物目录中，从而保持仓库验收快照不变。
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional


def _ignore_names(directory: str, names: list[str]) -> set[str]:
    del directory
    ignored: set[str] = set()
    for name in names:
        if name in {"build", "dist", "reports", "__pycache__", ".pytest_cache"}:
            ignored.add(name)
        elif name.endswith((".egg-info", ".pyc", ".pyo")):
            ignored.add(name)
    return ignored


def build(source: Path, wheel_dir: Path) -> int:
    source = source.expanduser().resolve()
    wheel_dir = wheel_dir.expanduser().resolve()
    if not (source / "pyproject.toml").is_file():
        raise ValueError("source has no pyproject.toml: %s" % source)
    wheel_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix="wheel-source-", dir=str(wheel_dir.parent)
    ) as raw:
        stage = Path(raw) / source.name
        shutil.copytree(source, stage, ignore=_ignore_names)
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "wheel",
                str(stage),
                "--no-deps",
                "--no-build-isolation",
                "--wheel-dir",
                str(wheel_dir),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            check=False,
        )
    print(result.stdout, end="")
    return result.returncode


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="在不修改源目录的情况下构建 wheel"
    )
    parser.add_argument("--source", required=True)
    parser.add_argument("--wheel-dir", required=True)
    args = parser.parse_args(argv)
    try:
        return build(Path(args.source), Path(args.wheel_dir))
    except (OSError, ValueError) as exc:
        print("isolated wheel build error: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
