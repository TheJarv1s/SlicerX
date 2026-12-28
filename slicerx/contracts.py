"""Discoverable contracts for local SlicerX operations."""
from copy import deepcopy
import re


_REQUEST_ID = r"^[A-Za-z0-9._-]{4,64}$"
_PATH = {"type": "string", "minLength": 1}
_OPTIONS = {
    "source": _PATH,
    "orientations": {"type": "array", "items": {"enum": ["original", "x90", "x-90", "y90", "y-90", "x180", "face-1", "face-2"]}},
    "objective": {"enum": ["balanced", "fast", "cheap", "low-waste", "strong", "time", "material", "waste", "strength"]},
    "search": {"enum": ["orientation", "layout", "supports", "settings", "full"]},
    "budget": {"type": "integer", "minimum": 1, "maximum": 32},
    "timeout": {"type": "integer", "minimum": 1, "maximum": 1800},
    "warning_policy": {"enum": ["no-new", "strict", "allow"]},
    "allow_warnings": {"type": "boolean"}, "allow_tradeoffs": {"type": "boolean"},
    "lock_z": {"type": "boolean"},
    "no_supports": {"type": "boolean"},
    "max_time": {"type": "number", "exclusiveMinimum": 0},
    "max_waste": {"type": "number", "minimum": 0},
    "allow_adhesion_risk": {"type": "boolean"},
    "allow_non_orthogonal": {"type": "boolean"},
    "multi_plate": {"enum": ["auto", "off"]},
    "printer_profile": {"type": "string", "minLength": 1},
    "repair": {"enum": ["auto", "always", "off"]},
    "machine": _PATH, "process": _PATH, "filament": _PATH,
}
# Legacy v0.2 plan.json mapping when warning_policy is absent:
#   allow_warnings: true  -> warning_policy: "allow"
#   allow_warnings: false -> warning_policy: "strict"
_EXECUTION = {**_OPTIONS, "output": _PATH, "workers": {"type": "integer", "minimum": 1, "maximum": 4}}


def _operation(name, summary, properties, required, fields, mutates=False):
    return {
        "name": name, "summary": summary, "mutates_files": mutates,
        "exit_codes": [0, 2, 3] if mutates else [0, 2],
        "input_schema": {"type": "object", "properties": properties, "required": required,
                         "additionalProperties": False},
        "output_summary_fields": fields,
    }


OPERATIONS = {op["name"]: op for op in (
    _operation("doctor", "Check Python, workspace and OrcaSlicer capabilities.",
               {"explicit_orca": _PATH, "workspace": _PATH}, [], ["ok", "orca_version", "local_printer_profiles", "errors"]),
    _operation("inspect", "Inspect a model, project or sliced plate.",
               {"path": _PATH}, ["path"], ["mode", "path", "printer_supported_locally", "mesh_health"]),
    _operation("plan", "Validate inputs and plan candidate slices.",
               _OPTIONS, ["source"], ["input_sha256", "params_sha256", "stage1_orientations", "max_slices", "warning_policy", "lock_z", "no_supports", "max_time", "max_waste", "allow_adhesion_risk", "allow_non_orthogonal", "custom_rotations", "multi_plate", "printer_profile", "repair", "printer_remap", "mesh_health", "orientation_ranking"]),
    _operation("optimize", "Slice candidates and select a winner.",
               _EXECUTION, ["source", "output"], ["winner", "best_3mf", "best_project_3mf"], True),
    _operation("execute", "Execute an optimization with a local request receipt.",
               {**_EXECUTION, "request_id": {"type": "string", "pattern": _REQUEST_ID}},
               ["source", "output", "request_id"], ["request_id", "status", "result_summary"], True),
    _operation("verify", "Verify a run directory or project.",
               {"target": _PATH, "source": _PATH}, ["target"], ["ok", "checks", "unverified"]),
    _operation("diff", "Compare two sliced plates.",
               {"baseline": _PATH, "candidate": _PATH}, ["baseline", "candidate"], ["profile_diff"]),
    _operation("export-candidate", "Export a validated candidate to an editable project 3MF without re-slicing.",
               {"run_dir": _PATH, "candidate": _PATH, "out": _PATH}, ["run_dir", "candidate"],
               ["ok", "candidate", "output_project_3mf", "output_sha256"], True),
    _operation("jobs", "List local jobs and their status.", {}, [], ["job_id", "status"]),
)}


def search_operations(query: str | None = None) -> list[dict]:
    term = (query or "").strip().casefold()
    return [deepcopy(op) for op in OPERATIONS.values()
            if term in (op["name"] + " " + op["summary"]).casefold()]


def get_operation_schema(name: str) -> dict:
    if name not in OPERATIONS:
        raise ValueError(f"Unknown operation: {name}")
    return deepcopy(OPERATIONS[name])


def validate_request_id(request_id: str) -> str:
    if not isinstance(request_id, str) or not re.fullmatch(_REQUEST_ID, request_id):
        raise ValueError("Invalid request ID")
    return request_id
