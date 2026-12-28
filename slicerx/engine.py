"""Deterministic, local slicing and candidate comparison. No printer connection."""
from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
import subprocess
import struct
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable
from xml.etree import ElementTree as ET
from .adhesion import assess_adhesion_risk, evaluate_adhesion_block, inspect_first_layer, needs_adhesion_brim
from .geometry import (
    CUSTOM_ORIENTATIONS,
    GeometryError,
    _is_identity_mat3,
    _mat3_inv,
    _mat3_mul,
    _validate_so3_matrix,
    inspect_geometry,
    plan_multi_plate_split,
    rank_item_orientations,
    rank_orientations,
    rotate_project,
    rotate_project_items,
    same_dimensions,
    split_project_plates,
)
from .profiles import check_project_printer_support, remap_project_printer, resolve_target_printer
from .project import project_config, normalized_config, prepare_project, write_project, validate_offline_config
from .repair import DEFAULT_REPAIR_MODE, REPAIR_MODES, inspect_mesh_health, normalize_repair_mode, repair_mesh

ORIENTATIONS = {
    "original": (), "x90": ("--rotate-x", "90"), "x-90": ("--rotate-x", "-90"),
    "y90": ("--rotate-y", "90"), "y-90": ("--rotate-y", "-90"), "x180": ("--rotate-x", "180"),
}
MAX_METADATA = 24 * 1024 * 1024
MAX_INPUT = 512 * 1024 * 1024
CANONICAL_OBJECTIVES = ("balanced", "fast", "cheap", "low-waste", "strong")
OBJECTIVE_ALIASES = {"time": "fast", "material": "cheap", "waste": "low-waste", "strength": "strong"}
OBJECTIVES = set(CANONICAL_OBJECTIVES) | set(OBJECTIVE_ALIASES)
WARNING_POLICIES = ("no-new", "strict", "allow")
DEFAULT_WARNING_POLICY = "no-new"
MULTI_PLATE_MODES = ("auto", "off")
DEFAULT_MULTI_PLATE_MODE = "auto"
SCRIPT_KEYS = ("before_layer_change_gcode","layer_change_gcode","machine_start_gcode","machine_end_gcode","change_filament_gcode")


def normalize_multi_plate_mode(mode: str | None = None) -> str:
    if mode is None:
        return DEFAULT_MULTI_PLATE_MODE
    if not isinstance(mode, str) or mode not in MULTI_PLATE_MODES:
        raise ValueError(f"Invalid --multi-plate mode: {mode!r}")
    return mode


def normalize_objective(objective: str) -> str:
    if not isinstance(objective, str) or objective not in OBJECTIVES:
        raise ValueError(f"Unknown objective: {objective}")
    return OBJECTIVE_ALIASES.get(objective, objective)


def normalize_constraints(
    lock_z: bool = False,
    no_supports: bool = False,
    max_time: float | None = None,
    max_waste: float | None = None,
) -> tuple[bool, bool, float | None, float | None]:
    if type(lock_z) is not bool or type(no_supports) is not bool:
        raise ValueError("Invalid constraint flags")
    norm_time = None
    if max_time is not None:
        if isinstance(max_time, bool):
            raise ValueError("--max-time must be > 0")
        try:
            norm_time = float(max_time)
        except (ValueError, TypeError):
            raise ValueError("--max-time must be > 0") from None
        if not math.isfinite(norm_time) or norm_time <= 0:
            raise ValueError("--max-time must be > 0")
    norm_waste = None
    if max_waste is not None:
        if isinstance(max_waste, bool):
            raise ValueError("--max-waste must be >= 0")
        try:
            norm_waste = float(max_waste)
        except (ValueError, TypeError):
            raise ValueError("--max-waste must be >= 0") from None
        if not math.isfinite(norm_waste) or norm_waste < 0:
            raise ValueError("--max-waste must be >= 0")
    return lock_z, no_supports, norm_time, norm_waste


def evaluate_constraints(
    metrics: Metrics | None,
    *,
    no_supports: bool = False,
    max_time: float | None = None,
    max_waste: float | None = None,
) -> list[str]:
    if metrics is None:
        return []
    violations: list[str] = []
    if no_supports and metrics.support_grams > 0.01:
        violations.append(f"no_supports: support_grams={metrics.support_grams:.3f}g > 0.01g")
    if max_time is not None and metrics.seconds > max_time:
        violations.append(f"max_time: seconds={metrics.seconds:.1f}s > {max_time:g}s")
    if max_waste is not None and metrics.waste_grams > max_waste:
        violations.append(f"max_waste: waste_grams={metrics.waste_grams:.3f}g > {max_waste:g}g")
    return violations


def _has_ams_waste(candidates) -> bool:
    return any(
        c.metrics is not None and not c.error and (c.metrics.waste_grams > 0 or c.metrics.changes > 0)
        for c in candidates
    )


def normalize_warning_policy(warning_policy: str | None = None, allow_warnings: bool = False) -> str:
    if type(allow_warnings) is not bool:
        raise ValueError("Invalid ranking flags")
    if warning_policy is not None:
        if not isinstance(warning_policy, str) or warning_policy not in WARNING_POLICIES:
            raise ValueError(f"Invalid warning policy: {warning_policy!r}")
        if allow_warnings and warning_policy != "allow":
            raise ValueError(
                f"Conflicting options: --allow-warnings cannot be combined with --warning-policy {warning_policy}"
            )
        return warning_policy
    return "allow" if allow_warnings else DEFAULT_WARNING_POLICY


def _normalize_warning(warning: str) -> str:
    return " ".join(str(warning).strip().split())


def _warning_set(warnings) -> set[str]:
    return {_normalize_warning(w) for w in (warnings or ()) if str(w).strip()}


def classify_warnings(baseline_warnings, candidate_warnings) -> tuple[list[str], list[str]]:
    base_set = _warning_set(baseline_warnings)
    cand_set = _warning_set(candidate_warnings)
    return sorted(cand_set & base_set), sorted(cand_set - base_set)

def _script_digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest() if isinstance(value,str) else None

class SliceError(RuntimeError):
    pass

@dataclass(frozen=True)
class Metrics:
    seconds: float
    grams: float
    model_grams: float
    support_grams: float
    tower_grams: float
    flush_grams: float
    changes: int
    warnings: tuple[str, ...]
    generator: str
    object_count: int
    filament_ids: tuple[int, ...]
    profile: dict
    geometry: dict
    first_layer: dict | None = None
    plate_count: int = 1
    plates: tuple[dict, ...] | None = None
    @property
    def waste_grams(self): return self.tower_grams + self.flush_grams

@dataclass(frozen=True)
class Candidate:
    orientation: str
    path: str
    metrics: Metrics | None = None
    error: str | None = None
    wall_seconds: float = 0.0
    group: str = "orientation"
    review_required: bool = False
    overrides: dict | None = None
    anchor: str | None = None
    combo_sources: tuple[str, ...] | None = None

def _number(value, label, positive=False):
    if isinstance(value, bool):
        raise SliceError(f"Invalid {label}")
    try: number = float(value)
    except (ValueError,TypeError): raise SliceError(f"Invalid {label}") from None
    if not math.isfinite(number) or number < 0 or (positive and number <= 0):
        raise SliceError(f"Invalid {label}: {number}")
    return number

def _read(z, name):
    info=z.getinfo(name)
    if info.file_size>MAX_METADATA: raise SliceError(f"Metadata too large: {name}")
    return z.read(info)

def read_metrics(path: Path) -> Metrics:
    """Read verified statistics and slice_info from a sliced project (1 or more plates)."""
    try:
        with zipfile.ZipFile(path) as z:
            names=z.namelist()
            if len(names)!=len(set(names)): raise SliceError("Duplicate archive entry")
            matched_stats=[]
            for n in names:
                m=re.fullmatch(r"Metadata/plate_([0-9]+)\.statistics\.json",n)
                if m: matched_stats.append((int(m.group(1)),n))
            if not matched_stats: raise SliceError("Expected at least one sliced plate with Orca statistics")
            matched_stats.sort(key=lambda item:item[0])
            for _,stat_name in matched_stats:
                prefix=stat_name.removesuffix(".statistics.json")
                if prefix+".gcode" not in names or z.getinfo(prefix+".gcode").file_size==0:
                    raise SliceError("Missing G-code: no validated slice")
            raw=_read(z,"Metadata/slice_info.config")
            if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
                raise SliceError("Invalid slice XML")
            plate_els=ET.fromstring(raw).findall("plate")
            if len(plate_els)!=len(matched_stats):
                raise SliceError(f"Plate count mismatch between statistics ({len(matched_stats)}) and slice_info ({len(plate_els)})")

            if len(matched_stats)==1:
                paired=[(matched_stats[0][0],plate_els[0],matched_stats[0][1])]
            else:
                el_by_idx={}
                for pos,pl_el in enumerate(plate_els,start=1):
                    pl_meta={m.get("key"):m.get("value") for m in pl_el.findall("metadata")}
                    idx_raw=pl_meta.get("index")
                    idx_val=int(idx_raw) if (idx_raw is not None and str(idx_raw).isdigit()) else pos
                    if idx_val in el_by_idx:
                        raise SliceError(f"Duplicate plate index {idx_val} in slice_info")
                    el_by_idx[idx_val]=pl_el
                paired=[]
                for pid,stat_name in matched_stats:
                    if pid not in el_by_idx:
                        raise SliceError(f"Missing plate index {pid} in slice_info")
                    paired.append((pid,el_by_idx[pid],stat_name))

            total_seconds=0.0; total_grams=0.0
            total_components={"model":0.0,"support":0.0,"prime_tower":0.0,"flush":0.0}
            total_changes=0; total_objects=0
            all_ids=set(); all_warnings=[]; seen_warnings=set()
            generator=None
            plate_summaries=[]

            for pid,plate,stat_name in paired:
                meta={m.get("key"):m.get("value") for m in plate.findall("metadata")}
                if meta.get("outside")!="false": raise SliceError("Out-of-bed or missing placement confirmation")
                objects=plate.findall("object")
                if not objects or any(o.get("skipped")!="false" for o in objects):
                    raise SliceError("Model missing or skipped")
                for w in plate.findall("warning"):
                    w_txt=f"{w.get('msg','unknown')} [level {w.get('level','?')}]"
                    if w_txt not in seen_warnings:
                        seen_warnings.add(w_txt); all_warnings.append(w_txt)
                data=json.loads(_read(z,stat_name))
                if data.get("units",{}).get("time")!="s" or data.get("units",{}).get("weight")!="g":
                    raise SliceError("Unexpected statistics units")
                gen=str(data["generator"])
                if generator is None: generator=gen
                elif gen!=generator: raise SliceError("Inconsistent generator across plates")
                summary=data["summary"]
                seconds=_number(summary["time"],"time",True); grams=_number(summary["weight"],"weight",True)
                changes=_number(summary["filament_changes"],"filament changes")
                if changes!=int(changes): raise SliceError("Non-integer filament change count")
                filaments=summary["filaments"]
                if not filaments: raise SliceError("No filament data")
                ids=tuple(sorted(int(f["id"]) for f in filaments if _number(f["weight"],"filament weight")>0))
                if not ids: raise SliceError("No used filaments")
                layer_ids=set()
                for layer in plate.findall("./layer_filament_lists/layer_filament_list"):
                    for token in re.findall(r"\d+",layer.get("filament_list","")): layer_ids.add(int(token)+1)
                if layer_ids and not layer_ids.issubset(set(ids)):
                    raise SliceError(f"Color loss: layer plan uses {sorted(layer_ids)}, actual G-code statistics use {list(ids)}")
                components={name:sum(_number(f[name]["weight"],name) for f in filaments)
                            for name in ("model","support","prime_tower","flush")}
                total_seconds+=seconds; total_grams+=grams
                for name in total_components: total_components[name]+=components[name]
                total_changes+=int(changes); total_objects+=len(objects)
                all_ids.update(ids)
                plate_summaries.append({
                    "plate_id": pid,
                    "seconds": round(seconds,3),
                    "grams": round(grams,4),
                    "model_grams": round(components["model"],4),
                    "support_grams": round(components["support"],4),
                    "tower_grams": round(components["prime_tower"],4),
                    "flush_grams": round(components["flush"],4),
                    "waste_grams": round(components["prime_tower"]+components["flush"],4),
                    "changes": int(changes),
                    "filament_ids": list(ids),
                    "objects": [o.get("name") or o.get("identify_id") or "" for o in objects],
                })

            cfg=json.loads(_read(z,"Metadata/project_settings.config"))
            profile={k:cfg.get(k) for k in ("printer_model","printer_settings_id","print_settings_id","nozzle_diameter","curr_bed_type","filament_settings_id","filament_type","filament_colour","layer_height","initial_layer_print_height","wall_loops","top_shell_layers","bottom_shell_layers","top_shell_thickness","bottom_shell_thickness","sparse_infill_density","sparse_infill_pattern","enable_support","support_type","support_style","support_on_build_plate_only","support_threshold_angle","support_top_z_distance","support_bottom_z_distance","support_interface_top_layers","support_interface_bottom_layers","support_filament","support_interface_filament","enable_prime_tower","prime_tower_width","prime_tower_brim_width","wipe_tower_wall_type","flush_into_infill","flush_into_support","flush_multiplier","print_sequence","fuzzy_skin","fuzzy_skin_thickness","fuzzy_skin_point_distance","seam_position","outer_wall_speed","inner_wall_speed","travel_speed","nozzle_temperature","textured_plate_temp","bed_temperature","scale","gcode_flavor","use_relative_e_distances","brim_type","brim_width")}
            profile.update({k+"_sha256":_script_digest(cfg.get(k)) for k in SCRIPT_KEYS})
            if not profile["printer_model"] or not profile["curr_bed_type"] or not profile["filament_type"]:
                raise SliceError("Effective printer, bed or filament configuration missing")
            if "Metadata/model_settings.config" in names:
                ms=_read(z,"Metadata/model_settings.config")
                if b"<!DOCTYPE" in ms.upper() or b"<!ENTITY" in ms.upper():raise SliceError("Invalid model-settings XML")
                settings=ET.fromstring(ms)
                def semantic(element):
                    return sorted((m.get("key"),m.get("value")) for m in element.findall("metadata") if m.get("key") and not m.get("key").startswith("source_") and m.get("key") not in {"matrix","identify_id","instance_id","object_id"})
                entries=sorted((semantic(obj),sorted((part.get("subtype") or "",semantic(part)) for part in obj.findall("part"))) for obj in settings.findall("object"))
                profile["object_settings_sha256"]=hashlib.sha256(json.dumps(entries,sort_keys=True).encode()).hexdigest()
            geometry=inspect_geometry(path)
            z_height_mm = max((o["bounds_mm"][5] - o["bounds_mm"][2] for o in geometry["objects"]), default=None)
            first_layer = inspect_first_layer(path, z_height_mm=z_height_mm)
            p_count=len(paired)
            return Metrics(
                total_seconds,
                total_grams,
                total_components["model"],
                total_components["support"],
                total_components["prime_tower"],
                total_components["flush"],
                total_changes,
                tuple(all_warnings),
                generator or "",
                total_objects,
                tuple(sorted(all_ids)),
                profile,
                geometry,
                first_layer,
                plate_count=p_count,
                plates=tuple(plate_summaries) if p_count>1 else None,
            )
    except SliceError: raise
    except (OSError,ValueError,TypeError,KeyError,AttributeError,zipfile.BadZipFile,ET.ParseError,RuntimeError) as exc:
        raise SliceError(f"Invalid slice artifact: {exc}") from exc

def eligible_candidates(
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
    if type(allow_adhesion_risk) is not bool:
        raise ValueError("Invalid ranking flags")
    policy = normalize_warning_policy(warning_policy, allow_warnings)
    _, no_supports, max_time, max_waste = normalize_constraints(False, no_supports, max_time, max_waste)
    base=next((c.metrics for c in candidates if c.orientation=="original" and c.metrics and not c.error),None)
    if base is None:return []
    base_warnings = _warning_set(base.warnings)
    def allowed(metrics):
        cand_warnings = _warning_set(metrics.warnings)
        if policy == "strict":
            return not cand_warnings
        if policy == "no-new":
            return not (cand_warnings - base_warnings)
        return True
    def passes_constraints(metrics):
        return not evaluate_constraints(metrics, no_supports=no_supports, max_time=max_time, max_waste=max_waste)
    def passes_adhesion(candidate):
        blocked, _ = evaluate_adhesion_block(
            candidate.orientation,
            candidate.metrics.first_layer,
            base.first_layer,
            allow_adhesion_risk=allow_adhesion_risk,
            allow_tradeoffs=allow_tradeoffs,
        )
        return not blocked
    return [
        c for c in candidates
        if c.metrics and not c.error and allowed(c.metrics) and passes_constraints(c.metrics)
        and (allow_tradeoffs or not c.review_required)
        and passes_adhesion(c)
    ]

def _metrics_z_height_mm(metrics: Metrics) -> float:
    objs = (metrics.geometry or {}).get("objects") if isinstance(metrics.geometry, dict) else None
    if isinstance(objs, list) and objs:
        heights = [
            float(o["bounds_mm"][5]) - float(o["bounds_mm"][2])
            for o in objs
            if isinstance(o, dict) and isinstance(o.get("bounds_mm"), (list, tuple)) and len(o["bounds_mm"]) >= 6
        ]
        if heights:
            return max(0.0, max(heights))
    fl = metrics.first_layer
    if isinstance(fl, dict) and fl.get("z_height_mm") is not None:
        try:
            z = float(fl["z_height_mm"])
            if math.isfinite(z) and z > 0.0:
                return z
        except (TypeError, ValueError):
            pass
    return 0.0


def _profile_number(profile: dict, key: str, default: float, *, strip_percent: bool = False) -> float:
    val = (profile or {}).get(key)
    if isinstance(val, list):
        val = val[0] if len(val) == 1 else None
    if val is None or isinstance(val, bool):
        return default
    text = str(val).strip()
    if strip_percent and text.endswith("%"):
        text = text[:-1].strip()
    try:
        num = float(text)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def _infill_strength_factor(pattern) -> float:
    pat = str(pattern or "").strip().lower()
    if pat in ("gyroid", "cubic", "3dhoneycomb", "adaptivecubic", "supportcubic"):
        return 1.0
    if pat in ("crosshatch", "triangles", "tri-hexagon", "honeycomb", "octet"):
        return 0.5
    if pat == "lightning":
        return -1.5
    return 0.0


def _candidate_score(candidate, base_metrics, objective, *, has_ams_waste: bool = True):
    obj = normalize_objective(objective)
    m = candidate.metrics
    if obj == "fast":
        return (m.seconds, m.grams, m.waste_grams, candidate.orientation != "original")
    if obj == "cheap":
        return (m.grams, m.seconds, m.waste_grams, candidate.orientation != "original")
    if obj == "low-waste":
        if has_ams_waste:
            return (m.waste_grams, m.changes, m.grams, m.seconds, candidate.orientation != "original")
        return (m.seconds / base_metrics.seconds + m.grams / base_metrics.grams, m.waste_grams, candidate.orientation != "original")
    if obj == "strong":
        base_z = max(_metrics_z_height_mm(base_metrics), 1e-6)
        cand_z = max(_metrics_z_height_mm(m), 1e-6)
        z_term = cand_z / base_z
        sup_term = 0.25 * (m.support_grams / max(m.grams, 1e-6))
        adh_term = 0.0
        if isinstance(m.first_layer, dict):
            adh_risk = assess_adhesion_risk(
                m.first_layer,
                base_metrics.first_layer if candidate.orientation != "original" else None,
            )["adhesion_risk"]
            if adh_risk == "high":
                adh_term = 0.35
            elif adh_risk == "medium":
                adh_term = 0.15
        base_walls = _profile_number(base_metrics.profile, "wall_loops", 2.0)
        cand_walls = _profile_number(m.profile, "wall_loops", base_walls)
        wall_bonus = 0.18 * (cand_walls - base_walls)
        base_dens = _profile_number(base_metrics.profile, "sparse_infill_density", 15.0, strip_percent=True)
        cand_dens = _profile_number(m.profile, "sparse_infill_density", base_dens, strip_percent=True)
        density_bonus = 0.012 * (cand_dens - base_dens)
        base_pat = _infill_strength_factor((base_metrics.profile or {}).get("sparse_infill_pattern"))
        cand_pat = _infill_strength_factor((m.profile or {}).get("sparse_infill_pattern"))
        pattern_bonus = 0.10 * (cand_pat - base_pat)
        strength_cost = z_term + sup_term + adh_term - (wall_bonus + density_bonus + pattern_bonus)
        return (round(strength_cost, 6), m.seconds, m.grams, candidate.orientation != "original")
    return (m.seconds / base_metrics.seconds + m.grams / base_metrics.grams, m.waste_grams, candidate.orientation != "original")


def select_winner(
    candidates,
    objective="balanced",
    allow_warnings=False,
    allow_tradeoffs=False,
    *,
    warning_policy=None,
    no_supports: bool = False,
    max_time: float | None = None,
    max_waste: float | None = None,
    allow_adhesion_risk: bool = False,
):
    obj = normalize_objective(objective)
    valid = eligible_candidates(
        candidates, allow_warnings, allow_tradeoffs, warning_policy=warning_policy,
        no_supports=no_supports, max_time=max_time, max_waste=max_waste,
        allow_adhesion_risk=allow_adhesion_risk,
    )
    if not valid: return None
    base=next((c.metrics for c in candidates if c.orientation=="original" and c.metrics and not c.error),None)
    if base is None: return None  # do not promise improvement without a baseline
    ams = _has_ams_waste(candidates)
    return min(valid, key=lambda c: _candidate_score(c, base, obj, has_ams_waste=ams))


def select_review_alternative(
    candidates,
    winner,
    objective="balanced",
    allow_warnings=False,
    allow_tradeoffs=False,
    *,
    warning_policy=None,
    no_supports: bool = False,
    max_time: float | None = None,
    max_waste: float | None = None,
    allow_adhesion_risk: bool = False,
):
    obj = normalize_objective(objective)
    if allow_tradeoffs:
        return None
    original_cand = next((c for c in candidates if c.orientation == "original" and c.metrics and not c.error), None)
    if original_cand is None:
        return None
    base_fl = original_cand.metrics.first_layer
    def _is_blocked(c):
        blocked, _ = evaluate_adhesion_block(
            c.orientation, c.metrics.first_layer, base_fl,
            allow_adhesion_risk=allow_adhesion_risk, allow_tradeoffs=False,
        )
        return blocked
    review_valid = [
        c for c in eligible_candidates(
            candidates, allow_warnings, allow_tradeoffs=True, warning_policy=warning_policy,
            no_supports=no_supports, max_time=max_time, max_waste=max_waste,
            allow_adhesion_risk=allow_adhesion_risk,
        )
        if c.review_required or _is_blocked(c)
    ]
    if not review_valid:
        return None
    ams = _has_ams_waste(candidates)
    best_review = min(
        review_valid,
        key=lambda c: (_is_blocked(c), _candidate_score(c, original_cand.metrics, obj, has_ams_waste=ams)),
    )
    if winner is not None and winner.metrics and not winner.error:
        if _candidate_score(best_review, original_cand.metrics, obj, has_ams_waste=ams) < _candidate_score(winner, original_cand.metrics, obj, has_ams_waste=ams):
            return best_review
        return None
    non_review_valid = eligible_candidates(
        candidates, allow_warnings, allow_tradeoffs=False, warning_policy=warning_policy,
        no_supports=no_supports, max_time=max_time, max_waste=max_waste,
        allow_adhesion_risk=allow_adhesion_risk,
    )
    if original_cand not in non_review_valid:
        return best_review
    if _candidate_score(best_review, original_cand.metrics, obj, has_ams_waste=ams) < _candidate_score(original_cand, original_cand.metrics, obj, has_ams_waste=ams):
        return best_review
    return None

def _profile_args(machine, process, filament):
    inputs=(machine,process,filament)
    if not all(inputs): raise ValueError("STL requires --machine, --process, --filament exported JSON profiles")
    paths=[str(Path(f).resolve()) for f in inputs]
    if any(";" in s for s in paths): raise ValueError("Semicolon in profile path is not supported")
    return ["--load-settings",paths[0]+";"+paths[1],"--load-filaments",paths[2]]

def build_command(exe,source,work,orientation,machine,process,filament,*,arrange="auto",overrides=None,timeout=180):
    if orientation not in ORIENTATIONS: raise ValueError(f"Unknown orientation: {orientation}")
    source=Path(source).resolve();work=Path(work).resolve()
    ext=source.suffix.lower()
    if ext not in (".stl",".3mf"): raise ValueError("Only STL and native project 3MF supported")
    if ext==".3mf" and any((machine,process,filament)):
        raise ValueError("3MF uses embedded settings; profile override is not supported for 3MF")
    args=[str(Path(exe).resolve()),"--datadir",str(work/"data"),"--debug","2"]
    if ext==".stl": args.extend(_profile_args(machine,process,filament))
    if arrange not in ("auto","keep","rotate"):raise ValueError("Invalid arrange mode")
    if overrides:
        from .tuning import validate_overrides
        validate_overrides(overrides)
        args.extend("--"+k.replace("_","-")+"="+str(v) for k,v in overrides.items())
    args.extend([*(ORIENTATIONS[orientation] if ext==".stl" else ()),"--ensure-on-bed","--arrange","0" if arrange=="keep" else "1"])
    if arrange=="rotate":args.append("--allow-rotations")
    args.extend(["--mtcpp","3000000","--mstpp",str(timeout),"--slice","0","--export-statistics","--outputdir",str(work),"--export-3mf","sliced.3mf",str(source)])
    return args

def run_slicer(args,cwd,timeout):
    flags=getattr(subprocess,"CREATE_NO_WINDOW",0)
    try:
        r=subprocess.run(args,cwd=cwd,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=timeout,creationflags=flags)
        return r.returncode,r.stdout.decode("utf-8","replace")
    except subprocess.TimeoutExpired as e:
        return -1, f"Slicing timeout after {timeout} seconds\n"+(e.stdout or b"").decode("utf-8","replace")
    except OSError as e:
        return -2,str(e)

def _slice_candidate(args, work, timeout, runner, exe):
    """Slice and tag native output; if a reset is needed, re-slice before ranking."""
    target=work/"sliced.3mf"
    code,log=runner(args,work,timeout)
    (work/"slicer.log").write_text(log,encoding="utf-8")
    if code!=0: raise SliceError(f"OrcaSlicer exit {code}; see slicer.log")
    if not target.is_file(): raise SliceError("Slicer exited without requested artifact")
    cfg=project_config(target); normalized,reset=normalized_config(cfg)
    if reset:
        # Never change effective settings while keeping stale G-code/statistics.
        # Re-import a locked project, keeping the already chosen placement.
        repair=work/"compatibility";repair.mkdir();(repair/"data").mkdir()
        original=work/"native-unadjusted.3mf";target.rename(original)
        prepared=repair/"input.3mf";write_project(original,prepared,normalized,strip_slice=True)
        code,log=runner(build_command(exe,prepared,repair,"original",None,None,None,arrange="keep",timeout=timeout),repair,timeout)
        (repair/"slicer.log").write_text(log,encoding="utf-8")
        if code!=0:raise SliceError(f"Compatibility re-slice failed ({code}); see compatibility/slicer.log")
        adjusted=repair/"sliced.3mf"
        if not adjusted.is_file():raise SliceError("Compatibility re-slice returned no artifact")
        cfg=project_config(adjusted); normalized,reset=normalized_config(cfg)
        if reset:raise SliceError("Engine did not retain relative-extrusion reset")
        # Ensure the compatibility pass is not mistaken for an optimization.
        a,b=read_metrics(original),read_metrics(adjusted)
        from .tuning import _equal, same_rigid_shape
        if (a.object_count,a.filament_ids,a.geometry["mesh_signatures"])!=(b.object_count,b.filament_ids,b.geometry["mesh_signatures"]) or not same_rigid_shape(a.geometry,b.geometry) or not same_dimensions(a.geometry,b.geometry,"original"):
            raise SliceError("Compatibility re-slice changed geometry or colors")
        for k,v in a.profile.items():
            if k=="before_layer_change_gcode_sha256":continue
            if not _equal(v,b.profile.get(k),k):raise SliceError(f"Compatibility re-slice changed {k}")
        write_project(adjusted,target,normalized,strip_slice=False)
    elif normalized!=cfg:
        # Difference-list metadata only. Generated G-code/statistics stay intact.
        tagged=work/"sliced-tagged.3mf";write_project(target,tagged,normalized,strip_slice=False);tagged.replace(target)
    return read_metrics(target)

def _hash(path):
    with path.open("rb") as f: return hashlib.file_digest(f,"sha256").hexdigest()

def binary_stl_triangle_count(source):
    if source.suffix.lower()!=".stl":return None
    if source.stat().st_size<84:return None
    with source.open("rb") as f:
        f.seek(80);count=struct.unpack("<I",f.read(4))[0]
    return count if source.stat().st_size==84+50*count else None

def _validate_input(source):
    if source.suffix.lower() not in {".stl", ".3mf"}: raise ValueError("Unsupported input extension")
    if not source.is_file(): raise FileNotFoundError(source)
    if not 0<source.stat().st_size<=MAX_INPUT: raise ValueError("Input file size outside supported range (512 MiB)")
    if source.suffix.lower()==".3mf":
        try:
            with zipfile.ZipFile(source) as z:
                if "Metadata/project_settings.config" not in z.namelist():
                    raise ValueError("3MF must be saved as native Orca/Bambu project with embedded settings")
                cfg=json.loads(_read(z,"Metadata/project_settings.config"))
                validate_offline_config(cfg)
                if not cfg.get("printer_model") or not cfg.get("filament_type"):
                    raise ValueError("3MF has no printer/filament settings")
                if len(z.namelist())>10000 or len(z.namelist())!=len(set(z.namelist())) or sum(x.file_size for x in z.infolist())>2*1024**3:
                    raise ValueError("Input archive too large or ambiguous")
        except (zipfile.BadZipFile,KeyError,SyntaxError) as e:
            raise ValueError("Invalid 3MF") from e

def _save_report(directory, report):
    (directory/"report.json").write_text(json.dumps(report,indent=2,ensure_ascii=False),encoding="utf-8")
    warning_policy = report.get("warning_policy", DEFAULT_WARNING_POLICY)
    rows=["# SlicerX offline comparison","","Estimates from actual OrcaSlicer slicing, not measured print results.",
          f"Objective: {report['objective']}; warning policy: {warning_policy}; selected: {report['winner'] or 'none'}"]
    active_constraints = []
    if report.get("lock_z"):
        active_constraints.append("lock_z=true")
    if report.get("no_supports"):
        active_constraints.append("no_supports=true")
    if report.get("max_time") is not None:
        active_constraints.append(f"max_time={report['max_time']:g}s")
    if report.get("max_waste") is not None:
        active_constraints.append(f"max_waste={report['max_waste']:g}g")
    if report.get("multi_plate") == "off":
        rows.append("Multi-plate: off")
    if report.get("allow_adhesion_risk"):
        active_constraints.append("allow_adhesion_risk=true")
    if active_constraints:
        rows.append("Constraints: " + "; ".join(active_constraints))
    pr = report.get("printer_remap")
    if isinstance(pr, dict):
        if pr.get("applied"):
            bed = pr.get("bed_size_mm")
            bed_s = f" ({bed[0]:g}x{bed[1]:g}x{bed[2]:g}mm)" if isinstance(bed, list) and len(bed) >= 3 else ""
            rows.append(f"Printer remap: {pr.get('from_printer')} -> {pr.get('to_printer')}{bed_s}; reason: {pr.get('reason')}")
        elif pr.get("reason"):
            rows.append(f"Printer remap: none ({pr.get('reason')})")
    mr = report.get("mesh_repair")
    if isinstance(mr, dict):
        if mr.get("applied"):
            b = mr.get("before") or {}
            a = mr.get("after") or {}
            rows.append(
                f"Mesh repair ({mr.get('mode')}): applied (steps={','.join(mr.get('steps') or [])}, "
                f"open_edges {b.get('open_edges')}->{a.get('open_edges')}, "
                f"winding {b.get('inconsistent_winding_edges')}->{a.get('inconsistent_winding_edges')}, "
                f"aabb_delta={mr.get('aabb_delta_mm')}mm)"
            )
        elif mr.get("rolled_back"):
            rows.append(f"Mesh repair ({mr.get('mode')}): rolled back ({mr.get('reason')})")
        elif mr.get("reason"):
            rows.append(f"Mesh repair ({mr.get('mode')}): skipped ({mr.get('reason')})")
    ranking = report.get("orientation_ranking")
    if isinstance(ranking, dict) and isinstance(ranking.get("orientations"), list) and ranking["orientations"]:
        is_mc = bool(ranking.get("is_multicolor"))
        if is_mc:
            ranked_summary = ", ".join(
                f"{e['orientation']}({e['score']:.2f}, z={e['z_height_mm']:.1f}mm, ov={e['overhang_area_ratio']:.2f}, mc={e.get('multicolor_slices', 0)})"
                for e in ranking["orientations"]
            )
            rows.append(f"Orientation pre-ranking ({ranking.get('elapsed_ms', 0)}ms, multicolor=true): {ranked_summary}")
        else:
            ranked_summary = ", ".join(
                f"{e['orientation']}({e['score']:.2f}, z={e['z_height_mm']:.1f}mm, ov={e['overhang_area_ratio']:.2f})"
                for e in ranking["orientations"]
            )
            rows.append(f"Orientation pre-ranking ({ranking.get('elapsed_ms', 0)}ms): {ranked_summary}")
    if report.get("baseline_warnings"):
        rows.append("Baseline warnings: " + "; ".join(report["baseline_warnings"]))
    alt = report.get("review_alternative")
    if isinstance(alt, dict):
        vs_b = alt.get("vs_baseline") or {}
        parts = [f"vs baseline: time={vs_b.get('time_percent', '-')}% / material={vs_b.get('material_percent', '-')}%"]
        vs_w = alt.get("vs_winner")
        if isinstance(vs_w, dict):
            parts.append(f"vs winner: time={vs_w.get('time_percent', '-')}% / material={vs_w.get('material_percent', '-')}%")
        if alt.get("waste_saved_percent") is not None:
            parts.append(f"waste_saved={alt['waste_saved_percent']}%")
        if alt.get("group") == "ams" and alt.get("flush_grams") is not None:
            parts.append(f"flush={alt['flush_grams']:.3f}g")
        diff = alt.get("profile_diff") or {}
        if isinstance(diff, dict) and diff:
            diff_str = ", ".join(f"{k}: {v.get('before')} -> {v.get('after')}" for k, v in diff.items())
            parts.append(f"diff: {diff_str}")
        if alt.get("adhesion_risk") in ("medium", "high"):
            parts.append(f"adhesion warning: {alt['adhesion_risk']}")
        if alt.get("combo_sources"):
            parts.append("sources: " + " + ".join(str(s) for s in alt["combo_sources"]))
        if alt.get("plate_count") and alt["plate_count"] > 1:
            parts.append(f"plates={alt['plate_count']}")
        if alt.get("note"):
            parts.append(f"note: {alt['note']}")
        parts.append(f"export: slicerx export-candidate {directory} {alt.get('name')}")
        rows.append(f"Review alternative: {alt.get('name')} ({alt.get('group', 'review')}) — " + "; ".join(parts))
    rows += ["",
             "| Orientation | Time (s) | Filament (g) | AMS flush (g) | Prime tower (g) | Supports (g) | Changes | 1st layer | Status |",
             "|---|---:|---:|---:|---:|---:|---:|---|---|"]
    for c in report["candidates"]:
        m=c["metrics"]
        if not m: rows.append(f"| {c['orientation']} | — | — | — | — | — | — | — | {str(c['error']).replace('|','/')} |")
        else:
            if c["error"]:
                status = c["error"]
            else:
                parts = []
                if c.get("warnings_added"):
                    parts.append("new_warn: " + "; ".join(c["warnings_added"]))
                if c.get("inherited_warnings"):
                    parts.append("inherited_warn: " + "; ".join(c["inherited_warnings"]))
                if parts:
                    status = "; ".join(parts)
                else:
                    status = "; ".join(m["warnings"]) or "sliced"
            if c.get("constraint_violations"):
                status += "; VIOLATION: " + "; ".join(c["constraint_violations"])
            if c.get("adhesion_blocked"):
                status += "; ADHESION_BLOCKED: " + str(c.get("adhesion_risk") or "high")
            elif c.get("adhesion_risk") in ("medium", "high"):
                reasons = c.get("adhesion_reasons") or []
                if c.get("adhesion_risk") == "medium" and reasons and all(str(r).startswith("support_cradled") for r in reasons):
                    status += "; adhesion: medium (support_cradled)"
                else:
                    status += f"; adhesion: {c['adhesion_risk']}"
            if c.get("review_required"):status+="; REVIEW: "+str(c.get("overrides") or "settings/layout tradeoff")
            if m.get("plate_count",1)>1:
                status=f"plates={m['plate_count']}; "+status
            fl = c.get("first_layer") or m.get("first_layer")
            if isinstance(fl, dict):
                fl_parts = [f"{fl.get('model_contact_area_mm2', 0):.1f}mm²"]
                if fl.get("has_brim"):
                    fl_parts.append(f"+brim {fl.get('brim_area_mm2', 0):.1f}mm²")
                if fl.get("support_cradled"):
                    fl_parts.append(f"sup={fl.get('support_contact_area_mm2', 0):.0f}mm²")
                    if fl.get("combined_tipping_ratio") is not None:
                        fl_parts.append(f"comb_tip={fl['combined_tipping_ratio']:.2f}")
                    fl_parts.append("support_cradled")
                elif fl.get("tipping_ratio") is not None:
                    fl_parts.append(f"tip={fl['tipping_ratio']:.2f}")
                if c.get("adhesion_risk"):
                    fl_parts.append(str(c["adhesion_risk"]))
                fl_text = ", ".join(fl_parts)
            else:
                fl_text = "—"
            rows.append(f"| {c['orientation']} | {m['seconds']:.1f} | {m['grams']:.3f} | {m['flush_grams']:.3f} | {m['tower_grams']:.3f} | {m['support_grams']:.3f} | {m['changes']} | {fl_text.replace('|','/')} | {status.replace('|','/')} |")
    mp_cands = [c for c in report["candidates"] if isinstance(c.get("metrics"), dict) and c["metrics"].get("plates")]
    if mp_cands:
        rows += ["", "## Multi-plate breakdown", ""]
        for c in mp_cands:
            rows.append(f"**{c['orientation']}** ({c['metrics'].get('plate_count', len(c['metrics']['plates']))} plates):")
            rows += ["", "| Plate | Time (s) | Filament (g) | Supports (g) | Waste (g) | Changes | Objects |", "|---:|---:|---:|---:|---:|---:|---|"]
            for p_info in c["metrics"]["plates"]:
                objs_txt = ", ".join(str(o) for o in (p_info.get("objects") or []))
                rows.append(
                    f"| {p_info.get('plate_id')} | {p_info.get('seconds', 0):.1f} | {p_info.get('grams', 0):.3f} | "
                    f"{p_info.get('support_grams', 0):.3f} | {p_info.get('waste_grams', 0):.3f} | "
                    f"{p_info.get('changes', 0)} | {objs_txt.replace('|', '/')} |"
                )
            rows.append("")
    rows.append("\nInput unchanged. Orientation may change strength/surface quality; inspect the result in Orca before printing. Warnings are never silently discarded. Settings marked REVIEW need explicit approval to rank. Pareto options: "+", ".join(report.get("pareto",[]))+".")
    (directory/"report.md").write_text("\n".join(rows)+"\n",encoding="utf-8")

def _compact_mesh_health(health: dict) -> dict:
    out = {
        "is_watertight": health.get("is_watertight"),
        "open_edges": health.get("open_edges"),
        "non_manifold_edges": health.get("non_manifold_edges"),
        "inconsistent_winding_edges": health.get("inconsistent_winding_edges"),
        "needs_repair": bool(health.get("needs_repair", False)),
    }
    if health.get("skipped_large_mesh"):
        out["skipped_large_mesh"] = True
    return out


def _normalize_printer_profile(printer_profile: str | None) -> str | None:
    if printer_profile is None:
        return None
    if not isinstance(printer_profile, str) or not printer_profile.strip():
        raise ValueError("Invalid --printer-profile value")
    return printer_profile.strip()


def _normalize_custom_rotations(custom_rotations: dict | None) -> dict[str, list[float]]:
    if custom_rotations is None:
        return {}
    if not isinstance(custom_rotations, dict):
        raise ValueError("custom_rotations must be a JSON object")
    out: dict[str, list[float]] = {}
    for name, mat in custom_rotations.items():
        if not isinstance(name, str) or name not in CUSTOM_ORIENTATIONS:
            raise ValueError(f"Unsupported custom orientation name: {name!r}")
        try:
            validated = _validate_so3_matrix(mat)
        except GeometryError as exc:
            raise ValueError(f"Invalid custom rotation matrix for {name}: {exc}") from exc
        out[name] = [round(v, 12) for v in validated]
    return out


def _build_plan_internal(
    source,
    orientations=None,
    objective="balanced",
    machine=None,
    process=None,
    filament=None,
    timeout=180,
    allow_warnings=False,
    search="orientation",
    budget=18,
    allow_tradeoffs=False,
    warning_policy=None,
    lock_z: bool = False,
    no_supports: bool = False,
    max_time: float | None = None,
    max_waste: float | None = None,
    allow_adhesion_risk: bool = False,
    printer_profile: str | None = None,
    repair: str = DEFAULT_REPAIR_MODE,
    allow_non_orthogonal: bool = True,
    multi_plate: str = DEFAULT_MULTI_PLATE_MODE,
    *,
    _include_ranking: bool = True,
    _orca_exe: Path | None = None,
    _include_mesh_health: bool = True,
    _custom_rotations: dict | None = None,
) -> tuple[dict, dict[str, str]]:
    from .tuning import SEARCH_MODES
    source = Path(source).resolve()
    _validate_input(source)
    if not isinstance(search, str) or search not in SEARCH_MODES:
        raise ValueError("Invalid search mode")
    if type(budget) is not int or not 1 <= budget <= 32:
        raise ValueError("Invalid search budget")
    raw_objective = objective
    norm_objective = normalize_objective(objective)
    if type(timeout) is not int or not 1 <= timeout <= 1800:
        raise ValueError("Timeout must be 1..1800 seconds")
    if (
        type(allow_warnings) is not bool
        or type(allow_tradeoffs) is not bool
        or type(allow_adhesion_risk) is not bool
        or type(allow_non_orthogonal) is not bool
    ):
        raise ValueError("Invalid ranking flags")
    lock_z, no_supports, max_time, max_waste = normalize_constraints(lock_z, no_supports, max_time, max_waste)
    policy = normalize_warning_policy(warning_policy, allow_warnings)
    effective_allow = policy == "allow"
    norm_printer_profile = _normalize_printer_profile(printer_profile)
    norm_repair = normalize_repair_mode(repair)
    norm_multi_plate = normalize_multi_plate_mode(multi_plate)
    supplied_custom = _normalize_custom_rotations(_custom_rotations)
    allowed_orient_names = set(ORIENTATIONS) | set(CUSTOM_ORIENTATIONS)
    if orientations is not None and (not isinstance(orientations, (list, tuple))
                                    or any(not isinstance(o, str) or o not in allowed_orient_names for o in orientations)):
        raise ValueError("Invalid orientations")
    printer_remap_preview = None
    if norm_printer_profile is not None:
        if source.suffix.lower() == ".stl":
            if norm_printer_profile.lower() != "auto":
                raise ValueError("--printer-profile applies to 3MF projects; STL uses --machine/--process/--filament")
            printer_remap_preview = {
                "applied": False,
                "from_printer": None,
                "to_printer": None,
                "reason": "non_3mf_input",
                "bed_size_mm": None,
            }
        else:
            decision = resolve_target_printer(norm_printer_profile, source, orca_exe=_orca_exe)
            printer_remap_preview = {
                "applied": bool(decision["applied"]),
                "from_printer": decision["from_printer"],
                "to_printer": decision["to_printer"],
                "reason": decision["reason"],
                "bed_size_mm": decision["bed_size_mm"],
            }
    if search == "orientation":
        limit = budget
    elif orientations is None and search == "full" and 8 <= budget <= 9:
        limit = 3
    else:
        limit = max(1, min(6, budget // 2))
    orientation_ranking = None
    detected_custom: dict[str, list[float]] = dict(supplied_custom)
    effective_non_ortho = allow_non_orthogonal and (not lock_z)
    if lock_z:
        order = ["original"]
        detected_custom = {}
    elif orientations is None:
        if _include_ranking:
            orientation_ranking = rank_orientations(
                source, objective=norm_objective, allow_non_orthogonal=effective_non_ortho
            )
            order = list(orientation_ranking["recommended_order"])[:limit]
            for k, v in (orientation_ranking.get("custom_rotations") or {}).items():
                detected_custom.setdefault(k, v)
        else:
            order = list(ORIENTATIONS)[:limit]
    else:
        if _include_ranking:
            orientation_ranking = rank_orientations(
                source, objective=norm_objective, allow_non_orthogonal=effective_non_ortho
            )
            for k, v in (orientation_ranking.get("custom_rotations") or {}).items():
                detected_custom.setdefault(k, v)
        for o in orientations:
            if o not in ORIENTATIONS and o not in detected_custom:
                raise ValueError(f"Invalid orientation {o!r}: non-orthogonal face not detected for this model")
        order = list(dict.fromkeys(["original", *orientations]))[:limit]
    active_custom_rotations = {
        o: [round(float(v), 12) for v in detected_custom[o]]
        for o in order
        if o in detected_custom
    }
    mesh_health_summary = None
    if _include_mesh_health:
        try:
            mesh_health_summary = _compact_mesh_health(inspect_mesh_health(source))
        except Exception:
            mesh_health_summary = None
    profiles = {}
    if source.suffix.lower()==".stl":
        _profile_args(machine,process,filament)
        for label,f in zip(("machine","process","filament"),(machine,process,filament)):
            profile_path=Path(f)
            if not profile_path.is_file(): raise FileNotFoundError(f)
            if profile_path.stat().st_size>MAX_METADATA:raise ValueError("Exported profile too large")
            data = profile_path.read_bytes()
            validate_offline_config(json.loads(data.decode("utf-8-sig")))
            profiles[label] = hashlib.sha256(data).hexdigest()
    elif any((machine,process,filament)): raise ValueError("Do not override embedded project profiles")
    v02_params = {"stage1_orientations": order, "search": search, "budget": budget, "objective": raw_objective,
                  "timeout": timeout, "allow_warnings": effective_allow, "allow_tradeoffs": allow_tradeoffs}
    v03_params = {**v02_params, "warning_policy": policy}
    v04_w1_params = {
        "stage1_orientations": order, "search": search, "budget": budget, "objective": norm_objective,
        "timeout": timeout, "allow_warnings": effective_allow, "allow_tradeoffs": allow_tradeoffs,
        "warning_policy": policy, "lock_z": lock_z, "no_supports": no_supports,
        "max_time": max_time, "max_waste": max_waste,
    }
    v04_params = {**v04_w1_params, "allow_adhesion_risk": allow_adhesion_risk}
    v05_w1_params = {**v04_params, "printer_profile": norm_printer_profile, "repair": norm_repair}
    v05_w2_params = {
        **v05_w1_params,
        "allow_non_orthogonal": allow_non_orthogonal,
        "custom_rotations": active_custom_rotations,
    }
    v05_params = {**v05_w2_params, "multi_plate": norm_multi_plate}
    digests = {
        "v02": hashlib.sha256(json.dumps({**v02_params, "profiles": profiles}, sort_keys=True).encode()).hexdigest(),
        "v03": hashlib.sha256(json.dumps({**v03_params, "profiles": profiles}, sort_keys=True).encode()).hexdigest(),
        "v04_w1": hashlib.sha256(json.dumps({**v04_w1_params, "profiles": profiles}, sort_keys=True).encode()).hexdigest(),
        "v04": hashlib.sha256(json.dumps({**v04_params, "profiles": profiles}, sort_keys=True).encode()).hexdigest(),
        "v05_w1": hashlib.sha256(json.dumps({**v05_w1_params, "profiles": profiles}, sort_keys=True).encode()).hexdigest(),
        "v05_w2": hashlib.sha256(json.dumps({**v05_w2_params, "profiles": profiles}, sort_keys=True).encode()).hexdigest(),
        "v05": hashlib.sha256(json.dumps({**v05_params, "profiles": profiles}, sort_keys=True).encode()).hexdigest(),
    }
    plan = {
        **v05_params,
        "input": str(source),
        "input_sha256": _hash(source),
        "params_sha256": digests["v05"],
        "max_slices": len(order) if search == "orientation" else budget,
        "orientation_ranking": orientation_ranking,
        "printer_remap": printer_remap_preview,
        "mesh_health": mesh_health_summary,
    }
    return plan, digests


def build_plan(
    source,
    orientations=None,
    objective="balanced",
    machine=None,
    process=None,
    filament=None,
    timeout=180,
    allow_warnings=False,
    search="orientation",
    budget=18,
    allow_tradeoffs=False,
    warning_policy=None,
    lock_z: bool = False,
    no_supports: bool = False,
    max_time: float | None = None,
    max_waste: float | None = None,
    allow_adhesion_risk: bool = False,
    printer_profile: str | None = None,
    repair: str = DEFAULT_REPAIR_MODE,
    allow_non_orthogonal: bool = True,
    multi_plate: str = DEFAULT_MULTI_PLATE_MODE,
    *,
    orca_exe: Path | None = None,
) -> dict:
    plan, _ = _build_plan_internal(
        source, orientations, objective, machine, process, filament,
        timeout, allow_warnings, search, budget, allow_tradeoffs, warning_policy,
        lock_z, no_supports, max_time, max_waste, allow_adhesion_risk,
        printer_profile=printer_profile, repair=repair,
        allow_non_orthogonal=allow_non_orthogonal,
        multi_plate=multi_plate,
        _orca_exe=orca_exe,
    )
    return plan


def _evaluate_ordered(evaluate, items, workers):
    if workers == 1 or len(items) < 2:
        return [evaluate(item) for item in items]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(evaluate, items))


def optimize(
    source,
    output,
    exe,
    orientations=None,
    objective="balanced",
    machine=None,
    process=None,
    filament=None,
    timeout=180,
    allow_warnings=False,
    runner: Callable = run_slicer,
    search="orientation",
    budget=18,
    allow_tradeoffs=False,
    workers: int = 1,
    warning_policy: str | None = None,
    lock_z: bool = False,
    no_supports: bool = False,
    max_time: float | None = None,
    max_waste: float | None = None,
    allow_adhesion_risk: bool = False,
    printer_profile: str | None = None,
    repair: str = DEFAULT_REPAIR_MODE,
    allow_non_orthogonal: bool = True,
    multi_plate: str = DEFAULT_MULTI_PLATE_MODE,
    *,
    _expected_plan=None,
    _legacy_v02_plan: bool = False,
    _plan_compat: str | None = None,
    _orientation_ranking: dict | None = None,
    _custom_rotations: dict | None = None,
):
    source,output,exe=map(lambda x:Path(x).resolve(),(source,output,exe))
    from .tuning import (
        adhesion_brim_variant,
        ams_variant_note,
        pareto,
        plan_variants,
        rank_candidates,
        same_rigid_shape,
        select_combo_variant,
        validate_variant,
        variant_note,
    )
    if type(workers) is not int or not 1 <= workers <= 4:
        raise ValueError("Workers must be an integer from 1 to 4")
    if type(allow_adhesion_risk) is not bool or type(allow_non_orthogonal) is not bool:
        raise ValueError("Invalid ranking flags")
    norm_objective = normalize_objective(objective)
    lock_z, no_supports, max_time, max_waste = normalize_constraints(lock_z, no_supports, max_time, max_waste)
    policy = normalize_warning_policy(warning_policy, allow_warnings)
    effective_allow = policy == "allow"
    norm_printer_profile = _normalize_printer_profile(printer_profile)
    norm_repair = normalize_repair_mode(repair)
    norm_multi_plate = normalize_multi_plate_mode(multi_plate)
    compat = _plan_compat or ("v02" if _legacy_v02_plan else "v05")
    active_custom_for_check = _custom_rotations
    resolved_order_for_check = orientations
    def checked_plan(include_ranking: bool = True, include_mesh_health: bool = False):
        eff_orients = orientations if include_ranking else resolved_order_for_check
        plan, digests = _build_plan_internal(
            source, eff_orients, objective, machine, process, filament, timeout,
            allow_warnings, search, budget, allow_tradeoffs, warning_policy,
            lock_z, no_supports, max_time, max_waste, allow_adhesion_risk,
            printer_profile=norm_printer_profile, repair=norm_repair,
            allow_non_orthogonal=allow_non_orthogonal,
            multi_plate=norm_multi_plate,
            _include_ranking=include_ranking, _orca_exe=exe,
            _include_mesh_health=include_mesh_health,
            _custom_rotations=active_custom_for_check,
        )
        expected_digest = digests[compat]
        if _expected_plan is not None and (plan["input_sha256"], expected_digest) != _expected_plan:
            raise SliceError("Input or optimization parameters differ from the submitted plan")
        return plan

    plan = checked_plan(include_ranking=(_orientation_ranking is None), include_mesh_health=False)
    orientation_ranking = _orientation_ranking if _orientation_ranking is not None else plan.get("orientation_ranking")
    order = plan["stage1_orientations"]
    resolved_order_for_check = order
    custom_rotations = dict(plan.get("custom_rotations") or {})
    active_custom_for_check = custom_rotations
    before = plan["input_sha256"]
    output.mkdir(parents=True, exist_ok=False)
    candidates=[]
    base=None
    prepared_source=source
    prepared_geometry=None
    expected_profile=None
    input_reset=False
    printer_remap=None
    mesh_repair=None

    working_input = source
    if source.suffix.lower() == ".3mf" and norm_printer_profile is not None:
        remapped_tmp = output / "_remapped-input.3mf"
        printer_remap = remap_project_printer(
            working_input, remapped_tmp, target_printer=norm_printer_profile, orca_exe=exe
        )
        if printer_remap.get("applied"):
            working_input = remapped_tmp
        else:
            remapped_tmp.unlink(missing_ok=True)
    elif norm_printer_profile is not None:
        printer_remap = {
            "applied": False,
            "from_printer": None,
            "to_printer": None,
            "reason": "non_3mf_input",
            "bed_size_mm": None,
        }

    if norm_repair == "off":
        mesh_repair = {"mode": "off", "applied": False, "rolled_back": False, "reason": "disabled"}
    else:
        repaired_tmp = output / (
            "_repaired-input.3mf" if source.suffix.lower() == ".3mf" else "prepared-input.stl"
        )
        if norm_repair == "always":
            r_res = repair_mesh(working_input, repaired_tmp)
            mesh_repair = {"mode": "always", **r_res}
            if r_res.get("applied"):
                working_input = repaired_tmp
            else:
                repaired_tmp.unlink(missing_ok=True)
        else:
            health = inspect_mesh_health(working_input)
            if health.get("needs_repair"):
                r_res = repair_mesh(working_input, repaired_tmp)
                mesh_repair = {"mode": "auto", **r_res}
                if r_res.get("applied"):
                    working_input = repaired_tmp
                else:
                    repaired_tmp.unlink(missing_ok=True)
            else:
                mesh_repair = {
                    "mode": "auto",
                    "applied": False,
                    "rolled_back": False,
                    "reason": "skipped_large_mesh" if health.get("skipped_large_mesh") else "mesh_healthy",
                    "before": health,
                }

    if source.suffix.lower()==".3mf":
        prepared_source=output/"prepared-input.3mf"
        expected_profile,input_reset=prepare_project(working_input,prepared_source)
        for tmp_name in ("_remapped-input.3mf", "_repaired-input.3mf"):
            (output / tmp_name).unlink(missing_ok=True)
    else:
        prepared_source = working_input
    def evaluate_orientation(o):
        work=output/o;work.mkdir()
        (work/"data").mkdir()
        begin=time.monotonic(); metrics=None;err=None
        target=work/"sliced.3mf"
        try:
            candidate_source=prepared_source
            effective_custom=custom_rotations
            if o in custom_rotations:
                candidate_source=work/"rotated-input.3mf"
                if source.suffix.lower()==".3mf":
                    rotate_project(prepared_source,candidate_source,o,custom_rotations=custom_rotations)
                else:
                    orig_lin=(
                        base.geometry["objects"][0].get("linear_transform")
                        if (base and base.geometry.get("objects")) else None
                    )
                    rot_req=custom_rotations[o]
                    if orig_lin is not None and not _is_identity_mat3(orig_lin, tol=1e-6):
                        inv_orig=_mat3_inv(orig_lin)
                        if inv_orig is not None:
                            rot_req=list(_mat3_mul(rot_req, inv_orig))
                    effective_custom={o: rot_req}
                    rotate_project(Path(original.path),candidate_source,o,custom_rotations=effective_custom)
                args=build_command(exe,candidate_source,work,"original",None,None,None,timeout=timeout)
            else:
                if source.suffix.lower()==".3mf" and o!="original":
                    candidate_source=work/"rotated-input.3mf"
                    item_bounds=[obj["bounds_mm"] for obj in prepared_geometry["objects"]] if prepared_geometry is not None else None
                    rotate_project(prepared_source,candidate_source,o,item_bounds=item_bounds)
                args=build_command(exe,candidate_source,work,o,machine,process,filament,timeout=timeout)
            metrics=_slice_candidate(args,work,timeout,runner,exe)
            if expected_profile is not None:
                from .tuning import _equal
                for k,v in metrics.profile.items():
                    source_key=k.removesuffix("_sha256") if k.removesuffix("_sha256") in SCRIPT_KEYS else k
                    if source_key not in expected_profile or expected_profile[source_key] is None:continue
                    expected=_script_digest(expected_profile[source_key]) if source_key in SCRIPT_KEYS else expected_profile[source_key]
                    if not _equal(expected,v,k):
                        raise SliceError(f"Embedded profile changed {k}: wanted {expected!r}, got {v!r}")
            if o!="original":
                ref_geometry=prepared_geometry if prepared_geometry is not None else base.geometry
                if (metrics.object_count,metrics.filament_ids,metrics.profile,metrics.generator,metrics.geometry["mesh_signatures"])!=(base.object_count,base.filament_ids,base.profile,base.generator,base.geometry["mesh_signatures"]):
                    raise SliceError("Candidate changed object count, used filaments, effective profile, mesh/paint signature or engine")
                if not same_dimensions(
                    ref_geometry,
                    metrics.geometry,
                    o,
                    allow_inplane_rotation=True,
                    custom_rotations=effective_custom if o in effective_custom else None,
                ) or not same_rigid_shape(base.geometry,metrics.geometry):
                    raise SliceError("Candidate dimensions changed beyond the requested rigid rotation")
        except (SliceError,GeometryError,OSError,ValueError,KeyError,zipfile.BadZipFile) as exc: err=str(exc)
        return Candidate(o,str(target),metrics,err,round(time.monotonic()-begin,3))
    original = evaluate_orientation("original")
    candidates.append(original)
    if not original.error:
        base = original.metrics
        if source.suffix.lower()==".3mf" and len(order)>1:
            prepared_geometry=inspect_geometry(prepared_source,require_on_bed=False)
        candidates.extend(_evaluate_ordered(evaluate_orientation, order[1:], workers))
    if search!="orientation" and len(candidates)<budget:
        # Explore from the best measured orientation, even if it carries a
        # baseline warning (warning policy still controls the final recommendation).
        anchor_policy = "allow" if policy == "allow" else "no-new"
        best_stage1 = rank_candidates(
            candidates, norm_objective, False, True,
            warning_policy=anchor_policy, no_supports=no_supports, max_time=max_time, max_waste=max_waste,
            allow_adhesion_risk=True,
        )
        if best_stage1 is None:
            best_stage1 = rank_candidates(
                candidates, norm_objective, False, True,
                warning_policy=anchor_policy, allow_adhesion_risk=True,
            )
        anchor = rank_candidates(
            candidates, norm_objective, False, True,
            warning_policy=anchor_policy, no_supports=no_supports, max_time=max_time, max_waste=max_waste,
            allow_adhesion_risk=allow_adhesion_risk,
        )
        if anchor is None:
            anchor = best_stage1
        if anchor and anchor.metrics:
            from .tuning import Variant
            def evaluate(v, target_anchor=anchor):
                work=output/v.name;work.mkdir();(work/"data").mkdir();begin=time.monotonic();metrics=None;err=None
                target=work/"sliced.3mf"
                try:
                    candidate_source=Path(target_anchor.path)
                    if v.plate_groups is not None:
                        candidate_source=work/"split-input.3mf"
                        item_bounds=[obj["bounds_mm"] for obj in target_anchor.metrics.geometry["objects"]]
                        split_project_plates(Path(target_anchor.path),candidate_source,v.plate_groups,item_bounds=item_bounds)
                    elif v.item_orientations is not None:
                        candidate_source=work/"rotated-input.3mf"
                        item_bounds=[obj["bounds_mm"] for obj in target_anchor.metrics.geometry["objects"]]
                        rotate_project_items(Path(target_anchor.path),candidate_source,v.item_orientations,item_bounds=item_bounds)
                    elif v.item_index is not None:
                        candidate_source=work/"rotated-input.3mf"
                        item_bounds=[obj["bounds_mm"] for obj in target_anchor.metrics.geometry["objects"]]
                        rotate_project(Path(target_anchor.path),candidate_source,v.orientation,v.item_index,item_bounds=item_bounds)
                    args=build_command(exe,candidate_source,work,"original",None,None,None,arrange=v.arrange,overrides=v.overrides,timeout=timeout)
                    metrics=_slice_candidate(args,work,timeout,runner,exe);validate_variant(target_anchor.metrics,metrics,v)
                except (SliceError,GeometryError,OSError,ValueError,KeyError,zipfile.BadZipFile) as exc:err=str(exc)
                return Candidate(v.name,str(target),metrics,err,round(time.monotonic()-begin,3),v.group,v.review_required,v.overrides,target_anchor.orientation,v.combo_sources)

            def _needs_brim(cand):
                if not cand or not cand.metrics or not isinstance(cand.metrics.first_layer, dict):
                    return False
                b_fl = base.first_layer if (base and cand.orientation != "original") else None
                return needs_adhesion_brim(cand.metrics.first_layer, b_fl)

            brim_pair = None
            for cand_check in (best_stage1, anchor):
                if _needs_brim(cand_check):
                    b_fl = base.first_layer if (base and cand_check.orientation != "original") else None
                    brim_v = adhesion_brim_variant(cand_check.metrics, baseline_first_layer=b_fl)
                    if brim_v is not None:
                        brim_pair = (brim_v, cand_check)
                        break

            item_rankings = None
            multi_plate_plan = None
            if anchor.metrics.object_count >= 2 and source.suffix.lower() == ".3mf":
                if not lock_z:
                    try:
                        item_rankings = rank_item_orientations(Path(anchor.path), objective=norm_objective, lock_z=lock_z)
                    except (GeometryError, OSError, ValueError, zipfile.BadZipFile):
                        item_rankings = None
                if norm_multi_plate == "auto":
                    try:
                        multi_plate_plan = plan_multi_plate_split(Path(anchor.path))
                    except (GeometryError, OSError, ValueError, zipfile.BadZipFile):
                        multi_plate_plan = None

            remaining=budget-len(candidates)
            brim_slots = 1 if (brim_pair is not None and remaining >= 1) else 0
            reserve=1 if search in ("full", "settings") and (remaining - brim_slots)>=3 else 0
            planned=plan_variants(
                anchor.metrics,
                search,
                max(0, remaining - brim_slots),
                lock_z=lock_z,
                objective=norm_objective,
                item_rankings=item_rankings,
                multi_plate_plan=multi_plate_plan,
            )
            stage2_tasks = []
            if brim_pair is not None and brim_slots:
                stage2_tasks.append(brim_pair)
            planned_prefix = max(0, remaining - brim_slots - reserve)
            for v in planned[:planned_prefix]:
                stage2_tasks.append((v, anchor))
            candidates.extend(_evaluate_ordered(lambda pair: evaluate(pair[0], pair[1]), stage2_tasks, workers))
            if reserve and len(candidates)<budget:
                combo_var = select_combo_variant(
                    candidates,
                    anchor,
                    base,
                    norm_objective,
                    warning_policy=policy,
                    no_supports=no_supports,
                    max_time=max_time,
                    max_waste=max_waste,
                    allow_adhesion_risk=allow_adhesion_risk,
                )
                if combo_var is not None:
                    candidates.append(evaluate(combo_var, anchor))
                elif len(planned) > planned_prefix:
                    candidates.append(evaluate(planned[planned_prefix], anchor))
    if _expected_plan is not None:
        checked_plan(include_ranking=False)
    elif _hash(source)!=before:
        raise SliceError("Input was modified during comparison; refusing to publish a winner")
    winner=select_winner(
        candidates, norm_objective, effective_allow, allow_tradeoffs,
        warning_policy=policy, no_supports=no_supports, max_time=max_time, max_waste=max_waste,
        allow_adhesion_risk=allow_adhesion_risk,
    )
    if winner:
        shutil.copyfile(winner.path,output/"best.3mf")
        # A separate editable project avoids the standalone G-code viewer and
        # forces a fresh GUI slice. The analytical winner retains its statistics.
        write_project(Path(winner.path),output/"best-project.3mf",project_config(Path(winner.path)),strip_slice=True)
    baseline_profile = base.profile if base else {}
    baseline_warnings = sorted(_warning_set(base.warnings)) if base else []
    base_first_layer = base.first_layer if base else None
    best_review = select_review_alternative(
        candidates, winner, norm_objective, effective_allow, allow_tradeoffs,
        warning_policy=policy, no_supports=no_supports, max_time=max_time, max_waste=max_waste,
        allow_adhesion_risk=allow_adhesion_risk,
    )
    review_alternative = None
    if best_review and base:
        bm = best_review.metrics
        review_alternative = {
            "name": best_review.orientation,
            "group": best_review.group,
            "profile_diff": _profile_diff(baseline_profile, bm.profile),
            "seconds": bm.seconds,
            "grams": bm.grams,
            "support_grams": bm.support_grams,
            "flush_grams": bm.flush_grams,
            "waste_grams": bm.waste_grams,
            "changes": bm.changes,
            "sliced_3mf": str(Path(best_review.path)),
            "vs_baseline": {
                "time_percent": round(100 * (base.seconds - bm.seconds) / base.seconds, 2),
                "material_percent": round(100 * (base.grams - bm.grams) / base.grams, 2),
            },
        }
        if base.waste_grams > 0:
            review_alternative["waste_saved_percent"] = round(100 * (base.waste_grams - bm.waste_grams) / base.waste_grams, 2)
        if best_review.combo_sources:
            review_alternative["combo_sources"] = list(best_review.combo_sources)
        if bm.plate_count > 1:
            review_alternative["plate_count"] = bm.plate_count
            if bm.plates:
                review_alternative["plates"] = [dict(p) for p in bm.plates]
        note = variant_note(best_review.orientation, best_review.combo_sources, plate_count=bm.plate_count)
        if note:
            review_alternative["note"] = note
        if bm.first_layer is not None:
            r_blocked, r_assess = evaluate_adhesion_block(
                best_review.orientation, bm.first_layer, base_first_layer,
                allow_adhesion_risk=allow_adhesion_risk, allow_tradeoffs=allow_tradeoffs,
            )
            if r_blocked or r_assess["adhesion_risk"] in ("medium", "high"):
                review_alternative["adhesion_risk"] = r_assess["adhesion_risk"]
                review_alternative["adhesion_reasons"] = r_assess["adhesion_reasons"]
                review_alternative["adhesion_blocked"] = r_blocked
        if winner and winner.metrics:
            wm = winner.metrics
            review_alternative["vs_winner"] = {
                "time_percent": round(100 * (wm.seconds - bm.seconds) / wm.seconds, 2),
                "material_percent": round(100 * (wm.grams - bm.grams) / wm.grams, 2),
            }
    report_candidates = []
    for c in candidates:
        inherited, added = classify_warnings(base.warnings, c.metrics.warnings) if c.metrics and base else ([], [])
        violations = (
            evaluate_constraints(c.metrics, no_supports=no_supports, max_time=max_time, max_waste=max_waste)
            if c.metrics and not c.error else []
        )
        if c.metrics and not c.error and c.metrics.first_layer is not None:
            adhesion_blocked, adhesion_assess = evaluate_adhesion_block(
                c.orientation, c.metrics.first_layer, base_first_layer,
                allow_adhesion_risk=allow_adhesion_risk, allow_tradeoffs=allow_tradeoffs,
            )
            adhesion_risk = adhesion_assess["adhesion_risk"]
            adhesion_reasons = adhesion_assess["adhesion_reasons"]
        else:
            adhesion_blocked = False
            adhesion_risk = None
            adhesion_reasons = []
        cand_entry = {
            **asdict(c),
            "profile_diff": _profile_diff(baseline_profile, c.metrics.profile) if c.metrics and base else {},
            "geometry_verified": c.metrics is not None and not c.error,
            "inherited_warnings": inherited,
            "warnings_added": added,
            "constraint_violations": violations,
            "first_layer": c.metrics.first_layer if c.metrics else None,
            "adhesion_risk": adhesion_risk,
            "adhesion_reasons": adhesion_reasons,
            "adhesion_blocked": adhesion_blocked,
        }
        if c.combo_sources:
            cand_entry["combo_sources"] = list(c.combo_sources)
        else:
            cand_entry.pop("combo_sources", None)
        report_candidates.append(cand_entry)
    report={"schema":3,"baseline_profile":baseline_profile,"baseline_warnings":baseline_warnings,
            "unverified":list(UNVERIFIED),"input":str(source),"input_sha256":before,"slicer":str(exe),
            "objective":norm_objective,"lock_z":lock_z,"no_supports":no_supports,"max_time":max_time,"max_waste":max_waste,
            "allow_adhesion_risk":allow_adhesion_risk,
            "allow_non_orthogonal":allow_non_orthogonal,"custom_rotations":custom_rotations,
            "multi_plate":norm_multi_plate,
            "printer_profile":norm_printer_profile,"repair":norm_repair,
            "printer_remap":printer_remap,"mesh_repair":mesh_repair,
            "orientation_ranking":orientation_ranking,
            "warning_policy":policy,"allow_warnings":effective_allow,"allow_tradeoffs":allow_tradeoffs,"search":search,"budget":budget,
            "pareto":pareto(
                candidates, effective_allow, allow_tradeoffs,
                warning_policy=policy, no_supports=no_supports, max_time=max_time, max_waste=max_waste,
                allow_adhesion_risk=allow_adhesion_risk,
            ),"winner":winner.orientation if winner else None,
            "review_alternative":review_alternative,
            "best_3mf":str(output/"best.3mf") if winner else None,
            "best_project_3mf":str(output/"best-project.3mf") if winner else None,
            "estimate_scope":"OrcaSlicer CLI estimate; match the installed GUI printer vendor before comparing times; not a measured print",
            "project_compatibility":{"input_reset_added":input_reset,"resliced_candidates":[c.orientation for c in candidates if (output/c.orientation/"compatibility").is_dir()]},
            "candidates":report_candidates}
    if base:
        source_count=binary_stl_triangle_count(source)
        report["source_triangles"]=source_count
        report["baseline_triangles"]=sum(o["triangles"] for o in base.geometry["objects"])
        if source_count is not None:report["import_triangle_delta"]=report["baseline_triangles"]-source_count
    if winner and base:
        report["time_saved_percent"]=round(100*(base.seconds-winner.metrics.seconds)/base.seconds,2)
        report["material_saved_percent"]=round(100*(base.grams-winner.metrics.grams)/base.grams,2)
    _save_report(output,report)
    return report


UNVERIFIED = ("physical_adhesion", "surface_finish", "overhang_quality", "structural_strength")


def _profile_diff(before, after):
    return {key: {"before": before.get(key), "after": after.get(key)}
            for key in sorted(before.keys() | after.keys())
            if key not in before or key not in after or before[key] != after[key]}


def inspect_source(path: Path, *, orca_exe: Path | None = None) -> dict:
    path = Path(path)
    _validate_input(path)
    if path.suffix.lower() == ".stl":
        mesh_health = _compact_mesh_health(inspect_mesh_health(path))
        return {"mode": "stl_preflight", "path": str(path), "size_bytes": path.stat().st_size,
                "triangles": binary_stl_triangle_count(path), "mesh_health": mesh_health}
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        sliced = any(re.fullmatch(r"Metadata/plate_\d+\.(gcode|statistics\.json)", name) for name in names)
        if not sliced and "Metadata/slice_info.config" in names:
            raw = _read(archive, "Metadata/slice_info.config")
            if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
                raise SliceError("Invalid slice XML")
            try:
                sliced = bool(ET.fromstring(raw).findall("plate"))
            except ET.ParseError:
                sliced = True
    if sliced:
        return {"mode": "sliced", "path": str(path), "metrics": asdict(read_metrics(path))}
    cfg = project_config(path)
    objects = inspect_geometry(path)["objects"]
    mesh_health = _compact_mesh_health(inspect_mesh_health(path))
    result = {
        "mode": "project_preflight",
        "path": str(path),
        "printer_model": cfg["printer_model"],
        "printer_settings_id": cfg.get("printer_settings_id"),
        "filament_type": cfg["filament_type"],
        "filament_colour": cfg.get("filament_colour"),
        "object_count": len(objects),
        "triangles": sum(obj["triangles"] for obj in objects),
        "has_post_process": False,
        "mesh_health": mesh_health,
    }
    try:
        with zipfile.ZipFile(path) as archive:
            if "Metadata/model_settings.config" in archive.namelist():
                ms_raw = _read(archive, "Metadata/model_settings.config")
                if b"<!DOCTYPE" not in ms_raw.upper() and b"<!ENTITY" not in ms_raw.upper():
                    plate_els = ET.fromstring(ms_raw).findall("plate")
                    if len(plate_els) >= 2:
                        result["plate_count"] = len(plate_els)
    except Exception:
        pass
    try:
        from .doctor import locate_engine
        exe = Path(orca_exe) if orca_exe is not None else locate_engine()
    except FileNotFoundError:
        exe = None
    if exe is not None and exe.is_file():
        try:
            sup = check_project_printer_support(path, orca_exe=exe)
            result["printer_supported_locally"] = bool(sup["printer_supported_locally"])
            if sup["compatibility_issues"]:
                result["printer_compatibility_issues"] = list(sup["compatibility_issues"])
        except Exception:
            pass
    return result


def verify_target(target: Path, source: Path | None = None, *, check_report_source=True) -> dict:
    target = Path(target)
    checks = []

    def check(name, operation):
        try:
            value = operation()
        except (ValueError, KeyError, TypeError, OSError, RuntimeError, zipfile.BadZipFile) as exc:
            checks.append({"name": name, "ok": False, "error": str(exc)})
            return None
        checks.append({"name": name, "ok": True})
        return value

    def child(name):
        path = target / name
        if not path.resolve().is_relative_to(target.resolve()):
            raise ValueError("Artifact outside run directory")
        return path

    if target.is_dir():
        def read_report():
            report = json.loads(child("report.json").read_text(encoding="utf-8"))
            if not isinstance(report, dict) or not re.fullmatch(r"[a-fA-F0-9]{64}", report.get("input_sha256", "")):
                raise ValueError("Invalid run report")
            return report
        report = check("report", read_report)
        def verify_slice():
            path = child("best.3mf")
            _validate_input(path)
            return read_metrics(path)
        check("best_3mf", verify_slice)
        def verify_project():
            path = child("best-project.3mf")
            info = inspect_source(path)
            if info["mode"] != "project_preflight":
                raise ValueError("Editable project contains slice data")
            if project_config(path) != project_config(child("best.3mf")):
                raise ValueError("Editable project settings differ from winner")
        check("best_project_3mf", verify_project)
        if report is not None:
            def verify_source():
                path = Path(source if source is not None else report["input"])
                if source is None and not path.is_file():
                    return False
                if _hash(path) != report["input_sha256"]:
                    raise ValueError("Input hash mismatch")
                return True
            if source is not None or (check_report_source and report.get("input")):
                if check("input_sha256", verify_source) is False:
                    checks[-1]["skipped"] = "Source unavailable"
    else:
        def verify_file():
            if target.suffix.lower() != ".3mf":
                raise ValueError("Expected a 3MF artifact or run directory")
            return inspect_source(target)["mode"]
        mode = check("artifact", verify_file)
        if mode:
            checks[-1]["mode"] = mode
    return {"ok": all(c["ok"] for c in checks), "target": str(target), "checks": checks,
            "unverified": list(UNVERIFIED)}


def export_candidate(run_dir: Path, candidate_name: str, out_path: Path | None = None) -> dict:
    """Export an already-sliced, geometry-verified candidate as an editable project 3MF."""
    run_dir = Path(run_dir).resolve()
    if not run_dir.is_dir():
        raise ValueError(f"Run directory not found: {run_dir}")
    report_path = run_dir / "report.json"
    if not report_path.is_file():
        raise ValueError(f"Missing report.json in run directory: {run_dir}")
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if not isinstance(report, dict) or not isinstance(report.get("candidates"), list):
        raise ValueError("Invalid report.json structure")
    entry = next(
        (
            c for c in report["candidates"]
            if isinstance(c, dict) and (c.get("orientation") == candidate_name or c.get("name") == candidate_name)
        ),
        None,
    )
    if entry is None:
        raise ValueError(f"Candidate not found in report.json: {candidate_name}")
    if entry.get("error"):
        raise ValueError(f"Candidate {candidate_name} failed: {entry['error']}")
    if entry.get("geometry_verified") is not True:
        raise ValueError(f"Candidate {candidate_name} did not pass geometry verification")
    sliced_path = (run_dir / candidate_name / "sliced.3mf").resolve()
    if not sliced_path.is_relative_to(run_dir):
        raise ValueError(f"Invalid candidate path: {candidate_name}")
    if not sliced_path.is_file():
        raise ValueError(f"Missing sliced.3mf for candidate {candidate_name}: {sliced_path}")
    if out_path is None:
        dest = (run_dir / f"{candidate_name}-project.3mf").resolve()
        if not dest.is_relative_to(run_dir):
            raise ValueError(f"Invalid output path for candidate: {candidate_name}")
    else:
        dest = Path(out_path).resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
    cfg = project_config(sliced_path)
    validate_offline_config(cfg)
    write_project(sliced_path, dest, cfg, strip_slice=True)
    return {
        "ok": True,
        "candidate": candidate_name,
        "group": entry.get("group", "orientation"),
        "review": bool(entry.get("review_required", False)),
        "profile_diff": dict(entry.get("profile_diff") or {}),
        "source_sliced_3mf": str(sliced_path),
        "output_project_3mf": str(dest),
        "output_sha256": _hash(dest),
    }


def diff_slices(baseline: Path, candidate: Path) -> dict:
    a, b = read_metrics(Path(baseline)), read_metrics(Path(candidate))
    keys = ("seconds", "grams", "model_grams", "support_grams", "flush_grams",
            "tower_grams", "waste_grams", "changes")
    base_w, cand_w = _warning_set(a.warnings), _warning_set(b.warnings)
    return {"deltas": {key: getattr(b, key) - getattr(a, key) for key in keys},
            "warnings_added": sorted(cand_w - base_w),
            "warnings_removed": sorted(base_w - cand_w),
            "profile_diff": _profile_diff(a.profile, b.profile)}
