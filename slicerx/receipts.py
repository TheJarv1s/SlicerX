"""Persistent request receipts for local optimization jobs."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile

from .contracts import validate_request_id


class ReceiptConflictError(ValueError):
    pass


class OutcomeUnknownError(RuntimeError):
    pass


def pid_is_alive(pid):
    """Treat inaccessible processes as alive to avoid replaying in-flight work."""
    if type(pid) is not int or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        if pid > 0xffffffff:
            return False
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER: no such PID
        try:
            return kernel.WaitForSingleObject(handle, 0) != 0
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):
        return False
    except PermissionError:
        pass
    return True


class ReceiptStore:
    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)

    def _path(self, request_id):
        validate_request_id(request_id)
        # Keep distinct case-sensitive IDs and reserved device names on Windows.
        stem = "".join(f"%{ord(c):02x}" if c.isupper() else c for c in request_id)
        device = stem.split(".")[0]
        if device in {"con", "aux", "prn", "nul"} or (
            len(device) == 4 and device[:3] in {"com", "lpt"} and device[3].isdigit()
        ):
            stem = "%" + stem
        path = self.directory / (stem + ".json")
        if path.is_symlink():
            raise ValueError("Invalid receipt path")
        return path

    @contextmanager
    def _locked(self):
        # Serialize short read/update transactions across store instances and processes.
        lock_path = self.directory / ".lock"
        if lock_path.is_symlink():
            raise ValueError("Invalid receipt lock path")
        with lock_path.open("a+b") as lock:
            lock.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name == "nt":
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)

    def _save(self, path, receipt):
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.directory,
                                         delete=False) as tmp:
            tmp_path = Path(tmp.name)
            try:
                json.dump(receipt, tmp, ensure_ascii=False)
                tmp.flush()
                os.fsync(tmp.fileno())
            except BaseException:
                tmp.close()
                tmp_path.unlink(missing_ok=True)
                raise
        try:
            tmp_path.replace(path)
        finally:
            tmp_path.unlink(missing_ok=True)

    def _read(self, path):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise OutcomeUnknownError("Incomplete receipt; request outcome unknown") from exc

    def begin(self, request_id, input_sha256, params_sha256, output_dir):
        path = self._path(request_id)
        receipt = dict(request_id=request_id, status="running", pid=os.getpid(),
                       input_sha256=input_sha256, params_sha256=params_sha256,
                       output_dir=str(output_dir), result_summary=None, error=None)
        with self._locked():
            if path.is_symlink():
                raise ValueError("Invalid receipt path")
            if path.exists():
                saved = self._read(path)
                if (saved["input_sha256"], saved["params_sha256"]) != (input_sha256, params_sha256):
                    raise ReceiptConflictError("Request ID used with different inputs or parameters")
                if saved["status"] in ("complete", "no_winner", "failed"):
                    return saved, True
                if saved["status"] == "running":
                    if pid_is_alive(saved["pid"]):
                        raise ReceiptConflictError("Request is currently running")
                    saved.update(status="outcome-unknown", error="Owner process exited")
                    self._save(path, saved)
                raise OutcomeUnknownError("Request outcome unknown")
            self._save(path, receipt)
        return receipt, False

    def finish(self, request_id, status, result_summary=None, error=None):
        if status not in ("complete", "no_winner", "failed"):
            raise ValueError("Invalid terminal receipt status")
        path = self._path(request_id)
        with self._locked():
            if path.is_symlink():
                raise ValueError("Invalid receipt path")
            receipt = self._read(path)
            if receipt["status"] != "running" or receipt["pid"] != os.getpid():
                raise ReceiptConflictError("Request is not running in this process")
            receipt.update(status=status, result_summary=result_summary, error=error)
            self._save(path, receipt)
            return receipt

