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

