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
    "sparse_infill_pattern":{"gyroid","rectilinear","cubic","lightning","grid"},
    "sparse_infill_density":{"10%","25%"},
    "wall_loops":{"3","4"},
    "flush_into_infill":{"1"},
    "flush_into_support":{"1"},
    "flush_multiplier":{"0.8"},
    "prime_tower_width":{"20"},
    "prime_tower_brim_width":{"0"},
    "wipe_tower_wall_type":{"rectangle"},
    "layer_height":{"0.24"},
    "brim_type":{"outer_only"},
    "brim_width":{"5"},
}
_VARIANT_NOTES={
    "ams-flush-support":"Flushes color transitions into support structures; inspect support removal in OrcaSlicer before printing.",
    "ams-flush-infill":"Flushes color transitions into sparse infill; may slightly show through thin/light outer walls — inspect in OrcaSlicer before printing.",
    "ams-flush-multiplier":"Reduces flush multiplier to 0.8x to cut purge waste; inspect dark-to-light color transitions in OrcaSlicer before printing.",
    "ams-tower-compact":"Compacts the prime tower (20mm rectangular wall, reduced brim) to cut tower filament; tall narrow towers carry higher tip-over risk — inspect stability in OrcaSlicer before printing.",
    "infill-light":"Switches to lighter infill (lightning or 10% density) to reduce print time and filament; lowers internal structural stiffness — suitable for non-load-bearing parts.",
    "strong-walls":"Increases outer perimeter walls to 4 loops for higher flexural/tensile strength; increases print time and filament usage.",
    "strong-infill":"Switches to 25% gyroid infill for stronger isotropic 3D load resistance; increases print time and filament usage.",
}
_AMS_NOTES={k:v for k,v in _VARIANT_NOTES.items() if k.startswith("ams-")}


def ams_variant_note(name: str) -> str | None:
    return _AMS_NOTES.get(name)


def variant_note(name: str, combo_sources: tuple[str, ...] | list[str] | None = None, *, plate_count: int | None = None) -> str | None:
    if name == "multi-plate-split":
        n = plate_count if (isinstance(plate_count, int) and plate_count >= 2) else 2
        return (
            f"Splits objects across {n} build plates to eliminate cross-part filament changes; "
            "requires plate swap between prints."
        )
    if combo_sources:
        parts = [f"Auto-combined {' + '.join(combo_sources)}."]
        for src in combo_sources:
            src_note = _VARIANT_NOTES.get(src)
            if src_note:
                parts.append(src_note)
        return " ".join(parts)
    return _VARIANT_NOTES.get(name)


def _flag_is_on(value) -> bool:
    if value is None or isinstance(value, bool):
        return bool(value)
    return str(value).strip().lower() in ("1", "true")


def _parse_float(value) -> float | None:
    if isinstance(value, list):
        if len(value) != 1:
            return None
        value = value[0]
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(str(value).strip())
    except (ValueError, TypeError):
        return None
    return num if math.isfinite(num) else None


def _parse_percent(value) -> float | None:
    if isinstance(value, list):
        if len(value) != 1:
            return None
        value = value[0]
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if text.endswith("%"):
        text = text[:-1].strip()
    try:
        num = float(text)
    except (ValueError, TypeError):
        return None
    return num if math.isfinite(num) else None


def _parse_flush_multiplier(value) -> float | None:
    return _parse_float(value)
@dataclass(frozen=True)
class Variant:
    name:str
    group:str
    arrange:str="auto"
    overrides:dict=field(default_factory=dict)
    review_required:bool=False
    item_index:int|None=None
    orientation:str="original"
    combo_sources:tuple[str,...]|None=None
    item_orientations:tuple[str,...]|None=None
    plate_groups:tuple[tuple[int,...],...]|None=None

def plan_variants(
    base,
    search,
    budget,
    *,
    lock_z:bool=False,
    objective:str="balanced",
    item_rankings:list[dict]|None=None,
    multi_plate_plan:dict|None=None,
):
    if search not in SEARCH_MODES:raise ValueError("Invalid search mode")
    if not isinstance(budget,int) or isinstance(budget,bool) or not 0<=budget<=32:raise ValueError("Invalid search budget")
    p=base.profile
    norm_obj={
        "time":"fast",
        "material":"cheap",
        "waste":"low-waste",
        "strength":"strong",
    }.get(objective,objective)
    plate_variant=None
    if multi_plate_plan is not None and search in ("layout","full"):
        pg=multi_plate_plan.get("plate_groups")
        if isinstance(pg,list) and len(pg)>=2:
            plate_variant=Variant(
                "multi-plate-split",
                "plate",
                arrange="keep",
                overrides={},
                review_required=True,
                plate_groups=tuple(tuple(int(i) for i in g) for g in pg),
            )
    items_best_variant=None
    layout=[Variant("layout-rotate","layout",arrange="rotate")]
    if base.object_count>1:
        if not lock_z and item_rankings and len(item_rankings)==base.object_count:
            improved=[r for r in item_rankings if r.get("best_orientation","original")!="original" and float(r.get("score_gain",0.0))>1e-4]
            if len(improved)>=2:
                best_tuple=tuple(str(r["best_orientation"]) for r in item_rankings)
                items_best_variant=Variant(
                    "items-best-orient",
                    "layout",
                    arrange="auto",
                    item_orientations=best_tuple,
                )
                layout.insert(0,items_best_variant)
            for r in sorted(improved,key=lambda x:(-float(x.get("score_gain",0.0)),int(x["item_index"])))[:2]:
                idx=int(r["item_index"])
                best_o=str(r["best_orientation"])
                layout.append(Variant(f"item{idx+1}-{best_o}","layout",item_index=idx,orientation=best_o))
        elif not lock_z:
            for idx in range(min(2,base.object_count)):
                for o in ("x90","y90"):
                    layout.append(Variant(f"item{idx+1}-{o}","layout",item_index=idx,orientation=o))
        layout.append(Variant("layout-sequential","layout",overrides={"print_sequence":"by object"},review_required=True))
    support=[]
    for support_type,suffix in (("tree(auto)","tree"),("normal(auto)","normal")):
        opts={"enable_support":"1","support_type":support_type}
        if any(str(p.get(k))!=v for k,v in opts.items()):
            support.append(Variant("support-"+suffix,"support",overrides=opts,review_required=True))
    walls=[]
    infill=[]
    settings=[]
    if norm_obj=="strong":
        cur_walls=_parse_float(p.get("wall_loops"))
        if cur_walls is None or cur_walls<4.0:
            walls.append(Variant("strong-walls","walls",overrides={"wall_loops":"4"},review_required=True))
        cur_pat=str(p.get("sparse_infill_pattern") or "").strip().lower()
        cur_dens=_parse_percent(p.get("sparse_infill_density"))
        si_opts={}
        if cur_pat!="gyroid":
            si_opts["sparse_infill_pattern"]="gyroid"
        if cur_dens is None or cur_dens<25.0:
            si_opts["sparse_infill_density"]="25%"
        if si_opts:
            infill.append(Variant("strong-infill","infill",overrides=si_opts,review_required=True))
    else:
        net_model_grams=base.grams-base.support_grams-base.waste_grams
        if norm_obj in ("cheap","fast") or (norm_obj=="balanced" and net_model_grams>15.0):
            cur_pat=str(p.get("sparse_infill_pattern") or "").strip().lower()
            cur_dens=_parse_percent(p.get("sparse_infill_density"))
            if cur_pat!="lightning":
                infill.append(Variant("infill-light","infill",overrides={"sparse_infill_pattern":"lightning"},review_required=True))
            elif cur_dens is not None and cur_dens>10.0:
                infill.append(Variant("infill-light","infill",overrides={"sparse_infill_density":"10%"},review_required=True))
        for value in ("gyroid","rectilinear"):
            if p.get("sparse_infill_pattern")!=value:
                infill.append(Variant("infill-"+value,"infill",overrides={"sparse_infill_pattern":value},review_required=True))
        if p.get("layer_height") in ("0.2","0.20",0.2) and p.get("nozzle_diameter") in (["0.4"],["0.40"],[0.4]):
            settings.append(Variant("layer-024","settings",overrides={"layer_height":"0.24"},review_required=True))
    ams=[]
    if base.changes>0 or base.waste_grams>0.1:
        if base.support_grams>0.5 and not _flag_is_on(p.get("flush_into_support")):
            ams.append(Variant("ams-flush-support","ams",overrides={"flush_into_support":"1"},review_required=True))
        if not _flag_is_on(p.get("flush_into_infill")):
            ams.append(Variant("ams-flush-infill","ams",overrides={"flush_into_infill":"1"},review_required=True))
        fm=_parse_flush_multiplier(p.get("flush_multiplier"))
        if fm is not None and fm>=0.95:
            ams.append(Variant("ams-flush-multiplier","ams",overrides={"flush_multiplier":"0.8"},review_required=True))
        if base.changes>0 and base.tower_grams>3.0 and _flag_is_on(p.get("enable_prime_tower","1")):
            ptw=_parse_float(p.get("prime_tower_width"))
            if ptw is not None and ptw>20.0:
                tower_opts={"prime_tower_width":"20"}
                wt=str(p.get("wipe_tower_wall_type") or "").strip().lower()
                if wt and wt!="rectangle":
                    tower_opts["wipe_tower_wall_type"]="rectangle"
                bw=_parse_float(p.get("prime_tower_brim_width"))
                if bw is not None and bw>0.0:
                    tower_opts["prime_tower_brim_width"]="0"
                ams.append(Variant("ams-tower-compact","ams",overrides=tower_opts,review_required=True))
    prioritize_ams=bool(ams) and ((base.changes>0 and norm_obj=="low-waste") or base.waste_grams>10.0)
    if search=="orientation":return []
    if search=="layout":
        ordered=([plate_variant] if plate_variant is not None else [])+layout
        return ordered[:budget]
    if search=="supports":return support[:budget]
    if search=="settings":
        if norm_obj=="strong":
            return (walls+infill+ams)[:budget]
        if prioritize_ams:
            return (ams+settings+infill)[:budget]
        if norm_obj=="cheap":
            return (infill+settings+ams)[:budget]
        return (settings+infill+ams)[:budget]
    result=[]
    if plate_variant is not None:
        result.append(plate_variant)
        if items_best_variant is not None:
            result.append(items_best_variant)
            layout=[v for v in layout if v is not items_best_variant]
    if prioritize_ams and norm_obj!="strong":
        if layout:
            result.append(layout[0])
        result.extend(ams)
        rem_layout=layout[1:]
        for i in range(max(len(support),len(settings),len(rem_layout),len(infill))):
            for group in (support,settings,rem_layout,infill):
                if i<len(group):result.append(group[i])
        return result[:budget]
    if norm_obj=="strong":
        result.extend(walls)
        result.extend(infill)
        if layout:
            result.append(layout[0])
        result.extend(support)
        rem_layout=layout[1:]
        for i in range(max(len(rem_layout),len(ams))):
            for group in (rem_layout,ams):
                if i<len(group):result.append(group[i])
        return result[:budget]
    # Interleave to ensure no single family consumes the whole budget.
    groups=(layout,support,infill,settings,ams) if norm_obj=="cheap" else (layout,support,settings,infill,ams)
    for i in range(max(len(g) for g in groups)):
        for group in groups:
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
    if variant.plate_groups is not None:
        if getattr(actual,"plate_count",1)!=len(variant.plate_groups):
            raise SliceError(f"Expected {len(variant.plate_groups)} sliced plates, got {getattr(actual,'plate_count',1)}")
        if not same_item_dimensions(base.geometry,actual.geometry,["original"]*len(base.geometry["objects"]),allow_inplane_rotation=True):
            raise SliceError("Multi-plate split changed object dimensions")
    elif variant.item_orientations is not None:
        if not same_item_dimensions(base.geometry,actual.geometry,list(variant.item_orientations),allow_inplane_rotation=True):
            raise SliceError("Composite per-object rotation changed expected dimensions")
    # Layout's in-plane rotation may swap or expand XY AABBs; Z must remain fixed.
    elif variant.item_index is None:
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


def _combo_group(candidate: Candidate) -> str:
    if candidate.group == "ams":
        keys = set(candidate.overrides or ())
        if keys & {"flush_into_support", "flush_into_infill"}:
            return "ams-flush-into"
        if "flush_multiplier" in keys:
            return "ams-multiplier"
        if keys & {"prime_tower_width", "prime_tower_brim_width", "wipe_tower_wall_type"}:
            return "ams-tower"
    return candidate.group


def _combo_short_token(name: str) -> str:
    return name[4:] if name.startswith("ams-") else name


def select_combo_variant(
    candidates,
    anchor: Candidate,
    base_metrics,
    objective: str,
    *,
    warning_policy: str = "no-new",
    no_supports: bool = False,
    max_time: float | None = None,
    max_waste: float | None = None,
    allow_adhesion_risk: bool = False,
) -> Variant | None:
    """Select up to 1 auto-combined variant from the top 2 compatible improving Stage 2 candidates."""
    from .adhesion import evaluate_adhesion_block
    from .engine import (
        _candidate_score,
        _has_ams_waste,
        _profile_diff,
        _warning_set,
        evaluate_constraints,
        normalize_objective,
    )

    if anchor is None or anchor.metrics is None or base_metrics is None:
        return None
    norm_obj = normalize_objective(objective)
    ams = _has_ams_waste(candidates)
    base_warnings = _warning_set(base_metrics.warnings)
    anchor_score = _candidate_score(anchor, base_metrics, norm_obj, has_ams_waste=ams)
    existing_names = {c.orientation for c in candidates}

    improving: list[tuple[tuple, Candidate]] = []
    for c in candidates:
        if c is anchor or not c.review_required:
            continue
        if c.anchor != anchor.orientation:
            continue
        if c.group in ("adhesion", "combo", "combined", "plate"):
            continue
        if c.metrics is None or c.error:
            continue
        if not isinstance(c.overrides, dict) or not c.overrides:
            continue
        if not _profile_diff(anchor.metrics.profile, c.metrics.profile):
            continue
        cand_warnings = _warning_set(c.metrics.warnings)
        if warning_policy == "strict" and cand_warnings:
            continue
        if warning_policy == "no-new" and (cand_warnings - base_warnings):
            continue
        if evaluate_constraints(c.metrics, no_supports=no_supports, max_time=max_time, max_waste=max_waste):
            continue
        blocked, _ = evaluate_adhesion_block(
            c.orientation,
            c.metrics.first_layer,
            base_metrics.first_layer,
            allow_adhesion_risk=allow_adhesion_risk,
            allow_tradeoffs=False,
        )
        if blocked:
            continue
        sc = _candidate_score(c, base_metrics, norm_obj, has_ams_waste=ams)
        if sc < anchor_score:
            improving.append((sc, c))

    if len(improving) < 2:
        return None
    improving.sort(key=lambda item: (item[0], item[1].orientation))
    ranked = [c for _, c in improving]

    best_pair = None
    best_rank_key = None
    for i in range(len(ranked)):
        a = ranked[i]
        a_keys = set(a.overrides)
        a_grp = _combo_group(a)
        for j in range(i + 1, len(ranked)):
            b = ranked[j]
            if a_grp == _combo_group(b):
                continue
            if not a_keys.isdisjoint(b.overrides):
                continue
            name = f"combo-{_combo_short_token(a.orientation)}+{_combo_short_token(b.orientation)}"
            if name in existing_names:
                continue
            rank_key = (i + j, i, j, a.orientation, b.orientation)
            if best_rank_key is None or rank_key < best_rank_key:
                best_rank_key = rank_key
                best_pair = (a, b, name)

    if best_pair is None:
        return None
    a, b, name = best_pair
    merged_overrides = {**a.overrides, **b.overrides}
    return Variant(
        name=name,
        group="combo",
        arrange="auto",
        overrides=merged_overrides,
        review_required=True,
        combo_sources=(a.orientation, b.orientation),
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
