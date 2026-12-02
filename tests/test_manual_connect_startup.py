"""Manual connect with a real PTY and synthetic loopback server.

No external providers, real realms, or saved user settings are accessed.
"""
import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from aeon_mud import session, telnet
from aeon_mud.input import Key
from support import make_profile


class ManualConnectStartupTests(unittest.TestCase):
    def test_receiver_exception_restores_terminal_and_reports_failure(self):
        profile = make_profile(allow_plaintext=True, require_private_host=False)
        args = argparse.Namespace(login=None, accept_host_change=False, yes=True, no_alt_screen=True)
        transport = mock.Mock()
        ui = mock.Mock(status_message="")
        transcript = mock.Mock(path=None)
        reader = mock.Mock()
        failed = threading.Event()

        def receive(*_args):
            failed.set()
            raise ValueError("synthetic receiver failure")

        def read_key(timeout):
            failed.wait(1)
            return Key("quit")

        reader.read_key.side_effect = read_key
        with (
            mock.patch.object(session, "open_session_transport", return_value=(transport, telnet.TelnetCodec(), "")),
            mock.patch.object(session, "run_sanity_checks"),
            mock.patch.object(session, "set_connection_tab_title"),
            mock.patch.object(session, "MudUi", return_value=ui),
            mock.patch.object(session, "Transcript", return_value=transcript),
            mock.patch.object(session, "KeyReader", return_value=reader),
            mock.patch.object(session, "receiver_loop", side_effect=receive),
            mock.patch.object(session, "TriggerEngine"),
            mock.patch.object(session, "MachineBridge"),
        ):
            with self.assertRaisesRegex(RuntimeError, "receiver stopped unexpectedly") as caught:
                session.session_loop(profile, args)
        self.assertIsInstance(caught.exception.__cause__, ValueError)
        ui.close.assert_called_once()
        reader.close.assert_called_once()
        transport.close.assert_called_once()

    @unittest.skipUnless(os.name == "posix", "requires a POSIX pseudo-terminal")
    def test_plain_manual_connect_with_persisted_remote_watch_and_delayed_banner(self):
        import fcntl
        import pty
        import select
        import struct
        import termios

        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as home, socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            server.settimeout(5)
            port = server.getsockname()[1]
            from aeon_mud.config import config_dir
            # Determine the config layout without accessing the real home.
            with mock.patch("pathlib.Path.home", return_value=Path(home)):
                config = config_dir()
            config.mkdir(parents=True)
            (config/"realm_watches.json").write_text(json.dumps({"realms": {
                f"127.0.0.1:{port}": {"enabled": True, "watch_rules": [
                    {"pattern": "Alert [name]", "color": "red", "remote": "Alert [name]"}
                ]}
            }}))
            banner_allowed = threading.Event()
            received = []

            def serve():
                try:
                    connection, _ = server.accept()
                    with connection:
                        connection.settimeout(5)
                        if not banner_allowed.wait(4):
                            return
                        connection.sendall(b"Synthetic welcome\r\nName: ")
                        received.append(connection.recv(1024))
                        connection.sendall(b"Command received\r\n")
                except OSError:
                    return

            worker = threading.Thread(target=serve, daemon=True)
            worker.start()
            master, slave = pty.openpty()
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
            child = subprocess.Popen([
                sys.executable, "-B", str(root/"aeon_mud_client.py"), "connect",
                "--host", "127.0.0.1", "--port", str(port),
                "--protocol", "plain", "--allow-plaintext", "--no-reconnect",
                "--transcript", "off",
            ], stdin=slave, stdout=slave, stderr=slave,
                env={**os.environ, "HOME": home}, cwd=root)
            os.close(slave)
            output = bytearray()
            sent = False
            try:
                deadline = time.monotonic() + 6
                while time.monotonic() < deadline:
                    if select.select([master], [], [], 0.1)[0]:
                        try:
                            output.extend(os.read(master, 65536))
                        except OSError:
                            break
                    if b"Waiting for server output" in output:
                        banner_allowed.set()
                    if not sent and b"Synthetic welcome" in output:
                        os.write(master, b"look\r")
                        sent = True
                    if b"Command received" in output or child.poll() is not None:
                        break
                self.assertIn(b"Connecting to", output)
                self.assertIn(b"Waiting for server output", output)
                self.assertIn(b"Synthetic welcome", output)
                self.assertIn(b"Command received", output)
                self.assertEqual(received, [b"look\r\n"])
            finally:
                banner_allowed.set()
                if child.poll() is None:
                    try:
                        os.write(master, b"\x1d")
                        child.wait(timeout=2)
                    except (OSError, subprocess.TimeoutExpired):
                        child.kill()
                        child.wait()
                os.close(master)
                worker.join(timeout=1)
            self.assertEqual(child.returncode, 0)


if __name__ == "__main__":
    unittest.main()
