"""Offline tests for v0.4.0 Wave 3: color-aware AMS pre-ranker, AMS Stage 2 tuning, and version."""
from __future__ import annotations

import json
import struct
import tempfile
import unittest
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

import slicerx
from slicerx.engine import (
    Candidate,
    Metrics,
    SliceError,
    _save_report,
    diff_slices,
    export_candidate,
    optimize,
)
from slicerx.formatters import compact_report, render_output
from slicerx.geometry import rank_orientations
from slicerx.tuning import Variant, plan_variants, validate_variant

CORE_NS = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
PROD_NS = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"

BOX_FACES = (
    (0, 2, 1), (0, 3, 2),
    (4, 5, 6), (4, 6, 7),
    (0, 1, 5), (0, 5, 4),
    (1, 2, 6), (1, 6, 5),
    (2, 3, 7), (2, 7, 6),
    (3, 0, 4), (3, 4, 7),
)


def _box_verts(x0, y0, z0, x1, y1, z1):
    return [
        (x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
        (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1),
    ]


def _write_single_mesh_3mf(
    path: Path,
    verts,
    tris,
    *,
    paints: list[str | None] | None = None,
    extruder: str = "1",
    settings: dict | None = None,
) -> None:
    v_xml = "\n".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in verts)
    t_lines = []
    for i, (a, b, c) in enumerate(tris):
        pc = paints[i] if paints is not None else None
        attr = f' paint_color="{pc}"' if pc else ""
        t_lines.append(f'<triangle v1="{a}" v2="{b}" v3="{c}"{attr}/>')
    t_xml = "\n".join(t_lines)
    model_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<model unit="millimeter" xmlns="{CORE_NS}">'
        f'<resources><object id="1" type="model"><mesh>'
        f'<vertices>{v_xml}</vertices><triangles>{t_xml}</triangles>'
        f'</mesh></object></resources>'
        f'<build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0" printable="1"/></build>'
        f'</model>'
    )
    ms_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<config><object id="1"><metadata key="extruder" value="{extruder}"/>'
        f'<part id="1" subtype="normal_part"><metadata key="extruder" value="{extruder}"/></part>'
        f'</object></config>'
    )
    cfg = {
        "printer_model": "P1S",
        "curr_bed_type": "Textured PEI Plate",
        "filament_type": ["PLA", "PLA"],
        "filament_colour": ["#FFFFFF", "#000000"],
        "nozzle_diameter": ["0.4"],
        "layer_height": "0.2",
        "enable_support": "1",
        "support_type": "tree(auto)",
        "wall_loops": "2",
        "sparse_infill_density": "15%",
        "sparse_infill_pattern": "grid",
        "print_sequence": "by layer",
        "flush_into_infill": "0",
        "flush_into_support": "0",
        "flush_multiplier": ["1"],
        "enable_prime_tower": "1",
    }
    if settings:
        cfg.update(settings)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("3D/3dmodel.model", model_xml)
        z.writestr("Metadata/model_settings.config", ms_xml)
        z.writestr("Metadata/project_settings.config", json.dumps(cfg))


def _write_multipart_3mf(path: Path, parts: list[tuple[list, list, str]]) -> None:
    """parts: list of (verts, tris, extruder)."""
    obj_xml_parts = []
    comp_xml = []
    ms_parts = []
    for idx, (vs, ts, ext) in enumerate(parts, start=1):
        v_xml = "\n".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in vs)
        t_xml = "\n".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in ts)
        obj_xml_parts.append(
            f'<object id="{idx}" type="model"><mesh>'
            f'<vertices>{v_xml}</vertices><triangles>{t_xml}</triangles>'
            f'</mesh></object>'
        )
        comp_xml.append(f'<component p:path="/3D/Objects/parts.model" objectid="{idx}" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>')
        ms_parts.append(f'<part id="{idx}" subtype="normal_part"><metadata key="extruder" value="{ext}"/></part>')
    parts_model = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<model unit="millimeter" xmlns="{CORE_NS}">'
        f'<resources>{"".join(obj_xml_parts)}</resources></model>'
    )
    root_model = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<model unit="millimeter" xmlns="{CORE_NS}" xmlns:p="{PROD_NS}" requiredextensions="p">'
        f'<resources><object id="10" type="model"><components>{"".join(comp_xml)}</components></object></resources>'
        f'<build><item objectid="10" transform="1 0 0 0 1 0 0 0 1 0 0 0" printable="1"/></build>'
        f'</model>'
    )
    ms_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<config><object id="10"><metadata key="extruder" value="1"/>{"".join(ms_parts)}</object></config>'
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("3D/3dmodel.model", root_model)
        z.writestr("3D/Objects/parts.model", parts_model)
        z.writestr("Metadata/model_settings.config", ms_xml)


def _write_binary_stl(path: Path, verts, tris) -> None:
    chunks = [b"\0" * 80, struct.pack("<I", len(tris))]
    for a, b, c in tris:
        chunks.append(struct.pack("<12fH", 0, 0, 0, *verts[a], *verts[b], *verts[c], 0))
    path.write_bytes(b"".join(chunks))


def _make_metrics(
    *,
    seconds=100.0,
    grams=30.0,
    support_grams=2.0,
    tower_grams=5.0,
    flush_grams=15.0,
    changes=50,
    filament_ids=(1, 2),
    profile_extra=None,
):
    profile = {
        "printer_model": "P1S",
        "nozzle_diameter": ["0.4"],
        "layer_height": "0.2",
        "enable_support": "1",
        "support_type": "tree(auto)",
        "wall_loops": "2",
        "sparse_infill_density": "15%",
        "sparse_infill_pattern": "grid",
        "print_sequence": "by layer",
        "flush_into_infill": "0",
        "flush_into_support": "0",
        "flush_multiplier": ["1"],
    }
    if profile_extra:
        profile.update(profile_extra)
    geometry = {
        "objects": [
            {
                "bounds_mm": [0, 0, 0, 20, 20, 20],
                "triangles": 12,
                "shape_moment": 42.0,
                "mesh_signatures": [[8, 12, "abc"]],
            }
        ],
        "mesh_signatures": [[8, 12, "abc"]],
    }
    return Metrics(
        seconds=seconds,
        grams=grams,
        model_grams=max(0.0, grams - support_grams - tower_grams - flush_grams),
        support_grams=support_grams,
        tower_grams=tower_grams,
        flush_grams=flush_grams,
        changes=changes,
        warnings=(),
        generator="Orca 2.5.5",
        object_count=1,
        filament_ids=filament_ids,
        profile=profile,
        geometry=geometry,
    )


def _write_sliced_3mf(
    path: Path,
    *,
    seconds=100.0,
    grams=30.0,
    support_grams=2.0,
    tower_grams=5.0,
    flush_grams=15.0,
    changes=50,
    profile_extra=None,
) -> None:
    verts = _box_verts(0, 0, 0, 20, 20, 20)
    v_xml = "\n".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in verts)
    t_xml = "\n".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in BOX_FACES)
    model_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<model unit="millimeter" xmlns="{CORE_NS}">'
        f'<resources><object id="1" type="model"><mesh>'
        f'<vertices>{v_xml}</vertices><triangles>{t_xml}</triangles>'
        f'</mesh></object></resources>'
        f'<build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0" printable="1"/></build>'
        f'</model>'
    )
    model_g = max(0.0, grams - support_grams - tower_grams - flush_grams)
    stats = {
        "generator": "OrcaSlicer 2.5.5",
        "units": {"time": "s", "weight": "g"},
        "summary": {
            "time": seconds,
            "weight": grams,
            "filament_changes": changes,
            "filaments": [
                {
                    "id": 1,
                    "weight": grams * 0.6,
                    "model": {"weight": model_g * 0.6},
                    "support": {"weight": support_grams},
                    "prime_tower": {"weight": tower_grams * 0.5},
                    "flush": {"weight": flush_grams * 0.5},
                },
                {
                    "id": 2,
                    "weight": grams * 0.4,
                    "model": {"weight": model_g * 0.4},
                    "support": {"weight": 0.0},
                    "prime_tower": {"weight": tower_grams * 0.5},
                    "flush": {"weight": flush_grams * 0.5},
                },
            ],
        },
    }
    slice_info = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<config><plate>'
        '<metadata key="outside" value="false"/>'
        '<object identify_id="1" name="box" skipped="false"/>'
        '</plate></config>'
    )
    cfg = {
        "printer_model": "P1S",
        "curr_bed_type": "Textured PEI Plate",
        "filament_type": ["PLA", "PLA"],
        "filament_colour": ["#FFFFFF", "#000000"],
        "nozzle_diameter": ["0.4"],
        "layer_height": "0.2",
        "enable_support": "1",
        "support_type": "tree(auto)",
        "wall_loops": "2",
        "sparse_infill_density": "15%",
        "sparse_infill_pattern": "grid",
        "print_sequence": "by layer",
        "flush_into_infill": "0",
        "flush_into_support": "0",
        "flush_multiplier": ["1"],
        "enable_prime_tower": "1",
    }
    if profile_extra:
        cfg.update(profile_extra)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("3D/3dmodel.model", model_xml)
        z.writestr("Metadata/project_settings.config", json.dumps(cfg))
        z.writestr("Metadata/slice_info.config", slice_info)
        z.writestr("Metadata/plate_1.statistics.json", json.dumps(stats))
        z.writestr("Metadata/plate_1.gcode", "; mock gcode\n")


class Wave3VersionTest(unittest.TestCase):
    def test_package_version_is_040(self):
        self.assertEqual(slicerx.__version__, "0.4.0")


class Wave3ColorAwarePreRankerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_painted_3mf_prefers_axis_with_fewer_multicolor_slices_under_low_waste(self):
        # X=20mm (shortest -> smallest z_height_mm on y90/y-90), Y=40mm, Z=40mm.
        # Color bands stacked along Y: [0..15] default, [16..28] paint "8", [29..40] paint "0C".
        # So Y-axis (x90/x-90) has 0 multicolor slices, while X (y90/y-90) and Z (original/x180) have many.
        v0 = _box_verts(0, 0, 0, 20, 15, 40)
        v1 = _box_verts(0, 16, 0, 20, 28, 40)
        v2 = _box_verts(0, 29, 0, 20, 40, 40)
        verts = v0 + v1 + v2
        tris = []
        paints = []
        for idx, pc in enumerate((None, "8", "0C")):
            off = idx * 8
            for a, b, c in BOX_FACES:
                tris.append((a + off, b + off, c + off))
                paints.append(pc)
        model = self.root / "painted.3mf"
        _write_single_mesh_3mf(model, verts, tris, paints=paints)

        ranking = rank_orientations(model, objective="low-waste")
        self.assertTrue(ranking["is_multicolor"])
        by_name = {e["orientation"]: e for e in ranking["orientations"]}
        self.assertEqual(by_name["x90"]["multicolor_slices"], 0)
        self.assertEqual(by_name["x-90"]["multicolor_slices"], 0)
        self.assertGreater(by_name["y90"]["multicolor_slices"], 0)
        self.assertGreater(by_name["original"]["multicolor_slices"], 0)
        # x90/x-90 MUST beat y90/y-90 even though y90/y-90 have half the z_height_mm
        self.assertLess(by_name["y90"]["z_height_mm"], by_name["x90"]["z_height_mm"])
        self.assertGreater(by_name["x90"]["score"], by_name["y90"]["score"])
        self.assertGreater(by_name["x-90"]["score"], by_name["y-90"]["score"])
        self.assertIn("x90", ranking["recommended_order"][:3])
        self.assertIn("x-90", ranking["recommended_order"][:3])

    def test_multipart_3mf_reads_extruders_from_model_settings(self):
        # X=20mm (shortest), Y=40mm (split along Y: ext 1 in [0..19], ext 2 in [21..40]), Z=40mm.
        parts = [
            (_box_verts(0, 0, 0, 20, 19, 40), BOX_FACES, "1"),
            (_box_verts(0, 21, 0, 20, 40, 40), BOX_FACES, "2"),
        ]
        model = self.root / "multipart.3mf"
        _write_multipart_3mf(model, parts)

        lw = rank_orientations(model, objective="low-waste")
        self.assertTrue(lw["is_multicolor"])
        by_lw = {e["orientation"]: e for e in lw["orientations"]}
        self.assertEqual(by_lw["x90"]["multicolor_slices"], 0)
        self.assertGreater(by_lw["y90"]["multicolor_slices"], 0)
        self.assertGreater(by_lw["x90"]["score"], by_lw["y90"]["score"])

        bal = rank_orientations(model, objective="balanced")
        self.assertTrue(bal["is_multicolor"])
        by_bal = {e["orientation"]: e for e in bal["orientations"]}
        self.assertGreater(by_bal["x90"]["score"], by_bal["y90"]["score"])

    def test_monocolor_3mf_and_stl_keep_non_multicolor_behavior(self):
        verts = _box_verts(0, 0, 0, 20, 40, 60)
        m3mf = self.root / "mono.3mf"
        _write_single_mesh_3mf(m3mf, verts, BOX_FACES, paints=None, extruder="1")
        r3 = rank_orientations(m3mf, objective="low-waste")
        self.assertFalse(r3["is_multicolor"])
        for e in r3["orientations"]:
            self.assertEqual(e["multicolor_slices"], 0)
            self.assertEqual(e["multicolor_slice_ratio"], 0.0)

        mstl = self.root / "mono.stl"
        _write_binary_stl(mstl, verts, BOX_FACES)
        rs = rank_orientations(mstl, objective="balanced")
        self.assertFalse(rs["is_multicolor"])
        for e in rs["orientations"]:
            self.assertEqual(e["multicolor_slices"], 0)
            self.assertEqual(e["multicolor_slice_ratio"], 0.0)


class Wave3AmsTuningTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_plan_variants_generates_and_prioritizes_ams_candidates(self):
        base = _make_metrics(changes=60, support_grams=2.5, flush_grams=18.0, tower_grams=4.0)
        variants = plan_variants(base, "full", 6, objective="low-waste")
        names = [v.name for v in variants]
        self.assertEqual(
            names[:4],
            ["layout-rotate", "ams-flush-support", "ams-flush-infill", "ams-flush-multiplier"],
        )
        for v in variants[1:4]:
            self.assertEqual(v.group, "ams")
            self.assertTrue(v.review_required)

    def test_plan_variants_skips_ams_when_monocolor_or_already_enabled(self):
        mono = _make_metrics(changes=0, flush_grams=0.0, tower_grams=0.0, filament_ids=(1,))
        self.assertFalse(any(v.group == "ams" for v in plan_variants(mono, "full", 12, objective="low-waste")))

        already = _make_metrics(
            changes=40,
            support_grams=2.0,
            flush_grams=12.0,
            tower_grams=2.0,
            profile_extra={"flush_into_support": "1", "flush_into_infill": "1", "flush_multiplier": ["0.8"]},
        )
        self.assertFalse(any(v.group == "ams" for v in plan_variants(already, "full", 12, objective="low-waste")))

        no_sup = _make_metrics(changes=40, support_grams=0.2, flush_grams=12.0, tower_grams=2.0)
        no_sup_names = [v.name for v in plan_variants(no_sup, "full", 12, objective="low-waste")]
        self.assertNotIn("ams-flush-support", no_sup_names)
        self.assertIn("ams-flush-infill", no_sup_names)
        self.assertIn("ams-flush-multiplier", no_sup_names)

    def test_validate_variant_accepts_list_flush_multiplier_and_rejects_mismatch(self):
        base = _make_metrics()
        var = Variant("ams-flush-multiplier", "ams", overrides={"flush_multiplier": "0.8"}, review_required=True)
        ok_actual = _make_metrics(profile_extra={"flush_multiplier": ["0.8"]})
        validate_variant(base, ok_actual, var)
        bad_actual = _make_metrics(profile_extra={"flush_multiplier": ["1"]})
        with self.assertRaises(SliceError):
            validate_variant(base, bad_actual, var)

    def test_end_to_end_ams_review_alternative_export_diff_and_formatters(self):
        source = self.root / "ams-src.3mf"
        _write_sliced_3mf(source, seconds=200.0, grams=40.0, support_grams=3.0, flush_grams=20.0, tower_grams=5.0, changes=60)

        def runner(args, cwd, timeout):
            name = cwd.name
            if name == "original":
                _write_sliced_3mf(cwd / "sliced.3mf", seconds=200.0, grams=40.0, support_grams=3.0, flush_grams=20.0, tower_grams=5.0, changes=60)
            elif name == "layout-rotate":
                _write_sliced_3mf(cwd / "sliced.3mf", seconds=198.0, grams=39.8, support_grams=3.0, flush_grams=19.8, tower_grams=5.0, changes=60)
            elif name == "ams-flush-support":
                _write_sliced_3mf(cwd / "sliced.3mf", seconds=195.0, grams=38.0, support_grams=3.0, flush_grams=18.0, tower_grams=5.0, changes=60, profile_extra={"flush_into_support": "1"})
            elif name == "ams-flush-infill":
                _write_sliced_3mf(cwd / "sliced.3mf", seconds=194.0, grams=37.0, support_grams=3.0, flush_grams=17.0, tower_grams=5.0, changes=60, profile_extra={"flush_into_infill": "1"})
            elif name == "ams-flush-multiplier":
                _write_sliced_3mf(cwd / "sliced.3mf", seconds=190.0, grams=35.0, support_grams=3.0, flush_grams=15.0, tower_grams=5.0, changes=60, profile_extra={"flush_multiplier": ["0.8"]})
            else:
                _write_sliced_3mf(cwd / "sliced.3mf", seconds=205.0, grams=41.0, support_grams=3.0, flush_grams=20.0, tower_grams=5.0, changes=60)
            return 0, ""

        out_review = self.root / "out-review"
        rep = optimize(
            source,
            out_review,
            self.root / "fake.exe",
            orientations=["original"],
            objective="low-waste",
            search="full",
            budget=5,
            allow_tradeoffs=False,
            runner=runner,
        )
        self.assertEqual(rep["winner"], "layout-rotate")
        alt = rep["review_alternative"]
        self.assertIsNotNone(alt)
        self.assertEqual(alt["name"], "ams-flush-multiplier")
        self.assertEqual(alt["group"], "ams")
        self.assertEqual(alt["profile_diff"]["flush_multiplier"], {"before": ["1"], "after": ["0.8"]})
        self.assertAlmostEqual(alt["waste_saved_percent"], 20.0, places=2)
        self.assertIn("note", alt)

        exported = export_candidate(out_review, "ams-flush-multiplier")
        self.assertTrue(exported["ok"])
        with zipfile.ZipFile(exported["output_project_3mf"]) as z:
            cfg = json.loads(z.read("Metadata/project_settings.config"))
            self.assertEqual(cfg["flush_multiplier"], ["0.8"])
            self.assertNotIn("Metadata/plate_1.statistics.json", z.namelist())

        d = diff_slices(out_review / "original" / "sliced.3mf", out_review / "ams-flush-multiplier" / "sliced.3mf")
        self.assertAlmostEqual(d["deltas"]["flush_grams"], -5.0, places=3)
        self.assertAlmostEqual(d["deltas"]["waste_grams"], -5.0, places=3)

        # allow_tradeoffs=True -> AMS candidate becomes winner
        out_trade = self.root / "out-trade"
        rep_trade = optimize(
            source,
            out_trade,
            self.root / "fake.exe",
            orientations=["original"],
            objective="low-waste",
            search="full",
            budget=5,
            allow_tradeoffs=True,
            runner=runner,
        )
        self.assertEqual(rep_trade["winner"], "ams-flush-multiplier")
        self.assertIsNone(rep_trade["review_alternative"])

        # Formatters render mc_slices on multicolor orientation_ranking and AMS review_alternative note
        rep_mc = {
            **rep,
            "orientation_ranking": {
                "objective": "low-waste",
                "is_multicolor": True,
                "elapsed_ms": 12.3,
                "orientations": [
                    {
                        "orientation": "x90",
                        "score": 0.9,
                        "bottom_contact_area_mm2": 100.0,
                        "overhang_area_ratio": 0.1,
                        "z_height_mm": 50.0,
                        "footprint_ratio": 0.5,
                        "multicolor_slices": 12,
                        "multicolor_slice_ratio": 0.1,
                    }
                ],
            },
        }
        comp = compact_report(rep_mc)
        self.assertEqual(comp["review_alternative"]["waste_saved_percent"], 20.0)
        toon = render_output(rep_mc, fmt="toon", full=False)
        self.assertIn("mc_slices", toon)
        self.assertIn("waste_saved=20.0%", toon)
        self.assertIn("ams-flush-multiplier", toon)
        _save_report(out_review, rep_mc)
        md = (out_review / "report.md").read_text(encoding="utf-8")
        self.assertIn("multicolor=true", md)
        self.assertIn("mc=12", md)
        self.assertIn("waste_saved=20.0%", md)


if __name__ == "__main__":
    unittest.main()
