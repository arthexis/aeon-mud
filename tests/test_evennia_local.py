import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from aeon_mud.evennia_local import Configuration, LocalLab, password_value, render_settings
from aeon_mud.profiles import Profile, ProfileStore
from aeon_mud.security import character_secret_key


class EvenniaConfigTests(unittest.TestCase):
    def test_settings_limit_all_listeners(self):
        settings = {}
        game = Configuration(name="Quoted ' lobby", port=47777, amp_port=47778)
        exec(render_settings(game), settings)
        self.assertEqual(settings["SERVERNAME"], game.name)
        self.assertEqual(settings["TELNET_INTERFACES"], ["127.0.0.1"])
        self.assertEqual(settings["AMP_INTERFACE"], "127.0.0.1")
        self.assertEqual(settings["TELNET_PORTS"], [47777])
        for key in ("WEBSERVER_ENABLED", "WEBSOCKET_CLIENT_ENABLED", "SSL_ENABLED", "SSH_ENABLED",
                    "NEW_ACCOUNT_REGISTRATION_ENABLED"):
            self.assertFalse(settings[key])

    def test_reject_bad_ports_and_connect_grammar(self):
        for bad in (Configuration(port=True), Configuration(amp_port=4400), Configuration(port=22)):
            with self.assertRaises(ValueError):
                render_settings(bad)
        for password in ("short", "test password length", "a" * 14 + "\n",
                         "a" * 14 + '"', "a" * 14 + "\\"):
            with self.assertRaises(ValueError):
                password_value(password)


@unittest.skipUnless(sys.platform.startswith("linux"), "local process ownership is Linux-only")
class LabTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp)
        self.lab = LocalLab(self.root)
        self.config = Configuration()
        self.lab.settings.parent.mkdir(parents=True)
        self.lab.settings.write_text("from .aeon_local_settings import *  # aeon-evennia managed overrides\n")
        self.lab.settings.write_text("\n" + self.lab.settings.read_text())
        self.lab.write_config(self.config)
        self.store = ProfileStore(self.root / "profiles.json")

    def test_refuse_nonmanaged_running_service(self):
        with patch("aeon_mud.evennia_local.reachable", return_value=True), patch.object(
                self.lab, "evennia_run") as control:
            with self.assertRaisesRegex(ValueError, "could not be verified"):
                self.lab.control("stop", self.config)
            control.assert_not_called()

    def test_require_admin_before_first_start(self):
        with patch("aeon_mud.evennia_local.reachable", return_value=False), patch.object(
                self.lab, "evennia_run") as control:
            with self.assertRaisesRegex(ValueError, "admin"):
                self.lab.control("start", self.config)
            control.assert_not_called()

    def test_port_change_copies_only_the_existing_local_character_secret(self):
        profile = Profile(self.config.profile, "127.0.0.1", self.config.port, protocol="plain",
                          allow_plaintext=True, characters=["Admin"])
        self.store.set(profile)
        secrets = Mock()
        secrets.get_password.return_value = "synthetic_token_123"
        with patch("aeon_mud.evennia_local.reachable", return_value=False), patch(
                "aeon_mud.evennia_local.ProfileStore", return_value=self.store), patch(
                "aeon_mud.evennia_local.SecretStore", return_value=secrets):
            updated = Configuration(port=4500)
            self.lab.configure(self.config, updated)
        new = self.store.get(self.config.profile)
        self.assertEqual(new.port, 4500)
        secrets.get_password.assert_called_once_with(character_secret_key(profile, "Admin"))
        secrets.set_password.assert_called_once_with(character_secret_key(new, "Admin"), "synthetic_token_123")
        self.assertEqual(self.lab.load(), updated)

    def test_admin_password_only_sent_as_stdin_and_written_via_secret_store(self):
        password = "synthetic_token_123"
        secrets = Mock()
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, stdout="AEON_EVENNIA_ADMIN_OK\n"))
        with patch("aeon_mud.evennia_local.reachable", return_value=False), patch(
                "aeon_mud.evennia_local.ProfileStore", return_value=self.store), patch(
                "aeon_mud.evennia_local.SecretStore", return_value=secrets), patch.object(
                self.lab, "run", runner):
            self.lab.admin(self.config, "Admin", password)
        self.assertNotIn(password, str(runner.call_args.args))
        self.assertEqual(json.loads(runner.call_args.kwargs["input"]), ["Admin", password])
        profile = self.store.get(self.config.profile)
        self.assertEqual(profile.characters, ["Admin"])
        self.assertFalse(profile.auto_login)
        self.assertEqual(profile.transcript, "off")
        self.assertNotIn(password, self.store.path.read_text())
        secrets.set_password.assert_called_once_with(character_secret_key(profile, "Admin"), password)
        self.assertEqual((self.lab.root / ".admin-ready").read_text(), "Admin\n")

    def test_existing_nonlocal_profile_prevents_admin_side_effect(self):
        self.store.set(Profile(self.config.profile, "some.other.host"))
        with patch("aeon_mud.evennia_local.reachable", return_value=False), patch(
                "aeon_mud.evennia_local.ProfileStore", return_value=self.store), patch(
                "aeon_mud.evennia_local.SecretStore"), patch.object(self.lab, "run") as runner:
            with self.assertRaisesRegex(ValueError, "different destination"):
                self.lab.admin(self.config, "Admin", "synthetic_token_123")
        runner.assert_not_called()
