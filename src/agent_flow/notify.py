"""Export pending approval requests to a local Markdown queue."""

from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
import subprocess
import tempfile
from pathlib import Path

from .approvals import Approvals


def format_approval_entry(record: dict[str, object], run_dir: Path) -> str:
    """Format one approval and executable response commands as a Markdown bullet."""
    approval_id = str(record["approval_id"])
    default = record.get("default_choice")
    fields = (f"approval_id: {json.dumps(approval_id, ensure_ascii=True)}; "
              f"kind: {json.dumps(str(record['kind']), ensure_ascii=True)}; "
              f"prompt: {json.dumps(str(record['prompt']), ensure_ascii=True)}; "
              f"default_choice: {json.dumps(str(default), ensure_ascii=True) if default is not None else 'none'}")
    commands = []
    for decision in ("allow", "deny"):
        command = shlex.join(["agent-flow", "approve", str(run_dir), approval_id,
                              f"--{decision}", "--actor", "user"])
        runs = re.findall(r"`+", command)
        delimiter = "`" * (max((len(run) for run in runs), default=0) + 1)
        commands.append(f"{decision}: {delimiter}{command}{delimiter}")
    return f"- {fields}; {'; '.join(commands)}"


def _exported_ids(content: str) -> set[str]:
    ids = set()
    prefix = "- approval_id: "
    for line in content.splitlines():
        if line.startswith(prefix):
            try:
                value, end = json.JSONDecoder().raw_decode(line[len(prefix):])
            except ValueError:
                continue
            if isinstance(value, str) and line[len(prefix) + end:].startswith("; "):
                ids.add(value)
    return ids


def export_pending_approvals(run_dir: Path, queue_file: Path, *, notify_cmd=None) -> dict[str, object]:
    """Append unanswered requests, serialized across cooperating exporters."""
    run_dir, queue_file = Path(run_dir), Path(queue_file)
    queue_file.parent.mkdir(parents=True, exist_ok=True)
    lock_path = queue_file.with_name(queue_file.name + ".lock")
    with lock_path.open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        pending = (Approvals(run_dir / "approvals.sqlite").summarize_pending()
                   if (run_dir / "approvals.sqlite").exists() else [])
        content = (queue_file.read_text(encoding="utf-8") if queue_file.exists()
                   else "# Pending Agent-Flow Approvals\n")
        ids = _exported_ids(content)
        entries = []
        exported = []
        for request in pending:
            approval_id = str(request["request_id"])
            if approval_id in ids:
                continue
            entries.append(format_approval_entry({"approval_id": approval_id,
                                                  "kind": request["scope"],
                                                  "prompt": request["reason"]}, run_dir))
            exported.append({"approval_id": approval_id, "kind": request["scope"],
                             "prompt": request["reason"]})
            ids.add(approval_id)
        if entries:
            if content and not content.endswith("\n"):
                content += "\n"
            content += "\n".join(entries) + "\n"
        if entries or not queue_file.exists():
            temp_name = None
            try:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=queue_file.parent,
                                                 prefix=f".{queue_file.name}.", delete=False) as temp:
                    temp_name = temp.name
                    temp.write(content)
                os.replace(temp_name, queue_file)
            finally:
                if temp_name is not None and os.path.exists(temp_name):
                    os.unlink(temp_name)
    result = {"pending_count": len(pending), "exported_count": len(entries),
              "skipped_count": len(pending) - len(entries), "queue_file": str(queue_file)}
    if notify_cmd is not None:
        notification = {"status": "skipped"}
        if exported:
            try:
                args = shlex.split(notify_cmd)
                if not args:
                    raise ValueError("notification command is empty")
                completed = subprocess.run(args, input=json.dumps({"approvals": exported}),
                                           text=True, capture_output=True, timeout=10,
                                           check=False)
                notification = {"status": "success" if completed.returncode == 0 else "nonzero_exit",
                                "returncode": completed.returncode}
            except subprocess.TimeoutExpired:
                notification = {"status": "timeout"}
            except (OSError, ValueError, TypeError) as exc:
                notification = {"status": "error", "error": str(exc)}
        result["notification"] = notification
    return result
