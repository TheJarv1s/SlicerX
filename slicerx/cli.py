"""Command line entrypoint for SlicerX."""
import argparse
import json
import os
import shutil
import sys
from pathlib import Path
from .engine import ORIENTATIONS, OBJECTIVES, SliceError, optimize, read_metrics
from dataclasses import asdict
from .tuning import SEARCH_MODES

def locate_engine(explicit=None):
    if explicit: p=Path(explicit)
    elif os.getenv("SLICERX_ORCA"): p=Path(os.environ["SLICERX_ORCA"])
    else:
        candidates=[Path(os.getenv("ProgramFiles",r"C:\Program Files"))/"OrcaSlicer"/"orca-slicer.exe",
                    Path(__file__).resolve().parent.parent/"engines"/"orca-2.5.4"/"orca-slicer.exe"]
        found=shutil.which("orca-slicer")
        if found: candidates.append(Path(found))
        p=next((x for x in candidates if x.is_file()),None)
        if p is None: raise FileNotFoundError("OrcaSlicer not found; supply --orca")
    if not p.is_file(): raise FileNotFoundError(p)
    return p.resolve()

def main(argv=None):
    parser=argparse.ArgumentParser(prog="slicerx",description="Optimize 3D-print candidates by actual offline OrcaSlicer slicing.")
    sub=parser.add_subparsers(dest="action",required=True)
    opt=sub.add_parser("optimize")
    opt.add_argument("input",type=Path); opt.add_argument("--out",type=Path,required=True)
    opt.add_argument("--orca");opt.add_argument("--objective",choices=sorted(OBJECTIVES),default="balanced")
    opt.add_argument("--orientations",nargs="+",choices=list(ORIENTATIONS),default=list(ORIENTATIONS))
    opt.add_argument("--machine",type=Path);opt.add_argument("--process",type=Path);opt.add_argument("--filament",type=Path)
    opt.add_argument("--timeout",type=int,default=180);opt.add_argument("--allow-warnings",action="store_true",help="Allow ranking warned slices for analysis; does not certify printability")
    opt.add_argument("--search",choices=sorted(SEARCH_MODES),default="orientation",help="Expand search to layout, supports, settings or full")
    opt.add_argument("--budget",type=int,default=18,help="Maximum actual slicing candidates, including original (1..32)")
    opt.add_argument("--allow-tradeoffs",action="store_true",help="Rank support, infill, layer and sequential changes for review; does not certify quality")
    ins=sub.add_parser("inspect");ins.add_argument("file",type=Path)
    args=parser.parse_args(argv)
    try:
        if args.action=="inspect":
            print(json.dumps(asdict(read_metrics(args.file)),indent=2,ensure_ascii=False));return 0
        report=optimize(args.input,args.out,locate_engine(args.orca),args.orientations,args.objective,
                        args.machine,args.process,args.filament,args.timeout,args.allow_warnings,search=args.search,budget=args.budget,allow_tradeoffs=args.allow_tradeoffs)
        print(json.dumps(report,indent=2,ensure_ascii=False));return 0 if report["winner"] else 3
    except (ValueError,OSError,SliceError) as e:
        print(f"SlicerX: {e}",file=sys.stderr);return 2

if __name__=="__main__": raise SystemExit(main())
