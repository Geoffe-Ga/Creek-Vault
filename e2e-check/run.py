"""Run an installed Creek end to end with a real model, and say what landed where."""
import asyncio, base64, json, os, re, subprocess, sys, time
from collections import Counter
from pathlib import Path
CREEK, PY, SRC, VAULT, OUT = sys.argv[1], sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4]), Path(sys.argv[5])
STAGES = sys.argv[6].split(',') if len(sys.argv) > 6 else ['cli','mcp']
SLOW = os.environ.get('PATIENT') == '1'   # lift Creek's fixed 30 s wait on slow hardware
SHIM = "import creek.classify.llm.providers as p, sys; p.OllamaProvider.REQUEST_TIMEOUT=1500.0; "
OUT.mkdir(parents=True, exist_ok=True); steps=[]
ENV={**os.environ,'NO_COLOR':'1','COLUMNS':'200','TQDM_DISABLE':'1'}
def creek_cmd(): return [PY,'-c',SHIM+"from creek.main import main; sys.argv=['creek']+sys.argv[1:]; main()"] if SLOW else [CREEK]
def server_cmd(*a): return [PY,'-c',SHIM+"from creek_mcp.server import main; main(sys.argv[1:])",*a] if SLOW else [str(Path(CREEK).with_name('creek-tools-mcp')),*a]
def snap(v=None):
    v=v or VAULT; return {str(p.relative_to(v)):p.stat().st_mtime_ns for p in v.rglob('*') if p.is_file() and '/audit/' not in str(p) and '/locks/' not in str(p)}
def record(name, before, ok, secs, tail):
    after=snap(); new=sorted(set(after)-set(before)); grew=Counter(str(Path(n).parent) for n in new if n.endswith('.md') and not Path(n).name.startswith(('_','.')))
    steps.append(dict(step=name,ok=ok,secs=round(secs,1),new=new,grew=grew,tail=tail)); (OUT/'steps.json').write_text(json.dumps(steps,indent=1))
    print(f"\n### {'ok  ' if ok else 'FAIL'} {name} ({secs:.0f}s) new notes: {dict(grew)}"); print('\n'.join('   | '+l[:240] for l in tail[-14:]),flush=True)
def cli(*a, name=None, stdin=None, expect=0, vault=True):
    b=snap(); t=time.time(); args=[*a]+(['--vault',str(VAULT)] if vault else [])
    r=subprocess.run(creek_cmd()+args,capture_output=True,text=True,cwd='/',env=ENV,input=stdin)
    record(name or 'creek '+' '.join(a), b, r.returncode==expect, time.time()-t, [f'exit {r.returncode}',*(r.stdout+'\n'+r.stderr).strip().splitlines()]); return r
def keep(name):
    import shutil; shutil.copytree(VAULT,OUT/name,dirs_exist_ok=True,ignore=shutil.ignore_patterns('locks','*.npy','*.npz'))
def frags():
    import yaml; out=[]
    for p in (VAULT/'01-Fragments').rglob('*.md'):
        t=p.read_text(); 
        if t.startswith('---'): out.append((p,yaml.safe_load(t.split('---',2)[1]) or {}))
    return out
def fid(title): return next(m['id'] for _,m in frags() if m.get('title')==title)
def run_cli():
    cli('init'); (VAULT/'00-Creek-Meta/creek_config.yaml').exists()
    model=os.environ.get('MODEL')
    if model:
        c=VAULT/'00-Creek-Meta/creek_config.yaml'; c.write_text(re.sub(r'(?m)^    model: null',f'    model: {model}',c.read_text(),count=1))
    cli('doctor'); cli('process','--source',str(SRC/'inbox'),'--yes'); cli('process','--source',str(SRC/'inbox'),'--yes',name='creek process again, nothing changed')
    for typ,sub in [('chatgpt','exports/chatgpt'),('claude','exports/claude'),('discord','exports/discord'),('substack','exports/substack')]:
        cli('ingest','--type',typ,'--input',str(SRC/sub),'--yes')
    import shutil
    for typ in ('claude','chatgpt'): shutil.copytree(SRC/'exports'/typ,SRC/f'exports/{typ}-later',dirs_exist_ok=True); cli('ingest','--type',typ,'--input',str(SRC/f'exports/{typ}-later'),'--yes',name=f'creek ingest a later {typ} export, same chats')
    cli('classify','--method','llm'); 
    m=Counter((x.get('frequency') or {}).get('primary') for _,x in frags()); print('   frequencies',dict(m)); print('   methods',Counter(x.get('classification_method') for _,x in frags()))
def run_cli2():
    for k in ('embeddings','eddies','threads'): cli('link','--method',k)
    # a page removed from the journal between two ingests
    cli('ingest','--type','markdown','--input',str(SRC/'removed'),'--yes'); (SRC/'removed/gone.md').unlink(); cli('ingest','--type','markdown','--input',str(SRC/'removed'),'--yes',name='creek ingest again after a page was deleted')
    for k in ('decisions','voice','fingerprint','lexicon','rhetorical-patterns','mode-profiles','paradox','synchronicity','unnamed','tags'): cli('report','--type',k)
    active=sorted((VAULT/'08-Decisions/Active').glob('*.md'))
    if active:
        n=active[0]; n.write_text(re.sub(r'(?m)^status:.*','status: enacted',n.read_text(),count=1)); cli('report','--type','decisions',name='creek report decisions after one was completed')
    for per in ('weekly','monthly'): cli('report','--type','wavelength','--period',per)
    for target in ('thread','eddy','praxis','paradox','unnamed','draft','ai-as-user','observation'):
        cli('save','--target',target,'--title',f'Saved {target}','--tier','open',stdin=f'A made-up answer kept as {target}. The week felt like a rising wave.\n')
    cli('save','--target','observation','--title','Private one','--tier','intimate',stdin='Something only I should read.\n',name='creek save intimate')
    cli('compost','scan'); cli('fill','--with-compost'); cli('index')
    try: f=fid('First ripe tomatoes'); cli('compile',f,'--target-kind','frequency_index','--target-id','frequency-f5','--target-title','F5 index')
    except StopIteration: print('no fragment to compile')
    cli('skills','generate','--generate'); cli('mine','--include-tier','personal'); cli('draft','--include-tier','personal'); cli('mission','--include-tier','personal'); cli('author','--query','what does the garden teach me?','--include-tier','personal'); cli('state'); cli('lint'); cli('review',stdin='q\n')
    cli('voice-authenticity'); cli('clean','report'); cli('redact','--scan','--source',str(SRC/'inbox'),'--report')
def run_cli3():
    # the commands a new person meets later: cleaning, scheduling, erasing
    for a in (('broken-links',),('duplicates',),('orphans',),('stale-reviews','--age-days','0')): cli('clean',*a)
    cli('link','--method','threads',name='creek link threads again, regrouped'); cli('archive-superseded'); cli('archive-superseded','--apply'); cli('compost','rewrite'); cli('compost','calibrate'); cli('reset-stand-ins','--dry-run'); cli('skills','sync'); cli('state-budget')
    j=sorted((VAULT/'01-Fragments/Journal').glob('*.md'))[0]; cli('voice-check',str(j)); cli('discord','--mode','data_package','--package',str(SRC/'exports/discord')); cli('gdrive','--check')
    cli('sync','--tier','A','--dry-run'); cli('sync','--tier','B','--dry-run'); 
    c=VAULT/'00-Creek-Meta/creek_config.yaml'; (SRC/'personal/journal').mkdir(parents=True,exist_ok=True); (SRC/'personal/journal/late.md').write_text('---\ndate: 2026-12-10\n---\n# Late page\n\nDear diary, the pump works again. I am tired and glad.\n')
    c.write_text(re.sub(r'(?m)^source_drive: .*',f'source_drive: {SRC}',c.read_text(),count=1))
    cli('sync','--tier','A'); cli('sync','--tier','B','--yes'); cli('sync','--status')
    for h in ('launchd','systemd'): cli('sync','--install-schedule',h,'--schedule-out-dir',str(OUT/h)); [print(f'--- {f.name}\n{f.read_text()}') for f in sorted((OUT/h).glob('*tier-a*'))]
    unit=next((OUT/'systemd').glob('*tier-a.service')).read_text(); line=re.search(r'(?m)^ExecStart=(.*)$',unit)[1]
    r=subprocess.run(['env','-i','HOME='+os.environ['HOME'],'sh','-c',line],capture_output=True,text=True,cwd='/'); b=snap(); record('the schedule, started with an empty environment',b,r.returncode==0,0,(r.stdout+r.stderr).splitlines())
def run_purge():
    x=frags()[0][1]['id']; cli('purge','fragment',x,'--dry-run'); cli('purge','fragment',x,'--yes'); print('   gone:', all(x not in p.read_text(errors='replace') for p in VAULT.rglob('*.md')))
    cli('purge','source','discord','--yes'); cli('purge','source','--source-path','plants','--match','substring','--yes'); cli('purge','daterange','2026-05-01','2026-06-30','--yes'); cli('purge','classifications','--yes')
    cli('purge','vault',name='creek purge vault, no one there to confirm',expect=1); cli('purge','vault','--force-non-interactive','--confirm-text','I understand this is irreversible'); print('   notes left:',len(frags()))
def matrix():
    T=Path(os.environ['TEMPLATE']); rows=[]
    for d in sorted(p for p in T.rglob('*') if p.is_dir()):
        rel=str(d.relative_to(T)); 
        if rel.startswith('00-'): n=[p for p in (VAULT/rel).rglob('*') if p.is_file() and p.name!='.gitkeep']
        else: n=[p for p in (VAULT/rel).glob('*.md') if not p.name.startswith(('_','.'))]
        deep=[p for p in (VAULT/rel).rglob('*.md') if not p.name.startswith(('_','.'))]
        rows.append((rel,len(n),len(deep)))
    print('\n=== FOLDERS (notes directly inside, notes at any depth)'); [print(f"{'FILLED' if r[2] else 'EMPTY '} {r[0]} {r[1]} {r[2]}") for r in rows]; (OUT/'folders.json').write_text(json.dumps(rows))
def show(limit=1500):
    print('\n=== WHAT LANDED')
    for p in sorted(VAULT.rglob('*.md')):
        r=str(p.relative_to(VAULT))
        if r.startswith(('00-','01-','creek-skills','AGENTS')) or p.name.startswith('_'): continue
        t=p.read_text(); print(f'\n--- {r}\n{t[:limit]}')
def show_frags():
    for l in sorted((VAULT/'00-Creek-Meta/Processing-Log').glob('lint*.md')): print(f'\n=== LINT {l.name}\n'+l.read_text()[:9000])
    print('\n=== CLASSIFIED')
    for p,m in sorted(frags(),key=lambda x:str(x[0])):
        w=m.get('wavelength') or {}; v=m.get('voice') or {}
        print('|'.join(str(x) for x in (p.relative_to(VAULT/'01-Fragments'),m.get('title'),(m.get('frequency') or {}).get('primary'),w.get('phase'),w.get('mode'),w.get('orientation'),w.get('dosage'),v.get('voice_register'),v.get('confidence'),(m.get('source') or {}).get('author'),m.get('voice_weight'),m.get('praxis_potential'),m.get('praxis_type'),m.get('privacy_tier'),m.get('threads'),m.get('eddies'),m.get('created'))))
def originals(when):
    d=VAULT/'01-Fragments/Images/Originals'; print(f'\n=== ORIGINALS {when}:',sorted(p.name for p in d.glob('*')) if d.exists() else 'none')
def links():
    # Obsidian opens a file by its name alone, so follow every link that way
    files={p.stem.casefold() for p in VAULT.rglob('*.md')}|{p.name.casefold() for p in VAULT.rglob('*') if p.is_file()}; bad=Counter(); good=0; where={}
    for p in VAULT.rglob('*.md'):
        r=str(p.relative_to(VAULT))
        if r.startswith(('00-','creek-skills')): continue
        t=re.sub(r'(?s)```.*?```|`[^`\n]*`','',p.read_text(errors='replace'))
        for x in re.findall(r'\[\[([^\]|#^]+)',t):
            n=x.strip().split('/')[-1].casefold()
            if n in files: good+=1
            else: bad[r.split('/')[0]+'/'+(r.split('/')[1] if r.count('/')>1 else '')]+=1; where.setdefault(r,x)
    print(f'\n=== LINKS open {good}, open nothing {sum(bad.values())}: {dict(bad)}'); [print('  ',k,'->',v) for k,v in list(where.items())[:25]]
async def mcp_calls():
    from mcp import ClientSession, StdioServerParameters; from mcp.client.stdio import stdio_client
    tok='Zq3-'+'k7Lm9Xw2Vb8Nc4Rt6Yp1Hs5Jd0Gf3Ae'; cmd=server_cmd('--vault',str(VAULT))
    params=StdioServerParameters(command=cmd[0],args=cmd[1:],cwd='/tmp',env={**ENV,'CREEK_MCP_CONSUMER':'claude-desktop','CREEK_MCP_ELEVATED_TOKEN':tok})
    async with stdio_client(params) as (r,w), ClientSession(r,w) as s:
        await s.initialize(); listed=[t.name for t in (await s.list_tools()).tools]; seen=set()
        async def call(name,label='',want='ok',**a):
            seen.add(name); b=snap(); t=time.time()
            try:
                x=await s.call_tool(name,a); txt=x.content[0].text if x.content else ''; 
                try: j=json.loads(txt)
                except Exception: j={'raw':txt}
                jid=j.get('job_id') if isinstance(j,dict) and j.get('status')=='accepted' else None
                while jid and time.time()-t<3000:
                    await asyncio.sleep(15); y=await s.call_tool('creek.jobs.read',{'job_id':jid,'privacy_tier_ceiling':'personal'}); j=json.loads(y.content[0].text)
                    if j.get('state') not in ('running','queued','accepted'): break
                if jid: j={'after_job':True,**j}; j['status']='ok' if j.get('state') in ('succeeded','completed','done','ok') else 'job '+str(j.get('state'))
                st=j.get('status') if isinstance(j,dict) else None; ok=(not x.isError) and (st in (want if isinstance(want,tuple) else (want,)))
            except Exception as e: j={'exception':repr(e)}; ok=False
            record(f'{name} {label}'.strip(),b,ok,time.time()-t,json.dumps(j,indent=1).splitlines()); return j
        P=dict(privacy_tier_ceiling='personal')
        await call('creek.handshake',**P); await call('creek.wheel',**P)
        keep('vault-new')
        J=await call('creek.journal',content='Today the rain came and I felt lighter than I have all week.',external_id='j1',tier='personal',**P)
        await call('creek.reflect',content='I keep putting off the call to my brother and I do not know why.',**P)
        await call('creek.reflect','(a saved entry)',entry_ref=J.get('fragment_id'),**P)
        U=SRC/'uploads'
        only=[k for k in os.environ.get('ONLY_KINDS','').split() if k]
        for f in sorted(x for x in U.glob('*') if not only or x.name.split('--')[0] in only): await call('creek.upload',f.name,want=('ok','accepted','manifest'),filename=f.name,content_base64=base64.b64encode(f.read_bytes()).decode(),external_id='u:'+f.name,tier='personal',**P)
        import shutil; shutil.copytree(SRC/'mcp-ingest',VAULT/'00-Creek-Meta/Inbound/batch')
        await call('creek.redact.scan',want=('ok','empty'),input_path='00-Creek-Meta/Inbound/batch',**P)
        await call('creek.ingest',source_type='markdown',input_path='00-Creek-Meta/Inbound/batch',**P)
        await call('creek.classify',**P); e=await call('creek.classify.entry',entry_ref=J.get('fragment_id'),**P)
        for m in ('embeddings','eddies','threads'): await call('creek.link',m,method=m,**P)
        for k in ('tags','unnamed','voice','fingerprint','decisions','lexicon','rhetorical-patterns','mode-profiles','paradox','synchronicity','wavelength'): await call('creek.report',k,report_type=k,**({'period':'monthly'} if k=='wavelength' else {}),**P)
        await call('creek.reflect','(beside past notes)',content='I watered the tomato bed this morning and felt strong and steady. I decide what happens here. I want to keep this feeling when the job in Portland comes up again.',**P); await call('creek.skills.refresh',**P); await call('creek.state.render',**P); await call('creek.state.read',**P); await call('creek.lint',**P)
        await call('creek.mine',**P); await call('creek.draft',**P); await call('creek.author','dry run',query='what does the garden teach me?',dry_run=True,**P); await call('creek.author',query='what does the garden teach me?',**P)
        await call('creek.revoice','(plain question)',want=('ok','refused'),text='I think that we should leverage our synergies in order to optimise the garden, because consistent inputs yield consistent outputs over the long term.',**P); await call('creek.revoice',want=('ok','refused'),text='The garden is a system that requires consistent inputs.',**P); await call('creek.mission',**P)
        for tg in ('thread','eddy','praxis','paradox','unnamed','draft','ai-as-user','observation'): await call('creek.save',tg,target=tg,body=f'Kept from a chat as {tg}.',title=f'Chat {tg}',tier='open',**P)
        d=await call('creek.drafts.read',**P); await call('creek.praxis.read',**P); await call('creek.jobs.read','unknown id',want=('refused','error','not_found'),job_id='nope',**P)
        ids=[m['id'] for _,m in frags()][:2]; await call('creek.compile',fragment_ids=ids,target_kind='frequency_index',target_id='frequency-f7',target_title='F7 index',**P)
        x=[m['id'] for _,m in frags()][-1]
        await call('creek.purge.fragment','dry run',fragment_id=x,auth_token=tok,dry_run=True); await call('creek.purge.fragment',fragment_id=x,auth_token=tok,dry_run=False)
        await call('creek.purge.source','dry run',source_type='image_ocr',auth_token=tok,dry_run=True); await call('creek.purge.daterange','dry run',start='2020-01-01',end='2020-12-31',auth_token=tok,dry_run=True)
        await call('creek.purge.classifications','dry run',auth_token=tok,dry_run=True); await call('creek.purge.vault','dry run',confirm_vault_path=str(VAULT),auth_token=tok,dry_run=True)
        keep('vault-assistant')
        if os.environ.get('DESTROY')=='1':
            show_frags(); links(); matrix(); show(700); originals('before'); await call('creek.purge.source',source_type='image_ocr',auth_token=tok,dry_run=False); originals('after'); await call('creek.purge.daterange',start='2020-01-01',end='2025-12-31',auth_token=tok,dry_run=False); await call('creek.purge.classifications',auth_token=tok,dry_run=False); await call('creek.purge.vault',confirm_vault_path=str(VAULT),auth_token=tok,dry_run=False)
        print('\nTOOLS NEVER CALLED:',sorted(set(listed)-seen)); 

def run_api():
    # the letters and the other calls an app makes, over HTTP on this computer
    import urllib.request, urllib.error, secrets
    tok=secrets.token_urlsafe(32); cfg=VAULT/'00-Creek-Meta/creek_config.yaml'
    code="import creek.classify.llm.providers as p; p.OllamaProvider.REQUEST_TIMEOUT=1500.0\nimport creek_mcp.httpapi.cli as c, sys, pathlib\nreal=c.create_app\nc.create_app=lambda **k: real(timeout_seconds=1500.0,vault_path=pathlib.Path(sys.argv.pop()),**k)\nc.main(sys.argv[1:-1])"
    env={**ENV,'CREEK_MCP_CONSUMER_TOKENS':'desk='+tok}
    log=open(OUT/'api.log','w'); srv=subprocess.Popen([PY,'-c',code,'--config',str(cfg),'--port','8823',str(VAULT)],env=env,stdout=log,stderr=log,cwd='/')
    time.sleep(12); minor=[None]
    def req(name,method,path,body=None,want=(200,201,202)):
        b=snap(); t=time.time(); h={'Authorization':'Bearer '+tok,'X-Creek-Tier-Ceiling':'personal','Content-Type':'application/json'}
        if minor[0]: h['X-Creek-Contract-Version']=minor[0]
        q=urllib.request.Request('http://127.0.0.1:8823'+path,method=method,headers=h,data=None if body is None else json.dumps(body).encode())
        try:
            with urllib.request.urlopen(q,timeout=1700) as r: st,txt=r.status,r.read().decode()
        except urllib.error.HTTPError as e: st,txt=e.code,e.read().decode()
        except Exception as e: st,txt=0,repr(e)
        try: j=json.loads(txt)
        except Exception: j={'raw':txt[:2000]}
        record('api '+name,b,st in want,time.time()-t,[f'HTTP {st}',*json.dumps(j,indent=1).splitlines()]); return j
    c=req('capabilities','GET','/v1/capabilities'); minor[0]=c.get('contract_minor')
    entry='I said no to a second meeting today and then felt guilty all evening. I watered the tomato bed and it helped. I want to be someone who can rest without earning it.'
    req('journal entry','PUT','/v1/journal-entries/day-1',dict(content=entry,tier='personal'))
    req('reflection','POST','/v1/reflections',dict(content=entry))
    note=dict(kind='question',anchor_text='rest without earning it',note='What would rest look like if nobody had to approve it?')
    req('letter','POST','/v1/letters/letter-1',dict(content=entry,note=note,tier='personal',title='On rest'))
    course=[dict(frequency=f,title=t,text=x) for f,t,x in [('F1','Survival','The body asks for food, sleep and safety first.'),('F2','Belonging','We learn who we are among people who keep us.'),('F3','Power','Saying no is a way of finding where you end and others begin.'),('F4','Order','Rules carry us when feeling cannot.'),('F5','Achievement','The one who measures can also rest from measuring.'),('F6','Care','Guilt is sometimes care with nowhere to go.'),('F7','Systems','A tired person is one part of a tired system.'),('F8','Inner voice','Some answers come before the question ends.')]]
    req('letter beside the course','POST','/v1/letters/letter-2',dict(content=entry,note=note,tier='personal',title='On rest, again',course=course,journal_external_id='day-1'))
    req('letter for a hard day','POST','/v1/letters/letter-3',dict(content='It was a heavy day. I cried in the car and then made soup.',note=dict(kind='witness',anchor_text='made soup',note='You fed yourself anyway.'),tier='personal',title='Soup',care=True))
    req('read a letter back','GET','/v1/voice-drafts/letter-1'); req('practices','GET','/v1/praxis'); req('what Creek has done','GET','/v1/pipeline/status'); req('wheel','GET','/v1/wheel')
    keep('vault-letters'); srv.terminate(); print((OUT/'api.log').read_text()[-3000:])
if 'cli1' in STAGES: run_cli(); show_frags(); links(); matrix(); originals('after import'); cli('lint'); cli('purge','source','image_ocr','--yes'); originals('after the pictures were erased')
if 'cli2' in STAGES: run_cli2(); run_cli3(); show_frags(); links(); matrix(); show(); run_purge()
if 'whole' in STAGES:
    run_cli(); keep('vault-filled'); run_cli2(); keep('vault-cli'); links(); matrix(); run_api(); run_cli3(); keep('vault-cli-later'); show_frags(); links()
    first={m['id']:(m.get('frequency') or {}).get('primary') for _,m in frags()}; run_purge()
if 'api' in STAGES: run_api()
if 'first' in STAGES:
    cli('init'); cli('doctor'); cli('process','--source',str(SRC/'removed'),'--yes'); show_frags()
if 'mcp' in STAGES:
    if not VAULT.exists():
        cli('init'); model=os.environ.get('MODEL')
        if model: c=VAULT/'00-Creek-Meta/creek_config.yaml'; c.write_text(re.sub(r'(?m)^    model: null',f'    model: {model}',c.read_text(),count=1))
    asyncio.run(mcp_calls()); show_frags(); links(); matrix(); show(700)
print('\n=== SUMMARY'); [print(('ok   ' if s['ok'] else 'FAIL ')+f"{s['secs']:>7}s "+s['step']) for s in steps]
