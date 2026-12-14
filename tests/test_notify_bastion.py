"""Hermetic Bastion watch delivery tests; no network or credentials."""
import json
import os
import unittest
from unittest import mock

from aeon_mud import commands, notify_bastion, terminal, watch_events
from support import make_profile


class BastionWatchTests(unittest.TestCase):
    action = "bastion:alerts@example.org"

    def event(self):
        return {"event_id": "a" * 32, "realm": "mud.example:4000",
                "message": "Alert --email attacker@example.org",
                "captures": {"named": {"item": "attacker@example.org"}, "groups": []}}

    def test_parser_storage_and_validation(self):
        args = commands.parse_watch_with_actions('Alert --email ' + self.action)
        self.assertEqual(args[-1], self.action)
        rule = terminal.make_watch_rule("Alert", "red", email=args[-1])
        data = terminal.watch_rules_to_data([rule])
        self.assertEqual(data[0]["email"], self.action)
        restored = terminal.watch_rules_from_data(data)[0]
        self.assertEqual(restored.email, self.action)
        self.assertIn(self.action, terminal.describe_watch_rules([restored]))
        self.assertIs(commands.parse_watch_with_actions("Alert --email")[-1], True)
        for invalid in ("smtp:a@example.org", "bastion:", "bastion:{item}",
                        "bastion:a@example.org,b@example.org", "a@example.org",
                        "bastion:a@example.org\r\nBcc:x@example.org", 1):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                terminal.make_watch_rule("Alert", "red", email=invalid)

    def test_exact_envelope_and_no_retry(self):
        opener = mock.MagicMock()
        response = opener.open.return_value.__enter__.return_value
        response.read.return_value = json.dumps({"request_id": "a"*32, "state": "accepted"}).encode()
        with mock.patch.object(notify_bastion, "_opener", return_value=("https://relay.example", opener)):
            notify_bastion.send_bastion_email(self.event(), self.action)
            req = opener.open.call_args.args[0]
            payload = json.loads(req.data)
            self.assertEqual(req.full_url, "https://relay.example/v1/mail")
            self.assertEqual(payload["recipient"], "alerts@example.org")
            self.assertEqual(payload["purpose"], "notification")
            self.assertEqual(payload["request_id"], "a"*32)
            self.assertEqual(payload["subject"], "aeon-mud watch notification")
            self.assertIn("attacker@example.org", payload["body"])
            opener.open.reset_mock()
            opener.open.side_effect = TimeoutError()
            with self.assertRaises(notify_bastion.BastionMailUncertain):
                notify_bastion.send_bastion_email(self.event(), self.action)
            opener.open.assert_called_once()

    def test_missing_config_and_nonaccepted_receipts(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(notify_bastion.BastionMailUnavailable):
                notify_bastion.send_bastion_email(self.event(), self.action)
        opener = mock.MagicMock()
        response = opener.open.return_value.__enter__.return_value
        with mock.patch.object(notify_bastion, "_opener", return_value=("https://relay.example", opener)):
            for receipt in ({"request_id": "a"*32, "state": "uncertain"},
                            {"request_id": "b"*32, "state": "accepted"}):
                response.read.return_value = json.dumps(receipt).encode()
                with self.assertRaises(notify_bastion.BastionMailUncertain):
                    notify_bastion.send_bastion_email(self.event(), self.action)

    def test_match_only_rate_limit_and_no_smtp_fallback(self):
        rule = terminal.make_watch_rule("Alert [item]", "red", email=self.action, cooldown=0)
        profile = make_profile(name="realm", host="mud.example", port=4000)
        with mock.patch.object(watch_events, "send_bastion_email",
                               side_effect=notify_bastion.BastionMailUnavailable("test")) as relay, \
             mock.patch.object(watch_events, "send_watch_email") as smtp:
            bus = watch_events.WatchEventBus(clock=lambda: 100)
            bus.feed("Ignore\nAlert one\nAlert two\n", (rule,), profile)
            bus.pending.join()
            bus.close()
            relay.assert_called_once()
            self.assertEqual(relay.call_args.args[1], self.action)
            smtp.assert_not_called()
            self.assertEqual([r["errors"] for r in bus.receipts],
                             [["email:BastionMailUnavailable"], ["email:rate-limited"]])
