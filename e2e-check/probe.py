"""Ask a real model the decision question in three wordings, on made-up notes."""
import random, sys, time
from pathlib import Path
from creek.config import load_config
from creek.generate import liminal_judge as lj
from creek.models import Fragment
from creek.link.cluster_names import stage_routes

YES = {
 "Should I take the job in Portland": "The offer from Portland came on Monday. More money, and rain, and far from Mom. Or I stay here in the small house and keep the garden going. I go back and forth every night. I have to answer by Friday.",
 "Dog or no dog": "We keep talking about getting a dog. Adopting the old hound from the shelter would be kind, a puppy would grow up with the kids, and waiting a year would let us finish the fence first. I don't know which.",
 "What to do with the piano": "The piano takes the whole wall and nobody plays it. I could sell it, or lend it to the school, and part of me wants to start lessons again. I haven't settled it.",
 "Thinking about Sundays": "Am I going to keep singing in the choir? It eats every Sunday morning. I love the low notes. I miss breakfast with Ana.",
}
NO = {
 "Tomatoes": "Watered the tomatoes. Two are splitting. Moved the netting.",
 "Quit the committee": "I quit the committee yesterday. It was right. I slept well.",
 "Lantern": "The lantern swung in the orchard and I felt small and glad.",
 "Ben and the boat": "Ben is trying to decide between the red boat and the blue one. I told him nothing.",
 "Bread": "Bread again. More salt next time. The crust sang when it came out.",
 "Bus": "The bus was late and a man read poems aloud to nobody.",
}
old = lj.DECISION_PROMPT
A = "For each note that is deciding, give one neutral sentence naming what is being decided. Describe; never advise, rank the options or urge a choice.\n"
assert A in old
B = "For each note that is deciding, give one neutral sentence naming what is being decided and every option the note mentions. Describe; never advise, rank the options or urge a choice.\n"
H = '"<one sentence, or empty>"}}]}}\n\n{notes}'
assert H in old
prompts = {"now": old, "options": old.replace(A, B), "options+hint": old.replace(A, B).replace(H, '"<one sentence with the options, or empty>"}}]}}\n\n{notes}')}
routes = stage_routes(load_config(Path(sys.argv[1])), stage=lj.LIMINAL_JUDGE_STAGE)
for seed in (1, 2, 3):
    rows = [(t, b, True) for t, b in YES.items()] + [(t, b, False) for t, b in NO.items()]
    random.Random(seed).shuffle(rows)
    ps = [lj.Passage(Fragment.model_validate({"title": t, "id": f"frag-{i:012x}", "privacy_tier": "open", "source": {"platform": "journal"}, "created": "2026-12-01", "ingested": "2026-12-01"}), b) for i, (t, b, _) in enumerate(rows)]
    want = {p.fragment.id for p, r in zip(ps, rows) if r[2]}
    name = {p.fragment.id: r[0] for p, r in zip(ps, rows)}
    for label, text in prompts.items():
        lj.DECISION_PROMPT = text
        start = time.time()
        try:
            got = lj.LiminalJudge.of(*routes).decisions(ps)
        except lj.LiminalJudgmentRefusedError as e:
            print(f"## seed {seed} {label}: refused {e}", flush=True); continue
        ids = {v.fragment_ids[0] for v in got}
        print(f"## seed {seed} {label}: right {len(ids & want)}/4, wrong {len(ids - want)}, {time.time()-start:.0f}s", flush=True)
        for v in got: print(f"   {name[v.fragment_ids[0]]}: {v.reason}", flush=True)
