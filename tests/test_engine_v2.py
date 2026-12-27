import json
from pathlib import Path
import struct
import tempfile
from threading import Event
import unittest
from zipfile import ZipFile

from slicerx.engine import SliceError, build_plan, diff_slices, inspect_source, optimize, verify_target
from slicerx.project import project_config, write_project
from test_engine import artifact


class EngineV2Tests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "source.3mf"
        artifact(self.source)

    def test_parallel_stage_one_keeps_plan_order(self):
        y_finished = Event()
        started = []

        def runner(args, work, timeout):
            started.append(work.name)
            if work.name == "x90":
                self.assertTrue(y_finished.wait(5))
            artifact(work / "sliced.3mf")
            if work.name == "y90":
                y_finished.set()
            return 0, ""

        result = optimize(self.source, self.root / "result", "fake", ["x90", "y90"],
                          runner=runner, workers=2)
        self.assertEqual(started[0], "original")
        self.assertEqual([c["orientation"] for c in result["candidates"]], ["original", "x90", "y90"])
        self.assertEqual(result["schema"], 3)
        self.assertTrue(result["candidates"][0]["geometry_verified"])
        self.assertEqual(result["candidates"][0]["profile_diff"], {})
        self.assertEqual(result["baseline_profile"]["printer_model"], "Bambu Lab P1S")
        self.assertTrue(verify_target(self.root / "result", self.source)["ok"])
        self.source.write_bytes(b"modified")
        self.assertFalse(verify_target(self.root / "result", self.source)["ok"])

    def test_parallel_stage_two_keeps_plan_order(self):
        support_finished = Event()
        def runner(args, work, timeout):
            if work.name == "layout-rotate":
                self.assertTrue(support_finished.wait(5))
            artifact(work / "sliced.3mf")
            if work.name == "support-tree":
                support_finished.set()
            return 0, ""
        result = optimize(self.source, self.root / "result", "fake", ["original"],
                          runner=runner, workers=2, search="full", budget=3)
        self.assertEqual([c["orientation"] for c in result["candidates"]],
                         ["original", "layout-rotate", "support-tree"])

    def test_failed_original_stops_both_stages(self):
        calls = []
        def fail(args, work, timeout):
            calls.append(work.name)
            return 1, "failed"
        result = optimize(self.source, self.root / "result", "fake", runner=fail,
                          search="full", workers=2)
        self.assertEqual(calls, ["original"])
        self.assertFalse(result["candidates"][0]["geometry_verified"])
        self.assertIsNone(result["winner"])

    def test_changed_input_rejected_before_output_creation(self):
        plan = build_plan(self.source)
        artifact(self.source, time=380)
        output = self.root / "output"
        with self.assertRaisesRegex(SliceError, "submitted plan"):
            optimize(self.source, output, "fake", _expected_plan=(plan["input_sha256"], plan["params_sha256"]))
        self.assertFalse(output.exists())

    def test_changed_profile_prevents_publication(self):
        source = self.root / "source.stl"
        source.write_bytes(b"solid input")
        profile = self.root / "process.json"
        profile.write_text("{}")
        options = dict(machine=profile, process=profile, filament=profile, orientations=["original"])
        plan = build_plan(source, **options)
        def runner(args, work, timeout):
            artifact(work / "sliced.3mf")
            profile.write_text('{"layer_height":"0.24"}')
            return 0, ""
        output = self.root / "result"
        with self.assertRaisesRegex(SliceError, "submitted plan"):
            optimize(source, output, "fake", runner=runner, **options,
                     _expected_plan=(plan["input_sha256"], plan["params_sha256"]))
        self.assertFalse((output / "best.3mf").exists())
        self.assertFalse((output / "report.json").exists())

    def test_worker_validation(self):
        for value in (True, 0, 5, 2.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                optimize(self.source, self.root / "result", "fake", workers=value)
        self.assertFalse((self.root / "result").exists())

    def test_inspect_and_verify_modes(self):
        self.assertEqual(inspect_source(self.source)["mode"], "sliced")
        project = self.root / "editable.3mf"
        write_project(self.source, project, project_config(self.source), strip_slice=True)
        preflight = inspect_source(project)
        self.assertEqual((preflight["mode"], preflight["triangles"]), ("project_preflight", 1))
        self.assertEqual(verify_target(project)["checks"][0]["mode"], "project_preflight")
        stl = self.root / "triangle.stl"
        stl.write_bytes(bytes(80) + struct.pack("<I", 1) + bytes(50))
        stl_info = inspect_source(stl)
        self.assertEqual(
            {k: stl_info[k] for k in ("mode", "size_bytes", "triangles", "path")},
            {"mode": "stl_preflight", "size_bytes": 134, "triangles": 1, "path": str(stl)},
        )
        self.assertIsInstance(stl_info.get("mesh_health"), dict)
        with ZipFile(project, "a") as archive:
            archive.writestr("Metadata/plate_1.gcode", "partial")
        self.assertFalse(verify_target(project)["ok"])

    def test_inspect_header_only_slice_info_is_project_preflight(self):
        project = self.root / "header-only.3mf"
        write_project(self.source, project, project_config(self.source), strip_slice=True)
        with ZipFile(project, "a") as archive:
            archive.writestr(
                "Metadata/slice_info.config",
                '<?xml version="1.0" encoding="UTF-8"?><config><header>'
                '<header_item key="X-BBL-Client-Type" value="slicer"/></header></config>',
            )
        self.assertEqual(inspect_source(project)["mode"], "project_preflight")
        self.assertTrue(verify_target(project)["ok"])

        with_plate = self.root / "plate-no-stats.3mf"
        write_project(self.source, with_plate, project_config(self.source), strip_slice=True)
        with ZipFile(with_plate, "a") as archive:
            archive.writestr(
                "Metadata/slice_info.config",
                '<?xml version="1.0" encoding="UTF-8"?><config><plate/></config>',
            )
        with self.assertRaises(SliceError):
            inspect_source(with_plate)

    def test_dry_run_and_profile_digest(self):
        plan = build_plan(self.source, budget=3)
        self.assertEqual(plan["stage1_orientations"], ["original", "x90", "x-90"])
        self.assertEqual(plan["max_slices"], 3)
        self.assertEqual(list(self.root.iterdir()), [self.source])
        stl = self.root / "model.stl"
        stl.write_bytes(b"solid input")
        profile = self.root / "profile.json"
        def make_plan():
            return build_plan(stl, machine=profile, process=profile, filament=profile)
        profile.write_text("{}")
        first = make_plan()
        profile.write_text('{"layer_height":"0.2"}')
        self.assertNotEqual(first["params_sha256"], make_plan()["params_sha256"])
        profile.write_text(json.dumps({"post_process": ["external"]}))
        with self.assertRaises(ValueError):
            make_plan()

    def test_diff(self):
        candidate = self.root / "second.3mf"
        artifact(candidate, time=87, weight=8, changes=1, warnings=["review"])
        diff = diff_slices(self.source, candidate)
        self.assertEqual(diff["deltas"]["seconds"], -13)
        self.assertEqual(diff["deltas"]["changes"], -1)
        self.assertEqual(diff["warnings_added"], ["review [level 3]"])
        self.assertEqual(diff["warnings_removed"], [])

