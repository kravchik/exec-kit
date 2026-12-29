#!/usr/bin/env python3
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


def main(argv: list[str]) -> int:
    mode = argv[0]
    if mode == "observe":
        print(
            json.dumps(
                {
                    "args": argv[1:],
                    "cwd": str(Path.cwd()),
                    "value": os.getenv("RUN_COMMAND_FIXTURE"),
                    "inherited": os.getenv("RUN_COMMAND_INHERITED"),
                    "removedPresent": "RUN_COMMAND_REMOVED" in os.environ,
                },
                sort_keys=True,
            )
        )
        print("fixture-stderr", file=sys.stderr)
        return 7
    if mode == "success":
        print("fixture-success-stdout")
        print("fixture-success-stderr", file=sys.stderr)
        return 0
    if mode == "no-newline":
        sys.stdout.write("fixture-no-newline-stdout")
        sys.stdout.flush()
        sys.stderr.write("fixture-no-newline-stderr")
        sys.stderr.flush()
        return 0
    if mode == "sleep":
        print("fixture-sleeping", flush=True)
        time.sleep(30)
        return 0
    if mode == "ignore-term":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        print("fixture-ignoring-term", flush=True)
        time.sleep(30)
        return 0
    if mode in {"leak", "tree"}:
        child = subprocess.Popen(
            [sys.executable, __file__, "sleep"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if mode == "tree":
            Path(argv[1]).write_text(f"{os.getpid()} {child.pid}\n", encoding="ascii")
            return child.wait()
        print(child.pid, flush=True)
        return 0
    if mode == "output":
        size = int(argv[1])
        sys.stdout.buffer.write(b"x" * size)
        sys.stdout.buffer.flush()
        time.sleep(1)
        return 0
    if mode == "signal":
        os.kill(os.getpid(), signal.SIGTERM)
        return 0
    raise ValueError(f"unknown fixture mode: {mode}")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
