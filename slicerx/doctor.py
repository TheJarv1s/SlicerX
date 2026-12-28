"""Local runtime and OrcaSlicer capability checks."""
import os
from pathlib import Path
import platform
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading

_ANSI_RE = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[@-Z\\-_])")


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _is_windows_gui_exe(executable: Path) -> bool:
    if os.name != "nt":
        return False
    try:
        with executable.open("rb") as handle:
            dos = handle.read(64)
            if len(dos) < 64 or dos[:2] != b"MZ":
                return False
            pe_offset = struct.unpack_from("<I", dos, 60)[0]
            handle.seek(pe_offset)
            sig_and_coff = handle.read(24)
            if len(sig_and_coff) < 24 or sig_and_coff[:4] != b"PE\x00\x00":
                return False
            opt_size = struct.unpack_from("<H", sig_and_coff, 20)[0]
            if opt_size < 70:
                return False
            opt = handle.read(70)
            magic = struct.unpack_from("<H", opt, 0)[0]
            if magic not in (0x10B, 0x20B):
                return False
            return struct.unpack_from("<H", opt, 68)[0] == 2
    except (OSError, struct.error):
        return False


def _conpty_python() -> str:
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        sibling = exe.with_name("python.exe")
        if sibling.is_file():
            return str(sibling)
    return str(exe)


def _probe_conpty(executable, option, timeout=10) -> tuple[int, str]:
    import ctypes
    from ctypes import wintypes as wt

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class COORD(ctypes.Structure):
        _fields_ = [("X", wt.SHORT), ("Y", wt.SHORT)]

    class STARTUPINFOEXW(ctypes.Structure):
        _fields_ = [
            ("cb", wt.DWORD), ("lpReserved", wt.LPWSTR), ("lpDesktop", wt.LPWSTR),
            ("lpTitle", wt.LPWSTR), ("dwX", wt.DWORD), ("dwY", wt.DWORD),
            ("dwXSize", wt.DWORD), ("dwYSize", wt.DWORD), ("dwXCountChars", wt.DWORD),
            ("dwYCountChars", wt.DWORD), ("dwFillAttribute", wt.DWORD), ("dwFlags", wt.DWORD),
            ("wShowWindow", wt.WORD), ("cbReserved2", wt.WORD),
            ("lpReserved2", ctypes.POINTER(wt.BYTE)),
            ("hStdInput", wt.HANDLE), ("hStdOutput", wt.HANDLE), ("hStdError", wt.HANDLE),
            ("lpAttributeList", ctypes.c_void_p),
        ]

    class PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wt.HANDLE), ("hThread", wt.HANDLE),
            ("dwProcessId", wt.DWORD), ("dwThreadId", wt.DWORD),
        ]

    hpcon_type = ctypes.c_void_p
    size_t = ctypes.c_size_t
    proc_thread_attribute_pseudoconsole = 0x00020016
    extended_startupinfo_present = 0x00080000
    startf_usestdhandles = 0x00000100

    kernel32.CreatePipe.argtypes = [ctypes.POINTER(wt.HANDLE), ctypes.POINTER(wt.HANDLE), ctypes.c_void_p, wt.DWORD]
    kernel32.CreatePipe.restype = wt.BOOL
    kernel32.CreatePseudoConsole.argtypes = [COORD, wt.HANDLE, wt.HANDLE, wt.DWORD, ctypes.POINTER(hpcon_type)]
    kernel32.CreatePseudoConsole.restype = ctypes.c_long
    kernel32.ClosePseudoConsole.argtypes = [hpcon_type]
    kernel32.ClosePseudoConsole.restype = None
    kernel32.InitializeProcThreadAttributeList.argtypes = [ctypes.c_void_p, wt.DWORD, wt.DWORD, ctypes.POINTER(size_t)]
    kernel32.InitializeProcThreadAttributeList.restype = wt.BOOL
    kernel32.UpdateProcThreadAttribute.argtypes = [
        ctypes.c_void_p, wt.DWORD, size_t, ctypes.c_void_p, size_t, ctypes.c_void_p, ctypes.c_void_p
    ]
    kernel32.UpdateProcThreadAttribute.restype = wt.BOOL
    kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
    kernel32.DeleteProcThreadAttributeList.restype = None
    kernel32.CreateProcessW.argtypes = [
        wt.LPCWSTR, wt.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, wt.BOOL, wt.DWORD,
        ctypes.c_void_p, wt.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(PROCESS_INFORMATION),
    ]
    kernel32.CreateProcessW.restype = wt.BOOL
    kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    kernel32.WaitForSingleObject.restype = wt.DWORD
    kernel32.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
    kernel32.TerminateProcess.restype = wt.BOOL
    kernel32.ReadFile.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
    kernel32.ReadFile.restype = wt.BOOL
    kernel32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
    kernel32.GetExitCodeProcess.restype = wt.BOOL
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    kernel32.CloseHandle.restype = wt.BOOL

    in_r, in_w = wt.HANDLE(), wt.HANDLE()
    out_r, out_w = wt.HANDLE(), wt.HANDLE()
    hpc = hpcon_type()
    attr_buf = None
    attr_initialized = False
    pi = PROCESS_INFORMATION()
    reader_thread = None
    chunks: list[bytes] = []
    timed_out = False
    exit_code = -1

    try:
        if not kernel32.CreatePipe(ctypes.byref(in_r), ctypes.byref(in_w), None, 0):
            raise OSError(ctypes.get_last_error(), "CreatePipe (input) failed")
        if not kernel32.CreatePipe(ctypes.byref(out_r), ctypes.byref(out_w), None, 0):
            raise OSError(ctypes.get_last_error(), "CreatePipe (output) failed")
        hr = kernel32.CreatePseudoConsole(COORD(200, 50), in_r, out_w, 0, ctypes.byref(hpc))
        if hr != 0:
            raise OSError(hr, f"CreatePseudoConsole failed: 0x{hr & 0xffffffff:08x}")
        kernel32.CloseHandle(in_r)
        in_r = wt.HANDLE()
        kernel32.CloseHandle(out_w)
        out_w = wt.HANDLE()

        def _reader():
            buf = ctypes.create_string_buffer(4096)
            read = wt.DWORD()
            while kernel32.ReadFile(out_r, buf, 4096, ctypes.byref(read), None) and read.value:
                chunks.append(buf.raw[:read.value])

        reader_thread = threading.Thread(target=_reader, daemon=True)
        reader_thread.start()

        attr_size = size_t(0)
        kernel32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(attr_size))
        attr_buf = ctypes.create_string_buffer(attr_size.value)
        if not kernel32.InitializeProcThreadAttributeList(attr_buf, 1, 0, ctypes.byref(attr_size)):
            raise OSError(ctypes.get_last_error(), "InitializeProcThreadAttributeList failed")
        attr_initialized = True
        if not kernel32.UpdateProcThreadAttribute(
            attr_buf, 0, proc_thread_attribute_pseudoconsole, hpc, ctypes.sizeof(hpcon_type), None, None
        ):
            raise OSError(ctypes.get_last_error(), "UpdateProcThreadAttribute failed")

        helper = (
            "import subprocess, sys\n"
            "try:\n"
            "    with open('CONOUT$', 'wb') as con:\n"
            "        r = subprocess.run(sys.argv[2:], stdout=con, stderr=con, stdin=subprocess.DEVNULL, timeout=float(sys.argv[1]))\n"
            "        raise SystemExit(r.returncode)\n"
            "except subprocess.TimeoutExpired:\n"
            "    raise SystemExit(124)\n"
        )
        args = [_conpty_python(), "-c", helper, str(timeout), str(executable), option]
        si = STARTUPINFOEXW()
        si.cb = ctypes.sizeof(STARTUPINFOEXW)
        si.dwFlags = startf_usestdhandles
        si.lpAttributeList = ctypes.addressof(attr_buf)
        cmd_buf = ctypes.create_unicode_buffer(subprocess.list2cmdline(args))
        if not kernel32.CreateProcessW(
            None, cmd_buf, None, None, False, extended_startupinfo_present,
            None, None, ctypes.byref(si), ctypes.byref(pi),
        ):
            raise OSError(ctypes.get_last_error(), "CreateProcessW failed")
        kernel32.CloseHandle(pi.hThread)
        pi.hThread = wt.HANDLE()

        wait = kernel32.WaitForSingleObject(pi.hProcess, int((timeout + 2) * 1000))
        if wait != 0:
            kernel32.TerminateProcess(pi.hProcess, 1)
            timed_out = True
        else:
            code = wt.DWORD()
            if kernel32.GetExitCodeProcess(pi.hProcess, ctypes.byref(code)):
                exit_code = int(code.value)
            if exit_code == 124:
                timed_out = True
    finally:
        if pi.hThread:
            kernel32.CloseHandle(pi.hThread)
        if pi.hProcess:
            kernel32.CloseHandle(pi.hProcess)
        if attr_initialized and attr_buf is not None:
            kernel32.DeleteProcThreadAttributeList(attr_buf)
        if hpc:
            kernel32.ClosePseudoConsole(hpc)
        if reader_thread is not None:
            reader_thread.join(timeout=2)
        if in_r:
            kernel32.CloseHandle(in_r)
        if in_w:
            kernel32.CloseHandle(in_w)
        if out_w:
            kernel32.CloseHandle(out_w)
        if out_r:
            kernel32.CloseHandle(out_r)

    if timed_out:
        raise subprocess.TimeoutExpired([str(executable), option], timeout)
    text = _strip_ansi(b"".join(chunks).decode("utf-8", "replace"))
    return exit_code, text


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


def _probe(executable, option, timeout=10) -> tuple[int, str]:
    if _is_windows_gui_exe(Path(executable)):
        return _probe_conpty(executable, option, timeout=timeout)
    result = subprocess.run(
        [str(executable), option], capture_output=True, text=True, errors="replace",
        timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return result.returncode, (result.stdout or "") + "\n" + (result.stderr or "")


def run_doctor(explicit_orca=None, workspace=None) -> dict:
    errors = []
    python_ok = sys.version_info >= (3, 12)
    if not python_ok:
        errors.append("Python 3.12 or later is required")
    path = version = None
    supports_stats = False
    try:
        path = locate_engine(explicit_orca)
        help_ok = False
        try:
            code, output = _probe(path, "--help")
            help_ok = code == 0 and "setup params error" not in output.lower()
            supports_stats = bool(re.search(r"--export-statistics\b", output))
            match = re.search(r"OrcaSlicer[^\r\n\d]*(\d+\.\d+(?:\.\d+)?(?:[-+][\w.-]+)?)", output, re.I | re.M)
            if match:
                version = match.group(1)
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(f"--help: {exc}")
        if version is None and help_ok:
            try:
                _code, output = _probe(path, "--version")
                match = re.search(
                    r"(?:OrcaSlicer[^\r\n\d]*|^\s*[vV]?)(\d+\.\d+(?:\.\d+)?(?:[-+][\w.-]+)?)",
                    output, re.I | re.M,
                )
                if match:
                    version = match.group(1)
            except (OSError, subprocess.SubprocessError) as exc:
                errors.append(f"--version: {exc}")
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
    local_printer_profiles = 0
    if path is not None:
        try:
            from .profiles import discover_profiles
            local_printer_profiles = int(discover_profiles(path, orca_version=version).get("machine_count", 0))
        except Exception:
            local_printer_profiles = 0
    return {"ok": not errors, "python_version": platform.python_version(), "python_ok": python_ok,
            "orca_path": str(path) if path else None, "orca_version": version,
            "local_printer_profiles": local_printer_profiles,
            "export_statistics": supports_stats, "workspace": str(directory) if directory is not None else None,
            "workspace_writable": writable, "errors": errors}
