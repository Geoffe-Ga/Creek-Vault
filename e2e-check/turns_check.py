"""Can the sorting model say where a made-up essay changes phase? turns_check.py <mixed|essays> <shard> <shards>"""
import json, os, sys, time
from pathlib import Path
import yaml
from creek.classify import turns
from creek.classify.calibration import CalibrationEntry, _fragment_for, _extract_label, DIMENSIONS
from creek.classify.llm import LLMClassifier
from creek.config import LLMConfig
kind, k, n = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]); here = Path(__file__).parent
c = LLMClassifier(config=LLMConfig(provider='ollama', model=os.environ['MODEL'], request_timeout_seconds=1500))
def sort(id_, title, body):
    t = time.time(); r = c.classify_with_reasoning(_fragment_for(CalibrationEntry(id=id_, title=title, body=body, expected={'phase': 'unclassified'})), content=body)
    return dict({d: _extract_label(r.fragment, d) or 'unclassified' for d in DIMENSIONS}, ok=r.succeeded, secs=round(time.time()-t))
def row(arm, id_, **kw): print('ROW', json.dumps(dict(arm=arm, id=id_, **kw)), flush=True)
for x in yaml.safe_load((here/f'{kind}.yaml').read_text())[k::n]:
    ps = x.get('paragraphs'); body = '\n\n'.join(p[1] for p in ps) if ps else x['body']
    read = turns.passages(body); t = time.time(); raw = ''; got = []
    try: raw = c._invoke_llm(p := turns.build_turns_prompt(read), p.schema); got = [str(q.value) for q in turns.parse_turns(raw, read)]
    except Exception as e: raw = repr(e)
    row('turns', x['id'], got=got, want=[p[0] for p in ps] if ps else x['phase'], words=[len(r.split()) for r in read], raw=raw, secs=round(time.time()-t))
    if not ps: continue
    row('whole', x['id'], got=sort(x['id'], x['title'], body))
    # parts: neighbours the model gave one phase, an open passage staying with the one before it
    parts = []
    for ph, text in zip(got, read):
        if parts and (ph == 'unclassified' or ph == parts[-1][0]): parts[-1][1].append(text)
        elif parts and parts[-1][0] == 'unclassified': parts[-1][1].append(text); parts[-1][0] = ph
        else: parts.append([ph, [text]])
    if len(parts) > 1:
        for i, (ph, ts) in enumerate(parts): row('part', x['id'], n=i, turn=ph, passages=len(ts), got=sort(f"{x['id']}-{i}", x['title'], '\n\n'.join(ts)))
    for i, r in enumerate(read): row('each', x['id'], n=i, got=sort(f"{x['id']}-p{i}", r[:59], r))
