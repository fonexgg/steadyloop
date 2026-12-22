#!/usr/bin/env python3
"""Bridge a CLI that reads a prompt on stdin and emits exactly one JSON report."""

import json
import os
from pathlib import Path
import subprocess
import sys

from install import write_file


def main():
    if len(sys.argv) < 2:
        print("Usage: stdio_adapter.py AGENT_EXECUTABLE [ARG ...]", file=sys.stderr)
        return 2
    destination = Path(os.environ["LOOP_REPORT"])
    child = subprocess.Popen(sys.argv[1:], stdin=sys.stdin.buffer, stdout=subprocess.PIPE)
    try:
        raw = child.stdout.read(131073)
        if len(raw) > 131072:
            raise ValueError("agent stdout exceeds 128 KiB; configure JSON-only output or a native report file")
        code = child.wait()
        if code:
            return code
        value = json.loads(raw.decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("agent stdout must be one JSON object")
        write_file(destination, raw)
        return 0
    except (ValueError, OSError) as error:
        print(f"Agent adapter: {error}", file=sys.stderr)
        return 2
    finally:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        child.stdout.close()


if __name__ == "__main__":
    sys.exit(main())
