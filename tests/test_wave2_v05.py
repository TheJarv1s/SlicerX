"""Offline tests for SlicerX v0.5.0 Wave 2:
- Non-orthogonal support face detection (face-1, face-2) and arbitrary SO(3) rotations
- Exact vertex-based grounding in rotate_project for non-orthogonal SO(3) rotations
- Strict SO(2) + det>=0 + principal_moments verification for custom rotations (Stage 1 & Stage 2)
- Support-cradled first-layer adhesion physics & Stage 2 auto-brim slot preservation
- Backward compatibility with v0.2-v0.5-w1 plans and CLI / MCP / REST / TOON adapters
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import math
import struct
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from slicerx import cli, engine
from slicerx.adhesion import (
    assess_adhesion_risk,
    evaluate_adhesion_block,
    inspect_first_layer,
    needs_adhesion_brim,
)
from slicerx.contracts import get_operation_schema
from slicerx.formatters import compact_report, render_output
from slicerx.geometry import (
    CORE,
    GeometryError,
    _apply,
    _compose,
    _det3,
    _mat3_mul,
    _transform,
    _validate_so3_matrix,
    inspect_geometry,
    rank_orientations,
    rotate_project,
    same_dimensions,
    same_item_dimensions,
)
from slicerx.jobs import Jobs
from slicerx.mcp_server import build_server
from slicerx.rest import make_server
from slicerx.tuning import adhesion_brim_variant


def _run_cli(argv):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli.main(argv)
    return code, buf.getvalue()


def _rot_x(deg: float) -> tuple[float, ...]:
    r = math.radians(deg)
    c, s = math.cos(r), math.sin(r)
    return (1.0, 0.0, 0.0, 0.0, c, s, 0.0, -s, c, 0.0, 0.0, 0.0)


def _rot_y(deg: float) -> tuple[float, ...]:
    r = math.radians(deg)
    c, s = math.cos(r), math.sin(r)
    return (c, 0.0, -s, 0.0, 1.0, 0.0, s, 0.0, c, 0.0, 0.0, 0.0)


def _rot_z(deg: float) -> tuple[float, ...]:
    r = math.radians(deg)
    c, s = math.cos(r), math.sin(r)
    return (c, s, 0.0, -s, c, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0)


def _fmt_t(t: tuple[float, ...]) -> str:
    return " ".join(format(v, ".15g") for v in t)


def _box_mesh(dx: float, dy: float, dz: float):
    hx, hy, hz = dx * 0.5, dy * 0.5, dz * 0.5
    verts = [
        (-hx, -hy, -hz), (hx, -hy, -hz), (hx, hy, -hz), (-hx, hy, -hz),
        (-hx, -hy, hz), (hx, -hy, hz), (hx, hy, hz), (-hx, hy, hz),
    ]
    tris = [
        (0, 2, 1), (0, 3, 2),  # bottom (-Z)
        (4, 5, 6), (4, 6, 7),  # top (+Z)
        (0, 1, 5), (0, 5, 4),  # front (-Y)
        (2, 3, 7), (2, 7, 6),  # back (+Y)
        (0, 4, 7), (0, 7, 3),  # left (-X)
        (1, 2, 6), (1, 6, 5),  # right (+X)
    ]
    return verts, tris


def _tilted_prism_mesh(dx=60.0, dy=40.0, dz=12.0, rx_deg=37.0, ry_deg=22.0):
    """Build a flat-bottomed asymmetric wedge/prism rotated by rx_deg around X and ry_deg around Y."""
    # Asymmetric trapezoidal prism with a large 60x40 bottom face and smaller top
    hx, hy = dx * 0.5, dy * 0.5
    verts_local = [
        (-hx, -hy, 0.0), (hx, -hy, 0.0), (hx, hy, 0.0), (-hx, hy, 0.0),
        (-hx * 0.4, -hy * 0.35, dz), (hx * 0.5, -hy * 0.35, dz),
        (hx * 0.5, hy * 0.45, dz * 0.9), (-hx * 0.4, hy * 0.45, dz * 0.9),
    ]
    tris = [
        (0, 2, 1), (0, 3, 2),  # large flat bottom base (-Z in local frame)
        (4, 5, 6), (4, 6, 7),  # smaller top
        (0, 1, 5), (0, 5, 4),
        (2, 3, 7), (2, 7, 6),
        (0, 4, 7), (0, 7, 3),
        (1, 2, 6), (1, 6, 5),
    ]
    t = _compose(_rot_x(rx_deg), _rot_y(ry_deg))
    verts = [_apply(t, v) for v in verts_local]
    zmin = min(v[2] for v in verts)
    verts = [(x, y, z - zmin) for x, y, z in verts]
    return verts, tris, t


def _write_binary_stl(path: Path, verts, tris) -> Path:
    buf = bytearray(84 + 50 * len(tris))
    buf[:20] = b"wave2 tilted prism  "
    struct.pack_into("<I", buf, 80, len(tris))
    off = 84
    for i0, i1, i2 in tris:
        p0, p1, p2 = verts[i0], verts[i1], verts[i2]
        ux, uy, uz = p1[0] - p0[0], p1[1] - p0[1], p1[2] - p0[2]
        vx, vy, vz = p2[0] - p0[0], p2[1] - p0[1], p2[2] - p0[2]
        nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
        m = math.sqrt(nx * nx + ny * ny + nz * nz) or 1.0
        struct.pack_into("<12fH", buf, off, nx / m, ny / m, nz / m, *p0, *p1, *p2, 0)
        off += 50
    path.write_bytes(buf)
    return path


def _write_ascii_stl(path: Path, verts, tris) -> Path:
    lines = ["solid tilted"]
    for i0, i1, i2 in tris:
        lines.append("  facet normal 0 0 1")
        lines.append("    outer loop")
        for idx in (i0, i1, i2):
            x, y, z = verts[idx]
            lines.append(f"      vertex {x:.6f} {y:.6f} {z:.6f}")
        lines.append("    endloop")
        lines.append("  endfacet")
    lines.append("endsolid tilted")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _write_mesh_3mf(
    path: Path,
    verts,
    tris,
    *,
    item_transform: tuple[float, ...] = (1, 0, 0, 0, 1, 0, 0, 0, 1, 128, 128, 0),
    sliced: bool = False,
    gcode: str | None = None,
    seconds: float = 1000.0,
    grams: float = 30.0,
    support_grams: float = 0.0,
    flush_grams: float = 0.0,
    tower_grams: float = 0.0,
    changes: int = 0,
    cfg_extra: dict | None = None,
) -> Path:
    v_xml = "\n".join(f'    <vertex x="{x:.6f}" y="{y:.6f}" z="{z:.6f}"/>' for x, y, z in verts)
    t_xml = "\n".join(f'    <triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in tris)
    model_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" unit="millimeter">\n'
        ' <resources>\n'
        '  <object id="1" type="model"><mesh>\n'
        f'   <vertices>\n{v_xml}\n   </vertices>\n'
        f'   <triangles>\n{t_xml}\n   </triangles>\n'
        '  </mesh></object>\n'
        ' </resources>\n'
        f' <build><item objectid="1" transform="{_fmt_t(item_transform)}" printable="1"/></build>\n'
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
        "filament_diameter": ["1.75"],
        "initial_layer_print_height": "0.2",
        "initial_layer_line_width": "0.5",
        "layer_height": "0.2",
        "enable_support": "0",
        "support_type": "normal(auto)",
        "brim_type": "no_brim",
        "brim_width": "5",
        "flush_into_infill": "0",
        "flush_into_support": "0",
        "flush_multiplier": "1.0",
        "gcode_flavor": "marlin",
        "use_relative_e_distances": "1",
        "before_layer_change_gcode": "G92 E0",
    }
    if cfg_extra:
        cfg.update(cfg_extra)
    with ZipFile(path, "w") as z:
        z.writestr("3D/3dmodel.model", model_xml)
        z.writestr("Metadata/project_settings.config", json.dumps(cfg))
        if sliced:
            model_g = max(0.0, grams - support_grams - flush_grams - tower_grams)
            stats = {
                "generator": "OrcaSlicer 2.5.5",
                "units": {"time": "s", "weight": "g"},
                "summary": {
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
                },
            }
            z.writestr(
                "Metadata/slice_info.config",
                '<config><plate><metadata key="outside" value="false"/>'
                '<object identify_id="1" name="part" skipped="false"/></plate></config>',
            )
            z.writestr("Metadata/plate_1.statistics.json", json.dumps(stats))
            z.writestr("Metadata/plate_1.gcode", gcode or "; mock gcode\nG1 X1 Y1 E0.1\n")
    return path


def _layer1_gcode(
    *,
    model_box: tuple[float, float, float, float] | None = (100.0, 100.0, 102.0, 101.0),
    model_e_total: float = 0.25,
    support_box: tuple[float, float, float, float] | None = None,
    support_e_total: float = 0.0,
    brim_box: tuple[float, float, float, float] | None = None,
    brim_e_total: float = 0.0,
    z_max: float = 75.0,
) -> str:
    """Build deterministic M83 Bambu-style layer-1 G-code with controlled areas and 2D spans."""
    lines = [
        "; filament_diameter: 1.75",
        f"; max_z_height: {z_max:.2f}",
        "M83",
        "; CHANGE_LAYER",
        "; Z_HEIGHT: 0.2",
        "; LAYER_HEIGHT: 0.2",
        "G92 E0",
    ]

    def _emit_rect(feature: str, box, e_total: float):
        x0, y0, x1, y1 = box
        e_seg = e_total / 4.0
        lines.extend([
            f"; FEATURE: {feature}",
            f"G1 X{x0:.2f} Y{y0:.2f} F3000",
            f"G1 X{x1:.2f} Y{y0:.2f} E{e_seg:.5f} F1200",
            f"G1 X{x1:.2f} Y{y1:.2f} E{e_seg:.5f} F1200",
            f"G1 X{x0:.2f} Y{y1:.2f} E{e_seg:.5f} F1200",
            f"G1 X{x0:.2f} Y{y0:.2f} E{e_seg:.5f} F1200",
        ])

    if support_box is not None and support_e_total > 0:
        _emit_rect("Support", support_box, support_e_total)
    if brim_box is not None and brim_e_total > 0:
        _emit_rect("Brim", brim_box, brim_e_total)
    if model_box is not None and model_e_total > 0:
        _emit_rect("Outer wall", model_box, model_e_total)

    lines.extend([
        "; CHANGE_LAYER",
        "; Z_HEIGHT: 0.4",
        "; LAYER_HEIGHT: 0.2",
        "; FEATURE: Bottom surface",
        "G1 X0 Y0 F3000",
        "G1 X200 Y200 E500.0 F1200",
    ])
    return "\n".join(lines) + "\n"


def _e_for_area(area_mm2: float, *, diam: float = 1.75, lh: float = 0.2) -> float:
    fil_area = math.pi * (diam / 2.0) ** 2
    return (area_mm2 * lh) / fil_area


# ---------------------------------------------------------------------------
# 1. Non-orthogonal support faces (face-1, face-2) & SO(3) verification
# ---------------------------------------------------------------------------

class Wave2NonOrthogonalFaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def test_detects_face1_on_tilted_binary_ascii_stl_and_3mf(self):
        verts, tris, _ = _tilted_prism_mesh(60.0, 40.0, 12.0, rx_deg=37.0, ry_deg=22.0)
        bin_stl = _write_binary_stl(self.root / "tilted_bin.stl", verts, tris)
        asc_stl = _write_ascii_stl(self.root / "tilted_asc.stl", verts, tris)
        m3mf = _write_mesh_3mf(self.root / "tilted.3mf", verts, tris)

        for label, path in (("binary_stl", bin_stl), ("ascii_stl", asc_stl), ("3mf", m3mf)):
            with self.subTest(format=label):
                ranking = rank_orientations(path, objective="balanced")
                cr = ranking["custom_rotations"]
                self.assertIn("face-1", cr)
                rot = _validate_so3_matrix(cr["face-1"])
                self.assertAlmostEqual(_det3(rot), 1.0, places=6)
                # Orthonormality R^T R == I
                r_t = (rot[0], rot[3], rot[6], rot[1], rot[4], rot[7], rot[2], rot[5], rot[8])
                prod = _mat3_mul(r_t, rot)
                for got, exp in zip(prod, (1, 0, 0, 0, 1, 0, 0, 0, 1)):
                    self.assertAlmostEqual(got, exp, places=6)
                # face-1 must top the orientations and appear right after original in recommended_order
                self.assertEqual(ranking["orientations"][0]["orientation"], "face-1")
                self.assertEqual(ranking["recommended_order"][0], "original")
                self.assertEqual(ranking["recommended_order"][1], "face-1")
                top = ranking["orientations"][0]
                self.assertAlmostEqual(top["bottom_contact_area_mm2"], 2400.0, delta=5.0)
                self.assertAlmostEqual(top["z_height_mm"], 12.0, delta=0.2)

    def test_rotate_project_grounds_non_orthogonal_mesh_by_exact_vertices(self):
        verts, tris, _ = _tilted_prism_mesh(60.0, 40.0, 12.0, rx_deg=37.0, ry_deg=22.0)
        src = _write_mesh_3mf(
            self.root / "tilted.3mf",
            verts,
            tris,
            item_transform=(1, 0, 0, 0, 1, 0, 0, 0, 1, 128.0, 128.0, 15.0),
        )
        ranking = rank_orientations(src, objective="balanced")
        cr = ranking["custom_rotations"]
        self.assertIn("face-1", cr)

        base_g = inspect_geometry(src, require_on_bed=True)
        b0 = base_g["objects"][0]["bounds_mm"]
        # Confirm naive AABB-corner rotation would have miscalculated z_min significantly (> 5mm error!)
        rot12 = tuple(cr["face-1"]) + (0.0, 0.0, 0.0)
        corners = [_apply(rot12, (x, y, z)) for x in (b0[0], b0[3]) for y in (b0[1], b0[4]) for z in (b0[2], b0[5])]
        naive_rzmin = min(c[2] for c in corners)
        exact_rzmin = min(_apply(rot12, (v[0] + 128.0, v[1] + 128.0, v[2] + 15.0))[2] for v in verts)
        self.assertGreater(exact_rzmin - naive_rzmin, 5.0)

        dst = self.root / "rotated-face1.3mf"
        rotate_project(src, dst, "face-1", custom_rotations=cr)
        rot_g = inspect_geometry(dst, require_on_bed=True)
        obj = rot_g["objects"][0]
        rb = obj["bounds_mm"]
        # Exact vertex grounding to Z = 0.0 and XY centering preserved
        self.assertAlmostEqual(rb[2], 0.0, places=4)
        self.assertAlmostEqual(rb[5] - rb[2], 12.0, delta=0.05)
        self.assertAlmostEqual((rb[0] + rb[3]) * 0.5, (b0[0] + b0[3]) * 0.5, places=4)
        self.assertAlmostEqual((rb[1] + rb[4]) * 0.5, (b0[1] + b0[4]) * 0.5, places=4)

        # Strict verifier accepts exact rotation and in-plane Z rotation from --arrange 1
        self.assertTrue(same_dimensions(base_g, rot_g, "face-1", allow_inplane_rotation=False, custom_rotations=cr))
        self.assertTrue(same_dimensions(base_g, rot_g, "face-1", allow_inplane_rotation=True, custom_rotations=cr))

    def test_same_item_dimensions_accepts_face1_with_z_arrange_and_rejects_tampering(self):
        verts, tris, _ = _tilted_prism_mesh(60.0, 40.0, 12.0, rx_deg=37.0, ry_deg=22.0)
        src = _write_mesh_3mf(self.root / "tilted.3mf", verts, tris)
        cr = rank_orientations(src)["custom_rotations"]
        base_g = inspect_geometry(src, require_on_bed=True)

        rot_file = self.root / "face1.3mf"
        rotate_project(src, rot_file, "face-1", custom_rotations=cr)

        with ZipFile(rot_file) as z:
            root = ET.fromstring(z.read("3D/3dmodel.model"))
            t_face1 = _transform(root.find(CORE + "build").find(CORE + "item").get("transform"))

        def _make_cand(name: str, t_new: tuple[float, ...]):
            p = self.root / f"{name}.3mf"
            _write_mesh_3mf(p, verts, tris, item_transform=t_new)
            return inspect_geometry(p, require_on_bed=False)

        # 1. Additional in-plane Z rotation (+31 deg) from Orca --arrange 1 -> ACCEPTED
        t_z = _compose(t_face1, _rot_z(31.0))
        g_z = _make_cand("face1-z31", t_z[:9] + (128.0, 128.0, 100.0))
        self.assertTrue(same_item_dimensions(base_g, g_z, ["face-1"], allow_inplane_rotation=True, custom_rotations=cr))
        # Without allow_inplane_rotation, 31-deg Z spin is rejected
        self.assertFalse(same_item_dimensions(base_g, g_z, ["face-1"], allow_inplane_rotation=False, custom_rotations=cr))

        # 2. Uniform 1.05x scaling -> REJECTED
        t_sc = tuple(v * 1.05 for v in t_face1[:9]) + (128.0, 128.0, 100.0)
        self.assertFalse(same_dimensions(base_g, _make_cand("scaled", t_sc), "face-1", allow_inplane_rotation=True, custom_rotations=cr))

        # 3. Reflection (det = -1) -> REJECTED
        t_refl = (-t_face1[0], -t_face1[1], -t_face1[2]) + t_face1[3:9] + (128.0, 128.0, 100.0)
        self.assertFalse(same_dimensions(base_g, _make_cand("refl", t_refl), "face-1", allow_inplane_rotation=True, custom_rotations=cr))

        # 4. Wrong tilt (+15 deg off-axis X tilt) -> REJECTED
        t_wrong = _compose(t_face1, _rot_x(15.0))
        self.assertFalse(same_dimensions(base_g, _make_cand("wrong", t_wrong[:9] + (128.0, 128.0, 100.0)), "face-1", allow_inplane_rotation=True, custom_rotations=cr))

        # 5. Missing custom_rotations -> REJECTED
        self.assertFalse(same_dimensions(base_g, g_z, "face-1", allow_inplane_rotation=True, custom_rotations=None))

    def test_orthogonal_cube_and_internal_cavity_do_not_create_face1_and_lock_z_forbids_it(self):
        # Pure orthogonal cube
        c_verts, c_tris = _box_mesh(40.0, 30.0, 20.0)
        cube_3mf = _write_mesh_3mf(self.root / "cube.3mf", c_verts, c_tris, item_transform=(1, 0, 0, 0, 1, 0, 0, 0, 1, 50, 50, 10))
        r_cube = rank_orientations(cube_3mf)
        self.assertEqual(r_cube["custom_rotations"], {})
        self.assertNotIn("face-1", r_cube["recommended_order"])

        # Cube with an internal slanted baffle/cavity (normal tilted 40 deg, well inside cube bounds)
        iv = list(c_verts)
        base_i = len(iv)
        iv.extend([(-10, -10, -2), (10, -10, -2), (10, 10, 4), (-10, 10, 4)])
        it = list(c_tris) + [(base_i, base_i + 1, base_i + 2), (base_i, base_i + 2, base_i + 3)]
        cavity_3mf = _write_mesh_3mf(self.root / "cavity.3mf", iv, it, item_transform=(1, 0, 0, 0, 1, 0, 0, 0, 1, 50, 50, 10))
        r_cav = rank_orientations(cavity_3mf)
        self.assertEqual(r_cav["custom_rotations"], {})

        # Tilted prism with lock_z=True and allow_non_orthogonal=False
        t_verts, t_tris, _ = _tilted_prism_mesh(60.0, 40.0, 12.0, rx_deg=37.0, ry_deg=22.0)
        tilted = _write_mesh_3mf(self.root / "tilted.3mf", t_verts, t_tris)
        plan_lock = engine.build_plan(tilted, lock_z=True)
        self.assertEqual(plan_lock["stage1_orientations"], ["original"])
        self.assertEqual(plan_lock["custom_rotations"], {})

        plan_no_non_ortho = engine.build_plan(tilted, allow_non_orthogonal=False)
        self.assertEqual(plan_no_non_ortho["custom_rotations"], {})
        self.assertNotIn("face-1", plan_no_non_ortho["stage1_orientations"])

    def test_optimize_pipeline_stage1_face1_and_stage2_on_top_of_face1_for_3mf_and_stl(self):
        verts, tris, _ = _tilted_prism_mesh(60.0, 40.0, 12.0, rx_deg=37.0, ry_deg=22.0)
        src_3mf = _write_mesh_3mf(self.root / "tilted.3mf", verts, tris)
        wide_g = _layer1_gcode(model_box=(80, 80, 140, 120), model_e_total=_e_for_area(2400.0), z_max=12.0)
        narrow_g = _layer1_gcode(model_box=(100, 100, 106, 106), model_e_total=_e_for_area(40.0), z_max=48.0)

        def _fake_slicer(args, work, timeout):
            inp = Path(args[-1])
            with ZipFile(inp) as z:
                root = ET.fromstring(z.read("3D/3dmodel.model"))
                t_in = _transform(root.find(CORE + "build").find(CORE + "item").get("transform"))
                cfg = json.loads(z.read("Metadata/project_settings.config"))
            for a in args:
                if a.startswith("--enable-support="):
                    cfg["enable_support"] = a.split("=", 1)[1]
                elif a.startswith("--support-type="):
                    cfg["support_type"] = a.split("=", 1)[1]
            # Simulate --arrange 1 adding a slight in-plane Z rotation on face-1 / layout-rotate
            t_out = _compose(t_in, _rot_z(17.0 if work.name in ("face-1", "layout-rotate") else 0.0))
            # Ground cleanly
            pts = [_apply(t_out, v) for v in verts]
            zmin = min(p[2] for p in pts)
            t_out = t_out[:9] + (t_out[9], t_out[10], t_out[11] - zmin)
            if work.name == "original":
                _write_mesh_3mf(work / "sliced.3mf", verts, tris, item_transform=t_out, sliced=True, gcode=narrow_g, seconds=2400.0, grams=42.0, support_grams=12.0, cfg_extra=cfg)
            elif work.name == "face-1":
                _write_mesh_3mf(work / "sliced.3mf", verts, tris, item_transform=t_out, sliced=True, gcode=wide_g, seconds=1100.0, grams=28.0, support_grams=0.0, cfg_extra=cfg)
            elif work.name == "layout-rotate":
                _write_mesh_3mf(work / "sliced.3mf", verts, tris, item_transform=t_out, sliced=True, gcode=wide_g, seconds=1080.0, grams=28.0, support_grams=0.0, cfg_extra=cfg)
            else:
                _write_mesh_3mf(work / "sliced.3mf", verts, tris, item_transform=t_out, sliced=True, gcode=wide_g, seconds=1500.0, grams=34.0, support_grams=4.0, cfg_extra=cfg)
            return 0, "ok"

        rep = engine.optimize(
            src_3mf,
            self.root / "out-3mf",
            Path("fake-orca"),
            search="full",
            budget=4,
            runner=_fake_slicer,
        )
        self.assertIn("face-1", rep["custom_rotations"])
        by_name = {c["orientation"]: c for c in rep["candidates"]}
        self.assertIn("face-1", by_name)
        self.assertIsNone(by_name["face-1"]["error"])
        self.assertTrue(by_name["face-1"]["geometry_verified"])
        # Stage 2 anchored on face-1!
        self.assertIn("layout-rotate", by_name)
        self.assertEqual(by_name["layout-rotate"]["anchor"], "face-1")
        self.assertIsNone(by_name["layout-rotate"]["error"])
        self.assertEqual(rep["winner"], "layout-rotate")

        # Also test STL input path with face-1!
        stl_path = _write_binary_stl(self.root / "tilted.stl", verts, tris)
        prof = self.root / "prof.json"
        prof.write_text("{}", encoding="utf-8")

        def _fake_stl_slicer(args, work, timeout):
            inp = Path(args[-1])
            if inp.suffix.lower() == ".stl":
                # original STL import -> identity transform
                t_out = (1, 0, 0, 0, 1, 0, 0, 0, 1, 128.0, 128.0, 0.0)
                _write_mesh_3mf(work / "sliced.3mf", verts, tris, item_transform=t_out, sliced=True, gcode=narrow_g, seconds=2400.0, grams=42.0, support_grams=12.0)
                return 0, "ok"
            return _fake_slicer(args, work, timeout)

        rep_stl = engine.optimize(
            stl_path,
            self.root / "out-stl",
            Path("fake-orca"),
            machine=prof,
            process=prof,
            filament=prof,
            search="orientation",
            budget=2,
            runner=_fake_stl_slicer,
        )
        self.assertIn("face-1", rep_stl["custom_rotations"])
        self.assertEqual(rep_stl["winner"], "face-1")
        stl_face1 = next(c for c in rep_stl["candidates"] if c["orientation"] == "face-1")
        self.assertIsNone(stl_face1["error"])
        self.assertTrue(stl_face1["geometry_verified"])


# ---------------------------------------------------------------------------
# 2. Support-cradled first-layer adhesion physics & auto-brim gating
# ---------------------------------------------------------------------------

class Wave2SupportCradledAdhesionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def test_inspect_first_layer_and_assess_support_cradled(self):
        # Mimics Knitted+Duck x90: tiny model contact (3 mm2), wide dense support base (1550 mm2, 46x61 mm, z=75 mm)
        verts, tris = _box_mesh(40.0, 40.0, 75.0)
        p = self.root / "cradled.3mf"
        gcode = _layer1_gcode(
            model_box=(100.0, 100.0, 101.8, 101.0),
            model_e_total=_e_for_area(3.0),
            support_box=(80.0, 75.0, 126.4, 136.4),
            support_e_total=_e_for_area(1550.0),
            z_max=75.0,
        )
        _write_mesh_3mf(p, verts, tris, sliced=True, gcode=gcode)
        fl = inspect_first_layer(p, z_height_mm=75.0)
        self.assertIsNotNone(fl)
        self.assertAlmostEqual(fl["model_contact_area_mm2"], 3.0, delta=0.1)
        self.assertAlmostEqual(fl["support_contact_area_mm2"], 1550.0, delta=1.0)
        self.assertAlmostEqual(fl["support_span_x_mm"], 46.4, places=1)
        self.assertAlmostEqual(fl["support_span_y_mm"], 61.4, places=1)
        self.assertAlmostEqual(fl["support_min_span_mm"], 46.4, places=1)
        self.assertAlmostEqual(fl["combined_min_span_mm"], 46.4, places=1)
        self.assertAlmostEqual(fl["combined_tipping_ratio"], 75.0 / 46.4, places=1)
        self.assertTrue(fl["support_cradled"])

        base_fl = {
            "model_contact_area_mm2": 1543.0,
            "brim_area_mm2": 0.0,
            "has_brim": False,
            "support_contact_area_mm2": 440.0,
            "effective_min_span_mm": 42.3,
            "combined_min_span_mm": 62.6,
            "z_height_mm": 70.2,
            "tipping_ratio": 1.66,
            "combined_tipping_ratio": 1.12,
            "support_cradled": False,
        }
        assess = assess_adhesion_risk(fl, base_fl)
        self.assertEqual(assess["adhesion_risk"], "medium")
        self.assertTrue(assess["support_cradled"])
        self.assertTrue(all(r.startswith("support_cradled:") for r in assess["adhesion_reasons"]))

        blocked, _ = evaluate_adhesion_block("x90", fl, base_fl, allow_adhesion_risk=False)
        self.assertFalse(blocked)
        # Tiny direct model contact (< 15 mm2) + exclusively support_cradled -> do NOT waste slot on adhesion-brim
        self.assertFalse(needs_adhesion_brim(fl, base_fl))

    def test_tall_pin_and_weak_narrow_supports_remain_high_and_blocked(self):
        base_fl = {
            "model_contact_area_mm2": 1000.0,
            "brim_area_mm2": 0.0,
            "has_brim": False,
            "support_contact_area_mm2": 0.0,
            "effective_min_span_mm": 40.0,
            "combined_min_span_mm": 40.0,
            "z_height_mm": 40.0,
            "tipping_ratio": 1.0,
            "combined_tipping_ratio": 1.0,
            "support_cradled": False,
        }
        # 1. tall-pin (no supports, narrow 7.2mm span, z=80mm -> tipping=11.11)
        tall_pin = {
            "model_contact_area_mm2": 58.6,
            "brim_area_mm2": 0.0,
            "has_brim": False,
            "support_contact_area_mm2": 0.0,
            "effective_min_span_mm": 7.2,
            "combined_min_span_mm": 7.2,
            "z_height_mm": 80.0,
            "tipping_ratio": 11.11,
            "combined_tipping_ratio": 11.11,
            "support_cradled": False,
        }
        res_pin = assess_adhesion_risk(tall_pin, None)
        self.assertEqual(res_pin["adhesion_risk"], "high")
        self.assertFalse(res_pin["support_cradled"])
        self.assertTrue(needs_adhesion_brim(tall_pin, None))

        # 2. Tiny model contact + weak support area (< 250 mm2) -> STILL HIGH & BLOCKED
        weak_sup = {
            "model_contact_area_mm2": 3.0,
            "brim_area_mm2": 0.0,
            "has_brim": False,
            "support_contact_area_mm2": 120.0,
            "effective_min_span_mm": 2.0,
            "combined_min_span_mm": 25.0,
            "z_height_mm": 75.0,
            "tipping_ratio": 37.5,
            "combined_tipping_ratio": 3.0,
        }
        res_weak = assess_adhesion_risk(weak_sup, base_fl)
        self.assertEqual(res_weak["adhesion_risk"], "high")
        self.assertFalse(res_weak["support_cradled"])
        blk_weak, _ = evaluate_adhesion_block("x90", weak_sup, base_fl)
        self.assertTrue(blk_weak)

        # 3. Tiny model contact + narrow high-tipping supports (combined_tipping > 6.0) -> STILL HIGH & BLOCKED
        narrow_sup = {
            "model_contact_area_mm2": 3.0,
            "brim_area_mm2": 0.0,
            "has_brim": False,
            "support_contact_area_mm2": 400.0,
            "effective_min_span_mm": 2.0,
            "combined_min_span_mm": 12.0,
            "z_height_mm": 80.0,
            "tipping_ratio": 40.0,
            "combined_tipping_ratio": 6.67,
        }
        res_narrow = assess_adhesion_risk(narrow_sup, base_fl)
        self.assertEqual(res_narrow["adhesion_risk"], "high")
        self.assertFalse(res_narrow["support_cradled"])
        blk_narrow, _ = evaluate_adhesion_block("x90", narrow_sup, base_fl)
        self.assertTrue(blk_narrow)

        # 4. Support-cradled with larger direct model contact (>= 15 mm2) -> medium, not blocked, brim still allowed
        cradled_with_base = {
            "model_contact_area_mm2": 25.0,
            "brim_area_mm2": 0.0,
            "has_brim": False,
            "support_contact_area_mm2": 500.0,
            "effective_min_span_mm": 6.0,
            "combined_min_span_mm": 30.0,
            "z_height_mm": 60.0,
            "tipping_ratio": 10.0,
            "combined_tipping_ratio": 2.0,
            "support_cradled": True,
        }
        res_cb = assess_adhesion_risk(cradled_with_base, base_fl)
        self.assertEqual(res_cb["adhesion_risk"], "medium")
        self.assertTrue(res_cb["support_cradled"])
        self.assertTrue(needs_adhesion_brim(cradled_with_base, base_fl))

    def test_stage2_skips_useless_brim_for_support_cradled_and_uses_slot_for_ams(self):
        verts, tris = _box_mesh(40.0, 40.0, 40.0)
        on_bed = (1, 0, 0, 0, 1, 0, 0, 0, 1, 128, 128, 20)
        src = _write_mesh_3mf(self.root / "duck-like.3mf", verts, tris, item_transform=on_bed)
        orig_g = _layer1_gcode(
            model_box=(80, 80, 122, 127), model_e_total=_e_for_area(1540.0),
            support_box=(75, 75, 137, 140), support_e_total=_e_for_area(440.0), z_max=70.0,
        )
        x90_g = _layer1_gcode(
            model_box=(100, 100, 101.8, 101.0), model_e_total=_e_for_area(2.95),
            support_box=(80, 75, 126.4, 136.4), support_e_total=_e_for_area(1559.0), z_max=75.0,
        )

        def runner(args, work, timeout):
            cfg_extra = {}
            for a in args:
                if a.startswith("--flush-into-support="):
                    cfg_extra["flush_into_support"] = a.split("=", 1)[1]
                elif a.startswith("--flush-into-infill="):
                    cfg_extra["flush_into_infill"] = a.split("=", 1)[1]
                elif a.startswith("--flush-multiplier="):
                    cfg_extra["flush_multiplier"] = a.split("=", 1)[1]
            if work.name == "original":
                _write_mesh_3mf(work / "sliced.3mf", verts, tris, item_transform=on_bed, sliced=True, gcode=orig_g, seconds=20000.0, grams=200.0, support_grams=10.0, flush_grams=100.0, tower_grams=20.0, changes=200)
            elif work.name == "x90":
                _write_mesh_3mf(work / "sliced.3mf", verts, tris, item_transform=on_bed, sliced=True, gcode=x90_g, seconds=16000.0, grams=150.0, support_grams=15.0, flush_grams=60.0, tower_grams=15.0, changes=120)
            else:
                _write_mesh_3mf(work / "sliced.3mf", verts, tris, item_transform=on_bed, sliced=True, gcode=x90_g, seconds=15800.0, grams=140.0, support_grams=15.0, flush_grams=45.0, tower_grams=15.0, changes=120, cfg_extra=cfg_extra)
            return 0, "ok"

        rep = engine.optimize(
            src,
            self.root / "out-duck",
            Path("fake-orca"),
            orientations=["original", "x90"],
            objective="low-waste",
            search="full",
            budget=4,
            runner=runner,
        )
        names = [c["orientation"] for c in rep["candidates"]]
        self.assertNotIn("adhesion-brim", names)
        self.assertIn("ams-flush-support", names)
        by_name = {c["orientation"]: c for c in rep["candidates"]}
        self.assertEqual(by_name["x90"]["adhesion_risk"], "medium")
        self.assertFalse(by_name["x90"]["adhesion_blocked"])
        # x90 (or layout-rotate anchored on x90) wins cleanly without false high-risk block!
        self.assertIn(rep["winner"], ("x90", "layout-rotate"))
        self.assertIn("adhesion: medium (support_cradled)", render_output(rep, fmt="toon"))
        md = (self.root / "out-duck" / "report.md").read_text(encoding="utf-8")
        self.assertIn("support_cradled", md)


# ---------------------------------------------------------------------------
# 3. Legacy Plan Compatibility (v0.2-v0.5-w1) & CLI/MCP/REST/TOON Adapters
# ---------------------------------------------------------------------------

class Wave2CompatAndAdaptersTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.verts, self.tris, _ = _tilted_prism_mesh(60.0, 40.0, 12.0, rx_deg=37.0, ry_deg=22.0)
        self.tilted = _write_mesh_3mf(self.root / "tilted.3mf", self.verts, self.tris)
        self.cube_v, self.cube_t = _box_mesh(20.0, 20.0, 20.0)
        self.cube = _write_mesh_3mf(
            self.root / "cube.3mf", self.cube_v, self.cube_t,
            item_transform=(1, 0, 0, 0, 1, 0, 0, 0, 1, 50, 50, 10),
        )

    def _cube_runner(self, args, work, timeout):
        _write_mesh_3mf(
            work / "sliced.3mf", self.cube_v, self.cube_t,
            item_transform=(1, 0, 0, 0, 1, 0, 0, 0, 1, 50, 50, 10), sliced=True,
        )
        return 0, "ok"

    def test_legacy_v02_to_v05_w1_plans_execute_and_receipt_conflict_on_non_orthogonal(self):
        _, digests = engine._build_plan_internal(self.cube, orientations=["original"], budget=1)
        src_sha = hashlib.sha256(self.cube.read_bytes()).hexdigest()
        base_common = {
            "input": str(self.cube.resolve()),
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
        legacy_plans = {
            "v02": {**base_common, "params_sha256": digests["v02"]},
            "v03": {**base_common, "warning_policy": "no-new", "params_sha256": digests["v03"]},
            "v04_w1": {
                **base_common, "warning_policy": "no-new",
                "lock_z": False, "no_supports": False, "max_time": None, "max_waste": None,
                "params_sha256": digests["v04_w1"],
            },
            "v04": {
                **base_common, "warning_policy": "no-new",
                "lock_z": False, "no_supports": False, "max_time": None, "max_waste": None,
                "allow_adhesion_risk": False,
                "params_sha256": digests["v04"],
            },
            "v05_w1": {
                **base_common, "warning_policy": "no-new",
                "lock_z": False, "no_supports": False, "max_time": None, "max_waste": None,
                "allow_adhesion_risk": False, "printer_profile": None, "repair": "auto",
                "params_sha256": digests["v05_w1"],
            },
        }
        fake_orca = self.root / "orca-slicer.exe"
        fake_orca.write_bytes(b"MZ")

        with mock.patch("slicerx.cli.locate_engine", return_value=fake_orca), \
             mock.patch("slicerx.cli.optimize", side_effect=lambda *a, **kw: engine.optimize(*a, runner=self._cube_runner, **kw)):
            for ver, payload in legacy_plans.items():
                pf = self.root / f"plan-{ver}.json"
                pf.write_text(json.dumps(payload), encoding="utf-8")
                rc, out = _run_cli([
                    "--format", "json", "execute", "--plan", str(pf),
                    "--out", str(self.root / f"run-{ver}"), "--confirm", "--request-id", f"compat-{ver}-01",
                ])
                self.assertEqual(rc, 0, f"{ver} failed: {out}")

            # Receipt conflict when allow_non_orthogonal changes on same request_id
            p_on = self.root / "p-on.json"
            p_off = self.root / "p-off.json"
            rc1, _ = _run_cli(["--format", "json", "plan", str(self.cube), "--orientations", "original", "--save-plan", str(p_on)])
            rc2, _ = _run_cli(["--format", "json", "plan", str(self.cube), "--orientations", "original", "--no-non-orthogonal", "--save-plan", str(p_off)])
            self.assertEqual((rc1, rc2), (0, 0))
            rc_ok, _ = _run_cli([
                "--format", "json", "execute", "--plan", str(p_on),
                "--out", str(self.root / "run-on"), "--confirm", "--request-id", "w2-nonortho-01",
            ])
            self.assertEqual(rc_ok, 0)
            rc_conflict, _ = _run_cli([
                "--format", "json", "execute", "--plan", str(p_off),
                "--out", str(self.root / "run-off"), "--confirm", "--request-id", "w2-nonortho-01",
            ])
            self.assertEqual(rc_conflict, 2)

    def test_cli_plan_and_execute_with_face1_saved_plan_and_mcp_rest_toon(self):
        plan_file = self.root / "tilted-plan.json"
        rc, out = _run_cli([
            "--format", "json", "plan", str(self.tilted), "--budget", "2", "--save-plan", str(plan_file),
        ])
        self.assertEqual(rc, 0, out)
        plan_data = json.loads(plan_file.read_text(encoding="utf-8"))
        self.assertTrue(plan_data["allow_non_orthogonal"])
        self.assertIn("face-1", plan_data["stage1_orientations"])
        self.assertIn("face-1", plan_data["custom_rotations"])

        # TOON plan rendering
        toon_plan = render_output(plan_data, fmt="toon")
        self.assertIn("custom_rotations: face-1", toon_plan)
        self.assertIn("face-1,", toon_plan)

        # Contract schema check
        schema = get_operation_schema("plan")
        props = schema["input_schema"]["properties"]
        self.assertIn("allow_non_orthogonal", props)
        self.assertIn("face-1", props["orientations"]["items"]["enum"])

        # MCP & REST forwarding
        ws = self.root / "ws"
        ws.mkdir()
        _write_mesh_3mf(ws / "tilted.3mf", self.verts, self.tris)
        fake_orca = self.root / "orca-slicer.exe"
        fake_orca.write_bytes(b"MZ")

        with Jobs(ws, fake_orca) as jobs:
            mcp = build_server(jobs)
            p_on = json.loads(asyncio.run(mcp.call_tool("slicerx_plan", {"input": "tilted.3mf", "budget": 2}))[0].text)
            self.assertIn("face-1", p_on["custom_rotations"])
            p_off = json.loads(asyncio.run(mcp.call_tool("slicerx_plan", {"input": "tilted.3mf", "budget": 2, "allow_non_orthogonal": False}))[0].text)
            self.assertEqual(p_off["custom_rotations"], {})

            token = "z" * 32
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

                st, rp = post("/plan", {"input": "tilted.3mf", "budget": 2})
                self.assertEqual(st, 200)
                self.assertIn("face-1", rp["custom_rotations"])
                st2, rp2 = post("/plan", {"input": "tilted.3mf", "budget": 2, "allow_non_orthogonal": False})
                self.assertEqual(st2, 200)
                self.assertEqual(rp2["custom_rotations"], {})
            finally:
                httpd.shutdown()
                httpd.server_close()


if __name__ == "__main__":
    unittest.main()
