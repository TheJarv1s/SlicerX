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
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable
from xml.etree import ElementTree as ET
from .geometry import inspect_geometry, GeometryError, rotate_project, same_dimensions

ORIENTATIONS = {
    "original": (), "x90": ("--rotate-x", "90"), "x-90": ("--rotate-x", "-90"),
    "y90": ("--rotate-y", "90"), "y-90": ("--rotate-y", "-90"), "x180": ("--rotate-x", "180"),
}
MAX_METADATA = 24 * 1024 * 1024
MAX_INPUT = 512 * 1024 * 1024
OBJECTIVES = {"balanced", "time", "material", "waste"}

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
    """Read verified statistics and slice_info from a sliced project (one plate)."""
    try:
        with zipfile.ZipFile(path) as z:
            names=z.namelist()
            if len(names)!=len(set(names)): raise SliceError("Duplicate archive entry")
            stats=[n for n in names if re.fullmatch(r"Metadata/plate_[0-9]+\.statistics\.json",n)]
            if len(stats)!=1: raise SliceError("Expected exactly one sliced plate with Orca statistics")
            prefix=stats[0].removesuffix(".statistics.json")
            if prefix+".gcode" not in names or z.getinfo(prefix+".gcode").file_size==0:
                raise SliceError("Missing G-code: no validated slice")
            raw=_read(z,"Metadata/slice_info.config")
            if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
                raise SliceError("Invalid slice XML")
            plates=ET.fromstring(raw).findall("plate")
            if len(plates)!=1: raise SliceError("Expected one plate in slice_info")
            plate=plates[0]
            meta={m.get("key"):m.get("value") for m in plate.findall("metadata")}
            if meta.get("outside")!="false": raise SliceError("Out-of-bed or missing placement confirmation")
            objects=plate.findall("object")
            if not objects or any(o.get("skipped")!="false" for o in objects):
                raise SliceError("Model missing or skipped")
            warnings=tuple(f"{w.get('msg','unknown')} [level {w.get('level','?')}]" for w in plate.findall("warning"))
            data=json.loads(_read(z,stats[0]))
            if data.get("units",{}).get("time")!="s" or data.get("units",{}).get("weight")!="g":
                raise SliceError("Unexpected statistics units")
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
            cfg=json.loads(_read(z,"Metadata/project_settings.config"))
            profile={k:cfg.get(k) for k in ("printer_model","printer_settings_id","print_settings_id","nozzle_diameter","curr_bed_type","filament_settings_id","filament_type","filament_colour","layer_height","initial_layer_print_height","wall_loops","top_shell_layers","bottom_shell_layers","top_shell_thickness","bottom_shell_thickness","sparse_infill_density","sparse_infill_pattern","enable_support","support_type","support_style","support_on_build_plate_only","support_threshold_angle","support_top_z_distance","support_bottom_z_distance","support_interface_top_layers","support_interface_bottom_layers","support_filament","support_interface_filament","enable_prime_tower","flush_into_infill","flush_into_support","flush_multiplier","print_sequence","fuzzy_skin","fuzzy_skin_thickness","fuzzy_skin_point_distance","seam_position","outer_wall_speed","inner_wall_speed","travel_speed","nozzle_temperature","textured_plate_temp","bed_temperature","scale")}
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
            return Metrics(seconds,grams,components["model"],components["support"],components["prime_tower"],components["flush"],int(changes),warnings,str(data["generator"]),len(objects),ids,profile,geometry)
    except SliceError: raise
    except (OSError,ValueError,TypeError,KeyError,AttributeError,zipfile.BadZipFile,ET.ParseError,RuntimeError) as exc:
        raise SliceError(f"Invalid slice artifact: {exc}") from exc

def eligible_candidates(candidates,allow_warnings=False,allow_tradeoffs=False):
    base=next((c.metrics for c in candidates if c.orientation=="original" and c.metrics and not c.error),None)
    if base is None:return []
    permitted=set(base.warnings) if allow_warnings else set()
    return [c for c in candidates if c.metrics and not c.error and set(c.metrics.warnings).issubset(permitted) and (allow_tradeoffs or not c.review_required)]

def select_winner(candidates, objective="balanced", allow_warnings=False, allow_tradeoffs=False):
    if objective not in OBJECTIVES: raise ValueError(f"Unknown objective: {objective}")
    valid=eligible_candidates(candidates,allow_warnings,allow_tradeoffs)
    if not valid: return None
    base=next((c.metrics for c in candidates if c.orientation=="original" and c.metrics and not c.error),None)
    if base is None: return None  # do not promise improvement without a baseline
    def score(c):
        m=c.metrics
        if objective=="time": return (m.seconds,m.grams,m.waste_grams,c.orientation!="original")
        if objective=="material": return (m.grams,m.seconds,m.waste_grams,c.orientation!="original")
        if objective=="waste": return (m.waste_grams,m.grams,m.seconds,c.orientation!="original")
        return (m.seconds/base.seconds + m.grams/base.grams,m.waste_grams,c.orientation!="original")
    return min(valid,key=score)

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

def _hash(path):
    with path.open("rb") as f: return hashlib.file_digest(f,"sha256").hexdigest()

def binary_stl_triangle_count(source):
    if source.suffix.lower()!=".stl":return None
    if source.stat().st_size<84:return None
    with source.open("rb") as f:
        f.seek(80);count=struct.unpack("<I",f.read(4))[0]
    return count if source.stat().st_size==84+50*count else None

def _validate_input(source):
    if not source.is_file(): raise FileNotFoundError(source)
    if not 0<source.stat().st_size<=MAX_INPUT: raise ValueError("Input file size outside supported range (512 MiB)")
    if source.suffix.lower()==".3mf":
        try:
            with zipfile.ZipFile(source) as z:
                if "Metadata/project_settings.config" not in z.namelist():
                    raise ValueError("3MF must be saved as native Orca/Bambu project with embedded settings")
                cfg=json.loads(_read(z,"Metadata/project_settings.config"))
                if not cfg.get("printer_model") or not cfg.get("filament_type"):
                    raise ValueError("3MF has no printer/filament settings")
                if len(z.namelist())>10000 or len(z.namelist())!=len(set(z.namelist())) or sum(x.file_size for x in z.infolist())>2*1024**3:
                    raise ValueError("Input archive too large or ambiguous")
        except (zipfile.BadZipFile,KeyError,SyntaxError) as e:
            raise ValueError("Invalid 3MF") from e

def _save_report(directory, report):
    (directory/"report.json").write_text(json.dumps(report,indent=2,ensure_ascii=False),encoding="utf-8")
    rows=["# SlicerX offline comparison","","Estimates from actual OrcaSlicer slicing, not measured print results.",
          f"Objective: {report['objective']}; selected: {report['winner'] or 'none'}", "",
          "| Orientation | Time (s) | Filament (g) | AMS flush (g) | Prime tower (g) | Supports (g) | Changes | Status |",
          "|---|---:|---:|---:|---:|---:|---:|---|"]
    for c in report["candidates"]:
        m=c["metrics"]
        if not m: rows.append(f"| {c['orientation']} | — | — | — | — | — | — | {str(c['error']).replace('|','/')} |")
        else:
            status=c["error"] or "; ".join(m["warnings"]) or "sliced"
            if c.get("review_required"):status+="; REVIEW: "+str(c.get("overrides") or "settings/layout tradeoff")
            rows.append(f"| {c['orientation']} | {m['seconds']:.1f} | {m['grams']:.3f} | {m['flush_grams']:.3f} | {m['tower_grams']:.3f} | {m['support_grams']:.3f} | {m['changes']} | {status.replace('|','/')} |")
    rows.append("\nInput unchanged. Orientation may change strength/surface quality; inspect the result in Orca before printing. Warnings are never silently discarded. Settings marked REVIEW need explicit approval to rank. Pareto options: "+", ".join(report.get("pareto",[]))+".")
    (directory/"report.md").write_text("\n".join(rows)+"\n",encoding="utf-8")

def optimize(source,output,exe,orientations=None,objective="balanced",machine=None,process=None,filament=None,
             timeout=180,allow_warnings=False,runner:Callable=run_slicer,search="orientation",budget=18,allow_tradeoffs=False):
    source,output,exe=map(lambda x:Path(x).resolve(),(source,output,exe))
    from .tuning import SEARCH_MODES, plan_variants, validate_variant, rank_candidates, pareto, same_rigid_shape
    _validate_input(source)
    if search not in SEARCH_MODES or not isinstance(budget,int) or isinstance(budget,bool) or not 1<=budget<=32 or not isinstance(allow_tradeoffs,bool):raise ValueError("Invalid search options")
    if objective not in OBJECTIVES: raise ValueError("Invalid objective")
    if not 1<=timeout<=1800: raise ValueError("Timeout must be 1..1800 seconds")
    order=list(dict.fromkeys(["original",*(orientations or ORIENTATIONS)]))
    if any(o not in ORIENTATIONS for o in order): raise ValueError("Invalid orientation")
    order=order[:budget if search=="orientation" else max(1,min(6,budget//2))]
    if source.suffix.lower()==".stl":
        _profile_args(machine,process,filament)
        for f in (machine,process,filament):
            if not Path(f).is_file(): raise FileNotFoundError(f)
    elif any((machine,process,filament)): raise ValueError("Do not override embedded project profiles")
    if output.exists(): raise FileExistsError(f"Output directory already exists: {output}")
    before=_hash(source)
    output.mkdir(parents=True,exist_ok=False)
    candidates=[]
    base=None
    for o in order:
        work=output/o;work.mkdir()
        (work/"data").mkdir()
        begin=time.monotonic(); metrics=None;err=None
        target=work/"sliced.3mf"
        try:
            candidate_source=source
            if source.suffix.lower()==".3mf" and o!="original":
                candidate_source=work/"rotated-input.3mf"
                rotate_project(source,candidate_source,o)
            args=build_command(exe,candidate_source,work,o,machine,process,filament,timeout=timeout)
            code,log=runner(args,work,timeout)
            (work/"slicer.log").write_text(log,encoding="utf-8")
            if code!=0: raise SliceError(f"OrcaSlicer exit {code}; see slicer.log")
            if not target.is_file(): raise SliceError("Slicer exited without requested artifact")
            metrics=read_metrics(target)
            if o=="original": base=metrics
            elif base is None: raise SliceError("No valid baseline for comparison")
            elif (metrics.object_count,metrics.filament_ids,metrics.profile,metrics.generator,metrics.geometry["mesh_signatures"])!=(base.object_count,base.filament_ids,base.profile,base.generator,base.geometry["mesh_signatures"]):
                raise SliceError("Candidate changed object count, used filaments, effective profile, mesh/paint signature or engine")
            elif not same_dimensions(base.geometry,metrics.geometry,o) or not same_rigid_shape(base.geometry,metrics.geometry):
                raise SliceError("Candidate dimensions changed beyond the requested rigid rotation")
        except (SliceError,GeometryError,OSError) as exc: err=str(exc)
        candidates.append(Candidate(o,str(target),metrics,err,round(time.monotonic()-begin,3)))
    if search!="orientation" and len(candidates)<budget:
        # Explore from the best measured orientation, even if it carries a
        # warning (warning policy still controls the final recommendation).
        anchor=rank_candidates(candidates,objective,True,True)
        if anchor and anchor.metrics:
            from .tuning import Variant
            def evaluate(v):
                work=output/v.name;work.mkdir();(work/"data").mkdir();begin=time.monotonic();metrics=None;err=None
                target=work/"sliced.3mf"
                try:
                    candidate_source=Path(anchor.path)
                    if v.item_index is not None:
                        candidate_source=work/"rotated-input.3mf"
                        rotate_project(Path(anchor.path),candidate_source,v.orientation,v.item_index)
                    args=build_command(exe,candidate_source,work,"original",None,None,None,arrange=v.arrange,overrides=v.overrides,timeout=timeout)
                    code,log=runner(args,work,timeout);(work/"slicer.log").write_text(log,encoding="utf-8")
                    if code!=0:raise SliceError(f"OrcaSlicer exit {code}; see slicer.log")
                    if not target.is_file():raise SliceError("Slicer exited without requested artifact")
                    metrics=read_metrics(target);validate_variant(anchor.metrics,metrics,v)
                except (SliceError,GeometryError,OSError) as exc:err=str(exc)
                candidates.append(Candidate(v.name,str(target),metrics,err,round(time.monotonic()-begin,3),v.group,v.review_required,v.overrides,anchor.orientation))
            remaining=budget-len(candidates)
            reserve=1 if search=="full" and remaining>=4 else 0
            planned=plan_variants(anchor.metrics,search,remaining)
            for v in planned[:remaining-reserve]:evaluate(v)
            if reserve and len(candidates)<budget:
                def score(c):
                    m=c.metrics
                    if objective=="time":return (m.seconds,m.grams)
                    if objective=="material":return (m.grams,m.seconds)
                    if objective=="waste":return (m.waste_grams,m.grams,m.seconds)
                    return (m.seconds/anchor.metrics.seconds+m.grams/anchor.metrics.grams,)
                supports=[c for c in candidates if c.group=="support" and c.metrics and not c.error]
                settings=[c for c in candidates if c.group=="settings" and c.metrics and not c.error]
                if supports and settings:
                    a=min(supports,key=score);b=min(settings,key=score)
                    evaluate(Variant("combined-support-settings","combined",overrides={**a.overrides,**b.overrides},review_required=True))
                elif len(planned)>remaining-reserve:evaluate(planned[remaining-reserve])
    if _hash(source)!=before:
        raise SliceError("Input was modified during comparison; refusing to publish a winner")
    winner=select_winner(candidates,objective,allow_warnings,allow_tradeoffs)
    if winner: shutil.copyfile(winner.path,output/"best.3mf")
    report={"schema":2,"input":str(source),"input_sha256":before,"slicer":str(exe),"objective":objective,
            "allow_warnings":allow_warnings,"allow_tradeoffs":allow_tradeoffs,"search":search,"budget":budget,"pareto":pareto(candidates,allow_warnings,allow_tradeoffs),"winner":winner.orientation if winner else None,
            "best_3mf":str(output/"best.3mf") if winner else None,
            "candidates":[asdict(c) for c in candidates]}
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
