#!/usr/bin/env python3
import argparse,json,os,datetime,subprocess,sys,uuid,hashlib,time,copy,contextlib
def project_root():
 try:
  d=os.path.abspath(subprocess.check_output(['git','rev-parse','--git-common-dir'],text=True,stderr=subprocess.DEVNULL).strip())
  return os.path.dirname(d) if os.path.basename(d)=='.git' else d
 except Exception: return os.getcwd()
PR=project_root()
_SD=os.environ.get('WF_BUILD_STATE_DIR','')
ROOT=os.path.abspath(os.path.expanduser(_SD)) if _SD else os.path.join(os.path.expanduser('~/.claude/wf-build/state'),os.path.basename(PR)+'-'+hashlib.sha256(PR.encode()).hexdigest()[:8])
CUR=os.path.join(ROOT,'current-task.json')
FUP=os.path.join(ROOT,'followups.json')
CHILDREN=os.path.join(ROOT,'children.json')
OPEN_FUP=('pending','blocked','ejected','offloaded')
if os.environ.get('WF_BUILD_CHILD')=='1' and not _SD:
 sys.stderr.write('wf_build: WF_BUILD_CHILD=1 requires WF_BUILD_STATE_DIR\n'); raise SystemExit(2)
def pid_alive(pid):
 if not isinstance(pid,int) or isinstance(pid,bool) or pid<=0: return False
 if os.name=='nt':
  import ctypes
  from ctypes import wintypes
  k=ctypes.WinDLL('kernel32',use_last_error=True)
  k.OpenProcess.restype=wintypes.HANDLE; k.OpenProcess.argtypes=[wintypes.DWORD,wintypes.BOOL,wintypes.DWORD]
  k.GetExitCodeProcess.argtypes=[wintypes.HANDLE,ctypes.POINTER(wintypes.DWORD)]; k.CloseHandle.argtypes=[wintypes.HANDLE]
  h=k.OpenProcess(0x1000,False,pid)
  if not h: return ctypes.get_last_error()==5
  try:
   c=wintypes.DWORD()
   return bool(k.GetExitCodeProcess(h,ctypes.byref(c))) and c.value==259
  finally: k.CloseHandle(h)
 try: os.kill(pid,0)
 except PermissionError: return True
 except OSError: return False
 return True
def _read(p):
 try:
  with open(p,encoding='utf-8') as f: return f.read()
 except OSError: return None
def _unlink(p):
 for i in range(200):
  try: return os.unlink(p)
  except FileNotFoundError: return
  except PermissionError: time.sleep(0.01)
def _stale(lp,raw,stale):
 try: d=json.loads(raw); pid,t=d['pid'],float(d['time'])
 except Exception:
  try: return time.time()-os.path.getmtime(lp)>stale
  except OSError: return False
 return (not pid_alive(pid)) or time.time()-t>stale
@contextlib.contextmanager
def file_lock(path,stale=120,timeout=60):
 lp=path+'.lock'; os.makedirs(os.path.dirname(os.path.abspath(lp)),exist_ok=True)
 mine=json.dumps({'pid':os.getpid(),'time':time.time()}); end=time.time()+timeout
 while True:
  try:
   fd=os.open(lp,os.O_CREAT|os.O_EXCL|os.O_WRONLY)
   try: os.write(fd,mine.encode('utf-8'))
   finally: os.close(fd)
   break
  except (FileExistsError,PermissionError):
   raw=_read(lp)
   if raw is not None and _stale(lp,raw,stale):
    br=lp+'.'+uuid.uuid4().hex+'.broken'
    try: os.rename(lp,br)
    except OSError: br=None
    if br:
     if _read(br)!=raw:
      try:
       if os.name=='nt': os.rename(br,lp)
       else: os.link(br,lp)
      except OSError: pass
     _unlink(br)
     continue
   if time.time()>=end: raise SystemExit('Timed out waiting for lock '+lp)
   time.sleep(0.05)
 try: yield
 finally:
  if _read(lp)==mine: _unlink(lp)
def atomic_write_json(path,data):
 os.makedirs(os.path.dirname(os.path.abspath(path)),exist_ok=True)
 tmp=path+'.'+uuid.uuid4().hex+'.tmp'
 try:
  with open(tmp,'w',encoding='utf-8') as f: json.dump(data,f,indent=2)
  for i in range(20):
   try: os.replace(tmp,path); return
   except PermissionError:
    if os.name!='nt' or i==19: raise
    time.sleep(0.05)
 finally:
  if os.path.exists(tmp):
   try: os.unlink(tmp)
   except OSError: pass
def locked_update(path,fn,default):
 with file_lock(path):
  d=json.loads(_read(path)) if os.path.exists(path) else copy.deepcopy(default)
  r=fn(d); atomic_write_json(path,d); return r
def prune_fup(x):
 x['items']=[q for q in x['items'] if q.get('status') in OPEN_FUP]+[q for q in x['items'] if q.get('status') not in OPEN_FUP][-20:]
def load():
 os.makedirs(ROOT,exist_ok=True)
 return json.loads(_read(CUR)) if os.path.exists(CUR) else {'status':'idle','task_graph':[],'artifacts':[],'approvals':[]}
def save(x):
 x['updated_at']=datetime.datetime.now(datetime.timezone.utc).isoformat()
 atomic_write_json(CUR,x)
def load_fup():
 os.makedirs(ROOT,exist_ok=True)
 return json.loads(_read(FUP)) if os.path.exists(FUP) else {'schema_version':1,'privacy':'metadata-only; never store prompts/source/secrets/transcripts','items':[]}
def save_fup(x):
 prune_fup(x)
 x['updated_at']=datetime.datetime.now(datetime.timezone.utc).isoformat()
 atomic_write_json(FUP,x)
def main():
 p=argparse.ArgumentParser(); s=p.add_subparsers(dest='cmd',required=True)
 a=s.add_parser('init'); a.add_argument('--title',required=True)
 a=s.add_parser('add-task'); a.add_argument('--json',required=True)
 a=s.add_parser('result'); a.add_argument('--id',required=True); a.add_argument('--status',choices=['pass','fail','blocked'],required=True); a.add_argument('--evidence',default='')
 s.add_parser('ready'); s.add_parser('status'); a=s.add_parser('approve'); a.add_argument('--gate',required=True); a.add_argument('--by',required=True)
 a=s.add_parser('followup-add'); a.add_argument('--json',required=True)
 s.add_parser('followup-ready')
 a=s.add_parser('followup-result'); a.add_argument('--id',required=True); a.add_argument('--status',choices=['pass','fail','blocked','ejected','offloaded'],required=True); a.add_argument('--evidence',default=''); a.add_argument('--escalated',action='store_true')
 a=s.add_parser('child-result'); a.add_argument('--status',choices=['green','red'],required=True); a.add_argument('--summary',required=True)
 z=p.parse_args()
 if z.cmd=='child-result': return child_result(z)
 if z.cmd.startswith('followup-'):
  with file_lock(FUP): followup(z)
 else:
  with file_lock(CUR): task(z)
def child_result(z):
 if os.environ.get('WF_BUILD_CHILD')!='1': sys.stderr.write('wf_build: child-result is only valid in a child session (WF_BUILD_CHILD=1)\n'); raise SystemExit(2)
 try: rev=subprocess.check_output(['git','rev-parse','HEAD'],text=True,stderr=subprocess.DEVNULL).strip()
 except Exception: rev=None
 with file_lock(FUP): items=load_fup()['items']
 atomic_write_json(os.path.join(ROOT,'result.json'),{'status':z.status,'head_sha':rev,'summary':z.summary,'new_followups':[q for q in items if q.get('status')=='pending']})
def task(z):
 x=load()
 if z.cmd=='init':
  try: rev=subprocess.check_output(['git','rev-parse','HEAD'],text=True,stderr=subprocess.DEVNULL).strip()
  except Exception: rev=None
  x={'status':'planning','task_id':str(uuid.uuid4()),'title':z.title,'base_revision':rev,'task_graph':[],'artifacts':[],'approvals':[]}; save(x)
 elif z.cmd=='add-task':
  t=json.loads(z.json); required=['id','role','title','dependencies','owned_paths','forbidden_paths','acceptance','verify']
  miss=[k for k in required if k not in t]
  if miss: raise SystemExit('Missing task fields: '+','.join(miss))
  if any(set(t['owned_paths']) & set(q.get('owned_paths',[])) for q in x['task_graph']): raise SystemExit('Overlapping owned paths are forbidden')
  t['status']='pending'; x['task_graph'].append(t); save(x)
 elif z.cmd=='result':
  t=next((q for q in x['task_graph'] if q['id']==z.id),None)
  if not t: raise SystemExit('Unknown task')
  t['status']=z.status; t['evidence']=z.evidence; save(x)
 elif z.cmd=='ready':
  done={q['id'] for q in x['task_graph'] if q.get('status')=='pass'}
  print(json.dumps([q for q in x['task_graph'] if q.get('status')=='pending' and set(q['dependencies'])<=done],indent=2))
 elif z.cmd=='approve': x['approvals'].append({'gate':z.gate,'by':z.by,'time':datetime.datetime.now(datetime.timezone.utc).isoformat()}); save(x)
 else: print(json.dumps(x,indent=2))
def followup(z):
 if z.cmd=='followup-add':
  f=load_fup(); t=json.loads(z.json); required=['id','objective','worker_class','owned_paths','forbidden_paths','acceptance','verify','risk']
  miss=[k for k in required if k not in t]
  if miss: raise SystemExit('Missing follow-up fields: '+','.join(miss))
  if t['risk'] not in ('R0','R1'): raise SystemExit('R2+ follow-ups must run the full wf-build workflow, not the fast lane')
  if not t['verify'] or not t['owned_paths']: raise SystemExit('fast-lane packet requires non-empty owned_paths and verify')
  if any(q['id']==t['id'] for q in f['items']): raise SystemExit('Duplicate follow-up id')
  t.setdefault('lane','fast'); t.setdefault('status','pending'); t.setdefault('retry_limit',1); f['items'].append(t); save_fup(f)
 elif z.cmd=='followup-ready':
  f=load_fup(); print(json.dumps([q for q in f['items'] if q.get('status')=='pending'],indent=2))
 elif z.cmd=='followup-result':
  f=load_fup(); t=next((q for q in f['items'] if q['id']==z.id),None)
  if not t: raise SystemExit('Unknown follow-up')
  t['status']=z.status; t['evidence']=z.evidence; t['escalated']=bool(z.escalated); save_fup(f)

if __name__=='__main__': main()
