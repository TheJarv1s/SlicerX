"""Shared local job queue for MCP and loopback REST."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from threading import RLock
import uuid

from . import engine
from .doctor import locate_engine, run_doctor
from .engine import optimize, read_metrics, ORIENTATIONS, CUSTOM_ORIENTATIONS, OBJECTIVES
from .receipts import ReceiptStore, pid_is_alive
from .contracts import validate_request_id
from .tuning import SEARCH_MODES


def _now():
    return datetime.now(timezone.utc).isoformat()


def _write_json(path, value):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        tmp_path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        tmp_path.replace(path)
    finally:
        tmp_path.unlink(missing_ok=True)


def _sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


class Workspace:
    def __init__(self, path):
        self.root = Path(path).resolve()
        if not self.root.is_dir():
            raise ValueError("Workspace must be an existing directory")

    def file(self, relative, suffixes):
        p = Path(relative)
        if p.is_absolute() or p.drive or p.anchor or ".." in p.parts:
            raise ValueError("Use a relative workspace path")
        out = (self.root / p).resolve()
        if not out.is_relative_to(self.root) or out.suffix.lower() not in suffixes:
            raise ValueError("File outside workspace or unsupported extension")
        if not out.is_file():
            raise ValueError("File not found")
        return out


class Jobs:
    def __init__(self, workspace, exe):
        self.workspace = Workspace(workspace)
        self.exe = Path(exe).resolve()
        self.output = self.workspace.root / ".slicerx-jobs"
        self._local().mkdir(exist_ok=True)
        self.receipts = ReceiptStore(self._local(".slicerx-receipts"))
        self.lock = RLock()
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="slicerx")
        self.futures = {}

    def _local(self, *parts):
        path = self.output.joinpath(*parts)
        if path.resolve() != path or not path.is_relative_to(self.workspace.root):
            raise ValueError("Invalid job storage path")
        return path

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.pool.shutdown(wait=True)

    def _inputs(self, input, machine, process, filament):
        source = self.workspace.file(input, {".stl", ".3mf"})
        profiles = {key: self.workspace.file(value, {".json"}) if value is not None else None
                    for key, value in (("machine", machine), ("process", process), ("filament", filament))}
        if ((source.suffix.lower() == ".stl" and not all(profiles.values())) or
                (source.suffix.lower() == ".3mf" and any(profiles.values()))):
            raise ValueError("STL requires three JSON profiles; 3MF uses embedded settings")
        return source, profiles

    def plan(
        self,
        input,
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
        warning_policy: str | None = None,
        lock_z: bool = False,
        no_supports: bool = False,
        max_time: float | None = None,
        max_waste: float | None = None,
        allow_adhesion_risk: bool = False,
        allow_non_orthogonal: bool = True,
        multi_plate: str = "auto",
        printer_profile: str | None = None,
        repair: str = "auto",
    ):
        source, profiles = self._inputs(input, machine, process, filament)
        return engine.build_plan(
            source, orientations=orientations, objective=objective, **profiles,
            timeout=timeout, allow_warnings=allow_warnings, search=search,
            budget=budget, allow_tradeoffs=allow_tradeoffs, warning_policy=warning_policy,
            lock_z=lock_z, no_supports=no_supports, max_time=max_time, max_waste=max_waste,
            allow_adhesion_risk=allow_adhesion_risk,
            allow_non_orthogonal=allow_non_orthogonal,
            multi_plate=multi_plate,
            printer_profile=printer_profile, repair=repair,
            orca_exe=self.exe if self.exe.is_file() else None,
        )

    def _input_files(self, source, profiles):
        files = {"input": source}
        for key in ("machine", "process", "filament"):
            path = profiles.get(key)
            if path is not None:
                files[key] = path
        return files

    def _snapshot_inputs(self, source, profiles):
        digests = {}
        for key, path in self._input_files(source, profiles).items():
            resolved = path.resolve()
            if not resolved.is_relative_to(self.workspace.root) or not resolved.is_file():
                raise ValueError(f"Queued {key} file is missing or outside workspace")
            digests[key] = _sha256(resolved)
        return digests

    def _verify_inputs(self, source, options, expected_digests):
        actual = self._snapshot_inputs(source, options)
        for key, digest in expected_digests.items():
            if actual.get(key) != digest:
                raise ValueError(f"Queued {key} file changed after submission")

    def submit(
        self,
        input,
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
        request_id: str | None = None,
        workers: int = 1,
        warning_policy: str | None = None,
        lock_z: bool = False,
        no_supports: bool = False,
        max_time: float | None = None,
        max_waste: float | None = None,
        allow_adhesion_risk: bool = False,
        allow_non_orthogonal: bool = True,
        multi_plate: str = "auto",
        printer_profile: str | None = None,
        repair: str = "auto",
    ):
        source, profiles = self._inputs(input, machine, process, filament)
        allowed_orients = set(ORIENTATIONS) | set(CUSTOM_ORIENTATIONS)
        if orientations is not None and (not isinstance(orientations, list) or not 1 <= len(orientations) <= len(allowed_orients)
                                         or any(o not in allowed_orients for o in orientations)):
            raise ValueError("Invalid orientations")
        if objective not in OBJECTIVES or type(timeout) is not int or not 1 <= timeout <= 1800 or type(allow_warnings) is not bool:
            raise ValueError("Invalid optimization options")
        if search not in SEARCH_MODES or type(budget) is not int or not 1 <= budget <= 32 or type(allow_tradeoffs) is not bool:
            raise ValueError("Invalid search options")
        if type(allow_adhesion_risk) is not bool or type(allow_non_orthogonal) is not bool:
            raise ValueError("Invalid ranking flags")
        if type(workers) is not int or not 1 <= workers <= 4:
            raise ValueError("Invalid worker count")
        policy = engine.normalize_warning_policy(warning_policy, allow_warnings)
        norm_obj = engine.normalize_objective(objective)
        lock_z, no_supports, max_time, max_waste = engine.normalize_constraints(
            lock_z, no_supports, max_time, max_waste
        )
        norm_repair = engine.normalize_repair_mode(repair)
        norm_multi_plate = engine.normalize_multi_plate_mode(multi_plate)
        norm_printer_profile = engine._normalize_printer_profile(printer_profile)
        options = dict(
            orientations=None if orientations is None else list(orientations),
            objective=norm_obj,
            **profiles,
            timeout=timeout,
            allow_warnings=(policy == "allow"),
            warning_policy=policy,
            search=search,
            budget=budget,
            allow_tradeoffs=allow_tradeoffs,
            lock_z=lock_z,
            no_supports=no_supports,
            max_time=max_time,
            max_waste=max_waste,
            allow_adhesion_risk=allow_adhesion_risk,
            allow_non_orthogonal=allow_non_orthogonal,
            multi_plate=norm_multi_plate,
            printer_profile=norm_printer_profile,
            repair=norm_repair,
        )
        expected_digests = self._snapshot_inputs(source, profiles)
        if request_id is not None:
            validate_request_id(request_id)
            plan = engine.build_plan(
                source, **options, orca_exe=self.exe if self.exe.is_file() else None
            )
            if (plan["input_sha256"] != expected_digests["input"]
                    or self._snapshot_inputs(source, profiles) != expected_digests):
                raise ValueError("Input or profile changed during submission")
            options["_expected_plan"] = (plan["input_sha256"], plan["params_sha256"])
            params = hashlib.sha256(f"{plan['params_sha256']}:{workers}".encode()).hexdigest()
        with self.lock:
            self.futures = {k: f for k, f in self.futures.items() if not f.done()}
            if request_id is None and len(self.futures) >= 8:
                raise ValueError("Queue full")
            job = uuid.uuid4().hex
            directory = self._local(job)
            now = _now()
            state = dict(job_id=job, status="queued", request_id=request_id, pid=os.getpid(),
                         created_at=now, updated_at=now, error=None)
            if request_id is not None:
                self._local(".slicerx-receipts")
                saved, replayed = self.receipts.begin(request_id, plan["input_sha256"], params, directory)
                if replayed:
                    summary = saved["result_summary"] or {}
                    if saved["status"] == "failed" and summary.get("status") == "failed":
                        return summary
                    if "job_id" in summary:
                        return self.status(summary["job_id"])
                    return saved
            owns_directory = False
            state_written = False
            try:
                if len(self.futures) >= 8:
                    raise ValueError("Queue full")
                directory.mkdir()
                owns_directory = True
                _write_json(self._local(job, "state.json"), state)
                state_written = True
                self.futures[job] = self.pool.submit(
                    self._run, state.copy(), source, options, workers, expected_digests
                )
            except BaseException as exc:
                if owns_directory and not state_written:
                    try:
                        directory.rmdir()
                    except OSError:
                        pass
                self._finish(state, "failed", str(exc) or type(exc).__name__, persist_state=state_written)
                raise
            return state

    def _finish(self, state, status, error=None, *, persist_state=True):
        state.update(status=status, updated_at=_now(), error=error)
        try:
            if persist_state:
                _write_json(self._local(state["job_id"], "state.json"), state)
        finally:
            if state["request_id"] is not None:
                self._local(".slicerx-receipts")
                summary = state if status == "failed" else {"job_id": state["job_id"]}
                self.receipts.finish(state["request_id"], status, summary, error)

    def _run(self, state, source, options, workers, expected_digests):
        job = state["job_id"]
        status, error = "failed", "Job aborted before completion"
        try:
            self._verify_inputs(source, options, expected_digests)
            with self.lock:
                state.update(status="running", updated_at=_now())
                _write_json(self._local(job, "state.json"), state)
            # optimize creates its output exclusively. Keep the durable state alongside it.
            report = optimize(source, self._local(job, "result"), self.exe, **options, workers=workers)
            self._verify_inputs(source, options, expected_digests)
            path = self._local(job, "result", "report.json")
            if not path.is_file():
                _write_json(path, report)
            status, error = ("complete" if report.get("winner") else "no_winner"), None
        except Exception as exc:
            status, error = "failed", str(exc)
        except BaseException as exc:
            status, error = "failed", str(exc) or type(exc).__name__
            raise
        finally:
            with self.lock:
                self._finish(state, status, error)

    def _result_dir(self, job):
        result = self._local(job, "result")
        return result if result.is_dir() else self._local(job)

    def status(self, job_id):
        if not isinstance(job_id, str) or not re.fullmatch("[0-9a-f]{32}", job_id):
            raise ValueError("Invalid job ID")
        with self.lock:
            path = self._local(job_id, "state.json")
            state = None
            if path.is_file():
                state = json.loads(path.read_text(encoding="utf-8"))
                if state["status"] in ("running", "queued") and not pid_is_alive(state["pid"]):
                    state.update(status="outcome-unknown", updated_at=_now(), error="Owner process exited")
                    _write_json(path, state)
                if state["status"] not in ("complete", "no_winner"):
                    return state
            result = self._result_dir(job_id)
            report_path = self._local(result.relative_to(self.output), "report.json")
            if not report_path.is_file():
                raise ValueError("Job report missing" if state else "Job not found")
            report = json.loads(report_path.read_text(encoding="utf-8"))
            if state is None:
                state = dict(job_id=job_id, status="complete" if report.get("winner") else "no_winner")
            return {**state, "report": report}

    def list_jobs(self):
        with self.lock:
            return [self.status(p.name) for p in sorted(self._local().iterdir())
                    if re.fullmatch("[0-9a-f]{32}", p.name) and
                    (self._local(p.name, "state.json").is_file() or self._local(p.name, "report.json").is_file())]

    def verify(self, target, source=None):
        supplied = self.workspace.file(source, {".stl", ".3mf"}) if source is not None else None
        relative = Path(target)
        if relative.suffix.lower() == ".3mf":
            path = self.workspace.file(target, {".3mf"})
        else:
            if len(relative.parts) == 1:
                job = relative.name
            elif len(relative.parts) in (2, 3) and relative.parts[0] == ".slicerx-jobs" and (
                    len(relative.parts) == 2 or relative.parts[2] == "result"):
                job = relative.parts[1]
            else:
                raise ValueError("Expected a job ID or relative project path")
            if not re.fullmatch("[0-9a-f]{32}", job):
                raise ValueError("Invalid job ID")
            path = self._result_dir(job)
            for filename in ("report.json", "best.3mf", "best-project.3mf"):
                self._local(path.relative_to(self.output), filename)
            if supplied is None:
                report_path = path / "report.json"
                if report_path.is_file():
                    try:
                        report = json.loads(report_path.read_text(encoding="utf-8"))
                        candidate = Path(report["input"])
                        relative_source = candidate.relative_to(self.workspace.root)
                        supplied = self.workspace.file(relative_source, {".3mf", ".stl"})
                    except (KeyError, OSError, TypeError, ValueError):
                        # verify_target reports malformed or missing artifacts itself.
                        pass
        return engine.verify_target(path, supplied, check_report_source=False)

    def diff(self, baseline, candidate):
        return engine.diff_slices(self.workspace.file(baseline, {".3mf"}), self.workspace.file(candidate, {".3mf"}))

    def doctor(self):
        return run_doctor(self.exe, self.workspace.root)

    def wait(self, job_id, timeout):
        with self.lock:
            future = self.futures.get(job_id)
        if future:
            future.result(timeout=timeout)
        return self.status(job_id)

    def inspect(self, path):
        return asdict(read_metrics(self.workspace.file(path, {".3mf"})))


def from_environment():
    root = os.environ.get("SLICERX_WORKSPACE")
    if not root:
        raise ValueError("Set SLICERX_WORKSPACE to the explicit local model folder")
    return Jobs(root, locate_engine())

