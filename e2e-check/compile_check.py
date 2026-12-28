"""Compile pages from made-up notes with a real model, and time them."""
import os, re, subprocess, sys, time
from pathlib import Path
CREEK, PY, W = sys.argv[1], sys.argv[2], Path(sys.argv[3]); HERE = Path(__file__).parent; V = W/'vault'
ENV = {**os.environ, 'NO_COLOR': '1', 'COLUMNS': '180', 'TQDM_DISABLE': '1'}
def run(*a, show=12):
    t = time.time(); r = subprocess.run([CREEK, *a, '--vault', str(V)], capture_output=True, text=True, env=ENV, cwd='/')
    print(f"\n### exit {r.returncode} in {time.time()-t:.0f}s: creek {' '.join(a)[:140]}"); print('\n'.join('  | '+l[:220] for l in (r.stdout+r.stderr).strip().splitlines()[-show:]), flush=True); return r
W.mkdir(parents=True); subprocess.run([PY, str(HERE/'corpus.py'), str(W/'in')], check=True)
long = 'I walked to the orchard before work and thought about the gate. ' * 3
posts = {
 'the-gate-is-hung': ('The gate is hung', 'It took three Saturdays. The orchard gate hangs true, the latch clicks, and the goats stay in. ' + long),
 'how-to-prune': ('How to prune an apple tree', 'Prune in late winter. Take out the dead wood first, then what crosses, then stand back and look. Part two will be about grafting. ' + long),
 'interview-with-a-beekeeper': ('Interview with a beekeeper', 'This week I talk with a beekeeper about swarms. Listen to the whole conversation in the player above. ' + long),
 'why-i-stopped-the-podcast': ('Why I stopped the podcast', 'I recorded eleven episodes and I am not making a twelfth. The editing ate my weekends and I will not pick it up again. ' + long),
}
S = W/'sub/posts'; S.mkdir(parents=True); rows = ['post_id,post_date,is_published,email_sent_at,inbox_sent_at,type,audience,title,subtitle,podcast_url']
for i, (slug, (title, body)) in enumerate(posts.items()):
    rows.append(f'1700{i}.{slug},2025-0{i+3}-10T10:00:00.000Z,true,,,newsletter,everyone,{title},,'); (S/f'1700{i}.{slug}.html').write_text(f'<h2>{title}</h2><p>{body}</p>')
(W/'sub/posts.csv').write_text('\n'.join(rows)+'\n')
run('init'); c = V/'00-Creek-Meta/creek_config.yaml'; c.write_text(re.sub(r'(?m)^    model: null', f"    model: {os.environ['MODEL']}", c.read_text(), count=1))
run('doctor'); run('ingest', '--type', 'markdown', '--input', str(W/'in'), '--yes')
if os.environ['MODEL'] == 'mistral':
    run('ingest', '--type', 'substack', '--input', str(W/'sub'), '--yes')
ids = []
for p in sorted((V/'01-Fragments').rglob('*.md')):
    t = p.read_text(); t2 = re.sub(r'(?m)^privacy_tier:.*', 'privacy_tier: open', t, count=1); p.write_text(t2); m = re.search(r'(?m)^id: (\S+)', t)
    if m: ids.append(m[1])
print('notes', len(ids))
for n in (1, 6, 20):
    run('compile', *ids[:n], '--target-kind', 'frequency_index', '--target-id', f'frequency-f{n % 9 + 1}', '--target-title', f'Page of {n}')
for p in V.rglob('frequency-f*.md'): print(f'\n--- {p.relative_to(V)}\n{p.read_text()[:3500]}')
if os.environ['MODEL'] == 'mistral':
    run('compost', 'scan', show=40)
    for p in sorted((V/'10-Liminal/Compost').rglob('*.md')): print(f'\n--- {p.relative_to(V)}\n{p.read_text()[:700]}')
