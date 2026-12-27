"""Local runtime and OrcaSlicer capability checks."""
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile


def locate_engine(explicit=None):
    configured = explicit or os.getenv("SLICERX_ORCA")
    if configured:
        path = Path(configured)
        if not path.is_file():
            raise FileNotFoundError(path)
        return path.resolve()
    candidates = [
        Path(os.getenv("ProgramFiles", r"C:\Program Files")) / "OrcaSlicer" / "orca-slicer.exe",
        Path(__file__).resolve().parent.parent / "engines" / "orca-2.5.4" / "orca-slicer.exe",
    ]
    found = shutil.which("orca-slicer")
    if found:
        candidates.append(Path(found))
    for path in candidates:
        if path.is_file():
            return path.resolve()
    raise FileNotFoundError("OrcaSlicer not found; supply --orca")


def _probe(executable, option):
    result = subprocess.run(
        [str(executable), option], capture_output=True, text=True, errors="replace",
        timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return (result.stdout or "") + "\n" + (result.stderr or "")


def run_doctor(explicit_orca=None, workspace=None) -> dict:
    errors = []
    python_ok = sys.version_info >= (3, 12)
    if not python_ok:
        errors.append("Python 3.12 or later is required")
    path = version = None
    supports_stats = False
    try:
        path = locate_engine(explicit_orca)
        for option in ("--help", "--version"):
            try:
                output = _probe(path, option)
            except (OSError, subprocess.SubprocessError) as exc:
                errors.append(f"{option}: {exc}")
                continue
            if option == "--help":
                supports_stats = bool(re.search(r"--export-statistics\b", output))
            label = r"(?:OrcaSlicer[^\r\n\d]*|^\s*[vV]?)" if option == "--version" else r"OrcaSlicer[^\r\n\d]*"
            match = re.search(label + r"(\d+\.\d+(?:\.\d+)?(?:[-+][\w.-]+)?)", output, re.I | re.M)
            if match:
                version = match.group(1)
                break
        if not supports_stats:
            errors.append("OrcaSlicer help does not advertise --export-statistics")
        if not version:
            errors.append("Could not determine OrcaSlicer version")
    except (OSError, ValueError) as exc:
        errors.append(str(exc))
    directory = workspace if workspace is not None else os.getenv("SLICERX_WORKSPACE")
    writable = None
    if directory is not None:
        writable = False
        try:
            with tempfile.TemporaryFile(dir=directory) as probe:
                probe.write(b"1")
                probe.flush()
            writable = True
        except (OSError, ValueError) as exc:
            errors.append(f"Workspace is unavailable: {exc}")
    return {"ok": not errors, "python_version": platform.python_version(), "python_ok": python_ok,
            "orca_path": str(path) if path else None, "orca_version": version,
            "export_statistics": supports_stats, "workspace": str(directory) if directory is not None else None,
            "workspace_writable": writable, "errors": errors}
