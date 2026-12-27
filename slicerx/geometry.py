"""Independent 3MF geometry/placement validation for supported Orca project archives."""
from __future__ import annotations
import hashlib
import math
import posixpath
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

def inspect_geometry(path:Path):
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
                        moment[0]+=1
                        moment[4]+=sum(q*q for q in xyz)
                        for i,q in enumerate(xyz):
                            if not math.isfinite(q):raise GeometryError("Invalid transformed vertex")
                            bounds[i]=min(bounds[i],q);bounds[3+i]=max(bounds[3+i],q)
                            moment[i+1]+=q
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
                bounds=[float("inf")]*3+[-float("inf")]*3; local=[]; moment=[0,0.,0.,0.,0.]
                traverse(name,item.attrib["objectid"],_transform(item.get("transform")),[],bounds,local,moment)
                if not local:raise GeometryError("No printable mesh")
                if bounds[2]<-0.02:raise GeometryError(f"Geometry below bed: z_min={bounds[2]:.4f} mm (would cut material)")
                n=moment[0]; shape_moment=max(0.,moment[4]/n-sum((moment[k]/n)**2 for k in (1,2,3)))
                results.append({"bounds_mm":[round(v,5) for v in bounds],"triangles":sum(q[1] for q in local),"shape_moment":round(shape_moment,5),"mesh_signatures":sorted(local)})
                signatures.extend(local)
            if not results:raise GeometryError("No printable geometry")
            return {"objects":results,"mesh_signatures":sorted(signatures)}
    except GeometryError:raise
    except (OSError,ValueError,TypeError,KeyError,zipfile.BadZipFile,ET.ParseError) as e:
        raise GeometryError(f"Cannot validate candidate geometry: {e}") from e

ROTATIONS = {
    "x90": (1,0,0,0,0,1,0,-1,0,0,0,0),
    "x-90": (1,0,0,0,0,-1,0,1,0,0,0,0),
    "y90": (0,0,-1,0,1,0,1,0,0,0,0,0),
    "y-90": (0,0,1,0,1,0,-1,0,0,0,0,0),
    "x180": (1,0,0,0,-1,0,0,0,-1,0,0,0),
}

def rotate_project(source:Path, destination:Path, orientation:str, item_index:int|None=None):
    """Change only the build-instance transforms, never child volume transforms.

    Preserve the original XML formatting and namespaces, including extension
    declarations. The Orca CLI will ground, arrange and re-slice this copy.
    """
    import re
    if orientation not in ROTATIONS:raise GeometryError("Unsupported rigid project rotation")
    with zipfile.ZipFile(source) as z, zipfile.ZipFile(destination,"x",compression=zipfile.ZIP_DEFLATED) as out:
        for i in z.infolist():
            if i.filename=="3D/3dmodel.model":
                if i.file_size>MAX_MODEL_XML:raise GeometryError("Model XML too large")
                raw=z.read(i);root=ET.fromstring(raw);build=root.find(CORE+"build")
                if build is None:raise GeometryError("No build")
                items=build.findall(CORE+"item");s=raw.decode("utf-8-sig")
                bounds=re.search(r"(<(?:[\w-]+:)?build\b[^>]*>)(.*?)(</(?:[\w-]+:)?build\s*>)",s,re.S)
                if not bounds or not items:raise GeometryError("Unsupported build XML")
                printable=[i for i,it in enumerate(items) if it.get("printable","1") in ("1","true")]
                if item_index is not None and not 0<=item_index<len(printable):raise GeometryError("Invalid printable item index")
                selected=set(printable if item_index is None else [printable[item_index]])
                i_tag=-1
                def replace(m):
                    nonlocal i_tag
                    i_tag+=1
                    tag=m.group(0)
                    if i_tag not in selected:return tag
                    tm=re.search(r'\btransform\s*=\s*(["\'])(.*?)\1',tag,re.S)
                    t=_compose(_transform(tm[2] if tm else None),ROTATIONS[orientation])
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

def same_dimensions(base,candidate,orientation):
    a=expected_dimensions(base,orientation);b=expected_dimensions(candidate,"original")
    return len(a)==len(b) and all(abs(x-y)<=0.05 for p,q in zip(a,b) for x,y in zip(p,q))
