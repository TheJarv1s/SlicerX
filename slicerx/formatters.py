"""Compact summaries and TOON/JSON output formatters for SlicerX adapters."""
from __future__ import annotations

import json
import re

_SCALAR_METRIC_KEYS = (
    "seconds",
    "grams",
    "model_grams",
    "support_grams",
    "tower_grams",
    "flush_grams",
    "waste_grams",
    "changes",
    "generator",
    "object_count",
)
_CANDIDATE_METRIC_KEYS = (
    "seconds",
    "grams",
    "model_grams",
    "support_grams",
    "tower_grams",
    "flush_grams",
    "waste_grams",
    "changes",
)
_JOB_META_KEYS = (
    "job_id",
    "status",
    "request_id",
    "created_at",
    "updated_at",
    "error",
    "replayed",
    "output_dir",
)
_UNSAFE_CELL_RE = re.compile(r'[\r\n,"\\:]')


def compact_metrics(metrics: dict) -> dict:
    """Return a compact inspection summary without full profiles or mesh hashes."""
    if "mode" in metrics:
        out = {
            k: v for k, v in metrics.items()
            if k not in ("profile", "mesh_signatures")
        }
        if metrics.get("mode") == "sliced" and isinstance(metrics.get("metrics"), dict):
            out["metrics"] = compact_metrics(metrics["metrics"])
        if "error" in metrics and metrics["error"] is not None:
            out["error"] = metrics["error"]
        return out

    out: dict = {}
    for key in _SCALAR_METRIC_KEYS:
        if key in metrics:
            out[key] = metrics[key]
    if "waste_grams" not in out and ("tower_grams" in metrics or "flush_grams" in metrics):
        out["waste_grams"] = float(metrics.get("tower_grams", 0.0)) + float(metrics.get("flush_grams", 0.0))
    if "warnings" in metrics:
        out["warnings"] = list(metrics["warnings"] or [])
    if "filament_ids" in metrics:
        out["filament_ids"] = list(metrics["filament_ids"] or [])
    geometry = metrics.get("geometry")
    if isinstance(geometry, dict) and isinstance(geometry.get("objects"), list):
        total = 0
        has_int = False
        for obj in geometry["objects"]:
            if isinstance(obj, dict) and isinstance(obj.get("triangles"), int):
                total += obj["triangles"]
                has_int = True
        if has_int:
            out["triangles"] = total
    if isinstance(metrics.get("first_layer"), dict):
        out["first_layer"] = metrics["first_layer"]
    if metrics.get("plate_count", 1) > 1:
        out["plate_count"] = metrics["plate_count"]
        if metrics.get("plates"):
            out["plates"] = list(metrics["plates"])
    if "error" in metrics and metrics["error"] is not None:
        out["error"] = metrics["error"]
    return out


def _compact_candidate(candidate: dict) -> dict:
    raw_metrics = candidate.get("metrics")
    if isinstance(raw_metrics, dict):
        m = raw_metrics
    elif "seconds" in candidate:
        m = candidate
    else:
        m = None

    entry: dict = {
        "name": candidate.get("name") or candidate.get("orientation"),
        "group": candidate.get("group", "orientation"),
    }
    if m is not None and "seconds" in m:
        for key in _CANDIDATE_METRIC_KEYS:
            if key in m:
                entry[key] = m[key]
        if "waste_grams" not in entry and ("tower_grams" in m or "flush_grams" in m):
            entry["waste_grams"] = float(m.get("tower_grams", 0.0)) + float(m.get("flush_grams", 0.0))

    entry["profile_diff"] = dict(candidate.get("profile_diff") or {})
    entry["review_required"] = bool(candidate.get("review_required", False))
    entry["error"] = candidate.get("error")
    if isinstance(m, dict) and "warnings" in m:
        entry["warnings"] = list(m["warnings"] or [])
    else:
        entry["warnings"] = list(candidate.get("warnings") or [])
    entry["inherited_warnings"] = list(candidate.get("inherited_warnings") or [])
    entry["warnings_added"] = list(candidate.get("warnings_added") or [])
    entry["constraint_violations"] = list(candidate.get("constraint_violations") or [])
    fl = candidate.get("first_layer")
    if fl is None and isinstance(m, dict):
        fl = m.get("first_layer")
    if isinstance(fl, dict):
        entry["first_layer"] = fl
    if "adhesion_risk" in candidate and candidate["adhesion_risk"] is not None:
        entry["adhesion_risk"] = candidate["adhesion_risk"]
    if candidate.get("adhesion_reasons"):
        entry["adhesion_reasons"] = list(candidate["adhesion_reasons"])
    if candidate.get("adhesion_blocked"):
        entry["adhesion_blocked"] = True
    if candidate.get("combo_sources"):
        entry["combo_sources"] = list(candidate["combo_sources"])
    pc = candidate.get("plate_count")
    if pc is None and isinstance(m, dict):
        pc = m.get("plate_count")
    if isinstance(pc, int) and pc > 1:
        entry["plate_count"] = pc
        pls = candidate.get("plates")
        if pls is None and isinstance(m, dict):
            pls = m.get("plates")
        if pls:
            entry["plates"] = list(pls)
    return entry


def compact_report(report: dict) -> dict:
    """Return a compact optimization report without full profiles or mesh hashes."""
    status = report.get("status")
    if not status:
        if report.get("error"):
            status = "failed"
        elif report.get("winner"):
            status = "complete"
        else:
            status = "no_winner"

    if "saved" in report:
        saved = report["saved"]
    else:
        saved = {
            k: v for k, v in (
                ("time_percent", report.get("time_saved_percent")),
                ("material_percent", report.get("material_saved_percent")),
            )
            if v is not None
        }

    if "artifacts" in report:
        artifacts = report["artifacts"]
    else:
        artifacts = {
            "best_3mf": report.get("best_3mf"),
            "best_project_3mf": report.get("best_project_3mf"),
        }

    out: dict = {
        "status": status,
        "winner": report.get("winner"),
        "saved": saved,
        "pareto": list(report.get("pareto") or []),
        "artifacts": artifacts,
        "unverified": list(report.get("unverified") or []),
        "candidates": [_compact_candidate(c) for c in (report.get("candidates") or []) if isinstance(c, dict)],
    }
    if isinstance(report.get("review_alternative"), dict):
        alt = report["review_alternative"]
        compact_alt = {
            k: alt[k]
            for k in (
                "name",
                "group",
                "profile_diff",
                "seconds",
                "grams",
                "support_grams",
                "flush_grams",
                "waste_grams",
                "waste_saved_percent",
                "changes",
                "note",
                "combo_sources",
                "plate_count",
                "plates",
                "sliced_3mf",
                "vs_baseline",
                "vs_winner",
                "adhesion_risk",
                "adhesion_reasons",
                "adhesion_blocked",
            )
            if k in alt and alt[k] is not None
        }
        compact_alt["profile_diff"] = dict(alt.get("profile_diff") or {})
        out["review_alternative"] = compact_alt
    if "warning_policy" in report:
        out["warning_policy"] = report["warning_policy"]
    if "objective" in report:
        out["objective"] = report["objective"]
    for c_key in ("lock_z", "no_supports", "max_time", "max_waste", "allow_adhesion_risk", "allow_non_orthogonal", "multi_plate", "printer_profile", "repair"):
        if c_key in report:
            out[c_key] = report[c_key]
    if isinstance(report.get("custom_rotations"), dict) and report["custom_rotations"]:
        out["custom_rotations"] = report["custom_rotations"]
    if isinstance(report.get("printer_remap"), dict):
        out["printer_remap"] = report["printer_remap"]
    if isinstance(report.get("mesh_repair"), dict):
        mr = report["mesh_repair"]
        compact_mr = {
            k: mr[k]
            for k in ("mode", "applied", "rolled_back", "reason", "steps", "aabb_delta_mm")
            if k in mr and mr[k] is not None
        }
        if isinstance(mr.get("before"), dict):
            compact_mr["before"] = {
                k: mr["before"].get(k)
                for k in ("triangles", "open_edges", "non_manifold_edges", "inconsistent_winding_edges", "is_watertight", "skipped_large_mesh")
                if k in mr["before"]
            }
        if isinstance(mr.get("after"), dict):
            compact_mr["after"] = {
                k: mr["after"].get(k)
                for k in ("triangles", "open_edges", "non_manifold_edges", "inconsistent_winding_edges", "is_watertight")
                if k in mr["after"]
            }
        out["mesh_repair"] = compact_mr
    if isinstance(report.get("orientation_ranking"), dict):
        out["orientation_ranking"] = report["orientation_ranking"]
    if "baseline_warnings" in report:
        out["baseline_warnings"] = list(report["baseline_warnings"] or [])
    for meta_key in ("request_id", "replayed"):
        if meta_key in report:
            out[meta_key] = report[meta_key]
    if report.get("error") is not None:
        out["error"] = report["error"]
    return out


def compact_job(job: dict) -> dict:
    """Return a compact job status payload, preserving error text and compacting reports."""
    out = {k: job[k] for k in _JOB_META_KEYS if k in job}
    if isinstance(job.get("report"), dict):
        out["report"] = compact_report(job["report"])
    if "error" in job and job["error"] is not None:
        out["error"] = job["error"]
    return out


def _prepare(data: dict, full: bool) -> dict:
    if full or not isinstance(data, dict):
        return data
    if "report" in data and isinstance(data["report"], dict):
        return compact_job(data)
    if "candidates" in data and isinstance(data["candidates"], list):
        return compact_report(data)
    if "mode" in data and "metrics" in data:
        return compact_metrics(data)
    if "seconds" in data and ("profile" in data or "geometry" in data):
        return compact_metrics(data)
    if "jobs" in data and isinstance(data["jobs"], list):
        return {**data, "jobs": [compact_job(j) if isinstance(j, dict) else j for j in data["jobs"]]}
    return data


def _scalar(value) -> str:
    if value is None:
        return "none"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return f"{value:.3f}".rstrip("0").rstrip(".") if value != int(value) else f"{value:.1f}"
    return str(value)


def _cell(value) -> str:
    text = "-" if value is None else str(value)
    text = text.replace("\r", " ").replace("\n", " ").strip()
    if not text:
        return "-"
    if _UNSAFE_CELL_RE.search(text):
        escaped = text.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return text


def _fmt_num(value, digits: int) -> str:
    if value is None or isinstance(value, bool):
        return "-"
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return "-"


def _render_block(lines: list[str], key: str, value, indent: str = "") -> None:
    if isinstance(value, dict):
        if not value:
            lines.append(f"{indent}{key}: {{}}")
            return
        lines.append(f"{indent}{key}:")
        for sub_k, sub_v in value.items():
            _render_block(lines, sub_k, sub_v, indent + "  ")
    elif isinstance(value, list):
        if not value:
            lines.append(f"{indent}{key}: []")
            return
        if all(not isinstance(item, (dict, list)) for item in value):
            joined = ", ".join(_scalar(item) for item in value)
            lines.append(f"{indent}{key}: {joined}")
        else:
            lines.append(f"{indent}{key}[{len(value)}]:")
            for item in value:
                if isinstance(item, dict):
                    summary = ", ".join(f"{k}={_scalar(v)}" for k, v in item.items() if not isinstance(v, (dict, list)))
                    lines.append(f"{indent}  - {summary}" if summary else f"{indent}  - {{}}")
                    for k, v in item.items():
                        if isinstance(v, (dict, list)):
                            _render_block(lines, k, v, indent + "    ")
                else:
                    lines.append(f"{indent}  - {_scalar(item)}")
    else:
        lines.append(f"{indent}{key}: {_scalar(value)}")


def _format_profile_diff(diff: dict) -> str:
    if not isinstance(diff, dict) or not diff:
        return ""
    return ", ".join(
        f"{k}: {v.get('before')} -> {v.get('after')}" if isinstance(v, dict) else f"{k}: {v}"
        for k, v in diff.items()
    )


def _render_orientation_ranking_toon(lines: list[str], ranking: dict) -> None:
    entries = ranking.get("orientations")
    if not isinstance(entries, list) or not entries:
        return
    is_mc = bool(ranking.get("is_multicolor"))
    if is_mc:
        lines.append(
            f"orientation_ranking[{len(entries)}]{{orientation,score,bottom_mm2,overhang,z_mm,footprint,mc_slices}}:"
        )
    else:
        lines.append(
            f"orientation_ranking[{len(entries)}]{{orientation,score,bottom_mm2,overhang,z_mm,footprint}}:"
        )
    for e in entries:
        cols = [
            _cell(e.get("orientation")),
            _cell(_fmt_num(e.get("score"), 4)),
            _cell(_fmt_num(e.get("bottom_contact_area_mm2"), 1)),
            _cell(_fmt_num(e.get("overhang_area_ratio"), 4)),
            _cell(_fmt_num(e.get("z_height_mm"), 1)),
            _cell(_fmt_num(e.get("footprint_ratio"), 4)),
        ]
        if is_mc:
            cols.append(_cell(e.get("multicolor_slices")))
        lines.append(f"  {','.join(cols)}")


def _render_report_toon(lines: list[str], report: dict) -> None:
    for key in ("status", "winner", "objective", "warning_policy"):
        if key in report:
            lines.append(f"{key}: {_scalar(report[key])}")
    active_constraints = []
    if report.get("lock_z"):
        active_constraints.append("lock_z=true")
    if report.get("no_supports"):
        active_constraints.append("no_supports=true")
    if report.get("max_time") is not None:
        active_constraints.append(f"max_time={_scalar(report['max_time'])}s")
    if report.get("max_waste") is not None:
        active_constraints.append(f"max_waste={_scalar(report['max_waste'])}g")
    if active_constraints:
        lines.append(f"constraints: {', '.join(active_constraints)}")
    if report.get("allow_adhesion_risk"):
        lines.append("allow_adhesion_risk: true")
    if report.get("allow_non_orthogonal") is False:
        lines.append("allow_non_orthogonal: false")
    if report.get("multi_plate") == "off":
        lines.append("multi_plate: off")
    cr = report.get("custom_rotations")
    if isinstance(cr, dict) and cr:
        lines.append(f"custom_rotations: {', '.join(cr.keys())}")
    pr = report.get("printer_remap")
    if isinstance(pr, dict):
        if pr.get("applied"):
            bed = pr.get("bed_size_mm")
            bed_s = f" bed={bed[0]:g}x{bed[1]:g}x{bed[2]:g}mm" if isinstance(bed, list) and len(bed) >= 3 else ""
            lines.append(f"printer_remap: {pr.get('from_printer')} -> {pr.get('to_printer')}{bed_s} ({pr.get('reason')})")
        elif pr.get("reason"):
            lines.append(f"printer_remap: none ({pr.get('reason')})")
    mr = report.get("mesh_repair")
    if isinstance(mr, dict):
        if mr.get("applied"):
            b = mr.get("before") or {}
            a = mr.get("after") or {}
            lines.append(
                f"mesh_repair: applied (mode={mr.get('mode')}, open={b.get('open_edges')}->{a.get('open_edges')}, "
                f"winding={b.get('inconsistent_winding_edges')}->{a.get('inconsistent_winding_edges')}, "
                f"aabb_delta={mr.get('aabb_delta_mm')}mm)"
            )
        elif mr.get("rolled_back"):
            lines.append(f"mesh_repair: rolled_back ({mr.get('reason')})")
        elif mr.get("reason") and mr.get("mode") != "auto":
            lines.append(f"mesh_repair: none (mode={mr.get('mode')}, {mr.get('reason')})")
    baseline_warnings = report.get("baseline_warnings")
    if isinstance(baseline_warnings, list) and baseline_warnings:
        lines.append(f"baseline_warnings: {'; '.join(str(w) for w in baseline_warnings)}")
    saved = report.get("saved")
    if isinstance(saved, dict) and saved:
        parts = [f"{k}={_scalar(v)}" for k, v in saved.items()]
        lines.append(f"saved: {', '.join(parts)}")
    pareto = report.get("pareto")
    if isinstance(pareto, list) and pareto:
        lines.append(f"pareto: {', '.join(_scalar(p) for p in pareto)}")
    alt = report.get("review_alternative")
    if isinstance(alt, dict):
        alt_name = alt.get("name")
        alt_group = alt.get("group", "review")
        segments = [f"{alt_name} ({alt_group})"]
        vs_b = alt.get("vs_baseline")
        if isinstance(vs_b, dict):
            segments.append(f"vs_baseline: time={_scalar(vs_b.get('time_percent'))}%, material={_scalar(vs_b.get('material_percent'))}%")
        vs_w = alt.get("vs_winner")
        if isinstance(vs_w, dict):
            segments.append(f"vs_winner: time={_scalar(vs_w.get('time_percent'))}%, material={_scalar(vs_w.get('material_percent'))}%")
        if alt.get("waste_saved_percent") is not None:
            segments.append(f"waste_saved={_scalar(alt['waste_saved_percent'])}%")
        diff_str = _format_profile_diff(alt.get("profile_diff") or {})
        if diff_str:
            segments.append(f"diff: {diff_str}")
        if alt.get("adhesion_risk") in ("medium", "high"):
            segments.append(f"adhesion: {alt['adhesion_risk']}")
        if alt.get("combo_sources"):
            segments.append("sources: " + " + ".join(str(s) for s in alt["combo_sources"]))
        if alt.get("plate_count") and alt["plate_count"] > 1:
            segments.append(f"plates={alt['plate_count']}")
        if alt.get("note"):
            segments.append(f"note: {alt['note']}")
        segments.append(f"export: slicerx export-candidate <run_dir> {alt_name}")
        lines.append("review_alternative: " + " | ".join(segments))
    artifacts = report.get("artifacts")
    if isinstance(artifacts, dict):
        shown = {k: v for k, v in artifacts.items() if v is not None}
        if shown:
            lines.append("artifacts:")
            for k, v in shown.items():
                lines.append(f"  {k}: {v}")
    if report.get("error") is not None:
        lines.append(f"error: {report['error']}")

    candidates = report.get("candidates")
    if isinstance(candidates, list):
        lines.append(f"candidates[{len(candidates)}]{{name,group,sec,grams,support_g,waste_g,changes,review,status}}:")
        for raw in candidates:
            c = raw if "name" in raw else _compact_candidate(raw)
            m = c.get("metrics") if isinstance(c.get("metrics"), dict) else c
            name = c.get("name") or c.get("orientation")
            group = c.get("group", "orientation")
            sec = _fmt_num(m.get("seconds"), 1)
            grams = _fmt_num(m.get("grams"), 2)
            support_g = _fmt_num(m.get("support_grams"), 2)
            waste_val = m.get("waste_grams")
            if waste_val is None and ("tower_grams" in m or "flush_grams" in m):
                waste_val = float(m.get("tower_grams", 0.0)) + float(m.get("flush_grams", 0.0))
            waste_g = _fmt_num(waste_val, 2)
            changes = "-" if m.get("changes") is None else str(m["changes"])
            review = "yes" if c.get("review_required") else "no"
            warnings = c.get("warnings") if "warnings" in c else (m.get("warnings") if isinstance(m, dict) else [])
            inherited = c.get("inherited_warnings") or []
            added = c.get("warnings_added") or []
            violations = c.get("constraint_violations") or []
            if c.get("error"):
                status = str(c["error"])
            elif added or inherited:
                parts = []
                if added:
                    parts.append("new_warn: " + "; ".join(str(w) for w in added))
                if inherited:
                    parts.append("inherited_warn: " + "; ".join(str(w) for w in inherited))
                status = "; ".join(parts)
            elif warnings:
                status = "warn: " + "; ".join(str(w) for w in warnings)
            else:
                status = "ok"
            if violations:
                v_text = "violation: " + "; ".join(str(v) for v in violations)
                status = v_text if status == "ok" else f"{status}; {v_text}"
            if c.get("adhesion_blocked"):
                a_text = f"adhesion_blocked: {c.get('adhesion_risk') or 'high'}"
                status = a_text if status == "ok" else f"{status}; {a_text}"
            elif c.get("adhesion_risk") in ("medium", "high"):
                reasons = c.get("adhesion_reasons") or []
                if c.get("adhesion_risk") == "medium" and reasons and all(str(r).startswith("support_cradled") for r in reasons):
                    a_text = "adhesion: medium (support_cradled)"
                else:
                    a_text = f"adhesion: {c['adhesion_risk']}"
                status = a_text if status == "ok" else f"{status}; {a_text}"
            pc = c.get("plate_count") or (m.get("plate_count") if isinstance(m, dict) else 1) or 1
            if pc > 1:
                status = f"plates={pc}" if status == "ok" else f"plates={pc}; {status}"
            row = ",".join([
                _cell(name),
                _cell(group),
                _cell(sec),
                _cell(grams),
                _cell(support_g),
                _cell(waste_g),
                _cell(changes),
                _cell(review),
                _cell(status),
            ])
            lines.append(f"  {row}")

    if isinstance(report.get("orientation_ranking"), dict):
        _render_orientation_ranking_toon(lines, report["orientation_ranking"])

    unverified = report.get("unverified")
    if isinstance(unverified, list) and unverified:
        lines.append("unverified:")
        for item in unverified:
            lines.append(f"  - {item}")

    handled = {
        "status", "winner", "objective", "warning_policy", "baseline_warnings", "saved", "pareto",
        "review_alternative", "artifacts", "candidates", "unverified", "error",
        "lock_z", "no_supports", "max_time", "max_waste", "allow_adhesion_risk",
        "allow_non_orthogonal", "custom_rotations", "orientation_ranking",
        "multi_plate",
        "printer_profile", "repair", "printer_remap", "mesh_repair",
    }
    for key, value in report.items():
        if key not in handled:
            _render_block(lines, key, value)


def render_output(data: dict, fmt: str = "toon", full: bool = False) -> str:
    """Render adapter data as TOON text or JSON."""
    if fmt not in ("toon", "json"):
        raise ValueError(f"Unsupported format: {fmt}")
    payload = _prepare(data, full)
    if fmt == "json":
        return json.dumps(payload, indent=2, ensure_ascii=False)

    lines: list[str] = []
    if not isinstance(payload, dict):
        return _scalar(payload)

    next_hint = payload.get("next")
    error_val = payload.get("error")
    errors_list = payload.get("errors")

    if isinstance(payload.get("report"), dict):
        for key, value in payload.items():
            if key in ("report", "next", "error", "errors"):
                continue
            _render_block(lines, key, value)
        if error_val is not None:
            lines.append(f"error: {error_val}")
        _render_report_toon(lines, payload["report"])
    elif "candidates" in payload and isinstance(payload["candidates"], list):
        _render_report_toon(lines, payload)
    else:
        handled = {"next", "error", "errors"}
        for key, value in payload.items():
            if key in handled:
                continue
            if key == "operations" and isinstance(value, list):
                lines.append(f"operations[{len(value)}]{{name,mutates,summary}}:")
                for op in value:
                    if isinstance(op, dict):
                        row = ",".join([
                            _cell(op.get("name")),
                            _cell("yes" if op.get("mutates_files") else "no"),
                            _cell(op.get("summary")),
                        ])
                        lines.append(f"  {row}")
                    else:
                        lines.append(f"  {_cell(op)}")
            elif key == "jobs" and isinstance(value, list):
                lines.append(f"jobs[{len(value)}]{{job_id,status,request_id,winner,error}}:")
                for j in value:
                    if isinstance(j, dict):
                        rep = j.get("report") if isinstance(j.get("report"), dict) else {}
                        row = ",".join([
                            _cell(j.get("job_id")),
                            _cell(j.get("status")),
                            _cell(j.get("request_id")),
                            _cell(rep.get("winner")),
                            _cell(j.get("error")),
                        ])
                        lines.append(f"  {row}")
                    else:
                        lines.append(f"  {_cell(j)}")
            elif key == "checks" and isinstance(value, list):
                lines.append(f"checks[{len(value)}]{{name,ok,detail}}:")
                for chk in value:
                    if isinstance(chk, dict):
                        detail = chk.get("error") or chk.get("skipped") or chk.get("mode") or "-"
                        row = ",".join([
                            _cell(chk.get("name")),
                            _cell("true" if chk.get("ok") else "false"),
                            _cell(detail),
                        ])
                        lines.append(f"  {row}")
                    else:
                        lines.append(f"  {_cell(chk)}")
            elif key == "orientation_ranking" and isinstance(value, dict):
                _render_orientation_ranking_toon(lines, value)
            elif key == "custom_rotations" and isinstance(value, dict):
                if value:
                    lines.append(f"custom_rotations: {', '.join(value.keys())}")
                else:
                    lines.append("custom_rotations: {}")
            else:
                _render_block(lines, key, value)

        if error_val is not None:
            lines.append(f"error: {error_val}")

    if isinstance(errors_list, list) and errors_list:
        lines.append("errors:")
        for item in errors_list:
            lines.append(f"  - {item}")

    if next_hint is not None:
        lines.append(f"next: {next_hint}")

    return "\n".join(lines)
