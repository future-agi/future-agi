"""Read the last stage and the trailing event lines in a single guest scan."""

import base64
import os
import stat
import sys
from collections import deque


def event_window(stream, tail_limit, stage_limit):
    """Return the latest stage line and the complete lines in the trailing window."""
    recent: deque[bytes] = deque()
    size = 0
    stage = b""
    continuation = False
    while part := stream.readline(stage_limit + 1):
        if not continuation and len(part) <= stage_limit:
            if b"harness.stage.started" in part:
                stage = part.rstrip(b"\n")
        continuation = not part.endswith(b"\n")
        recent.append(part)
        size += len(part)
        # Keep one extra byte to tell if the first line starts at the boundary.
        while size - len(recent[0]) >= tail_limit + 1:
            size -= len(recent.popleft())
    tail = b"".join(recent)
    if len(tail) > tail_limit:
        tail = tail[-tail_limit - 1 :].partition(b"\n")[2]
    return stage, tail


if __name__ == "__main__":
    path, tail_bytes, stage_bytes = sys.argv[1:]
    # Do not block opening a FIFO if the path changed since the metadata probe.
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as events:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            sys.exit(2)
        stage, tail = event_window(events, int(tail_bytes), int(stage_bytes))
    sys.stdout.write(base64.b64encode(stage + b"\n" + tail).decode("ascii") + "\n")
