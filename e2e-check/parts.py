"""Rewrite passages in an invented owner's voice, whole and in parts, with a real local model."""
import json, os, re, sys, time
from pathlib import Path
from creek.author import client as client_mod
from creek.author.client import AuthorLLMClient
from creek.classify.llm.providers import build_provider
from creek.config import LLMConfig
from creek_mcp.tier_ceiling import TierCeiling
from creek_mcp.tools.revoice import revoice_tool
from tests.test_revoice_evidence import write_sample
V = Path(sys.argv[1]); SRC = Path(sys.argv[2]); (V/"00-Creek-Meta").mkdir(parents=True, exist_ok=True)
for i, f in enumerate([*sorted(SRC.glob("journal/garden-*.md")), *sorted(SRC.glob("journal/cello-*.md"))][:10]):
    write_sample(V, f"own-{i}", f.read_text().split("---", 2)[2].split("\n", 3)[3].strip())
P = {
 "schedule": "# Watering schedule\n\nThe irrigation of tomato cultivation areas requires consistent inputs. According to [the seed packet](https://example.org/seeds), seedlings should be watered daily.[^1] See also [[First ripe tomatoes]].\n\n## Next steps\n\nIt is recommended that the operator evaluates soil moisture prior to each session.\n\n[^1]: Seed packet, 2026.\n",
 "sentence": "The garden is a system that requires consistent inputs in order to produce optimal outcomes.",
 "invite": "Thanks for the invitation. I cannot make Thursday; could we try Friday? Details: https://example.org/invite.",
 "essay": "Learning an instrument in adulthood is often characterised by frustration. The learner must accept slow progress, and must not assume that effort always produces results (Ericsson 1993). However, sustained practice may reduce anxiety.\n\nIt is not known whether these benefits persist. Some teachers recommend daily scales; others do not.\n",
 "list": "## Before the trip\n\nThe following items must be completed:\n\n- Confirm the train booking.\n- Obtain a replacement bow for the cello.\n- Ask [[Priya]] whether she can water the tomatoes.\n\nIf the booking is not confirmed by Monday, the trip will be cancelled.\n",
 "quote": "My grandmother used to say this:\n\n> Nothing grows in a hurry, and nothing grows for show.\n\nThe statement was repeated by [her neighbour](https://example.org/neighbour) at the funeral, and it is recorded in [[Family sayings|the notebook]]. It may not have been hers originally.\n",
 "tasks": "1. The seeds must be ordered before March.\n2. The shed roof should be inspected, as it may leak.\n\n- [ ] Contact the council regarding the tap\n- [x] Sharpen the spade\n",
 "table": "# Costs\n\nThe table shows the costs incurred during the season.\n\n| Item | Cost |\n|---|---|\n| Seed | 4 |\n| Canes | 11 |\n\nThe total did not exceed the budget.\n",
 "question": "Why was the manuscript not finished last winter? Several obstacles arose, none of them insurmountable.",
 "long": "The allotment committee met on Tuesday. It was agreed that the shared tap would be repaired before the first planting, provided that the cost did not exceed forty pounds.\n\nConcerns were raised regarding the compost heap. Several members felt that it was not being turned often enough, although nobody volunteered to take responsibility for it.\n\nThe question of the waiting list was deferred. There may be two vacant plots in spring, but this has not been confirmed by the council [1].\n\nMembers were reminded that hosepipes must not be left running unattended.\n\nThe next meeting will be held on the first Tuesday of the month, unless the hall is unavailable.\n",
}
CHAT = re.compile(r"(?im)^\W*(here('s| is| are)|sure|certainly|note:|\(?note|i('ve| have) (kept|maintained|preserved|rewritten|written|tried|aimed))|must still contain|copied exactly|remains as written|add a phase|register skill|frequency skill|^part \d+|\{\"1\"")
cfg = LLMConfig(provider="ollama", model=os.environ["MODEL"], request_timeout_seconds=1500)
tot = {}
for whole in (False,):
    for rep in range(3):
        for name, text in P.items():
            t = time.time(); c = AuthorLLMClient(build_provider(cfg))
            if whole: type(c).holds_a_shape = property(lambda s: False)
            else: type(c).holds_a_shape = property(lambda s: isinstance(s._provider, client_mod.JSONProvider))
            raw = []
            orig = AuthorLLMClient.complete_shaped
            def spy(self, *a, **k):
                r = orig(self, *a, **k); raw.append(r); return r
            AuthorLLMClient.complete_shaped = spy
            j = revoice_tool(vault_path=V, text=text, llm_factory=lambda tier: c, privacy_tier_ceiling=TierCeiling.PERSONAL)
            AuthorLLMClient.complete_shaped = orig
            out = j.get("text") or ""; chat = bool(CHAT.search(out)); same = out.strip() == text.strip()
            key = "whole" if whole else "parts"; s = tot.setdefault(key, dict(n=0, ok=0, chatter=0, same=0, refused=0, error=0))
            s["n"] += 1; s["ok"] += j["status"] == "ok"; s["chatter"] += chat; s["same"] += same; s["refused"] += j["status"] == "refused"; s["error"] += j["status"] == "error"
            print(f"\n=== {key} {name} {time.time()-t:.0f}s {j['status']} {j.get('reason','')} {j.get('voice_check',{}).get('diagnostics')} attempts={j.get('voice_check',{}).get('attempts')} {'CHATTER' if chat else ''} {'SAME' if same else ''}\n{out[:1500]}")
            if j["status"] != "ok":
                for r in raw: print("RAW", r.stop_reason, r.text[:900])
            sys.stdout.flush()
print("\nTOTALS", json.dumps(tot))
