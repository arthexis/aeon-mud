"""Regression tests for terminal hangup and incremental UTF-8 input."""
import errno
import os
import unittest
from unittest.mock import Mock, patch

from aeon_mud.input import Key, KeyReader, key_from_control_char


class ControlCharacterTests(unittest.TestCase):
    def test_empty_input_is_quit(self):
        self.assertEqual(key_from_control_char(""), Key("quit"))

    def test_regular_controls_unchanged(self):
        for char, expected in (("\x03", "quit"), ("\n", "enter"),
                               ("\x04", "control:4"), ("\t", "switch_input")):
            with self.subTest(char=char):
                self.assertEqual(key_from_control_char(char), Key(expected))


@unittest.skipIf(os.name == "nt", "Unix terminal input")
class UnixKeyReaderTests(unittest.TestCase):
    def setUp(self):
        import termios

        self.read_fd, self.write_fd = os.pipe()
        self.addCleanup(os.close, self.read_fd)
        self.addCleanup(self.close_writer)
        stdin = Mock()
        stdin.isatty.return_value = True
        stdin.fileno.return_value = self.read_fd
        stdin_patch = patch("aeon_mud.input.sys.stdin", stdin)
        stdin_patch.start()
        self.addCleanup(stdin_patch.stop)
        with patch("termios.tcgetattr", return_value=[]), patch("tty.setraw"):
            self.reader = KeyReader()
        self.termios = termios

    def close_writer(self):
        if self.write_fd is not None:
            os.close(self.write_fd)
            self.write_fd = None

    def test_timeout_is_not_eof(self):
        self.assertIsNone(self.reader.read_key(timeout=0))
        self.close_writer()
        self.assertEqual(self.reader.read_key(), Key("quit"))

    def test_utf8_characters(self):
        os.write(self.write_fd, "ñ€🙂".encode("utf-8"))
        for char in "ñ€🙂":
            self.assertEqual(self.reader.read_key(), Key("char", char))

    def test_split_utf8_across_timeouts(self):
        os.write(self.write_fd, b"\xc3")
        self.assertIsNone(self.reader.read_key(timeout=0.01))
        os.write(self.write_fd, b"\xb1")
        self.assertEqual(self.reader.read_key(), Key("char", "ñ"))

    def test_invalid_utf8_does_not_quit(self):
        os.write(self.write_fd, b"\xffa")
        self.assertEqual(self.reader.read_key(), Key("char", "a"))

    def test_eof_after_incomplete_utf8(self):
        os.write(self.write_fd, b"\xc3")
        self.close_writer()
        self.assertEqual(self.reader.read_key(), Key("quit"))

    def test_eof_during_escape_sequences(self):
        for sequence in (b"\x1b", b"\x1b["):
            with self.subTest(sequence=sequence):
                read_fd, write_fd = os.pipe()
                try:
                    os.write(write_fd, sequence)
                finally:
                    os.close(write_fd)
                try:
                    with patch("aeon_mud.input.sys.stdin.fileno", return_value=read_fd):
                        self.assertEqual(self.reader.read_key(), Key("quit"))
                finally:
                    os.close(read_fd)

    def test_complete_escape_and_control_keys(self):
        os.write(self.write_fd, b"\x1b[A\x04\n")
        self.assertEqual(self.reader.read_key(), Key("up"))
        self.assertEqual(self.reader.read_key(), Key("control:4"))
        self.assertEqual(self.reader.read_key(), Key("enter"))

    def test_pty_hangup_eio(self):
        os.write(self.write_fd, b"x")
        with patch("aeon_mud.input.os.read", side_effect=OSError(errno.EIO, "hangup")):
            self.assertEqual(self.reader.read_key(), Key("quit"))

    def test_disconnected_terminal_restore(self):
        with patch("termios.tcsetattr", side_effect=self.termios.error(errno.EIO, "hangup")):
            self.reader.close()
        self.assertIsNone(self.reader.original_termios)


if __name__ == "__main__":
    unittest.main()
