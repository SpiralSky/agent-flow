"""Local worker supervisor. Invoked by the default process adapter."""

import json
import os
import resource
import selectors
import signal
import subprocess
import sys
import time
from pathlib import Path


def atomic_json(path, value):
    temp = path.with_suffix(".tmp")
    with temp.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)
    directory = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def identity(pid):
    """Use the boot ID and process start ticks to guard against PID reuse."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return [Path("/proc/sys/kernel/random/boot_id").read_text().strip(), fields[19], fields[0]]
    except (OSError, IndexError):
        return None


def timeout_reason(when, started, last, tools, limits):
    if when - started >= limits["eta"]:
        return "ETA deadline exceeded"
    if when - last >= limits["heartbeat"]:
        return "heartbeat timeout"
    expired = sorted(name for began, name in tools.values() if when - began >= limits["tool"])
    return f"tool timeout: {expired[0]}" if expired else None


def track_tool(tools, when, event):
    key = event.get("tool_id")
    if isinstance(key, str):
        if event.get("event") == "tool_start":
            tools.setdefault(key, (when, str(event.get("tool") or key)))
        elif event.get("event") == "tool_end":
            tools.pop(key, None)


def finish(directory, code, *, error=None):
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    atomic_json(directory / "result.json", {
        "code": code, "finished": time.monotonic(), "error": error,
        "peak_rss_kib": usage.ru_maxrss, "cpu_seconds": usage.ru_utime + usage.ru_stime,
    })
    # Also terminate descendants which kept running after the worker exited.
    os.killpg(os.getpid(), signal.SIGKILL)


def supervise(directory, child, log, started, limits):
    last = started
    tools = {}
    remainder = b""
    pending = ""
    with selectors.DefaultSelector() as selector:
        selector.register(child.stdout, selectors.EVENT_READ)
        while True:
            now = time.monotonic()
            reason = timeout_reason(now, started, last, tools, limits)
            if reason:
                finish(directory, 124, error=reason)
            if not selector.get_map():
                code = child.poll()
                if code is not None:
                    finish(directory, code)
                time.sleep(0.02)
                continue
            if not selector.select(0.02):
                continue
            chunk = os.read(child.stdout.fileno(), 65536)
            if chunk:
                lines = (remainder + chunk).split(b"\n")
                remainder = lines.pop()
                # Retain bounded in-progress output from a worker that logs
                # arbitrary bytes without breaking lines.
                if len(remainder) > 65536:
                    lines.append(remainder)
                    remainder = b""
            else:
                selector.unregister(child.stdout)
                lines = [remainder] if remainder else []
            for line in lines:
                last = time.monotonic()
                content = line.decode("utf-8", errors="replace").strip()
                log.write(json.dumps([last, content]) + "\n")
                multiline = bool(pending)
                if pending:
                    pending += "\n" + content
                elif content.startswith("{"):
                    pending = content
                else:
                    continue
                try:
                    event = json.loads(pending)
                except ValueError:
                    if len(pending) > 65536:
                        pending = ""
                    continue
                pending = ""
                if multiline:
                    log.write(json.dumps([last, json.dumps(event)]) + "\n")
                if not isinstance(event, dict):
                    continue
                track_tool(tools, last, event)
                if event.get("event") in ("boundary", "blocked_contract_mismatch"):
                    log.flush()
                    os.fsync(log.fileno())
                    os.killpg(os.getpid(), signal.SIGKILL)


def main():
    directory = Path(sys.argv[1])
    inherited_lock = int(sys.argv[2])
    limits = json.loads((directory / "timeouts.json").read_text(encoding="utf-8"))
    started = time.monotonic()
    pid = os.getpid()
    process_identity = identity(pid)
    if process_identity is None:
        os.close(inherited_lock)
        return
    try:
        atomic_json(directory / "process.json",
                    {"pid": pid, "identity": process_identity[:2], "started": started})
    finally:
        os.close(inherited_lock)
    try:
        with ((directory / "prompt.txt").open("rb") as prompt,
              (directory / "worker.log").open("a", encoding="utf-8", buffering=1) as log):
            child = subprocess.Popen(sys.argv[3:], stdin=prompt, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT)
            supervise(directory, child, log, started, limits)
    except (OSError, ValueError) as exc:
        finish(directory, 127, error=str(exc))


if __name__ == "__main__":
    main()
