"""Crash-recoverable snapshots and a per-run append-only event journal."""

from __future__ import annotations

import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import fcntl

from .schema import RunState, Scalar, TelemetryRecord, ValidationError


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class StateStore:
    """One run per snapshot/log pair. Writers cooperate via an advisory lock."""

    def __init__(self, state_path: str | Path):
        self.state_path = Path(state_path).resolve()
        self.event_path = self.state_path.with_name(f"{self.state_path.name}.events.jsonl")
        self.lock_path = self.state_path.with_name(f"{self.state_path.name}.lock")

    @contextmanager
    def _lock(self, *, shared: bool = False):
        if not shared:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            lock = self.lock_path.open("rb" if shared else "a+b")
        except FileNotFoundError:
            if not shared:
                raise
            yield
            return
        with lock:
            fcntl.flock(lock, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
            yield

    def _write_snapshot(self, state: RunState) -> None:
        fd, temp_name = tempfile.mkstemp(dir=self.state_path.parent, prefix=".state-")
        temp = Path(temp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(state.to_json() + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            temp.replace(self.state_path)
            _sync_directory(self.state_path.parent)
        finally:
            temp.unlink(missing_ok=True)

    def initialize(self, state: RunState) -> RunState:
        """Create a new run at sequence zero."""
        if state.event_sequence != 0:
            raise ValidationError("initial state must start at sequence zero")
        with self._lock():
            if self.state_path.exists() or self.event_path.exists():
                raise FileExistsError(self.state_path)
            self._write_snapshot(state)
        return state

    def events(self) -> Iterator[TelemetryRecord]:
        """Read committed records, ignoring an incomplete final line."""
        with self._lock(shared=True):
            committed = tuple(self._events())
        return iter(committed)

    def _events(self) -> Iterator[TelemetryRecord]:
        try:
            stream = self.event_path.open("rb")
        except FileNotFoundError:
            return
        with stream:
            run_id = None
            for sequence, line in enumerate(stream, start=1):
                if not line.endswith(b"\n"):
                    break
                record = TelemetryRecord.from_json(line.decode("utf-8"))
                if sequence == 1:
                    run_id = record.run_id
                if record.sequence != sequence or record.run_id != run_id or record.state_after is None:
                    raise ValidationError(f"invalid journal record at sequence {sequence}")
                yield record

    @staticmethod
    def _identity(state: RunState):
        return state.run_id, state.goal_id, state.unit_statuses.keys()

    def _read_current(self) -> tuple[RunState, RunState | None]:
        snapshot = (RunState.from_json(self.state_path.read_text(encoding="utf-8"))
                    if self.state_path.exists() else None)
        current = snapshot
        last_sequence = 0
        for event in self._events():
            state = event.state_after
            assert state is not None  # _events() validates journal entries.
            if current is not None and self._identity(state) != self._identity(current):
                raise ValidationError("journal state belongs to a different run or plan")
            if snapshot is not None and event.sequence == snapshot.event_sequence and state != snapshot:
                raise ValidationError("snapshot disagrees with its journal record")
            current = state
            last_sequence = event.sequence
        if current is None:
            raise FileNotFoundError(self.state_path)
        if snapshot is not None and snapshot.event_sequence > last_sequence:
            raise ValidationError("snapshot is ahead of the durable journal")
        return current, snapshot

    def inspect(self) -> RunState:
        """Read the latest state without creating or repairing any files."""
        with self._lock(shared=True):
            return self._read_current()[0]

    def _discard_partial_tail(self) -> None:
        try:
            stream = self.event_path.open("r+b")
        except FileNotFoundError:
            return
        with stream:
            end = stream.seek(0, os.SEEK_END)
            offset = end
            while offset:
                start = max(0, offset - 8192)
                stream.seek(start)
                last_newline = stream.read(offset - start).rfind(b"\n")
                if last_newline >= 0:
                    offset = start + last_newline + 1
                    break
                offset = start
            if offset != end:
                stream.truncate(offset)
                os.fsync(stream.fileno())

    def resume(self) -> RunState:
        """Replay durable events and repair the snapshot and any torn log tail."""
        with self._lock():
            current, snapshot = self._read_current()
            self._discard_partial_tail()
            if current != snapshot:
                self._write_snapshot(current)
            return current

    def record(
        self,
        state: RunState,
        event: str,
        *,
        unit_id: str | None = None,
        data: dict[str, Scalar] | None = None,
    ) -> RunState:
        """Commit a proposed state carrying the caller's last observed sequence."""
        with self._lock():
            current, _ = self._read_current()
            if self._identity(current) != self._identity(state):
                raise ValidationError("state belongs to a different run or plan")
            if current.event_sequence != state.event_sequence:
                raise ValidationError("stale state sequence; reload before retrying")
            updated = replace(state, event_sequence=state.event_sequence + 1)
            record = TelemetryRecord(
                updated.run_id, updated.event_sequence, datetime.now(UTC).isoformat(),
                event, unit_id, {} if data is None else data, updated,
            )
            self._discard_partial_tail()
            payload = (record.to_json() + "\n").encode("utf-8")
            with self.event_path.open("ab") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            _sync_directory(self.event_path.parent)
            self._write_snapshot(updated)
            return updated
