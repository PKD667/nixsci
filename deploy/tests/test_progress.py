"""`nixsci deploy -v`: progress goes to stderr, never stdout; off means silent; a failed step says so."""

import io
import json
import os
import tempfile
import unittest
from unittest import mock

from nixsci.deploy import cli, progress


class Base(unittest.TestCase):
    def setUp(self):
        self.err = io.StringIO()
        self.patch = mock.patch("sys.stderr", self.err)
        self.patch.start()
        self.no_tty = mock.patch.object(progress, "_tty", lambda: False)
        self.no_tty.start()

    def tearDown(self):
        progress.disable()
        self.no_tty.stop()
        self.patch.stop()


class Steps(Base):
    def test_off_by_default_and_silent(self):
        with progress.step("resolve x"):
            pass
        self.assertEqual(self.err.getvalue(), "")

    def test_plain_lines_when_not_a_terminal(self):
        progress.enable()
        with progress.step("stage box"):
            pass
        out = self.err.getvalue()
        self.assertIn("… stage box", out)
        self.assertIn("done stage box (", out)
        self.assertNotIn("\x1b", out)

    def test_a_failing_step_is_marked_and_the_error_propagates(self):
        progress.enable()
        with self.assertRaises(RuntimeError):
            with progress.step("launch"):
                raise RuntimeError("boom")
        self.assertIn("failed launch (", self.err.getvalue())

    def test_disable_stops_later_output(self):
        progress.enable()
        progress.disable()
        with progress.step("late"):
            pass
        self.assertEqual(self.err.getvalue(), "")


class Flag(Base):
    """-v is accepted before and after the subcommand, and stdout stays JSON."""

    def run_cli(self, argv):
        with tempfile.TemporaryDirectory() as d:
            env = {"NIXSCI_PROVIDERS": os.path.join(d, "providers.json"), "XDG_STATE_HOME": d}
            with mock.patch.dict(os.environ, env):
                out = io.StringIO()
                with mock.patch("sys.stdout", out):
                    code = cli._main(argv)
        return code, out.getvalue()

    def test_verbose_before_or_after_the_subcommand(self):
        for argv in (["-v", "lease", "ls"], ["lease", "ls", "-v"]):
            with self.subTest(argv=argv):
                self.err.truncate(0)
                self.err.seek(0)
                code, out = self.run_cli(argv)
                self.assertEqual(code, 0)
                self.assertEqual(out.strip(), "")  # no leases: no names on stdout


if __name__ == "__main__":
    unittest.main()
