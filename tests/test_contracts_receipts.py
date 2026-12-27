import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from slicerx import cli
from slicerx.contracts import OPERATIONS, get_operation_schema, search_operations, validate_request_id
from slicerx.doctor import _strip_ansi, run_doctor
from slicerx.geometry import rotate_project
from slicerx.receipts import OutcomeUnknownError, ReceiptConflictError, ReceiptStore, pid_is_alive


class ContractsTest(unittest.TestCase):
    def test_registry(self):
        names = {"doctor", "inspect", "plan", "optimize", "execute", "verify", "diff", "export-candidate", "jobs"}
        self.assertEqual(set(OPERATIONS), names)
        self.assertEqual({entry["name"] for entry in search_operations(None)}, names)
        self.assertIn("verify", [entry["name"] for entry in search_operations("verify")])
        for name in names:
            self.assertTrue({"name", "summary", "mutates_files", "exit_codes", "input_schema",
                             "output_summary_fields"} <= get_operation_schema(name).keys())
        with self.assertRaises(ValueError):
            get_operation_schema("missing")

    def test_request_ids(self):
        for value in ("Ab.c_9-0", "a" * 64):
            self.assertEqual(validate_request_id(value), value)
        for value in ("abc", "abcd\n", "../temp", "кириллица", "a" * 65):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_request_id(value)

    @patch("slicerx.doctor.subprocess.run")
    def test_doctor_checks_capabilities(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, "OrcaSlicer 2.5.4\n--export-statistics", "")
        with tempfile.TemporaryDirectory() as directory:
            result = run_doctor(sys.executable, directory)
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual(result["orca_version"], "2.5.4")
        self.assertTrue(result["export_statistics"])
        self.assertTrue(result["workspace_writable"])
        for call in run.call_args_list:
            self.assertIn(call.args[0][-1], ("--help", "--version"))
            self.assertEqual(call.kwargs["timeout"], 10)

    @patch("slicerx.doctor.subprocess.run", side_effect=subprocess.TimeoutExpired("orca", 10))
    def test_doctor_reports_timeout(self, _run):
        with tempfile.TemporaryDirectory() as directory:
            result = run_doctor(sys.executable, Path(directory) / "missing")
        self.assertFalse(result["ok"])
        self.assertFalse(result["workspace_writable"])
        self.assertTrue(result["errors"])

    @patch("slicerx.doctor.subprocess.run")
    def test_doctor_parses_help_header_without_version_call(self, run):
        samples = [
            "OrcaSlicer-2.5.5:\nUsage: orca-slicer\n--export-statistics\n",
            _strip_ansi("\x1b[2J\x1b[m\x1b[HOrcaSlicer\x1b]0;python.exe\x07\x1b[?25h\x1b[25l\x1b[HOrcaSlicer-2.5.5:\x1b[84X\r\n--export-statistics\r\n"),
        ]
        for stdout in samples:
            with self.subTest(stdout=stdout[:30]):
                run.reset_mock()
                run.return_value = subprocess.CompletedProcess([], 0, stdout, "")
                result = run_doctor(sys.executable)
                self.assertTrue(result["ok"], result["errors"])
                self.assertEqual(result["orca_version"], "2.5.5")
                self.assertTrue(result["export_statistics"])
                self.assertEqual(run.call_count, 1)
                self.assertEqual(run.call_args.args[0][-1], "--help")

    @patch("slicerx.doctor.subprocess.run")
    def test_doctor_skips_version_on_help_param_error(self, run):
        run.return_value = subprocess.CompletedProcess([], 2, "setup params error\n", "")
        result = run_doctor(sys.executable)
        self.assertEqual(run.call_count, 1)
        self.assertFalse(result["ok"])

    @patch("slicerx.doctor.subprocess.run")
    def test_doctor_cli_json_output_is_clean(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, "OrcaSlicer-2.5.5:\n--export-statistics\n", "")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cli.main(["doctor", "--orca", sys.executable, "--format", "json"])
        self.assertEqual(code, 0)
        parsed = json.loads(buf.getvalue())
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["orca_version"], "2.5.5")
        self.assertTrue(parsed["export_statistics"])

    def test_rotate_discards_slice_metadata(self):
        model = ('<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
                 '<build><item objectid="1"/></build></model>')
        with tempfile.TemporaryDirectory() as directory:
            source, result = (Path(directory) / name for name in ("in.3mf", "out.3mf"))
            with ZipFile(source, "w") as archive:
                archive.writestr("3D/3dmodel.model", model)
                archive.writestr("Metadata/slice_info.config", "<config/>")
            rotate_project(source, result, "x90")
            with ZipFile(result) as archive:
                self.assertNotIn("Metadata/slice_info.config", archive.namelist())
                self.assertIn(b"transform=", archive.read("3D/3dmodel.model"))


class ReceiptsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name) / ".slicerx-receipts"
        self.store = ReceiptStore(self.directory)

    def test_replay_terminal_results(self):
        for status in ("complete", "failed", "no_winner"):
            receipt, replay = self.store.begin(status, "input", "params", "out")
            self.assertFalse(replay)
            self.assertEqual(receipt["pid"], os.getpid())
            self.store.finish(status, status, {"job_id": "job"}, error="failed" if status == "failed" else None)
            saved, replay = ReceiptStore(self.directory).begin(status, "input", "params", "another")
            self.assertTrue(replay)
            self.assertEqual(saved["status"], status)
            self.assertEqual(saved["result_summary"]["job_id"], "job")
            self.assertEqual(saved["output_dir"], "out")

    def test_conflicts(self):
        self.store.begin("test", "input", "params", "out")
        with self.assertRaisesRegex(ReceiptConflictError, "currently running"):
            self.store.begin("test", "input", "params", "out")
        self.store.finish("test", "complete")
        for input_hash, param_hash in (("changed", "params"), ("input", "changed")):
            with self.assertRaises(ReceiptConflictError):
                self.store.begin("test", input_hash, param_hash, "out")

    def test_dead_process(self):
        self.assertTrue(pid_is_alive(os.getpid()))
        with subprocess.Popen([sys.executable, "-c", "pass"]) as child:
            child.wait(timeout=10)
        self.assertFalse(pid_is_alive(child.pid))
        receipt, _ = self.store.begin("dead", "input", "params", "out")
        receipt["pid"] = child.pid
        path = self.directory / "dead.json"
        path.write_text(json.dumps(receipt), encoding="utf-8")
        for _ in range(2):
            with self.assertRaises(OutcomeUnknownError):
                self.store.begin("dead", "input", "params", "out")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["status"], "outcome-unknown")

    def test_atomic_begin_and_failed_transition(self):
        with patch("slicerx.receipts.json.dump", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.store.begin("atomic.begin", "input", "params", "out")
        self.assertFalse((self.directory / "atomic.begin.json").exists())

        self.store.begin("atomic.fail", "input", "params", "out")
        closed = self.store.finish("atomic.fail", "failed", {"status": "failed", "error": "prep boom"}, error="prep boom")
        self.assertEqual((closed["status"], closed["error"]), ("failed", "prep boom"))
        saved, replay = ReceiptStore(self.directory).begin("atomic.fail", "input", "params", "other")
        self.assertTrue(replay)
        self.assertEqual((saved["status"], saved["error"]), ("failed", "prep boom"))
        files = {p.name for p in self.directory.iterdir()}
        self.assertEqual(files, {".lock", "atomic.fail.json"})

