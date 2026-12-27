import json
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from slicerx.jobs import Jobs
from slicerx.receipts import OutcomeUnknownError, ReceiptConflictError


class JobPersistenceTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.exe = self.root / "orca.exe"
        self.model = self.root / "part.stl"
        self.model.write_bytes(bytes(84))
        self.opts = {"machine": "machine.json", "process": "process.json", "filament": "filament.json"}
        for path in self.opts.values():
            (self.root / path).write_text("{}")
        self.opts["orientations"] = ["original"]

    @staticmethod
    def fake(source, output, exe, **kwargs):
        output.mkdir()
        return {"winner": "original", "input": str(source), "workers": kwargs["workers"]}

    def test_running_then_restart_replay(self):
        started, release = Event(), Event()

        def run(*args, **kwargs):
            started.set()
            if not release.wait(5):
                raise ValueError("Test timeout")
            return self.fake(*args, **kwargs)

        with patch("slicerx.jobs.optimize", side_effect=run) as optimize:
            with Jobs(self.root, self.exe) as jobs:
                queued = jobs.submit("part.stl", request_id="job.one", workers=2, **self.opts)
                job = queued["job_id"]
                self.assertEqual(queued["status"], "queued")
                try:
                    self.assertTrue(started.wait(5))
                    state = json.loads((jobs.output / job / "state.json").read_text())
                    self.assertEqual(state["status"], "running")
                    self.assertEqual(state["request_id"], "job.one")
                    self.assertTrue({"created_at", "updated_at", "pid", "error"} <= state.keys())
                    with self.assertRaises(ReceiptConflictError):
                        jobs.submit("part.stl", request_id="job.one", workers=2, **self.opts)
                finally:
                    release.set()
                finished = jobs.wait(job, 5)
            with Jobs(self.root, self.exe) as restarted:
                self.assertEqual(restarted.list_jobs(), [finished])
                self.assertEqual(restarted.submit("part.stl", request_id="job.one", workers=2, **self.opts), finished)
                self.assertEqual(finished["report"]["workers"], 2)
                with self.assertRaises(ReceiptConflictError):
                    restarted.submit("part.stl", request_id="job.one", workers=1, **self.opts)
            self.assertEqual(optimize.call_count, 1)

    def test_dead_process(self):
        job = "a" * 32
        with Jobs(self.root, self.exe) as jobs:
            dest = jobs.output / job
            dest.mkdir()
            state = {"job_id": job, "status": "running", "pid": 0, "request_id": "dead.one",
                     "created_at": "", "updated_at": "", "error": None}
            path = dest / "state.json"
            path.write_text(json.dumps(state))
        with Jobs(self.root, self.exe) as restarted:
            self.assertEqual(restarted.status(job)["status"], "outcome-unknown")
            self.assertEqual(json.loads(path.read_text())["status"], "outcome-unknown")
            with patch.object(restarted.receipts, "begin", side_effect=OutcomeUnknownError):
                with self.assertRaises(OutcomeUnknownError):
                    restarted.submit("part.stl", request_id="dead.one", **self.opts)

    def test_failed_receipt_replays(self):
        with patch("slicerx.jobs.optimize", side_effect=ValueError("Invalid slice")) as optimize:
            with Jobs(self.root, self.exe) as jobs:
                queued = jobs.submit("part.stl", request_id="fail.1", **self.opts)
                failed = jobs.wait(queued["job_id"], 5)
                self.assertEqual((failed["status"], failed["error"]), ("failed", "Invalid slice"))
                self.assertEqual(jobs.submit("part.stl", request_id="fail.1", **self.opts), failed)
                self.assertEqual(optimize.call_count, 1)

    def test_verify_diff_doctor_and_plan(self):
        with Jobs(self.root, self.exe) as jobs:
            self.assertEqual(jobs.plan("part.stl", **self.opts)["stage1_orientations"], ["original"])
            self.assertFalse(jobs.doctor()["ok"])
            model = self.root / "part.3mf"
            model.touch()
            with patch("slicerx.jobs.engine.diff_slices", return_value={"seconds": 0}) as diff:
                self.assertEqual(jobs.diff("part.3mf", "part.3mf"), {"seconds": 0})
                diff.assert_called_once_with(model, model)
            with patch("slicerx.jobs.engine.verify_target", return_value={"ok": True}) as verify:
                self.assertTrue(jobs.verify("part.3mf", "part.stl")["ok"])
                verify.assert_called_once_with(model, self.model, check_report_source=False)

    def test_reject_outside_paths(self):
        with Jobs(self.root, self.exe) as jobs:
            for fn, args in [(jobs.verify, ("../part.3mf",)), (jobs.verify, (str(self.root),)),
                             (jobs.diff, ("../outside.3mf", "part.3mf")),
                             (jobs.plan, ("../part.stl",))]:
                with self.subTest(method=fn.__name__), self.assertRaises(ValueError):
                    fn(*args)
            for value in (True, 0, 5):
                with self.assertRaises(ValueError):
                    jobs.submit("part.stl", workers=value, **self.opts)

    def test_verify_ignores_outside_source_in_report(self):
        with Jobs(self.root, self.exe) as jobs:
            job = "e" * 32
            directory = jobs.output / job
            directory.mkdir()
            report = {"input": str(self.root.parent / "outside.3mf")}
            (directory / "report.json").write_text(json.dumps(report))
            with patch("slicerx.jobs.engine.verify_target") as verify:
                jobs.verify(job)
                verify.assert_called_once_with(directory, None, check_report_source=False)

    def test_tampered_queued_input_fails_without_running_slicer(self):
        started, release = Event(), Event()
        blocker_model = self.root / "blocker.stl"
        blocker_model.write_bytes(bytes(84))

        def blocker(*args, **kwargs):
            started.set()
            if not release.wait(5):
                raise ValueError("Test timeout")
            return self.fake(*args, **kwargs)

        with patch("slicerx.jobs.optimize", side_effect=blocker) as optimize:
            with Jobs(self.root, self.exe) as jobs:
                first = jobs.submit("blocker.stl", request_id="block.1", **self.opts)
                try:
                    self.assertTrue(started.wait(5))
                    queued_with_id = jobs.submit("part.stl", request_id="tamper.input", **self.opts)
                    queued_plain = jobs.submit("part.stl", **self.opts)
                    self.model.write_bytes(b"X" * 84)
                finally:
                    release.set()

                self.assertEqual(jobs.wait(first["job_id"], 5)["status"], "complete")
                failed_with_id = jobs.wait(queued_with_id["job_id"], 5)
                failed_plain = jobs.wait(queued_plain["job_id"], 5)

                self.assertEqual(optimize.call_count, 1)
                for result in (failed_with_id, failed_plain):
                    self.assertEqual(result["status"], "failed")
                    self.assertIn("input", result["error"].lower())
                    self.assertFalse((jobs.output / result["job_id"] / "result").exists())

                receipt = json.loads((jobs.receipts.directory / "tamper.input.json").read_text(encoding="utf-8"))
                self.assertEqual(receipt["status"], "failed")
                self.assertEqual(receipt["error"], failed_with_id["error"])
                self.assertEqual(receipt["result_summary"]["status"], "failed")

                with self.assertRaises(ReceiptConflictError):
                    jobs.submit("part.stl", request_id="tamper.input", **self.opts)

    def test_tampered_queued_profile_fails_without_running_slicer(self):
        started, release = Event(), Event()
        (self.root / "blocker-process.json").write_text("{}", encoding="utf-8")
        blocker_opts = {**self.opts, "process": "blocker-process.json"}

        def blocker(*args, **kwargs):
            started.set()
            if not release.wait(5):
                raise ValueError("Test timeout")
            return self.fake(*args, **kwargs)

        with patch("slicerx.jobs.optimize", side_effect=blocker) as optimize:
            with Jobs(self.root, self.exe) as jobs:
                first = jobs.submit("part.stl", request_id="block.2", **blocker_opts)
                try:
                    self.assertTrue(started.wait(5))
                    queued = jobs.submit("part.stl", request_id="tamper.profile", **self.opts)
                    (self.root / "process.json").write_text('{"layer_height":"0.28"}', encoding="utf-8")
                finally:
                    release.set()

                self.assertEqual(jobs.wait(first["job_id"], 5)["status"], "complete")
                failed = jobs.wait(queued["job_id"], 5)

                self.assertEqual(optimize.call_count, 1)
                self.assertEqual(failed["status"], "failed")
                self.assertIn("process", failed["error"].lower())
                self.assertFalse((jobs.output / queued["job_id"] / "result").exists())

                receipt = json.loads((jobs.receipts.directory / "tamper.profile.json").read_text(encoding="utf-8"))
                self.assertEqual(receipt["status"], "failed")
                self.assertEqual(receipt["error"], failed["error"])

    def test_submit_prep_failures_close_receipt_atomically(self):
        with patch("slicerx.jobs.optimize", side_effect=self.fake) as optimize:
            with Jobs(self.root, self.exe) as jobs:
                with patch.object(Path, "mkdir", side_effect=OSError("cannot create job dir")):
                    with self.assertRaisesRegex(OSError, "cannot create job dir"):
                        jobs.submit("part.stl", request_id="prep.mkdir", **self.opts)
                mkdir_receipt = json.loads((jobs.receipts.directory / "prep.mkdir.json").read_text(encoding="utf-8"))
                self.assertEqual(mkdir_receipt["status"], "failed")
                self.assertEqual(mkdir_receipt["error"], "cannot create job dir")
                replayed_mkdir = jobs.submit("part.stl", request_id="prep.mkdir", **self.opts)
                self.assertEqual((replayed_mkdir["status"], replayed_mkdir["error"]), ("failed", "cannot create job dir"))

                with patch("slicerx.jobs._write_json", side_effect=OSError("cannot write state")):
                    with self.assertRaisesRegex(OSError, "cannot write state"):
                        jobs.submit("part.stl", request_id="prep.state", **self.opts)
                state_receipt = json.loads((jobs.receipts.directory / "prep.state.json").read_text(encoding="utf-8"))
                self.assertEqual(state_receipt["status"], "failed")
                self.assertEqual(state_receipt["error"], "cannot write state")
                replayed_state = jobs.submit("part.stl", request_id="prep.state", **self.opts)
                self.assertEqual((replayed_state["status"], replayed_state["error"]), ("failed", "cannot write state"))

                with patch.object(jobs.pool, "submit", side_effect=RuntimeError("executor down")):
                    with self.assertRaisesRegex(RuntimeError, "executor down"):
                        jobs.submit("part.stl", request_id="prep.pool", **self.opts)
                pool_receipt = json.loads((jobs.receipts.directory / "prep.pool.json").read_text(encoding="utf-8"))
                self.assertEqual(pool_receipt["status"], "failed")
                self.assertEqual(pool_receipt["error"], "executor down")
                job_id = pool_receipt["result_summary"]["job_id"]
                self.assertEqual(jobs.status(job_id)["status"], "failed")
                replayed_pool = jobs.submit("part.stl", request_id="prep.pool", **self.opts)
                self.assertEqual((replayed_pool["status"], replayed_pool["error"]), ("failed", "executor down"))

            self.assertEqual(optimize.call_count, 0)

    def test_run_state_write_failure_before_optimize_closes_receipt(self):
        from slicerx.jobs import _write_json as real_write_json

        calls = 0

        def fail_on_running_write(path, value):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("state update failed")
            return real_write_json(path, value)

        with patch("slicerx.jobs.optimize", side_effect=self.fake) as optimize:
            with patch("slicerx.jobs._write_json", side_effect=fail_on_running_write):
                with Jobs(self.root, self.exe) as jobs:
                    queued = jobs.submit("part.stl", request_id="run.state.fail", **self.opts)
                    failed = jobs.wait(queued["job_id"], 5)
                    self.assertEqual(failed["status"], "failed")
                    self.assertEqual(failed["error"], "state update failed")
                    receipt = json.loads((jobs.receipts.directory / "run.state.fail.json").read_text(encoding="utf-8"))
                    self.assertEqual(receipt["status"], "failed")
                    self.assertEqual(receipt["error"], "state update failed")
            self.assertEqual(optimize.call_count, 0)

