"""Stream Codex stdout to the attempt log and normalize supervisor events."""

import json
import subprocess
import sys
from pathlib import Path

_TOOL_NAMES = {
    "command_execution": "command",
    "file_change": "apply_patch",
    "mcp_tool_call": "mcp",
    "web_search": "web_search",
    "collab_tool_call": "collab",
}
_SIGNALS = ("boundary", "blocked_contract_mismatch", "plan_deviation")
_USAGE_FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")


def _object(line):
    try:
        value = json.loads(line)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _normalize(event, directory):
    if event.get("event") in _SIGNALS:
        yield event
        return
    kind = event.get("type")
    if kind == "turn.failed":
        error = event.get("error")
        message = error.get("message") if isinstance(error, dict) else None
        reason = message if isinstance(message, str) else "Codex turn failed"
        yield {"event": "failure", "reason": reason}
        return
    item = event.get("item")
    if kind in ("item.started", "item.completed") and isinstance(item, dict):
        item_type = item.get("type")
        name = _TOOL_NAMES.get(item_type) if isinstance(item_type, str) else None
        tool_id = item.get("id")
        if name and isinstance(tool_id, str):
            yield {"event": "tool_start" if kind == "item.started" else "tool_end",
                   "tool_id": tool_id, "tool": name}
        elif kind == "item.completed" and item_type == "agent_message":
            message = item.get("text")
            if isinstance(message, str):
                decoder = json.JSONDecoder()
                for index, char in enumerate(message):
                    if char != "{":
                        continue
                    try:
                        report, _ = decoder.raw_decode(message, index)
                    except (ValueError, RecursionError):
                        continue
                    if isinstance(report, dict) and report.get("event") in _SIGNALS:
                        yield report
    if kind == "turn.completed" and isinstance(usage := event.get("usage"), dict):
        tokens = {key: usage[key] for key in _USAGE_FIELDS
                  if key in usage and type(usage[key]) is int and usage[key] >= 0}
        if tokens:
            pending = directory / "usage.tmp"
            pending.write_text(json.dumps(tokens) + "\n", encoding="utf-8")
            pending.replace(directory / "usage.json")


def main():
    directory = Path(sys.argv[1])
    try:
        with ((directory / "codex_events.jsonl").open("ab", buffering=0) as raw,
              subprocess.Popen(sys.argv[2:], stdout=subprocess.PIPE) as cli):
            failed = False
            for line in cli.stdout:
                raw.write(line)
                event = _object(line)
                failed |= event.get("type") == "turn.failed"
                events = tuple(_normalize(event, directory))
                # Every Codex line counts as activity, even without a tool event.
                for event in events or ({"event": "heartbeat"},):
                    print(json.dumps(event), flush=True)
            code = cli.wait()
            if code < 0:
                return 128 - code
            return code or int(failed)
    except (OSError, ValueError) as exc:
        print(json.dumps({"event": "failure", "reason": str(exc)}), flush=True)
        return 127


if __name__ == "__main__":
    sys.exit(main())
