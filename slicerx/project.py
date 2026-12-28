"""Preserve embedded Orca settings on project re-import; never edit sliced G-code."""
from __future__ import annotations

import json
import re
import shutil
import zipfile
from pathlib import Path

CONFIG = 'Metadata/project_settings.config'
_MAX_CONFIG = 24 * 1024 * 1024
_RESET = re.compile(r'^[ \t]*G92[ \t]*E(?:0(?:\.0*)?|\.0+)[ \t]*(?:;.*)?$', re.MULTILINE)
_CACHE = re.compile(r'Metadata/plate_\d+\.(?:gcode(?:\.md5)?|statistics\.json)')

_PROCESS_LOCK_KEYS = frozenset({
    'layer_height', 'initial_layer_print_height', 'wall_loops',
    'top_shell_layers', 'bottom_shell_layers', 'top_shell_thickness', 'bottom_shell_thickness',
    'sparse_infill_density', 'sparse_infill_pattern',
    'enable_support', 'support_type', 'support_style', 'support_on_build_plate_only',
    'support_threshold_angle', 'support_top_z_distance', 'support_bottom_z_distance',
    'support_interface_top_layers', 'support_interface_bottom_layers',
    'support_filament', 'support_interface_filament',
    'enable_prime_tower', 'prime_tower_width', 'prime_tower_brim_width', 'wipe_tower_wall_type',
    'flush_into_infill', 'flush_into_support', 'flush_multiplier',
    'print_sequence', 'fuzzy_skin', 'fuzzy_skin_thickness', 'fuzzy_skin_point_distance',
    'seam_position', 'outer_wall_speed', 'inner_wall_speed', 'travel_speed',
    'brim_type', 'brim_width',
})
_FILAMENT_LOCK_KEYS = frozenset({
    'filament_colour', 'filament_type', 'nozzle_temperature', 'textured_plate_temp', 'bed_temperature',
})
_MACHINE_LOCK_KEYS = frozenset({
    'nozzle_diameter', 'gcode_flavor', 'use_relative_e_distances',
    'before_layer_change_gcode', 'layer_change_gcode',
    'machine_start_gcode', 'machine_end_gcode', 'change_filament_gcode',
})


def project_config(path: Path) -> dict:
    with zipfile.ZipFile(path) as archive:
        info = archive.getinfo(CONFIG)
        if info.file_size > _MAX_CONFIG:
            raise ValueError('Project settings too large')
        data = json.loads(archive.read(info))
        if not isinstance(data, dict):
            raise ValueError('Invalid project settings')
        return data


def validate_offline_config(config: dict) -> None:
    """Never pass arbitrary external post-processing commands to the engine."""
    if not isinstance(config,dict):raise ValueError('Invalid project/profile settings')
    value=config.get('post_process')
    if value is None:return
    if isinstance(value,str) and not value.strip():return
    if isinstance(value,list) and all(isinstance(v,str) and not v.strip() for v in value):return
    raise ValueError('External post-processing scripts are not permitted in offline slicing')


def normalized_config(config: dict) -> tuple[dict, bool]:
    """Lock SlicerX-protected keys per preset group, and normalize a relative Marlin reset.

    Orca splits the group lists into printer, process and filament configurations.
    Only SlicerX-protected keys (per process/filament/machine group) plus any
    pre-existing `different_settings_to_system` entries are retained, avoiding
    promotion of unrelated slicer sentinel defaults.
    An extrusion-mode change, temperature change or replacement of custom code
    is never performed. The added reset requires a fresh native slice.
    """
    validate_offline_config(config)
    result = dict(config)
    relative = config.get('use_relative_e_distances') in ('1', 1, True)
    marlin = config.get('gcode_flavor') in ('marlin', 'marlin2')
    reset_added = False
    if relative and marlin:
        before = config.get('before_layer_change_gcode', '')
        after = config.get('layer_change_gcode', '')
        if not isinstance(before, str) or not isinstance(after, str):
            raise ValueError('Invalid layer-change scripts')
        # Do not silently normalize malformed custom commands or add a second reset.
        for script in (before, after):
            script = script.replace('\r\n', '\n')
            if _RESET.search(script.upper()) and not _RESET.search(script):
                raise ValueError('Existing G92 E0 uses non-uppercase commands; review printer profile')
        if not any(_RESET.search(s.replace('\r\n', '\n')) for s in (before, after)):
            result['before_layer_change_gcode'] = before + ('\n' if before else '') + 'G92 E0'
            reset_added = True
    colors = config.get('filament_colour')
    if isinstance(colors, list) and 1 <= len(colors) <= 64:
        present = {
            k for k, v in result.items()
            if v is not None and re.fullmatch(r'[A-Za-z0-9_]+', k) and k != 'different_settings_to_system'
        }
        old = config.get('different_settings_to_system', [])
        old = old if isinstance(old, list) else []
        groups = [_PROCESS_LOCK_KEYS, *(_FILAMENT_LOCK_KEYS for _ in colors), _MACHINE_LOCK_KEYS]
        result['different_settings_to_system'] = [
            ';'.join(sorted(
                ((set(old[i].split(';')) if i < len(old) and isinstance(old[i], str) else set())
                 | (group_keys & present)) - {''}
            ))
            for i, group_keys in enumerate(groups)
        ]
    return result, reset_added


def write_project(source: Path, destination: Path, config: dict, *, strip_slice: bool) -> None:
    """Write new archive; preserve all mesh/paint data without loading G-code into RAM."""
    with zipfile.ZipFile(source) as archive, zipfile.ZipFile(destination, 'x', compression=zipfile.ZIP_DEFLATED) as out:
        for info in archive.infolist():
            name = info.filename
            if strip_slice and (_CACHE.fullmatch(name) or name == 'Metadata/slice_info.config'):
                continue
            if name == CONFIG:
                out.writestr(info, json.dumps(config, ensure_ascii=False).encode('utf-8'))
            elif info.is_dir():
                out.writestr(info, b'')
            else:
                with archive.open(info) as inp, out.open(info, 'w', force_zip64=True) as dst:
                    shutil.copyfileobj(inp, dst, 1024 * 1024)


def prepare_project(source: Path, destination: Path) -> tuple[dict, bool]:
    cfg, reset = normalized_config(project_config(source))
    write_project(source, destination, cfg, strip_slice=True)
    return cfg, reset


from .geometry import split_project_plates  # noqa: E402,F401
