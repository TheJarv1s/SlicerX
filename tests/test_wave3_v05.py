"""Wave 3 (v0.5.0) offline tests: --objective strong, expanded Stage 2 levers, and combo-* auto-combiner."""
from __future__ import annotations

import hashlib
import io
import json
import struct
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from slicerx import cli, engine
from slicerx.contracts import get_operation_schema
from slicerx.engine import (
    UNVERIFIED,
    Candidate,
    Metrics,
    _candidate_score,
    build_plan,
    diff_slices,
    export_candidate,
    normalize_objective,
    optimize,
    select_review_alternative,
    select_winner,
)
from slicerx.formatters import compact_report, render_output
from slicerx.geometry import rank_orientations
from slicerx.jobs import Jobs
from slicerx.mcp_server import build_server
from slicerx.project import _PROCESS_LOCK_KEYS, normalized_config
from slicerx.rest import make_server
from slicerx.tuning import (
    ALLOWED_OVERRIDES,
    Variant,
    plan_variants,
    select_combo_variant,
    validate_overrides,
    validate_variant,
    variant_note,
)


def _run_cli(argv: list[str]) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.main(argv)
    return rc, buf.getvalue()


def _box_mesh(sx: float, sy: float, sz: float) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]]:
    hx, hy, hz = sx / 2.0, sy / 2.0, sz / 2.0
    verts = [
        (-hx, -hy, -hz),
        (hx, -hy, -hz),
        (hx, hy, -hz),
        (-hx, hy, -hz),
        (-hx, -hy, hz),
        (hx, -hy, hz),
        (hx, hy, hz),
        (-hx, hy, hz),
    ]
    tris = [
        (0, 2, 1), (0, 3, 2),  # -Z
        (4, 5, 6), (4, 6, 7),  # +Z
        (0, 1, 5), (0, 5, 4),  # -Y
        (2, 3, 7), (2, 7, 6),  # +Y
        (0, 4, 7), (0, 7, 3),  # -X
        (1, 2, 6), (1, 6, 5),  # +X
    ]
    return verts, tris


def _write_binary_stl(path: Path, verts, tris) -> Path:
    buf = bytearray(80)
    buf.extend(struct.pack("<I", len(tris)))
    for i0, i1, i2 in tris:
        v0, v1, v2 = verts[i0], verts[i1], verts[i2]
        buf.extend(struct.pack("<12fH", 0.0, 0.0, 0.0, *v0, *v1, *v2, 0))
    path.write_bytes(bytes(buf))
    return path


def _default_profile(extra: dict | None = None) -> dict:
    prof = {
        "printer_model": "Bambu Lab P1S",
        "printer_settings_id": "Bambu Lab P1S 0.4 nozzle",
        "print_settings_id": "0.20mm Standard @BBL X1C",
        "nozzle_diameter": ["0.4"],
        "curr_bed_type": "Textured PEI Plate",
        "filament_settings_id": ["Generic PLA"],
        "filament_type": ["PLA"],
        "filament_colour": ["#FFFFFF"],
        "layer_height": "0.2",
        "initial_layer_print_height": "0.2",
        "wall_loops": "2",
        "top_shell_layers": "4",
        "bottom_shell_layers": "3",
        "top_shell_thickness": "0.8",
        "bottom_shell_thickness": "0.6",
        "sparse_infill_density": "15%",
        "sparse_infill_pattern": "grid",
        "enable_support": "1",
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
        "nozzle_temperature": ["220"],
        "textured_plate_temp": ["55"],
        "bed_temperature": ["55"],
        "scale": "1",
        "gcode_flavor": "klipper",
        "use_relative_e_distances": "1",
        "brim_type": "no_brim",
        "brim_width": "5",
        "different_settings_to_system": ["", "", ""],
    }
    if extra:
        prof.update(extra)
    return prof


def _write_project_3mf(
    path: Path,
    *,
    sx: float = 20.0,
    sy: float = 20.0,
    sz: float = 20.0,
    transform: tuple[float, ...] | None = None,
    profile_extra: dict | None = None,
    sliced: bool = False,
    seconds: float = 120.0,
    grams: float = 20.0,
    support_grams: float = 2.0,
    flush_grams: float = 0.0,
    tower_grams: float = 0.0,
    changes: int = 0,
    warnings: list[tuple[str, str]] | None = None,
) -> Path:
    verts, tris = _box_mesh(sx, sy, sz)
    if transform is None:
        transform = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 100.0, 100.0, sz / 2.0)
    t_str = " ".join(f"{v:.15g}" for v in transform)
    v_xml = "\n".join(f'          <vertex x="{x:.6g}" y="{y:.6g}" z="{z:.6g}" />' for x, y, z in verts)
    t_xml = "\n".join(f'          <triangle v1="{a}" v2="{b}" v3="{c}" />' for a, b, c in tris)
    model_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">\n'
        '  <resources>\n'
        '    <object id="1" type="model">\n'
        '      <mesh>\n'
        f'        <vertices>\n{v_xml}\n        </vertices>\n'
        f'        <triangles>\n{t_xml}\n        </triangles>\n'
        '      </mesh>\n'
        '    </object>\n'
        '  </resources>\n'
        '  <build>\n'
        f'    <item objectid="1" transform="{t_str}" printable="1" />\n'
        '  </build>\n'
        '</model>\n'
    )
    cfg = _default_profile(profile_extra)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("3D/3dmodel.model", model_xml)
        z.writestr("Metadata/project_settings.config", json.dumps(cfg))
        if sliced:
            warn_xml = "".join(f'<warning msg="{m}" level="{lv}"/>' for m, lv in (warnings or []))
            slice_info = (
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<config><plate>'
                '<metadata key="outside" value="false"/>'
                '<object identify_id="1" name="part" skipped="false"/>'
                f'{warn_xml}'
                '</plate></config>'
            )
            model_g = max(0.1, grams - support_grams - tower_grams - flush_grams)
            fils = [
                {
                    "id": 1,
                    "weight": grams,
                    "model": {"weight": model_g},
                    "support": {"weight": support_grams},
                    "prime_tower": {"weight": tower_grams},
                    "flush": {"weight": flush_grams},
                }
            ]
            if changes > 0 or flush_grams > 0 or tower_grams > 0:
                fils[0]["weight"] = round(grams * 0.6, 4)
                fils[0]["model"]["weight"] = round(model_g * 0.6, 4)
                fils[0]["support"]["weight"] = round(support_grams, 4)
                fils[0]["prime_tower"]["weight"] = round(tower_grams * 0.5, 4)
                fils[0]["flush"]["weight"] = round(flush_grams * 0.5, 4)
                fils.append(
                    {
                        "id": 2,
                        "weight": round(grams - fils[0]["weight"], 4),
                        "model": {"weight": round(model_g - fils[0]["model"]["weight"], 4)},
                        "support": {"weight": 0.0},
                        "prime_tower": {"weight": round(tower_grams - fils[0]["prime_tower"]["weight"], 4)},
                        "flush": {"weight": round(flush_grams - fils[0]["flush"]["weight"], 4)},
                    }
                )
            stats = {
                "generator": "OrcaSlicer 2.5.5",
                "units": {"time": "s", "weight": "g"},
                "summary": {
                    "time": seconds,
                    "weight": grams,
                    "filament_changes": changes,
                    "filaments": fils,
                },
            }
            z.writestr("Metadata/slice_info.config", slice_info)
            z.writestr("Metadata/plate_1.statistics.json", json.dumps(stats))
            z.writestr("Metadata/plate_1.gcode", "; stub gcode\nG1 X10 Y10 E1\n")
    return path


def _make_metrics(
    *,
    seconds: float = 100.0,
    grams: float = 20.0,
    support_grams: float = 2.0,
    tower_grams: float = 0.0,
    flush_grams: float = 0.0,
    changes: int = 0,
    z_height: float = 20.0,
    x_size: float = 20.0,
    y_size: float = 20.0,
    profile_extra: dict | None = None,
    warnings: tuple[str, ...] = (),
    first_layer: dict | None = None,
) -> Metrics:
    prof = _default_profile(profile_extra)
    model_g = max(0.1, grams - support_grams - tower_grams - flush_grams)
    geom = {
        "objects": [
            {
                "bounds_mm": [0.0, 0.0, 0.0, x_size, y_size, z_height],
                "triangles": 12,
                "shape_moment": 50.0,
                "principal_moments": [10.0, 20.0, 30.0],
                "linear_transform": [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0],
                "mesh_signatures": [[8, 12, "sig"]],
            }
        ],
        "mesh_signatures": [[8, 12, "sig"]],
    }
    fil_ids = (1, 2) if (changes > 0 or flush_grams > 0 or tower_grams > 0) else (1,)
    return Metrics(
        seconds=seconds,
        grams=grams,
        model_grams=model_g,
        support_grams=support_grams,
        tower_grams=tower_grams,
        flush_grams=flush_grams,
        changes=changes,
        warnings=warnings,
        generator="OrcaSlicer 2.5.5",
        object_count=1,
        filament_ids=fil_ids,
        profile=prof,
        geometry=geom,
        first_layer=first_layer,
    )


class Wave3StrongObjectiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def test_strong_and_strength_alias_normalize_and_keep_structural_unverified(self):
        self.assertEqual(normalize_objective("strong"), "strong")
        self.assertEqual(normalize_objective("strength"), "strong")
        self.assertIn("structural_strength", UNVERIFIED)
        schema = get_operation_schema("plan")
        enum_vals = schema["input_schema"]["properties"]["objective"]["enum"]
        self.assertIn("strong", enum_vals)
        self.assertIn("strength", enum_vals)

    def test_pre_ranker_strong_prefers_lowest_z_height(self):
        verts, tris = _box_mesh(10.0, 10.0, 80.0)
        pin = _write_binary_stl(self.root / "tall-pin.stl", verts, tris)
        r_strong = rank_orientations(pin, objective="strong")
        r_alias = rank_orientations(pin, objective="strength")
        self.assertEqual(r_strong["objective"], "strong")
        self.assertEqual(r_alias["objective"], "strong")
        # Top non-original orientation must lay the pin flat (z_height_mm == 10.0)
        top_entry = r_strong["orientations"][0]
        self.assertIn(top_entry["orientation"], ("x90", "x-90", "y90", "y-90"))
        self.assertAlmostEqual(top_entry["z_height_mm"], 10.0, places=2)
        orig_entry = next(e for e in r_strong["orientations"] if e["orientation"] == "original")
        self.assertAlmostEqual(orig_entry["z_height_mm"], 80.0, places=2)
        self.assertGreater(top_entry["score"], orig_entry["score"])

    def test_candidate_score_strong_prefers_laid_down_and_reinforced_profile(self):
        standing = Candidate("original", "orig.3mf", _make_metrics(seconds=100.0, grams=15.0, z_height=80.0, x_size=10.0, y_size=10.0))
        laid = Candidate("x90", "x90.3mf", _make_metrics(seconds=105.0, grams=15.2, z_height=10.0, x_size=10.0, y_size=80.0))
        walls = Candidate(
            "strong-walls", "w.3mf",
            _make_metrics(seconds=120.0, grams=19.0, z_height=10.0, x_size=10.0, y_size=80.0, profile_extra={"wall_loops": "4"}),
            group="walls", review_required=True, overrides={"wall_loops": "4"}, anchor="x90",
        )
        infill = Candidate(
            "strong-infill", "i.3mf",
            _make_metrics(seconds=118.0, grams=18.5, z_height=10.0, x_size=10.0, y_size=80.0, profile_extra={"sparse_infill_pattern": "gyroid", "sparse_infill_density": "25%"}),
            group="infill", review_required=True, overrides={"sparse_infill_pattern": "gyroid", "sparse_infill_density": "25%"}, anchor="x90",
        )
        combo = Candidate(
            "combo-strong-walls+strong-infill", "c.3mf",
            _make_metrics(seconds=135.0, grams=22.0, z_height=10.0, x_size=10.0, y_size=80.0, profile_extra={"wall_loops": "4", "sparse_infill_pattern": "gyroid", "sparse_infill_density": "25%"}),
            group="combo", review_required=True,
            overrides={"wall_loops": "4", "sparse_infill_pattern": "gyroid", "sparse_infill_density": "25%"},
            anchor="x90", combo_sources=("strong-walls", "strong-infill"),
        )
        cands = [standing, laid, walls, infill, combo]
        # Default (allow_tradeoffs=False): laid-down x90 wins; combo is review_alternative
        winner = select_winner(cands, objective="strong", allow_tradeoffs=False)
        self.assertEqual(winner.orientation, "x90")
        rev = select_review_alternative(cands, winner, objective="strong", allow_tradeoffs=False)
        self.assertEqual(rev.orientation, "combo-strong-walls+strong-infill")
        # With allow_tradeoffs=True: combo becomes winner
        winner_t = select_winner(cands, objective="strong", allow_tradeoffs=True)
        self.assertEqual(winner_t.orientation, "combo-strong-walls+strong-infill")
        # Lightning infill is penalized relative to grid on strong
        weak = Candidate(
            "infill-light", "l.3mf",
            _make_metrics(seconds=80.0, grams=11.0, z_height=10.0, x_size=10.0, y_size=80.0, profile_extra={"sparse_infill_pattern": "lightning"}),
            group="infill", review_required=True,
        )
        self.assertLess(
            _candidate_score(laid, standing.metrics, "strong"),
            _candidate_score(weak, standing.metrics, "strong"),
        )


class Wave3Stage2LeversTests(unittest.TestCase):
    def test_allowed_overrides_and_process_lock_keys_only_verified_keys(self):
        for k in ("prime_tower_width", "prime_tower_brim_width", "wipe_tower_wall_type", "wall_loops", "sparse_infill_pattern", "sparse_infill_density"):
            self.assertIn(k, ALLOWED_OVERRIDES)
            self.assertIn(k, _PROCESS_LOCK_KEYS)
        # Empirically unverified / no-op keys in Orca 2.5.5 CLI must NOT be allowed
        for bad_key in ("prime_volume", "wipe_tower_cone_angle", "adaptive_layer_height", "enable_adaptive_layer_height"):
            self.assertNotIn(bad_key, ALLOWED_OVERRIDES)
            with self.assertRaises(ValueError):
                validate_overrides({bad_key: "1"})
        # Process lock embeds tower & infill keys into different_settings_to_system[0]
        cfg = _default_profile({"prime_tower_width": "20", "wipe_tower_wall_type": "rectangle", "prime_tower_brim_width": "0", "wall_loops": "4"})
        norm, _ = normalized_config(cfg)
        locked = set(norm["different_settings_to_system"][0].split(";"))
        for k in ("prime_tower_width", "prime_tower_brim_width", "wipe_tower_wall_type", "wall_loops", "sparse_infill_density", "sparse_infill_pattern"):
            self.assertIn(k, locked)

    def test_ams_tower_compact_generation_filtering_and_note(self):
        base = _make_metrics(changes=60, support_grams=3.0, flush_grams=20.0, tower_grams=6.5)
        variants = plan_variants(base, "full", 10, objective="low-waste")
        names = [v.name for v in variants]
        self.assertEqual(
            names[:6],
            ["layout-rotate", "ams-flush-support", "ams-flush-infill", "ams-flush-multiplier", "ams-tower-compact", "support-tree"],
        )
        tc = next(v for v in variants if v.name == "ams-tower-compact")
        self.assertEqual(tc.group, "ams")
        self.assertTrue(tc.review_required)
        self.assertEqual(tc.overrides, {"prime_tower_width": "20", "wipe_tower_wall_type": "rectangle", "prime_tower_brim_width": "0"})
        note = variant_note("ams-tower-compact")
        self.assertIsNotNone(note)
        self.assertIn("tip-over", note.lower())

        # Skipped when tower_grams <= 3.0, or changes == 0, or prime_tower_width <= 20, or tower disabled
        small_tower = _make_metrics(changes=60, flush_grams=10.0, tower_grams=2.5)
        self.assertNotIn("ams-tower-compact", [v.name for v in plan_variants(small_tower, "full", 12, objective="low-waste")])
        already_compact = _make_metrics(changes=60, flush_grams=10.0, tower_grams=5.0, profile_extra={"prime_tower_width": "20"})
        self.assertNotIn("ams-tower-compact", [v.name for v in plan_variants(already_compact, "full", 12, objective="low-waste")])
        disabled_tower = _make_metrics(changes=60, flush_grams=10.0, tower_grams=5.0, profile_extra={"enable_prime_tower": "0"})
        self.assertNotIn("ams-tower-compact", [v.name for v in plan_variants(disabled_tower, "full", 12, objective="low-waste")])

    def test_strong_and_infill_light_generation_and_deduplication(self):
        base = _make_metrics(grams=30.0, support_grams=1.0)
        strong_vars = plan_variants(base, "full", 8, objective="strong")
        self.assertEqual([v.name for v in strong_vars[:4]], ["strong-walls", "strong-infill", "layout-rotate", "support-tree"])
        self.assertEqual(strong_vars[0].overrides, {"wall_loops": "4"})
        self.assertEqual(strong_vars[1].overrides, {"sparse_infill_pattern": "gyroid", "sparse_infill_density": "25%"})
        # No duplicates if profile already satisfies strong targets
        already_strong = _make_metrics(profile_extra={"wall_loops": "4", "sparse_infill_pattern": "gyroid", "sparse_infill_density": "25%"})
        already_names = [v.name for v in plan_variants(already_strong, "full", 8, objective="strong")]
        self.assertNotIn("strong-walls", already_names)
        self.assertNotIn("strong-infill", already_names)
        # Partial match: already gyroid at 15% -> strong-infill only overrides density to 25%
        partial_strong = _make_metrics(profile_extra={"sparse_infill_pattern": "gyroid", "sparse_infill_density": "15%"})
        si = next(v for v in plan_variants(partial_strong, "full", 8, objective="strong") if v.name == "strong-infill")
        self.assertEqual(si.overrides, {"sparse_infill_density": "25%"})

        # infill-light: emitted for cheap/fast, and balanced ONLY when net model > 15g
        light_model = _make_metrics(grams=10.0, support_grams=2.0)
        self.assertNotIn("infill-light", [v.name for v in plan_variants(light_model, "full", 12, objective="balanced")])
        self.assertIn("infill-light", [v.name for v in plan_variants(light_model, "full", 12, objective="cheap")])
        self.assertIn("infill-light", [v.name for v in plan_variants(light_model, "full", 12, objective="fast")])
        heavy_model = _make_metrics(grams=25.0, support_grams=2.0)
        bal_heavy = plan_variants(heavy_model, "full", 12, objective="balanced")
        il = next(v for v in bal_heavy if v.name == "infill-light")
        self.assertEqual(il.group, "infill")
        self.assertEqual(il.overrides, {"sparse_infill_pattern": "lightning"})
        # Already lightning at 15% -> falls back to density 10%; already lightning at 10% -> skipped
        already_lt = _make_metrics(grams=25.0, profile_extra={"sparse_infill_pattern": "lightning", "sparse_infill_density": "15%"})
        il2 = next(v for v in plan_variants(already_lt, "full", 12, objective="cheap") if v.name == "infill-light")
        self.assertEqual(il2.overrides, {"sparse_infill_density": "10%"})
        min_lt = _make_metrics(grams=25.0, profile_extra={"sparse_infill_pattern": "lightning", "sparse_infill_density": "10%"})
        self.assertNotIn("infill-light", [v.name for v in plan_variants(min_lt, "full", 12, objective="cheap")])

        # Balanced Quadrapod-like light model preserves layout-rotate -> support-tree -> layer-024
        quad = _make_metrics(grams=12.8, support_grams=9.9)
        self.assertEqual([v.name for v in plan_variants(quad, "full", 6, objective="balanced")[:3]], ["layout-rotate", "support-tree", "layer-024"])


class Wave3ComboAutoCombinerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def test_select_combo_picks_top2_disjoint_and_rejects_conflicts_or_regressions(self):
        base_m = _make_metrics(seconds=200.0, grams=30.0, support_grams=5.0)
        anchor = Candidate("original", "orig.3mf", base_m)
        sup_tree = Candidate(
            "support-tree", "st.3mf",
            _make_metrics(seconds=175.0, grams=26.0, support_grams=2.5, profile_extra={"support_type": "tree(auto)"}),
            group="support", review_required=True, overrides={"enable_support": "1", "support_type": "tree(auto)"}, anchor="original",
        )
        layer_024 = Candidate(
            "layer-024", "l.3mf",
            _make_metrics(seconds=165.0, grams=29.5, support_grams=5.0, profile_extra={"layer_height": "0.24"}),
            group="settings", review_required=True, overrides={"layer_height": "0.24"}, anchor="original",
        )
        worse_infill = Candidate(
            "infill-gyroid", "g.3mf",
            _make_metrics(seconds=220.0, grams=31.0, support_grams=5.0, profile_extra={"sparse_infill_pattern": "gyroid"}),
            group="infill", review_required=True, overrides={"sparse_infill_pattern": "gyroid"}, anchor="original",
        )
        combo = select_combo_variant([anchor, sup_tree, layer_024, worse_infill], anchor, base_m, "balanced")
        self.assertIsNotNone(combo)
        self.assertEqual(combo.group, "combo")
        self.assertTrue(combo.review_required)
        self.assertEqual(set(combo.combo_sources), {"support-tree", "layer-024"})
        self.assertEqual(combo.overrides, {"enable_support": "1", "support_type": "tree(auto)", "layer_height": "0.24"})

        # Conflicting keys (two infill patterns) must NOT combine
        infill_a = Candidate(
            "infill-light", "a.3mf",
            _make_metrics(seconds=160.0, grams=22.0, support_grams=5.0, profile_extra={"sparse_infill_pattern": "lightning"}),
            group="infill", review_required=True, overrides={"sparse_infill_pattern": "lightning"}, anchor="original",
        )
        infill_b = Candidate(
            "infill-cubic", "b.3mf",
            _make_metrics(seconds=185.0, grams=28.0, support_grams=5.0, profile_extra={"sparse_infill_pattern": "cubic"}),
            group="settings", review_required=True, overrides={"sparse_infill_pattern": "cubic"}, anchor="original",
        )
        self.assertIsNone(select_combo_variant([anchor, infill_a, infill_b], anchor, base_m, "balanced"))

        # Non-improving candidate must NOT combine
        self.assertIsNone(select_combo_variant([anchor, sup_tree, worse_infill], anchor, base_m, "balanced"))

        # New warning under no-new policy excludes candidate from combo
        warn_layer = Candidate(
            "layer-024", "lw.3mf",
            _make_metrics(seconds=165.0, grams=29.5, support_grams=5.0, profile_extra={"layer_height": "0.24"}, warnings=("floating_region [level 2]",)),
            group="settings", review_required=True, overrides={"layer_height": "0.24"}, anchor="original",
        )
        self.assertIsNone(select_combo_variant([anchor, sup_tree, warn_layer], anchor, base_m, "balanced", warning_policy="no-new"))

        # AMS compatible sub-levers (flush-support + flush-multiplier) combine cleanly
        ams_base_m = _make_metrics(seconds=500.0, grams=60.0, support_grams=6.0, flush_grams=25.0, tower_grams=6.0, changes=50)
        ams_anchor = Candidate("original", "o.3mf", ams_base_m)
        fs = Candidate(
            "ams-flush-support", "fs.3mf",
            _make_metrics(seconds=480.0, grams=55.0, support_grams=6.0, flush_grams=20.0, tower_grams=6.0, changes=50, profile_extra={"flush_into_support": "1"}),
            group="ams", review_required=True, overrides={"flush_into_support": "1"}, anchor="original",
        )
        fm = Candidate(
            "ams-flush-multiplier", "fm.3mf",
            _make_metrics(seconds=470.0, grams=52.0, support_grams=6.0, flush_grams=17.0, tower_grams=6.0, changes=50, profile_extra={"flush_multiplier": ["0.8"]}),
            group="ams", review_required=True, overrides={"flush_multiplier": "0.8"}, anchor="original",
        )
        ams_combo = select_combo_variant([ams_anchor, fs, fm], ams_anchor, ams_base_m, "low-waste")
        self.assertIsNotNone(ams_combo)
        self.assertEqual(ams_combo.name, "combo-flush-multiplier+flush-support")
        self.assertEqual(ams_combo.overrides, {"flush_multiplier": "0.8", "flush_into_support": "1"})

    def test_end_to_end_combo_strong_export_diff_toon_json_markdown(self):
        src = _write_project_3mf(self.root / "part.3mf", sx=20.0, sy=20.0, sz=20.0, sliced=False)

        def runner(args, work, timeout):
            name = work.name
            if name == "original":
                _write_project_3mf(work / "sliced.3mf", seconds=120.0, grams=20.0, support_grams=1.0, sliced=True)
            elif name == "strong-walls":
                _write_project_3mf(work / "sliced.3mf", seconds=135.0, grams=24.0, support_grams=1.0, sliced=True, profile_extra={"wall_loops": "4"})
            elif name == "strong-infill":
                _write_project_3mf(work / "sliced.3mf", seconds=132.0, grams=23.0, support_grams=1.0, sliced=True, profile_extra={"sparse_infill_pattern": "gyroid", "sparse_infill_density": "25%"})
            elif name == "combo-strong-walls+strong-infill":
                _write_project_3mf(
                    work / "sliced.3mf", seconds=148.0, grams=27.0, support_grams=1.0, sliced=True,
                    profile_extra={"wall_loops": "4", "sparse_infill_pattern": "gyroid", "sparse_infill_density": "25%"},
                )
            else:
                _write_project_3mf(work / "sliced.3mf", seconds=121.0, grams=20.0, support_grams=1.0, sliced=True)
            return 0, "ok"

        out_dir = self.root / "strong-run"
        rep = optimize(
            src, out_dir, self.root / "fake.exe",
            orientations=["original"], objective="strong", search="full", budget=4,
            allow_tradeoffs=False, runner=runner,
        )
        self.assertEqual(rep["objective"], "strong")
        self.assertIn("structural_strength", rep["unverified"])
        self.assertEqual(rep["winner"], "original")
        alt = rep["review_alternative"]
        self.assertIsNotNone(alt)
        self.assertEqual(alt["name"], "combo-strong-walls+strong-infill")
        self.assertEqual(alt["group"], "combo")
        self.assertEqual(alt["combo_sources"], ["strong-walls", "strong-infill"])
        self.assertEqual(alt["profile_diff"]["wall_loops"], {"before": "2", "after": "4"})
        self.assertEqual(alt["profile_diff"]["sparse_infill_pattern"], {"before": "grid", "after": "gyroid"})
        self.assertEqual(alt["profile_diff"]["sparse_infill_density"], {"before": "15%", "after": "25%"})
        self.assertIn("Auto-combined strong-walls + strong-infill", alt["note"])

        # Export combo candidate & verify merged profile_diff survives in editable project 3MF
        exp = export_candidate(out_dir, "combo-strong-walls+strong-infill")
        self.assertTrue(exp["ok"])
        self.assertEqual(exp["group"], "combo")
        with zipfile.ZipFile(exp["output_project_3mf"]) as z:
            cfg = json.loads(z.read("Metadata/project_settings.config"))
            self.assertEqual(cfg["wall_loops"], "4")
            self.assertEqual(cfg["sparse_infill_pattern"], "gyroid")
            self.assertEqual(cfg["sparse_infill_density"], "25%")
            self.assertNotIn("Metadata/plate_1.statistics.json", z.namelist())
            locked = set(cfg["different_settings_to_system"][0].split(";"))
            self.assertTrue({"wall_loops", "sparse_infill_pattern", "sparse_infill_density"}.issubset(locked))

        # Diff slices reports full merged profile_diff
        d = diff_slices(out_dir / "original" / "sliced.3mf", out_dir / "combo-strong-walls+strong-infill" / "sliced.3mf")
        self.assertEqual(d["profile_diff"]["wall_loops"]["after"], "4")
        self.assertEqual(d["profile_diff"]["sparse_infill_pattern"]["after"], "gyroid")
        self.assertEqual(d["profile_diff"]["sparse_infill_density"]["after"], "25%")

        # TOON / JSON / report.md render combo candidate cleanly
        comp = compact_report(rep)
        self.assertEqual(comp["review_alternative"]["combo_sources"], ["strong-walls", "strong-infill"])
        toon = render_output(rep, fmt="toon", full=False)
        self.assertIn("combo-strong-walls+strong-infill", toon)
        self.assertIn("sources: strong-walls + strong-infill", toon)
        md = (out_dir / "report.md").read_text(encoding="utf-8")
        self.assertIn("combo-strong-walls+strong-infill", md)
        self.assertIn("sources: strong-walls + strong-infill", md)

        # allow_tradeoffs=True promotes combo to winner
        out_trade = self.root / "strong-trade"
        rep_t = optimize(
            src, out_trade, self.root / "fake.exe",
            orientations=["original"], objective="strong", search="full", budget=4,
            allow_tradeoffs=True, runner=runner,
        )
        self.assertEqual(rep_t["winner"], "combo-strong-walls+strong-infill")
        self.assertIsNone(rep_t["review_alternative"])


class Wave3AdaptersCompatAndReceiptsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.src = _write_project_3mf(self.root / "cube.3mf", sliced=False)

    def _ok_runner(self, args, work, timeout):
        _write_project_3mf(work / "sliced.3mf", sliced=True)
        return 0, "ok"

    def test_cli_request_id_conflict_on_strong_and_legacy_v02_to_v05_w2_compat(self):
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
                    "--out", str(self.root / f"run-{ver}"), "--confirm", "--request-id", f"w3-compat-{ver}",
                ])
                self.assertEqual(rc, 0, f"{ver} failed: {out}")

            # Receipt conflict when switching --objective balanced -> strong with same request_id (CLI exit 2)
            p_bal = self.root / "p-bal.json"
            p_str = self.root / "p-str.json"
            rc1, _ = _run_cli(["--format", "json", "plan", str(self.src), "--orientations", "original", "--objective", "balanced", "--save-plan", str(p_bal)])
            rc2, _ = _run_cli(["--format", "json", "plan", str(self.src), "--orientations", "original", "--objective", "strong", "--save-plan", str(p_str)])
            self.assertEqual((rc1, rc2), (0, 0))
            rc_ok, _ = _run_cli([
                "--format", "json", "execute", "--plan", str(p_bal),
                "--out", str(self.root / "run-bal"), "--confirm", "--request-id", "w3-obj-conflict-01",
            ])
            self.assertEqual(rc_ok, 0)
            rc_conf, _ = _run_cli([
                "--format", "json", "execute", "--plan", str(p_str),
                "--out", str(self.root / "run-str"), "--confirm", "--request-id", "w3-obj-conflict-01",
            ])
            self.assertEqual(rc_conf, 2)

    def test_mcp_and_rest_passthrough_strong_and_rest_409_conflict(self):
        ws = self.root / "ws"
        ws.mkdir()
        _write_project_3mf(ws / "part.3mf", sliced=False)
        fake_orca = self.root / "orca-slicer.exe"
        fake_orca.write_bytes(b"MZ")
        token = "slicerx-wave3-test-token-1234567890"

        with mock.patch("slicerx.jobs.optimize", side_effect=lambda *a, **kw: engine.optimize(*a, runner=self._ok_runner, **kw)):
            with Jobs(ws, fake_orca) as jobs:
                # MCP passthrough
                server = build_server(jobs)
                plan_tool = server._tool_manager._tools["slicerx_plan"].fn
                submit_tool = server._tool_manager._tools["slicerx_submit"].fn
                p_mcp = plan_tool("part.3mf", orientations=["original"], objective="strength")
                self.assertEqual(p_mcp["objective"], "strong")
                sub_mcp = submit_tool("part.3mf", orientations=["original"], objective="strong", request_id="mcp-strong-01")
                done_mcp = jobs.wait(sub_mcp["job_id"], timeout=10)
                self.assertEqual(done_mcp["status"], "complete")
                self.assertEqual(done_mcp["report"]["objective"], "strong")

                # REST passthrough & 409 conflict when objective changes on same request_id
                httpd = make_server(jobs, token, port=0)
                port = httpd.server_address[1]
                t = threading.Thread(target=httpd.serve_forever, daemon=True)
                t.start()
                self.addCleanup(httpd.shutdown)
                self.addCleanup(httpd.server_close)

                def post(path: str, payload: dict):
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}{path}",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))

                st_plan, d_plan = post("/plan", {"input": "part.3mf", "orientations": ["original"], "objective": "strong"})
                self.assertEqual(st_plan, 200)
                self.assertEqual(d_plan["objective"], "strong")

                st_sub, d_sub = post("/jobs", {"input": "part.3mf", "orientations": ["original"], "objective": "balanced", "request_id": "rest-strong-01"})
                self.assertEqual(st_sub, 202)
                jobs.wait(d_sub["job_id"], timeout=10)

                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    post("/jobs", {"input": "part.3mf", "orientations": ["original"], "objective": "strong", "request_id": "rest-strong-01"})
                try:
                    self.assertEqual(ctx.exception.code, 409)
                finally:
                    ctx.exception.close()


if __name__ == "__main__":
    unittest.main()
