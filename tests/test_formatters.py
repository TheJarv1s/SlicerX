import json
import unittest

from slicerx.formatters import compact_job, compact_metrics, compact_report, render_output


def _sample_profile():
    return {f"key_{i}": f"val_{i}" for i in range(45)}


def _sample_metrics(seconds=120.5, grams=18.25, warnings=()):
    return {
        "seconds": seconds,
        "grams": grams,
        "model_grams": grams - 3.0,
        "support_grams": 1.5,
        "tower_grams": 0.5,
        "flush_grams": 1.0,
        "changes": 2,
        "warnings": list(warnings),
        "generator": "OrcaSlicer 2.5.4",
        "object_count": 1,
        "filament_ids": [1, 2],
        "profile": _sample_profile(),
        "geometry": {
            "objects": [{"triangles": 1200}],
            "mesh_signatures": ["a" * 64, "b" * 64],
        },
    }


def _sample_report(winner="x90", error=None):
    return {
        "schema": 3,
        "baseline_profile": _sample_profile(),
        "unverified": ["physical_adhesion", "surface_finish"],
        "objective": "balanced",
        "pareto": ["original", "x90"],
        "winner": winner,
        "best_3mf": "/tmp/run/best.3mf" if winner else None,
        "best_project_3mf": "/tmp/run/best-project.3mf" if winner else None,
        "time_saved_percent": 12.5,
        "material_saved_percent": 4.2,
        "error": error,
        "candidates": [
            {
                "orientation": "original",
                "group": "orientation",
                "metrics": _sample_metrics(140.0, 19.0),
                "profile_diff": {},
                "review_required": False,
                "error": None,
            },
            {
                "orientation": "x90",
                "group": "support",
                "metrics": _sample_metrics(120.5, 18.25, warnings=("overhang",)),
                "profile_diff": {"enable_support": {"before": "0", "after": "1"}},
                "review_required": True,
                "error": None,
            },
            {
                "orientation": "y90",
                "group": "orientation",
                "metrics": None,
                "profile_diff": {},
                "review_required": False,
                "error": "Queued input file changed after submission",
            },
        ],
    }


class FormattersTest(unittest.TestCase):
    def test_compact_metrics_strips_profile_and_hashes(self):
        raw = _sample_metrics()
        comp = compact_metrics(raw)
        self.assertNotIn("profile", comp)
        self.assertNotIn("geometry", comp)
        self.assertNotIn("mesh_signatures", comp)
        self.assertEqual(comp["waste_grams"], 1.5)
        self.assertEqual(comp["triangles"], 1200)
        self.assertEqual(comp["seconds"], 120.5)
        self.assertEqual(comp["filament_ids"], [1, 2])

    def test_compact_metrics_inspect_wrapper_and_error_preserved(self):
        wrapped = {"mode": "sliced", "path": "part.3mf", "metrics": _sample_metrics(), "error": "checksum mismatch"}
        comp = compact_metrics(wrapped)
        self.assertEqual(comp["mode"], "sliced")
        self.assertEqual(comp["error"], "checksum mismatch")
        self.assertNotIn("profile", comp["metrics"])
        self.assertNotIn("mesh_signatures", json.dumps(comp))

    def test_compact_report_fields_and_stripping(self):
        comp = compact_report(_sample_report())
        self.assertNotIn("baseline_profile", comp)
        for cand in comp["candidates"]:
            self.assertNotIn("profile", cand)
            self.assertNotIn("geometry", cand)
        self.assertNotIn("mesh_signatures", json.dumps(comp))
        self.assertEqual(comp["status"], "complete")
        self.assertEqual(comp["winner"], "x90")
        self.assertEqual(comp["saved"], {"time_percent": 12.5, "material_percent": 4.2})
        self.assertEqual(comp["pareto"], ["original", "x90"])
        self.assertEqual(comp["artifacts"]["best_3mf"], "/tmp/run/best.3mf")
        self.assertEqual(comp["unverified"], ["physical_adhesion", "surface_finish"])
        self.assertNotIn("error", comp)
        self.assertEqual(len(comp["candidates"]), 3)
        self.assertEqual(comp["candidates"][1]["profile_diff"], {"enable_support": {"before": "0", "after": "1"}})
        self.assertTrue(comp["candidates"][1]["review_required"])
        self.assertEqual(comp["candidates"][1]["warnings"], ["overhang"])
        self.assertEqual(comp["candidates"][2]["error"], "Queued input file changed after submission")

    def test_render_output_json_compact_and_full(self):
        report = _sample_report()
        compact_json = json.loads(render_output(report, fmt="json", full=False))
        full_json = json.loads(render_output(report, fmt="json", full=True))
        self.assertNotIn("baseline_profile", compact_json)
        self.assertIn("baseline_profile", full_json)

    def test_render_output_toon_structure_and_errors(self):
        report = _sample_report(error="Queued process file changed after submission")
        text = render_output(report, fmt="toon", full=False)
        self.assertIn("status: failed", text)
        self.assertIn("error: Queued process file changed after submission", text)
        self.assertIn("candidates[3]{name,group,sec,grams,support_g,waste_g,changes,review,status}:", text)
        self.assertIn("Queued input file changed after submission", text)
        self.assertIn("unverified:", text)
        self.assertIn("physical_adhesion", text)

        job_payload = {**compact_job({"job_id": "abc", "status": "failed", "error": "tampered"}), "next": "slicerx doctor"}
        job_text = render_output(job_payload, fmt="toon")
        self.assertIn("error: tampered", job_text)
        self.assertIn("next: slicerx doctor", job_text)

    def test_render_output_rejects_unknown_format(self):
        with self.assertRaises(ValueError):
            render_output({"ok": True}, fmt="yaml")

    def test_compact_report_preserves_replay_metadata(self):
        report = {**_sample_report(), "request_id": "live-req-01", "replayed": True}
        comp = compact_report(report)
        self.assertEqual(comp["request_id"], "live-req-01")
        self.assertTrue(comp["replayed"])
        toon = render_output(report, fmt="toon", full=False)
        self.assertIn("replayed: true", toon)
        self.assertIn("request_id: live-req-01", toon)

    def test_warning_policy_and_inherited_vs_new_warnings(self):
        report = {
            **_sample_report(),
            "warning_policy": "no-new",
            "baseline_warnings": ["W1 [level 3]"],
            "candidates": [
                {
                    "orientation": "original",
                    "group": "orientation",
                    "metrics": _sample_metrics(140.0, 19.0, warnings=("W1 [level 3]",)),
                    "inherited_warnings": ["W1 [level 3]"],
                    "warnings_added": [],
                    "profile_diff": {},
                    "review_required": False,
                    "error": None,
                },
                {
                    "orientation": "x90",
                    "group": "orientation",
                    "metrics": _sample_metrics(120.5, 18.25, warnings=("W1 [level 3]", "W2 [level 2]")),
                    "inherited_warnings": ["W1 [level 3]"],
                    "warnings_added": ["W2 [level 2]"],
                    "profile_diff": {},
                    "review_required": False,
                    "error": None,
                },
            ],
        }
        comp = compact_report(report)
        self.assertEqual(comp["warning_policy"], "no-new")
        self.assertEqual(comp["baseline_warnings"], ["W1 [level 3]"])
        self.assertEqual(comp["candidates"][0]["inherited_warnings"], ["W1 [level 3]"])
        self.assertEqual(comp["candidates"][0]["warnings_added"], [])
        self.assertEqual(comp["candidates"][1]["warnings_added"], ["W2 [level 2]"])
        toon = render_output(report, fmt="toon", full=False)
        self.assertIn("warning_policy: no-new", toon)
        self.assertIn("baseline_warnings: W1 [level 3]", toon)
        self.assertIn("inherited_warn: W1 [level 3]", toon)
        self.assertIn("new_warn: W2 [level 2]", toon)

    def test_review_alternative_toon_json_and_markdown(self):
        import tempfile
        from pathlib import Path
        from slicerx.engine import _save_report

        alt = {
            "name": "support-tree",
            "group": "support",
            "profile_diff": {"support_type": {"before": "normal(auto)", "after": "tree(auto)"}},
            "seconds": 750.0,
            "grams": 42.5,
            "support_grams": 10.0,
            "waste_grams": 0.0,
            "changes": 0,
            "sliced_3mf": "/tmp/run/support-tree/sliced.3mf",
            "vs_baseline": {"time_percent": 15.2, "material_percent": 12.4},
            "vs_winner": {"time_percent": 8.1, "material_percent": 6.5},
        }
        report = {**_sample_report(winner="layout-rotate"), "objective": "balanced", "review_alternative": alt}
        comp = compact_report(report)
        self.assertEqual(comp["review_alternative"]["name"], "support-tree")
        self.assertEqual(
            comp["review_alternative"]["profile_diff"],
            {"support_type": {"before": "normal(auto)", "after": "tree(auto)"}},
        )
        compact_json = json.loads(render_output(report, fmt="json", full=False))
        self.assertEqual(compact_json["review_alternative"]["name"], "support-tree")
        self.assertEqual(compact_json["review_alternative"]["vs_winner"], {"time_percent": 8.1, "material_percent": 6.5})

        toon = render_output(report, fmt="toon", full=False)
        alt_lines = [line for line in toon.splitlines() if line.startswith("review_alternative:")]
        self.assertEqual(len(alt_lines), 1)
        self.assertIn("support-tree", alt_lines[0])
        self.assertIn("support_type: normal(auto) -> tree(auto)", alt_lines[0])
        self.assertIn("time=15.2%", alt_lines[0])
        self.assertIn("export-candidate", alt_lines[0])

        # Verify compact_report omits review_alternative when None
        comp_none = compact_report({**_sample_report(), "review_alternative": None})
        self.assertNotIn("review_alternative", comp_none)

        # Verify report.md includes review_alternative summary
        with tempfile.TemporaryDirectory() as tmpdir:
            run_dir = Path(tmpdir)
            _save_report(run_dir, report)
            md = (run_dir / "report.md").read_text(encoding="utf-8")
            self.assertIn("Review alternative: support-tree (support)", md)
            self.assertIn("support_type: normal(auto) -> tree(auto)", md)
            self.assertIn("export-candidate", md)
