"""Real local CLI/MCP/REST transport smoke test. Never connects to a printer."""
import asyncio
import http.client
import json
import os
import secrets
import sys
import time
from pathlib import Path
from threading import Thread
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from slicerx.jobs import Jobs
from slicerx.rest import make_server
from slicerx.cli import locate_engine

ROOT=Path.cwd()
FIXTURE="probe/synthetic-upright.3mf"
SUFFIX=".slicerx-jobs"

def unpack(r):
    if r.isError:raise RuntimeError(str(r.content))
    v=r.structuredContent
    if isinstance(v,dict) and set(v)=={"result"}:return v["result"]
    if v is not None:return v
    return json.loads(r.content[0].text)

async def verify_mcp():
    params=StdioServerParameters(command=sys.executable,args=["-B","-m","slicerx.mcp_server"],
        env={**os.environ,"SLICERX_WORKSPACE":str(ROOT)},cwd=str(ROOT))
    async with stdio_client(params) as (read,write):
        async with ClientSession(read,write) as session:
            await session.initialize()
            tools={t.name for t in (await session.list_tools()).tools}
            assert tools=={"slicerx_submit","slicerx_status","slicerx_inspect"},tools
            inspect=unpack(await session.call_tool("slicerx_inspect",{"path":"runs/ams-rigid-v1/best.3mf"}))
            assert inspect["filament_ids"]==[1,2],inspect
            start=unpack(await session.call_tool("slicerx_submit",{"input":FIXTURE,"orientations":["original","x90"],"allow_warnings":True,"search":"full","budget":4}))
            for _ in range(90):
                status=unpack(await session.call_tool("slicerx_status",{"job_id":start["job_id"]}))
                if status["status"] not in ("queued","running"):break
                await asyncio.sleep(.5)
            assert status["status"]=="complete",status
            assert status["report"]["winner"]=="x90",status
            assert status["report"]["search"]=="full" and len(status["report"]["candidates"])==4,status
            print("MCP tools=3; two-filament inspect and actual submit/status PASS:",status["report"]["time_saved_percent"],flush=True)

def verify_rest():
    token=secrets.token_urlsafe(32)
    with Jobs(ROOT,locate_engine()) as jobs:
        with make_server(jobs,token,0) as server:
            t=Thread(target=server.serve_forever,daemon=True);t.start()
            port=server.server_port
            def req(method,path,body=None,auth=True):
                c=http.client.HTTPConnection("127.0.0.1",port,timeout=10)
                headers={"Content-Type":"application/json"}
                if auth:headers["Authorization"]="Bearer "+token
                c.request(method,path,body=json.dumps(body) if body is not None else None,headers=headers)
                r=c.getresponse();data=json.loads(r.read());c.close();return r.status,data
            try:
                assert req("GET","/health",auth=False)[0]==401
                assert req("GET","/health")[1]["offline_only"]
                assert req("POST","/inspect",{"path":"../not-authorized.3mf"})[0]==400
                code,ins=req("POST","/inspect",{"path":"runs/ams-rigid-v1/best.3mf"});assert code==200 and ins["filament_ids"]==[1,2]
                code,start=req("POST","/jobs",{"input":FIXTURE,"orientations":["original","x90"],"allow_warnings":True,"search":"full","budget":4});assert code==202
                for _ in range(90):
                    code,status=req("GET","/jobs/"+start["job_id"])
                    if status["status"] not in ("queued","running"):break
                    time.sleep(.5)
                assert status["status"]=="complete",status
                assert status["report"]["winner"]=="x90",status
                assert status["report"]["search"]=="full" and len(status["report"]["candidates"])==4,status
                print("REST health/auth/path/inspect/submit/status + actual slice PASS:",status["report"]["time_saved_percent"],flush=True)
            finally:server.shutdown();t.join()

if __name__=="__main__":
    asyncio.run(verify_mcp());verify_rest()
