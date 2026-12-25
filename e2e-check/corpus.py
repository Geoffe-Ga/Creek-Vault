"""Made-up writing by one invented person, dated relative to today."""
import sys
from datetime import date, timedelta
from pathlib import Path
out = Path(sys.argv[1]); today = date.today()
def note(folder, name, days, title, body, extra=""):
    p = out / folder / f"{name}.md"; p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(f"---\ndate: {today - timedelta(days=days)}\n{extra}---\n# {title}\n\n{body.strip()}\n")

garden = [
 ("Tomato beds before breakfast","I watered the tomato beds before breakfast and pinched out the side shoots. The soil in the raised bed was dry two fingers down, so I gave the tomato plants a slow soak. Today I felt strong and ready. I decided what happens in this garden, and I like that."),
 ("Tomatoes setting fruit","The tomato plants in the raised bed are setting fruit. I fed them with the compost tea and tied the stems to the canes. Watering early keeps the leaves dry. I can feel the whole garden building toward something, and so am I."),
 ("Blight on one tomato plant","One tomato plant in the raised bed has brown spots. I cut the leaves off, watered only the soil, and moved the canes apart so the garden bed gets air. I was worried for an hour, then I got to work."),
 ("Compost for the tomato bed","I dug a barrow of compost into the end of the tomato bed and mulched it with straw. The soil holds water now. Growing tomatoes is mostly growing soil, I keep telling myself, and the garden keeps proving it."),
 ("First ripe tomatoes","Picked the first ripe tomatoes from the raised bed this evening and ate one standing in the garden. Warm, sharp, ridiculous. I watered the rest and stood there grinning. This is the top of the year."),
 ("Neighbours and tomatoes","Gave a bowl of tomatoes to the neighbours and showed their son how to water the tomato bed at the roots. He asked if soil sleeps. I love that this garden belongs to more than me."),
 ("Saving tomato seed","I saved seed from the best tomato plant and labelled the jar. Watering is every second day now. The garden bed is slowing down and I am letting it."),
]
for i,(t,b) in enumerate(garden): note("journal", f"garden-{i}", 2+i, t, "I sat with my notebook tonight. "+b)
cello = [
 ("Cello lesson, open strings","My first cello lesson. An hour on open strings, bow weight and a straight wrist. The cello hums against the ribs. I was clumsy and I did not mind; I just listened and let the teacher move my arm."),
 ("Cello scales in the kitchen","Practised the C major scale on the cello in the kitchen. My bow arm tightens when I think about it. When I stop thinking the cello rings. I am learning to receive the sound instead of forcing it."),
 ("The cello and my left hand","Cello practice again. My left hand cannot find the third finger yet. The bow wandered toward the bridge and squeaked. I played the scale slowly eleven times and the twelfth was in tune."),
 ("Bowing the first tune","I bowed a whole tune on the cello today, a slow one, and nobody left the room. Practice is a kind of patience I did not have at twenty. The cello teaches it by being heavy."),
 ("Cello lesson with the window open","At my cello lesson we worked on long bows with the window open. The teacher said breathe with the bow. I cried a little on the way home and I am not sure why."),
 ("Missing cello practice","I missed cello practice all week. The case stood in the hall like a question. I am tired, and the bow feels far away. I will leave it for now and see whether it calls me back."),
]
for i,(t,b) in enumerate(cello): note("journal", f"cello-{i}", 60+i*2, t, "Dear diary. "+b)
run = [
 ("Marathon training week one","Marathon training started: four easy runs and one long run of twelve kilometres. I wrote the pace for every run in a table. If I follow the training plan the marathon is arithmetic."),
 ("Marathon long run","Long run for the marathon, eighteen kilometres at an even pace. I tested gels and shoes. Training works when I measure it. The last three kilometres were slower than the plan."),
 ("Marathon pace work","Marathon pace intervals on the canal. Six times one mile at race pace with a short jog between. My running is stronger than last month, and the numbers in the training log say so."),
 ("Marathon taper","Two weeks to the marathon, so training drops: short runs, more sleep. I checked the pace chart again. I hate the taper. Resting feels like losing, though the plan says it isn't."),
 ("Marathon day","I ran the marathon today in four hours and six minutes. The training held until kilometre thirty-five and then it was only stubbornness. I finished the race. It is done."),
 ("After the marathon","A week after the marathon. No running, no training plan, no pace chart. My legs are quiet. I set a goal, I met it, and I can put the marathon down now."),
]
for i,(t,b) in enumerate(run): note("journal", f"marathon-{i}", 420-i*3, t, "Running log and diary. "+b)
note("essays","what-tomatoes-taught-me",700,"What growing tomatoes taught me about work","## Introduction\n\nIn this essay I argue that a garden is a better teacher of work than any office. I grew tomatoes in one raised bed for a summer and watered them before breakfast every day.\n\n## The argument\n\nYou cannot shout at a tomato plant. You can only tend the soil, water the bed, tie the stems and wait. Most of my working life I had been shouting at plants. Consider what changes when you ask of a project not \"how do I push this?\" but \"what does this soil need?\"\n\n## Conclusion\n\nTherefore my claim is a small one: tend the conditions and the fruit is somebody else's business.")
note("essays","on-being-alone",30,"On being alone","## Introduction\n\nMy thesis in this essay is that solitude is where I become myself. When I am alone in the house my thoughts finally finish their sentences. I need nobody then. Other people blur me.\n\n## Conclusion\n\nSo I guard my solitude, because it is the only place I am whole.")
note("notes","nobody-becomes-alone",20,"Nobody becomes themselves alone","I believe the opposite of what I wrote about solitude, and I believe it just as much. Alone in the house I go in circles and my thoughts never finish. I only become myself in company, across a table from someone who loves me. Solitude makes me smaller. Both of these are true and I can't make them agree.")
P=5
note("notes","morning-sit",P,"Ten minutes on the cushion","Every morning, before my phone, I sit on the cushion by the window for ten minutes and count breaths. This is a daily habit now and I am keeping it. On the days I skip it I am short with everyone by noon.")
note("notes","finish-the-book",P+1,"The manuscript this winter","I am committing to finishing the manuscript this winter. One page a day until the first of March, no matter how bad the page is. I have told Ines so that I can't quietly drop it.")
note("notes","slow-reading",P+2,"Read the message twice","An insight from a bad afternoon: when a message makes me angry, I should read it a second time out loud before I answer. In that situation the second reading is nearly always kinder than the first. I can use this whenever my face goes hot.")
note("notes","portland",P+3,"Should I take the job in Portland?","I have to decide whether to take the job in Portland or stay here. Option one: go, earn more, start again without friends. Option two: stay near Dad and keep the garden, and maybe always wonder. They want an answer by the end of the month. I am leaning toward staying, but I haven't decided.")
note("notes","van",P+4,"Sell the van or fix it","Deciding between selling the van and paying for a new gearbox. Selling gives me money now. Fixing it gives me the summer trips. I keep weighing the two and I need to choose before the insurance runs out.")
note("notes","pottery",200,"Letting the pottery studio go","I have abandoned the pottery studio idea. For two years I was going to rent the unit by the river, buy a kiln and sell bowls. I lost interest somewhere around the third quote, and I let it go for good this week. I still have the notebook of glaze recipes, and I still like the feel of wet clay.")
note("notes","podcast",220,"The podcast I never made","The podcast is dead. I bought the microphone, wrote six episode plans and then stopped. I don't want to make it any more. I gave up on it a long time ago and only now am I saying so.")
note("notes","groceries",P,"Groceries","- [ ] milk\n- [ ] eggs\n- [ ] lentils\nI will go on Saturday.")
note("notes","config",P,"Backup script notes","The backup script failed because the path had a space in it. Quote the variable. Exit code 23 means a partial transfer. Added a retry and a log line.")
note("notes","of-experience",P,"Of experience, copied out","There is no desire more natural than the desire for knowledge. We try all the ways that can lead us to it; when reason fails us, we use experience.","source:\n  platform: markdown\n  author: other\n  author_slug: montaigne\n")
for f,t,b in [("f1","I got up and did it","The boiler died, the pipe froze and nobody was coming. I put my coat on, found the wrench and fixed it myself. Survive first. Then act. My own two hands were enough."),
 ("f4","The choir on Sunday","On Sunday the choir stood in the same order we have stood in for nine years. There is a right way to do this and we do it together. I belong to these people and I would keep their rules even if nobody checked."),
 ("f6","Listening to Amira","Amira told me about the clinic and I did not fix anything. I listened until I could feel how it was from where she sits. Everyone in that room had a different truth and there was space for every one of them."),
 ("f7","The whole system of the river","I drew the river as one system: rain, farms, dams, fish, permits, the café that needs the weir. Pull one thread and all of it moves. I stopped asking who is to blame and started asking how the pieces hold each other."),
 ("f8","The voice under the voice","There is a voice under my voice. When I am very quiet it answers before I have finished asking. It is not my cleverness. I have come to trust it as my true self, the part of me that was here before my name."),
 ("f9","No edge between us","On the ridge at dawn there was no edge between me and the hill. The light was looking at itself. Everything was one thing, and it was kind, and I was not separate from any of it."),
 ("f10","Nothing to hold","The candle went out and I watched the smoke not be the candle. There was no one there to be sad about it. Things arise and go. Even the one who notices goes.")]:
    note("notes","freq-"+f,9,t,b)
print(sum(1 for _ in out.rglob('*.md')),'notes')
