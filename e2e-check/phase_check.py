"""Score a prompt on notes with known answers. phase_check.py <old|final|show> <essays|posts|cal>[+...] <shard> <shards>"""
import copy, os, re, sys, time, json
from pathlib import Path
import yaml
from creek.classify.llm import prompts, orchestrator, LLMClassifier
from creek.classify.calibration import load_fixture, CalibrationEntry, _fragment_for, _extract_label, DIMENSIONS
from creek.config import LLMConfig
arm, sets, k, n = sys.argv[1], sys.argv[2].split('+'), int(sys.argv[3]), int(sys.argv[4]); here = Path(__file__).parent
said = {}
if arm == 'old': prompts.CLASSIFICATION_PROMPT = (here/'old_prompt.txt').read_text()
if arm == 'show':
    p = prompts.CLASSIFICATION_PROMPT
    def swap(a, b):
        global p
        assert p.count(a) == 1, (p.count(a), a); p = p.replace(a, b)
    a = p.index("   A text that teaches, reports or argues"); b = p.index("3. **Engagement Mode**")
    p = p[:a] + """\
   First copy, under ``shown``, a few words from the text in which the writer
   tells how they themselves are now: their energy, mood or drive. Copy them
   exactly. Most how-tos, explanations, histories, reviews and arguments have
   none: then write ``none``, and phase and dosage are ``unclassified``.
   Writing well about a subject is not peaking.

""" + p[b:]
    swap("wavelength:\n  phase: <phase>", "wavelength:\n  shown: <the writer's own words, or none>\n  phase: <phase>")
    swap("which color and descriptor follow", "which color and descriptor follow")
    swap("with all six sub-fields (phase,", "with all seven sub-fields (shown, phase,")
    prompts.CLASSIFICATION_PROMPT = p
    s = copy.deepcopy(orchestrator.CLASSIFICATION_SCHEMA); w = s['properties']['wavelength']
    w['properties'] = {'shown': {'type': 'string', 'maxLength': 200}, **w['properties']}; w['required'] = ['shown', *w['required']]
    orchestrator.CLASSIFICATION_SCHEMA = s
    plain = lambda t: ' '.join(re.findall(r"[a-z0-9]+", t.lower().replace('’', '').replace("'", '')))
    apply = orchestrator._apply_wavelength
    def gated(data, *a, **kw):
        w = data.get('wavelength') or {}; q = str(w.pop('shown', '')); said['q'] = q; said['raw'] = (w.get('phase'), w.get('dosage'))
        said['found'] = bool(plain(q)) and plain(q) in plain(said['body'])
        if not said['found']: w['phase'] = w['dosage'] = 'unclassified'
        return apply(data, *a, **kw)
    orchestrator._apply_wavelength = gated
if arm == 'real':
    from creek.classify.llm import calibration
    look = calibration._shows_the_writer
    def seen(w, text):
        said['found'] = look(w, text); said['q'] = str(w.get('shown')); said['raw'] = (w.get('phase'), w.get('dosage')); return said['found']
    calibration._shows_the_writer = seen
def made(name): return [CalibrationEntry(id=x['id'], title=x['title'], body=x['body'], expected={'phase': x['phase'], 'dosage': x['dosage']}) for x in yaml.safe_load((here/name).read_text())]
have = {'cal': lambda: load_fixture(Path(prompts.__file__).parents[1]/'examples/calibration_set.yaml'), 'posts': lambda: made('phase_notes.yaml'), 'essays': lambda: made('essays.yaml')}
entries = [({'posts': 'post', 'essays': 'essay'}.get(s, s), e) for s in sets for e in have[s]()]
c = LLMClassifier(config=LLMConfig(provider='ollama', model=os.environ['MODEL'], request_timeout_seconds=1500))
for kind, e in entries[k::n]:
    said.clear(); said['body'] = e.body
    t = time.time(); r = c.classify_with_reasoning(_fragment_for(e), content=e.body); f = r.fragment
    got = {d: _extract_label(f, d) or 'unclassified' for d in DIMENSIONS}; said.pop('body')
    print('ROW', json.dumps(dict(arm=arm, kind=kind, id=e.id, want=dict(e.expected), got=got, secs=round(time.time()-t), said=said, why=r.reasoning[:500])), flush=True)
