import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from slicerx.tuning import Variant, plan_variants, validate_variant, rank_candidates
from slicerx.engine import Candidate, Metrics, SliceError

def m(**kwargs):
    profile={"printer_model":"P1S","nozzle_diameter":["0.4"],"layer_height":"0.2","enable_support":"1","support_type":"normal(auto)","wall_loops":"2","sparse_infill_density":"15%","sparse_infill_pattern":"grid","print_sequence":"by layer","flush_into_infill":"0"}
    profile.update(kwargs.pop("profile",{}))
    geometry={"objects":[{"bounds_mm":[0,0,0,20,10,5],"triangles":12,"shape_moment":42.0,"mesh_signatures":[[8,12,"abc"]]}],"mesh_signatures":[[8,12,"abc"]]}
    return Metrics(seconds=kwargs.pop("seconds",100),grams=kwargs.pop("grams",10),model_grams=6,support_grams=1,tower_grams=1,flush_grams=2,changes=3,warnings=(),generator="Orca 2.5.4",object_count=1,filament_ids=(1,2),profile=profile,geometry=geometry,**kwargs)

class VariantTests(unittest.TestCase):
    def test_plan_is_bounded_and_contains_all_groups(self):
        plan=plan_variants(m(),"full",18)
        self.assertLessEqual(len(plan),18)
        self.assertTrue({"layout","support","settings"}.issubset({v.group for v in plan}))
        self.assertTrue(all(v.overrides.get("enable_support")!="0" for v in plan))
        self.assertEqual(len({v.name for v in plan}),len(plan))
    def test_plan_does_not_change_wall_or_density(self):
        for v in plan_variants(m(),"full",18):
            self.assertNotIn("wall_loops",v.overrides)
            self.assertNotIn("sparse_infill_density",v.overrides)
    def test_override_must_actually_apply(self):
        with self.assertRaises(SliceError):
            validate_variant(m(),m(),Variant("tree","support",overrides={"support_type":"tree(auto)"}))
    def test_unrelated_profile_change_rejected(self):
        with self.assertRaises(SliceError):
            validate_variant(m(),m(profile={"support_type":"tree(auto)","wall_loops":"1"}),Variant("tree","support",overrides={"support_type":"tree(auto)"}))
    def test_identical_nozzle_temperature_variant_expansion_is_equivalent(self):
        a=m(profile={'nozzle_temperature':['255']})
        b=m(profile={'nozzle_temperature':['255','255'],'support_type':'tree(auto)'})
        validate_variant(a,b,Variant('tree','support',overrides={'support_type':'tree(auto)'}))
        with self.assertRaises(SliceError):validate_variant(a,m(profile={'nozzle_temperature':['255','265'],'support_type':'tree(auto)'}),Variant('tree','support',overrides={'support_type':'tree(auto)'}))
    def test_allowed_profile_override_checked(self):
        validate_variant(m(),m(profile={"support_type":"tree(auto)"}),Variant("tree","support",overrides={"support_type":"tree(auto)"}))
    def test_quality_tradeoff_not_ranked_by_default(self):
        a=Candidate("original","a",m())
        b=Candidate("fast","b",m(seconds=10,grams=2),review_required=True)
        self.assertEqual(rank_candidates([a,b],"balanced",False,False),a)
        self.assertEqual(rank_candidates([a,b],"balanced",False,True),b)
    def test_new_warning_is_not_ranked_even_in_analysis(self):
        a=Candidate('original','a',m())
        b=Candidate('fast','b',m(seconds=10,grams=2))
        object.__setattr__(a.metrics,'warnings',('bed_temperature_too_high_than_filament [level 3]',))
        object.__setattr__(b.metrics,'warnings',('support_needed [level 2]',))
        self.assertEqual(rank_candidates([a,b],'balanced',False,True,warning_policy='no-new'),a)
        self.assertIsNone(rank_candidates([a,b],'balanced',False,True,warning_policy='strict'))
        self.assertEqual(rank_candidates([a,b],'balanced',True,True),b)
        self.assertEqual(rank_candidates([a,b],'balanced',False,True,warning_policy='allow'),b)
    def test_multi_object_plan_contains_per_object_rotations(self):
        base=m();object.__setattr__(base,'object_count',2)
        plan=plan_variants(base,'layout',8)
        self.assertTrue(any(v.item_index==1 for v in plan))
        self.assertTrue(any(v.overrides.get('print_sequence')=='by object' for v in plan))
    def test_layout_change_does_not_allow_geometry_distortion(self):
        a=m(); b=m()
        b.geometry["objects"][0]["shape_moment"]=99
        with self.assertRaises(SliceError):validate_variant(a,b,Variant("rotate","layout",arrange="rotate"))
    def test_color_slot_change_rejected(self):
        a=m(); b=m()
        object.__setattr__(b,"filament_ids",(1,))
        with self.assertRaises(SliceError):validate_variant(a,b,Variant("keep","layout",arrange="keep"))
