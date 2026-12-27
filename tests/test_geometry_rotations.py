import json
import math
import tempfile
import unittest
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from slicerx.engine import Metrics, SliceError, optimize, read_metrics
from slicerx.geometry import (
    CORE,
    GeometryError,
    ROTATIONS,
    _apply,
    _compose,
    _mat3_mul,
    _transform,
    inspect_geometry,
    rotate_project,
    same_dimensions,
    same_item_dimensions,
)
from slicerx.tuning import Variant, same_rigid_shape, validate_variant


def _z_rot(degrees: float) -> tuple[float, ...]:
    rad = math.radians(degrees)
    c, s = math.cos(rad), math.sin(rad)
    # Column-major 3MF affine transform for rotation around +Z.
    return (c, s, 0.0, -s, c, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0)


def _x_rot(degrees: float) -> tuple[float, ...]:
    rad = math.radians(degrees)
    c, s = math.cos(rad), math.sin(rad)
    return (1.0, 0.0, 0.0, 0.0, c, s, 0.0, -s, c, 0.0, 0.0, 0.0)


def _fmt_t(t: tuple[float, ...]) -> str:
    return " ".join(format(v, ".15g") for v in t)


def _box_mesh_xml(oid: str, dx: float, dy: float, dz: float, *, asymmetric: bool = False) -> str:
    hx, hy, hz = dx * 0.5, dy * 0.5, dz * 0.5
    if asymmetric:
        verts = [
            (-hx, -hy, -hz), (hx, -hy, -hz), (hx * 0.6, hy, -hz), (-hx, hy * 0.8, -hz),
            (-hx * 0.9, -hy * 0.7, hz), (hx * 0.8, -hy * 0.5, hz * 0.9),
            (hx, hy * 0.9, hz), (-hx * 0.7, hy, hz * 0.85),
        ]
    else:
        verts = [
            (-hx, -hy, -hz), (hx, -hy, -hz), (hx, hy, -hz), (-hx, hy, -hz),
            (-hx, -hy, hz), (hx, -hy, hz), (hx, hy, hz), (-hx, hy, hz),
        ]
    tris = [
        (0, 1, 2), (0, 2, 3), (4, 6, 5), (4, 7, 6),
        (0, 4, 5), (0, 5, 1), (1, 5, 6), (1, 6, 2),
        (2, 6, 7), (2, 7, 3), (3, 7, 4), (3, 4, 0),
    ]
    v_xml = "".join(f'<vertex x="{x:.6f}" y="{y:.6f}" z="{z:.6f}"/>' for x, y, z in verts)
    t_xml = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in tris)
    return (
        f'<object id="{oid}" type="model"><mesh>'
        f'<vertices>{v_xml}</vertices><triangles>{t_xml}</triangles>'
        f'</mesh></object>'
    )


def _write_3mf(
    path: Path,
    model_xml: str,
    *,
    extra_files: dict[str, bytes] | None = None,
    sliced: bool = False,
    seconds: float = 100.0,
    grams: float = 10.0,
    include_object: bool = True,
    skipped: bool = False,
    outside: bool = False,
) -> None:
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("3D/3dmodel.model", model_xml)
        for name, data in (extra_files or {}).items():
            z.writestr(name, data)
        z.writestr(
            "Metadata/project_settings.config",
            json.dumps({
                "printer_model": "Bambu Lab P1S",
                "filament_type": ["PLA"],
                "curr_bed_type": "Textured PEI Plate",
            }),
        )
        if sliced:
            obj_tag = f'<object identify_id="1" name="test" skipped="{str(skipped).lower()}"/>' if include_object else ""
            slice_info = (
                '<config><header><header_item key="OrcaSlicer-Version" value="2.5.5"/></header>'
                '<plate><metadata key="index" value="1"/>'
                f'<metadata key="outside" value="{str(outside).lower()}"/>'
                f'{obj_tag}'
                '<filament id="1" used_g="10" /></plate></config>'
            )
            stats = {
                "generator": "OrcaSlicer 2.5.5",
                "units": {"time": "s", "weight": "g"},
                "summary": {
                    "time": seconds,
                    "weight": grams,
                    "filament_changes": 1,
                    "filaments": [{
                        "id": 1,
                        "weight": grams,
                        "model": {"weight": grams * 0.8},
                        "support": {"weight": grams * 0.1},
                        "prime_tower": {"weight": grams * 0.05},
                        "flush": {"weight": grams * 0.05},
                    }],
                },
            }
            z.writestr("Metadata/slice_info.config", slice_info)
            z.writestr("Metadata/plate_1.statistics.json", json.dumps(stats))
            z.writestr("Metadata/plate_1.gcode", "; real gcode\nG1 X10 Y10\n")


def _single_item_3mf(
    path: Path,
    dx: float,
    dy: float,
    dz: float,
    transform: tuple[float, ...],
    *,
    asymmetric: bool = False,
    sliced: bool = False,
    seconds: float = 100.0,
    grams: float = 10.0,
    include_object: bool = True,
    skipped: bool = False,
) -> None:
    xml = (
        '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" unit="millimeter">'
        f'<resources>{_box_mesh_xml("1", dx, dy, dz, asymmetric=asymmetric)}</resources>'
        f'<build><item objectid="1" transform="{_fmt_t(transform)}" printable="1"/></build>'
        '</model>'
    )
    _write_3mf(
        path, xml, sliced=sliced, seconds=seconds, grams=grams,
        include_object=include_object, skipped=skipped,
    )


def _rewrite_item_transform(src: Path, dst: Path, new_t: tuple[float, ...], *, seconds=100.0, grams=10.0) -> None:
    with zipfile.ZipFile(src) as z:
        entries = {n: z.read(n) for n in z.namelist()}
    root = ET.fromstring(entries["3D/3dmodel.model"])
    item = root.find(CORE + "build").find(CORE + "item")
    item.set("transform", _fmt_t(new_t))
    entries["3D/3dmodel.model"] = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    _write_3mf(
        dst,
        entries["3D/3dmodel.model"].decode("utf-8"),
        extra_files={k: v for k, v in entries.items() if k not in ("3D/3dmodel.model", "Metadata/project_settings.config")},
        sliced=True,
        seconds=seconds,
        grams=grams,
    )


class GeometryRotationRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_case_a_rotate_project_grounds_and_centers_off_origin_single_object(self):
        # Mimics Knitted+Duck.3mf: centered at (128, 128, 35.1), dims (57.6, 75.1, 70.2).
        source = self.root / "duck.3mf"
        init_t = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 128.0, 128.0, 35.1)
        _single_item_3mf(source, 57.6, 75.1, 70.2, init_t, asymmetric=True)
        base_g = inspect_geometry(source, require_on_bed=True)
        base_obj = base_g["objects"][0]

        for orient in ("x90", "x-90", "y90", "y-90", "x180"):
            with self.subTest(orientation=orient):
                out = self.root / f"rot-{orient}.3mf"
                rotate_project(source, out, orient)
                rot_g = inspect_geometry(out, require_on_bed=True)
                obj = rot_g["objects"][0]
                b = obj["bounds_mm"]
                self.assertAlmostEqual(b[2], 0.0, places=4)
                self.assertAlmostEqual((b[0] + b[3]) * 0.5, 128.0, places=4)
                self.assertAlmostEqual((b[1] + b[4]) * 0.5, 128.0, places=4)
                self.assertAlmostEqual(obj["shape_moment"], base_obj["shape_moment"], places=3)
                self.assertEqual(len(obj["principal_moments"]), 3)
                for p, q in zip(obj["principal_moments"], base_obj["principal_moments"]):
                    self.assertAlmostEqual(p, q, places=2)

    def test_case_a_rotate_project_preserves_child_component_transforms(self):
        # Mimics multi-component AMS.3mf / 3DBenchy with offset component transforms.
        source = self.root / "multi.3mf"
        comp_path = "3D/Objects/part_1.model"
        part_xml = (
            '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" unit="millimeter">'
            f'<resources>{_box_mesh_xml("1", 20.0, 30.0, 40.0)}{_box_mesh_xml("2", 10.0, 15.0, 12.0)}</resources>'
            '<build/></model>'
        )
        comp1_t = "1 0 0 0 1 0 0 0 1 -5 3 -10"
        comp2_t = "1 0 0 0 1 0 0 0 1 8 -6 14"
        model_xml = (
            '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
            'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" unit="millimeter">'
            '<resources><object id="6" type="model"><components>'
            f'<component p:path="/{comp_path}" objectid="1" transform="{comp1_t}"/>'
            f'<component p:path="/{comp_path}" objectid="2" transform="{comp2_t}"/>'
            '</components></object></resources>'
            '<build><item objectid="6" transform="1 0 0 0 1 0 0 0 1 128 128 30" printable="1"/></build>'
            '</model>'
        )
        _write_3mf(source, model_xml, extra_files={comp_path: part_xml.encode("utf-8")})
        base_g = inspect_geometry(source, require_on_bed=True)

        for orient in ("x90", "x-90", "y90", "y-90", "x180"):
            with self.subTest(orientation=orient):
                out = self.root / f"multi-{orient}.3mf"
                rotate_project(source, out, orient)
                rot_g = inspect_geometry(out, require_on_bed=True)
                self.assertAlmostEqual(rot_g["objects"][0]["bounds_mm"][2], 0.0, places=4)
                with zipfile.ZipFile(out) as z:
                    r = ET.fromstring(z.read("3D/3dmodel.model"))
                    comps = r.findall(".//" + CORE + "component")
                    self.assertEqual([c.get("transform") for c in comps], [comp1_t, comp2_t])
                self.assertTrue(same_dimensions(base_g, rot_g, orient))

    def test_case_a_negative_missing_or_skipped_object_still_rejected(self):
        init_t = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 128.0, 128.0, 10.0)
        missing = self.root / "missing-obj.3mf"
        _single_item_3mf(missing, 20.0, 20.0, 20.0, init_t, sliced=True, include_object=False, skipped=False)
        with self.assertRaisesRegex(SliceError, "Model missing or skipped"):
            read_metrics(missing)

        skipped = self.root / "skipped-obj.3mf"
        _single_item_3mf(skipped, 20.0, 20.0, 20.0, init_t, sliced=True, include_object=True, skipped=True)
        with self.assertRaisesRegex(SliceError, "Model missing or skipped"):
            read_metrics(skipped)

    def test_case_b_optimize_accepts_rigid_x90_with_inplane_z_rotation(self):
        # Mimics AMS.3mf:
        #   prepared-input has identity rotation, dims ~ (104, 75, 110)
        #   original/sliced.3mf has R_z(+72.036 deg) from --arrange 1
        #   x90/sliced.3mf has R_z(+3.062 deg) @ R_x(90 deg) from --arrange 1
        source = self.root / "ams-like.3mf"
        init_t = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 127.25, 124.78, 55.385)
        _single_item_3mf(source, 104.4, 75.4, 110.77, init_t, asymmetric=True)

        def fake_runner(args, cwd, timeout):
            inp = Path(args[-1])
            with zipfile.ZipFile(inp) as z:
                root = ET.fromstring(z.read("3D/3dmodel.model"))
                t_in = _transform(root.find(CORE + "build").find(CORE + "item").get("transform"))
            if cwd.name == "original":
                t_out = _compose(t_in, _z_rot(72.036))
                t_out = t_out[:9] + (124.2, 128.2, 55.385)
                _rewrite_item_transform(inp, cwd / "sliced.3mf", t_out, seconds=50994.0, grams=215.46)
            else:
                t_out = _compose(t_in, _z_rot(3.062))
                # Ground cleanly so z_min == 0.
                g_tmp = self.root / "tmp-g.3mf"
                _rewrite_item_transform(inp, g_tmp, t_out[:9] + (125.0, 129.0, 200.0))
                z_min = inspect_geometry(g_tmp, require_on_bed=False)["objects"][0]["bounds_mm"][2]
                g_tmp.unlink()
                t_out = t_out[:9] + (125.0, 129.0, 200.0 - z_min)
                _rewrite_item_transform(inp, cwd / "sliced.3mf", t_out, seconds=47588.0, grams=197.42)
            return 0, ""

        report = optimize(
            source, self.root / "out", self.root / "fake.exe",
            orientations=["original", "x90"], objective="balanced", runner=fake_runner,
        )
        c_x90 = next(c for c in report["candidates"] if c["orientation"] == "x90")
        self.assertIsNone(c_x90["error"])
        self.assertTrue(c_x90["geometry_verified"])
        self.assertEqual(report["winner"], "x90")

    def test_case_b_stage2_per_object_rotation_with_inplane_z_rotation(self):
        # 2-object scene: item 0 rotated by x90 + R_z(15 deg), item 1 rotated by R_z(45 deg).
        base_path = self.root / "two-base.3mf"
        cand_path = self.root / "two-cand.3mf"
        t0 = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 60.0, 60.0, 20.0)
        t1 = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 160.0, 60.0, 15.0)
        base_xml = (
            '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" unit="millimeter">'
            f'<resources>{_box_mesh_xml("1", 30.0, 18.0, 40.0, asymmetric=True)}'
            f'{_box_mesh_xml("2", 24.0, 14.0, 30.0, asymmetric=True)}</resources>'
            f'<build><item objectid="1" transform="{_fmt_t(t0)}" printable="1"/>'
            f'<item objectid="2" transform="{_fmt_t(t1)}" printable="1"/></build></model>'
        )
        _write_3mf(base_path, base_xml, sliced=True)
        base_g = inspect_geometry(base_path, require_on_bed=True)

        t0_c = _compose(_compose(t0, ROTATIONS["x90"]), _z_rot(15.0))
        t0_c = t0_c[:9] + (60.0, 60.0, 100.0)
        t1_c = _compose(t1, _z_rot(45.0))
        t1_c = t1_c[:9] + (160.0, 60.0, 100.0)
        cand_xml = (
            '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" unit="millimeter">'
            f'<resources>{_box_mesh_xml("1", 30.0, 18.0, 40.0, asymmetric=True)}'
            f'{_box_mesh_xml("2", 24.0, 14.0, 30.0, asymmetric=True)}</resources>'
            f'<build><item objectid="1" transform="{_fmt_t(t0_c)}" printable="1"/>'
            f'<item objectid="2" transform="{_fmt_t(t1_c)}" printable="1"/></build></model>'
        )
        _write_3mf(cand_path, cand_xml, sliced=True)
        cand_g = inspect_geometry(cand_path, require_on_bed=True)
        self.assertTrue(same_item_dimensions(base_g, cand_g, ["x90", "original"], allow_inplane_rotation=True))

        profile = {"printer_model": "Bambu Lab P1S"}
        bm = Metrics(100, 10, 8, 1, 0.5, 0.5, 1, (), "OrcaSlicer 2.5.5", 2, (1,), profile, base_g)
        cm = Metrics(90, 9, 7, 1, 0.5, 0.5, 1, (), "OrcaSlicer 2.5.5", 2, (1,), profile, cand_g)
        validate_variant(bm, cm, Variant("item1-x90", "layout", item_index=0, orientation="x90"))

    def test_case_b_negative_rejects_scaling_anisotropy_reflection_wrong_tilt_and_clipping(self):
        source = self.root / "ref.3mf"
        init_t = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 128.0, 128.0, 55.0)
        _single_item_3mf(source, 80.0, 50.0, 110.0, init_t, asymmetric=True)
        ref_g = inspect_geometry(source, require_on_bed=True)

        # 1. Uniform scaling 1.05x
        scaled = self.root / "scaled.3mf"
        t_scale = (1.05, 0.0, 0.0, 0.0, 0.0, 1.05, 0.0, -1.05, 0.0, 128.0, 128.0, 200.0)
        _rewrite_item_transform(source, scaled, t_scale)
        g_scale = inspect_geometry(scaled, require_on_bed=True)
        self.assertFalse(same_dimensions(ref_g, g_scale, "x90", allow_inplane_rotation=True))
        self.assertFalse(same_rigid_shape(ref_g, g_scale))

        # 2. Trace-preserving anisotropic XY scaling keeping Z fixed
        aniso = self.root / "aniso.3mf"
        sx, sy = 1.08, 0.92
        t_aniso = (sx, 0.0, 0.0, 0.0, 0.0, sy, 0.0, -sy, 0.0, 128.0, 128.0, 200.0)
        _rewrite_item_transform(source, aniso, t_aniso)
        g_aniso = inspect_geometry(aniso, require_on_bed=True)
        self.assertFalse(same_dimensions(ref_g, g_aniso, "x90", allow_inplane_rotation=True))

        # 3. Reflection (det = -1)
        refl = self.root / "refl.3mf"
        t_refl = (-1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, -1.0, 0.0, 128.0, 128.0, 200.0)
        _rewrite_item_transform(source, refl, t_refl)
        g_refl = inspect_geometry(refl, require_on_bed=True)
        self.assertFalse(same_dimensions(ref_g, g_refl, "x90", allow_inplane_rotation=True))

        # 4. Wrong 3D orientation (x90 requested, tilted 30 deg off-axis)
        wrong = self.root / "wrong.3mf"
        t_wrong = _compose(_x_rot(60.0), _z_rot(5.0))
        t_wrong = t_wrong[:9] + (128.0, 128.0, 200.0)
        _rewrite_item_transform(source, wrong, t_wrong)
        g_wrong = inspect_geometry(wrong, require_on_bed=True)
        self.assertFalse(same_dimensions(ref_g, g_wrong, "x90", allow_inplane_rotation=True))

        # 5. Below-bed clipping (z_min < -0.02)
        clip = self.root / "clip.3mf"
        t_clip = (1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, -1.0, 0.0, 128.0, 128.0, 24.5)
        _rewrite_item_transform(source, clip, t_clip)
        with self.assertRaisesRegex(GeometryError, "Geometry below bed"):
            inspect_geometry(clip, require_on_bed=True)


if __name__ == "__main__":
    unittest.main()
