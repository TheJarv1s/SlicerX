import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from slicerx import __version__
from slicerx import cli
from slicerx.doctor import locate_engine as doctor_locate_engine
from slicerx.engine import build_plan
from slicerx.receipts import OutcomeUnknownError, ReceiptConflictError, ReceiptStore


def _run_cli(argv):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli.main(argv)
    return code, buf.getvalue()


class CliV2Test(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.stl = self.root / "part.stl"
        self.stl.write_bytes(bytes(84))
        self.profiles = {}
        for key in ("machine", "process", "filament"):
            p = self.root / f"{key}.json"
            p.write_text("{}", encoding="utf-8")
            self.profiles[key] = p

    def test_locate_engine_reexported(self):
        self.assertIs(cli.locate_engine, doctor_locate_engine)

    def test_no_orca_commands(self):
        code, out = _run_cli([])
        self.assertEqual(code, 0)
        self.assertIn("slicerx", out)
        self.assertIn("next: slicerx doctor", out)

        code, out = _run_cli(["--version"])
        self.assertEqual(code, 0)
        self.assertIn(__version__, out)

        code, out = _run_cli(["operations", "--format", "json"])
        self.assertEqual(code, 0)
        ops = json.loads(out)["operations"]
        self.assertIn("optimize", [o["name"] for o in ops])

        code, out = _run_cli(["--format", "json", "operations", "--query", "verify"])
        self.assertEqual(code, 0)
        self.assertEqual([o["name"] for o in json.loads(out)["operations"]], ["verify"])

        code, out = _run_cli(["schema", "optimize", "--format", "json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["name"], "optimize")

        code, out = _run_cli(["schema", "nonexistent", "--format", "json"])
        self.assertEqual(code, 2)
        self.assertIn("Unknown operation", json.loads(out)["error"])

    def test_plan_save_and_optimize_dry_run(self):
        plan_file = self.root / "plan.json"
        code, out = _run_cli([
            "plan", str(self.stl),
            "--machine", str(self.profiles["machine"]),
            "--process", str(self.profiles["process"]),
            "--filament", str(self.profiles["filament"]),
            "--orientations", "original",
            "--save-plan", str(plan_file),
            "--format", "json",
        ])
        self.assertEqual(code, 0)
        self.assertTrue(plan_file.is_file())
        saved = json.loads(plan_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["stage1_orientations"], ["original"])
        self.assertIn("profiles", saved)

        code, out = _run_cli([
            "optimize", str(self.stl),
            "--machine", str(self.profiles["machine"]),
            "--process", str(self.profiles["process"]),
            "--filament", str(self.profiles["filament"]),
            "--orientations", "original",
            "--dry-run",
            "--format", "json",
        ])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["input_sha256"], saved["input_sha256"])

    def test_execute_requires_confirm_and_request_id(self):
        plan_file = self.root / "plan.json"
        plan = build_plan(
            self.stl,
            orientations=["original"],
            machine=self.profiles["machine"],
            process=self.profiles["process"],
            filament=self.profiles["filament"],
        )
        plan["profiles"] = {k: str(v) for k, v in self.profiles.items()}
        plan_file.write_text(json.dumps(plan), encoding="utf-8")
        out_dir = self.root / "run-out"

        code, out = _run_cli(["execute", "--plan", str(plan_file), "--out", str(out_dir), "--request-id", "req.1", "--format", "json"])
        self.assertEqual(code, 2)
        self.assertIn("--confirm", json.loads(out)["error"])

        code, out = _run_cli(["execute", "--plan", str(plan_file), "--out", str(out_dir), "--confirm", "--format", "json"])
        self.assertEqual(code, 2)
        self.assertIn("--request-id", json.loads(out)["error"])

    def test_execute_replayed_failed_with_none_summary_returns_2(self):
        plan_file = self.root / "plan.json"
        plan = build_plan(
            self.stl,
            orientations=["original"],
            machine=self.profiles["machine"],
            process=self.profiles["process"],
            filament=self.profiles["filament"],
        )
        plan["profiles"] = {k: str(v) for k, v in self.profiles.items()}
        plan_file.write_text(json.dumps(plan), encoding="utf-8")
        out_dir = self.root / "run-out"

        import hashlib
        params_key = hashlib.sha256(f"{plan['params_sha256']}:1".encode()).hexdigest()
        store = ReceiptStore(self.root / ".slicerx-receipts")
        store.begin("fail.replay", plan["input_sha256"], params_key, out_dir)
        store.finish("fail.replay", "failed", result_summary=None, error="boom on previous run")

        with patch("slicerx.cli.optimize") as opt_mock:
            code, out = _run_cli([
                "execute", "--plan", str(plan_file), "--out", str(out_dir),
                "--confirm", "--request-id", "fail.replay", "--format", "json",
            ])
            opt_mock.assert_not_called()
        self.assertEqual(code, 2)
        data = json.loads(out)
        self.assertEqual(data["status"], "failed")
        self.assertEqual(data["error"], "boom on previous run")
        self.assertTrue(data["replayed"])

    def test_execute_conflict_and_outcome_unknown_exit_codes(self):
        plan_file = self.root / "plan.json"
        plan = build_plan(
            self.stl,
            orientations=["original"],
            machine=self.profiles["machine"],
            process=self.profiles["process"],
            filament=self.profiles["filament"],
        )
        plan["profiles"] = {k: str(v) for k, v in self.profiles.items()}
        plan_file.write_text(json.dumps(plan), encoding="utf-8")
        out_dir = self.root / "run-out"

        with patch("slicerx.cli.ReceiptStore.begin", side_effect=ReceiptConflictError("conflict")):
            code, out = _run_cli([
                "execute", "--plan", str(plan_file), "--out", str(out_dir),
                "--confirm", "--request-id", "req.conf", "--format", "json",
            ])
        self.assertEqual(code, 2)
        self.assertIn("conflict", json.loads(out)["error"])

        with patch("slicerx.cli.ReceiptStore.begin", side_effect=OutcomeUnknownError("unknown")):
            code, out = _run_cli([
                "execute", "--plan", str(plan_file), "--out", str(out_dir),
                "--confirm", "--request-id", "req.unk", "--format", "json",
            ])
        self.assertEqual(code, 4)
        self.assertEqual(json.loads(out)["status"], "outcome-unknown")

    def test_jobs_list_and_receipt_without_orca(self):
        code, out = _run_cli(["jobs", "list", "--workspace", str(self.root), "--format", "json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["jobs"], [])

        store = ReceiptStore(self.root / ".slicerx-jobs" / ".slicerx-receipts")
        store.begin("job.rcpt", "a" * 64, "b" * 64, self.root / "out")
        store.finish("job.rcpt", "complete", result_summary={"winner": "original"}, error=None)

        code, out = _run_cli(["jobs", "receipt", "job.rcpt", "--workspace", str(self.root), "--format", "json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["status"], "complete")
