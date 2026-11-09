"""The provider store: an expired provider is never returned, the lock exists only during writes."""

import json
import multiprocessing
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hypothesis import given, settings
from hypothesis import strategies as st

from nixsci.deploy import providers, store

T0 = 1_000_000.0


class Base(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.path = Path(self._dir.name) / "providers.json"
        self.lock = Path(self._dir.name) / "providers.lock"

    def tearDown(self):
        self._dir.cleanup()


class Contract(Base):
    def test_a_live_provider_is_returned_and_an_expired_one_is_not(self):
        store.add("lab", {"use": "static", "hosts": "a,b"}, expires=T0 + 3600, path=self.path, now=T0)
        self.assertEqual(store.names(path=self.path, now=T0), ["lab"])
        self.assertEqual(store.get("lab", path=self.path, now=T0)["hosts"], "a,b")
        later = T0 + 3600
        self.assertEqual(store.names(path=self.path, now=later), [])
        with self.assertRaises(store.Expired):
            store.get("lab", path=self.path, now=later)

    def test_the_margin_counts_as_expired_before_the_end(self):
        store.add("lab", {"use": "static"}, expires=T0 + 600, path=self.path, now=T0)
        self.assertEqual(store.names(path=self.path, now=T0 + 600 - store.MARGIN + 1), [])

    def test_add_refuses_an_expiry_that_is_already_near(self):
        with self.assertRaises(ValueError):
            store.add("lab", {"use": "static"}, expires=T0 + 10, path=self.path, now=T0)
        self.assertFalse(self.path.exists())

    def test_a_provider_without_expiry_never_expires(self):
        self.path.write_text(json.dumps({"providers": {"fixed": {"use": "static"}}}))
        self.assertEqual(store.names(path=self.path, now=T0 + 10**9), ["fixed"])

    def test_a_missing_name_is_Missing_not_Expired(self):
        with self.assertRaises(store.Missing):
            store.get("nope", path=self.path, now=T0)

    def test_prune_removes_only_the_expired_and_keeps_other_keys(self):
        self.path.write_text(json.dumps({
            "providers": {"old": {"use": "static", "expires": T0 - 5}, "new": {"use": "static", "expires": T0 + 9999}},
            "other": 1,
        }))
        self.assertEqual(store.prune(path=self.path, now=T0), ["old"])
        data = json.loads(self.path.read_text())
        self.assertEqual(list(data["providers"]), ["new"])
        self.assertEqual(data["other"], 1)

    def test_a_file_that_is_not_json_is_an_error_and_is_not_overwritten(self):
        self.path.write_text("{not json")
        for op in (lambda: store.names(path=self.path, now=T0),
                   lambda: store.add("x", {}, expires=T0 + 999, path=self.path, now=T0),
                   lambda: store.prune(path=self.path, now=T0)):
            with self.assertRaises(store.StoreError):
                op()
        self.assertEqual(self.path.read_text(), "{not json")

    def test_a_non_numeric_expiry_is_an_error(self):
        self.path.write_text(json.dumps({"providers": {"x": {"expires": "soon"}}}))
        with self.assertRaises(store.StoreError):
            store.names(path=self.path, now=T0)


class LockFile(Base):
    def test_the_lock_is_gone_after_every_write(self):
        store.add("a", {"use": "static"}, expires=T0 + 3600, path=self.path, now=T0)
        self.assertFalse(self.lock.exists())
        store.prune(path=self.path, now=T0)
        self.assertFalse(self.lock.exists())
        store.delete("a", path=self.path)
        self.assertFalse(self.lock.exists())

    def test_the_lock_is_gone_even_when_the_write_fails(self):
        self.path.write_text("{bad")
        with self.assertRaises(store.StoreError):
            store.add("a", {}, expires=T0 + 3600, path=self.path, now=T0)
        self.assertFalse(self.lock.exists())

    def test_reads_take_no_lock(self):
        store.add("a", {"use": "static"}, expires=T0 + 3600, path=self.path, now=T0)
        self.lock.write_text(f"{os.getpid()}\n")  # a writer that holds the lock
        try:
            self.assertEqual(store.names(path=self.path, now=T0), ["a"])
        finally:
            self.lock.unlink()

    def test_a_lock_held_by_a_live_process_makes_a_writer_wait_then_fail(self):
        self.lock.write_text(f"{os.getpid()}\n")
        try:
            with mock.patch.object(store, "LOCK_TIMEOUT", 0.1):
                with self.assertRaises(store.StoreError):
                    store.add("a", {"use": "static"}, expires=T0 + 3600, path=self.path, now=T0)
            self.assertFalse(self.path.exists())
            self.assertTrue(self.lock.exists(), "a lock that is not ours is never removed")
        finally:
            self.lock.unlink()

    def test_a_lock_whose_pid_is_gone_is_broken(self):
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        self.lock.write_text(f"{dead.pid}\n")
        store.add("a", {"use": "static"}, expires=T0 + 3600, path=self.path, now=T0)
        self.assertEqual(store.names(path=self.path, now=T0), ["a"])
        self.assertFalse(self.lock.exists())


def _writer(path, names):
    for n in names:
        store.add(n, {"use": "static"}, expires=T0 + 3600, path=Path(path), now=T0)


class Concurrency(Base):
    def test_concurrent_writers_lose_no_entry(self):
        procs = [
            multiprocessing.Process(target=_writer, args=(str(self.path), [f"p{w}-{i}" for i in range(25)]))
            for w in range(4)
        ]
        for p in procs:
            p.start()
        for p in procs:
            p.join(60)
            self.assertEqual(p.exitcode, 0)
        self.assertEqual(len(store.names(path=self.path, now=T0)), 100)
        self.assertFalse(self.lock.exists())


class Model(Base):
    @settings(max_examples=60, deadline=None)
    @given(st.lists(
        st.one_of(
            st.tuples(st.just("add"), st.sampled_from("abc"), st.integers(0, 4000)),
            st.tuples(st.just("del"), st.sampled_from("abc"), st.just(0)),
            st.tuples(st.just("prune"), st.just(""), st.just(0)),
            st.tuples(st.just("tick"), st.just(""), st.integers(0, 3000)),
        ),
        max_size=30,
    ))
    def test_the_store_agrees_with_a_model_and_never_shows_an_expired_entry(self, ops):
        # Hypothesis runs many examples in one setUp: each must start from an empty store.
        self.path.unlink(missing_ok=True)
        model: dict[str, float] = {}
        now = T0
        for op, name, n in ops:
            if op == "add":
                if n <= store.MARGIN:  # not live once added: must refuse, model unchanged
                    with self.assertRaises(ValueError):
                        store.add(name, {"use": "static"}, expires=now + n, path=self.path, now=now)
                else:
                    store.add(name, {"use": "static"}, expires=now + n, path=self.path, now=now)
                    model[name] = now + n
            elif op == "del":
                if name in model:
                    store.delete(name, path=self.path)
                    del model[name]
                else:
                    with self.assertRaises(KeyError):
                        store.delete(name, path=self.path)
            elif op == "prune":
                store.prune(path=self.path, now=now)
                model = {k: v for k, v in model.items() if now < v - store.MARGIN}
            else:
                now += n
            live = sorted(k for k, v in model.items() if now < v - store.MARGIN)
            self.assertEqual(store.names(path=self.path, now=now), live)
            for k in "abc":
                if k in live:
                    store.get(k, path=self.path, now=now)
                elif k in model:
                    with self.assertRaises(store.Expired):
                        store.get(k, path=self.path, now=now)
                else:
                    with self.assertRaises(store.Missing):
                        store.get(k, path=self.path, now=now)
            self.assertFalse(self.lock.exists())


class Resolver(Base):
    def test_acquire_refuses_an_expired_store_entry_and_caps_the_lease_at_its_expiry(self):
        store.add("loc", {"use": "local"}, expires=T0 + 3600, path=self.path, now=T0)
        with mock.patch.object(store, "time") as clock:
            clock.time.return_value = T0 + 3600 + 1
            with self.assertRaises(store.Expired):
                providers.acquire("loc", config_path=self.path)
        with mock.patch.object(store.time, "time", return_value=T0):
            lease = providers.acquire("loc", config_path=self.path)
        self.assertEqual(lease.expires, T0 + 3600)


if __name__ == "__main__":
    unittest.main()
