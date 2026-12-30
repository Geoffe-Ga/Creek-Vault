"""Sort made-up essays with an installed Creek, splitting on. split_check.py <creek> <file> <id...>"""
import json, os, re, subprocess, sys, tempfile, time
from pathlib import Path
import yaml
creek, file, ids = sys.argv[1], sys.argv[2], sys.argv[3:]
src, vault = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())/'v'
def run(*a):
    t = time.time(); r = subprocess.run([creek, *a, '--vault', str(vault)], capture_output=True, text=True, env={**os.environ, 'NO_COLOR': '1', 'COLUMNS': '160'})
    print('$ creek', *a, '->', r.returncode, round(time.time()-t), 's\n', '\n '.join((r.stdout+r.stderr).splitlines()[-6:]), flush=True)
def notes(tag):
    for p in sorted((vault/'01-Fragments').rglob('*.md')):
        h, b = p.read_text().split('---', 2)[1:]; m = yaml.safe_load(h); w = m['wavelength']
        print('ROW', json.dumps(dict(arm=tag, id=m['title'], level=m['level'], phase=w['phase'], dosage=w['dosage'], frequency=m['frequency']['primary'], words=len(b.split()), first=' '.join(b.split()[:6]), kids=len(m['child_ids']), at=str(m.get('classified_at')), method=m.get('classification_method'))), flush=True)
for x in yaml.safe_load((Path(__file__).parent/file).read_text()):
    if x['id'] not in ids: continue
    body = '\n\n'.join(p[1] for p in x['paragraphs']) if 'paragraphs' in x else x['body']
    (src/f"{x['id']}.md").write_text(f"---\ntitle: \"{x['id']} {x['title']}\"\ndate: 2026-12-20\n---\n{body}\n")
run('init'); c = vault/'00-Creek-Meta/creek_config.yaml'; t = c.read_text()
t = re.sub(r'(?m)^    model: null', f"    model: {os.environ['MODEL']}", t, count=1).replace("request_timeout_seconds: null", "request_timeout_seconds: 1500", 1); c.write_text(t)
run('ingest', '--type', 'markdown', '--input', str(src), '--yes'); run('classify', '--reatomize'); notes('first'); run('classify', '--reatomize'); notes('again')
print(open('/tmp/looks.log').read())
