"""Offline regression tests for SlicerX v0.4.0 Wave 1:
- 6-orientation geometric pre-ranker (`rank_orientations`)
- `--lock-z` Stage 1 & Stage 2 gating
- All 4 `--objective` modes (`balanced`, `fast`, `cheap`, `low-waste`) + aliases
- Hard constraints (`--no-supports`, `--max-time`, `--max-waste`)
- Receipt conflicts & backward compatibility with v0.2/v0.3 plans
- MCP, REST, CLI, TOON/JSON, and Markdown formatting
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import struct
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zipfile import ZipFile

from slicerx import cli
from slicerx.engine import (
    Candidate,
    Metrics,
    _save_report,
    build_plan,
    evaluate_constraints,
    normalize_constraints,
    normalize_objective,
    optimize,
    select_review_alternative,
    select_winner,
)
from slicerx.formatters import compact_report, render_output
from slicerx.geometry import ORIENTATION_ORDER, ROTATIONS, rank_orientations
from slicerx.jobs import Jobs
from slicerx.mcp_server import build_server
from slicerx.rest import make_server
from slicerx.tuning import plan_variants
from test_engine import artifact


def _run_cli(argv):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli.main(argv)
    return code, buf.getvalue()


def _box_tris(dx: float, dy: float, dz: float, *, ox=0.0, oy=0.0, oz=0.0):
    x0, x1 = ox, ox + dx
    y0, y1 = oy, oy + dy
    z0, z1 = oz, oz + dz
    v = [
        (x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
        (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1),
    ]
    # Outward-facing CCW winding
    faces = [
        (0, 2, 1), (0, 3, 2),  # -Z bottom
        (4, 5, 6), (4, 6, 7),  # +Z top
        (0, 1, 5), (0, 5, 4),  # -Y front
        (2, 3, 7), (2, 7, 6),  # +Y back
        (1, 2, 6), (1, 6, 5),  # +X right
        (3, 0, 4), (3, 4, 7),  # -X left
    ]
    return v, faces


def _write_box_3mf(path: Path, dx: float, dy: float, dz: float, *, extra_box=None):
    v1, f1 = _box_tris(dx, dy, dz)
    verts = list(v1)
    faces = list(f1)
    if extra_box is not None:
        ebx, eby, ebz, eox, eoy, eoz = extra_box
        v2, f2 = _box_tris(ebx, eby, ebz, ox=eox, oy=eoy, oz=eoz)
        offset = len(verts)
        verts.extend(v2)
        faces.extend((a + offset, b + offset, c + offset) for a, b, c in f2)
    v_xml = "".join(f'<vertex x="{x:.6f}" y="{y:.6f}" z="{z:.6f}"/>' for x, y, z in verts)
    t_xml = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in faces)
    model_xml = (
        '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" unit="millimeter">'
        f'<resources><object id="1" type="model"><mesh>'
        f'<vertices>{v_xml}</vertices><triangles>{t_xml}</triangles>'
        f'</mesh></object></resources>'
        '<build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 50 50 0" printable="1"/></build>'
        '</model>'
    )
    with ZipFile(path, "w") as z:
        z.writestr("3D/3dmodel.model", model_xml)
        z.writestr(
            "Metadata/project_settings.config",
            json.dumps({
                "printer_model": "Bambu Lab P1S",
                "filament_type": ["PLA"],
                "curr_bed_type": "Textured PEI Plate",
            }),
        )


def _write_binary_stl(path: Path, verts, faces):
    buf = bytearray(80)
    buf.extend(struct.pack("<I", len(faces)))
    for a, b, c in faces:
        buf.extend(struct.pack("<3f", 0.0, 0.0, 0.0))
        for idx in (a, b, c):
            buf.extend(struct.pack("<3f", *verts[idx]))
        buf.extend(struct.pack("<H", 0))
    path.write_bytes(bytes(buf))


def _write_ascii_stl(path: Path, verts, faces):
    lines = ["solid test"]
    for a, b, c in faces:
        lines.append("  facet normal 0 0 0")
        lines.append("    outer loop")
        for idx in (a, b, c):
            x, y, z = verts[idx]
            lines.append(f"      vertex {x:.6f} {y:.6f} {z:.6f}")
        lines.append("    endloop")
        lines.append("  endfacet")
    lines.append("endsolid test\n")
    path.write_text("\n".join(lines), encoding="utf-8")


def _make_metrics(
    *,
    seconds=100.0,
    grams=10.0,
    support_grams=0.0,
    flush_grams=0.0,
    tower_grams=0.0,
    changes=0,
    warnings=(),
    object_count=1,
    profile_extra=None,
):
    profile = {
        "printer_model": "Bambu Lab P1S",
        "nozzle_diameter": ["0.4"],
        "layer_height": "0.2",
        "enable_support": "1",
        "support_type": "normal(auto)",
        "sparse_infill_pattern": "grid",
        "print_sequence": "by layer",
        "flush_into_infill": "0",
    }
    if profile_extra:
        profile.update(profile_extra)
    geometry = {
        "objects": [{
            "bounds_mm": [0, 0, 0, 20, 10, 5],
            "triangles": 12,
            "shape_moment": 42.0,
            "principal_moments": [1.0, 2.0, 3.0],
            "linear_transform": [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0],
            "mesh_signatures": [[8, 12, "abc"]],
        }],
        "mesh_signatures": [[8, 12, "abc"]],
    }
    return Metrics(
        seconds=seconds,
        grams=grams,
        model_grams=max(0.0, grams - support_grams - flush_grams - tower_grams),
        support_grams=support_grams,
        tower_grams=tower_grams,
        flush_grams=flush_grams,
        changes=changes,
        warnings=tuple(warnings),
        generator="OrcaSlicer 2.5.5",
        object_count=object_count,
        filament_ids=(1, 2) if (changes > 0 or flush_grams > 0) else (1,),
        profile=profile,
        geometry=geometry,
    )


def _artifact_ex(
    path: Path,
    *,
    seconds=100.0,
    grams=10.0,
    support_grams=0.0,
    flush_grams=0.0,
    tower_grams=0.0,
    changes=0,
    warnings=(),
    support_type="normal(auto)",
):
    model_g = max(0.0, grams - support_grams - flush_grams - tower_grams)
    summary = {
        "time": seconds,
        "weight": grams,
        "filament_changes": changes,
        "filaments": [{
            "id": 1,
            "weight": grams,
            "model": {"weight": model_g},
            "support": {"weight": support_grams},
            "prime_tower": {"weight": tower_grams},
            "flush": {"weight": flush_grams},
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
        "enable_support": "1",
        "support_type": support_type,
    }
    with ZipFile(path, "w") as z:
        z.writestr("Metadata/slice_info.config", meta)
        z.writestr(
            "Metadata/plate_1.statistics.json",
            json.dumps({"generator": "OrcaSlicer 2.5.5", "units": {"time": "s", "weight": "g"}, "summary": summary}),
        )
        z.writestr("Metadata/plate_1.gcode", "; actual gcode\nG1 X1 Y2\n")
        z.writestr("Metadata/project_settings.config", json.dumps(cfg))
        z.writestr(
            "3D/3dmodel.model",
            '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" unit="millimeter">'
            '<resources><object id="1" type="model"><mesh><vertices>'
            '<vertex x="0" y="0" z="0"/><vertex x="1" y="0" z="0"/><vertex x="0" y="1" z="1"/>'
            '</vertices><triangles><triangle v1="0" v2="1" v3="2"/></triangles></mesh></object></resources>'
            '<build><item objectid="1"/></build></model>',
        )


class Wave1PreRankerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def test_rotations_contains_all_six_orientations(self):
        self.assertEqual(tuple(ROTATIONS.keys()), ORIENTATION_ORDER)
        self.assertEqual(len(ROTATIONS), 6)
        self.assertIn("original", ROTATIONS)

    def test_rank_orientations_prefers_y90_or_y_minus90_on_tall_flat_slab_3mf(self):
        # Slab: thin in X (10mm), wide in Y (80mm), tall in Z (100mm).
        # Standing on +X/-X (y90/y-90) gives contact area 80x100 = 8000 mm2 and z_height = 10mm!
        model = self.root / "slab.3mf"
        _write_box_3mf(model, 10.0, 80.0, 100.0)
        ranking = rank_orientations(model, objective="balanced")
        self.assertEqual(ranking["total_triangles"], 12)
        self.assertEqual(ranking["recommended_order"][0], "original")
        self.assertIn(ranking["recommended_order"][1], ("y90", "y-90"))
        self.assertIn(ranking["recommended_order"][2], ("y90", "y-90"))
        plan = build_plan(model, budget=3)
        self.assertEqual(plan["stage1_orientations"][0], "original")
        self.assertIn(plan["stage1_orientations"][1], ("y90", "y-90"))
        self.assertEqual(plan["orientation_ranking"]["total_triangles"], 12)

    def test_rank_orientations_prefers_x180_for_inverted_pyramid_like_step(self):
        # Small foot at z=0 (10x10) under large wide cap at z=20..30 (80x80).
        # x180 puts the 80x80 cap flat on the bed with zero overhang; original has huge overhang.
        model = self.root / "t-shape.3mf"
        _write_box_3mf(model, 10.0, 10.0, 20.0, extra_box=(80.0, 80.0, 10.0, -35.0, -35.0, 20.0))
        ranking = rank_orientations(model, objective="balanced")
        self.assertEqual(ranking["recommended_order"][0], "original")
        self.assertEqual(ranking["recommended_order"][1], "x180")
        by_name = {e["orientation"]: e for e in ranking["orientations"]}
        self.assertGreater(by_name["x180"]["bottom_contact_area_mm2"], by_name["original"]["bottom_contact_area_mm2"])
        self.assertLess(by_name["x180"]["overhang_area_ratio"], by_name["original"]["overhang_area_ratio"])

    def test_rank_orientations_binary_and_ascii_stl_and_empty_fallback(self):
        v, f = _box_tris(10.0, 80.0, 100.0)
        b_stl = self.root / "slab-bin.stl"
        _write_binary_stl(b_stl, v, f)
        r_bin = rank_orientations(b_stl, objective="low-waste")
        self.assertEqual(r_bin["total_triangles"], 12)
        self.assertIn(r_bin["recommended_order"][1], ("y90", "y-90"))

        a_stl = self.root / "slab-asc.stl"
        _write_ascii_stl(a_stl, v, f)
        r_asc = rank_orientations(a_stl, objective="low-waste")
        self.assertEqual(r_asc["total_triangles"], 12)
        self.assertIn(r_asc["recommended_order"][1], ("y90", "y-90"))

        empty = self.root / "empty.stl"
        empty.write_bytes(bytes(84))
        r_empty = rank_orientations(empty)
        self.assertEqual(r_empty["total_triangles"], 0)
        self.assertEqual(r_empty["recommended_order"], list(ORIENTATION_ORDER))


class Wave1ObjectivesAndConstraintsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def test_all_four_objectives_and_aliases(self):
        self.assertEqual(normalize_objective("balanced"), "balanced")
        self.assertEqual(normalize_objective("fast"), "fast")
        self.assertEqual(normalize_objective("time"), "fast")
        self.assertEqual(normalize_objective("cheap"), "cheap")
        self.assertEqual(normalize_objective("material"), "cheap")
        self.assertEqual(normalize_objective("low-waste"), "low-waste")
        self.assertEqual(normalize_objective("waste"), "low-waste")
        with self.assertRaises(ValueError):
            normalize_objective("unknown")

        c_orig = Candidate("original", "a", _make_metrics(seconds=200, grams=50, flush_grams=20, tower_grams=10, changes=50))
        c_fast = Candidate("x90", "b", _make_metrics(seconds=100, grams=60, flush_grams=18, tower_grams=9, changes=45))
        c_cheap = Candidate("y90", "c", _make_metrics(seconds=180, grams=35, flush_grams=15, tower_grams=5, changes=30))
        c_lw = Candidate("x180", "d", _make_metrics(seconds=190, grams=42, flush_grams=5, tower_grams=2, changes=10))
        cands = [c_orig, c_fast, c_cheap, c_lw]

        self.assertEqual(select_winner(cands, "fast").orientation, "x90")
        self.assertEqual(select_winner(cands, "time").orientation, "x90")
        self.assertEqual(select_winner(cands, "cheap").orientation, "y90")
        self.assertEqual(select_winner(cands, "material").orientation, "y90")
        self.assertEqual(select_winner(cands, "low-waste").orientation, "x180")
        self.assertEqual(select_winner(cands, "waste").orientation, "x180")

        # low-waste tie-breaks by changes when waste_grams are equal
        lw_a = Candidate("original", "a", _make_metrics(seconds=100, grams=30, flush_grams=5, tower_grams=5, changes=40))
        lw_b = Candidate("y90", "b", _make_metrics(seconds=150, grams=35, flush_grams=5, tower_grams=5, changes=20))
        self.assertEqual(select_winner([lw_a, lw_b], "low-waste").orientation, "y90")

        # low-waste falls back to balanced when all candidates have zero waste and zero changes
        z_orig = Candidate("original", "a", _make_metrics(seconds=100, grams=50, flush_grams=0, tower_grams=0, changes=0))
        z_better = Candidate("x90", "b", _make_metrics(seconds=80, grams=40, flush_grams=0, tower_grams=0, changes=0))
        self.assertEqual(select_winner([z_orig, z_better], "low-waste").orientation, "x90")

    def test_lock_z_restricts_stage1_and_multi_object_tilts_but_keeps_layout_rotate(self):
        source = self.root / "part.3mf"
        _artifact_ex(source)
        plan = build_plan(source, lock_z=True, search="full", budget=4)
        self.assertTrue(plan["lock_z"])
        self.assertEqual(plan["stage1_orientations"], ["original"])

        def runner(args, work, timeout):
            _artifact_ex(work / "sliced.3mf", seconds=90 if work.name == "layout-rotate" else 100)
            return 0, ""

        report = optimize(source, self.root / "out-lockz", self.root / "fake.exe",
                          search="full", budget=4, lock_z=True, runner=runner)
        names = [c["orientation"] for c in report["candidates"]]
        self.assertEqual(names[0], "original")
        for tilt in ("x90", "x-90", "y90", "y-90", "x180"):
            self.assertNotIn(tilt, names)
        self.assertIn("layout-rotate", names)

        # Multi-object plan_variants with lock_z=True skips item1-x90 / item1-y90
        base_multi = _make_metrics(object_count=2)
        variants_free = plan_variants(base_multi, "layout", 8, lock_z=False)
        variants_lock = plan_variants(base_multi, "layout", 8, lock_z=True)
        self.assertTrue(any(v.item_index is not None for v in variants_free))
        self.assertFalse(any(v.item_index is not None for v in variants_lock))
        self.assertIn("layout-rotate", [v.name for v in variants_lock])

    def test_constraints_exclude_violators_and_allow_valid_candidate_to_beat_invalid_original(self):
        source = self.root / "constraint.3mf"
        _artifact_ex(source, seconds=100, grams=20, support_grams=5.0)

        def runner(args, work, timeout):
            if work.name == "original":
                _artifact_ex(work / "sliced.3mf", seconds=100, grams=20, support_grams=5.0)
            elif work.name == "x-90":
                # Slower than original, but zero supports!
                _artifact_ex(work / "sliced.3mf", seconds=130, grams=22, support_grams=0.0)
            elif work.name == "support-tree":
                # Even faster, review_required, but violates --no-supports
                _artifact_ex(work / "sliced.3mf", seconds=70, grams=18, support_grams=3.0, support_type="tree(auto)")
            else:
                _artifact_ex(work / "sliced.3mf", seconds=150, grams=25, support_grams=2.0)
            return 0, ""

        report = optimize(
            source, self.root / "out-nosup", self.root / "fake.exe",
            orientations=["original", "x-90"], search="full", budget=4,
            no_supports=True, runner=runner,
        )
        self.assertEqual(report["winner"], "x-90")
        self.assertIsNone(report["review_alternative"])
        by_name = {c["orientation"]: c for c in report["candidates"]}
        self.assertTrue(by_name["original"]["constraint_violations"])
        self.assertEqual(by_name["x-90"]["constraint_violations"], [])
        self.assertTrue(by_name["support-tree"]["constraint_violations"])

        # Formatter & markdown show constraints and violations
        comp = compact_report(report)
        self.assertTrue(comp["no_supports"])
        toon = render_output(report, fmt="toon", full=False)
        self.assertIn("constraints: no_supports=true", toon)
        self.assertIn("violation:", toon)
        md = (self.root / "out-nosup" / "report.md").read_text(encoding="utf-8")
        self.assertIn("Constraints: no_supports=true", md)
        self.assertIn("VIOLATION:", md)

    def test_constraints_no_winner_and_invalid_values(self):
        with self.assertRaises(ValueError):
            normalize_constraints(max_time=0)
        with self.assertRaises(ValueError):
            normalize_constraints(max_time=-5)
        with self.assertRaises(ValueError):
            normalize_constraints(max_time=float("nan"))
        with self.assertRaises(ValueError):
            normalize_constraints(max_waste=-0.1)
        with self.assertRaises(ValueError):
            normalize_constraints(lock_z="yes")  # type: ignore[arg-type]

        source = self.root / "nw.3mf"
        _artifact_ex(source, seconds=100, grams=20, flush_grams=5.0, tower_grams=3.0)

        code, out = _run_cli(["plan", str(source), "--max-time", "0", "--format", "json"])
        self.assertEqual(code, 2)
        self.assertIn("max-time", json.loads(out)["error"])

        code, out = _run_cli(["plan", str(source), "--max-waste", "-1", "--format", "json"])
        self.assertEqual(code, 2)
        self.assertIn("max-waste", json.loads(out)["error"])

        def runner(args, work, timeout):
            _artifact_ex(work / "sliced.3mf", seconds=120, grams=20, flush_grams=5.0, tower_grams=3.0)
            return 0, ""

        with patch("slicerx.cli.locate_engine", return_value=Path("fake-orca")), \
             patch("slicerx.cli.optimize", side_effect=lambda *a, **kw: optimize(*a, runner=runner, **kw)):
            code, out = _run_cli([
                "optimize", str(source), "--out", str(self.root / "out-nw"),
                "--orientations", "original", "--max-time", "50", "--max-waste", "2",
                "--format", "json",
            ])
        self.assertEqual(code, 3)
        data = json.loads(out)
        self.assertEqual(data["status"], "no_winner")
        self.assertIsNone(data["winner"])
        violations = data["candidates"][0]["constraint_violations"]
        self.assertEqual(len(violations), 2)

    def test_receipt_conflict_on_objective_and_constraints_and_v03_compat(self):
        source = self.root / "rcpt.3mf"
        _artifact_ex(source, seconds=100, grams=20)
        plan_base = self.root / "plan-base.json"
        code, _ = _run_cli(["plan", str(source), "--orientations", "original", "--save-plan", str(plan_base), "--format", "json"])
        self.assertEqual(code, 0)

        def ok_runner(args, work, timeout):
            _artifact_ex(work / "sliced.3mf", seconds=100, grams=20)
            return 0, ""

        with patch("slicerx.cli.locate_engine", return_value=Path("fake-orca")), \
             patch("slicerx.cli.optimize", side_effect=lambda *a, **kw: optimize(*a, runner=ok_runner, **kw)):
            code, _ = _run_cli([
                "execute", "--plan", str(plan_base), "--out", str(self.root / "r-base"),
                "--confirm", "--request-id", "w1.rcpt.01", "--format", "json",
            ])
            self.assertEqual(code, 0)

            for idx, extra in enumerate([
                ["--objective", "fast"],
                ["--lock-z"],
                ["--no-supports"],
                ["--max-time", "500"],
                ["--max-waste", "10"],
            ]):
                pf = self.root / f"plan-c{idx}.json"
                code, _ = _run_cli(["plan", str(source), "--orientations", "original", *extra, "--save-plan", str(pf), "--format", "json"])
                self.assertEqual(code, 0)
                code, err_out = _run_cli([
                    "execute", "--plan", str(pf), "--out", str(self.root / f"r-c{idx}"),
                    "--confirm", "--request-id", "w1.rcpt.01", "--format", "json",
                ])
                self.assertEqual(code, 2, f"Expected conflict for {extra}, got {err_out}")

            # v0.3 plan compatibility (has warning_policy, lacks constraint keys)
            pd = json.loads(plan_base.read_text(encoding="utf-8"))
            v03_params = {
                "stage1_orientations": ["original"], "search": "orientation", "budget": 18,
                "objective": "balanced", "timeout": 180, "allow_warnings": False,
                "allow_tradeoffs": False, "warning_policy": "no-new",
            }
            v03_digest = hashlib.sha256(json.dumps({**v03_params, "profiles": {}}, sort_keys=True).encode()).hexdigest()
            v03_plan = {
                **v03_params, "input": str(source), "input_sha256": pd["input_sha256"],
                "params_sha256": v03_digest, "max_slices": 1, "profiles": {},
            }
            v03_file = self.root / "plan-v03.json"
            v03_file.write_text(json.dumps(v03_plan), encoding="utf-8")
            code, out_v03 = _run_cli([
                "execute", "--plan", str(v03_file), "--out", str(self.root / "r-v03"),
                "--confirm", "--request-id", "w1.v03.01", "--format", "json",
            ])
            self.assertEqual(code, 0, out_v03)

    def test_mcp_and_rest_forward_new_parameters(self):
        model = self.root / "part.stl"
        v, f = _box_tris(10.0, 50.0, 60.0)
        _write_binary_stl(model, v, f)
        for key in ("machine", "process", "filament"):
            (self.root / f"{key}.json").write_text("{}", encoding="utf-8")

        with Jobs(self.root, self.root / "orca.exe") as jobs:
            # MCP
            server = build_server(jobs)
            tools = {t.name: t.fn for t in server._tool_manager.list_tools()}
            plan = tools["slicerx_plan"](
                "part.stl", machine="machine.json", process="process.json", filament="filament.json",
                objective="low-waste", lock_z=True, no_supports=True, max_time=300.0, max_waste=5.0,
            )
            self.assertEqual(plan["objective"], "low-waste")
            self.assertEqual(plan["stage1_orientations"], ["original"])
            self.assertTrue(plan["lock_z"])
            self.assertTrue(plan["no_supports"])
            self.assertEqual(plan["max_time"], 300.0)
            self.assertEqual(plan["max_waste"], 5.0)
            with patch.object(jobs, "submit", return_value={"job_id": "b" * 32, "status": "queued"}) as mock_sub:
                tools["slicerx_submit"](
                    "part.stl", machine="machine.json", process="process.json", filament="filament.json",
                    objective="fast", lock_z=True, no_supports=True, max_time=120.0, max_waste=0.0,
                )
                kw = mock_sub.call_args.kwargs
                self.assertEqual((kw["lock_z"], kw["no_supports"], kw["max_time"], kw["max_waste"]), (True, True, 120.0, 0.0))

            # REST
            token = "x" * 32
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

                base_body = {
                    "input": "part.stl", "machine": "machine.json",
                    "process": "process.json", "filament": "filament.json",
                }
                st, r_plan = post("/plan", {**base_body, "objective": "low-waste", "no_supports": True, "max_time": 600, "max_waste": 10})
                self.assertEqual(st, 200)
                self.assertEqual(r_plan["objective"], "low-waste")
                self.assertTrue(r_plan["no_supports"])
                self.assertIn("orientation_ranking", r_plan)

                st_bad, _ = post("/plan", {**base_body, "max_time": -1})
                self.assertEqual(st_bad, 400)

                def fake_opt(source, output, exe, **kwargs):
                    output.mkdir()
                    return {"winner": "original", "candidates": [], "objective": kwargs["objective"]}

                with patch("slicerx.jobs.optimize", side_effect=fake_opt):
                    st1, q1 = post("/jobs", {**base_body, "lock_z": False}, {"Idempotency-Key": "rest.w1.01"})
                    self.assertEqual(st1, 202)
                    jobs.wait(q1["job_id"], 5)
                    st2, _ = post("/jobs", {**base_body, "lock_z": True}, {"Idempotency-Key": "rest.w1.01"})
                    self.assertEqual(st2, 409)
            finally:
                http.shutdown()
                http.server_close()


if __name__ == "__main__":
    unittest.main()
