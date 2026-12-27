import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from slicerx.engine import Candidate, Metrics, read_metrics, select_winner, build_command, optimize, SliceError

def artifact(path, time=100.0, weight=10.0, warnings=(), outside=False, skipped=False, changes=2):
    summary = {"time": time, "weight": weight, "filament_changes": changes,
        "filaments": [{"id":1, "weight":weight, "model":{"weight":6},
                       "support":{"weight":1}, "prime_tower":{"weight":1}, "flush":{"weight":2}}]}
    meta = '<config><header><header_item key="OrcaSlicer-Version" value="2.5.4"/></header><plate>'
    meta += '<metadata key="index" value="1"/><metadata key="outside" value="'+str(outside).lower()+'"/>'
    meta += '<object identify_id="1" name="test" skipped="'+str(skipped).lower()+'"/>'
    meta += '<filament id="1" used_g="10" />'
    meta += ''.join('<warning msg="'+w+'" level="3" />' for w in warnings)+'</plate></config>'
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("Metadata/slice_info.config", meta)
        z.writestr("Metadata/plate_1.statistics.json", json.dumps({"generator":"OrcaSlicer 2.5.4","units":{"time":"s","weight":"g"},"summary":summary}))
        z.writestr("Metadata/plate_1.gcode", "; actual gcode\nG1 X1 Y2\n")
        z.writestr("Metadata/project_settings.config", json.dumps({"printer_model":"Bambu Lab P1S","filament_type":["PETG"],"curr_bed_type":"Textured PEI Plate"}))
        z.writestr("3D/3dmodel.model", '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" unit="millimeter"><resources><object id="1" type="model"><mesh><vertices><vertex x="0" y="0" z="0"/><vertex x="1" y="0" z="0"/><vertex x="0" y="1" z="1"/></vertices><triangles><triangle v1="0" v2="1" v3="2"/></triangles></mesh></object></resources><build><item objectid="1"/></build></model>')

class MetricsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.p = Path(self.temp.name)
    def tearDown(self):
        self.temp.cleanup()
    def test_reads_real_output_fields(self):
        f=self.p/"sliced.3mf"; artifact(f)
        m=read_metrics(f)
        self.assertEqual((m.seconds,m.grams,m.flush_grams,m.tower_grams,m.support_grams,m.changes),(100,10,2,1,1,2))
        self.assertEqual(m.generator,"OrcaSlicer 2.5.4")
    def test_geometry_rejects_below_bed(self):
        f=self.p/"sliced.3mf"; artifact(f)
        from slicerx.geometry import inspect_geometry, GeometryError
        with zipfile.ZipFile(f) as z:
            entries={n:z.read(n) for n in z.namelist()}
        entries["3D/3dmodel.model"]=entries["3D/3dmodel.model"].replace(b'<item objectid="1"/>',b'<item objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 -1"/>')
        with zipfile.ZipFile(f,"w") as z:
            for k,v in entries.items(): z.writestr(k,v)
        with self.assertRaises(GeometryError): inspect_geometry(f)
    def test_layer_filament_mismatch_rejected(self):
        f=self.p/'sliced.3mf'; artifact(f)
        with zipfile.ZipFile(f) as z: entries={n:z.read(n) for n in z.namelist()}
        entries['Metadata/slice_info.config']=entries['Metadata/slice_info.config'].replace(b'</plate>',b'<layer_filament_lists><layer_filament_list filament_list="0 1" layer_ranges="0 10"/></layer_filament_lists></plate>')
        with zipfile.ZipFile(f,'w') as z:
            for k,v in entries.items(): z.writestr(k,v)
        with self.assertRaises(SliceError): read_metrics(f)
    def test_project_rotation_is_rigid_and_input_unchanged(self):
        from slicerx.geometry import rotate_project, inspect_geometry
        f=self.p/'sliced.3mf'; artifact(f); before=f.read_bytes(); g=self.p/'rotated.3mf'
        rotate_project(f,g,'x90')
        self.assertEqual(f.read_bytes(),before)
        with zipfile.ZipFile(g) as z:
            self.assertIn(b'transform=',z.read('3D/3dmodel.model'))
    def test_requires_gcode(self):
        f=self.p/"sliced.3mf"
        with zipfile.ZipFile(f,"w") as z: z.writestr("Metadata/plate_1.statistics.json","{}")
        with self.assertRaises(SliceError): read_metrics(f)
    def test_rejects_nonfinite(self):
        f=self.p/"sliced.3mf"; artifact(f,time=float("nan"))
        with self.assertRaises(SliceError): read_metrics(f)
    def test_rejects_outside_or_skipped(self):
        for kwargs in ({"outside":True},{"skipped":True}):
            f=self.p/"sliced.3mf"; artifact(f,**kwargs)
            with self.assertRaises(SliceError): read_metrics(f)
    def test_warning_is_not_implicit_approval(self):
        f=self.p/"sliced.3mf"; artifact(f,warnings=["bed_temperature_too_high_than_filament"])
        m=read_metrics(f); c=Candidate("original",str(f),m)
        self.assertIsNone(select_winner([c],"time",warning_policy="strict"))
        self.assertEqual(select_winner([c],"time"),c)
        self.assertEqual(select_winner([c],"time",allow_warnings=True),c)
        f2=self.p/"sliced2.3mf"; artifact(f2,time=80,warnings=["bed_temperature_too_high_than_filament","support_needed"])
        c2=Candidate("x90",str(f2),read_metrics(f2))
        self.assertEqual(select_winner([c,c2],"time"),c)
        self.assertEqual(select_winner([c,c2],"time",warning_policy="allow"),c2)
        self.assertEqual(select_winner([c,c2],"time",allow_warnings=True),c2)
    def test_warning_policy_no_new_strict_allow_in_optimize(self):
        source=self.p/"warn.3mf"; artifact(source,warnings=["W1"])
        def runner_same(args,cwd,timeout):
            artifact(cwd/"sliced.3mf",time=80 if cwd.name=="x90" else 100,warnings=["W1"])
            return 0,""
        r=optimize(source,self.p/"w-default",self.p/"fake.exe",["original","x90"],objective="time",runner=runner_same)
        self.assertEqual(r["warning_policy"],"no-new")
        self.assertEqual(r["baseline_warnings"],["W1 [level 3]"])
        self.assertEqual(r["winner"],"x90")
        self.assertEqual(r["candidates"][1]["inherited_warnings"],["W1 [level 3]"])
        self.assertEqual(r["candidates"][1]["warnings_added"],[])
        def runner_new(args,cwd,timeout):
            warns=["W1","W2"] if cwd.name=="x90" else ["W1"]
            artifact(cwd/"sliced.3mf",time=80 if cwd.name=="x90" else 100,warnings=warns)
            return 0,""
        r2=optimize(source,self.p/"w-new",self.p/"fake.exe",["original","x90"],objective="time",runner=runner_new)
        self.assertEqual(r2["winner"],"original")
        self.assertEqual(r2["candidates"][1]["inherited_warnings"],["W1 [level 3]"])
        self.assertEqual(r2["candidates"][1]["warnings_added"],["W2 [level 3]"])
        r3=optimize(source,self.p/"w-strict",self.p/"fake.exe",["original","x90"],objective="time",runner=runner_same,warning_policy="strict")
        self.assertIsNone(r3["winner"])
        r4=optimize(source,self.p/"w-allow",self.p/"fake.exe",["original","x90"],objective="time",runner=runner_new,warning_policy="allow")
        self.assertEqual(r4["winner"],"x90")
        with self.assertRaises(ValueError):
            optimize(source,self.p/"w-conflict",self.p/"fake.exe",["original"],allow_warnings=True,warning_policy="strict",runner=runner_same)
        with self.assertRaises(ValueError):
            optimize(source,self.p/"w-conflict2",self.p/"fake.exe",["original"],allow_warnings=True,warning_policy="no-new",runner=runner_same)
    def test_objectives_differ(self):
        a,b=self.p/"a.3mf",self.p/"b.3mf"; artifact(a,time=100,weight=10);artifact(b,time=80,weight=13)
        ca,cb=Candidate("original",str(a),read_metrics(a)),Candidate("x90",str(b),read_metrics(b))
        self.assertEqual(select_winner([ca,cb],"time"),cb)
        self.assertEqual(select_winner([ca,cb],"material"),ca)
    def test_command_does_not_send_to_printer(self):
        p=self.p; args=build_command(p/"orca.exe",p/"model.stl",p,"x90",p/"machine.json",p/"process.json",p/"filament.json")
        self.assertIn("--slice",args);self.assertIn("--export-statistics",args)
        self.assertEqual(args[args.index("--rotate-x")+1],"90")
        self.assertNotIn("--print",args); self.assertNotIn("--send",args)
        self.assertNotIn("--no-check",args)
        self.assertIn("--ensure-on-bed",args)
        self.assertLess(args.index("--rotate-x"),args.index("--ensure-on-bed"))
        self.assertLess(args.index("--ensure-on-bed"),args.index("--arrange"))
    def test_stl_requires_all_profiles(self):
        with self.assertRaises(ValueError): build_command(self.p/"orca.exe",self.p/"model.stl",self.p,"original",None,None,None)
    def test_optimize_never_overwrites_input_and_writes_report(self):
        source=self.p/"input.3mf"; artifact(source)
        before=source.read_bytes()
        def fake_runner(args,cwd,timeout):
            artifact(cwd/"sliced.3mf",time=80 if cwd.name=="x90" else 100)
            return 0,""
        report=optimize(source,self.p/"work",self.p/"fake.exe",["original","x90"],objective="time",runner=fake_runner)
        self.assertEqual(report["winner"],"x90")
        self.assertEqual(before,source.read_bytes())
        self.assertTrue((self.p/"work"/"best.3mf").is_file())
        self.assertTrue((self.p/"work"/"report.json").is_file())
        with self.assertRaises(FileExistsError): optimize(source,self.p/"work",self.p/"fake.exe",["original"],runner=fake_runner)
    def test_failed_candidate_not_winner(self):
        source=self.p/"input.3mf"; artifact(source)
        def fake_runner(args,cwd,timeout):
            if cwd.name=="x90":return 3221225477,"slicer crashed"
            artifact(cwd/"sliced.3mf");return 0,""
        r=optimize(source,self.p/"work",self.p/"fake.exe",["original","x90"],runner=fake_runner)
        self.assertEqual(r["winner"],"original")
        self.assertIsNotNone(r["candidates"][1]["error"])

    def test_review_alternative_selection_and_gating(self):
        from slicerx.engine import select_review_alternative
        source = self.p / "rev.3mf"
        artifact(source, time=100.0, weight=10.0)
        # Update source settings so support-tree produces a clear profile_diff
        with zipfile.ZipFile(source) as z:
            entries = {n: z.read(n) for n in z.namelist()}
        cfg = json.loads(entries["Metadata/project_settings.config"])
        cfg.update({"enable_support": "1", "support_type": "normal(auto)"})
        entries["Metadata/project_settings.config"] = json.dumps(cfg).encode("utf-8")
        with zipfile.ZipFile(source, "w") as z:
            for k, v in entries.items():
                z.writestr(k, v)

        def write_cand(cwd, *, time=100.0, weight=10.0, support_type="normal(auto)", warnings=()):
            artifact(cwd / "sliced.3mf", time=time, weight=weight, warnings=warnings)
            with zipfile.ZipFile(cwd / "sliced.3mf") as z:
                c_entries = {n: z.read(n) for n in z.namelist()}
            c_cfg = json.loads(c_entries["Metadata/project_settings.config"])
            c_cfg.update({"enable_support": "1", "support_type": support_type})
            c_entries["Metadata/project_settings.config"] = json.dumps(c_cfg).encode("utf-8")
            with zipfile.ZipFile(cwd / "sliced.3mf", "w") as z:
                for k, v in c_entries.items():
                    z.writestr(k, v)

        def runner_better(args, cwd, timeout):
            if cwd.name == "original":
                write_cand(cwd, time=100.0, weight=10.0)
            elif cwd.name == "layout-rotate":
                write_cand(cwd, time=90.0, weight=9.5)
            elif cwd.name == "support-tree":
                write_cand(cwd, time=75.0, weight=8.0, support_type="tree(auto)")
            else:
                write_cand(cwd, time=110.0, weight=11.0, support_type="normal(auto)")
            return 0, ""

        r = optimize(source, self.p / "rev-out", self.p / "fake.exe", ["original"],
                     search="full", budget=3, objective="balanced", allow_tradeoffs=False, runner=runner_better)
        self.assertEqual(r["winner"], "layout-rotate")
        alt = r["review_alternative"]
        self.assertIsNotNone(alt)
        self.assertEqual(alt["name"], "support-tree")
        self.assertEqual(alt["group"], "support")
        self.assertEqual(alt["profile_diff"]["support_type"], {"before": "normal(auto)", "after": "tree(auto)"})
        self.assertEqual(alt["seconds"], 75.0)
        self.assertEqual(alt["grams"], 8.0)
        self.assertEqual(alt["support_grams"], 1.0)
        self.assertEqual(alt["waste_grams"], 3.0)
        self.assertEqual(alt["changes"], 2)
        self.assertTrue(alt["sliced_3mf"].endswith("support-tree\\sliced.3mf") or alt["sliced_3mf"].endswith("support-tree/sliced.3mf"))
        self.assertEqual(alt["vs_baseline"], {"time_percent": 25.0, "material_percent": 20.0})
        self.assertEqual(alt["vs_winner"], {"time_percent": round(100 * (90.0 - 75.0) / 90.0, 2),
                                            "material_percent": round(100 * (9.5 - 8.0) / 9.5, 2)})

        # Same data with allow_tradeoffs=True -> review_alternative is None
        r_trade = optimize(source, self.p / "rev-trade", self.p / "fake.exe", ["original"],
                           search="full", budget=3, objective="balanced", allow_tradeoffs=True, runner=runner_better)
        self.assertEqual(r_trade["winner"], "support-tree")
        self.assertIsNone(r_trade["review_alternative"])

        # review: yes candidate NOT strictly better than winner -> None
        def runner_worse(args, cwd, timeout):
            if cwd.name == "original":
                write_cand(cwd, time=100.0, weight=10.0)
            elif cwd.name == "layout-rotate":
                write_cand(cwd, time=70.0, weight=7.0)
            elif cwd.name == "support-tree":
                write_cand(cwd, time=80.0, weight=8.0, support_type="tree(auto)")
            else:
                write_cand(cwd, time=110.0, weight=11.0)
            return 0, ""

        r_worse = optimize(source, self.p / "rev-worse", self.p / "fake.exe", ["original"],
                           search="full", budget=3, objective="balanced", allow_tradeoffs=False, runner=runner_worse)
        self.assertEqual(r_worse["winner"], "layout-rotate")
        self.assertIsNone(r_worse["review_alternative"])

        # review: yes candidate adds a new warning under warning_policy="no-new" -> None
        def runner_warn(args, cwd, timeout):
            if cwd.name == "original":
                write_cand(cwd, time=100.0, weight=10.0)
            elif cwd.name == "layout-rotate":
                write_cand(cwd, time=90.0, weight=9.5)
            elif cwd.name == "support-tree":
                write_cand(cwd, time=60.0, weight=7.0, support_type="tree(auto)", warnings=("new_warn",))
            else:
                write_cand(cwd, time=110.0, weight=11.0)
            return 0, ""

        r_warn = optimize(source, self.p / "rev-warn", self.p / "fake.exe", ["original"],
                          search="full", budget=3, objective="balanced", allow_tradeoffs=False,
                          warning_policy="no-new", runner=runner_warn)
        self.assertEqual(r_warn["winner"], "layout-rotate")
        self.assertIsNone(r_warn["review_alternative"])

        # Direct helper sanity: tie returns None
        orig = Candidate("original", str(source), read_metrics(source))
        same_review = Candidate("support-tree", str(source), read_metrics(source), group="support", review_required=True)
        self.assertIsNone(select_review_alternative([orig, same_review], orig, "balanced", allow_tradeoffs=False))

if __name__=="__main__":unittest.main()
