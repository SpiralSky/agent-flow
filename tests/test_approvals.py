import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from agent_flow.approvals import Approvals
from agent_flow.schema import ValidationError


class ApprovalsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "approvals.sqlite"
        self.now = datetime(2026, 1, 1, tzinfo=UTC)
        self.approvals = Approvals(self.path, now=lambda: self.now, sample=lambda: 0.05)
        self.request = dict(scope="local", reason="needs consent", rule="R8", actor="worker")

    def test_pending_expired_denied_and_explicitly_authorized(self):
        approvals = self.approvals
        approvals.request("pending", **self.request)
        approvals.request("expired", **self.request, ttl_seconds=3)
        approvals.request("denied", **self.request)
        approvals.request("authorized", **self.request, ttl_seconds=3)
        approvals.respond("denied", allow=False, actor="user")
        response = approvals.respond("authorized", allow=True, actor="user")
        self.now += timedelta(seconds=4)
        restarted = Approvals(self.path, now=lambda: self.now)
        self.assertEqual(restarted.decide("pending").reason, "pending")
        self.assertEqual(restarted.decide("expired").reason, "expired")
        self.assertEqual(restarted.decide("denied").reason, "denied")
        self.assertEqual(restarted.decide("authorized").action, "allow")
        self.assertEqual(restarted.decide("authorized").actor, "user")
        self.assertEqual(restarted.respond("authorized", allow=True, actor="user"), response)
        with self.assertRaises(ValidationError):
            restarted.respond("expired", allow=True, actor="user")
        self.assertEqual(len(restarted.requests()), 4)

    def test_preference_audit_provenance_and_explicit_override(self):
        approvals = self.approvals
        approvals.preference(scope="local", action="allow", rule="user-rule", actor="owner")
        approvals.request("explicit", **self.request)
        approvals.request("automatic", **self.request, explicit=False)
        self.assertEqual(approvals.decide("explicit").action, "hold")
        self.assertEqual(approvals.decide("automatic").action, "allow")
        self.assertEqual(approvals.decide("automatic").action, "allow")
        _, audit = approvals.store.items("audit")[0]
        self.assertEqual((audit["sampled"], audit["rule"], audit["actor"]), (True, "user-rule", "owner"))
        self.assertEqual(len(approvals.store.items("audit")), 1)
        approvals.preference(scope="separate", action="escalate", rule="route", actor="owner")
        approvals.request("escalate", **{**self.request, "scope": "separate"})
        self.assertEqual(approvals.decide("escalate").action, "escalate")

    def test_summarize_pending(self):
        approvals = self.approvals
        self.assertEqual(approvals.summarize_pending(), [])
        approvals.preference(scope="local", action="allow", rule="auto", actor="owner")
        approvals.request("earlier", **self.request, explicit=False)
        earlier = {**self.request, "request_id": "earlier", "ttl_seconds": None,
                   "explicit": False, "created": self.now.isoformat()}
        approvals.request("expired", **self.request, ttl_seconds=1)
        approvals.request("allowed", **self.request)
        approvals.request("denied", **self.request)
        approvals.respond("allowed", allow=True, actor="user")
        approvals.respond("denied", allow=False, actor="user")
        self.now += timedelta(seconds=2)
        approvals.request("later", **self.request, ttl_seconds=10)
        later = {**self.request, "request_id": "later", "ttl_seconds": 10,
                 "explicit": True, "created": self.now.isoformat()}
        responses = approvals.store.items("response")
        self.assertEqual(approvals.summarize_pending(), [earlier, later])
        self.assertEqual(approvals.store.items("response"), responses)
        self.assertEqual(approvals.store.items("audit"), ())
        self.now += timedelta(seconds=10)
        approvals.respond("earlier", allow=False, actor="user")
        self.assertEqual(approvals.summarize_pending(), [])
