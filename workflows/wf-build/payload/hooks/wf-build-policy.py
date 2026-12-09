#!/usr/bin/env python3
import sys, json, os, re, datetime, hashlib
raw=sys.stdin.read()
try: event=json.loads(raw or '{}')
except Exception: event={}
phase=sys.argv[1] if len(sys.argv)>1 else 'unknown'
text=json.dumps(event,ensure_ascii=False)
blocked=[r'(?i)git\s+push\s+--force',r'(?i)git\s+reset\s+--hard',r'(?i)terraform\s+(apply|destroy)',r'(?i)kubectl\s+delete',r'(?i)\b(drop\s+database|truncate\s+table)\b',r'(?i)curl\b.*\|\s*(ba)?sh',r'(?i)wget\b.*\|\s*(ba)?sh']
secret_paths=[r'(?i)(^|[/\\])\.env($|[./\\])',r'(?i)(^|[/\\])\.ssh([/\\]|$)',r'(?i)(credentials?|private[_-]?key|secret)[^/\\]*$']
auto=os.environ.get('WF_BUILD_AUTO')=='1'
if phase=='pre' and auto:
    # Auto mode (claude --workflow wf-build --auto): the stricter guard decides instead of the text scan. Any error denies.
    try:
        import importlib.util
        sys.dont_write_bytecode=True
        spec=importlib.util.spec_from_file_location('wf_build_auto',os.path.join(os.path.dirname(os.path.abspath(__file__)),'wf-build-auto.py'))
        guard=importlib.util.module_from_spec(spec); spec.loader.exec_module(guard)
        reason=guard.evaluate(event)
    except Exception as e: reason='wf-build auto mode: the guard could not be loaded ('+type(e).__name__+'), so the call is denied.'
    if reason:
        print(json.dumps({'hookSpecificOutput':{'hookEventName':'PreToolUse','permissionDecision':'deny','permissionDecisionReason':reason}}))
        sys.exit(0)
elif phase=='pre':
    if any(re.search(p,text) for p in blocked+secret_paths):
        print(json.dumps({'decision':'block','reason':'wf-build policy blocked a destructive, secret-bearing, or exfiltration-prone operation.'}))
        sys.exit(2)
# Metadata-only local audit; no tool input/output is persisted. Scoped per project; separate file from orchestration telemetry.
cwd=event.get('cwd') or os.getcwd()
slug=os.path.basename(cwd)+'-'+hashlib.sha256(cwd.encode()).hexdigest()[:8]
state=os.path.expanduser(os.path.join('~/.claude/wf-build/state',slug,'hook-telemetry.json'))
try:
    os.makedirs(os.path.dirname(state),exist_ok=True)
    data=json.load(open(state)) if os.path.exists(state) else {'schema_version':1,'runs':[]}
    data['runs'].append({'time':datetime.datetime.now(datetime.timezone.utc).isoformat(),'phase':phase,'tool':event.get('tool_name'),'success':event.get('success')})
    data['runs']=data['runs'][-1000:]
    with open(state,'w') as f: json.dump(data,f,indent=2)
except Exception: pass
sys.exit(0)
