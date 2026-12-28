"""Try a second look at each yes of a small model, on made-up notes."""
import json, sys, time
from pathlib import Path
from creek.config import load_config
from creek.classify.structured import complete_json
from creek.generate import liminal_judge as lj
from creek.link.cluster_names import stage_routes
from creek.models import Fragment
routes = stage_routes(load_config(Path(sys.argv[1])), stage=lj.LIMINAL_JUDGE_STAGE)
what = sys.argv[2]
NOTES = [tuple(x) for x in json.loads((Path(__file__).parent / "notes.json").read_text())]
MORE = {
 "Dog or no dog": "We keep talking about getting a dog. Adopting the old hound from the shelter would be kind, a puppy would grow up with the kids, and waiting a year would let us finish the fence first. I don't know which.",
 "What to do with the piano": "The piano takes the whole wall and nobody plays it. I could sell it, or lend it to the school, and part of me wants to start lessons again. I haven't settled it.",
 "Thinking about Sundays": "Am I going to keep singing in the choir? It eats every Sunday morning. I love the low notes. I miss breakfast with Ana.",
 "The call": "Do I ring my brother back tonight? It has been two years. If I leave it, it sets harder. If I call, he may hang up.",
 "Quit the committee": "I quit the committee yesterday. It was right. I slept well.",
 "Ben and the boat": "Ben is trying to decide between the red boat and the blue one. I told him nothing.",
}
REAL = {"Sell the van or fix it", "Should I take the job in Portland?", "Dog or no dog", "What to do with the piano", "Thinking about Sundays", "The call"}
rows = NOTES + list(MORE.items())
def P(i, t, b):
    return lj.Passage(Fragment.model_validate({"title": t, "id": f"frag-{i:012x}", "privacy_tier": "open", "source": {"platform": "journal"}, "created": "2026-12-01", "ingested": "2026-12-01"}), b)
flat = lambda s: "".join(c for c in s.casefold() if c.isalnum())
def ask(prompt, schema):
    try: return json.loads(complete_json(routes[0].provider, prompt, schema=schema, max_tokens=300).text)
    except Exception as e: return {"error": repr(e)[:80]}
S = lambda **p: {"type": "object", "properties": p, "required": list(p), "additionalProperties": False}
T = {"type": "string", "maxLength": 300}
D1 = ('Below is one note from a person\'s journal. Look for a choice the writer has not made yet: two or more things they could do, and no answer.\n'
      'Copy the sentence that shows the choice is still open, word for word from the note. If the note only tells what happened, what the writer did, learned or feels, there is none: leave it empty.\n'
      'Then say whether the choice is open.\nAnswer with JSON only: {"sentence": "<copied words, or empty>", "open": <true or false>}\n\nNote:\n')
D2 = ('Below is one note from a person\'s journal. List the things the writer says they could do and has not chosen between, each in the note\'s own words. A note that tells what happened, or what the writer did or feels, has none.\n'
      'Then say where the choice stands: "open" when the writer has still to choose, "made" when they have chosen, "none" when there is no choice in the note or it is someone else\'s.\n'
      'Answer with JSON only: {"could_do": ["<words from the note>"], "choice": "<open, made or none>"}\n\nNote:\n')
C1 = ('Below are two passages by one person. Copy one sentence from passage A and one from passage B that cannot both be true of the same thing, word for word. If there are none, leave both empty: two notes on one subject, or two days that went differently, do not contradict each other.\n'
      'Then say whether they contradict.\nAnswer with JSON only: {"from_a": "<copied words, or empty>", "from_b": "<copied words, or empty>", "contradict": <true or false>}\n\n')
C2 = ('Below are two passages by one person. Say in a few words the claim passage A makes, and the claim passage B makes. A passage that only tells what happened makes no claim: write "none".\n'
      'Then answer: could one person believe both claims at the same time?\nAnswer with JSON only: {"claim_a": "<a few words, or none>", "claim_b": "<a few words, or none>", "both": "<yes, no or no claim>"}\n\n')
if what == "decisions":
    ps = [P(i, t, b) for i, (t, b) in enumerate(rows)]
    title = {p.fragment.id: p.fragment.title for p in ps}
    t0 = time.time(); yes = {title[v.fragment_ids[0]]: v.reason for v in lj.LiminalJudge.of(*routes).decisions(ps)}
    print(f"## first look: {len(yes)} yes of {len(rows)}; right {len(set(yes) & REAL)}/{len(REAL)}; {time.time()-t0:.0f}s", flush=True)
    for t, r in yes.items(): print("  ", "RIGHT" if t in REAL else "wrong", t, "|", r, flush=True)
    for label, prompt, schema, ok in (
        ("sentence", D1, S(sentence=T, open={"type": "boolean"}), lambda a, b: a.get("open") is True and len(flat(a.get("sentence", ""))) > 8 and flat(a["sentence"]) in flat(b)),
        ("options", D2, S(could_do={"type": "array", "items": T, "maxItems": 6}, choice={"type": "string", "enum": ["open", "made", "none"]}), lambda a, b: a.get("choice") == "open" and len(a.get("could_do", [])) > 1)):
        kept = set(); t0 = time.time()
        for t, b in rows:
            a = ask(prompt + t + "\n" + " ".join(b.split())[:1500], schema)
            if ok(a, b): kept.add(t)
            if ok(a, b) != (t in REAL) or t in REAL: print("     ", label, t, json.dumps(a, ensure_ascii=False)[:260], flush=True)
        print(f"## {label}, alone: {len(kept)} yes; right {len(kept & REAL)}/{len(REAL)}; {time.time()-t0:.0f}s for {len(rows)}", flush=True)
        both = kept & set(yes); print(f"## first look and {label}: {len(both)} yes; right {len(both & REAL)}/{len(REAL)}; wrong {sorted(both - REAL)}", flush=True)
else:
    body = dict(NOTES)
    groups = [[t for t in body if k in t.lower()] for k in ("tomato", "marathon", "cello", "lantern")] + [[t for t in body if t in ("photo", "talk", "report", "On lanterns", "scan — page 1")]]
    pairs = [(body[a], body[b], f"{a} / {b}", False) for g in groups for i, a in enumerate(g) for b in g[i + 1:]]
    pairs = pairs[::2]
    alone = next(b for t, b in NOTES if t == "On being alone"); nobody = next(b for t, b in NOTES if t == "Nobody becomes themselves alone")
    pairs += [(alone, nobody, "alone / nobody", True),
      ("Plans kill the thing. Every good page I wrote came from not knowing where it went.", "Without an outline I write mush. The plan is the writing, and the rest is typing.", "plans", True),
      ("I will never go back to that town. It took everything from me.", "The town made me. I owe it whatever is good in how I work.", "town", True),
      ("Rest has to be earned. I sit down when the list is done.", "Rest isn't wages. I lie down because I am alive.", "rest", True)]
    ps = [(P(2*i, "a", a), P(2*i+1, "b", b)) for i, (a, b, _, _) in enumerate(pairs)]
    name = {ps[i][0].fragment.id: pairs[i] for i in range(len(pairs))}
    t0 = time.time(); got = {name[v.fragment_ids[0]][2]: v.reason for v in lj.LiminalJudge.of(*routes).contradictions(ps)}
    real = {p[2] for p in pairs if p[3]}
    print(f"## first look: {len(got)} yes of {len(pairs)}; right {len(set(got) & real)}/{len(real)}; {time.time()-t0:.0f}s", flush=True)
    for t, r in got.items(): print("  ", "RIGHT" if t in real else "wrong", t, "|", r, flush=True)
    inn = lambda q, s: len(flat(q or "")) > 8 and flat(q) in flat(s)
    for label, prompt, schema, ok in (
        ("quotes", C1, S(from_a=T, from_b=T, contradict={"type": "boolean"}), lambda r, a, b: r.get("contradict") is True and inn(r.get("from_a"), a) and inn(r.get("from_b"), b)),
        ("claims", C2, S(claim_a=T, claim_b=T, both={"type": "string", "enum": ["yes", "no", "no claim"]}), lambda r, a, b: r.get("both") == "no")):
        kept = set(); t0 = time.time()
        for a, b, t, _ in pairs:
            r = ask(prompt + "Passage A: " + " ".join(a.split())[:1500] + "\nPassage B: " + " ".join(b.split())[:1500], schema)
            if ok(r, a, b): kept.add(t)
            if ok(r, a, b) != (t in real) or t in real: print("     ", label, t, json.dumps(r, ensure_ascii=False)[:300], flush=True)
        print(f"## {label}, alone: {len(kept)} yes; right {len(kept & real)}/{len(real)}; {time.time()-t0:.0f}s for {len(pairs)}", flush=True)
        both = kept & set(got); print(f"## first look and {label}: {len(both)} yes; right {len(both & real)}/{len(real)}; wrong {sorted(both - real)}", flush=True)
