import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from slicerx.jobs import Jobs
from slicerx.mcp_server import build_server
from slicerx.receipts import OutcomeUnknownError, ReceiptConflictError
from slicerx.rest import make_server


def _full_report():
    return {
        "schema": 3,
        "baseline_profile": {f"k{i}": i for i in range(45)},
        "unverified": ["surface_finish"],
        "winner": "original",
        "pareto": ["original"],
        "best_3mf": "best.3mf",
        "best_project_3mf": "best-project.3mf",
        "candidates": [
            {
                "orientation": "original",
                "group": "orientation",
                "metrics": {
                    "seconds": 100.0,
                    "grams": 12.0,
                    "model_grams": 10.0,
                    "support_grams": 1.0,
                    "tower_grams": 0.5,
                    "flush_grams": 0.5,
                    "changes": 1,
                    "warnings": [],
                    "profile": {f"k{i}": i for i in range(45)},
                    "geometry": {"objects": [{"triangles": 100}], "mesh_signatures": ["x" * 64]},
                },
                "profile_diff": {},
                "review_required": False,
                "error": None,
            }
        ],
    }


def _full_metrics():
    return _full_report()["candidates"][0]["metrics"]


class AdaptersTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.stl = self.root / "part.stl"
        self.stl.write_bytes(bytes(84))
        self.model = self.root / "part.3mf"
        self.model.write_bytes(b"fixture")
        for key in ("machine", "process", "filament"):
            (self.root / f"{key}.json").write_text("{}", encoding="utf-8")
        self.token = "a" * 32

    def _http(self, port, method, path, body=None, headers=None, auth=True):
        hdrs = {"Authorization": f"Bearer {self.token}"} if auth else {}
        if headers:
            hdrs.update(headers)
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        req = Request(f"http://127.0.0.1:{port}{path}", data=data, headers=hdrs, method=method)
        try:
            with urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read().decode("utf-8"))
            finally:
                exc.close()

    def test_rest_endpoints_and_idempotency(self):
        opt_calls = []

        def fake_opt(source, output, exe, **kwargs):
            opt_calls.append(source)
            output.mkdir()
            return {
                **_full_report(),
                "review_alternative": {
                    "name": "support-tree",
                    "group": "support",
                    "profile_diff": {"support_type": {"before": "normal(auto)", "after": "tree(auto)"}},
                    "seconds": 80.0,
                    "grams": 9.0,
                    "support_grams": 1.0,
                    "waste_grams": 0.5,
                    "changes": 0,
                    "sliced_3mf": "support-tree/sliced.3mf",
                    "vs_baseline": {"time_percent": 20.0, "material_percent": 25.0},
                },
            }

        with patch("slicerx.jobs.optimize", side_effect=fake_opt):
            with Jobs(self.root, self.root / "orca.exe") as jobs:
                server = make_server(jobs, self.token, port=0)
                port = server.server_address[1]
                self.assertEqual(server.server_address[0], "127.0.0.1")
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    # Unauthorized: missing token and wrong token
                    status, _ = self._http(port, "GET", "/health", auth=False)
                    self.assertEqual(status, 401)
                    status, _ = self._http(port, "GET", "/health", headers={"Authorization": "Bearer wrong"})
                    self.assertEqual(status, 401)
                    # Origin rejected
                    status, _ = self._http(port, "GET", "/health", headers={"Origin": "https://evil.example"})
                    self.assertEqual(status, 403)
                    # Health
                    status, health = self._http(port, "GET", "/health")
                    self.assertEqual(status, 200)
                    self.assertEqual(health, {"status": "ok", "offline_only": True})
                    # Doctor
                    status, doc = self._http(port, "GET", "/doctor")
                    self.assertEqual(status, 200)
                    self.assertIn("ok", doc)
                    # Workspace escape rejected
                    status, _ = self._http(port, "POST", "/inspect", {"path": "../escape.3mf"})
                    self.assertEqual(status, 400)
                    status, _ = self._http(port, "POST", "/plan", {"input": "../escape.stl"})
                    self.assertEqual(status, 400)
                    # Plan
                    status, plan = self._http(port, "POST", "/plan", {
                        "input": "part.stl",
                        "machine": "machine.json",
                        "process": "process.json",
                        "filament": "filament.json",
                        "orientations": ["original"],
                    })
                    self.assertEqual(status, 200)
                    self.assertEqual(plan["stage1_orientations"], ["original"])
                    # Submit with Idempotency-Key header
                    submit_body = {
                        "input": "part.stl",
                        "machine": "machine.json",
                        "process": "process.json",
                        "filament": "filament.json",
                        "orientations": ["original"],
                    }
                    status, queued = self._http(port, "POST", "/jobs", submit_body, headers={"Idempotency-Key": "idem.1"})
                    self.assertEqual(status, 202)
                    job_id = queued["job_id"]
                    jobs.wait(job_id, 5)
                    self.assertEqual(len(opt_calls), 1)
                    # Replay with same Idempotency-Key and body
                    status, replayed = self._http(port, "POST", "/jobs", submit_body, headers={"Idempotency-Key": "idem.1"})
                    self.assertEqual(status, 202)
                    self.assertEqual(replayed["job_id"], job_id)
                    self.assertEqual(replayed["status"], "complete")
                    self.assertEqual(len(opt_calls), 1)
                    # Real ReceiptConflictError: same Idempotency-Key with different body -> 409
                    status, err = self._http(
                        port,
                        "POST",
                        "/jobs",
                        {**submit_body, "objective": "time"},
                        headers={"Idempotency-Key": "idem.1"},
                    )
                    self.assertEqual(status, 409)
                    self.assertIn("error", err)
                    # Conflicting Idempotency-Key vs body request_id -> 400
                    status, _ = self._http(port, "POST", "/jobs", {**submit_body, "request_id": "other.1"}, headers={"Idempotency-Key": "idem.1"})
                    self.assertEqual(status, 400)
                    # Compact vs full GET /jobs/{id}
                    status, comp = self._http(port, "GET", f"/jobs/{job_id}")
                    self.assertEqual(status, 200)
                    self.assertNotIn("baseline_profile", comp["report"])
                    self.assertEqual(comp["report"]["review_alternative"]["name"], "support-tree")
                    status, full = self._http(port, "GET", f"/jobs/{job_id}?full=1")
                    self.assertEqual(status, 200)
                    self.assertIn("baseline_profile", full["report"])
                    self.assertEqual(full["report"]["review_alternative"]["name"], "support-tree")
                    # GET /jobs list compact vs full
                    status, listing = self._http(port, "GET", "/jobs")
                    self.assertEqual(status, 200)
                    self.assertEqual(len(listing["jobs"]), 1)
                    self.assertNotIn("baseline_profile", listing["jobs"][0]["report"])
                    status, listing_full = self._http(port, "GET", "/jobs?full=1")
                    self.assertEqual(status, 200)
                    self.assertIn("baseline_profile", listing_full["jobs"][0]["report"])
                    # POST /inspect compact vs full
                    with patch.object(jobs, "inspect", return_value=_full_metrics()):
                        status, insp_c = self._http(port, "POST", "/inspect", {"path": "part.3mf"})
                        self.assertEqual(status, 200)
                        self.assertNotIn("profile", insp_c)
                        status, insp_f = self._http(port, "POST", "/inspect?full=1", {"path": "part.3mf"})
                        self.assertEqual(status, 200)
                        self.assertIn("profile", insp_f)
                    # POST /verify & POST /diff
                    with patch.object(jobs, "verify", return_value={"ok": True, "checks": []}):
                        status, ver = self._http(port, "POST", "/verify", {"target": "part.3mf"})
                        self.assertEqual(status, 200)
                        self.assertTrue(ver["ok"])
                    with patch.object(jobs, "diff", return_value={"deltas": {"seconds": 0}}):
                        status, dif = self._http(port, "POST", "/diff", {"baseline": "part.3mf", "candidate": "part.3mf"})
                        self.assertEqual(status, 200)
                        self.assertEqual(dif["deltas"]["seconds"], 0)
                    # POST /plan accepts warning_policy and rejects conflicting allow_warnings
                    status, plan_strict = self._http(port, "POST", "/plan", {
                        "input": "part.stl",
                        "machine": "machine.json",
                        "process": "process.json",
                        "filament": "filament.json",
                        "orientations": ["original"],
                        "warning_policy": "strict",
                    })
                    self.assertEqual(status, 200)
                    self.assertEqual(plan_strict["warning_policy"], "strict")
                    status, _ = self._http(port, "POST", "/plan", {
                        "input": "part.stl",
                        "machine": "machine.json",
                        "process": "process.json",
                        "filament": "filament.json",
                        "orientations": ["original"],
                        "warning_policy": "strict",
                        "allow_warnings": True,
                    })
                    self.assertEqual(status, 400)
                    # ReceiptConflictError when warning_policy changes under same Idempotency-Key -> 409
                    status, _ = self._http(
                        port,
                        "POST",
                        "/jobs",
                        {**submit_body, "warning_policy": "strict"},
                        headers={"Idempotency-Key": "idem.1"},
                    )
                    self.assertEqual(status, 409)
                    # OutcomeUnknownError -> 409
                    with patch.object(jobs, "submit", side_effect=OutcomeUnknownError("uncertain outcome")):
                        status, err = self._http(port, "POST", "/jobs", submit_body, headers={"Idempotency-Key": "idem.unk"})
                        self.assertEqual(status, 409)
                        self.assertEqual(err["status"], "outcome-unknown")
                        self.assertIn("uncertain outcome", err["error"])
                finally:
                    server.shutdown()
                    server.server_close()

    def test_mcp_tools_registered_and_compact(self):
        with Jobs(self.root, self.root / "orca.exe") as jobs:
            server = build_server(jobs)
            tools = {t.name: t.fn for t in server._tool_manager.list_tools()}
            self.assertEqual(
                set(tools),
                {
                    "slicerx_submit",
                    "slicerx_status",
                    "slicerx_inspect",
                    "slicerx_doctor",
                    "slicerx_plan",
                    "slicerx_verify",
                    "slicerx_diff",
                },
            )
            with patch.object(jobs, "inspect", return_value=_full_metrics()):
                self.assertNotIn("profile", tools["slicerx_inspect"]("part.3mf"))
                self.assertIn("profile", tools["slicerx_inspect"]("part.3mf", full=True))
            with patch.object(jobs, "status", return_value={"job_id": "a" * 32, "status": "complete", "report": _full_report()}):
                self.assertNotIn("baseline_profile", tools["slicerx_status"]("a" * 32)["report"])
                self.assertIn("baseline_profile", tools["slicerx_status"]("a" * 32, full=True)["report"])
            alt = {
                "name": "support-tree",
                "group": "support",
                "profile_diff": {"support_type": {"before": "normal(auto)", "after": "tree(auto)"}},
                "seconds": 80.0,
                "grams": 9.0,
                "support_grams": 1.0,
                "waste_grams": 0.5,
                "changes": 0,
                "sliced_3mf": "support-tree/sliced.3mf",
                "vs_baseline": {"time_percent": 20.0, "material_percent": 25.0},
            }
            rep_with_alt = {**_full_report(), "review_alternative": alt}
            with patch.object(jobs, "status", return_value={"job_id": "c" * 32, "status": "complete", "report": rep_with_alt}):
                self.assertEqual(tools["slicerx_status"]("c" * 32)["report"]["review_alternative"]["name"], "support-tree")
                self.assertEqual(tools["slicerx_status"]("c" * 32, full=True)["report"]["review_alternative"]["name"], "support-tree")
            self.assertIn("ok", tools["slicerx_doctor"]())
            plan = tools["slicerx_plan"](
                "part.stl",
                orientations=["original"],
                machine="machine.json",
                process="process.json",
                filament="filament.json",
                warning_policy="strict",
            )
            self.assertEqual(plan["stage1_orientations"], ["original"])
            self.assertEqual(plan["warning_policy"], "strict")
            with patch.object(jobs, "submit", return_value={"job_id": "b" * 32, "status": "queued"}) as mock_submit:
                tools["slicerx_submit"](
                    "part.stl",
                    orientations=["original"],
                    machine="machine.json",
                    process="process.json",
                    filament="filament.json",
                    warning_policy="allow",
                )
                self.assertEqual(mock_submit.call_args.kwargs["warning_policy"], "allow")
            with patch.object(jobs, "verify", return_value={"ok": True}):
                self.assertTrue(tools["slicerx_verify"]("part.3mf")["ok"])
            with patch.object(jobs, "diff", return_value={"deltas": {}}):
                self.assertEqual(tools["slicerx_diff"]("part.3mf", "part.3mf"), {"deltas": {}})
