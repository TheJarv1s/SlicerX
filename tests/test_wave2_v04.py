"""Offline regression tests for SlicerX v0.4.0 Wave 2:
- Streaming 1st-layer G-code parser (`inspect_first_layer`)
- Adhesion risk classification (`assess_adhesion_risk`, `evaluate_adhesion_block`)
- `--allow-adhesion-risk` gating, Stage 2 `adhesion-brim` auto-rescue, and `export-candidate`
- Receipt conflicts, backward compatibility with v0.2/v0.3/v0.4-w1 plans
- MCP, REST, CLI, TOON/JSON, and Markdown formatting + `physical_adhesion` in `unverified`
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import math
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zipfile import ZipFile

from slicerx import cli
from slicerx.adhesion import assess_adhesion_risk, evaluate_adhesion_block, inspect_first_layer
from slicerx.engine import (
    UNVERIFIED,
    build_plan,
    export_candidate,
    optimize,
    read_metrics,
)
from slicerx.formatters import compact_report, render_output
from slicerx.jobs import Jobs
from slicerx.mcp_server import build_server
from slicerx.project import project_config
from slicerx.rest import make_server


def _run_cli(argv):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli.main(argv)
    return code, buf.getvalue()


def _write_sliced_3mf(
    path: Path,
    gcode: str | None,
    *,
    seconds=100.0,
    grams=10.0,
    support_grams=0.0,
    warnings=(),
    brim_type="no_brim",
    brim_width="5",
    relative_e="1",
    box_z=50.0,
):
    model_g = max(0.0, grams - support_grams)
    summary = {
        "time": seconds,
        "weight": grams,
        "filament_changes": 0,
        "filaments": [{
            "id": 1,
            "weight": grams,
            "model": {"weight": model_g},
            "support": {"weight": support_grams},
            "prime_tower": {"weight": 0.0},
            "flush": {"weight": 0.0},
        }],
    }
    meta = (
        '<config><header><header_item key="OrcaSlicer-Version" value="2.5.5"/></header>'
        '<plate><metadata key="index" value="1"/><metadata key="outside" value="false"/>'
        '<object identify_id="1" name="test" skipped="false"/>'
        '<filament id="1" used_g="10" />'
        + "".join(f'<warning msg="{w}" level="3" />' for w in warnings)
        + "</plate></config>"
    )
    cfg = {
        "printer_model": "Bambu Lab P1S",
        "filament_type": ["PLA"],
        "curr_bed_type": "Textured PEI Plate",
        "filament_diameter": ["1.75"],
        "initial_layer_print_height": "0.2",
        "initial_layer_line_width": "0.5",
        "enable_support": "0",
        "support_type": "normal(auto)",
        "brim_type": brim_type,
        "brim_width": brim_width,
        "use_relative_e_distances": relative_e,
        "gcode_flavor": "marlin",
        "before_layer_change_gcode": "G92 E0",
    }
    model_xml = (
        '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" unit="millimeter">'
        '<resources><object id="1" type="model"><mesh><vertices>'
        '<vertex x="0" y="0" z="0"/><vertex x="10" y="0" z="0"/><vertex x="0" y="10" z="0"/>'
        f'<vertex x="0" y="0" z="{box_z}"/>'
        '</vertices><triangles>'
        '<triangle v1="0" v2="2" v3="1"/><triangle v1="0" v2="1" v3="3"/>'
        '<triangle v1="1" v2="2" v3="3"/><triangle v1="2" v2="0" v3="3"/>'
        '</triangles></mesh></object></resources>'
        '<build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0" printable="1"/></build>'
        '</model>'
    )
    with ZipFile(path, "w") as z:
        z.writestr("Metadata/slice_info.config", meta)
        z.writestr(
            "Metadata/plate_1.statistics.json",
            json.dumps({"generator": "OrcaSlicer 2.5.5", "units": {"time": "s", "weight": "g"}, "summary": summary}),
        )
        if gcode is not None:
            z.writestr("Metadata/plate_1.gcode", gcode)
        z.writestr("Metadata/project_settings.config", json.dumps(cfg))
        z.writestr("3D/3dmodel.model", model_xml)


def _rect_gcode_m83(x0, y0, x1, y1, *, e_per_mm=0.04, with_brim=False, with_support=False, with_tower=False, z_max=50.0, layer2_huge=True):
    """Build Bambu-flavor OrcaSlicer 2.5.5 G-code (M83 relative E)."""
    lines = [
        "; HEADER_BLOCK_START",
        "; filament_diameter: 1.75",
        f"; max_z_height: {z_max:.2f}",
        "; HEADER_BLOCK_END",
        "M83",
        "; FEATURE: Custom",
        "G1 X0 Y0 Z0.2 F1200",
        "G1 X50 Y0 E5.0 F1200",
        "; CHANGE_LAYER",
        "; Z_HEIGHT: 0.2",
        "; LAYER_HEIGHT: 0.2",
        "G92 E0",
    ]
    if with_tower:
        lines += [
            "; FEATURE: Prime tower",
            "G1 X150 Y150 F3000",
            "G1 X170 Y150 E1.0 F1200",
        ]
    if with_support:
        lines += [
            "; FEATURE: Support",
            "G1 X200 Y200 F3000",
            "G1 X220 Y200 E0.8 F1200",
        ]
    if with_brim:
        bx0, by0, bx1, by1 = x0 - 5.0, y0 - 5.0, x1 + 5.0, y1 + 5.0
        lines += [
            "; FEATURE: Brim",
            f"G1 X{bx0:.2f} Y{by0:.2f} F3000",
            f"G1 X{bx1:.2f} Y{by0:.2f} E{abs(bx1 - bx0) * e_per_mm:.4f} F1200",
            f"G1 X{bx1:.2f} Y{by1:.2f} E{abs(by1 - by0) * e_per_mm:.4f} F1200",
            f"G1 X{bx0:.2f} Y{by1:.2f} E{abs(bx1 - bx0) * e_per_mm:.4f} F1200",
            f"G1 X{bx0:.2f} Y{by0:.2f} E{abs(by1 - by0) * e_per_mm:.4f} F1200",
        ]
    dx, dy = abs(x1 - x0), abs(y1 - y0)
    lines += [
        "; FEATURE: Outer wall",
        f"G1 X{x0:.2f} Y{y0:.2f} F3000",
        f"G1 X{x1:.2f} Y{y0:.2f} E{dx * e_per_mm:.4f} F1200",
        f"G1 X{x1:.2f} Y{y1:.2f} E{dy * e_per_mm:.4f} F1200",
        f"G1 X{x0:.2f} Y{y1:.2f} E{dx * e_per_mm:.4f} F1200",
        f"G1 X{x0:.2f} Y{y0:.2f} E{dy * e_per_mm:.4f} F1200",
    ]
    if layer2_huge:
        lines += [
            "; CHANGE_LAYER",
            "; Z_HEIGHT: 0.4",
            "; LAYER_HEIGHT: 0.2",
            "; FEATURE: Bottom surface",
            "G1 X0 Y0 F3000",
            "G1 X200 Y200 E500.0 F1200",
        ]
    return "\n".join(lines) + "\n"


def _square_gcode_m82(size=10.0, *, e_per_mm=0.04, z_max=20.0):
    """Build PrusaSlicer/Marlin-flavor G-code (M82 absolute E + G92 E0)."""
    e1 = size * e_per_mm
    e2 = 2 * e1
    e3 = 3 * e1
    e4 = 4 * e1
    return "\n".join([
        ";LAYER_CHANGE",
        ";Z:0.2",
        ";HEIGHT:0.2",
        "M82",
        "G92 E0",
        ";TYPE:Bottom surface",
        "G0 X10 Y10 F3000",
        f"G1 X{10 + size:.2f} Y10 E{e1:.4f} F1200",
        f"G1 X{10 + size:.2f} Y{10 + size:.2f} E{e2:.4f} F1200",
        "G92 E0",
        f"G1 X10 Y{10 + size:.2f} E{e1:.4f} F1200",
        f"G1 X10 Y10 E{e2:.4f} F1200",
        ";LAYER_CHANGE",
        ";Z:0.4",
        ";HEIGHT:0.2",
        ";TYPE:Outer wall",
        "G1 X100 Y100 E999.0 F1200",
        f"; max_z_height: {z_max:.2f}",
    ]) + "\n"


class Wave2FirstLayerParserTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def test_m83_bambu_flavor_separates_categories_and_stops_at_layer_2(self):
        p = self.root / "bambu.3mf"
        gcode = _rect_gcode_m83(10, 10, 30, 20, e_per_mm=0.05, with_brim=True, with_support=True, with_tower=True, z_max=60.0)
        _write_sliced_3mf(p, gcode)
        fl = inspect_first_layer(p, z_height_mm=60.0)
        self.assertIsNotNone(fl)
        self.assertAlmostEqual(fl["first_layer_height_mm"], 0.2, places=3)
        self.assertAlmostEqual(fl["model_extrusion_length_mm"], 60.0, places=2)
        fil_area = math.pi * (1.75 / 2.0) ** 2
        expected_model_area = (60.0 * 0.05 * fil_area) / 0.2
        self.assertAlmostEqual(fl["model_contact_area_mm2"], expected_model_area, delta=0.1)
        self.assertTrue(fl["has_brim"])
        self.assertGreater(fl["brim_area_mm2"], 0.0)
        self.assertGreater(fl["support_contact_area_mm2"], 0.0)
        self.assertGreater(fl["tower_area_mm2"], 0.0)
        self.assertAlmostEqual(fl["base_span_x_mm"], 20.0, places=2)
        self.assertAlmostEqual(fl["base_span_y_mm"], 10.0, places=2)
        self.assertAlmostEqual(fl["base_min_span_mm"], 10.0, places=2)
        self.assertAlmostEqual(fl["effective_min_span_mm"], 20.0, places=2)
        self.assertAlmostEqual(fl["tipping_ratio"], 3.0, places=2)

    def test_m82_marlin_flavor_with_g92_reset_and_arc_bounds(self):
        p = self.root / "marlin.3mf"
        gcode = _square_gcode_m82(10.0, e_per_mm=0.05, z_max=20.0)
        _write_sliced_3mf(p, gcode, relative_e="0")
        fl = inspect_first_layer(p, z_height_mm=20.0)
        self.assertIsNotNone(fl)
        self.assertAlmostEqual(fl["model_extrusion_length_mm"], 40.0, places=2)
        self.assertFalse(fl["has_brim"])
        self.assertAlmostEqual(fl["base_min_span_mm"], 10.0, places=2)
        self.assertAlmostEqual(fl["tipping_ratio"], 2.0, places=2)

        # Arc move G3 full semicircle should expand Y bounds beyond endpoints
        arc_gcode = "\n".join([
            "; CHANGE_LAYER",
            "; Z_HEIGHT: 0.2",
            "; LAYER_HEIGHT: 0.2",
            "M83",
            "; FEATURE: Outer wall",
            "G1 X20 Y10 F3000",
            "G3 X0 Y10 I-10 J0 E1.5 F1200",
        ]) + "\n"
        pa = self.root / "arc.3mf"
        _write_sliced_3mf(pa, arc_gcode)
        fla = inspect_first_layer(pa, z_height_mm=20.0)
        self.assertIsNotNone(fla)
        self.assertAlmostEqual(fla["model_extrusion_length_mm"], math.pi * 10.0, delta=0.05)
        self.assertAlmostEqual(fla["base_span_x_mm"], 20.0, delta=0.05)
        self.assertAlmostEqual(fla["base_span_y_mm"], 10.0, delta=0.05)

    def test_missing_or_stub_gcode_returns_none(self):
        p_missing = self.root / "missing.3mf"
        _write_sliced_3mf(p_missing, None)
        self.assertIsNone(inspect_first_layer(p_missing))

        p_stub = self.root / "stub.3mf"
        _write_sliced_3mf(p_stub, "; actual gcode\nG1 X1 Y2\n")
        self.assertIsNone(inspect_first_layer(p_stub))

        p_not_zip = self.root / "bad.3mf"
        p_not_zip.write_bytes(b"not a zip")
        self.assertIsNone(inspect_first_layer(p_not_zip))


class Wave2RiskClassificationTests(unittest.TestCase):
    def test_low_medium_high_and_brim_mitigation(self):
        base = {
            "model_contact_area_mm2": 500.0,
            "brim_area_mm2": 0.0,
            "has_brim": False,
            "effective_min_span_mm": 40.0,
            "z_height_mm": 40.0,
            "tipping_ratio": 1.0,
        }
        self.assertEqual(assess_adhesion_risk(base)["adhesion_risk"], "low")

        # High: tiny contact area
        tiny = {**base, "model_contact_area_mm2": 5.0, "effective_min_span_mm": 2.0, "tipping_ratio": 20.0}
        res_tiny = assess_adhesion_risk(tiny, base)
        self.assertEqual(res_tiny["adhesion_risk"], "high")
        self.assertTrue(any("tiny_contact_area" in r for r in res_tiny["adhesion_reasons"]))
        self.assertTrue(any("high_tipping_ratio" in r for r in res_tiny["adhesion_reasons"]))

        # High: severe drop vs baseline even when area >= 20
        drop = {**base, "model_contact_area_mm2": 100.0, "effective_min_span_mm": 20.0, "tipping_ratio": 2.0}
        res_drop = assess_adhesion_risk(drop, base)
        self.assertEqual(res_drop["adhesion_risk"], "high")
        self.assertAlmostEqual(res_drop["contact_ratio_vs_baseline"], 0.2, places=3)

        # Medium: moderate drop vs baseline
        mod = {**base, "model_contact_area_mm2": 200.0, "effective_min_span_mm": 20.0, "tipping_ratio": 2.0}
        res_mod = assess_adhesion_risk(mod, base)
        self.assertEqual(res_mod["adhesion_risk"], "medium")

        # Medium: elevated tipping ratio > 5
        tall = {**base, "model_contact_area_mm2": 400.0, "effective_min_span_mm": 12.0, "tipping_ratio": 6.5}
        self.assertEqual(assess_adhesion_risk(tall, base)["adhesion_risk"], "medium")

        # Negligible auto-brim does NOT mitigate tiny contact
        weak_brim = {**tiny, "has_brim": True, "brim_area_mm2": 4.0}
        self.assertEqual(assess_adhesion_risk(weak_brim, base)["adhesion_risk"], "high")

        # Real brim mitigates narrow base risk to low (when span is widened enough)
        strong_brim = {**tiny, "has_brim": True, "brim_area_mm2": 180.0, "effective_min_span_mm": 18.0, "tipping_ratio": 3.0}
        self.assertEqual(assess_adhesion_risk(strong_brim, base)["adhesion_risk"], "low")

        # No-new baseline rule: original itself is never blocked
        blocked_orig, _ = evaluate_adhesion_block("original", tiny, tiny, allow_adhesion_risk=False)
        self.assertFalse(blocked_orig)
        # Candidate with same high risk and equal/better contact is NOT blocked
        blocked_same, _ = evaluate_adhesion_block("x90", tiny, tiny, allow_adhesion_risk=False)
        self.assertFalse(blocked_same)
        # Candidate with worse high risk than high baseline IS blocked
        worse = {**tiny, "model_contact_area_mm2": 2.0}
        blocked_worse, _ = evaluate_adhesion_block("x90", worse, tiny, allow_adhesion_risk=False)
        self.assertTrue(blocked_worse)
        # Candidate with new high risk vs low baseline IS blocked unless allow_adhesion_risk=True
        blocked_new, _ = evaluate_adhesion_block("x90", tiny, base, allow_adhesion_risk=False)
        self.assertTrue(blocked_new)
        allowed_new, _ = evaluate_adhesion_block("x90", tiny, base, allow_adhesion_risk=True)
        self.assertFalse(allowed_new)


class Wave2OptimizeAndAdaptersTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def test_adhesion_block_auto_brim_and_export_candidate(self):
        source = self.root / "part.3mf"
        wide_gcode = _rect_gcode_m83(0, 0, 30, 30, e_per_mm=0.2, z_max=50.0)
        tiny_gcode = _rect_gcode_m83(0, 0, 2, 2, e_per_mm=0.02, z_max=50.0)
        brim_gcode = _rect_gcode_m83(0, 0, 2, 2, e_per_mm=0.02, with_brim=True, z_max=50.0)
        # Use a wider brim extrusion for rescue in the mock
        brim_gcode = brim_gcode.replace("E0.2400", "E15.0000")
        _write_sliced_3mf(source, wide_gcode, box_z=10.0)

        def runner(args, work, timeout):
            if work.name == "original":
                _write_sliced_3mf(work / "sliced.3mf", wide_gcode, seconds=100.0, grams=20.0, box_z=10.0)
            elif work.name == "x90":
                # Faster/cheaper, but tiny contact -> adhesion_risk == high!
                _write_sliced_3mf(work / "sliced.3mf", tiny_gcode, seconds=70.0, grams=15.0, box_z=10.0)
            elif work.name == "adhesion-brim":
                _write_sliced_3mf(
                    work / "sliced.3mf", brim_gcode, seconds=74.0, grams=15.5,
                    brim_type="outer_only", brim_width="5", box_z=10.0,
                )
            else:
                _write_sliced_3mf(work / "sliced.3mf", wide_gcode, seconds=110.0, grams=22.0, box_z=10.0)
            return 0, ""

        # allow_adhesion_risk=False: x90 is blocked, adhesion-brim is generated and wins review_alternative
        rep = optimize(
            source, self.root / "out-block", self.root / "fake.exe",
            orientations=["original", "x90"], search="full", budget=4,
            allow_adhesion_risk=False, allow_tradeoffs=False, runner=runner,
        )
        self.assertEqual(rep["winner"], "original")
        self.assertIn("physical_adhesion", rep["unverified"])
        by_name = {c["orientation"]: c for c in rep["candidates"]}
        self.assertEqual(by_name["x90"]["adhesion_risk"], "high")
        self.assertTrue(by_name["x90"]["adhesion_blocked"])
        self.assertIn("adhesion-brim", by_name)
        self.assertEqual(by_name["adhesion-brim"]["group"], "adhesion")
        self.assertTrue(by_name["adhesion-brim"]["review_required"])
        self.assertEqual(by_name["adhesion-brim"]["profile_diff"]["brim_type"], {"before": "no_brim", "after": "outer_only"})
        self.assertEqual(rep["review_alternative"]["name"], "adhesion-brim")

        # Export adhesion-brim candidate
        exported = export_candidate(self.root / "out-block", "adhesion-brim")
        self.assertTrue(exported["ok"])
        exp_cfg = project_config(Path(exported["output_project_3mf"]))
        self.assertEqual(exp_cfg["brim_type"], "outer_only")
        self.assertEqual(exp_cfg["brim_width"], "5")

        # allow_adhesion_risk=True: x90 can become winner
        rep_allow = optimize(
            source, self.root / "out-allow", self.root / "fake.exe",
            orientations=["original", "x90"], search="full", budget=4,
            allow_adhesion_risk=True, allow_tradeoffs=False, runner=runner,
        )
        self.assertEqual(rep_allow["winner"], "x90")
        self.assertTrue(rep_allow["allow_adhesion_risk"])

        # Formatting checks (TOON / JSON / MD)
        toon = render_output(rep, fmt="toon", full=False)
        self.assertIn("adhesion_blocked: high", toon)
        comp = compact_report(rep)
        self.assertEqual(comp["review_alternative"]["name"], "adhesion-brim")
        md = (self.root / "out-block" / "report.md").read_text(encoding="utf-8")
        self.assertIn("1st layer", md)
        self.assertIn("ADHESION_BLOCKED", md)

    def test_no_adhesion_brim_when_risk_is_low(self):
        source = self.root / "stable.3mf"
        wide_gcode = _rect_gcode_m83(0, 0, 30, 30, e_per_mm=0.2, z_max=50.0)
        _write_sliced_3mf(source, wide_gcode)

        def runner(args, work, timeout):
            _write_sliced_3mf(work / "sliced.3mf", wide_gcode, seconds=100.0, grams=20.0)
            return 0, ""

        rep = optimize(
            source, self.root / "out-low", self.root / "fake.exe",
            orientations=["original"], search="full", budget=4, runner=runner,
        )
        names = [c["orientation"] for c in rep["candidates"]]
        self.assertNotIn("adhesion-brim", names)
        self.assertEqual(rep["candidates"][0]["adhesion_risk"], "low")

    def test_receipt_conflict_and_v04_w1_plan_compatibility(self):
        source = self.root / "rcpt.3mf"
        _write_sliced_3mf(source, _rect_gcode_m83(0, 0, 20, 20, e_per_mm=0.1))

        plan_false = self.root / "plan-false.json"
        plan_true = self.root / "plan-true.json"
        code, _ = _run_cli(["plan", str(source), "--orientations", "original", "--save-plan", str(plan_false), "--format", "json"])
        self.assertEqual(code, 0)
        code, _ = _run_cli(["plan", str(source), "--orientations", "original", "--allow-adhesion-risk", "--save-plan", str(plan_true), "--format", "json"])
        self.assertEqual(code, 0)

        def ok_runner(args, work, timeout):
            _write_sliced_3mf(work / "sliced.3mf", _rect_gcode_m83(0, 0, 20, 20, e_per_mm=0.1))
            return 0, ""

        with patch("slicerx.cli.locate_engine", return_value=Path("fake-orca")), \
             patch("slicerx.cli.optimize", side_effect=lambda *a, **kw: optimize(*a, runner=ok_runner, **kw)):
            code, _ = _run_cli([
                "execute", "--plan", str(plan_false), "--out", str(self.root / "r-false"),
                "--confirm", "--request-id", "w2.rcpt.01", "--format", "json",
            ])
            self.assertEqual(code, 0)

            code, out_c = _run_cli([
                "execute", "--plan", str(plan_true), "--out", str(self.root / "r-true"),
                "--confirm", "--request-id", "w2.rcpt.01", "--format", "json",
            ])
            self.assertEqual(code, 2, out_c)

            # Backward compatibility with Wave 1 plan (lacks allow_adhesion_risk)
            pd = json.loads(plan_false.read_text(encoding="utf-8"))
            w1_params = {
                "stage1_orientations": ["original"], "search": "orientation", "budget": 18,
                "objective": "balanced", "timeout": 180, "allow_warnings": False,
                "allow_tradeoffs": False, "warning_policy": "no-new",
                "lock_z": False, "no_supports": False, "max_time": None, "max_waste": None,
            }
            w1_digest = hashlib.sha256(json.dumps({**w1_params, "profiles": {}}, sort_keys=True).encode()).hexdigest()
            w1_plan = {
                **w1_params, "input": str(source), "input_sha256": pd["input_sha256"],
                "params_sha256": w1_digest, "max_slices": 1, "profiles": {},
            }
            w1_file = self.root / "plan-w1.json"
            w1_file.write_text(json.dumps(w1_plan), encoding="utf-8")
            code, out_w1 = _run_cli([
                "execute", "--plan", str(w1_file), "--out", str(self.root / "r-w1"),
                "--confirm", "--request-id", "w2.compat.01", "--format", "json",
            ])
            self.assertEqual(code, 0, out_w1)

    def test_mcp_and_rest_forward_allow_adhesion_risk(self):
        model = self.root / "part.3mf"
        _write_sliced_3mf(model, _rect_gcode_m83(0, 0, 20, 20, e_per_mm=0.1))

        with Jobs(self.root, self.root / "orca.exe") as jobs:
            server = build_server(jobs)
            tools = {t.name: t.fn for t in server._tool_manager.list_tools()}
            plan = tools["slicerx_plan"]("part.3mf", allow_adhesion_risk=True)
            self.assertTrue(plan["allow_adhesion_risk"])
            with patch.object(jobs, "submit", return_value={"job_id": "b" * 32, "status": "queued"}) as mock_sub:
                tools["slicerx_submit"]("part.3mf", allow_adhesion_risk=True)
                self.assertTrue(mock_sub.call_args.kwargs["allow_adhesion_risk"])

            token = "y" * 32
            http = make_server(jobs, token, port=0)
            port = http.server_address[1]
            t = threading.Thread(target=http.serve_forever, daemon=True)
            t.start()
            try:
                def post(path, body, hdrs=None):
                    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json", **(hdrs or {})}
                    req = Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(), headers=headers, method="POST")
                    try:
                        with urlopen(req, timeout=5) as r:
                            return r.status, json.loads(r.read().decode())
                    except HTTPError as e:
                        try:
                            return e.code, json.loads(e.read().decode())
                        finally:
                            e.close()

                st, r_plan = post("/plan", {"input": "part.3mf", "allow_adhesion_risk": True})
                self.assertEqual(st, 200)
                self.assertTrue(r_plan["allow_adhesion_risk"])

                def fake_opt(source, output, exe, **kwargs):
                    output.mkdir()
                    return {"winner": "original", "candidates": [], "objective": kwargs["objective"]}

                with patch("slicerx.jobs.optimize", side_effect=fake_opt):
                    st1, q1 = post("/jobs", {"input": "part.3mf", "allow_adhesion_risk": False}, {"Idempotency-Key": "rest.w2.01"})
                    self.assertEqual(st1, 202)
                    jobs.wait(q1["job_id"], 5)
                    st2, _ = post("/jobs", {"input": "part.3mf", "allow_adhesion_risk": True}, {"Idempotency-Key": "rest.w2.01"})
                    self.assertEqual(st2, 409)
            finally:
                http.shutdown()
                http.server_close()

    def test_unverified_keeps_physical_adhesion(self):
        self.assertIn("physical_adhesion", UNVERIFIED)


if __name__ == "__main__":
    unittest.main()
