"""Streaming first-layer G-code physics parser and adhesion risk classifier."""
from __future__ import annotations

import json
import math
import re
import zipfile
from pathlib import Path

_GCODE_RE = re.compile(r"Metadata/plate_([0-9]+)\.gcode")
_NUM_RE = re.compile(r"([XYZEIJ])([-+]?(?:\d+\.?\d*|\.\d+))")
_TWO_PI = 2.0 * math.pi
_CARDINAL_ANGLES = (0.0, 0.5 * math.pi, math.pi, 1.5 * math.pi)
_CATEGORIES = ("model", "brim", "skirt", "support", "tower", "other")
_RISK_ORDER = {"low": 0, "medium": 1, "high": 2}

SUPPORT_CRADLED_MIN_AREA_MM2 = 250.0
SUPPORT_CRADLED_MIN_RATIO = 3.0
SUPPORT_CRADLED_MIN_SPAN_MM = 18.0
SUPPORT_CRADLED_MAX_TIPPING = 4.5
SUPPORT_CRADLED_BRIM_SKIP_MODEL_AREA_MM2 = 15.0


def _compute_support_cradled(
    model_area: float,
    support_area: float,
    combined_min_span: float,
    combined_tipping: float | None,
) -> bool:
    """Return True when the part rests primarily on a wide, stable first-layer support bed."""
    return (
        support_area >= SUPPORT_CRADLED_MIN_AREA_MM2
        and support_area >= SUPPORT_CRADLED_MIN_RATIO * model_area
        and combined_min_span >= SUPPORT_CRADLED_MIN_SPAN_MM
        and (combined_tipping is None or combined_tipping <= SUPPORT_CRADLED_MAX_TIPPING)
    )


def _parse_positive_float(text: str) -> float | None:
    try:
        val = float(text)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val <= 0.0:
        return None
    return val


def _parse_first_float(value) -> float | None:
    if isinstance(value, list):
        if not value:
            return None
        value = value[0]
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip().split(",", 1)[0].strip()
    if text.endswith("%"):
        return None
    if text.lower().endswith("mm"):
        text = text[:-2].strip()
    return _parse_positive_float(text)


def _classify_feature(name: str) -> str:
    low = name.strip().lower()
    if "brim" in low:
        return "brim"
    if "skirt" in low:
        return "skirt"
    if "support" in low:
        return "support"
    if "tower" in low:
        return "tower"
    if low in ("custom", "wipe", "prime line", "unknown", ""):
        return "other"
    return "model"


def _arc_length_and_bounds(
    cmd: str,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    i_off: float,
    j_off: float,
) -> tuple[float, float, float, float, float]:
    """Return (arc_length, min_x, max_x, min_y, max_y) for a G2/G3 arc move."""
    cx = x0 + i_off
    cy = y0 + j_off
    r = math.hypot(i_off, j_off)
    if r <= 1e-9:
        return (math.hypot(x1 - x0, y1 - y0), min(x0, x1), max(x0, x1), min(y0, y1), max(y0, y1))

    a0 = math.atan2(y0 - cy, x0 - cx)
    a1 = math.atan2(y1 - cy, x1 - cx)
    if cmd == "G2":
        da = (a0 - a1) % _TWO_PI
    else:
        da = (a1 - a0) % _TWO_PI
    if da < 1e-9 and math.hypot(x1 - x0, y1 - y0) < 1e-6:
        da = _TWO_PI

    min_x = min(x0, x1)
    max_x = max(x0, x1)
    min_y = min(y0, y1)
    max_y = max(y0, y1)

    for angle in _CARDINAL_ANGLES:
        if cmd == "G2":
            step = (a0 - angle) % _TWO_PI
        else:
            step = (angle - a0) % _TWO_PI
        if 0.0 < step < da:
            px = cx + r * math.cos(angle)
            py = cy + r * math.sin(angle)
            if px < min_x:
                min_x = px
            if px > max_x:
                max_x = px
            if py < min_y:
                min_y = py
            if py > max_y:
                max_y = py

    return (r * da, min_x, max_x, min_y, max_y)


def _inspect_gcode_entry(
    z: zipfile.ZipFile,
    gcode_info: zipfile.ZipInfo,
    defaults: tuple[float, float | None, float, bool],
    z_height_mm: float | None = None,
    *,
    prefer_header_z: bool = False,
) -> dict | None:
    """Parse layer 1 of a single Metadata/plate_<k>.gcode entry."""
    if gcode_info.file_size <= 0:
        return None
    diam, cfg_first_layer_h, default_width, relative_e = defaults
    fil_area = math.pi * (diam / 2.0) ** 2
    in_layer1 = False
    saw_layer_marker = False
    saw_any_extrusion = False
    first_layer_z: float | None = None
    first_layer_h: float | None = None
    max_z_header: float | None = None
    cur_width = default_width
    cur_type = "other"
    cur_x = 0.0
    cur_y = 0.0
    cur_e = 0.0
    has_xy = False

    areas = {k: 0.0 for k in _CATEGORIES}
    lengths = {k: 0.0 for k in _CATEGORIES}

    model_min_x = model_min_y = float("inf")
    model_max_x = model_max_y = -float("inf")
    brim_min_x = brim_min_y = float("inf")
    brim_max_x = brim_max_y = -float("inf")
    support_min_x = support_min_y = float("inf")
    support_max_x = support_max_y = -float("inf")
    has_model_bounds = False
    has_brim_bounds = False
    has_support_bounds = False

    with z.open(gcode_info) as handle:
        for raw_bytes in handle:
            line = raw_bytes.decode("utf-8", "replace").strip()
            if not line:
                continue
            if line.startswith(";"):
                if line.startswith("; filament_diameter:") or line.startswith("; filament_diameter ="):
                    sep = ":" if ":" in line else "="
                    parsed = _parse_first_float(line.split(sep, 1)[1])
                    if parsed is not None:
                        diam = parsed
                        fil_area = math.pi * (diam / 2.0) ** 2
                elif line.startswith("; max_z_height:"):
                    parsed = _parse_first_float(line.split(":", 1)[1])
                    if parsed is not None:
                        max_z_header = parsed
                elif line.startswith("; initial_layer_print_height ="):
                    parsed = _parse_first_float(line.split("=", 1)[1])
                    if parsed is not None:
                        cfg_first_layer_h = parsed
                elif line.startswith("; initial_layer_line_width =") or line.startswith(
                    "; first layer extrusion width ="
                ):
                    parsed = _parse_first_float(line.split("=", 1)[1])
                    if parsed is not None:
                        default_width = parsed
                        cur_width = parsed
                elif line in ("; CHANGE_LAYER", ";LAYER_CHANGE"):
                    if not in_layer1:
                        in_layer1 = True
                        saw_layer_marker = True
                    else:
                        break
                elif line.startswith("; Z_HEIGHT:") or line.startswith(";Z:"):
                    parsed_z = _parse_first_float(line.split(":", 1)[1])
                    if parsed_z is None:
                        continue
                    if not in_layer1:
                        in_layer1 = True
                        saw_layer_marker = True
                        first_layer_z = parsed_z
                    elif first_layer_z is None:
                        first_layer_z = parsed_z
                    elif parsed_z > first_layer_z + 1e-4:
                        break
                elif line.startswith("; LAYER_HEIGHT:") or line.startswith(";HEIGHT:"):
                    if in_layer1 and first_layer_h is None:
                        parsed_h = _parse_first_float(line.split(":", 1)[1])
                        if parsed_h is not None:
                            first_layer_h = parsed_h
                elif line.startswith("; FEATURE:") or line.startswith(";TYPE:"):
                    cur_type = _classify_feature(line.split(":", 1)[1])
                    if not in_layer1 and cur_type != "other":
                        in_layer1 = True
                elif line.startswith("; LINE_WIDTH:") or line.startswith(";WIDTH:"):
                    parsed_w = _parse_first_float(line.split(":", 1)[1])
                    if parsed_w is not None:
                        cur_width = parsed_w
                continue

            code = line.split(";", 1)[0].strip()
            if not code:
                continue
            parts = code.split(None, 1)
            cmd = parts[0].upper()
            rest = parts[1] if len(parts) > 1 else ""

            if cmd == "M83":
                relative_e = True
                continue
            if cmd == "M82":
                relative_e = False
                continue
            if cmd == "G92":
                for axis, val_s in _NUM_RE.findall(rest):
                    try:
                        val = float(val_s)
                    except ValueError:
                        continue
                    if axis == "E":
                        cur_e = val
                    elif axis == "X":
                        cur_x = val
                        has_xy = True
                    elif axis == "Y":
                        cur_y = val
                        has_xy = True
                continue

            if cmd not in ("G0", "G1", "G2", "G3"):
                continue

            vals: dict[str, float] = {}
            for axis, val_s in _NUM_RE.findall(rest):
                try:
                    vals[axis] = float(val_s)
                except ValueError:
                    continue

            nx = vals.get("X", cur_x)
            ny = vals.get("Y", cur_y)
            de = 0.0
            if "E" in vals:
                e_val = vals["E"]
                if relative_e:
                    de = e_val
                else:
                    de = e_val - cur_e
                    cur_e = e_val

            if in_layer1 and de > 1e-9 and has_xy:
                if cmd in ("G2", "G3") and ("I" in vals or "J" in vals):
                    seg_len, sx0, sx1, sy0, sy1 = _arc_length_and_bounds(
                        cmd, cur_x, cur_y, nx, ny, vals.get("I", 0.0), vals.get("J", 0.0)
                    )
                else:
                    seg_len = math.hypot(nx - cur_x, ny - cur_y)
                    sx0, sx1 = min(cur_x, nx), max(cur_x, nx)
                    sy0, sy1 = min(cur_y, ny), max(cur_y, ny)

                if seg_len > 1e-9:
                    lh = first_layer_h or first_layer_z or cfg_first_layer_h or 0.2
                    area = (de * fil_area) / lh if (fil_area > 0.0 and lh > 0.0) else seg_len * cur_width
                    areas[cur_type] += area
                    lengths[cur_type] += seg_len
                    saw_any_extrusion = True
                    if cur_type == "model":
                        if sx0 < model_min_x:
                            model_min_x = sx0
                        if sx1 > model_max_x:
                            model_max_x = sx1
                        if sy0 < model_min_y:
                            model_min_y = sy0
                        if sy1 > model_max_y:
                            model_max_y = sy1
                        has_model_bounds = True
                    elif cur_type == "brim":
                        if sx0 < brim_min_x:
                            brim_min_x = sx0
                        if sx1 > brim_max_x:
                            brim_max_x = sx1
                        if sy0 < brim_min_y:
                            brim_min_y = sy0
                        if sy1 > brim_max_y:
                            brim_max_y = sy1
                        has_brim_bounds = True
                    elif cur_type == "support":
                        if sx0 < support_min_x:
                            support_min_x = sx0
                        if sx1 > support_max_x:
                            support_max_x = sx1
                        if sy0 < support_min_y:
                            support_min_y = sy0
                        if sy1 > support_max_y:
                            support_max_y = sy1
                        has_support_bounds = True

            cur_x = nx
            cur_y = ny
            if "X" in vals or "Y" in vals:
                has_xy = True

    if not saw_layer_marker and not saw_any_extrusion:
        return None

    lh_final = first_layer_h or first_layer_z or cfg_first_layer_h or 0.2
    base_span_x = (model_max_x - model_min_x) if has_model_bounds else 0.0
    base_span_y = (model_max_y - model_min_y) if has_model_bounds else 0.0
    base_min_span = min(base_span_x, base_span_y) if has_model_bounds else 0.0

    support_span_x = (support_max_x - support_min_x) if has_support_bounds else 0.0
    support_span_y = (support_max_y - support_min_y) if has_support_bounds else 0.0
    support_min_span = min(support_span_x, support_span_y) if has_support_bounds else 0.0

    has_brim = areas["brim"] > 0.0
    if has_model_bounds and has_brim and has_brim_bounds:
        eff_span_x = max(model_max_x, brim_max_x) - min(model_min_x, brim_min_x)
        eff_span_y = max(model_max_y, brim_max_y) - min(model_min_y, brim_min_y)
        effective_min_span = min(eff_span_x, eff_span_y)
    elif has_model_bounds:
        effective_min_span = base_min_span
    elif has_brim and has_brim_bounds:
        effective_min_span = min(brim_max_x - brim_min_x, brim_max_y - brim_min_y)
    else:
        effective_min_span = 0.0

    comb_min_x = comb_min_y = float("inf")
    comb_max_x = comb_max_y = -float("inf")
    has_comb_bounds = False
    for present, bx0, bx1, by0, by1 in (
        (has_model_bounds, model_min_x, model_max_x, model_min_y, model_max_y),
        (has_brim and has_brim_bounds, brim_min_x, brim_max_x, brim_min_y, brim_max_y),
        (has_support_bounds, support_min_x, support_max_x, support_min_y, support_max_y),
    ):
        if present:
            if bx0 < comb_min_x: comb_min_x = bx0
            if bx1 > comb_max_x: comb_max_x = bx1
            if by0 < comb_min_y: comb_min_y = by0
            if by1 > comb_max_y: comb_max_y = by1
            has_comb_bounds = True
    combined_min_span = min(comb_max_x - comb_min_x, comb_max_y - comb_min_y) if has_comb_bounds else 0.0

    if prefer_header_z and max_z_header is not None and max_z_header > 0.0:
        z_eff = max_z_header
    else:
        z_eff = z_height_mm if (z_height_mm is not None and math.isfinite(z_height_mm) and z_height_mm > 0.0) else max_z_header
    tipping_ratio = round(z_eff / effective_min_span, 2) if (z_eff is not None and z_eff > 0.0 and effective_min_span > 0.0) else None
    combined_tipping_ratio = (
        round(z_eff / combined_min_span, 2) if (z_eff is not None and z_eff > 0.0 and combined_min_span > 0.0) else None
    )
    support_cradled = _compute_support_cradled(
        areas["model"], areas["support"], combined_min_span, combined_tipping_ratio
    )

    return {
        "first_layer_height_mm": round(lh_final, 3),
        "model_contact_area_mm2": round(areas["model"], 2),
        "model_extrusion_length_mm": round(lengths["model"], 2),
        "brim_area_mm2": round(areas["brim"], 2),
        "has_brim": has_brim,
        "skirt_area_mm2": round(areas["skirt"], 2),
        "support_contact_area_mm2": round(areas["support"], 2),
        "tower_area_mm2": round(areas["tower"], 2),
        "base_span_x_mm": round(base_span_x, 2),
        "base_span_y_mm": round(base_span_y, 2),
        "base_min_span_mm": round(base_min_span, 2),
        "effective_min_span_mm": round(effective_min_span, 2),
        "support_span_x_mm": round(support_span_x, 2),
        "support_span_y_mm": round(support_span_y, 2),
        "support_min_span_mm": round(support_min_span, 2),
        "combined_min_span_mm": round(combined_min_span, 2),
        "z_height_mm": round(z_eff, 2) if z_eff is not None else None,
        "tipping_ratio": tipping_ratio,
        "combined_tipping_ratio": combined_tipping_ratio,
        "support_cradled": support_cradled,
    }


def _read_gcode_defaults(z: zipfile.ZipFile) -> tuple[float, float | None, float, bool]:
    diam = 1.75
    cfg_first_layer_h: float | None = None
    default_width = 0.5
    relative_e = True
    if "Metadata/project_settings.config" in z.namelist():
        try:
            cfg_info = z.getinfo("Metadata/project_settings.config")
            if cfg_info.file_size <= 24 * 1024 * 1024:
                cfg = json.loads(z.read(cfg_info))
                if isinstance(cfg, dict):
                    d_cfg = _parse_first_float(cfg.get("filament_diameter"))
                    if d_cfg is not None:
                        diam = d_cfg
                    h_cfg = _parse_first_float(cfg.get("initial_layer_print_height")) or _parse_first_float(
                        cfg.get("layer_height")
                    )
                    if h_cfg is not None:
                        cfg_first_layer_h = h_cfg
                    w_cfg = _parse_first_float(cfg.get("initial_layer_line_width")) or _parse_first_float(
                        cfg.get("line_width")
                    )
                    if w_cfg is not None:
                        default_width = w_cfg
                    rel_cfg = cfg.get("use_relative_e_distances")
                    if rel_cfg in ("1", 1, True):
                        relative_e = True
                    elif rel_cfg in ("0", 0, False):
                        relative_e = False
        except (OSError, ValueError, TypeError, KeyError):
            pass
    return diam, cfg_first_layer_h, default_width, relative_e


def inspect_first_layer(
    sliced_3mf: Path,
    z_height_mm: float | None = None,
    *,
    plate_z_heights: dict[int, float] | None = None,
) -> dict | None:
    """Stream layer 1 of each Metadata/plate_<k>.gcode inside a sliced 3MF archive.

    Stops immediately at the start of layer 2 so multi-tens-of-MB G-code files
    parse in tens of milliseconds. For multi-plate archives, aggregates totals
    and tracks per-plate first-layer risk so the worst plate governs overall risk.
    """
    path = Path(sliced_3mf)
    try:
        with zipfile.ZipFile(path) as z:
            matched: list[tuple[int, str]] = []
            for n in z.namelist():
                m = _GCODE_RE.fullmatch(n)
                if m:
                    matched.append((int(m.group(1)), n))
            if not matched:
                return None
            matched.sort(key=lambda item: item[0])
            defaults = _read_gcode_defaults(z)

            if len(matched) == 1:
                plate_id, name = matched[0]
                p_z = plate_z_heights.get(plate_id, z_height_mm) if isinstance(plate_z_heights, dict) else z_height_mm
                return _inspect_gcode_entry(z, z.getinfo(name), defaults, z_height_mm=p_z)

            plate_entries: list[dict] = []
            for plate_id, name in matched:
                explicit_z = plate_z_heights.get(plate_id) if isinstance(plate_z_heights, dict) else None
                fl = _inspect_gcode_entry(
                    z,
                    z.getinfo(name),
                    defaults,
                    z_height_mm=explicit_z if explicit_z is not None else z_height_mm,
                    prefer_header_z=(explicit_z is None),
                )
                if fl is None:
                    continue
                p_assess = assess_adhesion_risk(fl, None)
                plate_entries.append({
                    "plate_id": plate_id,
                    **fl,
                    "adhesion_risk": p_assess["adhesion_risk"],
                    "adhesion_reasons": p_assess["adhesion_reasons"],
                })
    except (OSError, ValueError, KeyError, zipfile.BadZipFile):
        return None

    if not plate_entries:
        return None

    worst = max(
        plate_entries,
        key=lambda e: (
            _RISK_ORDER.get(e.get("adhesion_risk", "low"), 0),
            -(float(e.get("model_contact_area_mm2") or 0.0)),
            float(e.get("tipping_ratio") or 0.0),
            -int(e["plate_id"]),
        ),
    )

    return {
        "first_layer_height_mm": worst["first_layer_height_mm"],
        "model_contact_area_mm2": round(sum(float(e["model_contact_area_mm2"]) for e in plate_entries), 2),
        "model_extrusion_length_mm": round(sum(float(e["model_extrusion_length_mm"]) for e in plate_entries), 2),
        "brim_area_mm2": round(sum(float(e["brim_area_mm2"]) for e in plate_entries), 2),
        "has_brim": all(bool(e["has_brim"]) for e in plate_entries),
        "skirt_area_mm2": round(sum(float(e["skirt_area_mm2"]) for e in plate_entries), 2),
        "support_contact_area_mm2": round(sum(float(e["support_contact_area_mm2"]) for e in plate_entries), 2),
        "tower_area_mm2": round(sum(float(e["tower_area_mm2"]) for e in plate_entries), 2),
        "base_span_x_mm": worst["base_span_x_mm"],
        "base_span_y_mm": worst["base_span_y_mm"],
        "base_min_span_mm": worst["base_min_span_mm"],
        "effective_min_span_mm": worst["effective_min_span_mm"],
        "support_span_x_mm": worst["support_span_x_mm"],
        "support_span_y_mm": worst["support_span_y_mm"],
        "support_min_span_mm": worst["support_min_span_mm"],
        "combined_min_span_mm": worst["combined_min_span_mm"],
        "z_height_mm": worst["z_height_mm"],
        "tipping_ratio": worst["tipping_ratio"],
        "combined_tipping_ratio": worst["combined_tipping_ratio"],
        "support_cradled": bool(worst.get("support_cradled", False)),
        "plate_count": len(matched),
        "worst_plate_id": worst["plate_id"],
        "plates": plate_entries,
    }


def _is_support_cradled(fl: dict) -> bool:
    model_area = float(fl.get("model_contact_area_mm2") or 0.0)
    support_area = float(fl.get("support_contact_area_mm2") or 0.0)
    if "combined_min_span_mm" in fl or support_area > 0.0:
        comb_span = float(fl.get("combined_min_span_mm") or 0.0)
        comb_tip = fl.get("combined_tipping_ratio")
        if comb_tip is None:
            z_h = fl.get("z_height_mm")
            if z_h is not None and comb_span > 0.0:
                comb_tip = float(z_h) / comb_span
        return _compute_support_cradled(model_area, support_area, comb_span, comb_tip)
    return bool(fl.get("support_cradled", False))


def assess_adhesion_risk(
    candidate_first_layer: dict | None,
    baseline_first_layer: dict | None = None,
) -> dict:
    """Classify geometric bed-adhesion / tipping risk from parsed first-layer metrics."""
    if not isinstance(candidate_first_layer, dict):
        return {
            "adhesion_risk": "low",
            "adhesion_reasons": [],
            "contact_ratio_vs_baseline": None,
            "support_cradled": False,
        }

    plate_list = candidate_first_layer.get("plates")
    if isinstance(plate_list, list) and len(plate_list) >= 2:
        total_area = float(candidate_first_layer.get("model_contact_area_mm2") or 0.0)
        total_brim = float(candidate_first_layer.get("brim_area_mm2") or 0.0)
        has_brim_all = bool(candidate_first_layer.get("has_brim", False))
        brim_mitigated = has_brim_all and total_brim >= 25.0 and (total_area + total_brim) >= 40.0
        contact_ratio: float | None = None
        if isinstance(baseline_first_layer, dict):
            base_area = float(baseline_first_layer.get("model_contact_area_mm2") or 0.0)
            if base_area > 1e-6:
                contact_ratio = round(total_area / base_area, 4)

        worst_risk = "low"
        all_reasons: list[str] = []
        any_support_cradled = False
        for entry in plate_list:
            if not isinstance(entry, dict):
                continue
            pid = entry.get("plate_id", "?")
            p_res = assess_adhesion_risk(entry, None)
            p_risk = p_res["adhesion_risk"]
            if _RISK_ORDER.get(p_risk, 0) > _RISK_ORDER.get(worst_risk, 0):
                worst_risk = p_risk
            if p_res.get("support_cradled"):
                any_support_cradled = True
            for r in p_res.get("adhesion_reasons") or ():
                all_reasons.append(f"plate_{pid}: {r}")

        if contact_ratio is not None and not brim_mitigated:
            if contact_ratio < 0.25 and total_area < 150.0:
                if _RISK_ORDER["high"] > _RISK_ORDER.get(worst_risk, 0):
                    worst_risk = "high"
                all_reasons.append(
                    f"severe_contact_drop: contact_ratio={contact_ratio:.2f} < 0.25 (area={total_area:.1f}mm²)"
                )
            elif contact_ratio < 0.50 and total_area < 300.0:
                if _RISK_ORDER["medium"] > _RISK_ORDER.get(worst_risk, 0):
                    worst_risk = "medium"
                all_reasons.append(
                    f"reduced_contact_area: contact_ratio={contact_ratio:.2f} < 0.50 (area={total_area:.1f}mm²)"
                )

        return {
            "adhesion_risk": worst_risk,
            "adhesion_reasons": all_reasons,
            "contact_ratio_vs_baseline": contact_ratio,
            "support_cradled": any_support_cradled,
        }

    model_area = float(candidate_first_layer.get("model_contact_area_mm2") or 0.0)
    brim_area = float(candidate_first_layer.get("brim_area_mm2") or 0.0)
    has_brim = bool(candidate_first_layer.get("has_brim", brim_area > 0.0))
    effective_area = model_area + brim_area
    eff_span = float(candidate_first_layer.get("effective_min_span_mm") or 0.0)
    z_height = candidate_first_layer.get("z_height_mm")
    tipping = candidate_first_layer.get("tipping_ratio")

    contact_ratio: float | None = None
    if isinstance(baseline_first_layer, dict):
        base_area = float(baseline_first_layer.get("model_contact_area_mm2") or 0.0)
        if base_area > 1e-6:
            contact_ratio = round(model_area / base_area, 4)

    if _is_support_cradled(candidate_first_layer):
        support_area = float(candidate_first_layer.get("support_contact_area_mm2") or 0.0)
        comb_span = float(candidate_first_layer.get("combined_min_span_mm") or 0.0)
        comb_tip = candidate_first_layer.get("combined_tipping_ratio")
        if comb_tip is None and z_height is not None and comb_span > 0.0:
            comb_tip = round(float(z_height) / comb_span, 2)
        tip_detail = f", combined_tipping={comb_tip:.2f}" if comb_tip is not None else ""
        return {
            "adhesion_risk": "medium",
            "adhesion_reasons": [
                f"support_cradled: model rests primarily on first-layer supports "
                f"(support_contact={support_area:.1f}mm², combined_span={comb_span:.1f}mm{tip_detail})"
            ],
            "contact_ratio_vs_baseline": contact_ratio,
            "support_cradled": True,
        }

    brim_mitigated = has_brim and brim_area >= 25.0 and effective_area >= 40.0

    high_reasons: list[str] = []
    medium_reasons: list[str] = []

    if model_area < 20.0 and (z_height is None or z_height > 0.0) and not brim_mitigated:
        high_reasons.append(f"tiny_contact_area: model_contact_area={model_area:.1f}mm² < 20mm²")
    if tipping is not None and tipping > 8.0 and eff_span < 15.0 and not brim_mitigated:
        high_reasons.append(f"high_tipping_ratio: tipping_ratio={tipping:.2f} > 8.0 (span={eff_span:.1f}mm)")
    if contact_ratio is not None and contact_ratio < 0.25 and model_area < 150.0 and not brim_mitigated:
        high_reasons.append(
            f"severe_contact_drop: contact_ratio={contact_ratio:.2f} < 0.25 (area={model_area:.1f}mm²)"
        )

    if contact_ratio is not None and contact_ratio < 0.50 and model_area < 300.0 and not brim_mitigated:
        medium_reasons.append(
            f"reduced_contact_area: contact_ratio={contact_ratio:.2f} < 0.50 (area={model_area:.1f}mm²)"
        )
    if tipping is not None and tipping > 5.0 and not brim_mitigated:
        medium_reasons.append(f"elevated_tipping_ratio: tipping_ratio={tipping:.2f} > 5.0 (span={eff_span:.1f}mm)")
    if brim_mitigated and tipping is not None and tipping > 8.0 and eff_span < 15.0:
        medium_reasons.append(f"elevated_tipping_with_brim: tipping_ratio={tipping:.2f} > 8.0 (span={eff_span:.1f}mm)")

    if high_reasons:
        return {
            "adhesion_risk": "high",
            "adhesion_reasons": high_reasons + medium_reasons,
            "contact_ratio_vs_baseline": contact_ratio,
            "support_cradled": False,
        }
    if medium_reasons:
        return {
            "adhesion_risk": "medium",
            "adhesion_reasons": medium_reasons,
            "contact_ratio_vs_baseline": contact_ratio,
            "support_cradled": False,
        }
    return {
        "adhesion_risk": "low",
        "adhesion_reasons": [],
        "contact_ratio_vs_baseline": contact_ratio,
        "support_cradled": False,
    }


def needs_adhesion_brim(
    candidate_first_layer: dict | None,
    baseline_first_layer: dict | None = None,
) -> bool:
    """Return True if an automatic outer brim rescue variant is worth spending a Stage 2 slot on."""
    if not isinstance(candidate_first_layer, dict) or candidate_first_layer.get("has_brim"):
        return False
    assess = assess_adhesion_risk(candidate_first_layer, baseline_first_layer)
    risk = assess["adhesion_risk"]
    if risk not in ("high", "medium"):
        return False
    reasons = assess.get("adhesion_reasons") or []
    model_area = float(candidate_first_layer.get("model_contact_area_mm2") or 0.0)
    if (
        risk == "medium"
        and reasons
        and all(r.startswith("support_cradled") for r in reasons)
        and model_area < SUPPORT_CRADLED_BRIM_SKIP_MODEL_AREA_MM2
    ):
        return False
    return True


def evaluate_adhesion_block(
    orientation: str,
    candidate_first_layer: dict | None,
    baseline_first_layer: dict | None,
    *,
    allow_adhesion_risk: bool = False,
    allow_tradeoffs: bool = False,
) -> tuple[bool, dict]:
    """Return (adhesion_blocked, assessment) applying the no-new adhesion safety rule."""
    cand_assess = assess_adhesion_risk(
        candidate_first_layer,
        baseline_first_layer if orientation != "original" else None,
    )
    if orientation == "original" or cand_assess["adhesion_risk"] != "high":
        return False, cand_assess

    base_assess = assess_adhesion_risk(baseline_first_layer, None) if baseline_first_layer is not None else None
    if base_assess is None or base_assess["adhesion_risk"] != "high":
        is_new_high = True
    else:
        cand_model = float(candidate_first_layer.get("model_contact_area_mm2") or 0.0) if candidate_first_layer else 0.0
        base_model = float(baseline_first_layer.get("model_contact_area_mm2") or 0.0)
        cand_brim = float(candidate_first_layer.get("brim_area_mm2") or 0.0) if candidate_first_layer else 0.0
        base_brim = float(baseline_first_layer.get("brim_area_mm2") or 0.0)
        is_new_high = (cand_model < base_model - 1e-6) or ((cand_model + cand_brim) < (base_model + base_brim) - 1e-6)

    blocked = (not allow_adhesion_risk) and (not allow_tradeoffs) and is_new_high
    return blocked, cand_assess
