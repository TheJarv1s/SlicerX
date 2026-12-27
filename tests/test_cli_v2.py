import contextlib
import io
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from slicerx import __version__
from slicerx import cli
from slicerx.doctor import locate_engine as doctor_locate_engine
from slicerx.engine import build_plan, optimize as engine_optimize
from slicerx.project import project_config, write_project
from slicerx.receipts import OutcomeUnknownError, ReceiptConflictError, ReceiptStore
from test_engine import artifact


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

        code, out = _run_cli(["home"])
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

        code, out = _run_cli(["schema", "plan", "--format", "json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["name"], "plan")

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

    def test_inspect_modes_toon_json_and_full(self):
        sliced = self.root / "sliced.3mf"
        artifact(sliced)
        unsliced = self.root / "unsliced.3mf"
        write_project(sliced, unsliced, project_config(sliced), strip_slice=True)
        stl = self.root / "tri.stl"
        stl.write_bytes(bytes(80) + struct.pack("<I", 1) + bytes(50))

        # Sliced 3MF: TOON and JSON, compact vs full
        code, toon_c = _run_cli(["inspect", str(sliced)])
        self.assertEqual(code, 0)
        self.assertIn("mode: sliced", toon_c)
        self.assertNotIn("profile:", toon_c)

        code, toon_f = _run_cli(["inspect", str(sliced), "--full"])
        self.assertEqual(code, 0)
        self.assertIn("profile:", toon_f)

        code, json_c = _run_cli(["inspect", str(sliced), "--format", "json"])
        self.assertEqual(code, 0)
        data_c = json.loads(json_c)
        self.assertEqual(data_c["mode"], "sliced")
        self.assertNotIn("profile", data_c["metrics"])

        code, json_f = _run_cli(["inspect", str(sliced), "--format", "json", "--full"])
        self.assertEqual(code, 0)
        data_f = json.loads(json_f)
        self.assertEqual(data_f["mode"], "sliced")
        self.assertIn("profile", data_f["metrics"])

        # Unsliced 3MF: TOON and JSON, compact vs full
        for fmt in ("toon", "json"):
            for extra in ([], ["--full"]):
                code, out = _run_cli(["inspect", str(unsliced), "--format", fmt, *extra])
                self.assertEqual(code, 0)
                if fmt == "json":
                    self.assertEqual(json.loads(out)["mode"], "project_preflight")
                else:
                    self.assertIn("project_preflight", out)

        # Binary STL: TOON and JSON, compact vs full
        for fmt in ("toon", "json"):
            for extra in ([], ["--full"]):
                code, out = _run_cli(["inspect", str(stl), "--format", fmt, *extra])
                self.assertEqual(code, 0)
                if fmt == "json":
                    data = json.loads(out)
                    self.assertEqual(data["mode"], "stl_preflight")
                    self.assertEqual(data["triangles"], 1)
                else:
                    self.assertIn("stl_preflight", out)
                    self.assertIn("triangles: 1", out)

    def test_plan_execute_replay_conflict_and_no_winner(self):
        source = self.root / "source.3mf"
        artifact(source)
        plan_file = self.root / "plan-ok.json"
        code, out = _run_cli([
            "plan", str(source),
            "--orientations", "original",
            "--save-plan", str(plan_file),
            "--format", "json",
        ])
        self.assertEqual(code, 0)
        self.assertTrue(plan_file.is_file())

        calls = []

        def fake_runner(args, work, timeout):
            calls.append(work.name)
            artifact(work / "sliced.3mf")
            return 0, ""

        def wrapped_optimize(*args, **kwargs):
            kwargs.setdefault("runner", fake_runner)
            return engine_optimize(*args, **kwargs)

        out_dir = self.root / "run-ok"
        with patch("slicerx.cli.locate_engine", return_value=Path("fake-orca")), \
             patch("slicerx.cli.optimize", side_effect=wrapped_optimize):
            code, out = _run_cli([
                "execute", "--plan", str(plan_file), "--out", str(out_dir),
                "--confirm", "--request-id", "req.ok", "--format", "json",
            ])
            self.assertEqual(code, 0)
            data = json.loads(out)
            self.assertEqual(data["winner"], "original")
            self.assertEqual(len(calls), 1)

            # Replay compact
            code, out_r = _run_cli([
                "execute", "--plan", str(plan_file), "--out", str(out_dir),
                "--confirm", "--request-id", "req.ok", "--format", "json",
            ])
            self.assertEqual(code, 0)
            replay_c = json.loads(out_r)
            self.assertEqual(replay_c["winner"], "original")
            self.assertNotIn("baseline_profile", replay_c)
            self.assertEqual(len(calls), 1)

            # Replay full
            code, out_rf = _run_cli([
                "execute", "--plan", str(plan_file), "--out", str(out_dir),
                "--confirm", "--request-id", "req.ok", "--format", "json", "--full",
            ])
            self.assertEqual(code, 0)
            replay_f = json.loads(out_rf)
            self.assertTrue(replay_f["replayed"])
            self.assertIn("baseline_profile", replay_f)
            self.assertEqual(len(calls), 1)

        # Conflict: different params_sha256 with same request_id -> exit 2
        plan_time = self.root / "plan-time.json"
        code, _ = _run_cli([
            "plan", str(source),
            "--orientations", "original",
            "--objective", "time",
            "--save-plan", str(plan_time),
            "--format", "json",
        ])
        self.assertEqual(code, 0)
        code, out_conf = _run_cli([
            "execute", "--plan", str(plan_time), "--out", str(self.root / "run-conf"),
            "--confirm", "--request-id", "req.ok", "--format", "json",
        ])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out_conf)["status"], "error")

        # No-winner -> exit 3
        def fail_runner(args, work, timeout):
            return 1, "failed"

        def failing_optimize(*args, **kwargs):
            kwargs.setdefault("runner", fail_runner)
            return engine_optimize(*args, **kwargs)

        with patch("slicerx.cli.locate_engine", return_value=Path("fake-orca")), \
             patch("slicerx.cli.optimize", side_effect=failing_optimize):
            code, out_nw = _run_cli([
                "execute", "--plan", str(plan_file), "--out", str(self.root / "run-nowin"),
                "--confirm", "--request-id", "req.nowin", "--format", "json",
            ])
            self.assertEqual(code, 3)
            self.assertIsNone(json.loads(out_nw)["winner"])

    def test_verify_and_diff(self):
        source = self.root / "source.3mf"
        artifact(source)
        out_dir = self.root / "run-ver"

        def fake_runner(args, work, timeout):
            artifact(work / "sliced.3mf")
            return 0, ""

        engine_optimize(source, out_dir, "fake", ["original"], runner=fake_runner)

        code, out_ok = _run_cli(["verify", str(out_dir), "--source", str(source), "--format", "json"])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out_ok)["ok"])

        # Tamper source -> exit 2
        source.write_bytes(b"tampered")
        code, out_bad = _run_cli(["verify", str(out_dir), "--source", str(source), "--format", "json"])
        self.assertEqual(code, 2)
        self.assertFalse(json.loads(out_bad)["ok"])

        # Corrupted 3MF -> exit 2
        corrupt = self.root / "corrupt.3mf"
        corrupt.write_bytes(b"not a zip")
        code, _ = _run_cli(["verify", str(corrupt), "--format", "json"])
        self.assertEqual(code, 2)

        # Diff two sliced 3MFs in JSON and TOON
        a = self.root / "a.3mf"
        b = self.root / "b.3mf"
        artifact(a, time=100, weight=20)
        artifact(b, time=80, weight=15)
        code, diff_json = _run_cli(["diff", str(a), str(b), "--format", "json"])
        self.assertEqual(code, 0)
        diff_data = json.loads(diff_json)
        self.assertEqual(diff_data["deltas"]["seconds"], -20)
        self.assertEqual(diff_data["deltas"]["grams"], -5)

        code, diff_toon = _run_cli(["diff", str(a), str(b)])
        self.assertEqual(code, 0)
        self.assertIn("seconds: -20", diff_toon)
