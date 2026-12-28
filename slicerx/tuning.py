"""Bounded second-stage search over layout, support and explicit review-only profile variations."""
from dataclasses import dataclass, field
import math
from .engine import Candidate, SliceError, select_winner, eligible_candidates
from .geometry import same_item_dimensions

SEARCH_MODES={"orientation","layout","supports","settings","full"}
ALLOWED_OVERRIDES={
    "print_sequence":{"by layer","by object"},
    "enable_support":{"1"},
    "support_type":{"normal(auto)","tree(auto)"},
    "sparse_infill_pattern":{"gyroid","rectilinear"},
    "flush_into_infill":{"1"},
    "flush_into_support":{"1"},
    "flush_multiplier":{"0.8"},
    "layer_height":{"0.24"},
    "brim_type":{"outer_only"},
    "brim_width":{"5"},
}
_AMS_NOTES={
    "ams-flush-support":"Flushes color transitions into support structures; inspect support removal in OrcaSlicer before printing.",
    "ams-flush-infill":"Flushes color transitions into sparse infill; may slightly show through thin/light outer walls — inspect in OrcaSlicer before printing.",
    "ams-flush-multiplier":"Reduces flush multiplier to 0.8x to cut purge waste; inspect dark-to-light color transitions in OrcaSlicer before printing.",
}


def ams_variant_note(name: str) -> str | None:
    return _AMS_NOTES.get(name)


def _flag_is_on(value) -> bool:
    if value is None or isinstance(value, bool):
        return bool(value)
    return str(value).strip().lower() in ("1", "true")


def _parse_flush_multiplier(value) -> float | None:
    if isinstance(value, list):
        if len(value) != 1:
            return None
        value = value[0]
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (ValueError, TypeError):
        return None
    return num if math.isfinite(num) else None
@dataclass(frozen=True)
class Variant:
    name:str
    group:str
    arrange:str="auto"
    overrides:dict=field(default_factory=dict)
    review_required:bool=False
    item_index:int|None=None
    orientation:str="original"

def plan_variants(base,search,budget,*,lock_z:bool=False,objective:str="balanced"):
    if search not in SEARCH_MODES:raise ValueError("Invalid search mode")
    if not isinstance(budget,int) or isinstance(budget,bool) or not 0<=budget<=32:raise ValueError("Invalid search budget")
    p=base.profile
    layout=[Variant("layout-rotate","layout",arrange="rotate")]
    if base.object_count>1:
        layout += [Variant("layout-sequential","layout",overrides={"print_sequence":"by object"},review_required=True)]
        if not lock_z:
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
    if p.get("layer_height") in ("0.2","0.20",0.2) and p.get("nozzle_diameter") in (["0.4"],["0.40"],[0.4]):
        settings.insert(0,Variant("layer-024","settings",overrides={"layer_height":"0.24"},review_required=True))
    ams=[]
    if base.changes>0 or base.waste_grams>0.1:
        if base.support_grams>0.5 and not _flag_is_on(p.get("flush_into_support")):
            ams.append(Variant("ams-flush-support","ams",overrides={"flush_into_support":"1"},review_required=True))
        if not _flag_is_on(p.get("flush_into_infill")):
            ams.append(Variant("ams-flush-infill","ams",overrides={"flush_into_infill":"1"},review_required=True))
        fm=_parse_flush_multiplier(p.get("flush_multiplier"))
        if fm is not None and fm>=0.95:
            ams.append(Variant("ams-flush-multiplier","ams",overrides={"flush_multiplier":"0.8"},review_required=True))
    norm_obj="low-waste" if objective in ("low-waste","waste") else objective
    prioritize_ams=bool(ams) and ((base.changes>0 and norm_obj=="low-waste") or base.waste_grams>10.0)
    if search=="orientation":return []
    if search=="layout":return layout[:budget]
    if search=="supports":return support[:budget]
    if search=="settings":return (ams+settings if prioritize_ams else settings+ams)[:budget]
    result=[]
    if prioritize_ams:
        if layout:
            result.append(layout[0])
        result.extend(ams)
        rem_layout=layout[1:]
        for i in range(max(len(rem_layout),len(support),len(settings))):
            for group in (rem_layout,support,settings):
                if i<len(group):result.append(group[i])
        return result[:budget]
    # Interleave to ensure no single family consumes the whole budget.
    for i in range(max(len(layout),len(support),len(settings),len(ams))):
        for group in (layout,support,settings,ams):
            if i<len(group):result.append(group[i])
    return result[:budget]

def _equal(a,b,key=None):
    if a==b:return True
    if key in {'nozzle_temperature','outer_wall_speed','inner_wall_speed','travel_speed','flush_multiplier'}:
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
    # and shifting colored volumes. Pair it with per-object mesh signatures
    # and principal covariance eigenvalues when available.
    return sorted((repr(o.get("mesh_signatures",[])),o["triangles"],float(o["shape_moment"]),o.get("principal_moments"))
                  for o in geometry["objects"])

def same_rigid_shape(a,b):
    sa,sb=_rigid_shapes(a),_rigid_shapes(b)
    if len(sa)!=len(sb):
        return False
    for x,y in zip(sa,sb):
        if x[:2]!=y[:2] or not math.isclose(x[2],y[2],rel_tol=1e-5,abs_tol=.005):
            return False
        if x[3] is not None and y[3] is not None:
            if len(x[3])!=3 or len(y[3])!=3 or not all(math.isclose(p,q,rel_tol=1e-4,abs_tol=0.01) for p,q in zip(x[3],y[3])):
                return False
    return True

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
        orientations=[variant.orientation if i==variant.item_index else "original" for i in range(len(base.geometry["objects"]))]
        if not same_item_dimensions(base.geometry,actual.geometry,orientations,allow_inplane_rotation=True):
            raise SliceError("Per-object rotation changed expected dimensions")

def adhesion_brim_variant(base, baseline_first_layer: dict | None = None) -> Variant | None:
    """Return the automatic adhesion-brim rescue variant when applicable."""
    from .adhesion import needs_adhesion_brim

    fl = getattr(base, "first_layer", None)
    if not isinstance(fl, dict) or fl.get("has_brim"):
        return None
    if fl.get("support_cradled") and not needs_adhesion_brim(fl, baseline_first_layer):
        return None
    p = base.profile or {}
    if str(p.get("brim_type")) == "outer_only" and _equal(p.get("brim_width"), "5"):
        return None
    return Variant(
        "adhesion-brim",
        "adhesion",
        overrides={"brim_type": "outer_only", "brim_width": "5"},
        review_required=True,
    )

def rank_candidates(
    candidates,
    objective,
    allow_warnings=False,
    allow_tradeoffs=False,
    *,
    warning_policy=None,
    no_supports: bool = False,
    max_time: float | None = None,
    max_waste: float | None = None,
    allow_adhesion_risk: bool = False,
):
    return select_winner(
        candidates, objective, allow_warnings, allow_tradeoffs,
        warning_policy=warning_policy, no_supports=no_supports, max_time=max_time, max_waste=max_waste,
        allow_adhesion_risk=allow_adhesion_risk,
    )

def pareto(
    candidates,
    allow_warnings=False,
    allow_tradeoffs=False,
    *,
    warning_policy=None,
    no_supports: bool = False,
    max_time: float | None = None,
    max_waste: float | None = None,
    allow_adhesion_risk: bool = False,
):
    valid = eligible_candidates(
        candidates, allow_warnings, allow_tradeoffs,
        warning_policy=warning_policy, no_supports=no_supports, max_time=max_time, max_waste=max_waste,
        allow_adhesion_risk=allow_adhesion_risk,
    )
    return [c.orientation for c in valid if not any(
        o.metrics.seconds<=c.metrics.seconds and o.metrics.grams<=c.metrics.grams and
        (o.metrics.seconds<c.metrics.seconds or o.metrics.grams<c.metrics.grams) for o in valid if o is not c)]
