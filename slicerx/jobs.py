"""Shared local job queue for MCP and loopback REST."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import RLock
import json
import os
import uuid
from .engine import optimize, read_metrics, ORIENTATIONS, OBJECTIVES
from .cli import locate_engine
from .tuning import SEARCH_MODES
from dataclasses import asdict

class Workspace:
    def __init__(self, path):
        self.root=Path(path).resolve()
        if not self.root.is_dir():raise ValueError("Workspace must be an existing directory")
    def file(self, relative, suffixes):
        p=Path(relative)
        if p.is_absolute() or p.drive or p.anchor or ".." in p.parts:raise ValueError("Use a relative workspace path")
        out=(self.root/p).resolve()
        if not out.is_relative_to(self.root) or out.suffix.lower() not in suffixes:
            raise ValueError("File outside workspace or unsupported extension")
        if not out.is_file():raise ValueError("File not found")
        return out

class Jobs:
    def __init__(self,workspace,exe):
        self.workspace=Workspace(workspace)
        self.exe=Path(exe).resolve()
        self.output=(self.workspace.root/".slicerx-jobs").resolve()
        if not self.output.is_relative_to(self.workspace.root):raise ValueError("Job directory outside workspace")
        self.output.mkdir(exist_ok=True)
        self.lock=RLock();self.pool=ThreadPoolExecutor(max_workers=1,thread_name_prefix="slicerx")
        self.states={};self.futures={}
    def __enter__(self):return self
    def __exit__(self,*_):self.pool.shutdown(wait=True,cancel_futures=True)
    def submit(self,input,orientations=None,objective="balanced",machine=None,process=None,filament=None,timeout=180,allow_warnings=False,search="orientation",budget=18,allow_tradeoffs=False):
        source=self.workspace.file(input,{".stl",".3mf"})
        if orientations is not None and (not isinstance(orientations,list) or not orientations or len(orientations)>6 or any(x not in ORIENTATIONS for x in orientations)):raise ValueError("Invalid orientations")
        if objective not in OBJECTIVES or not isinstance(timeout,int) or isinstance(timeout,bool) or not 1<=timeout<=1800 or not isinstance(allow_warnings,bool):raise ValueError("Invalid optimization options")
        if not isinstance(search,str) or search not in SEARCH_MODES or not isinstance(budget,int) or isinstance(budget,bool) or not 1<=budget<=32 or not isinstance(allow_tradeoffs,bool):raise ValueError("Invalid search options")
        profiles=[self.workspace.file(p,{".json"}) if p is not None else None for p in (machine,process,filament)]
        if (source.suffix.lower()==".stl" and not all(profiles)) or (source.suffix.lower()==".3mf" and any(profiles)):raise ValueError("STL requires three JSON profiles; 3MF uses embedded settings")
        with self.lock:
            if sum(s["status"] in ("queued","running") for s in self.states.values())>=8:raise ValueError("Queue full")
            while len(self.states)>=64:
                done=next((k for k,s in self.states.items() if s["status"] in ("complete","no_winner","failed")),None)
                if done is None:raise ValueError("Queue full")
                del self.states[done];self.futures.pop(done,None)
            job=uuid.uuid4().hex;self.states[job]={"job_id":job,"status":"queued"}
            self.futures[job]=self.pool.submit(self._run,job,source,orientations,objective,*profiles,timeout,allow_warnings,search,budget,allow_tradeoffs)
            return dict(self.states[job])
    def _run(self,job,source,orientations,objective,machine,process,filament,timeout,allow_warnings,search,budget,allow_tradeoffs):
        with self.lock:self.states[job]["status"]="running"
        try:
            r=optimize(source,self.output/job,self.exe,orientations=orientations,objective=objective,machine=machine,process=process,filament=filament,timeout=timeout,allow_warnings=allow_warnings,search=search,budget=budget,allow_tradeoffs=allow_tradeoffs)
            state={"job_id":job,"status":"complete" if r.get("winner") else "no_winner","report":r}
        except Exception as exc:state={"job_id":job,"status":"failed","error":str(exc)}
        with self.lock:self.states[job]=state
    def status(self,job_id):
        if not isinstance(job_id,str) or len(job_id)!=32 or any(c not in "0123456789abcdef" for c in job_id):raise ValueError("Invalid job ID")
        with self.lock:
            if job_id in self.states:return dict(self.states[job_id])
        path=(self.output/job_id/"report.json").resolve()
        if path.is_relative_to(self.output) and path.is_file():
            r=json.loads(path.read_text(encoding="utf-8"));return {"job_id":job_id,"status":"complete" if r.get("winner") else "no_winner","report":r}
        raise ValueError("Job not found")
    def wait(self,job_id,timeout):
        with self.lock:f=self.futures.get(job_id)
        if f:f.result(timeout=timeout)
        return self.status(job_id)
    def inspect(self,path):
        return asdict(read_metrics(self.workspace.file(path,{".3mf"})))

def from_environment():
    root=os.environ.get("SLICERX_WORKSPACE")
    if not root:raise ValueError("Set SLICERX_WORKSPACE to the explicit local model folder")
    return Jobs(root,locate_engine())

