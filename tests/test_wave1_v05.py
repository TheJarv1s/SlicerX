"""Wave 1 (v0.5.0) offline tests: OrcaSlicer profile remap & deterministic mesh repair."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import struct
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from slicerx import cli, engine
from slicerx.contracts import get_operation_schema
from slicerx.formatters import compact_report, render_output
from slicerx.jobs import Jobs
from slicerx.mcp_server import build_server
from slicerx.profiles import (
    check_project_printer_support,
    clear_profile_cache,
    discover_profiles,
    remap_project_printer,
    resolve_target_printer,
)
from slicerx.repair import inspect_mesh_health, repair_mesh
from slicerx.rest import make_server


# ---------------------------------------------------------------------------
# Synthetic geometry and 3MF / STL helpers
# ---------------------------------------------------------------------------

def _cube_mesh(size: tuple[float, float, float] = (20.0, 20.0, 20.0), offset: tuple[float, float, float] = (0.0, 0.0, 0.0)):
    sx, sy, sz = size
    ox, oy, oz = offset
    verts = [
        (ox, oy, oz),
        (ox + sx, oy, oz),
        (ox + sx, oy + sy, oz),
        (ox, oy + sy, oz),
        (ox, oy, oz + sz),
        (ox + sx, oy, oz + sz),
        (ox + sx, oy + sy, oz + sz),
        (ox, oy + sy, oz + sz),
    ]
    # Outward-facing CCW triangles (12 tris, watertight)
    tris = [
        (0, 2, 1), (0, 3, 2),  # bottom (-Z)
        (4, 5, 6), (4, 6, 7),  # top (+Z)
        (0, 1, 5), (0, 5, 4),  # front (-Y)
        (2, 3, 7), (2, 7, 6),  # back (+Y)
        (0, 4, 7), (0, 7, 3),  # left (-X)
        (1, 2, 6), (1, 6, 5),  # right (+X)
    ]
    return verts, tris


def _write_binary_stl(path: Path, verts, tris) -> Path:
    buf = bytearray(84 + 50 * len(tris))
    buf[:20] = b"synthetic test stl  "
    struct.pack_into("<I", buf, 80, len(tris))
    off = 84
    for i0, i1, i2 in tris:
        p0, p1, p2 = verts[i0], verts[i1], verts[i2]
        struct.pack_into("<12fH", buf, off, 0.0, 0.0, 1.0, *p0, *p1, *p2, 0)
        off += 50
    path.write_bytes(buf)
    return path


def _write_ascii_stl(path: Path, verts, tris) -> Path:
    lines = ["solid test"]
    for i0, i1, i2 in tris:
        lines.append("  facet normal 0 0 1")
        lines.append("    outer loop")
        for idx in (i0, i1, i2):
            x, y, z = verts[idx]
            lines.append(f"      vertex {x} {y} {z}")
        lines.append("    endloop")
        lines.append("  endfacet")
    lines.append("endsolid test")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _write_3mf(
    path: Path,
    verts,
    tris,
    *,
    config: dict | None = None,
    application: str = "OrcaSlicer-2.5.5",
    paint_attrs: dict[int, dict[str, str]] | None = None,
    model_settings_xml: str | None = None,
    sliced: bool = False,
) -> Path:
    v_xml = "\n".join(f'    <vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in verts)
    t_lines = []
    for idx, (a, b, c) in enumerate(tris):
        extra = ""
        if paint_attrs and idx in paint_attrs:
            extra = " " + " ".join(f'{k}="{v}"' for k, v in sorted(paint_attrs[idx].items()))
        t_lines.append(f'    <triangle v1="{a}" v2="{b}" v3="{c}"{extra}/>')
    t_xml = "\n".join(t_lines)
    model_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" unit="millimeter">\n'
        f' <metadata name="Application">{application}</metadata>\n'
        ' <resources>\n'
        '  <object id="1" type="model"><mesh>\n'
        f'   <vertices>\n{v_xml}\n   </vertices>\n'
        f'   <triangles>\n{t_xml}\n   </triangles>\n'
        '  </mesh></object>\n'
        ' </resources>\n'
        ' <build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 50 50 0"/></build>\n'
        '</model>\n'
    )
    cfg = {
        "printer_model": "Bambu Lab P1S",
        "printer_settings_id": "Bambu Lab P1S 0.4 nozzle",
        "print_settings_id": "0.20mm Standard @BBL X1C",
        "nozzle_diameter": ["0.4"],
        "curr_bed_type": "Textured PEI Plate",
        "filament_type": ["PLA"],
        "filament_colour": ["#26A69A"],
        "filament_settings_id": ["Bambu PLA Basic @BBL P1S 0.4 nozzle"],
        "printable_area": ["0x0", "256x0", "256x256", "0x256"],
        "printable_height": "250",
        "layer_height": "0.2",
        "gcode_flavor": "marlin",
        "use_relative_e_distances": "0",
        "version": "02.05.01.52",
    }
    if config:
        cfg.update(config)
    with ZipFile(path, "w") as zf:
        zf.writestr("3D/3dmodel.model", model_xml)
        zf.writestr("Metadata/project_settings.config", json.dumps(cfg))
        if model_settings_xml is not None:
            zf.writestr("Metadata/model_settings.config", model_settings_xml)
        if sliced:
            zf.writestr("Metadata/plate_1.gcode", "; mock gcode\nG1 X1 Y1 E0.1\n")
            zf.writestr(
                "Metadata/slice_info.config",
                '<config><plate>'
                '<metadata key="outside" value="false"/>'
                '<object identify_id="1" name="part" skipped="false"/>'
                '</plate></config>',
            )
            stats = {
                "generator": "OrcaSlicer 2.5.5",
                "units": {"time": "s", "weight": "g"},
                "summary": {
                    "time": 1200.0,
                    "weight": 15.0,
                    "filament_changes": 0,
                    "filaments": [{
                        "id": 1,
                        "weight": 15.0,
                        "model": {"weight": 15.0},
                        "support": {"weight": 0.0},
                        "prime_tower": {"weight": 0.0},
                        "flush": {"weight": 0.0},
                    }],
                },
            }
            zf.writestr("Metadata/plate_1.statistics.json", json.dumps(stats))
    return path


def _build_mock_profile_tree(root: Path) -> tuple[Path, Path]:
    """Create a realistic mock OrcaSlicer system + user JSON profile tree with inherits chains."""
    sys_dir = root / "sys_profiles"
    user_dir = root / "user_profiles"

    bbl_m = sys_dir / "BBL" / "machine"
    bbl_p = sys_dir / "BBL" / "process"
    bbl_f = sys_dir / "BBL" / "filament"
    cre_m = sys_dir / "Creality" / "machine"
    usr_m = user_dir / "default" / "machine"
    for d in (bbl_m, bbl_p, bbl_f, cre_m, usr_m):
        d.mkdir(parents=True, exist_ok=True)

    # Machine inheritance chain: fdm_bbl_common -> Bambu Lab P1S 0.4 nozzle -> Bambu Lab P1S 0.6 nozzle
    (bbl_m / "fdm_bbl_common.json").write_text(json.dumps({
        "type": "machine",
        "name": "fdm_bbl_common",
        "instantiation": "false",
        "gcode_flavor": "marlin",
        "use_relative_e_distances": "1",
        "before_layer_change_gcode": "G92 E0",
        "single_extruder_multi_material": "1",
        "extruder_colour": ["#018001"],
        "extruder_offset": ["0x0"],
        "extruder_type": ["Direct Drive"],
        "extruder_variant_list": ["Direct Drive Standard,Direct Drive High Flow"],
        "printable_area": ["0x0", "256x0", "256x256", "0x256"],
        "printable_height": "250",
    }), encoding="utf-8")

    (bbl_m / "Bambu Lab P1S 0.4 nozzle.json").write_text(json.dumps({
        "type": "machine",
        "name": "Bambu Lab P1S 0.4 nozzle",
        "inherits": "fdm_bbl_common",
        "instantiation": "true",
        "printer_model": "Bambu Lab P1S",
        "nozzle_diameter": ["0.4"],
        "default_print_profile": "0.20mm Standard @BBL X1C",
        "default_filament_profile": ["Bambu PLA Basic @BBL P1S 0.4 nozzle"],
    }), encoding="utf-8")

    (bbl_m / "Bambu Lab A1 mini 0.4 nozzle.json").write_text(json.dumps({
        "type": "machine",
        "name": "Bambu Lab A1 mini 0.4 nozzle",
        "inherits": "fdm_bbl_common",
        "instantiation": "true",
        "printer_model": "Bambu Lab A1 mini",
        "nozzle_diameter": ["0.4"],
        "printable_area": ["0x0", "180x0", "180x180", "0x180"],
        "printable_height": "180",
        "default_print_profile": "0.20mm Standard @BBL X1C",
        "default_filament_profile": ["Bambu PLA Basic @BBL P1S 0.4 nozzle"],
    }), encoding="utf-8")

    (cre_m / "Creality K1 0.4 nozzle.json").write_text(json.dumps({
        "type": "machine",
        "name": "Creality K1 0.4 nozzle",
        "instantiation": "true",
        "printer_model": "Creality K1",
        "nozzle_diameter": ["0.4"],
        "printable_area": ["0x0", "220x0", "220x220", "0x220"],
        "printable_height": "250",
        "single_extruder_multi_material": "0",
        "gcode_flavor": "klipper",
    }), encoding="utf-8")

    # User profile inheriting from system profile
    (usr_m / "My Custom P1S.json").write_text(json.dumps({
        "type": "machine",
        "name": "My Custom P1S",
        "inherits": "Bambu Lab P1S 0.4 nozzle",
    }), encoding="utf-8")

    # Process profile
    (bbl_p / "0.20mm Standard @BBL X1C.json").write_text(json.dumps({
        "type": "process",
        "name": "0.20mm Standard @BBL X1C",
        "instantiation": "true",
        "layer_height": "0.2",
        "wall_loops": "2",
        "outer_wall_speed": ["200", "350"],
        "compatible_printers": ["Bambu Lab P1S 0.4 nozzle", "Bambu Lab A1 mini 0.4 nozzle"],
    }), encoding="utf-8")

    # Filament profiles
    (bbl_f / "Bambu PLA Basic @BBL P1S 0.4 nozzle.json").write_text(json.dumps({
        "type": "filament",
        "name": "Bambu PLA Basic @BBL P1S 0.4 nozzle",
        "instantiation": "true",
        "filament_type": ["PLA"],
        "nozzle_temperature": ["220", "220"],
        "textured_plate_temp": ["55"],
        "compatible_printers": ["Bambu Lab P1S 0.4 nozzle", "Bambu Lab A1 mini 0.4 nozzle"],
    }), encoding="utf-8")

    (bbl_f / "Bambu ABS @BBL P1S 0.4 nozzle.json").write_text(json.dumps({
        "type": "filament",
        "name": "Bambu ABS @BBL P1S 0.4 nozzle",
        "instantiation": "true",
        "filament_type": ["ABS"],
        "nozzle_temperature": ["270", "270"],
        "textured_plate_temp": ["90"],
        "compatible_printers": ["Bambu Lab P1S 0.4 nozzle"],
    }), encoding="utf-8")

    return sys_dir, user_dir


def _run_cli(argv: list[str]) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.main(argv)
    return rc, buf.getvalue()


# ---------------------------------------------------------------------------
# 1. Profile Discovery & Printer Remap Tests
# ---------------------------------------------------------------------------

class ProfileRemapTests(unittest.TestCase):
    def setUp(self):
        clear_profile_cache()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.sys_dir, self.user_dir = _build_mock_profile_tree(self.root)
        self.index = discover_profiles(
            system_dir=self.sys_dir, user_dir=self.user_dir, orca_version="2.5.5"
        )

    def tearDown(self):
        clear_profile_cache()
        self.tmp.cleanup()

    def test_discover_profiles_inherits_and_user_overlay(self):
        machines = self.index["machines"]
        self.assertIn("Bambu Lab P1S 0.4 nozzle", machines)
        self.assertIn("My Custom P1S", machines)
        self.assertNotIn("fdm_bbl_common", machines)

        p1s = machines["Bambu Lab P1S 0.4 nozzle"]
        self.assertEqual(p1s["bed_size_mm"], [256.0, 256.0, 250.0])
        self.assertEqual(p1s["nozzle_diameter"], [0.4])
        self.assertEqual(p1s["source"], "system")
        self.assertTrue(p1s["single_extruder_multi_material"])

        custom = machines["My Custom P1S"]
        self.assertEqual(custom["source"], "user")
        self.assertEqual(custom["bed_size_mm"], [256.0, 256.0, 250.0])
        self.assertEqual(custom["printer_model"], "Bambu Lab P1S")

    def test_auto_remap_for_missing_printer_preserves_colors_and_fixes_version(self):
        verts, tris = _cube_mesh((40.0, 40.0, 30.0))
        src = _write_3mf(
            self.root / "x2d.3mf",
            verts,
            tris,
            application="BambuStudio-02.06.00.51",
            config={
                "printer_model": "Bambu Lab X2D",
                "printer_settings_id": "Bambu Lab X2D 0.4 nozzle",
                "print_settings_id": "0.20mm Standard @BBL X2D",
                "nozzle_diameter": ["0.4", "0.4"],
                "filament_type": ["PLA", "ABS"],
                "filament_colour": ["#112233", "#AABBCC"],
                "filament_settings_id": ["Bambu PLA @X2D", "Bambu ABS @X2D"],
                "single_extruder_multi_material": "1",
                "version": "02.06.00.51",
                "enable_support": "1",
                "support_threshold_angle": "35",
            },
            model_settings_xml=(
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<config><object id="1"><metadata key="extruder" value="2"/></object>'
                '<plate><metadata key="filament_maps" value="1 2"/>'
                '<metadata key="filament_volume_maps" value="0 1"/></plate></config>'
            ),
        )
        sup = check_project_printer_support(src, index=self.index, orca_version="2.5.5")
        self.assertFalse(sup["printer_supported_locally"])

        out = self.root / "remapped.3mf"
        res = remap_project_printer(src, out, target_printer="auto", index=self.index, orca_version="2.5.5")
        self.assertTrue(res["applied"])
        self.assertEqual(res["from_printer"], "Bambu Lab X2D 0.4 nozzle")
        self.assertEqual(res["to_printer"], "Bambu Lab P1S 0.4 nozzle")
        self.assertEqual(res["bed_size_mm"], [256.0, 256.0, 250.0])

        with ZipFile(out) as zf:
            cfg = json.loads(zf.read("Metadata/project_settings.config"))
            self.assertEqual(cfg["printer_settings_id"], "Bambu Lab P1S 0.4 nozzle")
            self.assertEqual(cfg["printer_model"], "Bambu Lab P1S")
            self.assertEqual(cfg["nozzle_diameter"], ["0.4"])
            self.assertEqual(cfg["filament_colour"], ["#112233", "#AABBCC"])
            self.assertEqual(cfg["filament_type"], ["PLA", "ABS"])
            self.assertEqual(cfg["enable_support"], "1")
            self.assertEqual(cfg["support_threshold_angle"], "35")
            self.assertEqual(cfg["version"], "02.05.05.00")
            model_txt = zf.read("3D/3dmodel.model").decode("utf-8")
            self.assertIn("OrcaSlicer-2.5.5", model_txt)
            ms = ET.fromstring(zf.read("Metadata/model_settings.config"))
            fmaps = [m.get("value") for m in ms.iter("metadata") if m.get("key") == "filament_maps"]
            self.assertEqual(fmaps, ["1 1"])

    def test_auto_remap_noop_for_supported_printer(self):
        verts, tris = _cube_mesh((20.0, 20.0, 20.0))
        src = _write_3mf(self.root / "p1s.3mf", verts, tris)
        sup = check_project_printer_support(src, index=self.index, orca_version="2.5.5")
        self.assertTrue(sup["printer_supported_locally"])

        out = self.root / "noop.3mf"
        res = remap_project_printer(src, out, target_printer="auto", index=self.index, orca_version="2.5.5")
        self.assertFalse(res["applied"])
        self.assertEqual(res["reason"], "already_supported_locally")
        self.assertEqual(res["to_printer"], "Bambu Lab P1S 0.4 nozzle")

    def test_explicit_name_substring_and_unknown_error(self):
        verts, tris = _cube_mesh((20.0, 20.0, 20.0))
        src = _write_3mf(self.root / "p1s.3mf", verts, tris)

        # Substring match -> Creality K1 0.4 nozzle
        out = self.root / "k1.3mf"
        res = remap_project_printer(src, out, target_printer="Creality K1", index=self.index, orca_version="2.5.5")
        self.assertTrue(res["applied"])
        self.assertEqual(res["to_printer"], "Creality K1 0.4 nozzle")

        # Unknown profile -> ValueError with suggestion
        with self.assertRaises(ValueError) as ctx:
            resolve_target_printer("Bambu Lab P1S 0.4 nozle", src, index=self.index)
        self.assertIn("Unknown local printer profile", str(ctx.exception))
        self.assertIn("Bambu Lab P1S 0.4 nozzle", str(ctx.exception))

    def test_oversized_model_fails_closed_against_small_bed(self):
        verts, tris = _cube_mesh((210.0, 210.0, 40.0))
        src = _write_3mf(self.root / "big.3mf", verts, tris)
        with self.assertRaises(ValueError) as ctx:
            remap_project_printer(
                src, self.root / "small.3mf", target_printer="Bambu Lab A1 mini 0.4 nozzle",
                index=self.index, orca_version="2.5.5",
            )
        msg = str(ctx.exception)
        self.assertIn("210.0x210.0x40.0", msg)
        self.assertIn("180.0x180.0x180.0", msg)


# ---------------------------------------------------------------------------
# 2. Mesh Health Diagnostics & Deterministic Repair Tests
# ---------------------------------------------------------------------------

class MeshRepairTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_unwelded_crack_stl_welds_to_watertight(self):
        verts, tris = _cube_mesh((20.0, 20.0, 20.0))
        # Split vertex 0 on one triangle by 3e-6 mm (< weld_eps=1e-5) to create an open crack
        cracked_verts = list(verts) + [(3e-6, 0.0, 0.0)]
        cracked_tris = list(tris)
        cracked_tris[0] = (8, 2, 1)
        stl = _write_binary_stl(self.root / "cracked.stl", cracked_verts, cracked_tris)

        before = inspect_mesh_health(stl)
        self.assertFalse(before["is_watertight"])
        self.assertGreater(before["open_edges"], 0)
        self.assertTrue(before["needs_repair"])

        repaired = self.root / "cracked-fixed.stl"
        res = repair_mesh(stl, repaired, weld_eps=1e-5)
        self.assertTrue(res["applied"])
        self.assertFalse(res["rolled_back"])
        self.assertEqual(res["after"]["open_edges"], 0)
        self.assertTrue(res["after"]["is_watertight"])
        self.assertLessEqual(res["aabb_delta_mm"], 0.1)

    def test_deleted_face_hole_closed_and_aabb_preserved(self):
        verts, tris = _cube_mesh((30.0, 20.0, 15.0))
        # Delete the two triangles forming the top (+Z) face -> 4-edge square hole
        holed_tris = [t for t in tris if t not in ((4, 5, 6), (4, 6, 7))]
        stl = _write_ascii_stl(self.root / "hole.stl", verts, holed_tris)

        before = inspect_mesh_health(stl)
        self.assertEqual(before["open_edges"], 4)
        self.assertFalse(before["is_watertight"])

        out = self.root / "hole-fixed.stl"
        res = repair_mesh(stl, out)
        self.assertTrue(res["applied"])
        self.assertTrue(res["after"]["is_watertight"])
        self.assertEqual(res["after"]["open_edges"], 0)
        self.assertIn("fill_holes", res["steps"])
        self.assertLessEqual(res["aabb_delta_mm"], 0.1)

    def test_flipped_normals_duplicate_and_degenerate_repaired(self):
        verts, tris = _cube_mesh((25.0, 25.0, 25.0))
        broken = list(tris)
        # Flip 3 triangles
        broken[0] = (broken[0][0], broken[0][2], broken[0][1])
        broken[4] = (broken[4][0], broken[4][2], broken[4][1])
        broken[8] = (broken[8][0], broken[8][2], broken[8][1])
        # Add duplicate and degenerate triangles
        broken.append(tris[1])
        broken.append((0, 0, 1))
        stl = _write_binary_stl(self.root / "messy.stl", verts, broken)

        before = inspect_mesh_health(stl)
        self.assertGreater(before["inconsistent_winding_edges"], 0)
        self.assertEqual(before["duplicate_triangles"], 1)
        self.assertEqual(before["degenerate_triangles"], 1)

        out = self.root / "messy-fixed.stl"
        res = repair_mesh(stl, out)
        self.assertTrue(res["applied"])
        self.assertEqual(res["after"]["inconsistent_winding_edges"], 0)
        self.assertEqual(res["after"]["duplicate_triangles"], 0)
        self.assertEqual(res["after"]["degenerate_triangles"], 0)
        self.assertTrue(res["after"]["is_watertight"])

    def test_3mf_repair_preserves_paint_color_and_model_settings(self):
        verts, tris = _cube_mesh((20.0, 20.0, 20.0))
        # Flip 2 triangles and delete 1 triangle (3-edge hole) while preserving paint_color
        broken = list(tris[:-1])
        broken[0] = (broken[0][0], broken[0][2], broken[0][1])
        broken[1] = (broken[1][0], broken[1][2], broken[1][1])
        paint = {0: {"paint_color": "4"}, 2: {"paint_color": "8"}}
        ms_xml = '<?xml version="1.0" encoding="UTF-8"?><config><object id="1"><metadata key="name" value="painted_box"/></object></config>'
        src = _write_3mf(
            self.root / "painted-broken.3mf",
            verts,
            broken,
            paint_attrs=paint,
            model_settings_xml=ms_xml,
        )

        out = self.root / "painted-fixed.3mf"
        res = repair_mesh(src, out)
        self.assertTrue(res["applied"])
        self.assertTrue(res["after"]["is_watertight"])

        with ZipFile(out) as zf:
            self.assertIn("Metadata/model_settings.config", zf.namelist())
            self.assertIn("painted_box", zf.read("Metadata/model_settings.config").decode("utf-8"))
            model_txt = zf.read("3D/3dmodel.model").decode("utf-8")
            self.assertIn('paint_color="4"', model_txt)
            self.assertIn('paint_color="8"', model_txt)

    def test_large_mesh_skipped_in_auto_health_check(self):
        verts, tris = _cube_mesh((20.0, 20.0, 20.0))
        stl = _write_binary_stl(self.root / "box.stl", verts, tris)
        health = inspect_mesh_health(stl, max_tris_full=5)
        self.assertTrue(health["skipped_large_mesh"])
        self.assertFalse(health["needs_repair"])
        self.assertIsNone(health["is_watertight"])

    def test_healthy_model_noop_under_repair_auto(self):
        verts, tris = _cube_mesh((20.0, 20.0, 20.0))
        src = _write_3mf(self.root / "healthy.3mf", verts, tris)

        def fake_runner(args, work, timeout):
            _write_3mf(work / "sliced.3mf", verts, tris, sliced=True)
            return 0, "ok"

        out_dir = self.root / "run-healthy"
        report = engine.optimize(
            src, out_dir, Path("fake-orca"), orientations=["original"],
            runner=fake_runner, repair="auto",
        )
        self.assertFalse(report["mesh_repair"]["applied"])
        self.assertEqual(report["mesh_repair"]["reason"], "mesh_healthy")


# ---------------------------------------------------------------------------
# 3. CLI Receipts, Legacy Plan Compat, MCP & REST Integration Tests
# ---------------------------------------------------------------------------

class Wave1PipelineIntegrationTests(unittest.TestCase):
    def setUp(self):
        clear_profile_cache()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.verts, self.tris = _cube_mesh((20.0, 20.0, 20.0))
        self.src = _write_3mf(self.root / "model.3mf", self.verts, self.tris)
        self.sys_dir, self.user_dir = _build_mock_profile_tree(self.root)
        self.mock_index = discover_profiles(
            system_dir=self.sys_dir, user_dir=self.user_dir, orca_version="2.5.5"
        )

    def tearDown(self):
        clear_profile_cache()
        self.tmp.cleanup()

    def _fake_runner(self, args, work, timeout):
        _write_3mf(work / "sliced.3mf", self.verts, self.tris, sliced=True)
        return 0, "ok"

    def _patched_optimize(self, *args, **kwargs):
        kwargs.setdefault("runner", self._fake_runner)
        return engine.optimize(*args, **kwargs)

    def test_request_id_conflict_on_printer_profile_or_repair_change_cli(self):
        plan1 = self.root / "plan1.json"
        plan2 = self.root / "plan2.json"
        plan3 = self.root / "plan3.json"

        with mock.patch("slicerx.profiles.discover_profiles", return_value=self.mock_index):
            rc1, _ = _run_cli(["--format", "json", "plan", str(self.src), "--repair", "auto", "--save-plan", str(plan1)])
            self.assertEqual(rc1, 0)
            rc2, _ = _run_cli(["--format", "json", "plan", str(self.src), "--repair", "off", "--save-plan", str(plan2)])
            self.assertEqual(rc2, 0)
            rc3, _ = _run_cli(["--format", "json", "plan", str(self.src), "--printer-profile", "auto", "--save-plan", str(plan3)])
            self.assertEqual(rc3, 0)

            p1 = json.loads(plan1.read_text(encoding="utf-8"))
            p2 = json.loads(plan2.read_text(encoding="utf-8"))
            p3 = json.loads(plan3.read_text(encoding="utf-8"))
            self.assertNotEqual(p1["params_sha256"], p2["params_sha256"])
            self.assertNotEqual(p1["params_sha256"], p3["params_sha256"])

            fake_orca = self.root / "orca-slicer.exe"
            fake_orca.write_bytes(b"MZ")
            with mock.patch("slicerx.cli.locate_engine", return_value=fake_orca), \
                 mock.patch("slicerx.cli.optimize", side_effect=self._patched_optimize):
                rc_ok, _ = _run_cli([
                    "--format", "json", "execute", "--plan", str(plan1),
                    "--out", str(self.root / "out1"), "--confirm", "--request-id", "w1-conflict-01",
                ])
                self.assertEqual(rc_ok, 0)

                # Same request_id with changed --repair -> exit 2 (conflict)
                rc_c1, out_c1 = _run_cli([
                    "--format", "json", "execute", "--plan", str(plan2),
                    "--out", str(self.root / "out2"), "--confirm", "--request-id", "w1-conflict-01",
                ])
                self.assertEqual(rc_c1, 2)
                self.assertIn("error", json.loads(out_c1))

                # Same request_id with changed --printer-profile -> exit 2 (conflict)
                rc_c2, out_c2 = _run_cli([
                    "--format", "json", "execute", "--plan", str(plan3),
                    "--out", str(self.root / "out3"), "--confirm", "--request-id", "w1-conflict-01",
                ])
                self.assertEqual(rc_c2, 2)
                self.assertIn("error", json.loads(out_c2))

    def test_cli_unknown_printer_profile_returns_exit_2(self):
        with mock.patch("slicerx.profiles.discover_profiles", return_value=self.mock_index):
            rc, out = _run_cli([
                "--format", "json", "plan", str(self.src), "--printer-profile", "NonExistentPrinter 9000",
            ])
        self.assertEqual(rc, 2)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "error")
        self.assertIn("Unknown local printer profile", payload["error"])

    def test_legacy_v04_saved_plan_executes_without_breaking(self):
        _, digests = engine._build_plan_internal(self.src, orientations=["original"], budget=1)
        legacy_v04_plan = {
            "input": str(self.src.resolve()),
            "input_sha256": hashlib.sha256(self.src.read_bytes()).hexdigest(),
            "params_sha256": digests["v04"],
            "stage1_orientations": ["original"],
            "objective": "balanced",
            "search": "orientation",
            "budget": 1,
            "timeout": 180,
            "allow_warnings": False,
            "warning_policy": "no-new",
            "allow_tradeoffs": False,
            "lock_z": False,
            "no_supports": False,
            "max_time": None,
            "max_waste": None,
            "allow_adhesion_risk": False,
            "max_slices": 1,
            "profiles": {},
        }
        plan_file = self.root / "legacy_v04.json"
        plan_file.write_text(json.dumps(legacy_v04_plan), encoding="utf-8")
        fake_orca = self.root / "orca-slicer.exe"
        fake_orca.write_bytes(b"MZ")
        with mock.patch("slicerx.cli.locate_engine", return_value=fake_orca), \
             mock.patch("slicerx.cli.optimize", side_effect=self._patched_optimize):
            rc, out = _run_cli([
                "--format", "json", "execute", "--plan", str(plan_file),
                "--out", str(self.root / "legacy-out"), "--confirm", "--request-id", "w1-legacy-v04",
            ])
        self.assertEqual(rc, 0, out)

    def test_mcp_and_rest_forward_printer_profile_and_repair_and_409_conflict(self):
        ws = self.root / "ws"
        ws.mkdir()
        _write_3mf(ws / "part.3mf", self.verts, self.tris)
        fake_orca = self.root / "orca-slicer.exe"
        fake_orca.write_bytes(b"MZ")

        with mock.patch("slicerx.profiles.discover_profiles", return_value=self.mock_index), \
             mock.patch("slicerx.jobs.optimize", side_effect=self._patched_optimize):
            with Jobs(ws, fake_orca) as jobs:
                # 1. MCP tool forwarding
                mcp = build_server(jobs)
                plan_res = asyncio.run(mcp.call_tool("slicerx_plan", {
                    "input": "part.3mf",
                    "printer_profile": "auto",
                    "repair": "off",
                }))
                plan_payload = json.loads(plan_res[0].text)
                self.assertEqual(plan_payload["printer_profile"], "auto")
                self.assertEqual(plan_payload["repair"], "off")
                self.assertIsInstance(plan_payload["printer_remap"], dict)

                sub_res = asyncio.run(mcp.call_tool("slicerx_submit", {
                    "input": "part.3mf",
                    "orientations": ["original"],
                    "budget": 1,
                    "printer_profile": "auto",
                    "repair": "auto",
                    "request_id": "mcp-w1-01",
                }))
                sub_payload = json.loads(sub_res[0].text)
                done = jobs.wait(sub_payload["job_id"], timeout=10)
                self.assertEqual(done["status"], "complete")
                self.assertEqual(done["report"]["printer_profile"], "auto")
                self.assertEqual(done["report"]["repair"], "auto")

                # 2. REST forwarding + 409 conflict on repair change
                token = "t" * 32
                httpd = make_server(jobs, token, port=0)
                port = httpd.server_address[1]
                t = threading.Thread(target=httpd.serve_forever, daemon=True)
                t.start()
                try:
                    def post(path: str, body: dict):
                        req = Request(
                            f"http://127.0.0.1:{port}{path}",
                            data=json.dumps(body).encode("utf-8"),
                            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                            method="POST",
                        )
                        with urlopen(req, timeout=10) as resp:
                            return resp.status, json.loads(resp.read().decode("utf-8"))

                    st_p, data_p = post("/plan", {"input": "part.3mf", "printer_profile": "auto", "repair": "always"})
                    self.assertEqual(st_p, 200)
                    self.assertEqual(data_p["repair"], "always")
                    self.assertEqual(data_p["printer_profile"], "auto")

                    st_j, data_j = post("/jobs", {
                        "input": "part.3mf", "orientations": ["original"], "budget": 1,
                        "repair": "auto", "request_id": "rest-w1-01",
                    })
                    self.assertEqual(st_j, 202)
                    jobs.wait(data_j["job_id"], timeout=10)

                    # Conflict: same request_id with repair="off" -> HTTP 409
                    with self.assertRaises(HTTPError) as ctx:
                        post("/jobs", {
                            "input": "part.3mf", "orientations": ["original"], "budget": 1,
                            "repair": "off", "request_id": "rest-w1-01",
                        })
                    self.assertEqual(ctx.exception.code, 409)
                finally:
                    httpd.shutdown()
                    httpd.server_close()

    def test_contracts_and_toon_formatting_include_wave1_fields(self):
        schema = get_operation_schema("plan")
        props = schema["input_schema"]["properties"]
        self.assertIn("printer_profile", props)
        self.assertIn("repair", props)
        self.assertEqual(props["repair"]["enum"], ["auto", "always", "off"])

        fake_report = {
            "status": "complete",
            "winner": "original",
            "objective": "balanced",
            "warning_policy": "no-new",
            "printer_profile": "auto",
            "repair": "auto",
            "printer_remap": {
                "applied": True,
                "from_printer": "Bambu Lab X2D 0.4 nozzle",
                "to_printer": "Bambu Lab P1S 0.4 nozzle",
                "reason": "unsupported",
                "bed_size_mm": [256.0, 256.0, 250.0],
            },
            "mesh_repair": {
                "mode": "auto",
                "applied": True,
                "rolled_back": False,
                "reason": "repaired",
                "steps": ["fill_holes"],
                "aabb_delta_mm": 0.0,
                "before": {"open_edges": 4, "inconsistent_winding_edges": 2},
                "after": {"open_edges": 0, "inconsistent_winding_edges": 0},
            },
            "candidates": [],
        }
        comp = compact_report(fake_report)
        self.assertEqual(comp["printer_remap"]["to_printer"], "Bambu Lab P1S 0.4 nozzle")
        self.assertTrue(comp["mesh_repair"]["applied"])
        toon = render_output(fake_report, fmt="toon")
        self.assertIn("printer_remap: Bambu Lab X2D 0.4 nozzle -> Bambu Lab P1S 0.4 nozzle", toon)
        self.assertIn("mesh_repair: applied", toon)


if __name__ == "__main__":
    unittest.main()
