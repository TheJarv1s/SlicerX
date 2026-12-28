"""Independent 3MF geometry/placement validation for supported Orca project archives."""
from __future__ import annotations
import hashlib
import math
import posixpath
import re
import struct
import time
import zipfile
from xml.etree import ElementTree as ET
from pathlib import Path

CORE="{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}"
PROD="{http://schemas.microsoft.com/3dmanufacturing/production/2015/06}"
IDENTITY=(1.,0.,0.,0.,1.,0.,0.,0.,1.,0.,0.,0.)
MAX_MODEL_XML=160*1024*1024

class GeometryError(ValueError): pass

def _transform(text):
    if not text:return IDENTITY
    vals=tuple(float(v) for v in text.split())
    if len(vals)!=12 or not all(math.isfinite(v) for v in vals): raise GeometryError("Invalid 3MF transform")
    return vals

def _apply(t,p):
    x,y,z=p
    return (x*t[0]+y*t[3]+z*t[6]+t[9],
            x*t[1]+y*t[4]+z*t[7]+t[10],
            x*t[2]+y*t[5]+z*t[8]+t[11])

def _compose(child,parent):
    columns=[_apply(parent,_apply(child,v)) for v in ((0,0,0),(1,0,0),(0,1,0),(0,0,1))]
    a=columns[0]
    return tuple(columns[i][j]-a[j] for i in (1,2,3) for j in range(3))+a

def _mat3_mul(a,b):
    return tuple(sum(a[3*k+i]*b[3*j+k] for k in range(3)) for j in range(3) for i in range(3))

def _mat3_inv(m):
    a00,a10,a20,a01,a11,a21,a02,a12,a22=m
    c00=a11*a22-a12*a21
    c01=-(a10*a22-a12*a20)
    c02=a10*a21-a11*a20
    det=a00*c00+a01*c01+a02*c02
    if not math.isfinite(det) or abs(det)<=1e-12:
        return None
    c10=-(a01*a22-a02*a21)
    c11=a00*a22-a02*a20
    c12=-(a00*a21-a01*a20)
    c20=a01*a12-a02*a11
    c21=-(a00*a12-a02*a10)
    c22=a00*a11-a01*a10
    inv_det=1.0/det
    return (c00*inv_det,c01*inv_det,c02*inv_det,
            c10*inv_det,c11*inv_det,c12*inv_det,
            c20*inv_det,c21*inv_det,c22*inv_det)

def _is_inplane_z_rotation(q,tol=1e-3):
    if len(q)!=9 or not all(math.isfinite(v) for v in q):
        return False
    if abs(q[2])>tol or abs(q[5])>tol or abs(q[8]-1.0)>tol:
        return False
    if abs(q[6])>tol or abs(q[7])>tol:
        return False
    c0=q[0]*q[0]+q[1]*q[1]
    c1=q[3]*q[3]+q[4]*q[4]
    dot=q[0]*q[3]+q[1]*q[4]
    det2=q[0]*q[4]-q[3]*q[1]
    return (abs(c0-1.0)<=tol and abs(c1-1.0)<=tol
            and abs(dot)<=tol and abs(det2-1.0)<=tol)

def _is_identity_mat3(q,tol=1e-3):
    if len(q)!=9 or not all(math.isfinite(v) for v in q):
        return False
    ident=IDENTITY[:9]
    return all(abs(a-b)<=tol for a,b in zip(q,ident))

def _validate_so3_matrix(m,tol=1e-4):
    """Validate a 9-element column-major SO(3) rotation matrix (R^T R = I, det = +1)."""
    if not isinstance(m,(list,tuple)) or len(m)!=9:
        raise GeometryError("Invalid SO(3) rotation matrix: expected 9 elements")
    try:
        vals=tuple(float(v) for v in m)
    except (TypeError,ValueError) as exc:
        raise GeometryError("Invalid SO(3) rotation matrix: non-numeric entry") from exc
    if not all(math.isfinite(v) for v in vals):
        raise GeometryError("Invalid SO(3) rotation matrix: non-finite entry")
    # Columns c0=(v0,v1,v2), c1=(v3,v4,v5), c2=(v6,v7,v8)
    for col in range(3):
        cx,cy,cz=vals[3*col],vals[3*col+1],vals[3*col+2]
        if abs(cx*cx+cy*cy+cz*cz-1.0)>tol:
            raise GeometryError("Invalid SO(3) rotation matrix: non-unit column")
    for c_a,c_b in ((0,1),(0,2),(1,2)):
        dot=(vals[3*c_a]*vals[3*c_b]
             +vals[3*c_a+1]*vals[3*c_b+1]
             +vals[3*c_a+2]*vals[3*c_b+2])
        if abs(dot)>tol:
            raise GeometryError("Invalid SO(3) rotation matrix: non-orthogonal columns")
    det=_det3(vals)
    if abs(det-1.0)>tol:
        raise GeometryError(f"Invalid SO(3) rotation matrix: det={det:.6f} != +1")
    return vals

def _rotation_to_down(nx:float,ny:float,nz:float)->tuple[float,...]:
    """Build exact column-major R in SO(3) via Rodrigues' formula mapping n -> (0, 0, -1)."""
    mag=math.sqrt(nx*nx+ny*ny+nz*nz)
    if mag<=1e-12:
        raise GeometryError("Degenerate normal vector")
    nx,ny,nz=nx/mag,ny/mag,nz/mag
    # d = (0, 0, -1), c = n . d = -nz, v = n x d = (-ny, nx, 0), s = ||v||
    c=-nz
    s=math.hypot(nx,ny)
    if s<=1e-12:
        if c>0.0:
            return IDENTITY[:9]
        return ROTATIONS["x180"][:9]
    kx=-ny/s
    ky=nx/s
    one_minus_c=1.0-c
    # R = I + s K + (1 - c) K^2 where k = (kx, ky, 0)
    r00=1.0-one_minus_c*ky*ky
    r01=one_minus_c*kx*ky
    r02=nx
    r10=r01
    r11=1.0-one_minus_c*kx*kx
    r12=ny
    r20=-nx
    r21=-ny
    r22=-nz
    # Column-major 9-tuple: (R00, R10, R20, R01, R11, R21, R02, R12, R22)
    return (r00,r10,r20,r01,r11,r21,r02,r12,r22)

def _symmetric_eigenvalues(c00,c11,c22,c01,c02,c12):
    p1=c01*c01+c02*c02+c12*c12
    if p1<=1e-24:
        return tuple(max(0.0,e) for e in sorted((c00,c11,c22)))
    q=(c00+c11+c22)/3.0
    d00,d11,d22=c00-q,c11-q,c22-q
    p2=d00*d00+d11*d11+d22*d22+2.0*p1
    p=math.sqrt(p2/6.0)
    if p<=1e-15:
        v=max(0.0,q)
        return (v,v,v)
    inv_p=1.0/p
    b00,b11,b22=d00*inv_p,d11*inv_p,d22*inv_p
    b01,b02,b12=c01*inv_p,c02*inv_p,c12*inv_p
    det_b=(b00*(b11*b22-b12*b12)
           -b01*(b01*b22-b02*b12)
           +b02*(b01*b12-b02*b11))
    r=max(-1.0,min(1.0,det_b*0.5))
    phi=math.acos(r)/3.0
    e3=q+2.0*p*math.cos(phi)
    e1=q+2.0*p*math.cos(phi+2.0*math.pi/3.0)
    e2=3.0*q-e1-e3
    return tuple(max(0.0,e) for e in sorted((e1,e2,e3)))

def inspect_geometry(path:Path, *, require_on_bed:bool=True):
    try:
        with zipfile.ZipFile(path) as z:
            parsed={}; meshes={}; nodes=0
            def load(name):
                if name in parsed:return parsed[name]
                i=z.getinfo(name)
                if i.file_size>MAX_MODEL_XML: raise GeometryError(f"3MF geometry too large to validate: {name}")
                raw=z.read(i)
                if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper(): raise GeometryError("Invalid model XML")
                root=ET.fromstring(raw)
                if root.get("unit","millimeter")!="millimeter": raise GeometryError("Only millimeter 3MF models supported")
                res=root.find(CORE+"resources")
                if res is None:raise GeometryError("Missing resources")
                objs={o.get("id"):o for o in res.findall(CORE+"object")}
                if len(objs)!=len(res.findall(CORE+"object")): raise GeometryError("Duplicate object ID")
                parsed[name]=(root,objs)
                return parsed[name]
            def mesh_data(name,oid,mesh):
                key=(name,oid)
                if key in meshes:return meshes[key]
                vs=mesh.find(CORE+"vertices");ts=mesh.find(CORE+"triangles")
                if vs is None or ts is None:raise GeometryError("Incomplete mesh")
                vertices=[tuple(float(v.attrib[a]) for a in ("x","y","z")) for v in vs.findall(CORE+"vertex")]
                if not vertices or not all(math.isfinite(a) for v in vertices for a in v):raise GeometryError("Invalid vertices")
                h=hashlib.sha256();count=0
                for tr in ts.findall(CORE+"triangle"):
                    ids=tuple(int(tr.attrib[k]) for k in ("v1","v2","v3"))
                    if any(i<0 or i>=len(vertices) for i in ids):raise GeometryError("Invalid triangle index")
                    # Per-triangle paint attributes must survive orientation/arrangement.
                    paint=tuple(sorted((k,v) for k,v in tr.attrib.items() if k not in ("v1","v2","v3")))
                    h.update(repr((ids,paint)).encode());count+=1
                if count==0:raise GeometryError("Empty mesh")
                # Include local vertex coordinates in signature; rigid placement is external.
                for v in vertices:h.update(repr(v).encode())
                meshes[key]=(vertices,(len(vertices),count,h.hexdigest()))
                return meshes[key]
            def traverse(name,oid,t,stack,bounds,signatures,moment):
                nonlocal nodes
                nodes+=1
                if nodes>5000 or len(stack)>40 or (name,oid) in stack:raise GeometryError("Invalid component graph")
                obj=load(name)[1][oid]
                mesh=obj.find(CORE+"mesh")
                if mesh is not None:
                    vs,sig=mesh_data(name,oid,mesh);signatures.append(sig)
                    for v in vs:
                        xyz=_apply(t,v)
                        for i,q in enumerate(xyz):
                            if not math.isfinite(q):raise GeometryError("Invalid transformed vertex")
                            bounds[i]=min(bounds[i],q);bounds[3+i]=max(bounds[3+i],q)
                        if moment["origin"] is None:
                            moment["origin"]=xyz
                        ox,oy,oz=moment["origin"]
                        dx,dy,dz=xyz[0]-ox,xyz[1]-oy,xyz[2]-oz
                        moment["n"]+=1
                        moment["sx"]+=dx;moment["sy"]+=dy;moment["sz"]+=dz
                        moment["sxx"]+=dx*dx;moment["syy"]+=dy*dy;moment["szz"]+=dz*dz
                        moment["sxy"]+=dx*dy;moment["sxz"]+=dx*dz;moment["syz"]+=dy*dz
                else:
                    cs=obj.find(CORE+"components")
                    if cs is None:raise GeometryError("Object has no mesh or components")
                    for c in cs.findall(CORE+"component"):
                        target=c.get(PROD+"path",name)
                        target=target.lstrip("/") if target.startswith("/") else (name if target==name else posixpath.normpath(posixpath.join(posixpath.dirname(name),target)))
                        if not target.startswith("3D/") or ".." in target.split("/"):raise GeometryError("Unsupported component path")
                        traverse(target,c.attrib["objectid"],_compose(_transform(c.get("transform")),t),stack+[(name,oid)],bounds,signatures,moment)
            name="3D/3dmodel.model"; root,_=load(name); build=root.find(CORE+"build")
            if build is None:raise GeometryError("No build")
            results=[]; signatures=[]
            for item in build.findall(CORE+"item"):
                if item.get("printable","1") not in ("1","true"):continue
                item_t=_transform(item.get("transform"))
                bounds=[float("inf")]*3+[-float("inf")]*3; local=[]
                moment={"n":0,"origin":None,"sx":0.,"sy":0.,"sz":0.,"sxx":0.,"syy":0.,"szz":0.,"sxy":0.,"sxz":0.,"syz":0.}
                traverse(name,item.attrib["objectid"],item_t,[],bounds,local,moment)
                if not local:raise GeometryError("No printable mesh")
                if require_on_bed and bounds[2]<-0.02:raise GeometryError(f"Geometry below bed: z_min={bounds[2]:.4f} mm (would cut material)")
                n=moment["n"]
                mx,my,mz=moment["sx"]/n,moment["sy"]/n,moment["sz"]/n
                c00=moment["sxx"]/n-mx*mx;c11=moment["syy"]/n-my*my;c22=moment["szz"]/n-mz*mz
                c01=moment["sxy"]/n-mx*my;c02=moment["sxz"]/n-mx*mz;c12=moment["syz"]/n-my*mz
                shape_moment=max(0.,c00+c11+c22)
                principal_moments=[round(v,5) for v in _symmetric_eigenvalues(c00,c11,c22,c01,c02,c12)]
                results.append({
                    "bounds_mm":[round(v,5) for v in bounds],
                    "triangles":sum(q[1] for q in local),
                    "shape_moment":round(shape_moment,5),
                    "principal_moments":principal_moments,
                    "linear_transform":[round(v,9) for v in item_t[:9]],
                    "mesh_signatures":sorted(local),
                })
                signatures.extend(local)
            if not results:raise GeometryError("No printable geometry")
            return {"objects":results,"mesh_signatures":sorted(signatures)}
    except GeometryError:raise
    except (OSError,ValueError,TypeError,KeyError,zipfile.BadZipFile,ET.ParseError) as e:
        raise GeometryError(f"Cannot validate candidate geometry: {e}") from e

ORIENTATION_ORDER = ("original", "x90", "x-90", "y90", "y-90", "x180")
CUSTOM_ORIENTATIONS = ("face-1", "face-2")
ROTATIONS = {
    "original": IDENTITY,
    "x90": (1,0,0,0,0,1,0,-1,0,0,0,0),
    "x-90": (1,0,0,0,0,-1,0,1,0,0,0,0),
    "y90": (0,0,-1,0,1,0,1,0,0,0,0,0),
    "y-90": (0,0,1,0,1,0,-1,0,0,0,0,0),
    "x180": (1,0,0,0,-1,0,0,0,-1,0,0,0),
}

COS45_EPS = math.cos(math.radians(45.0)) + 1e-6
BOTTOM_DOT = 0.95
BOTTOM_TOL_MM = 0.3
_COS_CARDINAL_EXCLUDE = math.cos(math.radians(10.0))
_COS_CLUSTER_MERGE = math.cos(math.radians(6.0))
_COS_CLUSTER_SEPARATE = math.cos(math.radians(15.0))
_NON_ORTHO_QUANT = 14
_MAX_NON_ORTHO_FACES = 2
_OBJ_ALIAS = {"time": "fast", "material": "cheap", "waste": "low-waste", "strength": "strong"}
COLOR_SLICE_STEP_MM = 0.4
_VERT_RE = re.compile(rb'x="([^"]+)"\s+y="([^"]+)"\s+z="([^"]+)"')
_TRI_RE = re.compile(rb'v1="(\d+)"\s+v2="(\d+)"\s+v3="(\d+)"')
_PAINT_RE = re.compile(rb'paint_color=["\']([^"\']+)["\']')
_ASCII_VERT_RE = re.compile(
    rb"vertex\s+([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\s+"
    rb"([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\s+"
    rb"([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)"
)


def _decode_paint_color(pc: str) -> str:
    u = pc.strip().upper()
    if u == "4":
        return "ext:1"
    if u == "8":
        return "ext:2"
    if len(u) == 2 and u[1] == "C" and u[0] in "0123456789ABCDEF":
        return f"ext:{int(u[0], 16) + 3}"
    return f"pc:{pc.strip()}"


def _parse_model_settings_extruders(z: zipfile.ZipFile) -> tuple[dict[str, str], dict[tuple[str, str], str]]:
    if "Metadata/model_settings.config" not in z.namelist():
        return {}, {}
    try:
        info = z.getinfo("Metadata/model_settings.config")
        if info.file_size > MAX_MODEL_XML:
            return {}, {}
        raw = z.read(info)
        if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
            return {}, {}
        ms = ET.fromstring(raw)
    except (OSError, KeyError, ET.ParseError, ValueError):
        return {}, {}
    obj_ext: dict[str, str] = {}
    part_ext: dict[tuple[str, str], str] = {}
    for obj in ms.findall("object"):
        oid = obj.get("id")
        if not oid:
            continue
        oe = next((m.get("value") for m in obj.findall("metadata") if m.get("key") == "extruder" and m.get("value")), None)
        if oe is not None:
            obj_ext[oid] = oe
        for part in obj.findall("part"):
            pid = part.get("id")
            if not pid:
                continue
            pe = next((m.get("value") for m in part.findall("metadata") if m.get("key") == "extruder" and m.get("value")), oe)
            if pe is not None:
                part_ext[(oid, pid)] = pe
    return obj_ext, part_ext


def _fallback_ranking(norm_objective: str, elapsed_ms: float) -> dict:
    return {
        "objective": norm_objective,
        "is_multicolor": False,
        "total_triangles": 0,
        "sampled_triangles": 0,
        "elapsed_ms": round(elapsed_ms, 1),
        "recommended_order": list(ORIENTATION_ORDER),
        "custom_rotations": {},
        "orientations": [
            {
                "orientation": name,
                "score": 0.0,
                "bottom_contact_area_mm2": 0.0,
                "overhang_area_ratio": 0.0,
                "z_height_mm": 0.0,
                "footprint_ratio": 0.0,
                "multicolor_slices": 0,
                "multicolor_slice_ratio": 0.0,
            }
            for name in ORIENTATION_ORDER
        ],
    }


def _accumulate_item_triangles(tri_iter, bounds, bottom, overhang, non_ortho_bins=None):
    """Single-pass accumulation for all 6 cardinal orientations on one item.

    Optionally bins non-orthogonal triangle normals (>10 deg from cardinal axes)
    by area in the same pass for external planar support detection.

    tri_iter yields (x0,y0,z0, x1,y1,z1, x2,y2,z2, scale).
    bounds is (xmin, ymin, zmin, xmax, ymax, zmax).
    Returns total_area for this item.
    """
    xmin, ymin, zmin, xmax, ymax, zmax = bounds
    zmin_t = zmin + BOTTOM_TOL_MM
    zmax_t = zmax - BOTTOM_TOL_MM
    ymin_t = ymin + BOTTOM_TOL_MM
    ymax_t = ymax - BOTTOM_TOL_MM
    xmin_t = xmin + BOTTOM_TOL_MM
    xmax_t = xmax - BOTTOM_TOL_MM
    total_area = 0.0
    sqrt = math.sqrt
    cos45 = COS45_EPS
    bdot = BOTTOM_DOT
    cos_excl = _COS_CARDINAL_EXCLUDE
    quant = _NON_ORTHO_QUANT

    for x0, y0, z0, x1, y1, z1, x2, y2, z2, scale in tri_iter:
        ux, uy, uz = x1 - x0, y1 - y0, z1 - z0
        vx, vy, vz = x2 - x0, y2 - y0, z2 - z0
        nx = uy * vz - uz * vy
        ny = uz * vx - ux * vz
        nz = ux * vy - uy * vx
        mag = sqrt(nx * nx + ny * ny + nz * nz)
        if mag <= 1e-12:
            continue
        area = 0.5 * mag * scale
        total_area += area
        inv = 1.0 / mag
        nx *= inv
        ny *= inv
        nz *= inv

        if non_ortho_bins is not None and max(abs(nx), abs(ny), abs(nz)) < cos_excl:
            key = (round(nx * quant), round(ny * quant), round(nz * quant))
            acc = non_ortho_bins.get(key)
            if acc is None:
                non_ortho_bins[key] = [area, area * nx, area * ny, area * nz]
            else:
                acc[0] += area
                acc[1] += area * nx
                acc[2] += area * ny
                acc[3] += area * nz

        # 0: original (down = -Z, bed at zmin)
        if -nz > cos45:
            if -nz > bdot and z0 <= zmin_t and z1 <= zmin_t and z2 <= zmin_t:
                bottom[0] += area
            elif z0 > zmin_t or z1 > zmin_t or z2 > zmin_t:
                overhang[0] += area
        # 5: x180 (down = +Z, bed at zmax)
        elif nz > cos45:
            if nz > bdot and z0 >= zmax_t and z1 >= zmax_t and z2 >= zmax_t:
                bottom[5] += area
            elif z0 < zmax_t or z1 < zmax_t or z2 < zmax_t:
                overhang[5] += area

        # 1: x90 (down = -Y, bed at ymin)
        if -ny > cos45:
            if -ny > bdot and y0 <= ymin_t and y1 <= ymin_t and y2 <= ymin_t:
                bottom[1] += area
            elif y0 > ymin_t or y1 > ymin_t or y2 > ymin_t:
                overhang[1] += area
        # 2: x-90 (down = +Y, bed at ymax)
        elif ny > cos45:
            if ny > bdot and y0 >= ymax_t and y1 >= ymax_t and y2 >= ymax_t:
                bottom[2] += area
            elif y0 < ymax_t or y1 < ymax_t or y2 < ymax_t:
                overhang[2] += area

        # 3: y90 (down = +X, bed at xmax)
        if nx > cos45:
            if nx > bdot and x0 >= xmax_t and x1 >= xmax_t and x2 >= xmax_t:
                bottom[3] += area
            elif x0 < xmax_t or x1 < xmax_t or x2 < xmax_t:
                overhang[3] += area
        # 4: y-90 (down = -X, bed at xmin)
        elif -nx > cos45:
            if -nx > bdot and x0 <= xmin_t and x1 <= xmin_t and x2 <= xmin_t:
                bottom[4] += area
            elif x0 > xmin_t or x1 > xmin_t or x2 > xmin_t:
                overhang[4] += area

    return total_area


def _extract_3mf_leaf_mesh(kind, objs, raw, oid, leaf_budget):
    """Return (vertices, sampled_tris, sampled_paints_or_none, total_tri_count) for a 3MF leaf."""
    if kind == "et":
        obj = objs.get(oid)
        if obj is None:
            raise GeometryError(f"Missing object ID: {oid}")
        mesh = obj.find(CORE + "mesh")
        if mesh is None:
            raise GeometryError(f"Object {oid} has no mesh")
        vs_el = mesh.find(CORE + "vertices")
        ts_el = mesh.find(CORE + "triangles")
        if vs_el is None or ts_el is None:
            raise GeometryError("Incomplete mesh")
        vs = [(float(v.attrib["x"]), float(v.attrib["y"]), float(v.attrib["z"])) for v in vs_el.findall(CORE + "vertex")]
        ts_list = ts_el.findall(CORE + "triangle")
        nt = len(ts_list)
        if not vs or nt == 0:
            raise GeometryError("Empty mesh")
        step = max(1, nt // max(1, leaf_budget))
        sampled = ts_list[::step]
        tris = [(int(tr.attrib["v1"]), int(tr.attrib["v2"]), int(tr.attrib["v3"])) for tr in sampled]
        paints = [tr.attrib.get("paint_color") for tr in sampled]
        if not any(paints):
            paints = None
        return vs, tris, paints, nt

    # Large raw .model file without <components>: fast bytes.find + strided regex
    obj_match = re.search(rb'<object\b[^>]*\bid=["\']' + re.escape(oid.encode()) + rb'["\'][^>]*>', raw)
    if obj_match is None:
        raise GeometryError(f"Missing object ID in model XML: {oid}")
    obj_end = raw.find(b"</object>", obj_match.end())
    if obj_end == -1:
        raise GeometryError(f"Malformed object XML: {oid}")
    obj_slice = raw[obj_match.start():obj_end + len(b"</object>")]

    v_s = obj_slice.find(b"<vertices")
    v_e = obj_slice.find(b"</vertices>", v_s) if v_s != -1 else -1
    t_s = obj_slice.find(b"<triangles", v_e if v_e != -1 else 0)
    t_open_end = obj_slice.find(b">", t_s) if t_s != -1 else -1
    t_e = obj_slice.find(b"</triangles>", t_open_end) if t_open_end != -1 else -1
    if v_s == -1 or v_e == -1 or t_s == -1 or t_open_end == -1 or t_e == -1:
        raise GeometryError("Incomplete mesh in model XML")

    def _et_fallback():
        m_open = re.search(rb"<model\b[^>]*>", raw)
        open_tag = m_open.group(0) if m_open else b'<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
        root = ET.fromstring(open_tag + b"<resources>" + obj_slice + b"</resources></model>")
        obj_el = root.find(CORE + "resources").find(CORE + "object")
        mesh_el = obj_el.find(CORE + "mesh")
        fvs = [(float(v.attrib["x"]), float(v.attrib["y"]), float(v.attrib["z"])) for v in mesh_el.find(CORE + "vertices").findall(CORE + "vertex")]
        fts_list = mesh_el.find(CORE + "triangles").findall(CORE + "triangle")
        fnt = len(fts_list)
        if not fvs or fnt == 0:
            raise GeometryError("Empty mesh")
        fstep = max(1, fnt // max(1, leaf_budget))
        fsampled = fts_list[::fstep]
        ftris = [(int(tr.attrib["v1"]), int(tr.attrib["v2"]), int(tr.attrib["v3"])) for tr in fsampled]
        fpaints = [tr.attrib.get("paint_color") for tr in fsampled]
        if not any(fpaints):
            fpaints = None
        return fvs, ftris, fpaints, fnt

    vs_raw = obj_slice[v_s:v_e]
    ts_raw = obj_slice[t_open_end + 1:t_e]
    vs = [(float(x), float(y), float(z)) for x, y, z in _VERT_RE.findall(vs_raw)]
    if not vs:
        return _et_fallback()

    parts = ts_raw.split(b"<triangle")[1:]
    nt = len(parts)
    if nt == 0:
        raise GeometryError("Empty mesh")
    step = max(1, nt // max(1, leaf_budget))
    sampled_parts = parts[::step]
    sampled_bytes = b"<triangle".join(sampled_parts)
    tris = [(int(a), int(b), int(c)) for a, b, c in _TRI_RE.findall(sampled_bytes)]
    if len(tris) != len(sampled_parts):
        return _et_fallback()
    if b"paint_color" in ts_raw:
        paints = []
        for p in sampled_parts:
            if b"paint_color" in p:
                mp = _PAINT_RE.search(p)
                paints.append(mp.group(1).decode("ascii", "replace") if mp else None)
            else:
                paints.append(None)
        if not any(paints):
            paints = None
    else:
        paints = None
    return vs, tris, paints, nt


def _cluster_non_orthogonal_normals(
    non_ortho_bins: dict[tuple[int, int, int], list[float]],
    total_area: float,
) -> list[tuple[float, float, float]]:
    """Cluster binned non-orthogonal normals and return up to 6 well-separated unit normals."""
    if not non_ortho_bins or total_area <= 1e-12:
        return []
    top_bins = sorted(
        non_ortho_bins.items(),
        key=lambda kv: (-kv[1][0], kv[0]),
    )[:32]
    clusters: list[list[float]] = []
    for _key, (area, sx, sy, sz) in top_bins:
        mag = math.sqrt(sx * sx + sy * sy + sz * sz)
        if mag <= 1e-12:
            continue
        ux, uy, uz = sx / mag, sy / mag, sz / mag
        merged = False
        for cl in clusters:
            if ux * cl[4] + uy * cl[5] + uz * cl[6] >= _COS_CLUSTER_MERGE:
                cl[0] += area
                cl[1] += sx
                cl[2] += sy
                cl[3] += sz
                cm = math.sqrt(cl[1] * cl[1] + cl[2] * cl[2] + cl[3] * cl[3])
                if cm > 1e-12:
                    cl[4], cl[5], cl[6] = cl[1] / cm, cl[2] / cm, cl[3] / cm
                merged = True
                break
        if not merged:
            clusters.append([area, sx, sy, sz, ux, uy, uz])

    clusters.sort(key=lambda c: (-c[0], round(c[4], 6), round(c[5], 6), round(c[6], 6)))
    min_cluster_area = max(25.0, 0.01 * total_area)
    chosen: list[tuple[float, float, float]] = []
    for cl in clusters:
        if cl[0] < min_cluster_area:
            break
        ux, uy, uz = cl[4], cl[5], cl[6]
        if max(abs(ux), abs(uy), abs(uz)) >= _COS_CARDINAL_EXCLUDE:
            continue
        if any(ux * c[0] + uy * c[1] + uz * c[2] >= _COS_CLUSTER_SEPARATE for c in chosen):
            continue
        chosen.append((ux, uy, uz))
        if len(chosen) >= 6:
            break
    return chosen


def _evaluate_non_orthogonal_stl(stl_tris, ux: float, uy: float, uz: float):
    rot9 = _rotation_to_down(ux, uy, uz)
    r00, r10, r20, r01, r11, r21, r02, r12, r22 = rot9
    rxmin = rymin = rzmin = float("inf")
    rxmax = rymax = rzmax = -float("inf")
    for x0, y0, z0, x1, y1, z1, x2, y2, z2, _scale in stl_tris:
        for px, py, pz in ((x0, y0, z0), (x1, y1, z1), (x2, y2, z2)):
            rx = px * r00 + py * r01 + pz * r02
            ry = px * r10 + py * r11 + pz * r12
            rz = px * r20 + py * r21 + pz * r22
            if rx < rxmin: rxmin = rx
            if rx > rxmax: rxmax = rx
            if ry < rymin: rymin = ry
            if ry > rymax: rymax = ry
            if rz < rzmin: rzmin = rz
            if rz > rzmax: rzmax = rz
    xy_area = max(1e-6, rxmax - rxmin) * max(1e-6, rymax - rymin)
    z_height = max(1e-6, rzmax - rzmin)
    zmin_t = rzmin + BOTTOM_TOL_MM
    cand_bottom = 0.0
    cand_overhang = 0.0
    sqrt = math.sqrt
    cos45 = COS45_EPS
    bdot = BOTTOM_DOT
    for x0, y0, z0, x1, y1, z1, x2, y2, z2, scale in stl_tris:
        ex, ey, ez = x1 - x0, y1 - y0, z1 - z0
        fx, fy, fz = x2 - x0, y2 - y0, z2 - z0
        nx = ey * fz - ez * fy
        ny = ez * fx - ex * fz
        nz = ex * fy - ey * fx
        mag = sqrt(nx * nx + ny * ny + nz * nz)
        if mag <= 1e-12:
            continue
        down_dot = (nx * ux + ny * uy + nz * uz) / mag
        if down_dot > cos45:
            area = 0.5 * mag * scale
            rz0 = -(ux * x0 + uy * y0 + uz * z0)
            rz1 = -(ux * x1 + uy * y1 + uz * z1)
            rz2 = -(ux * x2 + uy * y2 + uz * z2)
            if down_dot > bdot and rz0 <= zmin_t and rz1 <= zmin_t and rz2 <= zmin_t:
                cand_bottom += area
            elif rz0 > zmin_t or rz1 > zmin_t or rz2 > zmin_t:
                cand_overhang += area
    return rot9, cand_bottom, cand_overhang, xy_area, z_height, 0, 0.0


def _evaluate_non_orthogonal_3mf(item_data, is_multicolor: bool, ux: float, uy: float, uz: float):
    rot9 = _rotation_to_down(ux, uy, uz)
    r00, r10, r20, r01, r11, r21, r02, r12, r22 = rot9
    xy_area = 0.0
    z_height = 0.0
    item_rzmins = []
    for meshes, _bounds in item_data:
        rxmin = rymin = rzmin = float("inf")
        rxmax = rymax = rzmax = -float("inf")
        for vs, _tris, _scale, _base_cid, _tri_cids in meshes:
            for px, py, pz in vs:
                rx = px * r00 + py * r01 + pz * r02
                ry = px * r10 + py * r11 + pz * r12
                rz = px * r20 + py * r21 + pz * r22
                if rx < rxmin: rxmin = rx
                if rx > rxmax: rxmax = rx
                if ry < rymin: rymin = ry
                if ry > rymax: rymax = ry
                if rz < rzmin: rzmin = rz
                if rz > rzmax: rzmax = rz
        xy_area += max(1e-6, rxmax - rxmin) * max(1e-6, rymax - rymin)
        zh = max(1e-6, rzmax - rzmin)
        if zh > z_height:
            z_height = zh
        item_rzmins.append(rzmin)

    inv_step = 1.0 / COLOR_SLICE_STEP_MM
    n_bins = max(1, int(math.ceil(z_height * inv_step))) if is_multicolor else 0
    mc_bins = [0] * n_bins if is_multicolor else None

    cand_bottom = 0.0
    cand_overhang = 0.0
    sqrt = math.sqrt
    cos45 = COS45_EPS
    bdot = BOTTOM_DOT

    for (meshes, _bounds), rzmin in zip(item_data, item_rzmins):
        zmin_t = rzmin + BOTTOM_TOL_MM
        for vs, tris, scale, base_cid, tri_cids in meshes:
            base_bit = (1 << base_cid) if is_multicolor else 0
            for idx_t, (i0, i1, i2) in enumerate(tris):
                x0, y0, z0 = vs[i0]
                x1, y1, z1 = vs[i1]
                x2, y2, z2 = vs[i2]
                rz0 = -(ux * x0 + uy * y0 + uz * z0)
                rz1 = -(ux * x1 + uy * y1 + uz * z1)
                rz2 = -(ux * x2 + uy * y2 + uz * z2)
                if mc_bins is not None:
                    bit = (1 << tri_cids[idx_t]) if tri_cids is not None else base_bit
                    lz = rz0 if rz0 < rz1 else rz1
                    if rz2 < lz: lz = rz2
                    hz = rz0 if rz0 > rz1 else rz1
                    if rz2 > hz: hz = rz2
                    a = int((lz - rzmin) * inv_step)
                    b = int((hz - rzmin) * inv_step)
                    if a < 0: a = 0
                    if b >= n_bins: b = n_bins - 1
                    for k in range(a, b + 1):
                        mc_bins[k] |= bit
                ex, ey, ez = x1 - x0, y1 - y0, z1 - z0
                fx, fy, fz = x2 - x0, y2 - y0, z2 - z0
                nx = ey * fz - ez * fy
                ny = ez * fx - ex * fz
                nz = ex * fy - ey * fx
                mag = sqrt(nx * nx + ny * ny + nz * nz)
                if mag <= 1e-12:
                    continue
                down_dot = (nx * ux + ny * uy + nz * uz) / mag
                if down_dot > cos45:
                    area = 0.5 * mag * scale
                    if down_dot > bdot and rz0 <= zmin_t and rz1 <= zmin_t and rz2 <= zmin_t:
                        cand_bottom += area
                    elif rz0 > zmin_t or rz1 > zmin_t or rz2 > zmin_t:
                        cand_overhang += area

    mc_slices_val = sum(1 for m in mc_bins if m & (m - 1)) if mc_bins is not None else 0
    mc_ratio_val = (mc_slices_val / max(1, n_bins)) if is_multicolor else 0.0
    return rot9, cand_bottom, cand_overhang, xy_area, z_height, mc_slices_val, mc_ratio_val


def rank_orientations(
    source: Path,
    *,
    objective: str = "balanced",
    max_sample_tris: int = 40000,
    allow_non_orthogonal: bool = True,
) -> dict:
    """Fast deterministic single-pass pre-ranker over the 6 cardinal orientations
    plus up to 2 external non-orthogonal planar support faces (face-1, face-2).

    Uses R^T @ (0, 0, -1) axis equivalence to evaluate bottom contact area,
    overhang area ratio (> 45 deg), Z height, and footprint ratio without
    rotating all vertices 6 times.
    """
    t0 = time.perf_counter()
    source = Path(source)
    norm_obj = _OBJ_ALIAS.get(objective, objective)
    if norm_obj not in ("balanced", "fast", "cheap", "low-waste", "strong"):
        raise ValueError(f"Unknown objective: {objective}")
    if type(max_sample_tris) is not int or max_sample_tris < 1:
        raise ValueError("max_sample_tris must be a positive integer")
    if type(allow_non_orthogonal) is not bool:
        raise ValueError("allow_non_orthogonal must be a boolean")

    ext = source.suffix.lower()
    bottom = [0.0] * 6
    overhang = [0.0] * 6
    xy_areas = [0.0] * 6
    z_heights = [0.0] * 6
    total_area = 0.0
    total_triangles = 0
    sampled_triangles = 0
    is_multicolor = False
    mc_slices = [0] * 6
    mc_ratios = [0.0] * 6
    non_ortho_bins: dict[tuple[int, int, int], list[float]] | None = {} if allow_non_orthogonal else None
    stl_tris = None
    item_data = None

    if ext == ".stl":
        size = source.stat().st_size
        is_binary = False
        count = 0
        if size >= 84:
            with source.open("rb") as f:
                f.seek(80)
                count = struct.unpack("<I", f.read(4))[0]
            if size == 84 + 50 * count:
                is_binary = True
        if is_binary:
            if count == 0:
                return _fallback_ranking(norm_obj, (time.perf_counter() - t0) * 1000.0)
            data = source.read_bytes()
            step = max(1, count // max_sample_tris)
            indices = range(0, count, step)
            unpack = struct.unpack_from
            scale = count / len(indices)
            xmin = ymin = zmin = float("inf")
            xmax = ymax = zmax = -float("inf")
            tris = []
            for idx in indices:
                x0, y0, z0, x1, y1, z1, x2, y2, z2 = unpack("<9f", data, 84 + idx * 50 + 12)
                if not all(math.isfinite(c) for c in (x0, y0, z0, x1, y1, z1, x2, y2, z2)):
                    continue
                if x0 < xmin: xmin = x0
                if x0 > xmax: xmax = x0
                if x1 < xmin: xmin = x1
                if x1 > xmax: xmax = x1
                if x2 < xmin: xmin = x2
                if x2 > xmax: xmax = x2
                if y0 < ymin: ymin = y0
                if y0 > ymax: ymax = y0
                if y1 < ymin: ymin = y1
                if y1 > ymax: ymax = y1
                if y2 < ymin: ymin = y2
                if y2 > ymax: ymax = y2
                if z0 < zmin: zmin = z0
                if z0 > zmax: zmax = z0
                if z1 < zmin: zmin = z1
                if z1 > zmax: zmax = z1
                if z2 < zmin: zmin = z2
                if z2 > zmax: zmax = z2
                tris.append((x0, y0, z0, x1, y1, z1, x2, y2, z2, scale))
            if not tris:
                return _fallback_ranking(norm_obj, (time.perf_counter() - t0) * 1000.0)
            total_triangles = count
            sampled_triangles = len(tris)
            dx, dy, dz = max(1e-6, xmax - xmin), max(1e-6, ymax - ymin), max(1e-6, zmax - zmin)
            total_area = _accumulate_item_triangles(
                tris, (xmin, ymin, zmin, xmax, ymax, zmax), bottom, overhang, non_ortho_bins
            )
            stl_tris = tris
            xy_areas = [dx * dy, dx * dz, dx * dz, dy * dz, dy * dz, dx * dy]
            z_heights = [dz, dy, dy, dx, dx, dz]
        else:
            raw = source.read_bytes()[:MAX_MODEL_XML]
            verts = _ASCII_VERT_RE.findall(raw)
            nt = len(verts) // 3
            if nt == 0:
                return _fallback_ranking(norm_obj, (time.perf_counter() - t0) * 1000.0)
            step = max(1, nt // max_sample_tris)
            indices = range(0, nt, step)
            scale = nt / len(indices)
            xmin = ymin = zmin = float("inf")
            xmax = ymax = zmax = -float("inf")
            tris = []
            for idx in indices:
                b = idx * 3
                x0, y0, z0 = float(verts[b][0]), float(verts[b][1]), float(verts[b][2])
                x1, y1, z1 = float(verts[b + 1][0]), float(verts[b + 1][1]), float(verts[b + 1][2])
                x2, y2, z2 = float(verts[b + 2][0]), float(verts[b + 2][1]), float(verts[b + 2][2])
                if not all(math.isfinite(c) for c in (x0, y0, z0, x1, y1, z1, x2, y2, z2)):
                    continue
                if x0 < xmin: xmin = x0
                if x0 > xmax: xmax = x0
                if x1 < xmin: xmin = x1
                if x1 > xmax: xmax = x1
                if x2 < xmin: xmin = x2
                if x2 > xmax: xmax = x2
                if y0 < ymin: ymin = y0
                if y0 > ymax: ymax = y0
                if y1 < ymin: ymin = y1
                if y1 > ymax: ymax = y1
                if y2 < ymin: ymin = y2
                if y2 > ymax: ymax = y2
                if z0 < zmin: zmin = z0
                if z0 > zmax: zmax = z0
                if z1 < zmin: zmin = z1
                if z1 > zmax: zmax = z1
                if z2 < zmin: zmin = z2
                if z2 > zmax: zmax = z2
                tris.append((x0, y0, z0, x1, y1, z1, x2, y2, z2, scale))
            if not tris:
                return _fallback_ranking(norm_obj, (time.perf_counter() - t0) * 1000.0)
            total_triangles = nt
            sampled_triangles = len(tris)
            dx, dy, dz = max(1e-6, xmax - xmin), max(1e-6, ymax - ymin), max(1e-6, zmax - zmin)
            total_area = _accumulate_item_triangles(
                tris, (xmin, ymin, zmin, xmax, ymax, zmax), bottom, overhang, non_ortho_bins
            )
            stl_tris = tris
            xy_areas = [dx * dy, dx * dz, dx * dz, dy * dz, dy * dz, dx * dy]
            z_heights = [dz, dy, dy, dx, dx, dz]
    elif ext == ".3mf":
        with zipfile.ZipFile(source) as z:
            parsed_headers = {}
            nodes = 0

            def get_model(name):
                if name in parsed_headers:
                    return parsed_headers[name]
                info = z.getinfo(name)
                if info.file_size > MAX_MODEL_XML:
                    raise GeometryError(f"3MF geometry too large to validate: {name}")
                raw = z.read(info)
                if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
                    raise GeometryError("Invalid model XML")
                if len(raw) < 2_000_000 or b"<components" in raw:
                    r = ET.fromstring(raw)
                    if r.get("unit", "millimeter") != "millimeter":
                        raise GeometryError("Only millimeter 3MF models supported")
                    res = r.find(CORE + "resources")
                    if res is None:
                        raise GeometryError("Missing resources")
                    objs = {o.get("id"): o for o in res.findall(CORE + "object")}
                    if len(objs) != len(res.findall(CORE + "object")):
                        raise GeometryError("Duplicate object ID")
                    parsed_headers[name] = ("et", objs, raw, r)
                else:
                    parsed_headers[name] = ("raw", None, raw, None)
                return parsed_headers[name]

            obj_ext, part_ext = _parse_model_settings_extruders(z)
            color_to_id: dict[str, int] = {}

            def walk(name, oid, t, stack, leaves, root_oid, base_ext):
                nonlocal nodes
                nodes += 1
                if nodes > 5000 or len(stack) > 40 or (name, oid) in stack:
                    raise GeometryError("Invalid component graph")
                kind, objs, _raw, _r = get_model(name)
                if kind == "et":
                    obj = objs[oid]
                    cs = obj.find(CORE + "components")
                    if cs is not None:
                        for c in cs.findall(CORE + "component"):
                            target = c.get(PROD + "path", name)
                            target = (
                                target.lstrip("/")
                                if target.startswith("/")
                                else (name if target == name else posixpath.normpath(posixpath.join(posixpath.dirname(name), target)))
                            )
                            if not target.startswith("3D/") or ".." in target.split("/"):
                                raise GeometryError("Unsupported component path")
                            c_oid = c.attrib["objectid"]
                            comp_ext = part_ext.get((root_oid, c_oid), base_ext)
                            walk(target, c_oid, _compose(_transform(c.get("transform")), t), stack + [(name, oid)], leaves, root_oid, comp_ext)
                        return
                leaves.append((name, oid, t, base_ext))

            _, _, _, root = get_model("3D/3dmodel.model")
            build = root.find(CORE + "build")
            if build is None:
                raise GeometryError("No build")
            items = [it for it in build.findall(CORE + "item") if it.get("printable", "1") in ("1", "true")]
            if not items:
                return _fallback_ranking(norm_obj, (time.perf_counter() - t0) * 1000.0)

            item_leaves = []
            for it in items:
                root_oid = it.attrib["objectid"]
                base_ext = obj_ext.get(root_oid, "1")
                leaves = []
                walk("3D/3dmodel.model", root_oid, _transform(it.get("transform")), [], leaves, root_oid, base_ext)
                item_leaves.append(leaves)

            total_leaf_count = max(1, sum(len(ls) for ls in item_leaves))
            leaf_budget = max(1, max_sample_tris // total_leaf_count)

            item_data = []
            for leaves in item_leaves:
                meshes = []
                xmin = ymin = zmin = float("inf")
                xmax = ymax = zmax = -float("inf")
                for name, oid, t, leaf_ext in leaves:
                    kind, objs, raw, _r = get_model(name)
                    vs, tris, paints, nt = _extract_3mf_leaf_mesh(kind, objs, raw, oid, leaf_budget)
                    if t != IDENTITY:
                        t00, t01, t02, t10, t11, t12, t20, t21, t22, tx, ty, tz = t
                        vs = [
                            (x * t00 + y * t10 + z * t20 + tx,
                             x * t01 + y * t11 + z * t21 + ty,
                             x * t02 + y * t12 + z * t22 + tz)
                            for x, y, z in vs
                        ]
                    for x, y, z in vs:
                        if x < xmin: xmin = x
                        if x > xmax: xmax = x
                        if y < ymin: ymin = y
                        if y > ymax: ymax = y
                        if z < zmin: zmin = z
                        if z > zmax: zmax = z
                    total_triangles += nt
                    sampled_triangles += len(tris)
                    base_cid = color_to_id.setdefault(f"ext:{leaf_ext}", len(color_to_id))
                    if paints is not None:
                        tri_cids = [
                            color_to_id.setdefault(_decode_paint_color(pc), len(color_to_id)) if pc else base_cid
                            for pc in paints
                        ]
                    else:
                        tri_cids = None
                    meshes.append((vs, tris, nt / max(1, len(tris)), base_cid, tri_cids))

                if not meshes or not all(math.isfinite(v) for v in (xmin, ymin, zmin, xmax, ymax, zmax)):
                    continue
                dx, dy, dz = max(1e-6, xmax - xmin), max(1e-6, ymax - ymin), max(1e-6, zmax - zmin)
                item_xy = (dx * dy, dx * dz, dx * dz, dy * dz, dy * dz, dx * dy)
                item_zh = (dz, dy, dy, dx, dx, dz)
                for i in range(6):
                    xy_areas[i] += item_xy[i]
                    if item_zh[i] > z_heights[i]:
                        z_heights[i] = item_zh[i]
                item_data.append((meshes, (xmin, ymin, zmin, xmax, ymax, zmax)))

            is_multicolor = len(color_to_id) >= 2
            bx = by = bz = None
            nx = ny = nz = 0
            inv_step = 1.0 / COLOR_SLICE_STEP_MM
            if is_multicolor and item_data:
                nx = max(1, int(math.ceil(z_heights[3] * inv_step)))
                ny = max(1, int(math.ceil(z_heights[1] * inv_step)))
                nz = max(1, int(math.ceil(z_heights[0] * inv_step)))
                bx = [0] * nx
                by = [0] * ny
                bz = [0] * nz

            for meshes, bounds in item_data:
                xmin, ymin, zmin = bounds[0], bounds[1], bounds[2]

                def _gen():
                    for vs, tris, scale, base_cid, tri_cids in meshes:
                        if is_multicolor:
                            base_bit = 1 << base_cid
                            for idx_t, (i0, i1, i2) in enumerate(tris):
                                x0, y0, z0 = vs[i0]
                                x1, y1, z1 = vs[i1]
                                x2, y2, z2 = vs[i2]
                                bit = (1 << tri_cids[idx_t]) if tri_cids is not None else base_bit
                                lx = x0 if x0 < x1 else x1
                                if x2 < lx: lx = x2
                                hx = x0 if x0 > x1 else x1
                                if x2 > hx: hx = x2
                                a = int((lx - xmin) * inv_step)
                                b = int((hx - xmin) * inv_step)
                                if a < 0: a = 0
                                if b >= nx: b = nx - 1
                                for k in range(a, b + 1):
                                    bx[k] |= bit
                                ly = y0 if y0 < y1 else y1
                                if y2 < ly: ly = y2
                                hy = y0 if y0 > y1 else y1
                                if y2 > hy: hy = y2
                                a = int((ly - ymin) * inv_step)
                                b = int((hy - ymin) * inv_step)
                                if a < 0: a = 0
                                if b >= ny: b = ny - 1
                                for k in range(a, b + 1):
                                    by[k] |= bit
                                lz = z0 if z0 < z1 else z1
                                if z2 < lz: lz = z2
                                hz = z0 if z0 > z1 else z1
                                if z2 > hz: hz = z2
                                a = int((lz - zmin) * inv_step)
                                b = int((hz - zmin) * inv_step)
                                if a < 0: a = 0
                                if b >= nz: b = nz - 1
                                for k in range(a, b + 1):
                                    bz[k] |= bit
                                yield (x0, y0, z0, x1, y1, z1, x2, y2, z2, scale)
                        else:
                            for i0, i1, i2 in tris:
                                x0, y0, z0 = vs[i0]
                                x1, y1, z1 = vs[i1]
                                x2, y2, z2 = vs[i2]
                                yield (x0, y0, z0, x1, y1, z1, x2, y2, z2, scale)

                total_area += _accumulate_item_triangles(_gen(), bounds, bottom, overhang, non_ortho_bins)

            if is_multicolor and bx is not None:
                mc_x = sum(1 for m in bx if m & (m - 1))
                mc_y = sum(1 for m in by if m & (m - 1))
                mc_z = sum(1 for m in bz if m & (m - 1))
                mc_slices = [mc_z, mc_y, mc_y, mc_x, mc_x, mc_z]
                axis_bins = [nz, ny, ny, nx, nx, nz]
                mc_ratios = [mc_slices[i] / max(1, axis_bins[i]) for i in range(6)]
    else:
        raise ValueError("Unsupported input extension")

    if total_triangles == 0 or total_area <= 1e-12:
        return _fallback_ranking(norm_obj, (time.perf_counter() - t0) * 1000.0)

    if is_multicolor:
        if norm_obj == "low-waste":
            w_contact, w_fp, w_ov, w_z, w_mc = 0.15, 0.05, 0.20, 0.10, 0.50
        elif norm_obj == "strong":
            w_contact, w_fp, w_ov, w_z, w_mc = 0.20, 0.15, 0.15, 0.40, 0.10
        elif norm_obj == "fast":
            w_contact, w_fp, w_ov, w_z, w_mc = 0.20, 0.10, 0.30, 0.20, 0.20
        else:
            w_contact, w_fp, w_ov, w_z, w_mc = 0.25, 0.15, 0.25, 0.10, 0.25
    else:
        w_mc = 0.0
        if norm_obj == "low-waste":
            w_contact, w_fp, w_ov, w_z = 0.15, 0.10, 0.25, 0.50
        elif norm_obj == "strong":
            w_contact, w_fp, w_ov, w_z = 0.25, 0.15, 0.15, 0.45
        elif norm_obj == "fast":
            w_contact, w_fp, w_ov, w_z = 0.25, 0.15, 0.35, 0.25
        else:
            w_contact, w_fp, w_ov, w_z = 0.30, 0.20, 0.35, 0.15

    def _compute_score(b_val, xy_val, ov_val, z_val, mc_val, max_b, min_z_v, min_mc_v, max_mc_v):
        contact_norm = (b_val / max_b) if max_b > 1e-9 else 0.0
        fp_ratio = min(1.0, b_val / max(1e-6, xy_val))
        ov_ratio = ov_val / max(1e-6, total_area)
        z_eff = min_z_v / max(1e-6, z_val)
        sc = (
            w_contact * contact_norm
            + w_fp * fp_ratio
            + w_ov * (1.0 - min(1.0, ov_ratio * 2.0))
            + w_z * z_eff
        )
        if is_multicolor:
            mc_eff = 1.0 if max_mc_v == 0 else (min_mc_v + 1.0) / (mc_val + 1.0)
            sc += w_mc * mc_eff
        return sc, fp_ratio, ov_ratio

    # Evaluate external non-orthogonal planar support faces (up to 2: face-1, face-2)
    accepted_custom = []
    if allow_non_orthogonal and non_ortho_bins:
        cand_normals = _cluster_non_orthogonal_normals(non_ortho_bins, total_area)
        if cand_normals:
            card_max_b = max(bottom)
            card_min_z = min(z_heights) if min(z_heights) > 1e-9 else 1.0
            card_min_mc = min(mc_slices) if is_multicolor else 0
            card_max_mc = max(mc_slices) if is_multicolor else 0
            card_scores = sorted(
                (
                    _compute_score(
                        bottom[i], xy_areas[i], overhang[i], z_heights[i], mc_slices[i],
                        card_max_b, card_min_z, card_min_mc, card_max_mc,
                    )[0]
                    for i in range(6)
                ),
                reverse=True,
            )
            second_best_card = card_scores[1] if len(card_scores) > 1 else card_scores[0]
            for ux, uy, uz in cand_normals:
                if ext == ".stl" and stl_tris is not None:
                    ev = _evaluate_non_orthogonal_stl(stl_tris, ux, uy, uz)
                elif ext == ".3mf" and item_data:
                    ev = _evaluate_non_orthogonal_3mf(item_data, is_multicolor, ux, uy, uz)
                else:
                    continue
                rot9, cb, cov, cxy, cz, cmc, cmcr = ev
                # Strict external planar support & anti-noise gates
                if cb < 25.0 or cb < 0.01 * total_area:
                    continue
                ref_max_b = max(card_max_b, cb)
                if cb < 0.05 * ref_max_b:
                    continue
                t_max_b = ref_max_b
                t_min_z = min(card_min_z, cz) if cz > 1e-9 else card_min_z
                t_min_mc = min(card_min_mc, cmc) if is_multicolor else 0
                t_max_mc = max(card_max_mc, cmc) if is_multicolor else 0
                t_score, _, _ = _compute_score(cb, cxy, cov, cz, cmc, t_max_b, t_min_z, t_min_mc, t_max_mc)
                is_major_face = (
                    (cb >= 100.0 and cb > 1.25 * bottom[0])
                    or (cb >= 0.25 * ref_max_b)
                    or (t_score > second_best_card)
                )
                if not is_major_face:
                    continue
                accepted_custom.append((t_score, cb, (ux, uy, uz), rot9, cov, cxy, cz, cmc, cmcr))

            accepted_custom.sort(
                key=lambda item: (-round(item[0], 6), -round(item[1], 4), tuple(round(v, 6) for v in item[2]))
            )
            accepted_custom = accepted_custom[:_MAX_NON_ORTHO_FACES]

    all_names = list(ORIENTATION_ORDER)
    all_bottom = list(bottom)
    all_overhang = list(overhang)
    all_xy = list(xy_areas)
    all_z = list(z_heights)
    all_mc = list(mc_slices)
    all_mcr = list(mc_ratios)
    custom_rotations: dict[str, list[float]] = {}
    custom_normals: dict[str, list[float]] = {}

    for idx_c, (_ts, cb, normal_v, rot9, cov, cxy, cz, cmc, cmcr) in enumerate(accepted_custom):
        cname = CUSTOM_ORIENTATIONS[idx_c]
        all_names.append(cname)
        all_bottom.append(cb)
        all_overhang.append(cov)
        all_xy.append(cxy)
        all_z.append(cz)
        all_mc.append(cmc)
        all_mcr.append(cmcr)
        custom_rotations[cname] = [round(v, 12) for v in rot9]
        custom_normals[cname] = [round(v, 6) for v in normal_v]

    max_bottom = max(all_bottom)
    min_z = min(all_z) if min(all_z) > 1e-9 else 1.0
    min_mc = min(all_mc) if is_multicolor else 0
    max_mc = max(all_mc) if is_multicolor else 0

    entries = []
    for i, name in enumerate(all_names):
        score, fp_ratio, ov_ratio = _compute_score(
            all_bottom[i], all_xy[i], all_overhang[i], all_z[i], all_mc[i],
            max_bottom, min_z, min_mc, max_mc,
        )
        entry = {
            "orientation": name,
            "score": round(score, 4),
            "bottom_contact_area_mm2": round(all_bottom[i], 2),
            "overhang_area_ratio": round(ov_ratio, 4),
            "z_height_mm": round(all_z[i], 2),
            "footprint_ratio": round(fp_ratio, 4),
            "multicolor_slices": all_mc[i],
            "multicolor_slice_ratio": round(all_mcr[i], 4),
        }
        if name in custom_normals:
            entry["normal"] = custom_normals[name]
        entries.append(entry)

    order_idx = {n: i for i, n in enumerate(all_names)}
    entries.sort(key=lambda e: (-round(e["score"], 6), order_idx[e["orientation"]]))
    recommended_order = ["original", *(e["orientation"] for e in entries if e["orientation"] != "original")]
    return {
        "objective": norm_obj,
        "is_multicolor": is_multicolor,
        "total_triangles": total_triangles,
        "sampled_triangles": sampled_triangles,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        "recommended_order": recommended_order,
        "custom_rotations": custom_rotations,
        "orientations": entries,
    }

def _compute_item_bounds(z, root, items, selected_indices):
    """Compute world-space AABBs for selected build items (vertices only)."""
    if root.find(CORE+"resources") is None:
        return {}
    parsed={}
    verts_cache={}
    nodes=0
    def load(name):
        if name in parsed:return parsed[name]
        info=z.getinfo(name)
        if info.file_size>MAX_MODEL_XML: raise GeometryError(f"3MF geometry too large to validate: {name}")
        raw=z.read(info)
        if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper(): raise GeometryError("Invalid model XML")
        r=ET.fromstring(raw)
        if r.get("unit","millimeter")!="millimeter": raise GeometryError("Only millimeter 3MF models supported")
        res=r.find(CORE+"resources")
        if res is None:raise GeometryError("Missing resources")
        objs={o.get("id"):o for o in res.findall(CORE+"object")}
        if len(objs)!=len(res.findall(CORE+"object")): raise GeometryError("Duplicate object ID")
        parsed[name]=objs
        return objs
    def get_verts(name,oid,mesh):
        key=(name,oid)
        if key in verts_cache:return verts_cache[key]
        vs=mesh.find(CORE+"vertices")
        if vs is None:raise GeometryError("Incomplete mesh")
        vertices=[tuple(float(v.attrib[a]) for a in ("x","y","z")) for v in vs.findall(CORE+"vertex")]
        if not vertices or not all(math.isfinite(a) for v in vertices for a in v):raise GeometryError("Invalid vertices")
        verts_cache[key]=vertices
        return vertices
    def traverse(name,oid,t,stack,bounds):
        nonlocal nodes
        nodes+=1
        if nodes>5000 or len(stack)>40 or (name,oid) in stack:raise GeometryError("Invalid component graph")
        obj=load(name)[oid]
        mesh=obj.find(CORE+"mesh")
        if mesh is not None:
            for v in get_verts(name,oid,mesh):
                xyz=_apply(t,v)
                for i,q in enumerate(xyz):
                    if not math.isfinite(q):raise GeometryError("Invalid transformed vertex")
                    if q<bounds[i]:bounds[i]=q
                    if q>bounds[3+i]:bounds[3+i]=q
        else:
            cs=obj.find(CORE+"components")
            if cs is None:raise GeometryError("Object has no mesh or components")
            for c in cs.findall(CORE+"component"):
                target=c.get(PROD+"path",name)
                target=target.lstrip("/") if target.startswith("/") else (name if target==name else posixpath.normpath(posixpath.join(posixpath.dirname(name),target)))
                if not target.startswith("3D/") or ".." in target.split("/"):raise GeometryError("Unsupported component path")
                traverse(target,c.attrib["objectid"],_compose(_transform(c.get("transform")),t),stack+[(name,oid)],bounds)
    result={}
    for idx in selected_indices:
        item=items[idx]
        bounds=[float("inf")]*3+[-float("inf")]*3
        traverse("3D/3dmodel.model",item.attrib["objectid"],_transform(item.get("transform")),[],bounds)
        if all(math.isfinite(v) for v in bounds):
            result[idx]=tuple(bounds)
    return result

def _compute_rotated_item_bounds(z, root, items, selected_indices, rot):
    """Compute exact (orig_bounds, rot_bounds) over actual mesh vertices for arbitrary SO(3) rotation."""
    if root.find(CORE+"resources") is None:
        return {}
    parsed={}
    verts_cache={}
    nodes=0
    def load(name):
        if name in parsed:return parsed[name]
        info=z.getinfo(name)
        if info.file_size>MAX_MODEL_XML: raise GeometryError(f"3MF geometry too large to validate: {name}")
        raw=z.read(info)
        if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper(): raise GeometryError("Invalid model XML")
        r=ET.fromstring(raw)
        if r.get("unit","millimeter")!="millimeter": raise GeometryError("Only millimeter 3MF models supported")
        res=r.find(CORE+"resources")
        if res is None:raise GeometryError("Missing resources")
        objs={o.get("id"):o for o in res.findall(CORE+"object")}
        if len(objs)!=len(res.findall(CORE+"object")): raise GeometryError("Duplicate object ID")
        parsed[name]=objs
        return objs
    def get_verts(name,oid,mesh):
        key=(name,oid)
        if key in verts_cache:return verts_cache[key]
        vs=mesh.find(CORE+"vertices")
        if vs is None:raise GeometryError("Incomplete mesh")
        vertices=[tuple(float(v.attrib[a]) for a in ("x","y","z")) for v in vs.findall(CORE+"vertex")]
        if not vertices or not all(math.isfinite(a) for v in vertices for a in v):raise GeometryError("Invalid vertices")
        verts_cache[key]=vertices
        return vertices
    def traverse(name,oid,t,stack,obounds,rbounds):
        nonlocal nodes
        nodes+=1
        if nodes>5000 or len(stack)>40 or (name,oid) in stack:raise GeometryError("Invalid component graph")
        obj=load(name)[oid]
        mesh=obj.find(CORE+"mesh")
        if mesh is not None:
            for v in get_verts(name,oid,mesh):
                xyz=_apply(t,v)
                rxyz=_apply(rot,xyz)
                for i in range(3):
                    q=xyz[i]; rq=rxyz[i]
                    if not math.isfinite(q) or not math.isfinite(rq):raise GeometryError("Invalid transformed vertex")
                    if q<obounds[i]:obounds[i]=q
                    if q>obounds[3+i]:obounds[3+i]=q
                    if rq<rbounds[i]:rbounds[i]=rq
                    if rq>rbounds[3+i]:rbounds[3+i]=rq
        else:
            cs=obj.find(CORE+"components")
            if cs is None:raise GeometryError("Object has no mesh or components")
            for c in cs.findall(CORE+"component"):
                target=c.get(PROD+"path",name)
                target=target.lstrip("/") if target.startswith("/") else (name if target==name else posixpath.normpath(posixpath.join(posixpath.dirname(name),target)))
                if not target.startswith("3D/") or ".." in target.split("/"):raise GeometryError("Unsupported component path")
                traverse(target,c.attrib["objectid"],_compose(_transform(c.get("transform")),t),stack+[(name,oid)],obounds,rbounds)
    result={}
    for idx in selected_indices:
        item=items[idx]
        obounds=[float("inf")]*3+[-float("inf")]*3
        rbounds=[float("inf")]*3+[-float("inf")]*3
        traverse("3D/3dmodel.model",item.attrib["objectid"],_transform(item.get("transform")),[],obounds,rbounds)
        if all(math.isfinite(v) for v in obounds) and all(math.isfinite(v) for v in rbounds):
            result[idx]=(tuple(obounds),tuple(rbounds))
    return result

def rotate_project(
    source:Path,
    destination:Path,
    orientation:str,
    item_index:int|None=None,
    *,
    item_bounds:list[list[float]]|None=None,
    custom_rotations:dict[str,list[float]|tuple[float,...]]|None=None,
):
    """Change only the build-instance transforms, never child volume transforms.

    Rotate each selected item in place around its XY center and ground it to
    z_min = 0.0 so OrcaSlicer never imports an item entirely below the bed.
    For non-orthogonal SO(3) rotations, exact z_min and XY bounds are computed
    from the actual transformed mesh vertices rather than AABB corners.
    Preserve the original XML formatting and namespaces, including extension
    declarations. The Orca CLI will arrange and re-slice this copy.
    """
    import re
    if orientation in ROTATIONS:
        rot=ROTATIONS[orientation]
        is_custom=False
    elif custom_rotations and orientation in custom_rotations:
        rot=_validate_so3_matrix(custom_rotations[orientation])+(0.0,0.0,0.0)
        is_custom=True
    else:
        raise GeometryError("Unsupported rigid project rotation")
    with zipfile.ZipFile(source) as z, zipfile.ZipFile(destination,"x",compression=zipfile.ZIP_DEFLATED) as out:
        for i in z.infolist():
            if i.filename=="3D/3dmodel.model":
                if i.file_size>MAX_MODEL_XML:raise GeometryError("Model XML too large")
                raw=z.read(i);root=ET.fromstring(raw);build=root.find(CORE+"build")
                if build is None:raise GeometryError("No build")
                items=build.findall(CORE+"item");s=raw.decode("utf-8-sig")
                bounds=re.search(r"(<(?:[\w-]+:)?build\b[^>]*>)(.*?)(</(?:[\w-]+:)?build\s*>)",s,re.S)
                if not bounds or not items:raise GeometryError("Unsupported build XML")
                printable=[idx for idx,it in enumerate(items) if it.get("printable","1") in ("1","true")]
                if item_index is not None and not 0<=item_index<len(printable):raise GeometryError("Invalid printable item index")
                selected=set(printable if item_index is None else [printable[item_index]])
                if is_custom:
                    rot_bounds_by_item_idx=_compute_rotated_item_bounds(z,root,items,selected,rot)
                    bounds_by_item_idx={}
                else:
                    rot_bounds_by_item_idx={}
                    if item_bounds is not None and len(item_bounds)==len(printable):
                        bounds_by_item_idx={printable[k]:tuple(item_bounds[k]) for k in range(len(printable)) if printable[k] in selected}
                    else:
                        bounds_by_item_idx=_compute_item_bounds(z,root,items,selected)
                i_tag=-1
                def replace(m):
                    nonlocal i_tag
                    i_tag+=1
                    tag=m.group(0)
                    if i_tag not in selected:return tag
                    tm=re.search(r'\btransform\s*=\s*(["\'])(.*?)\1',tag,re.S)
                    t_orig=_transform(tm[2] if tm else None)
                    t_rot=_compose(t_orig,rot)
                    if is_custom and i_tag in rot_bounds_by_item_idx:
                        (xmin,ymin,_zmin,xmax,ymax,_zmax),(rxmin,rymin,rzmin,rxmax,rymax,_rzmax)=rot_bounds_by_item_idx[i_tag]
                        dx=(xmin+xmax)*0.5-(rxmin+rxmax)*0.5
                        dy=(ymin+ymax)*0.5-(rymin+rymax)*0.5
                        dz=-rzmin
                        t=t_rot[:9]+(t_rot[9]+dx,t_rot[10]+dy,t_rot[11]+dz)
                    elif i_tag in bounds_by_item_idx:
                        xmin,ymin,zmin,xmax,ymax,zmax=bounds_by_item_idx[i_tag]
                        corners=[_apply(rot,(x,y,z_v)) for x in (xmin,xmax) for y in (ymin,ymax) for z_v in (zmin,zmax)]
                        rxmin=min(c[0] for c in corners);rxmax=max(c[0] for c in corners)
                        rymin=min(c[1] for c in corners);rymax=max(c[1] for c in corners)
                        rzmin=min(c[2] for c in corners)
                        dx=(xmin+xmax)*0.5-(rxmin+rxmax)*0.5
                        dy=(ymin+ymax)*0.5-(rymin+rymax)*0.5
                        dz=-rzmin
                        t=t_rot[:9]+(t_rot[9]+dx,t_rot[10]+dy,t_rot[11]+dz)
                    else:
                        t=t_rot[:9]+t_orig[9:]
                    value=" ".join(format(v,".15g") for v in t)
                    if tm:return tag[:tm.start()]+f'transform="{value}"'+tag[tm.end():]
                    return tag[:-2]+f' transform="{value}"/>' if tag.endswith("/>") else tag[:-1]+f' transform="{value}">'
                inner,n=re.subn(r'<(?:[\w-]+:)?item\b[^>]*>',replace,bounds[2])
                if n!=len(items):raise GeometryError("Build item count mismatch")
                result=(s[:bounds.start(2)]+inner+s[bounds.end(2):]).encode("utf-8")
                parsed=ET.fromstring(result).find(CORE+"build")
                if len(parsed.findall(CORE+"item"))!=len(items):raise GeometryError("Rotated build could not be verified")
                out.writestr(i,result)
            else:
                # The slice engine creates fresh G-code; avoid carrying a stale cache.
                if i.filename == "Metadata/slice_info.config":
                    continue
                if re.fullmatch(r"Metadata/plate_\d+\.gcode(?:\.md5)?",i.filename) or re.fullmatch(r"Metadata/plate_\d+\.statistics\.json",i.filename):
                    continue
                with z.open(i) as r,out.open(i,'w') as w:
                    import shutil
                    shutil.copyfileobj(r,w,1024*1024)

def expected_dimensions(geometry,orientation):
    permutation=(0,2,1) if orientation in ("x90","x-90") else (2,1,0) if orientation in ("y90","y-90") else (0,1,2)
    return sorted(tuple(round(o["bounds_mm"][3+i]-o["bounds_mm"][i],3) for i in permutation) for o in geometry["objects"])

def _has_perfect_matching(adj,n):
    match_r=[-1]*n
    def dfs(u,seen):
        for v in adj[u]:
            if seen[v]:continue
            seen[v]=True
            if match_r[v]==-1 or dfs(match_r[v],seen):
                match_r[v]=u
                return True
        return False
    for u in range(n):
        if not dfs(u,[False]*n):
            return False
    return True

def _det3(m):
    a00,a10,a20,a01,a11,a21,a02,a12,a22=m
    return (a00*(a11*a22-a12*a21)
            -a01*(a10*a22-a12*a20)
            +a02*(a10*a21-a11*a20))

def same_item_dimensions(
    base,
    candidate,
    orientations,
    *,
    allow_inplane_rotation:bool=False,
    custom_rotations:dict[str,list[float]|tuple[float,...]]|None=None,
):
    base_objs=base["objects"];cand_objs=candidate["objects"]
    n=len(base_objs)
    if n!=len(cand_objs) or len(orientations)!=n:
        return False
    # Never accept reflections when linear transforms are available.
    if all("linear_transform" in o for o in base_objs) and all("linear_transform" in o for o in cand_objs):
        if sorted(_det3(o["linear_transform"])>=0 for o in base_objs)!=sorted(_det3(o["linear_transform"])>=0 for o in cand_objs):
            return False
    all_cardinal=all(orient in ROTATIONS for orient in orientations)
    if all_cardinal:
        exp=[]
        for o,orient in zip(base_objs,orientations):
            perm=(0,2,1) if orient in ("x90","x-90") else (2,1,0) if orient in ("y90","y-90") else (0,1,2)
            exp.append(tuple(round(o["bounds_mm"][3+i]-o["bounds_mm"][i],3) for i in perm))
        act=[tuple(round(o["bounds_mm"][3+i]-o["bounds_mm"][i],3) for i in range(3)) for o in cand_objs]
        if all(abs(x-y)<=0.05 for p,q in zip(sorted(exp),sorted(act)) for x,y in zip(p,q)):
            return True
        if not allow_inplane_rotation:
            return False
    def matches(r_obj,c_obj,orient):
        r_lin=r_obj.get("linear_transform");c_lin=c_obj.get("linear_transform")
        if not isinstance(r_lin,(list,tuple)) or not isinstance(c_lin,(list,tuple)) or len(r_lin)!=9 or len(c_lin)!=9:
            return False
        if r_obj["triangles"]!=c_obj["triangles"]:
            return False
        if not math.isclose(float(r_obj["shape_moment"]),float(c_obj["shape_moment"]),rel_tol=1e-5,abs_tol=0.005):
            return False
        r_pm=r_obj.get("principal_moments");c_pm=c_obj.get("principal_moments")
        if r_pm is not None and c_pm is not None:
            if len(r_pm)!=3 or len(c_pm)!=3 or not all(math.isclose(p,q,rel_tol=1e-4,abs_tol=0.01) for p,q in zip(r_pm,c_pm)):
                return False
        if orient in ROTATIONS:
            z_axis=1 if orient in ("x90","x-90") else 0 if orient in ("y90","y-90") else 2
            if abs((r_obj["bounds_mm"][3+z_axis]-r_obj["bounds_mm"][z_axis])-(c_obj["bounds_mm"][5]-c_obj["bounds_mm"][2]))>0.05:
                return False
            rot=IDENTITY[:9] if orient=="original" else ROTATIONS[orient][:9]
        elif custom_rotations and orient in custom_rotations:
            try:
                rot=_validate_so3_matrix(custom_rotations[orient])
            except GeometryError:
                return False
        else:
            return False
        m_req=_mat3_mul(rot,r_lin)
        m_inv=_mat3_inv(m_req)
        if m_inv is None:
            return False
        q=_mat3_mul(c_lin,m_inv)
        return _is_inplane_z_rotation(q,tol=1e-3) if allow_inplane_rotation else _is_identity_mat3(q,tol=1e-3)
    adj=[[j for j in range(n) if matches(base_objs[i],cand_objs[j],orientations[i])] for i in range(n)]
    return _has_perfect_matching(adj,n)

def same_dimensions(
    base,
    candidate,
    orientation,
    *,
    allow_inplane_rotation:bool=False,
    custom_rotations:dict[str,list[float]|tuple[float,...]]|None=None,
):
    return same_item_dimensions(
        base,
        candidate,
        [orientation]*len(base["objects"]),
        allow_inplane_rotation=allow_inplane_rotation,
        custom_rotations=custom_rotations,
    )


_DEFAULT_BED_MM = (256.0, 256.0)
_PLATE_GRID_FACTOR = 1.2
_STALE_PLATE_ASSET_RE = re.compile(
    r"Metadata/(?:plate_\d+\.(?:gcode(?:\.md5)?|statistics\.json|json|png)|"
    r"plate_\d+_small\.png|plate_no_light_\d+\.png|top_\d+\.png|pick_\d+\.png)"
)


def _parse_bed_size(z: zipfile.ZipFile) -> tuple[float, float]:
    """Read (bed_w, bed_h) from Metadata/project_settings.config printable_area."""
    if "Metadata/project_settings.config" not in z.namelist():
        return _DEFAULT_BED_MM
    try:
        import json as _json
        info = z.getinfo("Metadata/project_settings.config")
        if info.file_size > MAX_MODEL_XML:
            return _DEFAULT_BED_MM
        cfg = _json.loads(z.read(info))
        area = cfg.get("printable_area") if isinstance(cfg, dict) else None
        if isinstance(area, list) and area:
            xs: list[float] = []
            ys: list[float] = []
            for pt in area:
                if isinstance(pt, str) and "x" in pt:
                    sx, sy = pt.split("x", 1)
                    x_v, y_v = float(sx.strip()), float(sy.strip())
                    if math.isfinite(x_v) and math.isfinite(y_v):
                        xs.append(x_v)
                        ys.append(y_v)
            if xs and ys:
                w = max(xs) - min(xs)
                h = max(ys) - min(ys)
                if w > 10.0 and h > 10.0:
                    return (w, h)
    except (OSError, KeyError, ValueError, TypeError):
        pass
    return _DEFAULT_BED_MM


def _pack_aabbs_on_bed(
    sizes_xy: list[tuple[float, float]],
    bed_w: float,
    bed_h: float,
    *,
    margin: float = 18.0,
    gap: float = 10.0,
) -> list[tuple[float, float]]:
    """Deterministically pack XY AABBs onto a single bed centered around (bed_w/2, bed_h/2).

    Returns a list of (cx, cy) centers in the same order as sizes_xy with zero overlap.
    Raises GeometryError if items cannot fit on the bed.
    """
    n = len(sizes_xy)
    if n == 0:
        return []
    if n == 1:
        w, h = sizes_xy[0]
        if w > bed_w + 1e-3 or h > bed_h + 1e-3:
            raise GeometryError(f"Object {w:.1f}x{h:.1f}mm exceeds bed {bed_w:.1f}x{bed_h:.1f}mm")
        return [(bed_w * 0.5, bed_h * 0.5)]

    avail_w = max(10.0, bed_w - 2.0 * margin)
    avail_h = max(10.0, bed_h - 2.0 * margin)

    for cur_margin, cur_gap in ((margin, gap), (8.0, 5.0), (2.0, 2.0)):
        aw = bed_w - 2.0 * cur_margin
        ah = bed_h - 2.0 * cur_margin
        if aw <= 0.0 or ah <= 0.0:
            continue
        order = sorted(range(n), key=lambda i: (-sizes_xy[i][1], -sizes_xy[i][0], i))
        rows: list[list[tuple[int, float, float, float]]] = []
        cur_row: list[tuple[int, float, float, float]] = []
        cur_x = 0.0
        cur_row_h = 0.0
        fits = True
        for idx in order:
            w, h = sizes_xy[idx]
            if w > aw + 1e-3 or h > ah + 1e-3:
                fits = False
                break
            need = w if not cur_row else (cur_x + cur_gap + w)
            if cur_row and need > aw + 1e-3:
                rows.append(cur_row)
                cur_row = [(idx, 0.0, w, h)]
                cur_x = w
                cur_row_h = h
            else:
                x0 = 0.0 if not cur_row else (cur_x + cur_gap)
                cur_row.append((idx, x0, w, h))
                cur_x = x0 + w
                if h > cur_row_h:
                    cur_row_h = h
        if not fits:
            continue
        if cur_row:
            rows.append(cur_row)
        row_heights = [max(item[3] for item in r) for r in rows]
        total_h = sum(row_heights) + cur_gap * max(0, len(rows) - 1)
        if total_h > ah + 1e-3:
            continue
        centers: list[tuple[float, float]] = [(0.0, 0.0)] * n
        y_cursor = (bed_h - total_h) * 0.5
        for row, rh in zip(rows, row_heights):
            row_w = row[-1][1] + row[-1][2]
            x_offset = (bed_w - row_w) * 0.5
            for idx, rx, w, h in row:
                cx = x_offset + rx + w * 0.5
                cy = y_cursor + rh * 0.5
                centers[idx] = (cx, cy)
            y_cursor += rh + cur_gap
        return centers

    raise GeometryError(
        f"Objects ({sum(w for w, _ in sizes_xy):.1f}mm total width) do not fit on bed {bed_w:.1f}x{bed_h:.1f}mm"
    )


def _load_3mf_items_for_analysis(source: Path, max_sample_tris: int = 40000) -> list[dict]:
    """Load per-item meshes, world bounds, object_id, and color sets from a 3MF archive."""
    items_out: list[dict] = []
    with zipfile.ZipFile(source) as z:
        parsed_headers = {}
        nodes = 0

        def get_model(name):
            if name in parsed_headers:
                return parsed_headers[name]
            info = z.getinfo(name)
            if info.file_size > MAX_MODEL_XML:
                raise GeometryError(f"3MF geometry too large to validate: {name}")
            raw = z.read(info)
            if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
                raise GeometryError("Invalid model XML")
            if len(raw) < 2_000_000 or b"<components" in raw:
                r = ET.fromstring(raw)
                if r.get("unit", "millimeter") != "millimeter":
                    raise GeometryError("Only millimeter 3MF models supported")
                res = r.find(CORE + "resources")
                if res is None:
                    raise GeometryError("Missing resources")
                objs = {o.get("id"): o for o in res.findall(CORE + "object")}
                if len(objs) != len(res.findall(CORE + "object")):
                    raise GeometryError("Duplicate object ID")
                parsed_headers[name] = ("et", objs, raw, r)
            else:
                parsed_headers[name] = ("raw", None, raw, None)
            return parsed_headers[name]

        obj_ext, part_ext = _parse_model_settings_extruders(z)

        def walk(name, oid, t, stack, leaves, root_oid, base_ext):
            nonlocal nodes
            nodes += 1
            if nodes > 5000 or len(stack) > 40 or (name, oid) in stack:
                raise GeometryError("Invalid component graph")
            kind, objs, _raw, _r = get_model(name)
            if kind == "et":
                obj = objs[oid]
                cs = obj.find(CORE + "components")
                if cs is not None:
                    for c in cs.findall(CORE + "component"):
                        target = c.get(PROD + "path", name)
                        target = (
                            target.lstrip("/")
                            if target.startswith("/")
                            else (name if target == name else posixpath.normpath(posixpath.join(posixpath.dirname(name), target)))
                        )
                        if not target.startswith("3D/") or ".." in target.split("/"):
                            raise GeometryError("Unsupported component path")
                        c_oid = c.attrib["objectid"]
                        comp_ext = part_ext.get((root_oid, c_oid), base_ext)
                        walk(
                            target,
                            c_oid,
                            _compose(_transform(c.get("transform")), t),
                            stack + [(name, oid)],
                            leaves,
                            root_oid,
                            comp_ext,
                        )
                    return
            leaves.append((name, oid, t, base_ext))

        _, _, _, root = get_model("3D/3dmodel.model")
        build = root.find(CORE + "build")
        if build is None:
            raise GeometryError("No build")
        printable_items = [it for it in build.findall(CORE + "item") if it.get("printable", "1") in ("1", "true")]
        if not printable_items:
            return []

        item_leaves = []
        for it in printable_items:
            root_oid = it.attrib["objectid"]
            base_ext = obj_ext.get(root_oid, "1")
            leaves = []
            walk("3D/3dmodel.model", root_oid, _transform(it.get("transform")), [], leaves, root_oid, base_ext)
            item_leaves.append((root_oid, leaves))

        total_leaf_count = max(1, sum(len(ls) for _, ls in item_leaves))
        leaf_budget = max(1, max_sample_tris // total_leaf_count)

        for item_idx, (root_oid, leaves) in enumerate(item_leaves):
            meshes = []
            colors: set[str] = set()
            color_to_id: dict[str, int] = {}
            total_tris = 0
            sampled_tris = 0
            xmin = ymin = zmin = float("inf")
            xmax = ymax = zmax = -float("inf")
            for name, oid, t, leaf_ext in leaves:
                kind, objs, raw, _r = get_model(name)
                vs, tris, paints, nt = _extract_3mf_leaf_mesh(kind, objs, raw, oid, leaf_budget)
                if t != IDENTITY:
                    t00, t01, t02, t10, t11, t12, t20, t21, t22, tx, ty, tz = t
                    vs = [
                        (
                            x * t00 + y * t10 + z * t20 + tx,
                            x * t01 + y * t11 + z * t21 + ty,
                            x * t02 + y * t12 + z * t22 + tz,
                        )
                        for x, y, z in vs
                    ]
                for x, y, z in vs:
                    if x < xmin: xmin = x
                    if x > xmax: xmax = x
                    if y < ymin: ymin = y
                    if y > ymax: ymax = y
                    if z < zmin: zmin = z
                    if z > zmax: zmax = z
                total_tris += nt
                sampled_tris += len(tris)
                base_color = f"ext:{leaf_ext}"
                colors.add(base_color)
                base_cid = color_to_id.setdefault(base_color, len(color_to_id))
                if paints is not None:
                    tri_cids = []
                    for pc in paints:
                        if pc:
                            ck = _decode_paint_color(pc)
                            colors.add(ck)
                            tri_cids.append(color_to_id.setdefault(ck, len(color_to_id)))
                        else:
                            tri_cids.append(base_cid)
                else:
                    tri_cids = None
                meshes.append((vs, tris, nt / max(1, len(tris)), base_cid, tri_cids))

            if not meshes or not all(math.isfinite(v) for v in (xmin, ymin, zmin, xmax, ymax, zmax)):
                continue
            items_out.append({
                "item_index": item_idx,
                "object_id": root_oid,
                "meshes": meshes,
                "bounds_mm": (xmin, ymin, zmin, xmax, ymax, zmax),
                "colors": sorted(colors),
                "total_triangles": total_tris,
                "sampled_triangles": sampled_tris,
            })
    return items_out


def _objective_weights(norm_obj: str, is_multicolor: bool) -> tuple[float, float, float, float, float]:
    if is_multicolor:
        if norm_obj == "low-waste":
            return (0.15, 0.05, 0.20, 0.10, 0.50)
        if norm_obj == "strong":
            return (0.20, 0.15, 0.15, 0.40, 0.10)
        if norm_obj == "fast":
            return (0.20, 0.10, 0.30, 0.20, 0.20)
        return (0.25, 0.15, 0.25, 0.10, 0.25)
    if norm_obj == "low-waste":
        return (0.15, 0.10, 0.25, 0.50, 0.0)
    if norm_obj == "strong":
        return (0.25, 0.15, 0.15, 0.45, 0.0)
    if norm_obj == "fast":
        return (0.25, 0.15, 0.35, 0.25, 0.0)
    return (0.30, 0.20, 0.35, 0.15, 0.0)


def rank_item_orientations(
    source: Path,
    *,
    objective: str = "balanced",
    lock_z: bool = False,
    max_sample_tris: int = 40000,
) -> list[dict]:
    """Evaluate the best cardinal orientation of each independent <item> in a 3MF archive."""
    source = Path(source)
    norm_obj = _OBJ_ALIAS.get(objective, objective)
    if norm_obj not in ("balanced", "fast", "cheap", "low-waste", "strong"):
        raise ValueError(f"Unknown objective: {objective}")
    if source.suffix.lower() != ".3mf":
        return []
    items = _load_3mf_items_for_analysis(source, max_sample_tris=max_sample_tris)
    results: list[dict] = []
    inv_step = 1.0 / COLOR_SLICE_STEP_MM
    for item in items:
        bounds = item["bounds_mm"]
        xmin, ymin, zmin, xmax, ymax, zmax = bounds
        dx, dy, dz = max(1e-6, xmax - xmin), max(1e-6, ymax - ymin), max(1e-6, zmax - zmin)
        is_mc = len(item["colors"]) >= 2
        if lock_z:
            results.append({
                "item_index": item["item_index"],
                "object_id": item["object_id"],
                "best_orientation": "original",
                "original_score": 0.0,
                "best_score": 0.0,
                "score_gain": 0.0,
                "is_multicolor": is_mc,
                "colors": item["colors"],
                "bounds_mm": [round(v, 4) for v in bounds],
                "recommended_order": list(ORIENTATION_ORDER),
                "orientations": [],
            })
            continue
        bottom = [0.0] * 6
        overhang = [0.0] * 6
        xy_areas = [dx * dy, dx * dz, dx * dz, dy * dz, dy * dz, dx * dy]
        z_heights = [dz, dy, dy, dx, dx, dz]
        mc_slices = [0] * 6
        mc_ratios = [0.0] * 6
        nx = max(1, int(math.ceil(dx * inv_step))) if is_mc else 0
        ny = max(1, int(math.ceil(dy * inv_step))) if is_mc else 0
        nz = max(1, int(math.ceil(dz * inv_step))) if is_mc else 0
        bx = [0] * nx if is_mc else None
        by = [0] * ny if is_mc else None
        bz = [0] * nz if is_mc else None

        def _gen():
            for vs, tris, scale, base_cid, tri_cids in item["meshes"]:
                if is_mc and bx is not None and by is not None and bz is not None:
                    base_bit = 1 << base_cid
                    for idx_t, (i0, i1, i2) in enumerate(tris):
                        x0, y0, z0 = vs[i0]
                        x1, y1, z1 = vs[i1]
                        x2, y2, z2 = vs[i2]
                        bit = (1 << tri_cids[idx_t]) if tri_cids is not None else base_bit
                        lx = min(x0, x1, x2); hx = max(x0, x1, x2)
                        a = max(0, int((lx - xmin) * inv_step))
                        b = min(nx - 1, int((hx - xmin) * inv_step))
                        for k in range(a, b + 1): bx[k] |= bit
                        ly = min(y0, y1, y2); hy = max(y0, y1, y2)
                        a = max(0, int((ly - ymin) * inv_step))
                        b = min(ny - 1, int((hy - ymin) * inv_step))
                        for k in range(a, b + 1): by[k] |= bit
                        lz = min(z0, z1, z2); hz = max(z0, z1, z2)
                        a = max(0, int((lz - zmin) * inv_step))
                        b = min(nz - 1, int((hz - zmin) * inv_step))
                        for k in range(a, b + 1): bz[k] |= bit
                        yield (x0, y0, z0, x1, y1, z1, x2, y2, z2, scale)
                else:
                    for i0, i1, i2 in tris:
                        x0, y0, z0 = vs[i0]
                        x1, y1, z1 = vs[i1]
                        x2, y2, z2 = vs[i2]
                        yield (x0, y0, z0, x1, y1, z1, x2, y2, z2, scale)

        total_area = _accumulate_item_triangles(_gen(), bounds, bottom, overhang, None)
        if total_area <= 1e-12:
            results.append({
                "item_index": item["item_index"],
                "object_id": item["object_id"],
                "best_orientation": "original",
                "original_score": 0.0,
                "best_score": 0.0,
                "score_gain": 0.0,
                "is_multicolor": is_mc,
                "colors": item["colors"],
                "bounds_mm": [round(v, 4) for v in bounds],
                "recommended_order": list(ORIENTATION_ORDER),
                "orientations": [],
            })
            continue
        if is_mc and bx is not None and by is not None and bz is not None:
            mc_x = sum(1 for m in bx if m & (m - 1))
            mc_y = sum(1 for m in by if m & (m - 1))
            mc_z = sum(1 for m in bz if m & (m - 1))
            mc_slices = [mc_z, mc_y, mc_y, mc_x, mc_x, mc_z]
            axis_bins = [nz, ny, ny, nx, nx, nz]
            mc_ratios = [mc_slices[i] / max(1, axis_bins[i]) for i in range(6)]

        w_contact, w_fp, w_ov, w_z, w_mc = _objective_weights(norm_obj, is_mc)
        max_b = max(bottom)
        min_z = min(z_heights) if min(z_heights) > 1e-9 else 1.0
        min_mc = min(mc_slices) if is_mc else 0
        max_mc = max(mc_slices) if is_mc else 0
        entries = []
        for i, name in enumerate(ORIENTATION_ORDER):
            contact_norm = (bottom[i] / max_b) if max_b > 1e-9 else 0.0
            fp_ratio = min(1.0, bottom[i] / max(1e-6, xy_areas[i]))
            ov_ratio = overhang[i] / max(1e-6, total_area)
            z_eff = min_z / max(1e-6, z_heights[i])
            sc = w_contact * contact_norm + w_fp * fp_ratio + w_ov * (1.0 - min(1.0, ov_ratio * 2.0)) + w_z * z_eff
            if is_mc:
                mc_eff = 1.0 if max_mc == 0 else (min_mc + 1.0) / (mc_slices[i] + 1.0)
                sc += w_mc * mc_eff
            entries.append({
                "orientation": name,
                "score": round(sc, 4),
                "bottom_contact_area_mm2": round(bottom[i], 2),
                "overhang_area_ratio": round(ov_ratio, 4),
                "z_height_mm": round(z_heights[i], 2),
                "footprint_ratio": round(fp_ratio, 4),
                "multicolor_slices": mc_slices[i],
                "multicolor_slice_ratio": round(mc_ratios[i], 4),
            })
        order_idx = {n: i for i, n in enumerate(ORIENTATION_ORDER)}
        entries.sort(key=lambda e: (-round(e["score"], 6), order_idx[e["orientation"]]))
        orig_score = next(e["score"] for e in entries if e["orientation"] == "original")
        top = entries[0]
        if top["score"] - orig_score <= 1e-4:
            best_orient = "original"
            best_score = orig_score
            gain = 0.0
        else:
            best_orient = top["orientation"]
            best_score = top["score"]
            gain = round(best_score - orig_score, 4)
        results.append({
            "item_index": item["item_index"],
            "object_id": item["object_id"],
            "best_orientation": best_orient,
            "original_score": orig_score,
            "best_score": best_score,
            "score_gain": gain,
            "is_multicolor": is_mc,
            "colors": item["colors"],
            "bounds_mm": [round(v, 4) for v in bounds],
            "recommended_order": ["original", *(e["orientation"] for e in entries if e["orientation"] != "original")],
            "orientations": entries,
        })
    return results


def plan_multi_plate_split(source: Path, *, max_plates: int = 4) -> dict | None:
    """Plan splitting independent <item>s across 2..max_plates plates to cut AMS swaps.

    Returns None when splitting offers no AMS benefit (e.g. single object or all items
    use the exact same single filament).
    """
    source = Path(source)
    if source.suffix.lower() != ".3mf" or max_plates < 2:
        return None
    items = _load_3mf_items_for_analysis(source, max_sample_tris=20000)
    if len(items) < 2:
        return None

    all_colors = set()
    multi_items: list[dict] = []
    mono_items: list[dict] = []
    for it in items:
        cset = set(it["colors"])
        all_colors.update(cset)
        if len(cset) >= 2:
            multi_items.append(it)
        else:
            mono_items.append(it)

    if len(all_colors) <= 1:
        return None

    groups: list[list[int]] = []
    reason = ""
    if multi_items and mono_items:
        # Scenario A: mixed AMS scene (multicolor + monocolor on same plate).
        mono_by_color: dict[str, list[int]] = {}
        for it in mono_items:
            key = it["colors"][0] if it["colors"] else "ext:1"
            mono_by_color.setdefault(key, []).append(it["item_index"])
        if 1 + len(mono_by_color) <= max_plates:
            groups = [[it["item_index"] for it in multi_items]]
            for color_key in sorted(mono_by_color):
                groups.append(mono_by_color[color_key])
        else:
            groups = [
                [it["item_index"] for it in multi_items],
                [it["item_index"] for it in mono_items],
            ]
        reason = "mixed_multicolor_and_monocolor"
    elif not multi_items:
        # Scenario B: all items are monocolor, using >= 2 distinct filaments.
        by_color: dict[str, list[int]] = {}
        for it in mono_items:
            key = it["colors"][0] if it["colors"] else "ext:1"
            by_color.setdefault(key, []).append(it["item_index"])
        if len(by_color) < 2:
            return None
        if len(by_color) <= max_plates:
            groups = [by_color[k] for k in sorted(by_color)]
        else:
            sorted_keys = sorted(by_color)
            groups = [[] for _ in range(max_plates)]
            for idx_k, k in enumerate(sorted_keys):
                groups[idx_k % max_plates].extend(by_color[k])
        reason = "separate_monocolor_filaments"
    else:
        # Scenario C: all items are multicolor with incompatible color sets or large Z disparity.
        by_palette: dict[tuple[str, ...], list[int]] = {}
        for it in multi_items:
            by_palette.setdefault(tuple(sorted(it["colors"])), []).append(it["item_index"])
        if 2 <= len(by_palette) <= max_plates:
            groups = [by_palette[k] for k in sorted(by_palette)]
            reason = "incompatible_multicolor_sets"
        else:
            z_heights = [max(1e-6, it["bounds_mm"][5] - it["bounds_mm"][2]) for it in multi_items]
            if max(z_heights) / min(z_heights) >= 2.0:
                mid = (max(z_heights) + min(z_heights)) * 0.5
                short = [it["item_index"] for it, zh in zip(multi_items, z_heights) if zh <= mid]
                tall = [it["item_index"] for it, zh in zip(multi_items, z_heights) if zh > mid]
                if short and tall:
                    groups = [short, tall]
                    reason = "z_height_disparity"

    if len(groups) < 2 or len(groups) > max_plates:
        return None
    plate_colors = []
    for g in groups:
        cset = set()
        for idx in g:
            cset.update(items[idx]["colors"])
        plate_colors.append(sorted(cset))
    eliminates = any(len(cs) <= 1 for cs in plate_colors) or len(groups) > 1
    return {
        "plate_count": len(groups),
        "plate_groups": [sorted(g) for g in groups],
        "plate_colors": plate_colors,
        "reason": reason,
        "eliminates_cross_part_changes": eliminates,
    }


def _rewrite_3dmodel_items(
    raw: bytes,
    transform_by_item_idx: dict[int, tuple[float, ...]],
    *,
    ensure_bambu_version: bool = False,
) -> bytes:
    """Rewrite only <item transform="..."> attributes (and optionally BambuStudio:3mfVersion=1)."""
    s = raw.decode("utf-8-sig")
    root = ET.fromstring(raw)
    build = root.find(CORE + "build")
    if build is None:
        raise GeometryError("No build")
    items = build.findall(CORE + "item")
    bounds = re.search(r"(<(?:[\w-]+:)?build\b[^>]*>)(.*?)(</(?:[\w-]+:)?build\s*>)", s, re.S)
    if not bounds or not items:
        raise GeometryError("Unsupported build XML")

    i_tag = -1

    def replace(m):
        nonlocal i_tag
        i_tag += 1
        tag = m.group(0)
        if i_tag not in transform_by_item_idx:
            return tag
        t = transform_by_item_idx[i_tag]
        value = " ".join(format(v, ".15g") for v in t)
        tm = re.search(r'\btransform\s*=\s*(["\'])(.*?)\1', tag, re.S)
        if tm:
            return tag[:tm.start()] + f'transform="{value}"' + tag[tm.end():]
        return tag[:-2] + f' transform="{value}"/>' if tag.endswith("/>") else tag[:-1] + f' transform="{value}">'

    inner, n = re.subn(r"<(?:[\w-]+:)?item\b[^>]*>", replace, bounds[2])
    if n != len(items):
        raise GeometryError("Build item count mismatch")
    result = s[:bounds.start(2)] + inner + s[bounds.end(2):]
    if ensure_bambu_version and "BambuStudio:3mfVersion" not in result:
        m_res = re.search(r"<(?:[\w-]+:)?resources\b", result)
        if m_res:
            result = (
                result[:m_res.start()]
                + ' <metadata name="BambuStudio:3mfVersion">1</metadata>\n '
                + result[m_res.start():]
            )
    encoded = result.encode("utf-8")
    parsed = ET.fromstring(encoded).find(CORE + "build")
    if parsed is None or len(parsed.findall(CORE + "item")) != len(items):
        raise GeometryError("Updated build could not be verified")
    return encoded


def rotate_project_items(
    source: Path,
    destination: Path,
    item_orientations: list[str] | tuple[str, ...],
    *,
    item_bounds: list[list[float]] | None = None,
) -> None:
    """Rotate each printable <item> independently, ground to z_min=0, and pack if overlapping."""
    for o in item_orientations:
        if o not in ROTATIONS:
            raise GeometryError(f"Unsupported rigid item rotation: {o}")
    with zipfile.ZipFile(source) as z, zipfile.ZipFile(destination, "x", compression=zipfile.ZIP_DEFLATED) as out:
        bed_w, bed_h = _parse_bed_size(z)
        for info in z.infolist():
            if info.filename == "3D/3dmodel.model":
                if info.file_size > MAX_MODEL_XML:
                    raise GeometryError("Model XML too large")
                raw = z.read(info)
                root = ET.fromstring(raw)
                build = root.find(CORE + "build")
                if build is None:
                    raise GeometryError("No build")
                items = build.findall(CORE + "item")
                printable = [idx for idx, it in enumerate(items) if it.get("printable", "1") in ("1", "true")]
                if len(item_orientations) != len(printable):
                    raise GeometryError("item_orientations length must match printable item count")
                if item_bounds is not None and len(item_bounds) == len(printable):
                    bounds_by_idx = {printable[k]: tuple(item_bounds[k]) for k in range(len(printable))}
                else:
                    bounds_by_idx = _compute_item_bounds(z, root, items, set(printable))

                new_transforms: dict[int, tuple[float, ...]] = {}
                aabbs: list[tuple[float, float, float, float]] = []
                sizes_xy: list[tuple[float, float]] = []
                for k, i_idx in enumerate(printable):
                    orient = item_orientations[k]
                    rot = ROTATIONS[orient]
                    t_orig = _transform(items[i_idx].get("transform"))
                    t_rot = _compose(t_orig, rot)
                    xmin, ymin, zmin, xmax, ymax, zmax = bounds_by_idx[i_idx]
                    corners = [_apply(rot, (x, y, zv)) for x in (xmin, xmax) for y in (ymin, ymax) for zv in (zmin, zmax)]
                    rxmin = min(c[0] for c in corners); rxmax = max(c[0] for c in corners)
                    rymin = min(c[1] for c in corners); rymax = max(c[1] for c in corners)
                    rzmin = min(c[2] for c in corners)
                    dx = (xmin + xmax) * 0.5 - (rxmin + rxmax) * 0.5
                    dy = (ymin + ymax) * 0.5 - (rymin + rymax) * 0.5
                    dz = -rzmin
                    new_transforms[i_idx] = t_rot[:9] + (t_rot[9] + dx, t_rot[10] + dy, t_rot[11] + dz)
                    cx = (xmin + xmax) * 0.5
                    cy = (ymin + ymax) * 0.5
                    w = rxmax - rxmin
                    h = rymax - rymin
                    aabbs.append((cx - w * 0.5, cy - h * 0.5, cx + w * 0.5, cy + h * 0.5))
                    sizes_xy.append((w, h))

                # Repack on bed if any rotated AABBs overlap or exit the bed.
                needs_pack = False
                for a_x0, a_y0, a_x1, a_y1 in aabbs:
                    if a_x0 < 0.0 or a_y0 < 0.0 or a_x1 > bed_w or a_y1 > bed_h:
                        needs_pack = True
                        break
                if not needs_pack:
                    for i in range(len(aabbs)):
                        ax0, ay0, ax1, ay1 = aabbs[i]
                        for j in range(i + 1, len(aabbs)):
                            bx0, by0, bx1, by1 = aabbs[j]
                            if ax0 < bx1 + 2.0 and ax1 + 2.0 > bx0 and ay0 < by1 + 2.0 and ay1 + 2.0 > by0:
                                needs_pack = True
                                break
                        if needs_pack:
                            break
                if needs_pack:
                    centers = _pack_aabbs_on_bed(sizes_xy, bed_w, bed_h)
                    for k, i_idx in enumerate(printable):
                        old_cx = (aabbs[k][0] + aabbs[k][2]) * 0.5
                        old_cy = (aabbs[k][1] + aabbs[k][3]) * 0.5
                        new_cx, new_cy = centers[k]
                        t_cur = new_transforms[i_idx]
                        new_transforms[i_idx] = t_cur[:9] + (t_cur[9] + (new_cx - old_cx), t_cur[10] + (new_cy - old_cy), t_cur[11])

                out.writestr(info, _rewrite_3dmodel_items(raw, new_transforms))
            elif info.filename == "Metadata/slice_info.config" or _STALE_PLATE_ASSET_RE.fullmatch(info.filename):
                continue
            else:
                with z.open(info) as r, out.open(info, "w") as w:
                    import shutil
                    shutil.copyfileobj(r, w, 1024 * 1024)


def _rewrite_model_settings_plates(
    raw: bytes | None,
    printable_meta: list[tuple[str, int]],
    plate_groups: list[list[int]] | tuple[tuple[int, ...], ...],
) -> bytes:
    """Preserve all <object> and <assemble> entries verbatim; replace <plate> blocks."""
    existing_identify: dict[tuple[str, str], str] = {}
    if raw is not None:
        if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
            raise GeometryError("Invalid model-settings XML")
        root = ET.fromstring(raw)
        for pl in root.findall("plate"):
            for mi in pl.findall("model_instance"):
                kv = {m.get("key"): m.get("value") for m in mi.findall("metadata")}
                if kv.get("object_id") and kv.get("identify_id"):
                    existing_identify[(kv["object_id"], kv.get("instance_id", "0"))] = kv["identify_id"]
        # Remove old <plate> elements while keeping <object> and <assemble>
        for pl in list(root.findall("plate")):
            root.remove(pl)
    else:
        root = ET.Element("config")

    # Ensure <assemble/> exists after plates (canonical Orca layout)
    assemble_el = root.find("assemble")
    if assemble_el is not None:
        root.remove(assemble_el)

    next_id = 101
    used_ids = set(existing_identify.values())
    for p_idx, group in enumerate(plate_groups, start=1):
        plate_el = ET.SubElement(root, "plate")
        for k, v in (
            ("plater_id", str(p_idx)),
            ("plater_name", ""),
            ("locked", "false"),
            ("filament_map_mode", "Auto For Flush"),
        ):
            m = ET.SubElement(plate_el, "metadata")
            m.set("key", k)
            m.set("value", v)
        for item_idx in group:
            oid, inst_idx = printable_meta[item_idx]
            inst_s = str(inst_idx)
            ident = existing_identify.get((oid, inst_s))
            if not ident:
                while str(next_id) in used_ids:
                    next_id += 1
                ident = str(next_id)
                used_ids.add(ident)
                next_id += 1
            mi = ET.SubElement(plate_el, "model_instance")
            for k, v in (("object_id", oid), ("instance_id", inst_s), ("identify_id", ident)):
                m = ET.SubElement(mi, "metadata")
                m.set("key", k)
                m.set("value", v)

    if assemble_el is not None:
        root.append(assemble_el)
    else:
        ET.SubElement(root, "assemble")

    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def split_project_plates(
    source: Path,
    destination: Path,
    plate_groups: list[list[int]] | tuple[tuple[int, ...], ...],
    *,
    item_bounds: list[list[float]] | None = None,
) -> dict:
    """Split printable items of a 3MF archive onto 2..4 plates using OrcaSlicer's verified plate grid.

    Each plate p_idx (0-based) uses origin_x = (p_idx % 2) * (1.2 * bed_w),
    origin_y = -(p_idx // 2) * (1.2 * bed_h). Items are packed per plate without
    AABB overlap and grounded to z_min = 0.0.
    """
    if not (2 <= len(plate_groups) <= 4):
        raise GeometryError("plate_groups must contain 2..4 plates")
    with zipfile.ZipFile(source) as z, zipfile.ZipFile(destination, "x", compression=zipfile.ZIP_DEFLATED) as out:
        bed_w, bed_h = _parse_bed_size(z)
        if "3D/3dmodel.model" not in z.namelist():
            raise GeometryError("Missing 3D/3dmodel.model")
        model_raw = z.read("3D/3dmodel.model")
        root = ET.fromstring(model_raw)
        build = root.find(CORE + "build")
        if build is None:
            raise GeometryError("No build")
        items = build.findall(CORE + "item")
        printable = [idx for idx, it in enumerate(items) if it.get("printable", "1") in ("1", "true")]
        n_print = len(printable)

        flat = [i for g in plate_groups for i in g]
        if any(not g for g in plate_groups) or sorted(flat) != list(range(n_print)):
            raise GeometryError("plate_groups must partition printable items 1-to-1 with no empty plates")

        if item_bounds is not None and len(item_bounds) == n_print:
            bounds_by_idx = {printable[k]: tuple(item_bounds[k]) for k in range(n_print)}
        else:
            bounds_by_idx = _compute_item_bounds(z, root, items, set(printable))

        new_transforms: dict[int, tuple[float, ...]] = {}
        for p_idx, group in enumerate(plate_groups):
            origin_x = (p_idx % 2) * (_PLATE_GRID_FACTOR * bed_w)
            origin_y = -(p_idx // 2) * (_PLATE_GRID_FACTOR * bed_h)
            sizes_xy: list[tuple[float, float]] = []
            for k in group:
                xmin, ymin, _zmin, xmax, ymax, _zmax = bounds_by_idx[printable[k]]
                sizes_xy.append((max(1e-3, xmax - xmin), max(1e-3, ymax - ymin)))
            centers = _pack_aabbs_on_bed(sizes_xy, bed_w, bed_h)
            for k, (cx, cy) in zip(group, centers):
                i_idx = printable[k]
                t_orig = _transform(items[i_idx].get("transform"))
                xmin, ymin, zmin, xmax, ymax, _zmax = bounds_by_idx[i_idx]
                dx = (origin_x + cx) - (xmin + xmax) * 0.5
                dy = (origin_y + cy) - (ymin + ymax) * 0.5
                dz = -zmin
                new_transforms[i_idx] = t_orig[:9] + (t_orig[9] + dx, t_orig[10] + dy, t_orig[11] + dz)

        # Build (object_id, instance_id) mapping matching Orca's per-object instance numbering.
        inst_counter: dict[str, int] = {}
        printable_meta: list[tuple[str, int]] = []
        for i_idx in printable:
            oid = items[i_idx].attrib["objectid"]
            inst = inst_counter.get(oid, 0)
            inst_counter[oid] = inst + 1
            printable_meta.append((oid, inst))

        updated_model = _rewrite_3dmodel_items(model_raw, new_transforms, ensure_bambu_version=True)
        has_ms = "Metadata/model_settings.config" in z.namelist()
        ms_raw = z.read("Metadata/model_settings.config") if has_ms else None
        updated_ms = _rewrite_model_settings_plates(ms_raw, printable_meta, plate_groups)

        for info in z.infolist():
            name = info.filename
            if name == "Metadata/slice_info.config" or _STALE_PLATE_ASSET_RE.fullmatch(name):
                continue
            if name == "3D/3dmodel.model":
                out.writestr(info, updated_model)
            elif name == "Metadata/model_settings.config":
                out.writestr(info, updated_ms)
            else:
                with z.open(info) as r, out.open(info, "w") as w:
                    import shutil
                    shutil.copyfileobj(r, w, 1024 * 1024)
        if not has_ms:
            out.writestr("Metadata/model_settings.config", updated_ms)

    return {
        "plate_count": len(plate_groups),
        "plate_groups": [list(g) for g in plate_groups],
        "bed_size_mm": [bed_w, bed_h],
    }
