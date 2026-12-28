"""Score a prompt on notes with known answers. phase_check.py <old|new> <shard> <shards>"""
import os, sys, time, json
from collections import Counter
from pathlib import Path
import yaml
from creek.classify.llm import prompts, LLMClassifier
from creek.classify.calibration import load_fixture, CalibrationEntry, _fragment_for, _extract_label, DIMENSIONS
from creek.config import LLMConfig
arm, k, n = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]); here = Path(__file__).parent
if arm == 'old': prompts.CLASSIFICATION_PROMPT = (here/'old_prompt.txt').read_text()
entries = [('cal', e) for e in load_fixture(Path(prompts.__file__).parents[1]/'examples/calibration_set.yaml')]
entries += [('post', CalibrationEntry(id=x['id'], title=x['title'], body=x['body'], expected={'phase': x['phase'], 'dosage': x['dosage']})) for x in yaml.safe_load((here/'phase_notes.yaml').read_text())]
c = LLMClassifier(config=LLMConfig(provider='ollama', model=os.environ['MODEL'], request_timeout_seconds=1500))
for kind, e in entries[k::n]:
    t = time.time(); f = c.classify_with_reasoning(_fragment_for(e), content=e.body).fragment
    got = {d: _extract_label(f, d) or 'unclassified' for d in DIMENSIONS}
    print('ROW', json.dumps(dict(arm=arm, kind=kind, id=e.id, want=dict(e.expected), got=got, secs=round(time.time()-t))), flush=True)
