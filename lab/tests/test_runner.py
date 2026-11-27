"""The executor's steps (start, records, collect), driven with an in-memory backend: what a launcher
that follows a run live (usinix.train) relies on."""

import json
import tempfile
import unittest
from pathlib import Path

from nixsci.lab import runner
from nixsci.lab.spec import from_json


class Closure:
    path, source = "/nix/store/x-demo", {"rev": "abc"}


class Backend:
    """A job's workdir as a dict of relpath -> bytes."""

    def __init__(self):
        self.files, self.launched, self.removed, self.staged = {}, [], False, 0

    def stage(self, closure):
        self.staged += 1

    def launch(self, closure, *, run_id, env, inputs):
        self.launched.append((run_id, env, inputs))
        return {"id": run_id, "workdir": f"/runs/{run_id}"}

    def read_tail(self, handle, relpath, offset=0):
        return self.files.get(relpath, b"")[offset:]

    def read_file(self, handle, relpath):
        data = self.files.get(relpath)
        return None if data is None else data.decode()

    def exists(self, handle, relpath):
        return any(k == relpath or k.startswith(relpath + "/") for k in self.files)

    def fetch(self, handle, relpath, dest):
        for k, v in self.files.items():
            if k.startswith(relpath + "/"):
                target = Path(dest) / k[len(relpath) + 1:]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(v)

    def remove(self, handle):
        self.removed = True


SPEC = from_json({"kind": "experiment", "name": "demo", "params": {"lr": 0.1},
                  "data": {"loss": {"columns": {"step": "int", "value": "float"}}}})


class TestSteps(unittest.TestCase):
    def setUp(self):
        self.be = Backend()
        (self.job,) = SPEC.jobs()
        self.run = runner.start(SPEC, self.job, "f" * 64, 1, Closure(), self.be, target="box",
                                env={"EXTRA": "1"}, inputs={"token": b"secret"})

    def test_start_sets_the_record_environment_and_passes_private_inputs(self):
        rid, env, inputs = self.be.launched[0]
        self.assertEqual(rid, "demo-ffffffffffff-r1")
        self.assertEqual(json.loads(env["NIX_LAB_PARAMS"]), {"lr": 0.1})
        self.assertEqual(json.loads(env["NIX_LAB_SCHEMA"]), {"loss": {"step": "int", "value": "float"}})
        self.assertEqual(env["EXTRA"], "1")
        self.assertEqual(inputs, {"token": b"secret"})
        self.assertNotIn("secret", json.dumps(env), "a private input never travels in the environment")
        json.dumps(self.run)                                   # persistable as is

    def test_records_are_read_incrementally_complete_lines_only(self):
        self.be.files["lab/records.jsonl"] = b'{"name":"loss","data":{"step":1,"value":2.0}}\n{"name":"lo'
        rows, offset = runner.records(self.be, self.run["handle"])
        self.assertEqual([r["data"]["step"] for r in rows], [1])
        self.be.files["lab/records.jsonl"] += b'ss","data":{"step":2,"value":1.0}}\n'
        rows, offset2 = runner.records(self.be, self.run["handle"], offset)
        self.assertEqual([r["data"]["step"] for r in rows], [2])
        self.assertEqual(offset2, len(self.be.files["lab/records.jsonl"]))
        self.assertEqual(runner.records(self.be, self.run["handle"], offset2), ([], offset2))

    def test_collect_seals_a_finished_run_and_can_keep_the_workdir(self):
        self.be.files["lab/records.jsonl"] = b'{"name":"loss","data":{"step":1,"value":2.0}}\n'
        self.be.files["lab/status.json"] = b'{"exit_code": 0, "started": "s", "ended": "e"}'
        with tempfile.TemporaryDirectory() as tmp:
            m = runner.collect(SPEC, json.loads(json.dumps(self.run)), self.be, Path(tmp), remove=False,
                               extra={"lineage": "toy"}, log=lambda _: None)
            d = Path(tmp) / "demo" / "demo-ffffffffffff-r1"
            self.assertEqual(m["state"], "ok")
            self.assertEqual(m["lineage"], "toy")
            self.assertEqual(json.loads((d / "manifest.json").read_text())["records_sha256"], m["records_sha256"])
            self.assertTrue((d / "lab" / "records.jsonl").exists() and (d / "spec.json").exists())
            self.assertFalse(self.be.removed, "remove=False keeps the host workdir (checkpoints)")

    def test_a_job_with_no_status_is_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:
            m = runner.collect(SPEC, self.run, self.be, Path(tmp), log=lambda _: None)
            self.assertEqual(m["state"], "incomplete")
            self.assertFalse(self.be.removed)


if __name__ == "__main__":
    unittest.main()
