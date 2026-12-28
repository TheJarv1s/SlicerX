"""Fast offline mesh health diagnostics and deterministic pure-Python mesh repair."""
from __future__ import annotations

import math
import re
import shutil
import struct
import time
import zipfile
from collections import defaultdict, deque
from pathlib import Path
from xml.etree import ElementTree as ET

REPAIR_MODES = ("auto", "always", "off")
DEFAULT_REPAIR_MODE = "auto"

_MAX_MODEL_XML = 160 * 1024 * 1024
_AREA2_EPS = 1e-20
_AABB_TOL_MM = 0.1
_MAX_HOLE_LOOP = 64

_MESH_BLOCK_RE = re.compile(rb"<mesh\b[^>]*>.*?</mesh>", re.DOTALL)
_VERT_RE = re.compile(rb'x="([^"]+)"\s+y="([^"]+)"\s+z="([^"]+)"')
_TRI_FAST_RE = re.compile(rb'v1="(\d+)"\s+v2="(\d+)"\s+v3="(\d+)"')
_TRI_TAG_RE = re.compile(rb"<triangle\b([^>]*)/?>")
_ATTR_RE = re.compile(rb'([A-Za-z0-9_:-]+)="([^"]*)"')
_ASCII_VERT_RE = re.compile(
    rb"vertex\s+([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\s+"
    rb"([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\s+"
    rb"([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)"
)


def normalize_repair_mode(repair: str | None = None) -> str:
    if repair is None:
        return DEFAULT_REPAIR_MODE
    if not isinstance(repair, str) or repair not in REPAIR_MODES:
        raise ValueError(f"Invalid repair mode: {repair!r} (expected one of {', '.join(REPAIR_MODES)})")
    return repair


def _is_binary_stl(data: bytes) -> bool:
    if len(data) < 84:
        return False
    count = struct.unpack_from("<I", data, 80)[0]
    return len(data) == 84 + 50 * count


def _load_stl_mesh(path: Path, *, max_tris_full: int = 0) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]], int, bool]:
    """Load an STL (binary or ASCII) into indexed (vertices, triangles) using exact coord keys."""
    fsize = path.stat().st_size
    if fsize >= 84:
        with path.open("rb") as fh:
            hdr = fh.read(84)
        n_tris = struct.unpack_from("<I", hdr, 80)[0]
        if fsize == 84 + 50 * n_tris and max_tris_full > 0 and n_tris > max_tris_full:
            return [], [], n_tris, True
    data = path.read_bytes()
    if _is_binary_stl(data):
        n_tris = struct.unpack_from("<I", data, 80)[0]
        if max_tris_full > 0 and n_tris > max_tris_full:
            return [], [], n_tris, True
        vmap: dict[tuple[float, float, float], int] = {}
        verts: list[tuple[float, float, float]] = []
        tris: list[tuple[int, int, int]] = []
        mv = memoryview(data)[84:]
        for rec in struct.iter_unpack("<12fH", mv):
            p0 = (rec[3], rec[4], rec[5])
            p1 = (rec[6], rec[7], rec[8])
            p2 = (rec[9], rec[10], rec[11])
            i0 = vmap.get(p0)
            if i0 is None:
                i0 = len(verts)
                vmap[p0] = i0
                verts.append(p0)
            i1 = vmap.get(p1)
            if i1 is None:
                i1 = len(verts)
                vmap[p1] = i1
                verts.append(p1)
            i2 = vmap.get(p2)
            if i2 is None:
                i2 = len(verts)
                vmap[p2] = i2
                verts.append(p2)
            tris.append((i0, i1, i2))
        return verts, tris, len(tris), False

    # ASCII STL
    est = data.count(b"endfacet")
    if max_tris_full > 0 and est > max_tris_full:
        return [], [], est, True
    raw_verts = [(float(a), float(b), float(c)) for a, b, c in _ASCII_VERT_RE.findall(data)]
    n_tris = len(raw_verts) // 3
    if max_tris_full > 0 and n_tris > max_tris_full:
        return [], [], n_tris, True
    vmap = {}
    verts = []
    tris = []
    for k in range(0, n_tris * 3, 3):
        pts = (raw_verts[k], raw_verts[k + 1], raw_verts[k + 2])
        idxs = []
        for p in pts:
            idx = vmap.get(p)
            if idx is None:
                idx = len(verts)
                vmap[p] = idx
                verts.append(p)
            idxs.append(idx)
        tris.append((idxs[0], idxs[1], idxs[2]))
    return verts, tris, len(tris), False


def _parse_mesh_xml_block(block: bytes, *, include_attrs: bool = False):
    verts = [(float(a), float(b), float(c)) for a, b, c in _VERT_RE.findall(block)]
    tris: list[tuple[int, int, int]] = []
    attrs: list[dict[str, str]] | None = [] if include_attrs else None
    if include_attrs:
        for m in _TRI_TAG_RE.finditer(block):
            a_dict: dict[str, str] = {}
            for am in _ATTR_RE.finditer(m.group(1)):
                a_dict[am.group(1).decode("utf-8", errors="replace")] = am.group(2).decode("utf-8", errors="replace")
            v1 = int(a_dict.pop("v1"))
            v2 = int(a_dict.pop("v2"))
            v3 = int(a_dict.pop("v3"))
            tris.append((v1, v2, v3))
            attrs.append(a_dict)
    else:
        fast = _TRI_FAST_RE.findall(block)
        if fast:
            tris = [(int(a), int(b), int(c)) for a, b, c in fast]
        else:
            for m in _TRI_TAG_RE.finditer(block):
                s = m.group(1)
                a_dict = {}
                for am in _ATTR_RE.finditer(s):
                    k = am.group(1)
                    if k in (b"v1", b"v2", b"v3"):
                        a_dict[k] = int(am.group(2))
                if len(a_dict) == 3:
                    tris.append((a_dict[b"v1"], a_dict[b"v2"], a_dict[b"v3"]))
    return verts, tris, attrs


def _tri_area2(
    p0: tuple[float, float, float],
    p1: tuple[float, float, float],
    p2: tuple[float, float, float],
) -> float:
    ax = p1[0] - p0[0]
    ay = p1[1] - p0[1]
    az = p1[2] - p0[2]
    bx = p2[0] - p0[0]
    by = p2[1] - p0[1]
    bz = p2[2] - p0[2]
    cx = ay * bz - az * by
    cy = az * bx - ax * bz
    cz = ax * by - ay * bx
    return cx * cx + cy * cy + cz * cz


def _analyze_mesh_topology(
    verts: list[tuple[float, float, float]],
    tris: list[tuple[int, int, int]],
) -> dict:
    """Fast packed-integer edge/winding topology audit for a single indexed mesh."""
    n_verts = len(verts)
    degen = 0
    dup = 0
    edge_counts: dict[int, int] = {}
    seen_tris: set[tuple[int, int, int]] = set()

    eps = _AREA2_EPS
    for v0, v1, v2 in tris:
        if (
            v0 == v1 or v1 == v2 or v0 == v2
            or v0 < 0 or v1 < 0 or v2 < 0
            or v0 >= n_verts or v1 >= n_verts or v2 >= n_verts
        ):
            degen += 1
            continue
        p0 = verts[v0]
        p1 = verts[v1]
        p2 = verts[v2]
        ax = p1[0] - p0[0]
        ay = p1[1] - p0[1]
        az = p1[2] - p0[2]
        bx = p2[0] - p0[0]
        by = p2[1] - p0[1]
        bz = p2[2] - p0[2]
        cx = ay * bz - az * by
        cy = az * bx - ax * bz
        cz = ax * by - ay * bx
        if cx * cx + cy * cy + cz * cz <= eps:
            degen += 1
            continue
        # Canonical sorted triple for duplicate detection
        a, b, c = v0, v1, v2
        if a > b:
            a, b = b, a
        if b > c:
            b, c = c, b
        if a > b:
            a, b = b, a
        tkey = (a, b, c)
        if tkey in seen_tris:
            dup += 1
            continue
        seen_tris.add(tkey)

        for u, w in ((v0, v1), (v1, v2), (v2, v0)):
            if u < w:
                ekey = (u << 32) | w
                edge_counts[ekey] = edge_counts.get(ekey, 0) + 65536
            else:
                ekey = (w << 32) | u
                edge_counts[ekey] = edge_counts.get(ekey, 0) + 1

    open_e = 0
    nm_e = 0
    bad_w = 0
    for packed in edge_counts.values():
        fwd = packed >> 16
        rev = packed & 0xFFFF
        total = fwd + rev
        if total == 1:
            open_e += 1
        elif total > 2:
            nm_e += 1
        elif fwd == 2 or rev == 2:
            bad_w += 1

    return {
        "triangles": len(tris),
        "degenerate_triangles": degen,
        "duplicate_triangles": dup,
        "open_edges": open_e,
        "non_manifold_edges": nm_e,
        "inconsistent_winding_edges": bad_w,
    }


def _mesh_bounds(verts: list[tuple[float, float, float]]) -> list[float] | None:
    if not verts:
        return None
    xs = [v[0] for v in verts]
    ys = [v[1] for v in verts]
    zs = [v[2] for v in verts]
    return [min(xs), min(ys), min(zs), max(xs), max(ys), max(zs)]


def _merge_bounds(a: list[float] | None, b: list[float] | None) -> list[float] | None:
    if a is None:
        return list(b) if b is not None else None
    if b is None:
        return list(a)
    return [
        min(a[0], b[0]), min(a[1], b[1]), min(a[2], b[2]),
        max(a[3], b[3]), max(a[4], b[4]), max(a[5], b[5]),
    ]


def _bounds_delta(a: list[float] | None, b: list[float] | None) -> float:
    if a is None or b is None:
        return 0.0 if a == b else float("inf")
    return max(abs(x - y) for x, y in zip(a, b))


def _defect_score(health: dict) -> int:
    return (
        int(health.get("open_edges") or 0)
        + int(health.get("non_manifold_edges") or 0)
        + int(health.get("inconsistent_winding_edges") or 0)
        + int(health.get("degenerate_triangles") or 0)
        + int(health.get("duplicate_triangles") or 0)
    )


def inspect_mesh_health(source: Path, *, max_tris_full: int = 250000) -> dict:
    """Fast offline mesh health inspection for .stl (binary/ASCII) and .3mf."""
    t0 = time.perf_counter()
    source = Path(source)
    ext = source.suffix.lower()
    if ext not in (".stl", ".3mf"):
        raise ValueError(f"Unsupported mesh extension for health check: {ext}")

    total_tris = 0
    degen = 0
    dup = 0
    open_e = 0
    nm_e = 0
    bad_w = 0
    skipped = False

    if ext == ".stl":
        verts, tris, count, is_large = _load_stl_mesh(source, max_tris_full=max_tris_full)
        total_tris = count
        if is_large:
            skipped = True
        else:
            st = _analyze_mesh_topology(verts, tris)
            degen = st["degenerate_triangles"]
            dup = st["duplicate_triangles"]
            open_e = st["open_edges"]
            nm_e = st["non_manifold_edges"]
            bad_w = st["inconsistent_winding_edges"]
    else:
        with zipfile.ZipFile(source) as zf:
            model_names = [n for n in zf.namelist() if n.endswith(".model")]
            raw_blocks: list[bytes] = []
            for name in model_names:
                info = zf.getinfo(name)
                if info.file_size > _MAX_MODEL_XML:
                    skipped = True
                    break
                raw = zf.read(info)
                file_tris = raw.count(b"<triangle")
                if file_tris == 0:
                    continue
                if max_tris_full > 0 and (file_tris > max_tris_full * 2 or total_tris + file_tris > max_tris_full * 2):
                    total_tris += file_tris
                    skipped = True
                    continue
                for mb in _MESH_BLOCK_RE.findall(raw):
                    tri_est = mb.count(b"<triangle")
                    total_tris += tri_est
                    if max_tris_full > 0 and (tri_est > max_tris_full or total_tris > max_tris_full * 2):
                        skipped = True
                    raw_blocks.append(mb)
            if not skipped:
                total_tris = 0
                for mb in raw_blocks:
                    verts, tris, _ = _parse_mesh_xml_block(mb, include_attrs=False)
                    total_tris += len(tris)
                    st = _analyze_mesh_topology(verts, tris)
                    degen += st["degenerate_triangles"]
                    dup += st["duplicate_triangles"]
                    open_e += st["open_edges"]
                    nm_e += st["non_manifold_edges"]
                    bad_w += st["inconsistent_winding_edges"]

    elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
    if skipped:
        return {
            "triangles": total_tris,
            "degenerate_triangles": None,
            "duplicate_triangles": None,
            "open_edges": None,
            "non_manifold_edges": None,
            "inconsistent_winding_edges": None,
            "is_watertight": None,
            "needs_repair": False,
            "skipped_large_mesh": True,
            "elapsed_ms": elapsed_ms,
        }

    is_watertight = (
        total_tris > 0
        and degen == 0
        and dup == 0
        and open_e == 0
        and nm_e == 0
        and bad_w == 0
    )
    needs_repair = (
        degen > 0 or dup > 0 or open_e > 0 or nm_e > 0 or bad_w > 0
    )
    return {
        "triangles": total_tris,
        "degenerate_triangles": degen,
        "duplicate_triangles": dup,
        "open_edges": open_e,
        "non_manifold_edges": nm_e,
        "inconsistent_winding_edges": bad_w,
        "is_watertight": is_watertight,
        "needs_repair": needs_repair,
        "skipped_large_mesh": False,
        "elapsed_ms": elapsed_ms,
    }


def _weld_vertices(
    verts: list[tuple[float, float, float]],
    tris: list[tuple[int, int, int]],
    weld_eps: float,
) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]], int]:
    """Step 1: Quantize and weld coincident/nearly-coincident vertices, plus boundary-cell welding."""
    if not verts or weld_eps <= 0:
        return list(verts), list(tris), 0
    inv_eps = 1.0 / weld_eps
    qmap: dict[tuple[int, int, int], int] = {}
    new_verts: list[tuple[float, float, float]] = []
    remap: list[int] = [0] * len(verts)
    for idx, (x, y, z) in enumerate(verts):
        q = (round(x * inv_eps), round(y * inv_eps), round(z * inv_eps))
        nid = qmap.get(q)
        if nid is None:
            nid = len(new_verts)
            qmap[q] = nid
            new_verts.append((x, y, z))
        remap[idx] = nid
    welded_tris = [(remap[a], remap[b], remap[c]) for a, b, c in tris]

    # Secondary pass: weld boundary vertices within Euclidean weld_eps across quantization cell borders
    edge_counts: dict[int, int] = {}
    for v0, v1, v2 in welded_tris:
        if v0 == v1 or v1 == v2 or v0 == v2:
            continue
        for u, w in ((v0, v1), (v1, v2), (v2, v0)):
            ek = (u << 32) | w if u < w else (w << 32) | u
            edge_counts[ek] = edge_counts.get(ek, 0) + 1
    b_verts: set[int] = set()
    for ek, cnt in edge_counts.items():
        if cnt == 1:
            b_verts.add(ek >> 32)
            b_verts.add(ek & 0xFFFFFFFF)
    if len(b_verts) > 1:
        eps2 = weld_eps * weld_eps * 1.01
        cell_size = weld_eps
        inv_c = 1.0 / cell_size
        grid: dict[tuple[int, int, int], list[int]] = defaultdict(list)
        b_remap: dict[int, int] = {}
        for vid in sorted(b_verts):
            vx, vy, vz = new_verts[vid]
            cx = int(math.floor(vx * inv_c))
            cy = int(math.floor(vy * inv_c))
            cz = int(math.floor(vz * inv_c))
            found = None
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for dz in (-1, 0, 1):
                        for cand in grid.get((cx + dx, cy + dy, cz + dz), ()):
                            px, py, pz = new_verts[cand]
                            if (vx - px) ** 2 + (vy - py) ** 2 + (vz - pz) ** 2 <= eps2:
                                found = cand
                                break
                        if found is not None:
                            break
                    if found is not None:
                        break
                if found is not None:
                    break
            if found is not None:
                b_remap[vid] = found
            else:
                grid[(cx, cy, cz)].append(vid)
        if b_remap:
            welded_tris = [
                (b_remap.get(a, a), b_remap.get(b, b), b_remap.get(c, c))
                for a, b, c in welded_tris
            ]

    merged_count = len(verts) - len(new_verts)
    return new_verts, welded_tris, max(0, merged_count)


def _dedupe_and_clean(
    verts: list[tuple[float, float, float]],
    tris: list[tuple[int, int, int]],
    attrs: list[dict[str, str]] | None,
) -> tuple[list[tuple[int, int, int]], list[dict[str, str]] | None, int, int]:
    """Step 2: Remove degenerate and duplicate triangles, preserving paint attributes."""
    clean_tris: list[tuple[int, int, int]] = []
    clean_attrs: list[dict[str, str]] | None = [] if attrs is not None else None
    seen: dict[tuple[int, int, int], int] = {}
    removed_degen = 0
    removed_dup = 0

    for idx, (v0, v1, v2) in enumerate(tris):
        if v0 == v1 or v1 == v2 or v0 == v2:
            removed_degen += 1
            continue
        if _tri_area2(verts[v0], verts[v1], verts[v2]) <= _AREA2_EPS:
            removed_degen += 1
            continue
        a, b, c = v0, v1, v2
        if a > b:
            a, b = b, a
        if b > c:
            b, c = c, b
        if a > b:
            a, b = b, a
        tkey = (a, b, c)
        if tkey in seen:
            removed_dup += 1
            # If the duplicate carries paint attributes and the kept copy didn't, keep the paint
            if attrs is not None and clean_attrs is not None:
                prev_idx = seen[tkey]
                if not clean_attrs[prev_idx] and attrs[idx]:
                    clean_attrs[prev_idx] = attrs[idx]
            continue
        seen[tkey] = len(clean_tris)
        clean_tris.append((v0, v1, v2))
        if attrs is not None and clean_attrs is not None:
            clean_attrs.append(attrs[idx])

    return clean_tris, clean_attrs, removed_degen, removed_dup


def _align_winding(
    verts: list[tuple[float, float, float]],
    tris: list[tuple[int, int, int]],
) -> tuple[list[tuple[int, int, int]], int]:
    """Step 3: BFS winding alignment per manifold connected component + outward volume check."""
    n_tris = len(tris)
    if n_tris == 0:
        return [], 0

    edge_inc: dict[int, list[tuple[int, int]]] = defaultdict(list)
    for ti, (v0, v1, v2) in enumerate(tris):
        for u, w in ((v0, v1), (v1, v2), (v2, v0)):
            if u < w:
                edge_inc[(u << 32) | w].append((ti, 1))
            else:
                edge_inc[(w << 32) | u].append((ti, -1))

    # Build manifold adjacency list: tri_idx -> [(neighbor_idx, same_dir_needs_flip)]
    adj: list[list[tuple[int, bool]]] = [[] for _ in range(n_tris)]
    open_tri_edges = [0] * n_tris
    for inc in edge_inc.values():
        if len(inc) == 2:
            (t1, d1), (t2, d2) = inc
            if t1 != t2:
                # For consistent winding, adjacent triangles must traverse shared edge in OPPOSITE dirs.
                same_dir = d1 == d2
                adj[t1].append((t2, same_dir))
                adj[t2].append((t1, same_dir))
        elif len(inc) == 1:
            open_tri_edges[inc[0][0]] += 1

    visited = [False] * n_tris
    flip = [False] * n_tris

    for start in range(n_tris):
        if visited[start]:
            continue
        comp: list[int] = []
        queue = deque([start])
        visited[start] = True
        flip[start] = False
        while queue:
            cur = queue.popleft()
            comp.append(cur)
            cur_flip = flip[cur]
            for nxt, same_dir in adj[cur]:
                if not visited[nxt]:
                    visited[nxt] = True
                    flip[nxt] = (not cur_flip) if same_dir else cur_flip
                    queue.append(nxt)

        # Check outward signed volume of the component (shifted by first vertex for precision)
        if len(comp) >= 4:
            comp_open = sum(open_tri_edges[t] for t in comp)
            if comp_open * 5 <= len(comp) * 3:
                ox, oy, oz = verts[tris[comp[0]][0]]
                vol6 = 0.0
                for t in comp:
                    v0, v1, v2 = tris[t]
                    if flip[t]:
                        v1, v2 = v2, v1
                    x0, y0, z0 = verts[v0][0] - ox, verts[v0][1] - oy, verts[v0][2] - oz
                    x1, y1, z1 = verts[v1][0] - ox, verts[v1][1] - oy, verts[v1][2] - oz
                    x2, y2, z2 = verts[v2][0] - ox, verts[v2][1] - oy, verts[v2][2] - oz
                    vol6 += x0 * (y1 * z2 - z1 * y2) + y0 * (z1 * x2 - x1 * z2) + z0 * (x1 * y2 - y1 * x2)
                if vol6 < -1e-9:
                    for t in comp:
                        flip[t] = not flip[t]

    flipped = 0
    out_tris: list[tuple[int, int, int]] = []
    for ti, (v0, v1, v2) in enumerate(tris):
        if flip[ti]:
            out_tris.append((v0, v2, v1))
            flipped += 1
        else:
            out_tris.append((v0, v1, v2))
    return out_tris, flipped


def _ear_clip_loop(
    verts: list[tuple[float, float, float]],
    loop: list[int],
) -> list[tuple[int, int, int]] | None:
    """Simple 2D-projected ear clipping for planar/nearly-planar boundary loops."""
    k = len(loop)
    if k < 3:
        return None
    if k == 3:
        p0, p1, p2 = verts[loop[0]], verts[loop[1]], verts[loop[2]]
        return [(loop[0], loop[1], loop[2])] if _tri_area2(p0, p1, p2) > _AREA2_EPS else None

    # Compute Newell polygon normal
    nx = ny = nz = 0.0
    for i in range(k):
        x0, y0, z0 = verts[loop[i]]
        x1, y1, z1 = verts[loop[(i + 1) % k]]
        nx += (y0 - y1) * (z0 + z1)
        ny += (z0 - z1) * (x0 + x1)
        nz += (x0 - x1) * (y0 + y1)
    nlen = math.sqrt(nx * nx + ny * ny + nz * nz)
    if nlen <= 1e-12:
        return None
    nx /= nlen
    ny /= nlen
    nz /= nlen

    # Build orthonormal basis (u, v) in the loop plane
    if abs(nx) < 0.9:
        rx, ry, rz = 1.0, 0.0, 0.0
    else:
        rx, ry, rz = 0.0, 1.0, 0.0
    ux = ny * rz - nz * ry
    uy = nz * rx - nx * rz
    uz = nx * ry - ny * rx
    ulen = math.sqrt(ux * ux + uy * uy + uz * uz)
    if ulen <= 1e-12:
        return None
    ux /= ulen
    uy /= ulen
    uz /= ulen
    vx = ny * uz - nz * uy
    vy = nz * ux - nx * uz
    vz = nx * uy - ny * ux

    pts2d: dict[int, tuple[float, float]] = {}
    for vid in loop:
        px, py, pz = verts[vid]
        pts2d[vid] = (px * ux + py * uy + pz * uz, px * vx + py * vy + pz * vz)

    def cross2(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> float:
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])

    # Ensure positive signed 2D area for ear orientation test
    area2d = 0.0
    for i in range(k):
        a = pts2d[loop[i]]
        b = pts2d[loop[(i + 1) % k]]
        area2d += a[0] * b[1] - b[0] * a[1]
    orient = 1.0 if area2d >= 0 else -1.0

    def point_in_tri(p, a, b, c) -> bool:
        c1 = cross2(a, b, p) * orient
        c2 = cross2(b, c, p) * orient
        c3 = cross2(c, a, p) * orient
        return c1 >= -1e-10 and c2 >= -1e-10 and c3 >= -1e-10

    rem = list(loop)
    out: list[tuple[int, int, int]] = []
    guard = k * k
    while len(rem) > 3 and guard > 0:
        guard -= 1
        clipped = False
        m = len(rem)
        for i in range(m):
            i_prev = rem[(i - 1) % m]
            i_curr = rem[i]
            i_next = rem[(i + 1) % m]
            a, b, c = pts2d[i_prev], pts2d[i_curr], pts2d[i_next]
            if cross2(a, b, c) * orient <= 1e-12:
                continue
            if any(
                point_in_tri(pts2d[rem[j]], a, b, c)
                for j in range(m)
                if j not in ((i - 1) % m, i, (i + 1) % m)
            ):
                continue
            if _tri_area2(verts[i_prev], verts[i_curr], verts[i_next]) <= _AREA2_EPS:
                continue
            out.append((i_prev, i_curr, i_next))
            rem.pop(i)
            clipped = True
            break
        if not clipped:
            return None

    if len(rem) == 3:
        if _tri_area2(verts[rem[0]], verts[rem[1]], verts[rem[2]]) <= _AREA2_EPS:
            return None
        out.append((rem[0], rem[1], rem[2]))
    return out


def _fill_simple_holes(
    verts: list[tuple[float, float, float]],
    tris: list[tuple[int, int, int]],
    attrs: list[dict[str, str]] | None,
) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]], list[dict[str, str]] | None, int]:
    """Step 4: Trace closed boundary loops from open edges and fill simple holes cleanly."""
    if not tris:
        return verts, tris, attrs, 0

    edge_counts: dict[int, int] = {}
    edge_dir_sample: dict[int, tuple[int, int]] = {}
    existing_tris: set[tuple[int, int, int]] = set()
    for v0, v1, v2 in tris:
        a, b, c = sorted((v0, v1, v2))
        existing_tris.add((a, b, c))
        for u, w in ((v0, v1), (v1, v2), (v2, v0)):
            ek = (u << 32) | w if u < w else (w << 32) | u
            edge_counts[ek] = edge_counts.get(ek, 0) + 1
            edge_dir_sample[ek] = (u, w)

    # Reverse boundary half-edges: if existing triangle had (u -> w), fill must traverse (w -> u)
    next_map: dict[int, list[int]] = defaultdict(list)
    for ek, cnt in edge_counts.items():
        if cnt == 1:
            u, w = edge_dir_sample[ek]
            next_map[w].append(u)

    if not next_map:
        return verts, tris, attrs, 0

    used_edges: set[tuple[int, int]] = set()
    loops: list[list[int]] = []
    for start_v in sorted(next_map.keys()):
        for nxt_v in list(next_map[start_v]):
            if (start_v, nxt_v) in used_edges:
                continue
            loop = [start_v]
            cur_u, cur_w = start_v, nxt_v
            closed = False
            steps = 0
            while steps <= _MAX_HOLE_LOOP:
                steps += 1
                used_edges.add((cur_u, cur_w))
                if cur_w == start_v:
                    closed = True
                    break
                if cur_w in loop:
                    break
                loop.append(cur_w)
                cands = [cand for cand in next_map.get(cur_w, ()) if (cur_w, cand) not in used_edges]
                if len(cands) != 1:
                    break
                cur_u, cur_w = cur_w, cands[0]
            if closed and 3 <= len(loop) <= _MAX_HOLE_LOOP:
                loops.append(loop)

    if not loops:
        return verts, tris, attrs, 0

    out_verts = list(verts)
    out_tris = list(tris)
    out_attrs = list(attrs) if attrs is not None else None
    filled_holes = 0

    for loop in loops:
        patch = _ear_clip_loop(out_verts, loop)
        if patch is None:
            # Fallback: centroid fan (only if every fan triangle is non-degenerate)
            cx = sum(out_verts[v][0] for v in loop) / len(loop)
            cy = sum(out_verts[v][1] for v in loop) / len(loop)
            cz = sum(out_verts[v][2] for v in loop) / len(loop)
            vc = len(out_verts)
            fan = [(vc, loop[i], loop[(i + 1) % len(loop)]) for i in range(len(loop))]
            if all(_tri_area2((cx, cy, cz), out_verts[b], out_verts[c]) > _AREA2_EPS for _, b, c in fan):
                out_verts.append((cx, cy, cz))
                patch = fan
        if not patch:
            continue
        # Ensure none of the patch triangles duplicate existing triangles
        valid_patch = []
        for a, b, c in patch:
            tkey = tuple(sorted((a, b, c)))
            if tkey not in existing_tris:
                valid_patch.append((a, b, c))
                existing_tris.add(tkey)
        if valid_patch:
            out_tris.extend(valid_patch)
            if out_attrs is not None:
                out_attrs.extend({} for _ in valid_patch)
            filled_holes += 1

    return out_verts, out_tris, out_attrs, filled_holes


def _compact_vertices(
    verts: list[tuple[float, float, float]],
    tris: list[tuple[int, int, int]],
) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]]:
    used: dict[int, int] = {}
    new_verts: list[tuple[float, float, float]] = []
    new_tris: list[tuple[int, int, int]] = []
    for a, b, c in tris:
        idxs = []
        for v in (a, b, c):
            nv = used.get(v)
            if nv is None:
                nv = len(new_verts)
                used[v] = nv
                new_verts.append(verts[v])
            idxs.append(nv)
        new_tris.append((idxs[0], idxs[1], idxs[2]))
    return new_verts, new_tris


def _repair_indexed_mesh(
    verts: list[tuple[float, float, float]],
    tris: list[tuple[int, int, int]],
    attrs: list[dict[str, str]] | None,
    *,
    weld_eps: float,
) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]], list[dict[str, str]] | None, list[str]]:
    steps: list[str] = []
    w_verts, w_tris, merged_v = _weld_vertices(verts, tris, weld_eps)
    if merged_v > 0:
        steps.append("weld_vertices")
    c_tris, c_attrs, rem_degen, rem_dup = _dedupe_and_clean(w_verts, w_tris, attrs)
    if rem_degen > 0 or rem_dup > 0:
        steps.append("dedupe_degenerate")
    a_tris, flipped = _align_winding(w_verts, c_tris)
    if flipped > 0:
        steps.append("align_winding")
    f_verts, f_tris, f_attrs, filled = _fill_simple_holes(w_verts, a_tris, c_attrs)
    if filled > 0:
        steps.append("fill_holes")
        # Re-align winding if newly filled triangles touched a component boundary
        f_tris, _ = _align_winding(f_verts, f_tris)
    final_verts, final_tris = _compact_vertices(f_verts, f_tris)
    return final_verts, final_tris, f_attrs, steps


def _write_binary_stl(path: Path, verts: list[tuple[float, float, float]], tris: list[tuple[int, int, int]]) -> None:
    header = b"SlicerX repaired binary STL".ljust(80, b"\x00")[:80]
    buf = bytearray(84 + 50 * len(tris))
    buf[:80] = header
    struct.pack_into("<I", buf, 80, len(tris))
    off = 84
    for i0, i1, i2 in tris:
        p0, p1, p2 = verts[i0], verts[i1], verts[i2]
        ax, ay, az = p1[0] - p0[0], p1[1] - p0[1], p1[2] - p0[2]
        bx, by, bz = p2[0] - p0[0], p2[1] - p0[1], p2[2] - p0[2]
        nx = ay * bz - az * by
        ny = az * bx - ax * bz
        nz = ax * by - ay * bx
        nlen = math.sqrt(nx * nx + ny * ny + nz * nz)
        if nlen > 1e-12:
            nx /= nlen
            ny /= nlen
            nz /= nlen
        else:
            nx = ny = nz = 0.0
        struct.pack_into(
            "<12fH", buf, off,
            nx, ny, nz,
            p0[0], p0[1], p0[2],
            p1[0], p1[1], p1[2],
            p2[0], p2[1], p2[2],
            0,
        )
        off += 50
    path.write_bytes(buf)


def _xml_escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _serialize_mesh_xml(
    verts: list[tuple[float, float, float]],
    tris: list[tuple[int, int, int]],
    attrs: list[dict[str, str]] | None,
) -> bytes:
    parts = ["<mesh>\n   <vertices>\n"]
    for x, y, z in verts:
        parts.append(f'    <vertex x="{x:.10g}" y="{y:.10g}" z="{z:.10g}" />\n')
    parts.append("   </vertices>\n   <triangles>\n")
    if attrs is not None:
        for (v1, v2, v3), extra in zip(tris, attrs):
            if extra:
                extra_str = " " + " ".join(f'{k}="{_xml_escape(v)}"' for k, v in sorted(extra.items()))
            else:
                extra_str = ""
            parts.append(f'    <triangle v1="{v1}" v2="{v2}" v3="{v3}"{extra_str} />\n')
    else:
        for v1, v2, v3 in tris:
            parts.append(f'    <triangle v1="{v1}" v2="{v2}" v3="{v3}" />\n')
    parts.append("   </triangles>\n  </mesh>")
    return "".join(parts).encode("utf-8")


def _compute_file_bounds(source: Path) -> list[float] | None:
    ext = source.suffix.lower()
    if ext == ".stl":
        verts, _, _, _ = _load_stl_mesh(source, max_tris_full=0)
        return _mesh_bounds(verts)
    total_b: list[float] | None = None
    with zipfile.ZipFile(source) as zf:
        for name in zf.namelist():
            if not name.endswith(".model"):
                continue
            raw = zf.read(name)
            if b"<vertex" not in raw:
                continue
            verts = [(float(a), float(b), float(c)) for a, b, c in _VERT_RE.findall(raw)]
            total_b = _merge_bounds(total_b, _mesh_bounds(verts))
    return total_b


def repair_mesh(source: Path, out_path: Path, *, weld_eps: float = 1e-5) -> dict:
    """Deterministically repair STL or 3MF meshes with fail-closed verification and rollback."""
    source = Path(source)
    out_path = Path(out_path)
    ext = source.suffix.lower()
    if ext not in (".stl", ".3mf"):
        raise ValueError(f"Unsupported mesh extension for repair: {ext}")

    before = inspect_mesh_health(source, max_tris_full=0)
    before_bounds = _compute_file_bounds(source)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_path.with_name(out_path.stem + ".repair_tmp" + out_path.suffix)
    steps_applied: list[str] = []

    try:
        if ext == ".stl":
            verts, tris, _, _ = _load_stl_mesh(source, max_tris_full=0)
            r_verts, r_tris, _, steps = _repair_indexed_mesh(verts, tris, None, weld_eps=weld_eps)
            steps_applied.extend(steps)
            _write_binary_stl(tmp_out, r_verts, r_tris)
        else:
            with zipfile.ZipFile(source) as archive, zipfile.ZipFile(
                tmp_out, "w", compression=zipfile.ZIP_DEFLATED
            ) as out:
                for info in archive.infolist():
                    name = info.filename
                    if info.is_dir():
                        out.writestr(info, b"")
                        continue
                    if name.endswith(".model"):
                        raw = archive.read(info)
                        if b"<mesh" in raw and b"<triangle" in raw:
                            def _replace_mesh(match: re.Match) -> bytes:
                                verts, tris, attrs = _parse_mesh_xml_block(match.group(0), include_attrs=True)
                                if not tris:
                                    return match.group(0)
                                r_verts, r_tris, r_attrs, steps = _repair_indexed_mesh(
                                    verts, tris, attrs, weld_eps=weld_eps
                                )
                                for st in steps:
                                    if st not in steps_applied:
                                        steps_applied.append(st)
                                return _serialize_mesh_xml(r_verts, r_tris, r_attrs)

                            repaired_xml = _MESH_BLOCK_RE.sub(_replace_mesh, raw)
                            out.writestr(info, repaired_xml)
                            continue
                    with archive.open(info) as inp, out.open(info, "w", force_zip64=True) as dst:
                        shutil.copyfileobj(inp, dst, 1024 * 1024)

        after = inspect_mesh_health(tmp_out, max_tris_full=0)
        after_bounds = _compute_file_bounds(tmp_out)
        aabb_delta = _bounds_delta(before_bounds, after_bounds)

        # Fail-closed acceptance checks
        rollback_reason = None
        if after["triangles"] <= 0:
            rollback_reason = "repaired mesh has zero triangles"
        elif not math.isfinite(aabb_delta) or aabb_delta > _AABB_TOL_MM:
            rollback_reason = f"AABB changed by {aabb_delta:.4f} mm (exceeds {_AABB_TOL_MM} mm limit)"
        elif after["open_edges"] > before["open_edges"]:
            rollback_reason = f"open_edges worsened ({before['open_edges']} -> {after['open_edges']})"
        elif after["non_manifold_edges"] > before["non_manifold_edges"]:
            rollback_reason = (
                f"non_manifold_edges worsened ({before['non_manifold_edges']} -> {after['non_manifold_edges']})"
            )
        elif _defect_score(after) >= _defect_score(before):
            rollback_reason = (
                f"repair did not reduce defects (score {_defect_score(before)} -> {_defect_score(after)})"
            )

        if rollback_reason is not None:
            tmp_out.unlink(missing_ok=True)
            if out_path.resolve() != source.resolve():
                shutil.copyfile(source, out_path)
            return {
                "applied": False,
                "rolled_back": True,
                "reason": rollback_reason,
                "steps": steps_applied,
                "aabb_delta_mm": round(aabb_delta, 6) if math.isfinite(aabb_delta) else None,
                "before": before,
                "after": after,
            }

        tmp_out.replace(out_path)
        return {
            "applied": True,
            "rolled_back": False,
            "reason": "repaired",
            "steps": steps_applied,
            "aabb_delta_mm": round(aabb_delta, 6),
            "before": before,
            "after": after,
        }
    finally:
        tmp_out.unlink(missing_ok=True)
