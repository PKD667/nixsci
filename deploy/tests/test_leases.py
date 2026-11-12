"""Leases after their provider has gone from the store, or has expired.

Every test runs against a temporary HOME, state directory and provider store. The
real ~/.config/nixsci and ~/.local/state are never read or written here. The
machine-wide file (/etc) is pointed at a path inside the temporary directory too.
"""

import contextlib
import io
import json
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

from nixsci.deploy import cli, leases, providers, store
from nixsci.deploy.leases import EXPIRED, GONE

RELEASED: list = []


class Spy(providers.Local):
    """A provider whose releases are recorded, so a test can see whether one happened."""

    def acquire(self, resources, opts):
        return providers.Lease(
            [{"backend": "native", "host": "spy-host"}], ["spy-host"], {"id": 7}
        )

    def release(self, state):
        RELEASED.append(state)


class Refusing(Spy):
    """A provider whose remote release fails."""

    def release(self, state):
        raise RuntimeError("the remote host refused the release")


class LeaseWithProviderState(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home = root / "home"
        self.store = root / "providers.json"
        self.system = root / "etc" / "providers.json"
        RELEASED.clear()
        env = {
            "HOME": str(self.home),
            "XDG_STATE_HOME": str(root / "state"),
            "NIXSCI_PROVIDERS": str(self.store),
        }
        patches = [
            unittest.mock.patch.dict("os.environ", env),
            # The per-user entry is read from NIXSCI_PROVIDERS; only the machine-wide one is patched.
            unittest.mock.patch.object(providers, "CONFIG_FILES", (str(self.system),)),
            unittest.mock.patch.dict(providers._BUILTIN, {"spy": Spy, "refusing": Refusing}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        self.record = root / "state" / "nix-deploy" / "leases" / "demo.json"

    def hold(self, provider="cluster", use="static", **extra):
        """A live store entry for `provider`, and a lease `demo` acquired through it."""
        entry = {"use": use, **extra}
        if use == "static":
            entry.update(hosts="a,b", user="me")
        store.add(provider, entry, expires=time.time() + 3600, path=self.store)
        leases.acquire("demo", provider, {"hosts": 2})
        self.assertTrue(self.record.exists())

    def write_record(self, provider="cluster", text=None):
        """A lease record written by hand, for a test that must not depend on a store."""
        self.record.parent.mkdir(parents=True, exist_ok=True)
        if text is None:
            text = json.dumps(
                {
                    "provider": provider,
                    "targets": [{"backend": "native", "host": "me@a"}],
                    "hosts": ["a"],
                    "state": {"id": 7},
                    "expires": None,
                }
            )
        self.record.write_text(text)

    def expire_store_entry(self, provider="cluster"):
        data = json.loads(self.store.read_text())
        data["providers"][provider]["expires"] = time.time() - 600
        self.store.write_text(json.dumps(data))

    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()


class ReleaseWithoutProvider(LeaseWithProviderState):
    def test_a_lease_whose_provider_is_gone_is_dropped_without_a_crash(self):
        self.hold()
        store.delete("cluster", path=self.store)
        self.assertEqual(leases.release("demo"), GONE)
        self.assertFalse(self.record.exists())

    def test_a_lease_whose_provider_has_expired_is_dropped_without_a_crash(self):
        self.hold()
        self.expire_store_entry()
        self.assertEqual(leases.release("demo"), EXPIRED)
        self.assertFalse(self.record.exists())

    def test_the_cli_says_gone_on_stderr_in_one_line_and_exits_0(self):
        self.hold()
        store.delete("cluster", path=self.store)
        code, out, err = self.run_cli(["lease", "release", "demo"])
        self.assertEqual((code, out), (0, ""))
        self.assertEqual(
            err,
            f"lease demo: record dropped; {GONE}; nothing was released on a host\n",
        )
        self.assertFalse(self.record.exists())

    def test_the_cli_says_expired_on_stderr_in_one_line_and_exits_0(self):
        self.hold()
        self.expire_store_entry()
        code, out, err = self.run_cli(["lease", "release", "demo"])
        self.assertEqual((code, out), (0, ""))
        self.assertEqual(
            err,
            f"lease demo: record dropped; {EXPIRED}; nothing was released on a host\n",
        )
        self.assertFalse(self.record.exists())

    def test_an_expired_entry_pruned_from_the_store_is_not_called_expired(self):
        # After `providers prune` the file no longer says why the entry went, so the notice must not claim it.
        self.hold()
        self.expire_store_entry()
        self.assertEqual(store.prune(path=self.store), ["cluster"])
        self.assertEqual(leases.release("demo"), GONE)
        self.assertFalse(self.record.exists())

    def test_a_failing_remote_release_keeps_the_record_and_the_error_propagates(self):
        self.hold(use="refusing")
        with self.assertRaises(RuntimeError):
            leases.release("demo")
        self.assertTrue(self.record.exists())
        self.assertEqual(RELEASED, [])  # the refusing release recorded nothing, and the record is kept

    def test_no_providers_file_at_all_is_a_loud_error_and_keeps_the_record(self):
        self.write_record("cluster")
        self.assertFalse(self.store.exists())
        with self.assertRaises(store.StoreError) as cm:
            leases.release("demo")
        self.assertNotIsInstance(cm.exception, providers.Unknown)
        self.assertTrue(self.record.exists())
        self.assertEqual(RELEASED, [])

    def test_no_providers_file_at_all_still_releases_a_built_in_provider(self):
        # `spy` is built in, so it needs no store: the lease is live and its release runs.
        self.write_record("spy")
        self.assertIsNone(leases.release("demo"))
        self.assertFalse(self.record.exists())
        self.assertEqual(RELEASED, [{"id": 7}])

    def test_a_store_file_that_is_not_json_is_a_loud_error_and_keeps_the_record(self):
        self.write_record("cluster")
        self.store.write_text("{not json")
        with self.assertRaises(store.StoreError):
            leases.release("demo")
        self.assertTrue(self.record.exists())

    def test_a_present_entry_with_an_unknown_use_raises_and_keeps_the_record(self):
        self.hold(use="spy")
        data = json.loads(self.store.read_text())
        data["providers"]["cluster"]["use"] = "nosuch"
        self.store.write_text(json.dumps(data))
        with self.assertRaises(KeyError) as cm:
            leases.release("demo")
        self.assertNotIsInstance(cm.exception, providers.Unknown)
        self.assertTrue(self.record.exists())
        self.assertEqual(RELEASED, [])


class ShowWithoutProvider(LeaseWithProviderState):
    def check_show(self, reason):
        record = json.loads(self.record.read_text())
        code, out, err = self.run_cli(["lease", "show", "demo"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), record["targets"])
        self.assertEqual(record["hosts"], ["a", "b"])
        self.assertEqual(
            err,
            f"lease demo: {reason}; the record is kept and these hosts may no longer be yours\n",
        )
        self.assertTrue(self.record.exists(), "show must not drop the lease")

    def test_show_of_a_lease_whose_provider_is_gone_prints_the_hosts_and_says_so(self):
        self.hold()
        store.delete("cluster", path=self.store)
        self.check_show(GONE)

    def test_show_of_a_lease_whose_provider_has_expired_prints_the_hosts_and_says_so(self):
        self.hold()
        self.expire_store_entry()
        self.check_show(EXPIRED)

    def test_show_of_a_live_lease_prints_the_hosts_and_nothing_else(self):
        self.hold()
        record = json.loads(self.record.read_text())
        code, out, err = self.run_cli(["lease", "show", "demo"])
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), record["targets"])


class LoadRefusesWithoutProvider(LeaseWithProviderState):
    """`run`, `status`, `stop`, `fetch` and `shell` need a live provider: they refuse, and keep the record."""

    COMMANDS = [
        ["status", "h.json"],
        ["stop", "h.json"],
        ["fetch", "h.json", "p", "d"],
        ["run", "flake", "dep", "rid", "--handle", "h.json"],
        ["shell", "flake", "exp"],
    ]

    def check_refusal(self, reason):
        before = self.record.read_bytes()
        for command in self.COMMANDS:
            with self.subTest(command=command[0]):
                code, out, err = self.run_cli(["--lease", "demo", *command])
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                self.assertEqual(
                    err,
                    f"lease demo: {reason}; the record is kept; "
                    "`nixsci deploy lease release demo` drops it\n",
                )
                self.assertEqual(self.record.read_bytes(), before)

    def test_gone_provider_refuses_on_one_line(self):
        self.hold()
        store.delete("cluster", path=self.store)
        self.check_refusal(GONE)

    def test_expired_provider_refuses_on_one_line(self):
        self.hold()
        self.expire_store_entry()
        self.check_refusal(EXPIRED)


class MissingAndCorruptLeases(LeaseWithProviderState):
    def check_one_line_refusal(self, argv, notice):
        """Exit 1, nothing on stdout, one stderr line that starts with `notice`, no traceback."""
        before = self.record.read_bytes() if self.record.exists() else None
        code, out, err = self.run_cli(argv)
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(err.count("\n"), 1, err)
        self.assertTrue(err.startswith(notice), err)
        self.assertNotIn("Traceback", err)
        self.assertEqual(RELEASED, [])
        if before is None:
            self.assertFalse(self.record.exists())
        else:
            self.assertEqual(self.record.read_bytes(), before)

    def test_release_of_a_lease_that_does_not_exist_is_one_line_and_exit_1(self):
        self.check_one_line_refusal(["lease", "release", "nope"], "no lease named 'nope'")
        self.assertFalse(self.record.exists())

    def test_show_of_a_lease_that_does_not_exist_is_one_line_and_exit_1(self):
        self.check_one_line_refusal(["lease", "show", "nope"], "no lease named 'nope'")

    def test_run_with_a_lease_that_does_not_exist_is_one_line_and_exit_1(self):
        self.check_one_line_refusal(["--lease", "nope", "status", "h.json"], "no lease named 'nope'")

    def test_show_and_release_with_no_name_are_one_line_and_exit_1_and_touch_nothing(self):
        self.write_record("spy")
        for action in ("show", "release"):
            with self.subTest(action=action):
                self.check_one_line_refusal(["lease", action], "give a lease name")

    def test_show_and_release_with_an_invalid_name_are_one_line_and_exit_1_and_touch_nothing(self):
        self.write_record("spy")
        for action in ("show", "release"):
            with self.subTest(action=action):
                self.check_one_line_refusal(["lease", action, "a/b"], "invalid lease name 'a/b'")
                self.check_one_line_refusal(["lease", action, ""], "give a lease name")

    def test_a_corrupt_record_fails_loudly_and_is_kept(self):
        self.write_record(text="{not json")
        before = self.record.read_bytes()
        with self.assertRaises(leases.CorruptLease):
            leases.release("demo")
        self.assertEqual(self.record.read_bytes(), before)
        self.assertEqual(RELEASED, [])

    def test_a_corrupt_record_is_one_line_and_exit_1_in_every_lease_command(self):
        self.write_record(text="{not json")
        before = self.record.read_bytes()
        for argv in (
            ["lease", "release", "demo"],
            ["lease", "show", "demo"],
            ["--lease", "demo", "status", "h.json"],
        ):
            with self.subTest(argv=argv):
                code, out, err = self.run_cli(argv)
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                self.assertTrue(err.startswith("lease demo: its record is not valid JSON"), err)
                self.assertEqual(err.count("\n"), 1)
                self.assertEqual(self.record.read_bytes(), before)

    def test_a_record_without_its_provider_is_corrupt(self):
        self.write_record(text=json.dumps({"targets": [], "hosts": [], "state": {}}))
        with self.assertRaises(leases.CorruptLease):
            leases.release("demo")
        self.assertTrue(self.record.exists())


class ProviderLookup(LeaseWithProviderState):
    def test_the_variable_is_the_per_user_file_and_the_home_file_is_not_read(self):
        (self.home / ".config" / "nixsci").mkdir(parents=True)
        (self.home / ".config" / "nixsci" / "providers.json").write_text(
            json.dumps({"providers": {"home-only": {"use": "spy"}}})
        )
        store.add("env-only", {"use": "spy"}, expires=time.time() + 3600, path=self.store)
        self.assertIsInstance(providers.get("env-only")[0], Spy)
        with self.assertRaises(providers.Unknown):
            providers.get("home-only")

    def test_a_machine_wide_file_still_applies_for_a_name_the_store_does_not_have(self):
        self.system.parent.mkdir(parents=True)
        self.system.write_text(json.dumps({"providers": {"site": {"use": "spy"}}}))
        store.add("cluster", {"use": "spy"}, expires=time.time() + 3600, path=self.store)
        self.assertIsInstance(providers.get("site")[0], Spy)

    def test_a_store_that_has_no_such_name_is_unknown(self):
        store.add("cluster", {"use": "spy"}, expires=time.time() + 3600, path=self.store)
        with self.assertRaises(providers.Unknown):
            providers.get("nosuch")

    def test_no_providers_file_for_a_non_built_in_name_is_not_unknown(self):
        self.assertFalse(self.store.exists())
        with self.assertRaises(store.StoreError) as cm:
            providers.get("nosuch")
        self.assertNotIsInstance(cm.exception, providers.Unknown)


class LiveProviderAndMissingLease(LeaseWithProviderState):
    def test_release_with_a_live_provider_calls_it_drops_the_record_and_prints_nothing(self):
        self.hold(use="spy")
        code, out, err = self.run_cli(["lease", "release", "demo"])
        self.assertEqual((code, out, err), (0, "", ""))
        self.assertEqual(RELEASED, [{"id": 7}])
        self.assertFalse(self.record.exists())


if __name__ == "__main__":
    unittest.main()
