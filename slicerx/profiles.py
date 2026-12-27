"""Local OrcaSlicer profile discovery and safe 3MF printer remapping."""
from __future__ import annotations

import difflib
import json
import math
import os
import re
import shutil
import struct
import zipfile
from pathlib import Path
from threading import RLock
from xml.etree import ElementTree as ET

from .doctor import _probe, locate_engine
from .geometry import GeometryError, inspect_geometry
from .project import CONFIG, _CACHE, project_config, validate_offline_config

_PROFILE_CACHE: dict[tuple[str | None, str | None, str | None], dict] = {}
_VERSION_CACHE: dict[tuple[str, int], str | None] = {}
_CACHE_LOCK = RLock()

_SKIP_JSON_NAMES = frozenset({
    "blacklist.json",
    "cli_config.json",
    "filament_id_map.json",
    "filament_name_map.json",
    "filaments_color_codes.json",
    "support_recommended_params.json",
})

_PRESERVE_SCALAR_PROCESS_KEYS = (
    "layer_height",
    "initial_layer_print_height",
    "wall_loops",
    "top_shell_layers",
    "bottom_shell_layers",
    "top_shell_thickness",
    "bottom_shell_thickness",
    "sparse_infill_density",
    "sparse_infill_pattern",
    "enable_support",
    "support_type",
    "support_style",
    "support_on_build_plate_only",
    "support_threshold_angle",
    "support_top_z_distance",
    "support_bottom_z_distance",
    "support_interface_top_layers",
    "support_interface_bottom_layers",
    "support_filament",
    "support_interface_filament",
    "enable_prime_tower",
    "flush_into_infill",
    "flush_into_support",
    "print_sequence",
    "fuzzy_skin",
    "fuzzy_skin_thickness",
    "fuzzy_skin_point_distance",
    "seam_position",
    "brim_type",
    "brim_width",
    "curr_bed_type",
)

_VARIANT_CHECK_KEYS = (
    "outer_wall_speed",
    "inner_wall_speed",
    "travel_speed",
    "bridge_speed",
    "default_acceleration",
)

_PREFERRED_BBL_MODELS = (
    "Bambu Lab P1S",
    "Bambu Lab X1 Carbon",
    "Bambu Lab P1P",
    "Bambu Lab A1",
    "Bambu Lab X1E",
    "Bambu Lab X1",
)

_VERSION_RE = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?(?:\.(\d+))?")
_APP_TAG_RE = re.compile(
    r'(<metadata\b[^>]*\bname=["\']Application["\'][^>]*>)([^<]*)(</metadata>)',
    re.IGNORECASE,
)


def clear_profile_cache() -> None:
    """Clear in-memory profile and version caches (primarily for tests)."""
    with _CACHE_LOCK:
        _PROFILE_CACHE.clear()
        _VERSION_CACHE.clear()


def _parse_version_tuple(text: str | None) -> tuple[int, int, int, int] | None:
    if not text or not isinstance(text, str):
        return None
    match = _VERSION_RE.search(text)
    if not match:
        return None
    parts = [int(g) if g is not None else 0 for g in match.groups()]
    return (parts[0], parts[1], parts[2], parts[3])


def _format_config_version(ver: tuple[int, int, int, int]) -> str:
    return f"{ver[0]:02d}.{ver[1]:02d}.{ver[2]:02d}.{ver[3]:02d}"


def _detect_orca_version(orca_exe: Path | None) -> str | None:
    if orca_exe is None:
        return None
    resolved = Path(orca_exe).resolve()
    if not resolved.is_file():
        return None
    try:
        mtime = resolved.stat().st_mtime_ns
    except OSError:
        return None
    cache_key = (str(resolved), mtime)
    with _CACHE_LOCK:
        if cache_key in _VERSION_CACHE:
            return _VERSION_CACHE[cache_key]
    version = None
    try:
        code, output = _probe(resolved, "--help", timeout=10)
        if code == 0:
            match = re.search(
                r"OrcaSlicer[^\r\n\d]*(\d+\.\d+(?:\.\d+)?(?:[-+][\w.-]+)?)",
                output,
                re.I | re.M,
            )
            if match:
                version = match.group(1)
    except Exception:
        version = None
    with _CACHE_LOCK:
        _VERSION_CACHE[cache_key] = version
    return version


def _default_user_dir() -> Path | None:
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(appdata) / "OrcaSlicer" / "user"
    elif os.uname().sysname == "Darwin":  # pragma: no cover
        return Path.home() / "Library" / "Application Support" / "OrcaSlicer" / "user"
    else:  # pragma: no cover
        return Path.home() / ".config" / "OrcaSlicer" / "user"
    return None


def _default_appdata_system_dir() -> Path | None:
    user_dir = _default_user_dir()
    if user_dir is None:
        return None
    cand = user_dir.parent / "system"
    return cand if cand.is_dir() else None


def _stringify_value(val):
    """Convert numeric OPC values to OrcaSlicer project_settings string form."""
    if isinstance(val, bool):
        return "1" if val else "0"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        if not math.isfinite(val):
            return "nil"
        return f"{val:g}"
    if isinstance(val, list):
        return [_stringify_value(v) for v in val]
    return val


def _parse_opc_file(path: Path) -> tuple[str, dict[str, dict]]:
    """Parse an OrcaSlicer 2.5+ binary .opc (ZCRO v2) profile cache."""
    data = path.read_bytes()
    if len(data) < 24 or data[:4] != b"ZCRO":
        raise ValueError(f"Unsupported OPC header in {path}")
    pos = 4

    def u8() -> int:
        nonlocal pos
        v = data[pos]
        pos += 1
        return v

    def u16() -> int:
        nonlocal pos
        v = struct.unpack_from("<H", data, pos)[0]
        pos += 2
        return v

    def u32() -> int:
        nonlocal pos
        v = struct.unpack_from("<I", data, pos)[0]
        pos += 4
        return v

    def i32() -> int:
        nonlocal pos
        v = struct.unpack_from("<i", data, pos)[0]
        pos += 4
        return v

    def u64() -> int:
        nonlocal pos
        v = struct.unpack_from("<Q", data, pos)[0]
        pos += 8
        return v

    def f64() -> float:
        nonlocal pos
        v = struct.unpack_from("<d", data, pos)[0]
        pos += 8
        return v

    def rstr() -> str:
        nonlocal pos
        n = u64()
        if n > 50_000_000 or pos + n > len(data):
            raise ValueError(f"Invalid OPC string length {n} at {pos - 8}")
        s = data[pos : pos + n].decode("utf-8", errors="replace")
        pos += n
        return s

    def rstrlist() -> list[str]:
        n = u64()
        if n > 100_000:
            raise ValueError(f"Invalid OPC list length {n} at {pos - 8}")
        return [rstr() for _ in range(n)]

    _ver = u32()
    _payload_size = u64()
    _crc = u32()
    _kind = u32()
    vendor = rstr()
    _version = rstr()
    keys = [rstr() for _ in range(u64())]
    types = [u16() for _ in range(u64())]
    enums = [rstr() for _ in range(u64())]

    # Vendor & machine model metadata table
    for _ in range(u64()):
        _v = (rstr(), rstr(), rstr(), rstr(), rstr(), u64())
        for _ in range(u64()):
            _m_name = rstr()
            _m_sub = rstr()
            _m_id = rstr()
            _flag = u8()
            _m_fam = rstr()
            _nozzles = rstrlist()
            _mats = rstrlist()
            _beds_ex = rstrlist()
            _bed_model = rstr()
            _bed_tex = rstr()
            for _ in range(7):
                rstr()

    # Alias / substitution pairs (if any)
    for _ in range(u64()):
        rstr()
        rstr()
    for _ in range(u64()):
        rstr()
        rstr()

    def read_scalar(base: int):
        if base == 1:
            return f64()
        if base == 2:
            return i32()
        if base == 3:
            return rstr()
        if base == 4:
            v = f64()
            return f"{v:g}%" if math.isfinite(v) else "nil"
        if base == 5:
            val = f64()
            is_pct = u8()
            if not math.isfinite(val):
                return "nil"
            return f"{val:g}%" if is_pct else val
        if base == 6:
            return f"{f64():g}x{f64():g}"
        if base == 8:
            return "1" if u8() else "0"
        if base == 9:
            _ev = u32()
            idx = u16()
            return enums[idx] if idx < len(enums) else ""
        if base == 10:
            return [f"{f64():g}x{f64():g}" for _ in range(u64())]
        raise ValueError(f"Unknown OPC scalar base type {base}")

    def read_val(t: int):
        base = t & 0x3FFF
        is_vec = bool(t & 0x4000)
        if not is_vec:
            return read_scalar(base)
        if base == 9:
            cnt = u32()
            out = []
            for _ in range(cnt):
                idx = u16()
                if idx == 0:
                    u32()
                    out.append("nil")
                else:
                    out.append(enums[idx] if idx < len(enums) else "")
            return out
        if base == 5:
            cnt = u64()
            vals = [f64() for _ in range(cnt)]
            pcts = [u8() for _ in range(cnt)]
            return [
                "nil" if not math.isfinite(v) else (f"{v:g}%" if p else v)
                for v, p in zip(vals, pcts)
            ]
        return [read_scalar(base) for _ in range(u64())]

    cat_names = ("process", "filament", "machine")
    categories: dict[str, dict] = {"machine": {}, "process": {}, "filament": {}}
    for cat_idx in range(3):
        if pos + 4 > len(data):
            break
        n_presets = u32()
        for _ in range(n_presets):
            pname = rstr()
            ppath = rstr()
            n_fields = u32()
            fields: dict = {}
            for _ in range(n_fields):
                kidx = u16()
                fields[keys[kidx]] = _stringify_value(read_val(types[kidx]))
            inherits = rstr()
            _templates = rstrlist()
            _s3 = rstr()
            instantiation = rstr()
            setting_id = rstr()
            filament_id = rstr()
            _renamed = rstrlist()
            cat = cat_names[cat_idx]
            if ppath.startswith("machine/"):
                cat = "machine"
            elif ppath.startswith("process/"):
                cat = "process"
            elif ppath.startswith("filament/"):
                cat = "filament"
            categories[cat][pname] = {
                "name": pname,
                "vendor": vendor,
                "inherits": inherits,
                "instantiation": instantiation.lower() == "true",
                "setting_id": setting_id,
                "filament_id": filament_id,
                "path": f"{path}#{ppath}",
                "source": "system",
                "fields": fields,
            }
    return vendor, categories


def _load_json_tree(root: Path, source: str, categories: dict[str, dict]) -> None:
    if not root.is_dir():
        return
    for cat in ("machine", "process", "filament"):
        # Direct layout: <root>/<cat>/*.json AND nested layout: <root>/<vendor_or_user>/<cat>/*.json
        candidates: list[tuple[str, Path]] = []
        direct = root / cat
        if direct.is_dir():
            for p in sorted(direct.glob("*.json")):
                candidates.append((root.name, p))
        for child in sorted(root.iterdir()):
            if not child.is_dir() or child.name in ("machine", "process", "filament"):
                continue
            sub = child / cat
            if sub.is_dir():
                for p in sorted(sub.glob("*.json")):
                    candidates.append((child.name, p))
        for vendor, path in candidates:
            if path.name in _SKIP_JSON_NAMES:
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8-sig"))
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                continue
            if not isinstance(raw, dict):
                continue
            name = raw.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            inst_raw = raw.get("instantiation")
            if inst_raw is None:
                # User profiles often omit `instantiation` and are always selectable.
                instantiated = source == "user" or not name.startswith("fdm_")
            elif isinstance(inst_raw, bool):
                instantiated = inst_raw
            else:
                instantiated = str(inst_raw).strip().lower() == "true"
            inherits = raw.get("inherits")
            inherits_str = inherits.strip() if isinstance(inherits, str) else ""
            fields = {
                k: v
                for k, v in raw.items()
                if k not in ("type", "name", "inherits", "instantiation", "from", "setting_id", "filament_id")
            }
            categories[cat][name] = {
                "name": name,
                "vendor": vendor if source == "system" else (raw.get("vendor") or vendor),
                "inherits": inherits_str,
                "instantiation": instantiated,
                "setting_id": str(raw.get("setting_id") or ""),
                "filament_id": str(raw.get("filament_id") or ""),
                "path": str(path),
                "source": source,
                "fields": fields,
            }


def _resolve_fields(raw_cat: dict[str, dict], name: str) -> dict:
    chain: list[dict] = []
    cur = name
    seen: set[str] = set()
    while cur and cur not in seen and cur in raw_cat:
        seen.add(cur)
        entry = raw_cat[cur]
        chain.append(entry)
        cur = entry.get("inherits") or ""
    resolved: dict = {}
    for entry in reversed(chain):
        resolved.update(entry.get("fields") or {})
    return resolved


def _parse_bed_size_mm(printable_area, printable_height) -> list[float] | None:
    pts: list[tuple[float, float]] = []
    if isinstance(printable_area, list):
        for item in printable_area:
            if isinstance(item, str) and "x" in item.lower():
                parts = item.lower().split("x", 1)
                try:
                    pts.append((float(parts[0].strip()), float(parts[1].strip())))
                except ValueError:
                    continue
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                try:
                    pts.append((float(item[0]), float(item[1])))
                except (ValueError, TypeError):
                    continue
    if len(pts) < 3:
        return None
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    width = round(max(xs) - min(xs), 3)
    depth = round(max(ys) - min(ys), 3)
    height = 250.0
    if printable_height is not None:
        try:
            height = round(float(printable_height), 3)
        except (ValueError, TypeError):
            pass
    if width <= 0 or depth <= 0 or height <= 0:
        return None
    return [width, depth, height]


def _parse_bed_bounds_xy(printable_area) -> tuple[float, float, float, float] | None:
    pts: list[tuple[float, float]] = []
    if isinstance(printable_area, list):
        for item in printable_area:
            if isinstance(item, str) and "x" in item.lower():
                parts = item.lower().split("x", 1)
                try:
                    pts.append((float(parts[0].strip()), float(parts[1].strip())))
                except ValueError:
                    continue
    if len(pts) < 3:
        return None
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def _parse_nozzles(val) -> list[float]:
    if isinstance(val, (int, float)):
        return [round(float(val), 3)]
    if isinstance(val, str):
        try:
            return [round(float(val), 3)]
        except ValueError:
            return []
    if isinstance(val, list):
        out = []
        for item in val:
            try:
                out.append(round(float(item), 3))
            except (ValueError, TypeError):
                continue
        return out
    return []


def _count_extruder_variants(extruder_variant_list, fallback_extruders: int) -> int:
    if isinstance(extruder_variant_list, list) and extruder_variant_list:
        total = 0
        for item in extruder_variant_list:
            if isinstance(item, str) and item.strip():
                total += len([tok for tok in item.split(",") if tok.strip()])
            else:
                total += 1
        if total > 0:
            return total
    return max(1, fallback_extruders)


def _infer_vendor(name: str, printer_model: str, raw_vendor: str) -> str:
    text = f"{name} {printer_model}".casefold()
    if "bambu lab" in text or raw_vendor.upper() == "BBL":
        return "BBL"
    if raw_vendor and raw_vendor.lower() not in ("default", "user", "machine"):
        return raw_vendor
    first = (printer_model or name).split(" ", 1)[0].strip()
    return first or "Unknown"


def discover_profiles(
    orca_exe: Path | None = None,
    *,
    system_dir: Path | None = None,
    user_dir: Path | None = None,
    orca_version: str | None = None,
) -> dict:
    """Scan system and user OrcaSlicer profiles (JSON and .opc) with in-memory caching."""
    resolved_exe: Path | None = None
    if orca_exe is not None:
        p = Path(orca_exe).resolve()
        if p.is_file():
            resolved_exe = p
    elif system_dir is None:
        try:
            resolved_exe = locate_engine()
        except FileNotFoundError:
            resolved_exe = None

    sys_dir = Path(system_dir).resolve() if system_dir is not None else (
        (resolved_exe.parent / "resources" / "profiles").resolve() if resolved_exe is not None else None
    )
    extra_sys_dir = _default_appdata_system_dir() if system_dir is None and resolved_exe is not None else None
    usr_dir = Path(user_dir).resolve() if user_dir is not None else (
        _default_user_dir() if system_dir is None else None
    )

    cache_key = (
        str(sys_dir) if sys_dir else None,
        str(extra_sys_dir) if extra_sys_dir else None,
        str(usr_dir) if usr_dir else None,
    )
    with _CACHE_LOCK:
        cached = _PROFILE_CACHE.get(cache_key)
    if cached is not None:
        if orca_version is not None and cached.get("orca_version") != orca_version:
            return {**cached, "orca_version": orca_version}
        return cached

    categories: dict[str, dict] = {"machine": {}, "process": {}, "filament": {}}

    # 1. Load system .opc caches and JSON trees (resources/profiles first, then AppData/system overlay)
    for directory in (sys_dir, extra_sys_dir):
        if directory is None or not directory.is_dir():
            continue
        for opc_path in sorted(directory.glob("*.opc")):
            try:
                _vendor, parsed_cats = _parse_opc_file(opc_path)
            except Exception:
                continue
            for cat in ("machine", "process", "filament"):
                categories[cat].update(parsed_cats[cat])
        _load_json_tree(directory, "system", categories)

    # 2. Overlay user JSON profiles
    if usr_dir is not None and usr_dir.is_dir():
        _load_json_tree(usr_dir, "user", categories)

    # 3. Build metadata summaries for instantiated machines, processes, and filaments
    machines: dict[str, dict] = {}
    for name, entry in categories["machine"].items():
        if not entry.get("instantiation"):
            continue
        resolved = _resolve_fields(categories["machine"], name)
        nozzles = _parse_nozzles(resolved.get("nozzle_diameter"))
        extruder_count = max(1, len(nozzles))
        variant_count = _count_extruder_variants(resolved.get("extruder_variant_list"), extruder_count)
        bed_size = _parse_bed_size_mm(resolved.get("printable_area"), resolved.get("printable_height"))
        model_name = str(resolved.get("printer_model") or name)
        vendor = _infer_vendor(name, model_name, str(entry.get("vendor") or ""))
        single_mm = str(resolved.get("single_extruder_multi_material") or "0").strip() in ("1", "true", "True")
        def_fil = resolved.get("default_filament_profile")
        if isinstance(def_fil, str):
            def_fil_list = [def_fil]
        elif isinstance(def_fil, list):
            def_fil_list = [str(x) for x in def_fil if x]
        else:
            def_fil_list = []
        machines[name] = {
            "name": name,
            "vendor": vendor,
            "printer_model": model_name,
            "nozzle_diameter": nozzles or [0.4],
            "extruder_count": extruder_count,
            "extruder_variant_count": variant_count,
            "single_extruder_multi_material": single_mm,
            "bed_size_mm": bed_size,
            "printable_area": resolved.get("printable_area"),
            "printable_height": float(resolved["printable_height"]) if resolved.get("printable_height") is not None else (bed_size[2] if bed_size else None),
            "default_print_profile": resolved.get("default_print_profile"),
            "default_filament_profile": def_fil_list,
            "path": entry["path"],
            "source": entry["source"],
            "inherits": entry.get("inherits") or "",
            "setting_id": entry.get("setting_id") or "",
        }

    processes: dict[str, dict] = {}
    for name, entry in categories["process"].items():
        if not entry.get("instantiation"):
            continue
        processes[name] = {
            "name": name,
            "vendor": entry.get("vendor") or "",
            "path": entry["path"],
            "source": entry["source"],
            "inherits": entry.get("inherits") or "",
            "setting_id": entry.get("setting_id") or "",
        }

    filaments: dict[str, dict] = {}
    for name, entry in categories["filament"].items():
        if not entry.get("instantiation"):
            continue
        filaments[name] = {
            "name": name,
            "vendor": entry.get("vendor") or "",
            "path": entry["path"],
            "source": entry["source"],
            "inherits": entry.get("inherits") or "",
            "setting_id": entry.get("setting_id") or "",
        }

    detected_ver = orca_version if orca_version is not None else _detect_orca_version(resolved_exe)

    index = {
        "orca_exe": str(resolved_exe) if resolved_exe else None,
        "orca_version": detected_ver,
        "system_dir": str(sys_dir) if sys_dir and sys_dir.is_dir() else None,
        "user_dir": str(usr_dir) if usr_dir and usr_dir.is_dir() else None,
        "machines": machines,
        "processes": processes,
        "filaments": filaments,
        "raw_machines": categories["machine"],
        "raw_processes": categories["process"],
        "raw_filaments": categories["filament"],
        "machine_count": len(machines),
        "process_count": len(processes),
        "filament_count": len(filaments),
    }
    with _CACHE_LOCK:
        _PROFILE_CACHE[cache_key] = index
    return index


def get_printer_metadata(
    printer_settings_id: str,
    orca_exe: Path | None = None,
    *,
    index: dict | None = None,
) -> dict | None:
    if not printer_settings_id:
        return None
    idx = index if index is not None else discover_profiles(orca_exe)
    machines = idx.get("machines") or {}
    if printer_settings_id in machines:
        return dict(machines[printer_settings_id])
    target_cf = printer_settings_id.casefold()
    for name, meta in machines.items():
        if name.casefold() == target_cf:
            return dict(meta)
    return None


def is_printer_supported(
    printer_settings_id: str,
    orca_exe: Path | None = None,
    *,
    index: dict | None = None,
) -> bool:
    return get_printer_metadata(printer_settings_id, orca_exe, index=index) is not None


def _read_3mf_application(source_3mf: Path) -> str | None:
    try:
        with zipfile.ZipFile(source_3mf) as zf:
            if "3D/3dmodel.model" not in zf.namelist():
                return None
            raw = zf.read("3D/3dmodel.model").decode("utf-8", errors="replace")
            match = _APP_TAG_RE.search(raw)
            return match.group(2).strip() if match else None
    except (OSError, zipfile.BadZipFile):
        return None


def check_project_printer_support(
    source_3mf: Path,
    *,
    orca_exe: Path | None = None,
    index: dict | None = None,
    orca_version: str | None = None,
) -> dict:
    """Check whether a 3MF project's printer and schema are supported by local OrcaSlicer."""
    cfg = project_config(source_3mf)
    idx = index if index is not None else discover_profiles(orca_exe, orca_version=orca_version)
    printer_id = str(cfg.get("printer_settings_id") or cfg.get("printer_model") or "").strip()
    printer_model = str(cfg.get("printer_model") or "").strip()
    meta = get_printer_metadata(printer_id, orca_exe, index=idx) if printer_id else None
    issues: list[str] = []

    if not printer_id:
        issues.append("Project is missing printer_settings_id")
    elif meta is None:
        issues.append(f"Printer profile '{printer_id}' is not installed in local OrcaSlicer")

    local_ver_str = orca_version or idx.get("orca_version")
    local_ver = _parse_version_tuple(local_ver_str)
    app_str = _read_3mf_application(source_3mf)
    app_ver = _parse_version_tuple(app_str)
    cfg_ver = _parse_version_tuple(str(cfg.get("version") or ""))
    proj_ver = app_ver or cfg_ver
    if local_ver is not None and proj_ver is not None and proj_ver[:3] > local_ver[:3]:
        issues.append(
            f"Project file version {proj_ver[0]}.{proj_ver[1]}.{proj_ver[2]}.{proj_ver[3]} "
            f"is newer than local OrcaSlicer {local_ver_str}"
        )

    if meta is not None:
        proj_nozzles = _parse_nozzles(cfg.get("nozzle_diameter"))
        local_extruders = int(meta.get("extruder_count") or 1)
        if proj_nozzles and len(proj_nozzles) != local_extruders:
            issues.append(
                f"Extruder count mismatch: project has {len(proj_nozzles)} vs local profile {local_extruders}"
            )
        local_variants = int(meta.get("extruder_variant_count") or local_extruders)
        for key in _VARIANT_CHECK_KEYS:
            val = cfg.get(key)
            if isinstance(val, list) and len(val) > 1 and len(val) != local_variants:
                issues.append(
                    f"Multi-nozzle/variant schema mismatch on {key}: project has {len(val)} entries vs local profile {local_variants}"
                )
                break

    return {
        "printer_settings_id": printer_id or None,
        "printer_model": printer_model or None,
        "printer_in_index": meta is not None,
        "printer_supported_locally": meta is not None and not issues,
        "compatibility_issues": issues,
        "local_metadata": meta,
    }


def _model_dimensions_mm(source_3mf: Path) -> tuple[float, float, float]:
    geom = inspect_geometry(source_3mf, require_on_bed=False)
    objs = geom.get("objects") or []
    if not objs:
        raise GeometryError("No printable objects in 3MF")
    min_x = min(o["bounds_mm"][0] for o in objs)
    min_y = min(o["bounds_mm"][1] for o in objs)
    min_z = min(o["bounds_mm"][2] for o in objs)
    max_x = max(o["bounds_mm"][3] for o in objs)
    max_y = max(o["bounds_mm"][4] for o in objs)
    max_z = max(o["bounds_mm"][5] for o in objs)
    return (round(max_x - min_x, 3), round(max_y - min_y, 3), round(max_z - min_z, 3))


def _fits_bed(model_dims: tuple[float, float, float], bed_size_mm: list[float] | None) -> bool:
    if not bed_size_mm or len(bed_size_mm) < 3:
        return True
    dx, dy, dz = model_dims
    bx, by, bz = float(bed_size_mm[0]), float(bed_size_mm[1]), float(bed_size_mm[2])
    # Allow 90-degree XY placement on bed as well, require strict Z fit.
    xy_fits = (dx <= bx + 1e-3 and dy <= by + 1e-3) or (dy <= bx + 1e-3 and dx <= by + 1e-3)
    return xy_fits and dz <= bz + 1e-3


def _lookup_explicit_printer(target_printer: str, machines: dict[str, dict]) -> dict:
    needle = target_printer.strip()
    if not needle:
        raise ValueError("Printer profile name cannot be empty")
    if needle in machines:
        return machines[needle]
    needle_cf = needle.casefold()
    exact_ci = [m for name, m in machines.items() if name.casefold() == needle_cf]
    if len(exact_ci) == 1:
        return exact_ci[0]
    sub_matches = [m for name, m in machines.items() if needle_cf in name.casefold()]
    if len(sub_matches) == 1:
        return sub_matches[0]
    if len(sub_matches) > 1:
        # Prefer exact prefix match if unique, otherwise fail closed with candidates
        prefix = [m for m in sub_matches if m["name"].casefold().startswith(needle_cf)]
        if len(prefix) == 1:
            return prefix[0]
        sample = ", ".join(sorted(m["name"] for m in sub_matches)[:8])
        raise ValueError(
            f"Ambiguous printer profile '{target_printer}' ({len(sub_matches)} matches): {sample}"
        )
    close = difflib.get_close_matches(needle, list(machines.keys()), n=5, cutoff=0.45)
    hint = f" Closest matches: {', '.join(close)}" if close else ""
    raise ValueError(f"Unknown local printer profile: '{target_printer}'.{hint}")


def _select_auto_printer(
    source_cfg: dict,
    model_dims: tuple[float, float, float],
    machines: dict[str, dict],
    *,
    exclude_name: str | None = None,
) -> dict:
    if not machines:
        raise ValueError("No local OrcaSlicer printer profiles found; cannot auto-remap printer")
    src_id = str(source_cfg.get("printer_settings_id") or "")
    src_model = str(source_cfg.get("printer_model") or "")
    src_vendor = _infer_vendor(src_id, src_model, "")
    src_nozzles = _parse_nozzles(source_cfg.get("nozzle_diameter"))
    src_nozzle = src_nozzles[0] if src_nozzles else 0.4
    src_bed = _parse_bed_size_mm(source_cfg.get("printable_area"), source_cfg.get("printable_height"))
    wants_ams = (
        str(source_cfg.get("single_extruder_multi_material") or "0").strip() in ("1", "true", "True")
        or (isinstance(source_cfg.get("filament_colour"), list) and len(source_cfg["filament_colour"]) > 1)
    )

    candidates = []
    for name, meta in machines.items():
        if exclude_name and name == exclude_name:
            continue
        if not _fits_bed(model_dims, meta.get("bed_size_mm")):
            continue
        nozzles = meta.get("nozzle_diameter") or [0.4]
        nozzle_diff = abs(nozzles[0] - src_nozzle)
        same_vendor = meta.get("vendor", "").casefold() == src_vendor.casefold()
        is_single_ext = int(meta.get("extruder_count") or 1) == 1
        has_ams = bool(meta.get("single_extruder_multi_material"))
        bed = meta.get("bed_size_mm") or [256.0, 256.0, 250.0]
        bed_delta = (
            abs(bed[0] - src_bed[0]) + abs(bed[1] - src_bed[1])
            if src_bed is not None
            else 0.0
        )
        # Prefer well-tested BBL flagship single-extruder AMS profiles (P1S, X1 Carbon, ...)
        pref_rank = len(_PREFERRED_BBL_MODELS)
        for idx_p, pref_model in enumerate(_PREFERRED_BBL_MODELS):
            if meta.get("printer_model") == pref_model:
                pref_rank = idx_p
                break
        is_system = meta.get("source") == "system"
        score = (
            0 if same_vendor else 1,
            0 if is_single_ext else 1,
            0 if (not wants_ams or has_ams) else 1,
            0 if nozzle_diff < 0.02 else 1,
            round(nozzle_diff, 3),
            pref_rank,
            round(bed_delta, 1),
            0 if is_system else 1,
            name,
        )
        candidates.append((score, meta))

    if not candidates:
        raise ValueError(
            f"No local printer profile fits model dimensions "
            f"{model_dims[0]:.1f}x{model_dims[1]:.1f}x{model_dims[2]:.1f} mm"
        )
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1]


def _pick_compatible_process(
    index: dict,
    target_meta: dict,
    target_machine_fields: dict,
    source_cfg: dict,
) -> tuple[str, dict]:
    raw_proc = index.get("raw_processes") or {}
    target_name = target_meta["name"]
    default_proc = target_machine_fields.get("default_print_profile")
    if isinstance(default_proc, str) and default_proc in raw_proc:
        return default_proc, _resolve_fields(raw_proc, default_proc)

    src_lh = source_cfg.get("layer_height")
    try:
        src_lh_f = float(src_lh) if src_lh is not None else 0.2
    except (ValueError, TypeError):
        src_lh_f = 0.2

    matches = []
    for pname, entry in (index.get("processes") or {}).items():
        fields = _resolve_fields(raw_proc, pname)
        compat = fields.get("compatible_printers")
        if isinstance(compat, list) and target_name in compat:
            try:
                lh = float(fields.get("layer_height") or 0.2)
            except (ValueError, TypeError):
                lh = 0.2
            is_std = 0 if "standard" in pname.casefold() else 1
            matches.append((abs(lh - src_lh_f), is_std, pname, fields))
    if matches:
        matches.sort(key=lambda item: (item[0], item[1], item[2]))
        return matches[0][2], matches[0][3]
    return str(source_cfg.get("print_settings_id") or "0.20mm Standard"), {}


def _pick_compatible_filament(
    index: dict,
    target_meta: dict,
    target_machine_fields: dict,
    filament_type: str,
) -> tuple[str, dict]:
    raw_fil = index.get("raw_filaments") or {}
    target_name = target_meta["name"]
    ftype = (filament_type or "PLA").strip().upper()
    default_list = target_meta.get("default_filament_profile") or []
    # Check default filament first when filament type matches
    for dname in default_list:
        if dname in raw_fil:
            fields = _resolve_fields(raw_fil, dname)
            ft = fields.get("filament_type")
            ft_val = (ft[0] if isinstance(ft, list) and ft else str(ft or "")).strip().upper()
            if ft_val == ftype:
                return dname, fields

    matches = []
    for fname in (index.get("filaments") or {}):
        fields = _resolve_fields(raw_fil, fname)
        compat = fields.get("compatible_printers")
        has_explicit_compat = isinstance(compat, list) and bool(compat)
        if has_explicit_compat and target_name not in compat:
            continue
        ft = fields.get("filament_type")
        ft_val = (ft[0] if isinstance(ft, list) and ft else str(ft or "")).strip().upper()
        if ft_val != ftype:
            continue
        explicit_rank = 0 if (has_explicit_compat and target_name in compat) else 1
        same_vendor = 0 if (index["filaments"][fname].get("vendor") == target_meta.get("vendor")) else 1
        target_vc = int(target_meta.get("extruder_variant_count") or 1)
        nt = fields.get("nozzle_temperature")
        vc_match = 0 if (isinstance(nt, list) and len(nt) == target_vc) else 1
        is_generic = 0 if fname.startswith("Generic ") else (1 if "Basic" in fname else 2)
        matches.append((same_vendor, explicit_rank, vc_match, is_generic, fname, fields))
    if matches:
        matches.sort(key=lambda item: (item[0], item[1], item[2], item[3], item[4]))
        return matches[0][4], matches[0][5]

    if default_list and default_list[0] in raw_fil:
        return default_list[0], _resolve_fields(raw_fil, default_list[0])
    return f"Generic {ftype}", {}


def _expand_per_filament(value, n_fil: int, variant_count: int, target_ref=None):
    """Normalize a filament list setting across slots with consistent length."""
    if not isinstance(value, list):
        return value
    if not value:
        return []
    base_len = len(target_ref) if isinstance(target_ref, list) and target_ref else len(value)
    # If each single-filament preset stores `variant_count` entries (e.g. nozzle_temperature),
    # repeat per slot accordingly.
    per_slot = variant_count if base_len == variant_count and variant_count > 1 else 1
    elem = value[0]
    return [elem for _ in range(n_fil * per_slot)]


def _target_variant_names(target_machine_fields: dict) -> list[str]:
    raw = target_machine_fields.get("extruder_variant_list")
    out: list[str] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, str) and item.strip():
                out.extend(tok.strip() for tok in item.split(",") if tok.strip())
    return out


def _merge_filament_configs(
    slot_fields: list[dict],
    source_cfg: dict,
    variant_count: int,
    variant_names: list[str] | None = None,
) -> dict:
    """Combine per-slot resolved filament presets into project_settings lists."""
    n_fil = len(slot_fields)
    if n_fil == 0:
        return {}
    all_keys: set[str] = set()
    for sf in slot_fields:
        all_keys.update(sf.keys())

    # Compute per-slot active variants matching target machine's extruder_variant_list
    slot_variants: list[list[str]] = []
    for sf in slot_fields:
        if variant_names and variant_count > 1:
            sf_vars = sf.get("filament_extruder_variant")
            if isinstance(sf_vars, list) and sf_vars:
                matched = [v for v in variant_names if v in sf_vars]
                slot_variants.append(matched if matched else [variant_names[0]])
            else:
                nt = sf.get("nozzle_temperature")
                if isinstance(nt, list) and len(nt) >= variant_count:
                    slot_variants.append(list(variant_names))
                else:
                    slot_variants.append([variant_names[0]])
        else:
            slot_variants.append([variant_names[0]] if variant_names else ["Direct Drive Standard"])

    merged: dict = {}
    if variant_names and variant_count > 1:
        merged["filament_extruder_variant"] = [v for sv in slot_variants for v in sv]
        merged["filament_self_index"] = [
            str(i + 1) for i, sv in enumerate(slot_variants) for _ in sv
        ]
    elif n_fil > 0:
        merged["filament_self_index"] = [str(i + 1) for i in range(n_fil)]

    for key in sorted(all_keys):
        if key in (
            "compatible_printers",
            "compatible_printers_condition",
            "filament_settings_id",
            "filament_colour",
            "filament_type",
            "filament_extruder_variant",
            "filament_self_index",
        ):
            continue
        # Check if any slot has a list value for this key
        sample = next((sf[key] for sf in slot_fields if key in sf and sf[key] is not None), None)
        if isinstance(sample, list):
            # Determine if this key is per-variant (multi-variant length > 1 in any preset)
            is_per_variant = variant_count > 1 and any(
                isinstance(sf.get(key), list) and len(sf[key]) > 1
                for sf in slot_fields
            )
            slot_lists = []
            for idx_s, sf in enumerate(slot_fields):
                per_slot = len(slot_variants[idx_s]) if is_per_variant else 1
                v = sf.get(key)
                if isinstance(v, list) and v:
                    if len(v) >= per_slot:
                        slot_lists.extend(v[:per_slot])
                    else:
                        slot_lists.extend([v[0]] * per_slot)
                elif v is not None:
                    slot_lists.extend([v] * per_slot)
                else:
                    fallback = sample[0] if sample else "0"
                    slot_lists.extend([fallback] * per_slot)
            merged[key] = slot_lists
        else:
            # Scalar filament metadata: keep first non-None
            merged[key] = sample
    return merged


def _align_machine_and_process_config(
    source_cfg: dict,
    target_meta: dict,
    target_machine_fields: dict,
    target_process_name: str,
    target_process_fields: dict,
    slot_names: list[str],
    slot_fields: list[dict],
    local_version_str: str | None,
) -> dict:
    """Build a clean, OrcaSlicer-compatible project_settings.config for target printer."""
    new_cfg: dict = {}
    # 1. Process base
    for k, v in target_process_fields.items():
        if k in ("compatible_printers", "compatible_printers_condition"):
            continue
        new_cfg[k] = v

    # 2. Filament merged per slot
    variant_count = int(target_meta.get("extruder_variant_count") or 1)
    variant_names = _target_variant_names(target_machine_fields)
    fil_merged = _merge_filament_configs(slot_fields, source_cfg, variant_count, variant_names)
    new_cfg.update(fil_merged)

    # 3. Target machine overrides (takes priority for hardware/bed/G-code/extruder layout)
    for k, v in target_machine_fields.items():
        if k in ("compatible_printers", "compatible_printers_condition"):
            continue
        new_cfg[k] = v

    # 4. Preserve user's scalar print intent from source_cfg where compatible
    for key in _PRESERVE_SCALAR_PROCESS_KEYS:
        if key not in source_cfg or source_cfg[key] is None:
            continue
        src_val = source_cfg[key]
        # Only copy scalars (or string values), never mismatched multi-nozzle arrays
        if isinstance(src_val, (str, int, float, bool)):
            new_cfg[key] = _stringify_value(src_val)

    # 5. Preserve filament colours and types from source (AMS slots)
    src_colours = source_cfg.get("filament_colour")
    src_types = source_cfg.get("filament_type")
    n_fil = len(slot_names)
    if isinstance(src_colours, list) and len(src_colours) == n_fil:
        new_cfg["filament_colour"] = list(src_colours)
    else:
        new_cfg["filament_colour"] = ["#26A69A"] * n_fil
    if isinstance(src_types, list) and len(src_types) == n_fil:
        new_cfg["filament_type"] = list(src_types)
    else:
        new_cfg["filament_type"] = ["PLA"] * n_fil

    # 6. Core identity fields
    new_cfg["printer_settings_id"] = target_meta["name"]
    new_cfg["printer_model"] = target_meta["printer_model"]
    if target_meta.get("nozzle_diameter"):
        new_cfg["printer_variant"] = f"{target_meta['nozzle_diameter'][0]:g}"
        new_cfg["nozzle_diameter"] = [f"{d:g}" for d in target_meta["nozzle_diameter"]]
    new_cfg["print_settings_id"] = target_process_name
    new_cfg["filament_settings_id"] = list(slot_names)
    new_cfg["from"] = "project"

    # Match local OrcaSlicer version so CLI Version Check always passes
    local_ver = _parse_version_tuple(local_version_str) or (2, 5, 5, 0)
    new_cfg["version"] = _format_config_version(local_ver)

    # Reset different_settings_to_system to match [process, *filaments, machine]
    new_cfg["different_settings_to_system"] = [""] * (n_fil + 2)

    # Ensure no external post-processing scripts are carried over
    new_cfg["post_process"] = []
    validate_offline_config(new_cfg)
    return new_cfg


def _rewrite_3dmodel_xml(
    raw_xml: bytes,
    *,
    local_version_str: str | None,
    recenter_delta_xy: tuple[float, float] | None = None,
) -> bytes:
    """Update Application version metadata and optionally recenter build items on target bed."""
    text = raw_xml.decode("utf-8", errors="replace")
    target_app = f"OrcaSlicer-{local_version_str or '2.5.5'}"
    if _APP_TAG_RE.search(text):
        text = _APP_TAG_RE.sub(lambda m: f"{m.group(1)}{target_app}{m.group(3)}", text, count=1)

    if recenter_delta_xy is not None and (abs(recenter_delta_xy[0]) > 1e-4 or abs(recenter_delta_xy[1]) > 1e-4):
        dx, dy = recenter_delta_xy
        ET.register_namespace("", "http://schemas.microsoft.com/3dmanufacturing/core/2015/02")
        ET.register_namespace("p", "http://schemas.microsoft.com/3dmanufacturing/production/2015/06")
        ET.register_namespace("BambuStudio", "http://schemas.bambulab.com/package/2021")
        root = ET.fromstring(text.encode("utf-8"))
        core = "{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}"
        build = root.find(core + "build")
        if build is not None:
            for item in build.findall(core + "item"):
                t_str = item.get("transform")
                if t_str:
                    vals = [float(x) for x in t_str.split()]
                    if len(vals) == 12:
                        vals[9] += dx
                        vals[10] += dy
                        item.set("transform", " ".join(f"{v:.10g}" for v in vals))
                else:
                    item.set("transform", f"1 0 0 0 1 0 0 0 1 {dx:.10g} {dy:.10g} 0")
        return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="utf-8")

    return text.encode("utf-8")


def _rewrite_model_settings_xml(raw_xml: bytes, n_filaments: int, target_extruders: int) -> bytes:
    """Normalize filament_maps / extruder references in Metadata/model_settings.config."""
    if b"<!DOCTYPE" in raw_xml.upper() or b"<!ENTITY" in raw_xml.upper():
        return raw_xml
    try:
        root = ET.fromstring(raw_xml)
    except ET.ParseError:
        return raw_xml
    max_slot = max(1, n_filaments)
    for elem in root.iter("metadata"):
        key = elem.get("key")
        val = elem.get("value")
        if key == "extruder" and val is not None:
            try:
                ext_idx = int(val)
                if ext_idx < 1 or ext_idx > max_slot:
                    elem.set("value", "1")
            except ValueError:
                pass
        elif key == "filament_maps" and target_extruders == 1:
            elem.set("value", " ".join(["1"] * max_slot))
        elif key == "filament_volume_maps" and target_extruders == 1:
            elem.set("value", " ".join(["0"] * max_slot))
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="utf-8")


def resolve_target_printer(
    target_printer: str,
    source_3mf: Path | None = None,
    *,
    orca_exe: Path | None = None,
    index: dict | None = None,
    orca_version: str | None = None,
) -> dict:
    """Validate and resolve a --printer-profile target (auto or explicit name) without mutating files."""
    if not isinstance(target_printer, str) or not target_printer.strip():
        raise ValueError("Invalid --printer-profile value")
    idx = index if index is not None else discover_profiles(orca_exe, orca_version=orca_version)
    machines = idx.get("machines") or {}

    if target_printer.strip().lower() == "auto":
        if source_3mf is None or Path(source_3mf).suffix.lower() != ".3mf":
            return {
                "applied": False,
                "from_printer": None,
                "to_printer": None,
                "reason": "non_3mf_input",
                "bed_size_mm": None,
            }
        support = check_project_printer_support(
            Path(source_3mf), orca_exe=orca_exe, index=idx, orca_version=orca_version
        )
        src_printer = support["printer_settings_id"]
        if support["printer_supported_locally"]:
            meta = support["local_metadata"] or {}
            return {
                "applied": False,
                "from_printer": src_printer,
                "to_printer": src_printer,
                "reason": "already_supported_locally",
                "bed_size_mm": meta.get("bed_size_mm"),
            }
        cfg = project_config(Path(source_3mf))
        dims = _model_dimensions_mm(Path(source_3mf))
        exclude = src_printer if support["printer_in_index"] else None
        chosen = _select_auto_printer(cfg, dims, machines, exclude_name=exclude)
        reason = "; ".join(support["compatibility_issues"]) or "auto_incompatible_printer"
        return {
            "applied": True,
            "from_printer": src_printer,
            "to_printer": chosen["name"],
            "reason": reason,
            "bed_size_mm": chosen.get("bed_size_mm"),
            "_target_meta": chosen,
        }

    # Explicit profile name
    chosen = _lookup_explicit_printer(target_printer, machines)
    src_printer = None
    if source_3mf is not None and Path(source_3mf).suffix.lower() == ".3mf":
        cfg = project_config(Path(source_3mf))
        src_printer = str(cfg.get("printer_settings_id") or cfg.get("printer_model") or "")
        dims = _model_dimensions_mm(Path(source_3mf))
        bed = chosen.get("bed_size_mm")
        if not _fits_bed(dims, bed):
            raise ValueError(
                f"Model dimensions ({dims[0]:.1f}x{dims[1]:.1f}x{dims[2]:.1f} mm) do not fit "
                f"target printer '{chosen['name']}' bed ({bed[0]:.1f}x{bed[1]:.1f}x{bed[2]:.1f} mm)"
            )
    return {
        "applied": True,
        "from_printer": src_printer,
        "to_printer": chosen["name"],
        "reason": f"explicit_printer_profile:{target_printer}",
        "bed_size_mm": chosen.get("bed_size_mm"),
        "_target_meta": chosen,
    }


def remap_project_printer(
    source_3mf: Path,
    out_3mf: Path,
    *,
    target_printer: str,
    orca_exe: Path | None = None,
    index: dict | None = None,
    orca_version: str | None = None,
) -> dict:
    """Remap a 3MF project to a working local OrcaSlicer printer profile.

    Returns a structured `printer_remap` summary dict:
    `{applied, from_printer, to_printer, reason, bed_size_mm}`.
    """
    source_3mf = Path(source_3mf)
    out_3mf = Path(out_3mf)
    idx = index if index is not None else discover_profiles(orca_exe, orca_version=orca_version)
    decision = resolve_target_printer(
        target_printer, source_3mf, orca_exe=orca_exe, index=idx, orca_version=orca_version
    )
    summary = {
        "applied": bool(decision["applied"]),
        "from_printer": decision["from_printer"],
        "to_printer": decision["to_printer"],
        "reason": decision["reason"],
        "bed_size_mm": decision["bed_size_mm"],
    }
    if not summary["applied"]:
        if out_3mf.resolve() != source_3mf.resolve():
            out_3mf.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source_3mf, out_3mf)
        return summary

    target_meta = decision["_target_meta"]
    target_name = target_meta["name"]
    source_cfg = project_config(source_3mf)

    raw_machines = idx.get("raw_machines") or {}
    target_machine_fields = _resolve_fields(raw_machines, target_name)
    proc_name, target_proc_fields = _pick_compatible_process(
        idx, target_meta, target_machine_fields, source_cfg
    )

    src_types = source_cfg.get("filament_type")
    if isinstance(src_types, list) and src_types:
        fil_types = [str(t) for t in src_types]
    elif isinstance(src_types, str) and src_types.strip():
        fil_types = [src_types.strip()]
    else:
        fil_types = ["PLA"]

    slot_names: list[str] = []
    slot_fields: list[dict] = []
    for ftype in fil_types:
        fname, ffields = _pick_compatible_filament(idx, target_meta, target_machine_fields, ftype)
        slot_names.append(fname)
        slot_fields.append(ffields)

    local_ver_str = orca_version or idx.get("orca_version") or "2.5.5"
    new_cfg = _align_machine_and_process_config(
        source_cfg,
        target_meta,
        target_machine_fields,
        proc_name,
        target_proc_fields,
        slot_names,
        slot_fields,
        local_ver_str,
    )

    # Check if model's world XY bounds need recentering onto the target bed
    recenter_delta_xy = None
    bed_xy = _parse_bed_bounds_xy(target_machine_fields.get("printable_area"))
    if bed_xy is not None:
        geom = inspect_geometry(source_3mf, require_on_bed=False)
        objs = geom.get("objects") or []
        if objs:
            min_x = min(o["bounds_mm"][0] for o in objs)
            min_y = min(o["bounds_mm"][1] for o in objs)
            max_x = max(o["bounds_mm"][3] for o in objs)
            max_y = max(o["bounds_mm"][4] for o in objs)
            bx0, by0, bx1, by1 = bed_xy
            if min_x < bx0 + 1.0 or max_x > bx1 - 1.0 or min_y < by0 + 1.0 or max_y > by1 - 1.0:
                cx = (min_x + max_x) / 2.0
                cy = (min_y + max_y) / 2.0
                tcx = (bx0 + bx1) / 2.0
                tcy = (by0 + by1) / 2.0
                recenter_delta_xy = (tcx - cx, tcy - cy)

    target_extruders = int(target_meta.get("extruder_count") or 1)
    out_3mf.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_3mf.with_suffix(out_3mf.suffix + ".tmp")
    try:
        with zipfile.ZipFile(source_3mf) as archive, zipfile.ZipFile(
            tmp_out, "w", compression=zipfile.ZIP_DEFLATED
        ) as out:
            for info in archive.infolist():
                name = info.filename
                if _CACHE.fullmatch(name) or name == "Metadata/slice_info.config":
                    continue
                if name == CONFIG:
                    out.writestr(info, json.dumps(new_cfg, ensure_ascii=False).encode("utf-8"))
                elif name == "3D/3dmodel.model":
                    rewritten = _rewrite_3dmodel_xml(
                        archive.read(info),
                        local_version_str=local_ver_str,
                        recenter_delta_xy=recenter_delta_xy,
                    )
                    out.writestr(info, rewritten)
                elif name == "Metadata/model_settings.config":
                    rewritten_ms = _rewrite_model_settings_xml(
                        archive.read(info),
                        n_filaments=len(slot_names),
                        target_extruders=target_extruders,
                    )
                    out.writestr(info, rewritten_ms)
                elif info.is_dir():
                    out.writestr(info, b"")
                else:
                    with archive.open(info) as inp, out.open(info, "w", force_zip64=True) as dst:
                        shutil.copyfileobj(inp, dst, 1024 * 1024)
        tmp_out.replace(out_3mf)
    finally:
        tmp_out.unlink(missing_ok=True)

    return summary
