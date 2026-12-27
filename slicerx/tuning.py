"""Bounded second-stage search over layout, support and explicit review-only profile variations."""
from dataclasses import dataclass, field
import math
from .engine import Candidate, SliceError, select_winner, eligible_candidates

SEARCH_MODES={"orientation","layout","supports","settings","full"}
ALLOWED_OVERRIDES={
    "print_sequence":{"by layer","by object"},
    "enable_support":{"1"},
    "support_type":{"normal(auto)","tree(auto)"},
    "sparse_infill_pattern":{"gyroid","rectilinear"},
    "flush_into_infill":{"1"},
    "layer_height":{"0.24"},
}
@dataclass(frozen=True)
class Variant:
    name:str
    group:str
    arrange:str="auto"
    overrides:dict=field(default_factory=dict)
    review_required:bool=False
    item_index:int|None=None
    orientation:str="original"

def plan_variants(base,search,budget):
    if search not in SEARCH_MODES:raise ValueError("Invalid search mode")
    if not isinstance(budget,int) or isinstance(budget,bool) or not 0<=budget<=32:raise ValueError("Invalid search budget")
    p=base.profile
    layout=[Variant("layout-rotate","layout",arrange="rotate")]
    if base.object_count>1:
        layout += [Variant("layout-sequential","layout",overrides={"print_sequence":"by object"},review_required=True)]
        for idx in range(min(2,base.object_count)):
            for o in ("x90","y90"):
                layout.append(Variant(f"item{idx+1}-{o}","layout",item_index=idx,orientation=o))
    support=[]
    for support_type,suffix in (("tree(auto)","tree"),("normal(auto)","normal")):
        opts={"enable_support":"1","support_type":support_type}
        if any(str(p.get(k))!=v for k,v in opts.items()):
            support.append(Variant("support-"+suffix,"support",overrides=opts,review_required=True))
    settings=[]
    for value in ("gyroid","rectilinear"):
        if p.get("sparse_infill_pattern")!=value:
            settings.append(Variant("infill-"+value,"settings",overrides={"sparse_infill_pattern":value},review_required=True))
    if len(base.filament_ids)>1 and p.get("flush_into_infill")!="1":
        settings.insert(0,Variant("flush-infill","settings",overrides={"flush_into_infill":"1"},review_required=True))
    if p.get("layer_height") in ("0.2","0.20",0.2) and p.get("nozzle_diameter") in (["0.4"],["0.40"],[0.4]):
        settings.insert(0,Variant("layer-024","settings",overrides={"layer_height":"0.24"},review_required=True))
    groups={"layout":layout,"supports":support,"settings":settings}
    if search=="orientation":return []
    if search!="full":return groups[search][:budget]
    # Interleave to ensure no single family consumes the whole budget.
    result=[]
    for i in range(max(map(len,groups.values()),default=0)):
        for group in (layout,support,settings):
            if i<len(group):result.append(group[i])
    return result[:budget]

def _equal(a,b,key=None):
    if a==b:return True
    if key in {'nozzle_temperature','outer_wall_speed','inner_wall_speed','travel_speed'}:
        # Orca expands scalar/uniform settings across installed flow variants.
        # Allow identical repetitions only; never equate a different value.
        aa=a if isinstance(a,list) else [a];bb=b if isinstance(b,list) else [b]
        if aa and bb and all(_equal(x,aa[0]) for x in aa+bb):return True
    if isinstance(a,list) or isinstance(b,list):return False
    try:return math.isclose(float(a),float(b),rel_tol=0,abs_tol=1e-8)
    except (ValueError,TypeError):return str(a)==str(b)

def validate_overrides(overrides):
    if any(k not in ALLOWED_OVERRIDES or str(v) not in ALLOWED_OVERRIDES[k] for k,v in overrides.items()):
        raise ValueError("Unsupported profile override")

def _rigid_shapes(geometry):
    # Shape moment is the mean squared vertex distance from each object's
    # centroid, invariant to rigid placement/rotation but sensitive to scaling
    # and shifting colored volumes. Pair it with per-object mesh signatures.
    return sorted((repr(o.get("mesh_signatures",[])),o["triangles"],float(o["shape_moment"]))
                  for o in geometry["objects"])

def same_rigid_shape(a,b):
    sa,sb=_rigid_shapes(a),_rigid_shapes(b)
    return len(sa)==len(sb) and all(x[:2]==y[:2] and math.isclose(x[2],y[2],rel_tol=1e-5,abs_tol=.005) for x,y in zip(sa,sb))

def validate_variant(base,actual,variant):
    validate_overrides(variant.overrides)
    if (actual.object_count,actual.filament_ids,actual.generator,actual.geometry["mesh_signatures"])!=(base.object_count,base.filament_ids,base.generator,base.geometry["mesh_signatures"]):
        raise SliceError("Tuning changed object count, filament usage, mesh/paint signature or engine")
    if not same_rigid_shape(base.geometry,actual.geometry):
        raise SliceError("Tuning changed rigid object shape")
    for k in set(base.profile)|set(actual.profile):
        expected=variant.overrides.get(k,base.profile.get(k))
        if not _equal(actual.profile.get(k),expected,k):
            raise SliceError(f"Unexpected effective setting {k}: wanted {expected!r}, got {actual.profile.get(k)!r}")
    # Layout's in-plane rotation may swap or expand XY AABBs; Z must remain fixed.
    if variant.item_index is None:
        a=sorted(o["bounds_mm"][5]-o["bounds_mm"][2] for o in base.geometry["objects"])
        b=sorted(o["bounds_mm"][5]-o["bounds_mm"][2] for o in actual.geometry["objects"])
        if any(abs(x-y)>.05 for x,y in zip(a,b)):raise SliceError("Placement changed object Z dimension")
    else:
        expected=[]
        for i,o in enumerate(base.geometry["objects"]):
            d=[o["bounds_mm"][3+k]-o["bounds_mm"][k] for k in range(3)]
            if i==variant.item_index:
                permutation=(0,2,1) if variant.orientation in ("x90","x-90") else (2,1,0) if variant.orientation in ("y90","y-90") else (0,1,2)
                d=[d[k] for k in permutation]
            expected.append(tuple(round(x,3) for x in d))
        actual_d=[tuple(round(o["bounds_mm"][3+k]-o["bounds_mm"][k],3) for k in range(3)) for o in actual.geometry["objects"]]
        if len(expected)!=len(actual_d) or any(abs(x-y)>.05 for a,b in zip(sorted(expected),sorted(actual_d)) for x,y in zip(a,b)):
            raise SliceError("Per-object rotation changed expected dimensions")

def rank_candidates(candidates,objective,allow_warnings,allow_tradeoffs):
    return select_winner(candidates,objective,allow_warnings,allow_tradeoffs)

def pareto(candidates,allow_warnings,allow_tradeoffs):
    valid=eligible_candidates(candidates,allow_warnings,allow_tradeoffs)
    return [c.orientation for c in valid if not any(
        o.metrics.seconds<=c.metrics.seconds and o.metrics.grams<=c.metrics.grams and
        (o.metrics.seconds<c.metrics.seconds or o.metrics.grams<c.metrics.grams) for o in valid if o is not c)]
