"""Persistent local notification requests and explicit approval decisions."""

from __future__ import annotations

import fcntl
import math
import secrets
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from .records import Records, stable_id
from .schema import ValidationError

Action = Literal["allow", "hold", "escalate"]


@dataclass(frozen=True)
class ApprovalDecision:
    action: Action
    reason: str
    rule: str
    actor: str


class Approvals:
    def __init__(self, path: str | Path, *, now=lambda: datetime.now(UTC),
                 sample=secrets.SystemRandom().random, audit_rate=0.1):
        if not 0 <= audit_rate <= 1:
            raise ValidationError("audit rate must be between zero and one")
        self.store = Records(path)
        self.now = now
        self.sample = sample
        self.audit_rate = audit_rate

    @contextmanager
    def _lock(self):
        path = self.store.path.with_name(f"{self.store.path.name}.approvals.lock")
        with path.open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def request(self, request_id, *, scope, reason, rule, actor, ttl_seconds=None,
                explicit=True):
        if not all(isinstance(item, str) and item for item in
                   (request_id, scope, reason, rule, actor)):
            raise ValidationError("request requires scope, reason, rule, and actor")
        if ttl_seconds is not None and (not math.isfinite(ttl_seconds) or ttl_seconds <= 0):
            raise ValidationError("approval TTL must be positive and finite")
        identity = {"scope": scope, "reason": reason, "rule": rule, "actor": actor,
                    "ttl_seconds": ttl_seconds, "explicit": explicit}
        existing = self.store.get(stable_id("request", request_id))
        if existing is None:
            payload = {**identity, "created": self.now().isoformat(), "request_id": request_id}
            try:
                self.store.add("request", request_id, payload)
                return request_id
            except ValidationError:
                existing = self.store.get(stable_id("request", request_id))
        if existing and all(existing[key] == value for key, value in identity.items()):
            return request_id
        raise ValidationError("approval request disagrees with replay")

    def requests(self):
        """Expose the persisted local notification inbox."""
        return tuple(value for _, value in self.store.items("request"))

    def summarize_pending(self) -> list[dict[str, object]]:
        """Return unanswered, unexpired requests in creation order."""
        now = self.now()
        pending = [request for request in self.requests()
                   if self.store.get(stable_id("response", request["request_id"])) is None
                   and not self._expired(request, now)]
        return sorted(pending, key=lambda request: datetime.fromisoformat(request["created"]))

    def preference(self, *, scope, action: Action, rule, actor):
        if action not in {"allow", "hold", "escalate"} or not all((scope, rule, actor)):
            raise ValidationError("invalid approval preference")
        value = {"scope": scope, "action": action, "rule": rule, "actor": actor,
                 "at": self.now().isoformat()}
        return self.store.add("preference", value, value)

    def _request(self, request_id):
        request = self.store.get(stable_id("request", request_id))
        if request is None:
            raise ValidationError(f"unknown approval request: {request_id}")
        return request

    @staticmethod
    def _expired(request, now):
        ttl = request["ttl_seconds"]
        return ttl is not None and (now - datetime.fromisoformat(request["created"])).total_seconds() >= ttl

    def respond(self, request_id, *, allow: bool, actor: str):
        if type(allow) is not bool or not actor:
            raise ValidationError("response requires an explicit user decision and actor")
        with self._lock():
            request = self._request(request_id)
            existing = self.store.get(stable_id("response", request_id))
            if existing and existing["allow"] == allow and existing["actor"] == actor:
                return stable_id("response", request_id)
            now = self.now()
            if self._expired(request, now):
                raise ValidationError("approval request has expired")
            value = {"request_id": request_id, "allow": allow, "actor": actor,
                     "rule": request["rule"], "at": now.isoformat()}
            return self.store.add("response", request_id, value)

    def decide(self, request_id) -> ApprovalDecision:
        with self._lock():
            return self._decide(request_id)

    def _decide(self, request_id) -> ApprovalDecision:
        request = self._request(request_id)
        response = self.store.get(stable_id("response", request_id))
        if response is not None:
            return ApprovalDecision(
                "allow" if response["allow"] else "hold",
                "authorized" if response["allow"] else "denied",
                response["rule"], response["actor"],
            )
        if self._expired(request, self.now()):
            return ApprovalDecision("hold", "expired", request["rule"], request["actor"])
        audit = self.store.get(stable_id("audit", request_id))
        if audit is not None:
            return ApprovalDecision(audit["action"], "preference", audit["rule"], audit["actor"])
        matching = [(datetime.fromisoformat(item["at"]), key, item)
                    for key, item in self.store.items("preference")
                    if item["scope"] == request["scope"]]
        if matching:
            _, _, selected = max(matching)
            if selected["action"] == "allow" and not request["explicit"]:
                value = {**selected, "request_id": request_id, "sampled": self.sample() < self.audit_rate}
                self.store.add("audit", request_id, value)
                return ApprovalDecision("allow", "preference", selected["rule"], selected["actor"])
            if selected["action"] != "allow":
                return ApprovalDecision(selected["action"], "preference", selected["rule"],
                                        selected["actor"])
        return ApprovalDecision("hold", "pending", request["rule"], request["actor"])
