import json, tempfile, unittest, zipfile
from pathlib import Path
from slicerx.engine import optimize
from test_engine import artifact

CONFIG = 'Metadata/project_settings.config'

def create(path, *, relative='1', reset='', flavor='marlin'):
    artifact(path)
    with zipfile.ZipFile(path) as z:
        entries = {n:z.read(n) for n in z.namelist()}
    cfg = json.loads(entries[CONFIG]); cfg.update({'filament_colour':['#000000'], 'filament_settings_id':['PETG'], 'use_relative_e_distances':relative, 'gcode_flavor':flavor, 'before_layer_change_gcode':reset, 'layer_change_gcode':'; layer progress\nM73 L1', 'enable_support':'1', 'different_settings_to_system':['','','']})
    entries[CONFIG] = json.dumps(cfg).encode()
    with zipfile.ZipFile(path,'w') as z:
        for k,v in entries.items(): z.writestr(k,v)
    return cfg

def cfg(path):
    with zipfile.ZipFile(path) as z: return json.loads(z.read(CONFIG))

class RoundtripTests(unittest.TestCase):
    def test_project_input_preserves_support_and_repairs_relative_reset_before_slice(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d); source=p/'input.3mf'; original=create(source); before=source.read_bytes()
            def runner(args,work,timeout):
                input_path=Path(args[-1]); c=cfg(input_path)
                self.assertEqual(c['before_layer_change_gcode'],'G92 E0')
                self.assertEqual(c['layer_change_gcode'],original['layer_change_gcode'])
                self.assertIn('enable_support',c['different_settings_to_system'][0].split(';'))
                self.assertIn('before_layer_change_gcode',c['different_settings_to_system'][-1].split(';'))
                self.assertEqual(c['enable_support'],'1')
                with zipfile.ZipFile(input_path) as z: self.assertNotIn('Metadata/plate_1.gcode',z.namelist())
                create(work/'sliced.3mf',reset='G92 E0'); return 0,''
            result=optimize(source,p/'result',p/'fake.exe',['original'],runner=runner)
            self.assertEqual(result['winner'],'original');self.assertEqual(source.read_bytes(),before)
            self.assertIn('enable_support',cfg(p/'result/best.3mf')['different_settings_to_system'][0].split(';'))

    def test_winner_exports_editable_project_without_stale_slice(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d); source=p/'input.3mf';create(source,reset='G92 E0')
            def runner(args,work,timeout):
                create(work/'sliced.3mf',reset='G92 E0');return 0,''
            r=optimize(source,p/'result',p/'fake.exe',['original'],runner=runner)
            sliced=Path(r['best_3mf']);editable=Path(r['best_project_3mf'])
            self.assertEqual(cfg(sliced),cfg(editable))
            with zipfile.ZipFile(sliced) as z,zipfile.ZipFile(editable) as e:
                self.assertIn('Metadata/plate_1.gcode',z.namelist())
                self.assertNotIn('Metadata/plate_1.gcode',e.namelist())
                self.assertNotIn('Metadata/slice_info.config',e.namelist())
                self.assertEqual(z.read('3D/3dmodel.model'),e.read('3D/3dmodel.model'))

    def test_absolute_mode_never_adds_reset(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);source=p/'input.3mf';create(source,relative='0')
            def runner(args,work,timeout):
                self.assertEqual(cfg(Path(args[-1]))['before_layer_change_gcode'],'')
                create(work/'sliced.3mf',relative='0'); return 0,''
            self.assertEqual(optimize(source,p/'result',p/'fake.exe',['original'],runner=runner)['winner'],'original')

    def test_existing_reset_is_preserved(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);source=p/'input.3mf';create(source,reset='; custom\nG92 E0 ; reset')
            def runner(args,work,timeout):
                self.assertEqual(cfg(Path(args[-1]))['before_layer_change_gcode'],'; custom\nG92 E0 ; reset')
                create(work/'sliced.3mf',reset='; custom\nG92 E0 ; reset'); return 0,''
            self.assertEqual(optimize(source,p/'result',p/'fake.exe',['original'],runner=runner)['winner'],'original')

    def test_profile_drift_on_first_import_is_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);source=p/'input.3mf';create(source,reset='G92 E0')
            def runner(args,work,timeout):
                target=work/'sliced.3mf';create(target,reset='G92 E0')
                with zipfile.ZipFile(target) as z:entries={n:z.read(n) for n in z.namelist()}
                c=json.loads(entries[CONFIG]);c['enable_support']='0';entries[CONFIG]=json.dumps(c).encode()
                with zipfile.ZipFile(target,'w') as z:
                    for n,v in entries.items():z.writestr(n,v)
                return 0,''
            report=optimize(source,p/'result',p/'fake.exe',['original'],runner=runner)
            self.assertIsNone(report['winner']);self.assertIn('enable_support',report['candidates'][0]['error'])

    def test_crlf_existing_reset_is_not_duplicated(self):
        from slicerx.project import normalized_config
        c={'use_relative_e_distances':'1','gcode_flavor':'marlin','before_layer_change_gcode':'G92 E0\r\n; next'}
        result,added=normalized_config(c)
        self.assertFalse(added);self.assertEqual(result,c)

    def test_lowercase_reset_fails_instead_of_silently_duping(self):
        from slicerx.project import normalized_config
        c={'use_relative_e_distances':'1','gcode_flavor':'marlin','before_layer_change_gcode':'g92 e0\r\n; next'}
        with self.assertRaises(ValueError):normalized_config(c)

    def test_uniform_motion_variant_expansion_is_equivalent(self):
        from slicerx.tuning import _equal
        for key in ('outer_wall_speed','inner_wall_speed','travel_speed'):
            self.assertTrue(_equal('200',['200','200'],key))
            self.assertFalse(_equal('200',['200','201'],key))
        self.assertFalse(_equal('200',['200','200'],'wall_loops'))

    def test_project_with_external_postprocessing_is_refused_before_engine(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);source=p/'input.3mf';create(source,reset='G92 E0')
            with zipfile.ZipFile(source) as z:entries={n:z.read(n) for n in z.namelist()}
            c=json.loads(entries[CONFIG]);c['post_process']=['custom-script'];entries[CONFIG]=json.dumps(c).encode()
            with zipfile.ZipFile(source,'w') as z:
                for n,v in entries.items():z.writestr(n,v)
            with self.assertRaisesRegex(ValueError,'post.process'):
                optimize(source,p/'result',p/'fake.exe',['original'],runner=lambda *_:self.fail('Engine must not run'))

    def test_stl_profile_with_external_postprocessing_is_refused_before_engine(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);source=p/'input.stl';source.write_bytes(b'fake');profiles=[p/f'{x}.json' for x in ('machine','process','filament')]
            for f in profiles:f.write_text('{}')
            profiles[1].write_text(json.dumps({'post_process':['custom-script']}))
            with self.assertRaisesRegex(ValueError,'post.process'):
                optimize(source,p/'result',p/'fake.exe',['original'],machine=profiles[0],process=profiles[1],filament=profiles[2],runner=lambda *_:self.fail('Engine must not run'))

    def test_native_stl_slice_with_missing_reset_is_resliced_not_patched(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);source=p/'input.stl';source.write_bytes(b'fake'); profiles=[p/f'{x}.json' for x in ('machine','process','filament')]
            for f in profiles:f.write_text('{}')
            calls=[]
            def runner(args,work,timeout):
                calls.append(args[-1]); target=work/'sliced.3mf'
                if len(calls)==1: create(target)
                else:
                    self.assertEqual(cfg(Path(args[-1]))['before_layer_change_gcode'],'G92 E0');create(target,reset='G92 E0')
                return 0,''
            result=optimize(source,p/'result',p/'fake.exe',['original'],machine=profiles[0],process=profiles[1],filament=profiles[2],runner=runner)
            self.assertEqual(len(calls),2);self.assertEqual(result['winner'],'original')
            self.assertEqual(cfg(p/'result/best.3mf')['before_layer_change_gcode'],'G92 E0')

    def test_bambu_sentinel_keys_outside_diff_list_are_not_promoted(self):
        from slicerx.project import normalized_config
        bambu_cfg = {
            'filament_colour': ['#F4EE2A', '#FFFFFF', '#000000', '#8E9089'],
            'use_relative_e_distances': '1',
            'gcode_flavor': 'marlin',
            'before_layer_change_gcode': '',
            'layer_change_gcode': 'M73 L1',
            'enable_support': '1',
            'sparse_infill_density': '5%',
            'raft_first_layer_expansion': '-1',
            'prime_tower_lift_height': '-1',
            'tree_support_wall_count': '-1',
            'filament_ramming_volumetric_speed': ['-1', '-1', '-1', '-1'],
            'ensure_vertical_shell_thickness': 'enabled',
            'different_settings_to_system': ['enable_support;skeleton_infill_density', '', '', '', '', ''],
        }
        result, reset_added = normalized_config(bambu_cfg)
        self.assertTrue(reset_added)
        self.assertEqual(result['before_layer_change_gcode'], 'G92 E0')
        diffs = result['different_settings_to_system']
        self.assertEqual(len(diffs), 6)
        slots = [set(s.split(';')) - {''} for s in diffs]
        for sentinel in (
            'raft_first_layer_expansion',
            'prime_tower_lift_height',
            'tree_support_wall_count',
            'filament_ramming_volumetric_speed',
            'ensure_vertical_shell_thickness',
        ):
            for slot in slots:
                self.assertNotIn(sentinel, slot)
        self.assertIn('skeleton_infill_density', slots[0])
        self.assertIn('enable_support', slots[0])
        self.assertIn('sparse_infill_density', slots[0])
        self.assertNotIn('enable_support', slots[-1])
        self.assertNotIn('sparse_infill_density', slots[-1])
        for fil_slot in slots[1:5]:
            self.assertIn('filament_colour', fil_slot)
        self.assertIn('before_layer_change_gcode', slots[-1])
        self.assertNotIn('before_layer_change_gcode', slots[0])

if __name__=='__main__':unittest.main()
