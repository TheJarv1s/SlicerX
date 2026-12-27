"""Portable real-engine CLI/MCP/REST smoke test, without any printer connection.

Use a small native 3MF or generate a one-color cube using three exported
profiles. All copies and job reports are retained in a new --work directory.
"""
import argparse
import asyncio
import http.client
import json
import os
import secrets
import shutil
import sys
import time
from pathlib import Path
from threading import Thread
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from slicerx.engine import optimize
from slicerx.jobs import Jobs
from slicerx.rest import make_server
from slicerx.cli import locate_engine


def unpack(r):
    if r.isError:raise RuntimeError(str(r.content))
    v=r.structuredContent
    if isinstance(v,dict) and set(v)=={"result"}:return v["result"]
    if v is not None:return v
    return json.loads(r.content[0].text)


def cube_stl(path):
    # Original 12-triangle, manifold 12 x 8 x 4 mm box; no downloaded model.
    v=[(0,0,0),(12,0,0),(12,8,0),(0,8,0),(0,0,4),(12,0,4),(12,8,4),(0,8,4)]
    faces=[(0,2,1),(0,3,2),(4,5,6),(4,6,7),(0,1,5),(0,5,4),(1,2,6),(1,6,5),(2,3,7),(2,7,6),(3,0,4),(3,4,7)]
    with path.open('x',encoding='ascii') as f:
        f.write('solid slicerx-smoke\n')
        for face in faces:
            f.write('facet normal 0 0 0\nouter loop\n')
            for i in face:f.write('vertex %s %s %s\n'%v[i])
            f.write('endloop\nendfacet\n')
        f.write('endsolid slicerx-smoke\n')


def verify_result(status,root,expected_filaments,expected_winner):
    assert status['status']=='complete',status
    report=status['report'];assert report['search']=='full',status
    assert 1<=len(report['candidates'])<=4,status
    if expected_winner is not None:assert report['winner']==expected_winner,status
    best=Path(report['best_3mf']).resolve();assert best.is_file() and best.is_relative_to(root)
    candidate=next(c for c in report['candidates'] if c['orientation']==report['winner'])
    assert not candidate['error'] and candidate['metrics']
    assert candidate['metrics']['filament_ids']==expected_filaments,status
    return best.relative_to(root).as_posix(),report


def req_body(timeout):
    return {'input':'fixture.3mf','orientations':['original','x90'],'allow_warnings':True,'search':'full','budget':4,'timeout':timeout}


async def verify_mcp(root,exe,expected_filaments,expected_winner,timeout):
    params=StdioServerParameters(command=sys.executable,args=['-B','-m','slicerx.mcp_server'],
        env={**os.environ,'SLICERX_WORKSPACE':str(root),'SLICERX_ORCA':str(exe)},cwd=str(root))
    async with stdio_client(params) as (read,write):
        async with ClientSession(read,write) as session:
            await session.initialize()
            tools={t.name for t in (await session.list_tools()).tools}
            expected_tools={'slicerx_submit','slicerx_status','slicerx_inspect','slicerx_doctor','slicerx_plan','slicerx_verify','slicerx_diff'}
            assert tools==expected_tools,tools
            doc=unpack(await session.call_tool('slicerx_doctor',{}))
            assert doc['ok'],doc
            plan=unpack(await session.call_tool('slicerx_plan',req_body(timeout)))
            assert plan['stage1_orientations'],plan
            start=unpack(await session.call_tool('slicerx_submit',req_body(timeout)))
            deadline=time.monotonic()+timeout*9+60
            while time.monotonic()<deadline:
                status=unpack(await session.call_tool('slicerx_status',{'job_id':start['job_id']}))
                if status['status'] not in ('queued','running'):break
                await asyncio.sleep(.5)
            assert status['status']=='complete',status
            assert 'baseline_profile' not in status['report'],status
            assert 'artifacts' in status['report'],status
            full_status=unpack(await session.call_tool('slicerx_status',{'job_id':start['job_id'],'full':True}))
            path,report=verify_result(full_status,root,expected_filaments,expected_winner)
            inspected=unpack(await session.call_tool('slicerx_inspect',{'path':path}))
            assert inspected['filament_ids']==expected_filaments and 'profile' not in inspected,inspected
            inspected_full=unpack(await session.call_tool('slicerx_inspect',{'path':path,'full':True}))
            assert inspected_full['filament_ids']==expected_filaments and 'profile' in inspected_full,inspected_full
            ver=unpack(await session.call_tool('slicerx_verify',{'target':path}))
            assert ver['ok'],ver
            print('MCP: 7 tools, doctor/plan/submit/status/inspect/verify PASS;',report['winner'],flush=True)
            return report


def verify_rest(root,exe,expected_filaments,expected_winner,timeout):
    token=secrets.token_urlsafe(32)
    with Jobs(root,exe) as jobs:
        with make_server(jobs,token,0) as server:
            t=Thread(target=server.serve_forever,daemon=True);t.start()
            port=server.server_port
            def req(method,path,body=None,auth=True):
                c=http.client.HTTPConnection('127.0.0.1',port,timeout=10)
                try:
                    headers={'Content-Type':'application/json'}
                    if auth:headers['Authorization']='Bearer '+token
                    c.request(method,path,body=json.dumps(body) if body is not None else None,headers=headers)
                    r=c.getresponse();return r.status,json.loads(r.read())
                finally:c.close()
            try:
                assert req('GET','/health',auth=False)[0]==401
                code,health=req('GET','/health');assert code==200 and health['offline_only']
                code,doc=req('GET','/doctor');assert code==200 and doc['ok'],doc
                code,plan=req('POST','/plan',req_body(timeout));assert code==200 and plan['stage1_orientations'],plan
                assert req('POST','/inspect',{'path':'../not-authorized.3mf'})[0]==400
                code,start=req('POST','/jobs',req_body(timeout));assert code==202
                deadline=time.monotonic()+timeout*9+60
                while time.monotonic()<deadline:
                    code,status=req('GET','/jobs/'+start['job_id']);assert code==200
                    if status['status'] not in ('queued','running'):break
                    time.sleep(.5)
                assert status['status']=='complete',status
                assert 'baseline_profile' not in status['report'],status
                assert 'artifacts' in status['report'],status
                code,full_status=req('GET','/jobs/'+start['job_id']+'?full=1');assert code==200
                path,report=verify_result(full_status,root,expected_filaments,expected_winner)
                code,ins=req('POST','/inspect',{'path':path})
                assert code==200 and ins['filament_ids']==expected_filaments and 'profile' not in ins,ins
                code,ins_full=req('POST','/inspect?full=1',{'path':path})
                assert code==200 and ins_full['filament_ids']==expected_filaments and 'profile' in ins_full,ins_full
                code,ver=req('POST','/verify',{'target':path})
                assert code==200 and ver['ok'],ver
                print('REST: health/auth/doctor/plan/path/submit/status/inspect/verify PASS;',report['winner'],flush=True)
                return report
            finally:server.shutdown();t.join()


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--fixture',type=Path);p.add_argument('--work',type=Path,required=True)
    p.add_argument('--orca');p.add_argument('--machine',type=Path);p.add_argument('--process',type=Path);p.add_argument('--filament',type=Path)
    p.add_argument('--expect-filaments',type=int,nargs='+',default=[1]);p.add_argument('--expect-winner');p.add_argument('--timeout',type=int,default=180)
    a=p.parse_args();exe=locate_engine(a.orca);root=a.work.resolve();root.mkdir(parents=True,exist_ok=False)
    if a.fixture:
        if a.fixture.suffix.lower()!='.3mf' or any((a.machine,a.process,a.filament)):p.error('Use a native .3mf OR exported machine/process/filament profiles')
        shutil.copyfile(a.fixture,root/'fixture.3mf')
    else:
        if not all((a.machine,a.process,a.filament)):p.error('Supply --fixture or all three exported profiles')
        cube_stl(root/'cube.stl');r=optimize(root/'cube.stl',root/'generated-fixture',exe,['original'],machine=a.machine,process=a.process,filament=a.filament,allow_warnings=True,timeout=a.timeout)
        assert r['winner'],r;shutil.copyfile(r['best_3mf'],root/'fixture.3mf')
    mcp=asyncio.run(verify_mcp(root,exe,sorted(a.expect_filaments),a.expect_winner,a.timeout));rest=verify_rest(root,exe,sorted(a.expect_filaments),a.expect_winner,a.timeout)
    (root/'transport-summary.json').write_text(json.dumps({'mcp_winner':mcp['winner'],'rest_winner':rest['winner'],'expected_filaments':sorted(a.expect_filaments),'mcp_best':mcp['best_3mf'],'rest_best':rest['best_3mf']},indent=2),encoding='utf-8')


if __name__=='__main__':main()
