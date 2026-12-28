"""Command line entrypoint for SlicerX."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

from . import __version__
from .contracts import get_operation_schema, search_operations, validate_request_id
from .doctor import locate_engine, run_doctor
from .engine import (
    CUSTOM_ORIENTATIONS,
    DEFAULT_MULTI_PLATE_MODE,
    DEFAULT_REPAIR_MODE,
    MULTI_PLATE_MODES,
    OBJECTIVES,
    ORIENTATIONS,
    REPAIR_MODES,
    WARNING_POLICIES,
    SliceError,
    build_plan,
    diff_slices,
    export_candidate,
    inspect_source,
    normalize_constraints,
    normalize_multi_plate_mode,
    normalize_repair_mode,
    normalize_warning_policy,
    optimize,
    verify_target,
)
from .formatters import compact_report, render_output
from .jobs import Jobs
from .receipts import OutcomeUnknownError, ReceiptConflictError, ReceiptStore
from .tuning import SEARCH_MODES

__all__ = ["locate_engine", "main"]


def _add_plan_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("input", type=Path)
    parser.add_argument(
        "--objective",
        choices=sorted(OBJECTIVES),
        default="balanced",
        help="Optimization objective: balanced (default), fast, cheap, low-waste, strong (aliases: time, material, waste, strength)",
    )
    parser.add_argument("--orientations", nargs="+", choices=[*ORIENTATIONS, *CUSTOM_ORIENTATIONS], default=None)
    parser.add_argument("--machine", type=Path)
    parser.add_argument("--process", type=Path)
    parser.add_argument("--filament", type=Path)
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument(
        "--warning-policy",
        choices=WARNING_POLICIES,
        default=None,
        help="Warning policy: no-new (default, allow baseline-inherited warnings), strict (block all), allow (allow all)",
    )
    parser.add_argument(
        "--allow-warnings",
        action="store_true",
        help="Compatibility alias for --warning-policy allow; does not certify printability",
    )
    parser.add_argument(
        "--search",
        choices=sorted(SEARCH_MODES),
        default="orientation",
        help="Expand search to layout, supports, settings or full",
    )
    parser.add_argument(
        "--budget",
        type=int,
        default=18,
        help="Maximum actual slicing candidates, including original (1..32)",
    )
    parser.add_argument(
        "--allow-tradeoffs",
        action="store_true",
        help="Rank support, infill, layer and sequential changes for review; does not certify quality",
    )
    parser.add_argument(
        "--lock-z",
        action="store_true",
        help="Forbid X/Y tilts in Stage 1 (only original; Z-plane rotation allowed in Stage 2)",
    )
    parser.add_argument(
        "--no-supports",
        action="store_true",
        help="Require support_grams <= 0.01g for winner and review_alternative",
    )
    parser.add_argument(
        "--max-time",
        type=float,
        default=None,
        help="Maximum allowed print time in seconds (> 0)",
    )
    parser.add_argument(
        "--max-waste",
        type=float,
        default=None,
        help="Maximum allowed AMS waste (flush + tower) in grams (>= 0)",
    )
    parser.add_argument(
        "--allow-adhesion-risk",
        action="store_true",
        help="Allow candidates with new high geometric bed-adhesion/tipping risk to become winner",
    )
    parser.add_argument(
        "--no-non-orthogonal",
        dest="allow_non_orthogonal",
        action="store_false",
        default=True,
        help="Disable automatic non-orthogonal support face detection (face-1/face-2)",
    )
    parser.add_argument(
        "--printer-profile",
        default=None,
        help="Remap 3MF printer profile to a local OrcaSlicer profile ('auto' or exact/substring profile name)",
    )
    parser.add_argument(
        "--repair",
        choices=REPAIR_MODES,
        default=DEFAULT_REPAIR_MODE,
        help="Mesh repair mode: auto (default, repair only when defects found), always, or off",
    )
    parser.add_argument(
        "--multi-plate",
        choices=MULTI_PLATE_MODES,
        default=DEFAULT_MULTI_PLATE_MODE,
        help="Smart multi-plate splitting for mixed/distinct-color AMS scenes: auto (default) or off",
    )


def _validate_workers(workers: int) -> int:
    if type(workers) is not int or not 1 <= workers <= 4:
        raise ValueError("Workers must be an integer from 1 to 4")
    return workers


def _receipt_store(out_dir: Path) -> ReceiptStore:
    ws = os.getenv("SLICERX_WORKSPACE")
    if ws:
        ws_path = Path(ws)
        if ws_path.is_dir():
            return ReceiptStore(ws_path.resolve() / ".slicerx-jobs" / ".slicerx-receipts")
    return ReceiptStore(out_dir.resolve().parent / ".slicerx-receipts")


def _print(data: dict, args: argparse.Namespace) -> None:
    print(render_output(data, fmt=args.format, full=args.full))


def _home_payload() -> dict:
    ops = [
        {"name": op["name"], "mutates_files": op["mutates_files"], "summary": op["summary"]}
        for op in search_operations(None)
    ]
    return {
        "tool": "slicerx",
        "version": __version__,
        "description": "Offline 3D-print optimization via real OrcaSlicer slicing.",
        "operations": ops,
        "next": "slicerx doctor",
    }


def _run_with_receipt(
    *,
    request_id: str,
    plan: dict,
    out_dir: Path,
    workers: int,
    machine,
    process,
    filament,
    args: argparse.Namespace,
    expected_plan: tuple[str, str] | None = None,
    plan_compat: str = "v05",
) -> int:
    validate_request_id(request_id)
    _validate_workers(workers)
    resolved_out = out_dir.resolve()
    store = _receipt_store(resolved_out)
    params_key = hashlib.sha256(f"{plan['params_sha256']}:{workers}".encode()).hexdigest()
    saved, replayed = store.begin(request_id, plan["input_sha256"], params_key, resolved_out)
    if replayed:
        status = saved.get("status")
        summary = saved.get("result_summary")
        if status == "failed":
            err = (
                saved.get("error")
                or (summary.get("error") if isinstance(summary, dict) else None)
                or "Previous execution failed"
            )
            payload = {
                **(summary if isinstance(summary, dict) else {}),
                "status": "failed",
                "error": err,
                "request_id": request_id,
                "output_dir": saved.get("output_dir"),
                "replayed": True,
            }
            _print(payload, args)
            return 2
        if status in ("complete", "no_winner"):
            payload = None
            if args.full and saved.get("output_dir"):
                report_path = Path(saved["output_dir"]) / "report.json"
                if report_path.is_file():
                    payload = json.loads(report_path.read_text(encoding="utf-8"))
            if payload is None:
                payload = (
                    dict(summary)
                    if isinstance(summary, dict)
                    else {"status": status, "output_dir": saved.get("output_dir")}
                )
            payload["request_id"] = request_id
            payload["replayed"] = True
            _print(payload, args)
            return 0 if status == "complete" else 3
        raise OutcomeUnknownError("Request outcome unknown")

    try:
        exe = locate_engine(args.orca)
        report = optimize(
            plan["input"],
            resolved_out,
            exe,
            orientations=plan["stage1_orientations"],
            objective=plan["objective"],
            machine=machine,
            process=process,
            filament=filament,
            timeout=plan["timeout"],
            allow_warnings=plan["allow_warnings"],
            warning_policy=plan["warning_policy"],
            search=plan["search"],
            budget=plan["budget"],
            allow_tradeoffs=plan["allow_tradeoffs"],
            workers=workers,
            lock_z=plan.get("lock_z", False),
            no_supports=plan.get("no_supports", False),
            max_time=plan.get("max_time"),
            max_waste=plan.get("max_waste"),
            allow_adhesion_risk=plan.get("allow_adhesion_risk", False),
            allow_non_orthogonal=plan.get("allow_non_orthogonal", True),
            multi_plate=plan.get("multi_plate", DEFAULT_MULTI_PLATE_MODE),
            printer_profile=plan.get("printer_profile"),
            repair=plan.get("repair", DEFAULT_REPAIR_MODE),
            _expected_plan=expected_plan,
            _plan_compat=plan_compat,
            _orientation_ranking=plan.get("orientation_ranking"),
            _custom_rotations=plan.get("custom_rotations"),
        )
        status = "complete" if report.get("winner") else "no_winner"
        store.finish(request_id, status, result_summary=compact_report(report), error=None)
        _print(report, args)
        return 0 if status == "complete" else 3
    except Exception as exc:
        store.finish(request_id, "failed", result_summary=None, error=str(exc) or type(exc).__name__)
        raise
    except BaseException as exc:
        store.finish(request_id, "failed", result_summary=None, error=str(exc) or type(exc).__name__)
        raise


def _load_plan(plan_file: Path) -> tuple[dict, dict, str]:
    raw = json.loads(plan_file.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Plan file must contain a JSON object")
    required = (
        "input",
        "input_sha256",
        "params_sha256",
        "stage1_orientations",
        "objective",
        "search",
        "budget",
        "timeout",
        "allow_warnings",
        "allow_tradeoffs",
    )
    missing = [key for key in required if key not in raw]
    if missing:
        raise ValueError(f"Plan file missing required fields: {', '.join(missing)}")
    constraint_keys = ("lock_z", "no_supports", "max_time", "max_waste")
    if "warning_policy" not in raw:
        if type(raw["allow_warnings"]) is not bool:
            raise ValueError("Invalid ranking flags")
        raw["warning_policy"] = "allow" if raw["allow_warnings"] else "strict"
        raw["lock_z"] = False
        raw["no_supports"] = False
        raw["max_time"] = None
        raw["max_waste"] = None
        raw["allow_adhesion_risk"] = False
        raw["allow_non_orthogonal"] = False
        raw["custom_rotations"] = {}
        raw["multi_plate"] = "off"
        raw["printer_profile"] = None
        raw["repair"] = DEFAULT_REPAIR_MODE
        compat = "v02"
    elif not any(key in raw for key in constraint_keys):
        raw["warning_policy"] = normalize_warning_policy(raw["warning_policy"], raw["allow_warnings"])
        raw["lock_z"] = False
        raw["no_supports"] = False
        raw["max_time"] = None
        raw["max_waste"] = None
        raw["allow_adhesion_risk"] = False
        raw["allow_non_orthogonal"] = False
        raw["custom_rotations"] = {}
        raw["multi_plate"] = "off"
        raw["printer_profile"] = None
        raw["repair"] = DEFAULT_REPAIR_MODE
        compat = "v03"
    elif "allow_adhesion_risk" not in raw:
        raw["warning_policy"] = normalize_warning_policy(raw["warning_policy"], raw["allow_warnings"])
        raw["lock_z"], raw["no_supports"], raw["max_time"], raw["max_waste"] = normalize_constraints(
            raw.get("lock_z", False),
            raw.get("no_supports", False),
            raw.get("max_time"),
            raw.get("max_waste"),
        )
        raw["allow_adhesion_risk"] = False
        raw["allow_non_orthogonal"] = False
        raw["custom_rotations"] = {}
        raw["multi_plate"] = "off"
        raw["printer_profile"] = None
        raw["repair"] = DEFAULT_REPAIR_MODE
        compat = "v04_w1"
    elif "printer_profile" not in raw and "repair" not in raw:
        raw["warning_policy"] = normalize_warning_policy(raw["warning_policy"], raw["allow_warnings"])
        raw["lock_z"], raw["no_supports"], raw["max_time"], raw["max_waste"] = normalize_constraints(
            raw.get("lock_z", False),
            raw.get("no_supports", False),
            raw.get("max_time"),
            raw.get("max_waste"),
        )
        if type(raw["allow_adhesion_risk"]) is not bool:
            raise ValueError("Invalid ranking flags")
        raw["allow_non_orthogonal"] = False
        raw["custom_rotations"] = {}
        raw["multi_plate"] = "off"
        raw["printer_profile"] = None
        raw["repair"] = DEFAULT_REPAIR_MODE
        compat = "v04"
    elif "allow_non_orthogonal" not in raw and "custom_rotations" not in raw:
        raw["warning_policy"] = normalize_warning_policy(raw["warning_policy"], raw["allow_warnings"])
        raw["lock_z"], raw["no_supports"], raw["max_time"], raw["max_waste"] = normalize_constraints(
            raw.get("lock_z", False),
            raw.get("no_supports", False),
            raw.get("max_time"),
            raw.get("max_waste"),
        )
        if type(raw["allow_adhesion_risk"]) is not bool:
            raise ValueError("Invalid ranking flags")
        raw["repair"] = normalize_repair_mode(raw.get("repair", DEFAULT_REPAIR_MODE))
        if raw.get("printer_profile") is not None and not isinstance(raw.get("printer_profile"), str):
            raise ValueError("Invalid --printer-profile value")
        raw["allow_non_orthogonal"] = False
        raw["custom_rotations"] = {}
        raw["multi_plate"] = "off"
        compat = "v05_w1"
    elif "multi_plate" not in raw:
        raw["warning_policy"] = normalize_warning_policy(raw["warning_policy"], raw["allow_warnings"])
        raw["lock_z"], raw["no_supports"], raw["max_time"], raw["max_waste"] = normalize_constraints(
            raw.get("lock_z", False),
            raw.get("no_supports", False),
            raw.get("max_time"),
            raw.get("max_waste"),
        )
        if type(raw["allow_adhesion_risk"]) is not bool or type(raw.get("allow_non_orthogonal", True)) is not bool:
            raise ValueError("Invalid ranking flags")
        raw["allow_non_orthogonal"] = raw.get("allow_non_orthogonal", True)
        if raw.get("custom_rotations") is None:
            raw["custom_rotations"] = {}
        elif not isinstance(raw.get("custom_rotations"), dict):
            raise ValueError("Invalid custom_rotations in plan")
        raw["repair"] = normalize_repair_mode(raw.get("repair", DEFAULT_REPAIR_MODE))
        if raw.get("printer_profile") is not None and not isinstance(raw.get("printer_profile"), str):
            raise ValueError("Invalid --printer-profile value")
        raw["multi_plate"] = DEFAULT_MULTI_PLATE_MODE
        compat = "v05_w2"
    else:
        raw["warning_policy"] = normalize_warning_policy(raw["warning_policy"], raw["allow_warnings"])
        raw["lock_z"], raw["no_supports"], raw["max_time"], raw["max_waste"] = normalize_constraints(
            raw.get("lock_z", False),
            raw.get("no_supports", False),
            raw.get("max_time"),
            raw.get("max_waste"),
        )
        if type(raw["allow_adhesion_risk"]) is not bool or type(raw.get("allow_non_orthogonal", True)) is not bool:
            raise ValueError("Invalid ranking flags")
        raw["allow_non_orthogonal"] = raw.get("allow_non_orthogonal", True)
        if raw.get("custom_rotations") is None:
            raw["custom_rotations"] = {}
        elif not isinstance(raw.get("custom_rotations"), dict):
            raise ValueError("Invalid custom_rotations in plan")
        raw["repair"] = normalize_repair_mode(raw.get("repair", DEFAULT_REPAIR_MODE))
        if raw.get("printer_profile") is not None and not isinstance(raw.get("printer_profile"), str):
            raise ValueError("Invalid --printer-profile value")
        raw["multi_plate"] = normalize_multi_plate_mode(raw.get("multi_plate"))
        compat = "v05"
    profiles = raw.get("profiles") or {}
    if not isinstance(profiles, dict):
        raise ValueError("Plan profiles must be a JSON object")
    return raw, profiles, compat


def _handle_jobs(args: argparse.Namespace) -> int:
    workspace = Path(args.workspace or os.getenv("SLICERX_WORKSPACE") or ".").resolve()
    if args.jobs_action == "list":
        if not (workspace / ".slicerx-jobs").is_dir():
            _print({"jobs": [], "next": "slicerx plan <input>"}, args)
            return 0
        with Jobs(workspace, Path("orca-slicer")) as jobs:
            _print({"jobs": jobs.list_jobs()}, args)
        return 0
    if args.jobs_action == "status":
        with Jobs(workspace, Path("orca-slicer")) as jobs:
            _print(jobs.status(args.job_id), args)
        return 0
    if args.jobs_action == "receipt":
        validate_request_id(args.request_id)
        candidates = [
            workspace / ".slicerx-jobs" / ".slicerx-receipts",
            workspace / ".slicerx-receipts",
        ]
        for directory in candidates:
            if not directory.is_dir():
                continue
            store = ReceiptStore(directory)
            path = store._path(args.request_id)
            if path.is_file():
                _print(store._read(path), args)
                return 0
        raise ValueError(f"Receipt not found: {args.request_id}")
    raise ValueError(f"Unknown jobs action: {args.jobs_action}")


def _build_parser() -> argparse.ArgumentParser:
    globals_parent = argparse.ArgumentParser(add_help=False)
    globals_parent.add_argument(
        "--format",
        choices=("toon", "json"),
        default=argparse.SUPPRESS,
        help="Output format (default: toon)",
    )
    globals_parent.add_argument(
        "--full",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Include full report or metrics payload",
    )
    globals_parent.add_argument(
        "--orca",
        default=argparse.SUPPRESS,
        help="Explicit path to orca-slicer executable",
    )

    parser = argparse.ArgumentParser(
        prog="slicerx",
        description="Optimize 3D-print candidates by actual offline OrcaSlicer slicing.",
    )
    parser.add_argument("--version", action="store_true", help="Print SlicerX version and exit")
    parser.add_argument("--format", choices=("toon", "json"), default="toon", help="Output format (default: toon)")
    parser.add_argument("--full", action="store_true", help="Include full report or metrics payload")
    parser.add_argument("--orca", help="Explicit path to orca-slicer executable")

    sub = parser.add_subparsers(dest="action")

    sub.add_parser("home", parents=[globals_parent], help="Show compact AXI home card")

    doc = sub.add_parser("doctor", parents=[globals_parent], help="Check Python, workspace and OrcaSlicer capabilities")
    doc.add_argument("--workspace", type=Path, help="Optional workspace directory to check")

    ops = sub.add_parser("operations", parents=[globals_parent], help="List discoverable operations")
    ops.add_argument("--query", help="Filter operations by keyword")

    sch = sub.add_parser("schema", parents=[globals_parent], help="Show input/output schema for an operation")
    sch.add_argument("operation", help="Operation name")

    ins = sub.add_parser("inspect", parents=[globals_parent], help="Inspect a model, project or sliced plate")
    ins.add_argument("file", type=Path)

    pln = sub.add_parser("plan", parents=[globals_parent], help="Validate inputs and plan candidate slices")
    _add_plan_args(pln)
    pln.add_argument("--save-plan", type=Path, help="Save the generated plan JSON to a file")

    opt = sub.add_parser("optimize", parents=[globals_parent], help="Slice candidates and select a winner")
    _add_plan_args(opt)
    opt.add_argument("--out", type=Path)
    opt.add_argument("--dry-run", action="store_true", help="Validate and print plan without slicing")
    opt.add_argument("--workers", type=int, default=1, help="Parallel slicing workers (1..4)")
    opt.add_argument("--request-id", help="Idempotent request ID for receipt tracking")
    opt.add_argument("--confirm", action="store_true", help="Confirm execution of mutating optimization")

    exe = sub.add_parser("execute", parents=[globals_parent], help="Execute a saved plan with receipt tracking")
    exe.add_argument("--plan", type=Path, required=True, help="Path to plan JSON created by `slicerx plan --save-plan`")
    exe.add_argument("--out", type=Path, required=True, help="Output directory for run artifacts")
    exe.add_argument("--confirm", action="store_true", help="Confirm execution")
    exe.add_argument("--request-id", help="Idempotent request ID (required)")
    exe.add_argument("--workers", type=int, default=1, help="Parallel slicing workers (1..4)")

    ver = sub.add_parser("verify", parents=[globals_parent], help="Verify a run directory or 3MF project")
    ver.add_argument("target", type=Path)
    ver.add_argument("--source", type=Path)

    dif = sub.add_parser("diff", parents=[globals_parent], help="Compare two sliced plates")
    dif.add_argument("baseline", type=Path)
    dif.add_argument("candidate", type=Path)

    exp = sub.add_parser("export-candidate", parents=[globals_parent], help="Export a validated candidate to an editable project 3MF")
    exp.add_argument("run_dir", type=Path)
    exp.add_argument("candidate", help="Candidate name from report.json")
    exp.add_argument("--out", type=Path, help="Output project 3MF path (default: <run_dir>/<candidate>-project.3mf)")

    jobs_p = sub.add_parser("jobs", parents=[globals_parent], help="Inspect local job queue and receipts")
    jobs_sub = jobs_p.add_subparsers(dest="jobs_action", required=True)
    j_list = jobs_sub.add_parser("list", parents=[globals_parent], help="List local jobs")
    j_list.add_argument("--workspace", type=Path)
    j_status = jobs_sub.add_parser("status", parents=[globals_parent], help="Show job status")
    j_status.add_argument("job_id")
    j_status.add_argument("--workspace", type=Path)
    j_rcpt = jobs_sub.add_parser("receipt", parents=[globals_parent], help="Show request receipt")
    j_rcpt.add_argument("request_id")
    j_rcpt.add_argument("--workspace", type=Path)

    return parser


def _detect_format(argv) -> str:
    tokens = list(sys.argv[1:] if argv is None else argv)
    for i, token in enumerate(tokens):
        if token == "--format" and i + 1 < len(tokens) and tokens[i + 1] in ("toon", "json"):
            return tokens[i + 1]
        if token.startswith("--format="):
            value = token.split("=", 1)[1]
            if value in ("toon", "json"):
                return value
    return "toon"


def main(argv=None):
    parser = _build_parser()
    fmt = _detect_format(argv)
    args = parser.parse_args(argv)
    fmt = args.format
    try:
        if args.version:
            print(f"slicerx {__version__}")
            return 0
        if args.action in (None, "home"):
            _print(_home_payload(), args)
            return 0
        if args.action == "doctor":
            result = run_doctor(args.orca, args.workspace)
            _print(result, args)
            return 0 if result["ok"] else 2
        if args.action == "operations":
            _print({"operations": search_operations(args.query)}, args)
            return 0
        if args.action == "schema":
            _print(get_operation_schema(args.operation), args)
            return 0
        if args.action == "inspect":
            orca_exe = None
            try:
                orca_exe = locate_engine(args.orca)
            except FileNotFoundError:
                orca_exe = None
            _print(inspect_source(args.file, orca_exe=orca_exe), args)
            return 0
        if args.action == "plan":
            orca_exe = None
            if args.orca or args.printer_profile:
                try:
                    orca_exe = locate_engine(args.orca)
                except FileNotFoundError:
                    orca_exe = None
            plan = build_plan(
                args.input,
                orientations=args.orientations,
                objective=args.objective,
                machine=args.machine,
                process=args.process,
                filament=args.filament,
                timeout=args.timeout,
                allow_warnings=args.allow_warnings,
                warning_policy=args.warning_policy,
                search=args.search,
                budget=args.budget,
                allow_tradeoffs=args.allow_tradeoffs,
                lock_z=args.lock_z,
                no_supports=args.no_supports,
                max_time=args.max_time,
                max_waste=args.max_waste,
                allow_adhesion_risk=args.allow_adhesion_risk,
                allow_non_orthogonal=args.allow_non_orthogonal,
                multi_plate=args.multi_plate,
                printer_profile=args.printer_profile,
                repair=args.repair,
                orca_exe=orca_exe,
            )
            if args.save_plan:
                saved_plan = {
                    **plan,
                    "profiles": {
                        "machine": str(args.machine.resolve()) if args.machine else None,
                        "process": str(args.process.resolve()) if args.process else None,
                        "filament": str(args.filament.resolve()) if args.filament else None,
                    },
                }
                args.save_plan.parent.mkdir(parents=True, exist_ok=True)
                args.save_plan.write_text(json.dumps(saved_plan, indent=2, ensure_ascii=False), encoding="utf-8")
                plan = {**plan, "plan_file": str(args.save_plan)}
            _print(plan, args)
            return 0
        if args.action == "optimize":
            if args.dry_run:
                orca_exe = None
                if args.orca or args.printer_profile:
                    try:
                        orca_exe = locate_engine(args.orca)
                    except FileNotFoundError:
                        orca_exe = None
                plan = build_plan(
                    args.input,
                    orientations=args.orientations,
                    objective=args.objective,
                    machine=args.machine,
                    process=args.process,
                    filament=args.filament,
                    timeout=args.timeout,
                    allow_warnings=args.allow_warnings,
                    warning_policy=args.warning_policy,
                    search=args.search,
                    budget=args.budget,
                    allow_tradeoffs=args.allow_tradeoffs,
                    lock_z=args.lock_z,
                    no_supports=args.no_supports,
                    max_time=args.max_time,
                    max_waste=args.max_waste,
                    allow_adhesion_risk=args.allow_adhesion_risk,
                    allow_non_orthogonal=args.allow_non_orthogonal,
                    multi_plate=args.multi_plate,
                    printer_profile=args.printer_profile,
                    repair=args.repair,
                    orca_exe=orca_exe,
                )
                _print(plan, args)
                return 0
            if args.out is None:
                raise ValueError("--out is required unless --dry-run is set")
            _validate_workers(args.workers)
            if args.request_id is not None:
                orca_exe = None
                if args.orca or args.printer_profile:
                    try:
                        orca_exe = locate_engine(args.orca)
                    except FileNotFoundError:
                        orca_exe = None
                plan = build_plan(
                    args.input,
                    orientations=args.orientations,
                    objective=args.objective,
                    machine=args.machine,
                    process=args.process,
                    filament=args.filament,
                    timeout=args.timeout,
                    allow_warnings=args.allow_warnings,
                    warning_policy=args.warning_policy,
                    search=args.search,
                    budget=args.budget,
                    allow_tradeoffs=args.allow_tradeoffs,
                    lock_z=args.lock_z,
                    no_supports=args.no_supports,
                    max_time=args.max_time,
                    max_waste=args.max_waste,
                    allow_adhesion_risk=args.allow_adhesion_risk,
                    allow_non_orthogonal=args.allow_non_orthogonal,
                    multi_plate=args.multi_plate,
                    printer_profile=args.printer_profile,
                    repair=args.repair,
                    orca_exe=orca_exe,
                )
                return _run_with_receipt(
                    request_id=args.request_id,
                    plan=plan,
                    out_dir=args.out,
                    workers=args.workers,
                    machine=args.machine,
                    process=args.process,
                    filament=args.filament,
                    args=args,
                    expected_plan=(plan["input_sha256"], plan["params_sha256"]),
                    plan_compat="v05",
                )
            report = optimize(
                args.input,
                args.out,
                locate_engine(args.orca),
                args.orientations,
                args.objective,
                args.machine,
                args.process,
                args.filament,
                args.timeout,
                args.allow_warnings,
                search=args.search,
                budget=args.budget,
                allow_tradeoffs=args.allow_tradeoffs,
                workers=args.workers,
                warning_policy=args.warning_policy,
                lock_z=args.lock_z,
                no_supports=args.no_supports,
                max_time=args.max_time,
                max_waste=args.max_waste,
                allow_adhesion_risk=args.allow_adhesion_risk,
                allow_non_orthogonal=args.allow_non_orthogonal,
                multi_plate=args.multi_plate,
                printer_profile=args.printer_profile,
                repair=args.repair,
            )
            _print(report, args)
            return 0 if report["winner"] else 3
        if args.action == "execute":
            if not args.confirm:
                raise ValueError("--confirm is required for execute")
            if not args.request_id:
                raise ValueError("--request-id is required for execute")
            validate_request_id(args.request_id)
            _validate_workers(args.workers)
            plan, profiles, plan_compat = _load_plan(args.plan)
            return _run_with_receipt(
                request_id=args.request_id,
                plan=plan,
                out_dir=args.out,
                workers=args.workers,
                machine=profiles.get("machine"),
                process=profiles.get("process"),
                filament=profiles.get("filament"),
                args=args,
                expected_plan=(plan["input_sha256"], plan["params_sha256"]),
                plan_compat=plan_compat,
            )
        if args.action == "verify":
            result = verify_target(args.target, args.source)
            _print(result, args)
            return 0 if result["ok"] else 2
        if args.action == "diff":
            _print(diff_slices(args.baseline, args.candidate), args)
            return 0
        if args.action == "export-candidate":
            _print(export_candidate(args.run_dir, args.candidate, args.out), args)
            return 0
        if args.action == "jobs":
            return _handle_jobs(args)
        raise ValueError(f"Unknown command: {args.action}")
    except OutcomeUnknownError as exc:
        print(render_output({"status": "outcome-unknown", "error": str(exc)}, fmt=fmt))
        return 4
    except (ReceiptConflictError, ValueError, OSError, SliceError, json.JSONDecodeError) as exc:
        print(render_output({"status": "error", "error": str(exc)}, fmt=fmt))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
