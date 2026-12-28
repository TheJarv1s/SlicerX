"""Wave 4 (v0.5.0) offline tests: smart per-object orientation, multi-plate split, aggregation, and adapters."""
from __future__ import annotations

import hashlib
import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock
from xml.etree import ElementTree as ET

import slicerx
from slicerx import cli, engine
from slicerx.adhesion import assess_adhesion_risk, inspect_first_layer
from slicerx.contracts import get_operation_schema
from slicerx.engine import (
    SliceError,
    export_candidate,
    inspect_source,
    optimize,
    read_metrics,
)
from slicerx.formatters import compact_report, render_output
from slicerx.geometry import (
    inspect_geometry,
    plan_multi_plate_split,
    rank_item_orientations,
    rotate_project_items,
    same_item_dimensions,
    split_project_plates,
)
from slicerx.jobs import Jobs
from slicerx.mcp_server import build_server
from slicerx.rest import make_server
from slicerx.tuning import Variant, plan_variants, validate_variant


def _run_cli(argv: list[str]) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.main(argv)
    return rc, buf.getvalue()


def _box_mesh(sx: float, sy: float, sz: float, *, offset=(0.0, 0.0, 0.0)):
    hx, hy, hz = sx / 2.0, sy / 2.0, sz / 2.0
    ox, oy, oz = offset
    verts = [
        (ox - hx, oy - hy, oz - hz),
        (ox + hx, oy - hy, oz - hz),
        (ox + hx, oy + hy, oz - hz),
        (ox - hx, oy + hy, oz - hz),
        (ox - hx, oy - hy, oz + hz),
        (ox + hx, oy - hy, oz + hz),
        (ox + hx, oy + hy, oz + hz),
        (ox - hx, oy + hy, oz + hz),
    ]
    tris = [
        (0, 2, 1), (0, 3, 2),
        (4, 5, 6), (4, 6, 7),
        (0, 1, 5), (0, 5, 4),
        (2, 3, 7), (2, 7, 6),
        (0, 4, 7), (0, 7, 3),
        (1, 2, 6), (1, 6, 5),
    ]
    return verts, tris


def _default_profile(extra: dict | None = None) -> dict:
    prof = {
        "printer_model": "Bambu Lab P1S",
        "printer_settings_id": "Bambu Lab P1S 0.4 nozzle",
        "print_settings_id": "0.20mm Standard @BBL X1C",
        "nozzle_diameter": ["0.4"],
        "printable_area": ["0x0", "256x0", "256x256", "0x256"],
        "curr_bed_type": "Textured PEI Plate",
        "filament_settings_id": ["Generic PLA", "Generic PLA"],
        "filament_type": ["PLA", "PLA"],
        "filament_colour": ["#26A69A", "#7841CE"],
        "layer_height": "0.2",
        "initial_layer_print_height": "0.2",
        "wall_loops": "2",
        "top_shell_layers": "4",
        "bottom_shell_layers": "3",
        "top_shell_thickness": "0.8",
        "bottom_shell_thickness": "0.6",
        "sparse_infill_density": "15%",
        "sparse_infill_pattern": "grid",
        "enable_support": "0",
        "support_type": "normal(auto)",
        "support_style": "default",
        "support_on_build_plate_only": "0",
        "support_threshold_angle": "30",
        "support_top_z_distance": "0.2",
        "support_bottom_z_distance": "0.2",
        "support_interface_top_layers": "2",
        "support_interface_bottom_layers": "2",
        "support_filament": "0",
        "support_interface_filament": "0",
        "enable_prime_tower": "1",
        "prime_tower_width": "35",
        "prime_tower_brim_width": "3",
        "wipe_tower_wall_type": "rib",
        "flush_into_infill": "0",
        "flush_into_support": "0",
        "flush_multiplier": ["1"],
        "print_sequence": "by layer",
        "fuzzy_skin": "none",
        "fuzzy_skin_thickness": "0.3",
        "fuzzy_skin_point_distance": "0.8",
        "seam_position": "aligned",
        "outer_wall_speed": ["200"],
        "inner_wall_speed": ["300"],
        "travel_speed": ["500"],
        "nozzle_temperature": ["220", "220"],
        "textured_plate_temp": ["55", "55"],
        "bed_temperature": ["55", "55"],
        "scale": "1",
        "gcode_flavor": "klipper",
        "use_relative_e_distances": "1",
        "brim_type": "no_brim",
        "brim_width": "5",
        "different_settings_to_system": ["", "", "", ""],
    }
    if extra:
        prof.update(extra)
    return prof


def _write_multi_item_3mf(
    path: Path,
    items: list[dict],
    *,
    profile_extra: dict | None = None,
) -> Path:
    """Create an unsliced multi-item 3MF.

    Each item dict: {oid, name, size=(sx,sy,sz), pos=(cx,cy,cz), extruder="1", paint_all=None, paint_split=False}
    """
    obj_xml_parts = []
    build_parts = []
    ms_obj_parts = []
    ms_inst_parts = []
    for idx, it in enumerate(items, start=1):
        oid = str(it.get("oid", idx))
        name = it.get("name", f"item_{oid}")
        sx, sy, sz = it["size"]
        cx, cy, cz = it.get("pos", (80.0 + idx * 50.0, 128.0, sz / 2.0))
        ext = str(it.get("extruder", "1"))
        verts, tris = _box_mesh(sx, sy, sz)
        v_xml = "\n".join(f'          <vertex x="{x:.6g}" y="{y:.6g}" z="{z:.6g}" />' for x, y, z in verts)
        t_lines = []
        for t_i, (a, b, c) in enumerate(tris):
            p_attr = ""
            if it.get("paint_split") and t_i >= len(tris) // 2:
                p_attr = ' paint_color="8"'
            elif it.get("paint_all"):
                p_attr = f' paint_color="{it["paint_all"]}"'
            t_lines.append(f'          <triangle v1="{a}" v2="{b}" v3="{c}"{p_attr} />')
        t_xml = "\n".join(t_lines)
        obj_xml_parts.append(
            f'    <object id="{oid}" type="model">\n'
            '      <mesh>\n'
            f'        <vertices>\n{v_xml}\n        </vertices>\n'
            f'        <triangles>\n{t_xml}\n        </triangles>\n'
            '      </mesh>\n'
            '    </object>'
        )
        t_str = f"1 0 0 0 1 0 0 0 1 {cx:.6g} {cy:.6g} {cz:.6g}"
        build_parts.append(f'    <item objectid="{oid}" transform="{t_str}" printable="1" />')
        ms_obj_parts.append(
            f'  <object id="{oid}">\n'
            f'    <metadata key="name" value="{name}"/>\n'
            f'    <metadata key="extruder" value="{ext}"/>\n'
            f'    <part id="{oid}" subtype="normal_part">\n'
            f'      <metadata key="name" value="{name}"/>\n'
            f'      <metadata key="matrix" value="1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"/>\n'
            f'      <metadata key="extruder" value="{ext}"/>\n'
            '    </part>\n'
            '  </object>'
        )
        ms_inst_parts.append(
            '    <model_instance>\n'
            f'      <metadata key="object_id" value="{oid}"/>\n'
            '      <metadata key="instance_id" value="0"/>\n'
            f'      <metadata key="identify_id" value="{100 + idx}"/>\n'
            '    </model_instance>'
        )

    model_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
        'xmlns:BambuStudio="http://schemas.bambulab.com/package/2021">\n'
        '  <metadata name="BambuStudio:3mfVersion">1</metadata>\n'
        '  <resources>\n' + "\n".join(obj_xml_parts) + '\n  </resources>\n'
        '  <build>\n' + "\n".join(build_parts) + '\n  </build>\n'
        '</model>\n'
    )
    ms_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<config>\n' + "\n".join(ms_obj_parts) + '\n'
        '  <plate>\n'
        '    <metadata key="plater_id" value="1"/>\n'
        '    <metadata key="plater_name" value=""/>\n'
        '    <metadata key="locked" value="false"/>\n'
        + "\n".join(ms_inst_parts) + '\n'
        '  </plate>\n'
        '  <assemble/>\n'
        '</config>\n'
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("3D/3dmodel.model", model_xml)
        z.writestr("Metadata/project_settings.config", json.dumps(_default_profile(profile_extra)))
        z.writestr("Metadata/model_settings.config", ms_xml)
    return path


def _layer1_gcode(
    *,
    z_height: float,
    x0: float,
    y0: float,
    w: float,
    h: float,
    lines: int = 10,
    e_per_mm: float = 0.04,
) -> str:
    out = [
        "; filament_diameter: 1.75",
        f"; max_z_height: {z_height:.2f}",
        "M83",
        "; CHANGE_LAYER",
        "; Z_HEIGHT: 0.2",
        "; LAYER_HEIGHT: 0.2",
        "; FEATURE: Outer wall",
    ]
    step = h / max(1, lines)
    for i in range(lines + 1):
        y = y0 + i * step
        out.append(f"G0 X{x0:.2f} Y{y:.2f} F6000")
        out.append(f"G1 X{x0 + w:.2f} Y{y:.2f} E{w * e_per_mm:.4f} F1200")
    out.append("; CHANGE_LAYER")
    out.append("; Z_HEIGHT: 0.4")
    return "\n".join(out) + "\n"


def _add_slice_data(
    src_3mf: Path,
    dst_3mf: Path,
    plate_specs: list[dict],
    *,
    profile_extra: dict | None = None,
) -> Path:
    """Copy src_3mf to dst_3mf with synthetic multi-plate statistics, slice_info, and G-code."""
    plate_xml_parts = []
    extra_files: dict[str, bytes] = {}
    for spec in plate_specs:
        pid = int(spec["plate_id"])
        objs = spec.get("objects", [{"name": f"obj_{pid}", "skipped": "false"}])
        obj_xml = "".join(
            f'<object identify_id="{100 + pid}" name="{o["name"]}" skipped="{o.get("skipped", "false")}"/>'
            for o in objs
        )
        warn_xml = "".join(
            f'<warning msg="{m}" level="{lv}"/>' for m, lv in (spec.get("warnings") or [])
        )
        layer_xml = ""
        if spec.get("layer_filaments"):
            layer_xml = (
                "<layer_filament_lists>"
                + "".join(
                    f'<layer_filament_list filament_list="{fl}" layer_ranges="{lr}"/>'
                    for fl, lr in spec["layer_filaments"]
                )
                + "</layer_filament_lists>"
            )
        plate_xml_parts.append(
            "<plate>"
            f'<metadata key="index" value="{pid}"/>'
            f'<metadata key="outside" value="{spec.get("outside", "false")}"/>'
            f"{obj_xml}{warn_xml}{layer_xml}"
            "</plate>"
        )
        stats = {
            "version": 1,
            "generator": spec.get("generator", "OrcaSlicer 2.5.5"),
            "units": {"time": "s", "weight": "g"},
            "summary": {
                "time": float(spec["seconds"]),
                "weight": float(spec["grams"]),
                "filament_changes": int(spec.get("changes", 0)),
                "filaments": spec["filaments"],
            },
        }
        extra_files[f"Metadata/plate_{pid}.statistics.json"] = json.dumps(stats).encode("utf-8")
        extra_files[f"Metadata/plate_{pid}.gcode"] = spec.get("gcode", "; stub\n").encode("utf-8")

    slice_info = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<config>'
        + "".join(plate_xml_parts)
        + "</config>"
    ).encode("utf-8")
    extra_files["Metadata/slice_info.config"] = slice_info

    with zipfile.ZipFile(src_3mf) as zin, zipfile.ZipFile(dst_3mf, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            if info.filename in extra_files:
                continue
            if info.filename == "Metadata/project_settings.config" and profile_extra:
                cfg = json.loads(zin.read(info))
                cfg.update(profile_extra)
                zout.writestr(info, json.dumps(cfg).encode("utf-8"))
            else:
                zout.writestr(info, zin.read(info))
        for name, data in extra_files.items():
            zout.writestr(name, data)
    return dst_3mf


class Wave4VersionAndContractTests(unittest.TestCase):
    def test_version_is_050_and_contract_has_multi_plate(self):
        self.assertEqual(slicerx.__version__, "0.5.0")
        rc, out = _run_cli(["--version"])
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "slicerx 0.5.0")
        schema = get_operation_schema("plan")
        self.assertEqual(schema["input_schema"]["properties"]["multi_plate"], {"enum": ["auto", "off"]})
        self.assertIn("multi_plate", schema["output_summary_fields"])


class Wave4PerObjectOrientationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def test_rank_item_orientations_and_rotate_project_items_indep(self):
        # Item A: 40x12x45 tall thin wall -> laying on 40x45 side needs x90 or x-90 (z_height 45 -> 12).
        # Item B: 12x40x35 tall thin wall -> laying on 40x35 side needs y90 or y-90 (z_height 35 -> 12).
        src = _write_multi_item_3mf(
            self.root / "two-tall.3mf",
            [
                {"oid": 1, "name": "wall_a", "size": (40.0, 12.0, 45.0), "pos": (80.0, 128.0, 22.5), "extruder": "1"},
                {"oid": 2, "name": "wall_b", "size": (12.0, 40.0, 35.0), "pos": (170.0, 128.0, 17.5), "extruder": "1"},
            ],
        )
        rankings = rank_item_orientations(src, objective="balanced")
        self.assertEqual(len(rankings), 2)
        self.assertIn(rankings[0]["best_orientation"], ("x90", "x-90"))
        self.assertIn(rankings[1]["best_orientation"], ("y90", "y-90"))
        self.assertGreater(rankings[0]["score_gain"], 0.1)
        self.assertGreater(rankings[1]["score_gain"], 0.1)

        # lock_z=True keeps both at original
        locked = rank_item_orientations(src, objective="balanced", lock_z=True)
        self.assertEqual([r["best_orientation"] for r in locked], ["original", "original"])

        # rotate_project_items rotates both independently, grounds to z_min=0, and keeps non-overlapping AABBs
        dst = self.root / "both-rotated.3mf"
        chosen = [rankings[0]["best_orientation"], rankings[1]["best_orientation"]]
        rotate_project_items(src, dst, chosen)
        base_g = inspect_geometry(src)
        rot_g = inspect_geometry(dst)
        self.assertTrue(same_item_dimensions(base_g, rot_g, chosen, allow_inplane_rotation=False))
        for obj in rot_g["objects"]:
            self.assertAlmostEqual(obj["bounds_mm"][2], 0.0, places=3)
            self.assertAlmostEqual(obj["bounds_mm"][5] - obj["bounds_mm"][2], 12.0, places=2)
        # Ensure XY AABBs do not overlap
        a, b = rot_g["objects"][0]["bounds_mm"], rot_g["objects"][1]["bounds_mm"]
        overlap = (a[0] < b[3] and a[3] > b[0] and a[1] < b[4] and a[4] > b[1])
        self.assertFalse(overlap)


class Wave4MultiPlatePlanAndSplitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def test_plan_multi_plate_mixed_distinct_and_same_color(self):
        # Mixed AMS: item 1 multicolor (paint_split) + item 2 monocolor (ext 1) -> 2 plates
        mixed = _write_multi_item_3mf(
            self.root / "mixed.3mf",
            [
                {"oid": 1, "name": "multi", "size": (20.0, 20.0, 20.0), "pos": (80.0, 128.0, 10.0), "extruder": "1", "paint_split": True},
                {"oid": 2, "name": "mono", "size": (15.0, 15.0, 30.0), "pos": (170.0, 128.0, 15.0), "extruder": "1"},
            ],
        )
        mp_mixed = plan_multi_plate_split(mixed)
        self.assertIsNotNone(mp_mixed)
        self.assertEqual(mp_mixed["plate_count"], 2)
        self.assertEqual(mp_mixed["plate_groups"], [[0], [1]])
        self.assertEqual(mp_mixed["reason"], "mixed_multicolor_and_monocolor")

        # Distinct monocolor filaments (ext 1 + ext 2) -> 2 plates
        distinct = _write_multi_item_3mf(
            self.root / "distinct.3mf",
            [
                {"oid": 1, "name": "part_a", "size": (20.0, 20.0, 20.0), "pos": (80.0, 128.0, 10.0), "extruder": "1"},
                {"oid": 2, "name": "part_b", "size": (20.0, 20.0, 20.0), "pos": (170.0, 128.0, 10.0), "extruder": "2"},
            ],
        )
        mp_dist = plan_multi_plate_split(distinct)
        self.assertIsNotNone(mp_dist)
        self.assertEqual(mp_dist["plate_count"], 2)
        self.assertEqual(mp_dist["plate_groups"], [[0], [1]])
        self.assertEqual(mp_dist["reason"], "separate_monocolor_filaments")

        # Same single filament -> None (must not waste a budget slot)
        same = _write_multi_item_3mf(
            self.root / "same.3mf",
            [
                {"oid": 1, "name": "part_a", "size": (20.0, 20.0, 20.0), "pos": (80.0, 128.0, 10.0), "extruder": "1"},
                {"oid": 2, "name": "part_b", "size": (20.0, 20.0, 20.0), "pos": (170.0, 128.0, 10.0), "extruder": "1"},
            ],
        )
        self.assertIsNone(plan_multi_plate_split(same))

    def test_split_project_plates_layout_and_metadata_preservation(self):
        src = _write_multi_item_3mf(
            self.root / "two-ext.3mf",
            [
                {"oid": 1, "name": "part_a", "size": (20.0, 20.0, 15.0), "pos": (80.0, 128.0, 7.5), "extruder": "1"},
                {"oid": 2, "name": "part_b", "size": (16.0, 16.0, 12.0), "pos": (170.0, 128.0, 6.0), "extruder": "2"},
            ],
        )
        # Put fake stale cache files in src to verify stripping
        stale = self.root / "two-ext-stale.3mf"
        _add_slice_data(
            src,
            stale,
            [
                {
                    "plate_id": 1, "seconds": 100.0, "grams": 5.0, "changes": 10,
                    "objects": [{"name": "part_a"}, {"name": "part_b"}],
                    "filaments": [
                        {"id": 1, "weight": 2.5, "model": {"weight": 2.0}, "support": {"weight": 0.0}, "prime_tower": {"weight": 0.25}, "flush": {"weight": 0.25}},
                        {"id": 2, "weight": 2.5, "model": {"weight": 2.0}, "support": {"weight": 0.0}, "prime_tower": {"weight": 0.25}, "flush": {"weight": 0.25}},
                    ],
                }
            ],
        )
        dst = self.root / "split.3mf"
        info = split_project_plates(stale, dst, [[0], [1]])
        self.assertEqual(info["plate_count"], 2)
        g = inspect_geometry(dst)
        self.assertEqual(len(g["objects"]), 2)
        # Plate 1 centered at (128, 128), Plate 2 shifted by 1.2 * 256 = 307.2 -> (435.2, 128)
        o0, o1 = g["objects"][0]["bounds_mm"], g["objects"][1]["bounds_mm"]
        self.assertAlmostEqual((o0[0] + o0[3]) * 0.5, 128.0, places=2)
        self.assertAlmostEqual((o1[0] + o1[3]) * 0.5, 435.2, places=2)
        self.assertAlmostEqual(o0[2], 0.0, places=3)
        self.assertAlmostEqual(o1[2], 0.0, places=3)
        with zipfile.ZipFile(dst) as z:
            names = z.namelist()
            self.assertNotIn("Metadata/slice_info.config", names)
            self.assertNotIn("Metadata/plate_1.statistics.json", names)
            self.assertNotIn("Metadata/plate_1.gcode", names)
            ms = ET.fromstring(z.read("Metadata/model_settings.config"))
            self.assertEqual(len(ms.findall("plate")), 2)
            self.assertEqual(len(ms.findall("object")), 2)
        # inspect_source reports plate_count == 2 on unsliced multi-plate project
        ins = inspect_source(dst)
        self.assertEqual(ins["mode"], "project_preflight")
        self.assertEqual(ins["plate_count"], 2)


class Wave4MetricsAdhesionAndWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def test_read_metrics_and_adhesion_aggregate_multi_plate_and_fail_closed(self):
        base_3mf = _write_multi_item_3mf(
            self.root / "two.3mf",
            [
                {"oid": 1, "name": "box1", "size": (20.0, 20.0, 15.0), "pos": (128.0, 128.0, 7.5), "extruder": "1"},
                {"oid": 2, "name": "pin2", "size": (4.0, 4.0, 50.0), "pos": (435.2, 128.0, 25.0), "extruder": "2"},
            ],
        )
        sliced = self.root / "two-sliced.3mf"
        _add_slice_data(
            base_3mf,
            sliced,
            [
                {
                    "plate_id": 1, "seconds": 600.0, "grams": 10.0, "changes": 0,
                    "objects": [{"name": "box1", "skipped": "false"}],
                    "warnings": [("bed_temperature_too_high_than_filament", "3")],
                    "filaments": [{"id": 1, "weight": 10.0, "model": {"weight": 9.0}, "support": {"weight": 1.0}, "prime_tower": {"weight": 0.0}, "flush": {"weight": 0.0}}],
                    "gcode": _layer1_gcode(z_height=15.0, x0=118.0, y0=118.0, w=20.0, h=20.0, lines=10, e_per_mm=0.04),
                },
                {
                    "plate_id": 2, "seconds": 400.0, "grams": 6.0, "changes": 0,
                    "objects": [{"name": "pin2", "skipped": "false"}],
                    "warnings": [("bed_temperature_too_high_than_filament", "3")],
                    "filaments": [{"id": 2, "weight": 6.0, "model": {"weight": 5.5}, "support": {"weight": 0.5}, "prime_tower": {"weight": 0.0}, "flush": {"weight": 0.0}}],
                    # Tiny contact area (2x2mm, tall 50mm) -> high adhesion risk on plate_2!
                    "gcode": _layer1_gcode(z_height=50.0, x0=126.0, y0=126.0, w=2.0, h=2.0, lines=2, e_per_mm=0.03),
                },
            ],
        )
        m = read_metrics(sliced)
        self.assertEqual(m.plate_count, 2)
        self.assertAlmostEqual(m.seconds, 1000.0, places=2)
        self.assertAlmostEqual(m.grams, 16.0, places=3)
        self.assertAlmostEqual(m.support_grams, 1.5, places=3)
        self.assertAlmostEqual(m.waste_grams, 0.0, places=3)
        self.assertEqual(m.changes, 0)
        self.assertEqual(m.object_count, 2)
        self.assertEqual(m.filament_ids, (1, 2))
        self.assertEqual(len(m.warnings), 1)  # deduplicated
        self.assertEqual(len(m.plates), 2)

        # First layer aggregates risk; plate_2's high risk governs overall risk
        fl = inspect_first_layer(sliced)
        self.assertEqual(fl["plate_count"], 2)
        self.assertEqual(fl["worst_plate_id"], 2)
        assess = assess_adhesion_risk(fl, None)
        self.assertEqual(assess["adhesion_risk"], "high")
        self.assertTrue(any("plate_2:" in r for r in assess["adhesion_reasons"]))

        # Fail-closed: skipped object on plate 2 MUST raise SliceError
        skipped = self.root / "two-skipped.3mf"
        _add_slice_data(
            base_3mf,
            skipped,
            [
                {
                    "plate_id": 1, "seconds": 600.0, "grams": 10.0, "changes": 0,
                    "objects": [{"name": "box1", "skipped": "false"}],
                    "filaments": [{"id": 1, "weight": 10.0, "model": {"weight": 10.0}, "support": {"weight": 0.0}, "prime_tower": {"weight": 0.0}, "flush": {"weight": 0.0}}],
                },
                {
                    "plate_id": 2, "seconds": 400.0, "grams": 6.0, "changes": 0,
                    "objects": [{"name": "pin2", "skipped": "true"}],
                    "filaments": [{"id": 2, "weight": 6.0, "model": {"weight": 6.0}, "support": {"weight": 0.0}, "prime_tower": {"weight": 0.0}, "flush": {"weight": 0.0}}],
                },
            ],
        )
        with self.assertRaisesRegex(SliceError, "Model missing or skipped"):
            read_metrics(skipped)

        # Fail-closed: validate_variant rejects multi-plate-split if Orca collapsed back to 1 plate
        collapsed = self.root / "collapsed.3mf"
        _add_slice_data(
            base_3mf,
            collapsed,
            [
                {
                    "plate_id": 1, "seconds": 1000.0, "grams": 16.0, "changes": 20,
                    "objects": [{"name": "box1", "skipped": "false"}, {"name": "pin2", "skipped": "false"}],
                    "filaments": [
                        {"id": 1, "weight": 10.0, "model": {"weight": 9.0}, "support": {"weight": 0.0}, "prime_tower": {"weight": 0.5}, "flush": {"weight": 0.5}},
                        {"id": 2, "weight": 6.0, "model": {"weight": 5.0}, "support": {"weight": 0.0}, "prime_tower": {"weight": 0.5}, "flush": {"weight": 0.5}},
                    ],
                },
            ],
        )
        m_col = read_metrics(collapsed)
        with self.assertRaisesRegex(SliceError, "Expected 2 sliced plates"):
            validate_variant(m_col, m_col, Variant("multi-plate-split", "plate", arrange="keep", review_required=True, plate_groups=((0,), (1,))))

    def test_end_to_end_multi_plate_review_alternative_export_and_off_mode(self):
        src = _write_multi_item_3mf(
            self.root / "mixed-scene.3mf",
            [
                {"oid": 1, "name": "tall_a", "size": (40.0, 12.0, 45.0), "pos": (80.0, 128.0, 22.5), "extruder": "1"},
                {"oid": 2, "name": "tall_b", "size": (12.0, 40.0, 35.0), "pos": (170.0, 128.0, 17.5), "extruder": "2"},
            ],
        )

        def runner(args, work, timeout):
            name = work.name
            if name == "multi-plate-split":
                in_path = Path(args[-1])
                _add_slice_data(
                    in_path,
                    work / "sliced.3mf",
                    [
                        {
                            "plate_id": 1, "seconds": 900.0, "grams": 10.0, "changes": 0,
                            "objects": [{"name": "tall_a", "skipped": "false"}],
                            "filaments": [{"id": 1, "weight": 10.0, "model": {"weight": 10.0}, "support": {"weight": 0.0}, "prime_tower": {"weight": 0.0}, "flush": {"weight": 0.0}}],
                            "gcode": _layer1_gcode(z_height=45.0, x0=108.0, y0=122.0, w=40.0, h=12.0),
                        },
                        {
                            "plate_id": 2, "seconds": 800.0, "grams": 9.0, "changes": 0,
                            "objects": [{"name": "tall_b", "skipped": "false"}],
                            "filaments": [{"id": 2, "weight": 9.0, "model": {"weight": 9.0}, "support": {"weight": 0.0}, "prime_tower": {"weight": 0.0}, "flush": {"weight": 0.0}}],
                            "gcode": _layer1_gcode(z_height=35.0, x0=122.0, y0=108.0, w=12.0, h=40.0),
                        },
                    ],
                )
            else:
                in_path = Path(args[-1]) if name != "original" else src
                secs = 2600.0 if name == "original" else 2200.0
                fl = 4.0 if name == "original" else 3.0
                _add_slice_data(
                    in_path,
                    work / "sliced.3mf",
                    [
                        {
                            "plate_id": 1, "seconds": secs, "grams": 19.0 + fl * 2, "changes": 40,
                            "objects": [{"name": "tall_a", "skipped": "false"}, {"name": "tall_b", "skipped": "false"}],
                            "filaments": [
                                {"id": 1, "weight": 10.0 + fl, "model": {"weight": 10.0}, "support": {"weight": 0.0}, "prime_tower": {"weight": 1.0}, "flush": {"weight": fl - 1.0}},
                                {"id": 2, "weight": 9.0 + fl, "model": {"weight": 9.0}, "support": {"weight": 0.0}, "prime_tower": {"weight": 1.0}, "flush": {"weight": fl - 1.0}},
                            ],
                            "gcode": _layer1_gcode(z_height=45.0, x0=60.0, y0=108.0, w=130.0, h=40.0),
                        }
                    ],
                )
            return 0, "ok"

        out_dir = self.root / "run-auto"
        rep = optimize(
            src, out_dir, self.root / "fake.exe",
            orientations=["original"], objective="low-waste", search="full", budget=5,
            allow_tradeoffs=False, multi_plate="auto", runner=runner,
        )
        names = [c["orientation"] for c in rep["candidates"]]
        self.assertIn("multi-plate-split", names)
        self.assertIn("items-best-orient", names)
        mp_cand = next(c for c in rep["candidates"] if c["orientation"] == "multi-plate-split")
        self.assertEqual(mp_cand["group"], "plate")
        self.assertTrue(mp_cand["review_required"])
        self.assertEqual(mp_cand["metrics"]["plate_count"], 2)
        self.assertEqual(mp_cand["metrics"]["changes"], 0)
        # With allow_tradeoffs=False, multi-plate-split lands in review_alternative
        self.assertIsNotNone(rep["review_alternative"])
        self.assertEqual(rep["review_alternative"]["name"], "multi-plate-split")
        self.assertEqual(rep["review_alternative"]["plate_count"], 2)
        self.assertIn("2 build plates", rep["review_alternative"]["note"])

        # Export candidate produces valid cache-free 2-plate project 3MF
        exp = export_candidate(out_dir, "multi-plate-split")
        self.assertTrue(exp["ok"])
        self.assertEqual(exp["group"], "plate")
        self.assertTrue(exp["review"])
        ins = inspect_source(Path(exp["output_project_3mf"]))
        self.assertEqual(ins["mode"], "project_preflight")
        self.assertEqual(ins["plate_count"], 2)

        # Compact TOON/JSON/MD include plates=2
        comp = compact_report(rep)
        self.assertEqual(comp["multi_plate"], "auto")
        self.assertEqual(comp["review_alternative"]["plate_count"], 2)
        toon = render_output(rep, fmt="toon")
        self.assertIn("plates=2", toon)
        md = (out_dir / "report.md").read_text(encoding="utf-8")
        self.assertIn("## Multi-plate breakdown", md)

        # With allow_tradeoffs=True, multi-plate-split becomes winner
        out_trade = self.root / "run-trade"
        rep_t = optimize(
            src, out_trade, self.root / "fake.exe",
            orientations=["original"], objective="low-waste", search="full", budget=5,
            allow_tradeoffs=True, multi_plate="auto", runner=runner,
        )
        self.assertEqual(rep_t["winner"], "multi-plate-split")

        # With multi_plate="off", multi-plate-split is NOT generated
        out_off = self.root / "run-off"
        rep_off = optimize(
            src, out_off, self.root / "fake.exe",
            orientations=["original"], objective="low-waste", search="full", budget=5,
            allow_tradeoffs=False, multi_plate="off", runner=runner,
        )
        self.assertNotIn("multi-plate-split", [c["orientation"] for c in rep_off["candidates"]])
        self.assertEqual(rep_off["multi_plate"], "off")


class Wave4AdaptersCompatAndReceiptsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.src = _write_multi_item_3mf(
            self.root / "scene.3mf",
            [
                {"oid": 1, "name": "a", "size": (20.0, 20.0, 15.0), "pos": (80.0, 128.0, 7.5), "extruder": "1"},
                {"oid": 2, "name": "b", "size": (20.0, 20.0, 15.0), "pos": (170.0, 128.0, 7.5), "extruder": "2"},
            ],
        )

    def _ok_runner(self, args, work, timeout):
        _add_slice_data(
            self.src,
            work / "sliced.3mf",
            [
                {
                    "plate_id": 1, "seconds": 300.0, "grams": 12.0, "changes": 10,
                    "objects": [{"name": "a"}, {"name": "b"}],
                    "filaments": [
                        {"id": 1, "weight": 6.0, "model": {"weight": 5.0}, "support": {"weight": 0.0}, "prime_tower": {"weight": 0.5}, "flush": {"weight": 0.5}},
                        {"id": 2, "weight": 6.0, "model": {"weight": 5.0}, "support": {"weight": 0.0}, "prime_tower": {"weight": 0.5}, "flush": {"weight": 0.5}},
                    ],
                }
            ],
        )
        return 0, "ok"

    def test_cli_multi_plate_conflict_and_legacy_v02_to_v05_w2_compat(self):
        _, digests = engine._build_plan_internal(self.src, orientations=["original"], budget=1)
        src_sha = hashlib.sha256(self.src.read_bytes()).hexdigest()
        base = {
            "input": str(self.src.resolve()),
            "input_sha256": src_sha,
            "stage1_orientations": ["original"],
            "objective": "balanced",
            "search": "orientation",
            "budget": 1,
            "timeout": 180,
            "allow_warnings": False,
            "allow_tradeoffs": False,
            "max_slices": 1,
            "profiles": {},
        }
        legacy = {
            "v02": {**base, "params_sha256": digests["v02"]},
            "v03": {**base, "warning_policy": "no-new", "params_sha256": digests["v03"]},
            "v04_w1": {**base, "warning_policy": "no-new", "lock_z": False, "no_supports": False, "max_time": None, "max_waste": None, "params_sha256": digests["v04_w1"]},
            "v04": {**base, "warning_policy": "no-new", "lock_z": False, "no_supports": False, "max_time": None, "max_waste": None, "allow_adhesion_risk": False, "params_sha256": digests["v04"]},
            "v05_w1": {**base, "warning_policy": "no-new", "lock_z": False, "no_supports": False, "max_time": None, "max_waste": None, "allow_adhesion_risk": False, "printer_profile": None, "repair": "auto", "params_sha256": digests["v05_w1"]},
            "v05_w2": {**base, "warning_policy": "no-new", "lock_z": False, "no_supports": False, "max_time": None, "max_waste": None, "allow_adhesion_risk": False, "printer_profile": None, "repair": "auto", "allow_non_orthogonal": True, "custom_rotations": {}, "params_sha256": digests["v05_w2"]},
            "v05": {**base, "warning_policy": "no-new", "lock_z": False, "no_supports": False, "max_time": None, "max_waste": None, "allow_adhesion_risk": False, "printer_profile": None, "repair": "auto", "allow_non_orthogonal": True, "custom_rotations": {}, "multi_plate": "auto", "params_sha256": digests["v05"]},
        }
        fake_orca = self.root / "orca-slicer.exe"
        fake_orca.write_bytes(b"MZ")

        with mock.patch("slicerx.cli.locate_engine", return_value=fake_orca), \
             mock.patch("slicerx.cli.optimize", side_effect=lambda *a, **kw: engine.optimize(*a, runner=self._ok_runner, **kw)):
            for ver, payload in legacy.items():
                pf = self.root / f"plan-{ver}.json"
                pf.write_text(json.dumps(payload), encoding="utf-8")
                rc, out = _run_cli([
                    "--format", "json", "execute", "--plan", str(pf),
                    "--out", str(self.root / f"run-{ver}"), "--confirm", "--request-id", f"w4-compat-{ver}",
                ])
                self.assertEqual(rc, 0, f"{ver} failed: {out}")

            # Receipt conflict when switching --multi-plate auto -> off (CLI exit 2)
            p_auto = self.root / "p-auto.json"
            p_off = self.root / "p-off.json"
            rc1, _ = _run_cli(["--format", "json", "plan", str(self.src), "--orientations", "original", "--multi-plate", "auto", "--save-plan", str(p_auto)])
            rc2, _ = _run_cli(["--format", "json", "plan", str(self.src), "--orientations", "original", "--multi-plate", "off", "--save-plan", str(p_off)])
            self.assertEqual((rc1, rc2), (0, 0))
            rc_ok, _ = _run_cli([
                "--format", "json", "execute", "--plan", str(p_auto),
                "--out", str(self.root / "run-auto-r"), "--confirm", "--request-id", "w4-mp-conflict-01",
            ])
            self.assertEqual(rc_ok, 0)
            rc_conf, _ = _run_cli([
                "--format", "json", "execute", "--plan", str(p_off),
                "--out", str(self.root / "run-off-r"), "--confirm", "--request-id", "w4-mp-conflict-01",
            ])
            self.assertEqual(rc_conf, 2)

    def test_mcp_and_rest_passthrough_multi_plate_and_409_conflict(self):
        ws = self.root / "ws"
        ws.mkdir()
        _write_multi_item_3mf(
            ws / "scene.3mf",
            [
                {"oid": 1, "name": "a", "size": (20.0, 20.0, 15.0), "pos": (80.0, 128.0, 7.5), "extruder": "1"},
                {"oid": 2, "name": "b", "size": (20.0, 20.0, 15.0), "pos": (170.0, 128.0, 7.5), "extruder": "2"},
            ],
        )
        fake_orca = self.root / "orca-slicer.exe"
        fake_orca.write_bytes(b"MZ")
        token = "slicerx-wave4-test-token-1234567890"

        with mock.patch("slicerx.jobs.optimize", side_effect=lambda *a, **kw: engine.optimize(*a, runner=self._ok_runner, **kw)):
            with Jobs(ws, fake_orca) as jobs:
                server = build_server(jobs)
                plan_tool = server._tool_manager._tools["slicerx_plan"].fn
                submit_tool = server._tool_manager._tools["slicerx_submit"].fn
                p_mcp = plan_tool("scene.3mf", orientations=["original"], multi_plate="off")
                self.assertEqual(p_mcp["multi_plate"], "off")
                sub_mcp = submit_tool("scene.3mf", orientations=["original"], multi_plate="off", request_id="mcp-mp-01")
                done_mcp = jobs.wait(sub_mcp["job_id"], timeout=10)
                self.assertEqual(done_mcp["status"], "complete")
                self.assertEqual(done_mcp["report"]["multi_plate"], "off")

                httpd = make_server(jobs, token, port=0)
                port = httpd.server_address[1]
                t = threading.Thread(target=httpd.serve_forever, daemon=True)
                t.start()
                self.addCleanup(httpd.server_close)
                self.addCleanup(httpd.shutdown)

                def post(path: str, payload: dict):
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}{path}",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))

                st_plan, d_plan = post("/plan", {"input": "scene.3mf", "orientations": ["original"], "multi_plate": "off"})
                self.assertEqual(st_plan, 200)
                self.assertEqual(d_plan["multi_plate"], "off")

                st_sub, d_sub = post("/jobs", {"input": "scene.3mf", "orientations": ["original"], "multi_plate": "auto", "request_id": "rest-mp-01"})
                self.assertEqual(st_sub, 202)
                jobs.wait(d_sub["job_id"], timeout=10)

                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    post("/jobs", {"input": "scene.3mf", "orientations": ["original"], "multi_plate": "off", "request_id": "rest-mp-01"})
                try:
                    self.assertEqual(ctx.exception.code, 409)
                finally:
                    ctx.exception.close()


if __name__ == "__main__":
    unittest.main()
