# Changelog

All notable changes to `creek-tools` are documented here. Versioning is
loose during pre-1.0 development; the headings below track design-trace
IDs (`FEAT-*`, `INC-*`, `BUG-*`, …) embedded in commit messages and
inline code annotations. The original `plans/git-issues/` directory of
long-form spec files was retired in #243; use `git log --grep='<ID>'`
to locate the originating commit for any reference below.

## Unreleased

- **You can check which model sorts your writing as you would.** `./scripts/bench.sh
  sorting` takes your own phase and dosage for some of your published posts and asks a
  local model, Claude and TypeSafe's Jev the same question about the same words. It
  counts how often each agrees with you. It sends nothing until you add
  `--send-published-posts`, and before that it says what would go where and the most it
  can cost. Only posts that anyone can already read are ever sent (#2666).
- **A model that Ollama runs on its own servers counts as a cloud model.** Ollama has
  models whose names end in `cloud`, such as `gpt-oss:120b-cloud`. The call goes to your
  computer, which forwards the text. Creek took any Ollama model for a local one, so with
  such a model in your settings an `intimate` note left the computer, and nothing asked
  for your consent. Now it never gets an `intimate` note, and it needs
  `CREEK_CLOUD_CONSENT=1` like every other cloud model. If you use one today, Creek stops
  and says so until you set that. A `voice_model` of that kind can't carry an `intimate`
  note off either (#2667).
- **A model on your own computer reads your personal notes in full.** `creek compile` and
  `creek draft` gave every model only the titles of `personal` notes, so a page made from
  them said nothing. Now an Ollama model that runs on this computer reads them whole. A
  cloud model, an Ollama on another computer and an Ollama model tagged `cloud` still get
  titles, and `intimate` notes stay title-only on a page and out of a draft. For a draft,
  `--include-tier` still decides when you give it. A note nobody has marked counts as
  personal on a compiled page too: before, any model got it whole (#2550).
- **A new practice page explains the practice.** It opens with one or two plain
  sentences on what the practice is and when to do it, written by the model in the same
  answer that sorts the note, so no extra call is made. The note keeps them as
  `praxis_explanation`. When the model gives none, the page opens with the note's first
  words as before. Pages already in your vault stay as they are, and a page from an
  `intimate` note still only links to it (Geoffe-Ga/adepthood#4210).
- **Your older practice pages say something.** A page in `04-Praxis` written before
  #2549 held one sentence made from its own header, such as "Praxis `Rest first` is a
  insight (proposed); review as_needed." Listed, opened or named beside an entry, it now
  reads as a new page does: the first words of the note it came from, and a link. The
  file stays as it is, and a page you wrote in is never touched. The short excerpt of
  any practice page leaves the link out.
- **Listing your practices no longer reads the whole vault.** It looks up only the notes
  the pages came from. In a vault of 13,000 notes and 100 pages that is about 50 ms of
  work instead of 800, so a small machine answers before Adepthood stops waiting
  (Geoffe-Ga/adepthood#4210).
- **An edited source keeps the mark you gave a part.** When the source of a note that
  `--reatomize` had cut was edited, its parts went, and an `intimate` mark on one of them
  went too. The new text could then go to a cloud model with the same words in it. Now the
  note takes over the strictest mark of its parts. A part that you tagged, commented on
  or moved is set aside in `10-Liminal/Orphaned`, like one you wrote in. A part whose
  header can't be read stops the edit until you mend it (#2627).
- **Marking a note covers its parts.** A note that `--reatomize` had cut could be marked
  `intimate` afterwards, and its parts, which hold the same words in files of their own,
  stayed `personal`. The next forced pass sent them to a cloud model. Every reader now
  takes a part as at least as private as the note above it, and a classify pass writes
  the mark into the part's file before it asks a model anything. Loosening a note's
  mark loosens nothing else (#2620).
- **Cutting a note leaves nothing half done.** With `--reatomize`, a failed model call
  or a part that couldn't be written settled the note without its phase, for good. Now
  the note stays whole and unsorted, the run counts it, and the next one tries again. A
  pass that is broken off leaves its parts for the next one to complete. Sorting never
  removes or replaces a part. A note whose parts you deleted is whole again, and
  `--force` cuts it anew. A note with an intimate part is sorted by the local model, like
  that part. Parts no longer copy the feelings, hashtags and practice of the whole note,
  long notes get room for the whole answer, and the last passages of a question are no
  longer cut off (#2621).
- **A note that moves through several phases can be cut where it turns.** An essay
  that starts in a burnout and ends in recovery got one phase, wrong for half of it.
  With `creek classify --reatomize`, which stays off by default, Creek asks the model
  how the writer is in each passage, cuts the note where that changes, and sorts each
  part. The phase reports count the parts and not the note as well (#2588).
- **A cut that two looks agree on stays.** Parts next to each other in one phase are
  joined, and Creek sorted the joined text once more, which now and then gave another
  answer and left the note whole. The joined part keeps what its members agreed on, for
  one model call less (#2594).
- **An essay in one phase is not cut.** Two looks at a part had only to go the same way,
  so one that read as restoration and as peaking passed, and an essay about getting
  better became two notes. A turn from an ebb to a rise, or back, still needs no more.
  Between two phases of the same half of the cycle, which a small model mixes up, both
  looks have to name both phases (#2596, #2598).
- **Splitting leaves a note without a phase whole.** `--reatomize` took an open phase
  for a doubt, so a how-to of 180 words became 17 more notes, one for every paragraph
  and sentence, and every later run sorted all of them again. An open phase is an
  answer now, the parts of a note say that they are sorted, and the note lists them
  (#2587).
- **The parts of a note go where the note goes.** Erasing a note that `--reatomize` had
  split left its parts, and the words in them, in the vault. `creek purge` erases them
  with it now. An edited source removes the parts, which hold the old words, and the
  note is sorted again; a part you wrote in yourself is set aside instead. When a source
  goes or comes back, its parts go and come back too (#2589).
- **A note that was set aside can be erased.** When a source goes, Creek sets its notes
  aside in `10-Liminal/Orphaned` with their words in them. `creek purge` looked in
  `01-Fragments` alone, so it reported nothing to erase and the words stayed. Every
  kind of purge finds them now, and a dry run counts them (#2592).
- **Ideas start from your notes.** `creek mine` could fill its list with ten
  near-copies of one corner you had never written from ("Unexplored: rising x
  Beige x …"), above the ideas your own notes held, and `creek draft` takes the
  first idea, so its draft came from nothing you had said. Ideas with notes behind
  them come first now, the unwritten corners differ from each other, and without
  `--phase` Creek uses the phase of your last four weeks of notes (#2552).
- **The model is told what a phase is, and shows where it sees one.** Sorting listed
  the wavelength's phases, modes, orientations and dosages as bare words, and nearly
  every note came back as peaking and medicine. The prompt now says what each one
  means, in the ontology's terms. Before it names a phase, the model copies the
  writer's own words that show it. When a text has none, like a how-to or an argument,
  or the words aren't in it, its phase and dosage stay unclassified (#2581).
- **A chat with an assistant is not written for readers.** Sorting marked nearly every
  such note `audience-facing`, which gives it the most weight in the voice
  fingerprint. It counts as `private` now, and essays keep the model's word (#2584).
- **Pages about a note quote and link it.** A practice page said only "Praxis
  `…` is a insight (proposed)", a paradox quoted each note's title in place of its
  words, a decision named its note by an id, and a mode profile listed plain
  titles, which stayed there after `creek purge fragment` erased the note. Each
  now links its note, practices and paradoxes open with its first words, and
  `creek lint` no longer calls a practice Creek found an orphan. Pages you already
  have stay as they are, apart from mode profiles, which the next report rewrites
  (#2548).
- **`creek compile` ends.** With a model on your own computer it could go on making
  claims for ten minutes, until Creek gave up and wrote nothing. A page now makes at
  most twelve claims, says each once and lists at most three paradoxes. An answer still
  too long is refused in one line that says what helps (#2568).
- **Each claim on a compiled page leads to its notes.** It ended in a mark such as
  `[^frag-…]` with no footnote behind it. The footnote is there now and links the notes
  the claim came from (#2580).
- **A decision page names the options.** It could say only "the writer needs to
  make a choice" of a note that weighs two. The model is now asked for every
  option the note mentions (#2561).
- **Your phrases are your words.** Voice profiles and the lexicon counted every run
  of letters, so a writer who links their own posts was told to lean on pieces of a
  web address, and "it's" was two words. They now count what a reader sees, and a
  phrase made only of small words, such as "in the", is left out (#2569).
- **A card in a ChatGPT answer leaves a trace.** Pictures from the web, a map, a
  list of products or of files left nothing in the note. It now says what stood
  there, with the names the export gives, and a list of links holds its links
  (#2538).
- **How to keep a small Mac from filling up.** Ollama keeps up to 8 GB of old prompts
  beside the model, which filled the memory of a 16 GB Mac during a sort. The guide
  says how to turn that off, and `creek doctor` points there on a computer with less
  than 24 GB (#2571).
- **An erased note's title goes even with an apostrophe in it.** YAML writes the
  apostrophe twice and folds a long name onto a second line, and Creek read links
  as they stood in the file. `creek purge fragment` left such a link, title and
  all, and `creek lint` called every link to a thread named "Neighbors' garden"
  broken (#2564).
- **`creek voice-check` scores the writing.** It read the settings at the top of a
  page too, the prompt a draft was written from included, so one draft measured 0.33
  when it was written and 0.50 here. Each finding still names its line in the file
  (#2570).
- **A model that gives no answer is one line.** `creek draft` showed a screen of
  code when a slow model ran out of time. It now says which setting helps (#2565).
- **A quiet thread says it is quiet.** `creek link` calls every old thread resolved,
  and compost then said "Thread marked resolved" of one nobody had touched. It now
  says how many days it has been quiet (#2573).
- **A file sent to Claude leaves its name.** A message that held only a file
  became an empty note, and a file sent with words left nothing. Each file is now
  a line, `Attachment: <name>`, and an answer without words is counted and not
  filed. Import the export again to put the notes you have right (#2521).
- **Creek says which pages need the Dataview plugin.** The frequency pages, the
  indexes, the wavelength maps and the compost report hold lists that Obsidian's
  free Dataview plugin draws, and nothing said so: without it they show code. Each
  page and the getting-started guide now do. The guide also says how much memory,
  disk and time a local model takes (#2557).
- **Thread and eddy pages list their notes.** Each said how many notes it held
  and named none. A list on the page now shows them, through Dataview, and stays
  right as notes come and go. A page you already have stays as it is (#2551).
- **Short chat messages are sorted together.** "ok, tomorrow then" is no note to sort by
  itself. Before it sorts, Creek now joins short messages that follow each other in one
  conversation into one note, word for word, as private as the most private of them.
  `creek classify` says how many. Messages you edited, tagged or linked are left alone,
  and importing the chats again adds nothing. Erasing one message erases the note it is
  in, and the dry run says so. `classification.join_short_chats: false` turns it off
  (#1457).
- **A stopped sort keeps its work.** `creek classify` wrote sorted notes 25 at a
  time, so with a model that takes a minute a note, a killed run could lose 25
  minutes of answers. It now saves at least once a minute (#2543).
- **`creek doctor` asks the model a question.** It used to look only whether
  Ollama held the model, so every check could pass and every note still fail to
  sort. It now asks one made-up question in the shape sorting uses, and says what
  to do when the model refuses it or doesn't answer (#2541).
- **A page by another author is sorted once.** `creek process` and `creek sync`
  counted each note under `11-Other-Authors` as new and sent it to the model again
  on every run, and an edit to its file never reached the note (#2555).
- **Sorting works with every version of Ollama.** Some versions refused the
  shape of a sorted note's answer, because its reasoning could be 3,000
  characters long, and every note stayed unsorted. No limit is over 1,999 now. The
  Writing Desk's rewrite of a long paragraph met the same refusal (#2539).
- **What Creek finds about you comes from your words.** Decisions, paradoxes,
  plans you gave up and practices were looked for in every note, so an answer from
  ChatGPT or Claude could become a decision or a habit of yours. They now read only
  what you wrote yourself, which also saves a model call for every answer in an
  imported chat. Pages made before stay until you delete them (#2554).
- **A letter teaches.** `POST /v1/letters` used to read one entry and one margin
  note, and could only agree with you. A letter is now written by your Whole
  Adept: you, further along, reaching back. It names the Frequency, Mode, Phase
  and dosage you are writing from, remembers up to three of your own past notes,
  uses what your course teaches about that place, and leaves you one step. An
  entry flagged for care gets a short, careful letter instead (#2530).
- **A letter goes with the notes it was shown.** Erasing a note erases every
  letter that read it, and the app that asked for the letter is told which notes
  those were (contract 0.67, #2531).
- **Read letters side by side.** `./scripts/bench.sh letters --out letters.md`
  shows the old and the new letter prompt for seven invented pages, with questions
  for a reader. `--mode live` writes the letters themselves (#2532).
- **Importing a second folder no longer sets the first one aside.** `creek
  ingest --type markdown` moved every note from any other folder to
  `10-Liminal/Orphaned`, because it took each file it didn't see for deleted.
  `creek sync` did the same. It now speaks only for the folder it reads. If your
  notes went missing this way, import their folder again and they come back
  (#2449).
- **A program is dated by when it was written.** `--type code` dates a
  TypeScript, Go or Rust file by its first commit, as it does Python. It used the
  day the repository was cloned.
- **Files Creek said it reads, and didn't.** A one-page scanned PDF is read with
  OCR like a longer one; it used to become an empty note and count as a success.
  `.markdown` and `.tif` files are found in a folder. Programs in other
  languages than Python are read by `--type code`, and a program goes to
  `01-Fragments/Technical` whichever way it arrives. If you ran `creek process`
  over a `.markdown` file before, its old copy stays in `Unsorted`; `creek lint
  --check duplicate-source` lists it.
- **An export is read the way it was sent to you.** `creek ingest` takes the
  `.zip` that ChatGPT, Claude, Discord or Substack sends, as the docs always
  said, or the `conversations.json` inside it. `creek process --source
  ~/exports` finds an export in any folder below, zipped or not. `creek purge
  source --source-path <archive>.zip` erases everything that came out of one.
- **A local model reads the whole of a long note.** Creek asks Ollama for the
  room each prompt needs. Ollama's own default holds Creek's instructions and
  about 900 words, and it dropped the instructions first when a note was longer.
  `llm.context_tokens` sets the size by hand, for a computer short of memory. A
  managed vault keeps its container's setting.
- **Creek reads the file claude.ai sends you.** `--type claude`, `creek process`
  and an upload read claude.ai's own `conversations.json`: a list of
  conversations with their messages under `chat_messages`. Creek only knew a
  shape claude.ai does not write, so a real export gave no notes and no error.
  The shapes it read before still work.
- **Creek reads a Discord channel saved by DiscordChatExporter.** `--type
  discord`, `creek process` and an upload read its `.json` and its `.html`: one
  note per exchange, named after the channel and dated by when it was sent.
  Bots and Discord's own notices are left out, as they already were from a data
  package.
- **Creek installs with one command and checks itself.** `install.sh` installs a
  numbered release on a Mac with an Apple chip (macOS 14 or later) or on Linux,
  with the package versions the release was tested with. It needs no Python and
  no clone. The new `creek doctor` then says in plain lines whether the install,
  the vault, its settings, the AI model and the connection for assistants work,
  and how to fix what doesn't. `creek --version` prints the version. A `v*` tag
  builds the release, installs it on a clean Mac and a clean Linux computer, and
  leaves a draft for a person to publish.
- **Claude Desktop connects with one file and a folder picker.** Each release now
  carries `creek.mcpb`. Open it on a Mac, choose your vault's folder, and Claude
  Desktop starts the Creek you installed, with no settings file to edit. The
  Intimate notes limit applies as it does to every assistant.
- **A scan sent through an assistant is read.** `creek.upload` and
  `creek.ingest` stored a scanned PDF as an empty note, and read pictures even in
  a vault with `ocr.enabled: false`. Both now follow the vault's `ocr` settings.
- **Creek waits for a model on an ordinary computer.** It gave the local model 30
  seconds for each note. Without a graphics chip the default model needs longer
  than that to read one, so nothing was ever classified there. It now waits ten
  minutes, and `llm.request_timeout_seconds` changes that. A managed vault still
  waits 30.
- **A model that answers nothing is no longer a success.** `creek process` and
  `creek classify` said `Errors: 0` and exited 0 when the model failed on every
  note. They now say how many it failed on and why, and exit 1 when it was all of
  them.
- **The voice folders can fill.** The model is now told what each level of
  confidence looks like in a text. It used to be shown five bare words, and the
  voice reports learn only from notes it reads as settled or conviction.
- **A report with nothing to write says why.** `creek.report` answered `ok` with
  an empty list. It now carries `nothing_written`, the sentence `creek report`
  prints, and that sentence says what makes a note count (contract 0.65).
- **A newer export adds only what is new.** claude.ai and ChatGPT put the date
  in the name of every export, and Creek filed the same chats again under each
  name. It now knows a chat turn, a Discord exchange or a post by its words and
  its moment. A note keeps the export it first came from as its source. `creek
  ingest` also stops calling a note it already had "created".
- **Running `creek process` again costs nothing for what is already filed.** It
  asked the model about every note each time and threw the answers away. It now
  asks only about new notes, and says how many it already had.
- **Editing a page and importing it again updates its note.** `creek process`
  made a second note of any page that had changed, and one more for each later
  edit. It now rewrites the note the page already has and prints `Updated`, as
  `creek ingest` always did (#2452). A page the model has read is not read again
  by `creek classify` or the nightly pass (#2453), or for a few typos in a long
  page (#2454). A vault from before this learns its files the next time you
  import them, so import once before you edit.
- **Links open the page they name.** Obsidian finds a page by its file's name.
  Creek linked threads and eddies by title and saved them as a date and a slug,
  and its reports linked notes by an id no file has, so a click made a new empty
  note. A thread or eddy page is now named for its title, and a report links a
  note's file. Your next `creek link` renames the pages you haven't edited; run
  each report again to correct its links. An intimate note is named by its id
  and not linked, because a link would show its title (#2455).
- **The compost report lists the threads that are alive.** It looked in the threads
  folder and not in Active, where they are, so it always said there were none. A
  thread with an intimate note in it isn't listed, nor one that no note is in
  (#2458).
- **A slow computer reads every note.** Creek sent Ollama five notes at once, and
  Ollama reads one at a time, so the others ran out of time waiting: with
  `mistral` on a computer without a graphics chip, 35 of 52 were given up on.
  It now sends one at a time. A vault made before this has `max_concurrent: 5`
  in its `creek_config.yaml`; delete that line, unless you start Ollama with
  `OLLAMA_NUM_PARALLEL` (#2466).
- **A first import has no alarming notice.** `creek process` told every new vault
  that its text files were "contested" and how to purge them, though nothing was
  wrong. It now speaks up only when your vault holds two notes for one file, as
  one filled long ago may (#2470).
- **Creek's packages import on their own again.** `import creek.vault`,
  `creek.link` or `creek.lint` failed in a script that loaded nothing else first;
  the commands weren't affected (#2472).
- **A folder imported as two types gives each file one note.** The generic type
  filed a text file, spreadsheet or web page again after the right type had, and
  the other way round. The type that filed a file first now keeps it, and
  `creek ingest` says how many files it left alone (#2474).
- **A local model can't ramble until time runs out.** Now and then a small model
  reasoned about one note without end, and Creek gave the note up after ten
  minutes. The answer's shape now limits each text in it (#2476).
- **One long text can't cost a whole report.** The shape a local model's answer is
  held to now limits each reason, quotation and claim, not only how many there
  are (#2478).
- **Compost finds the plans you gave up.** `creek compost scan` read a note
  only if it sounded like one of nine example passages, and notes about
  abandoned plans hardly ever did. The model now reads every note, one call
  each. The number is shown first, and you are asked before it starts (`--yes`
  skips the question). A second scan reads only what is new or changed. A note
  the model can't answer about is counted and asked about next time, where it
  used to go to the review folder (#2479).
- **A new vault has no folder that stays empty for good.** `creek init` no longer
  makes `00-Creek-Meta/Templates` and `00-Creek-Meta/Scripts`, which nothing ever
  wrote to. If yours are empty, you can delete them (#2423).
- **Voice samples stay yours to save.** An assistant's voice report writes the
  profiles and leaves `07-Voice/Register-Samples` as it is, now on purpose. It may
  see fewer notes than you do, and saving samples removes the ones a run didn't
  choose. `creek report --type voice` saves them (#1204).
- **A picture's note shows the picture.** Creek copies each picture and scanned PDF
  it imports to `01-Fragments/Images/Originals`, because Obsidian shows only what
  the vault holds and these notes opened with a missing file. The copies take up
  space, and `creek purge` erases one with its note. Import your pictures again and
  the notes you have get theirs. `creek lint` no longer calls a link to a picture
  or PDF in the vault broken (#2436).
- **An assistant can say why it can't write in your voice.** `creek.revoice` needs
  samples of your writing, which only `creek report --type voice` saves. Its
  description now says so, and the docs no longer name a command Creek doesn't
  have (#2485).
- **A local model can rewrite a text in your voice.** `creek.revoice` got its text
  back wrapped in the model's own remarks, and one with headings or footnotes was
  refused. A model on your computer now rewrites the paragraphs only, and Creek
  keeps headings, quotations, footnotes, tables, code and pictures as they were. A rewrite
  that drops a `[[link]]` to a note is no longer accepted (#2487),
  and neither is one that breaks the mark of a footnote. Moving an address away
  from the end of its sentence no longer counts as losing it (#2489).
- **Discord conversations read forwards.** Discord's own package runs newest
  message first, and Creek wrote each conversation in that order and dated it by
  its last message. They are now written oldest first and dated by their first.
  Each attachment's address is kept under its message, and a direct message, a
  group or a channel you have left is titled with the name Discord gives it
  rather than a long number. Import the same package again and the notes already
  in your vault are put right in place, keeping their files, their links and
  their classification; a note you have edited is left as it is (#2494, #2495,
  #2497).
- **An import says which Discord messages it left out.** Messages that are only
  an attachment, a link or an emoji, or are very short, are left out by default,
  and the run now says how many of each. The `cleaning.discord` settings that
  govern it were read by nothing, and now work (#2496).
- **A captured Discord channel keeps the privacy level you declared for it.**
  The CrawDad bot now writes the level from `channel_privacy_tiers` on each
  message it captures, with the channel's and the author's Discord ids, and
  Creek files the note at that level. So the bot captures channels declared
  `intimate`, which it used to refuse because their notes would have become
  `personal`. Notes from a channel declared `open` are now `open`; they used to
  be `personal`. A channel declared `all` is still not captured. A note already
  in your vault keeps its level (#1262).
- **An unzipped Substack export's subscriber lists are never imported.** Read
  as a folder by `creek process`, or by the spreadsheet and plain-text readers,
  the export's `email_list*.csv`, `*.delivers.csv` and `*.opens.csv` each became
  a note of other people's email addresses. Every reader now leaves them out and
  the run says how many, and `creek process` no longer stops at its redaction
  gate because of them (#2493).
- **Erasing a whole import takes minutes, not weeks.** `creek purge source` and
  `creek purge daterange` reread every page of the vault for each note they
  erased. They now read the vault once and visit only the pages that name a note
  being erased. What is erased, and what the audit records, is unchanged
  (#2503). A thread or eddy also stops counting a note that was erased, which it
  never did for a note that names the page by a link (#2504).
- **A Substack post keeps its subtitle and what it embeds.** The subtitle now
  stands under the title. A video, a song, a gallery or a card for another post
  leaves a link where it stood, and a person mentioned by name keeps the name:
  all of these used to vanish from the text. The note also says whether the post
  was ever published and who may read it, and importing no longer prints a
  warning for every post. Import the same export again and the notes already in
  your vault gain what they lacked, in place. Saved web pages keep their embeds
  too (#2498, #2499).
- **Import notices are said once, and mean something.** An ordinary link to a
  document or a song is no longer counted as a random-looking secret, and each
  notice prints once instead of twice (#2500).
- **Reports finish with a local model.** Small models often leave off a closing
  bracket, and Creek then threw the whole answer away. It now tells Ollama the
  exact shape of the answer for the decisions, paradox, synchronicity and voice
  reports, the draft checks and `creek compile`.
- **A ChatGPT conversation is the one ChatGPT shows.** After an edit or a second
  try, Creek filed whichever version had the most messages. It now follows the
  one on screen and says how many messages stand in the others. A last question
  that was never answered is kept, from Claude too. A spoken message is its
  words, a picture or a file is a line with its name, and neither is a piece of
  code. An unzipped export's `chat.html`, a second copy of everything, is no
  longer filed as one enormous note (#2505, #2506, #2507, #2508). Nor are a
  Substack export's table of posts and Discord's own readme filed (#2513).
- **Redacting a chat export no longer takes it apart.** `creek redact --apply`
  took most message ids for random secrets and overwrote them, and a ChatGPT
  conversation could not be followed after that. An id in the standard form
  (a UUID) is now left alone (#2511).
- **A ChatGPT note holds what ChatGPT shows.** Hidden marks around citations and
  names are gone from the text: a name is its name, a product's too, and a
  citation is its link. Where the export doesn't say what a citation points at,
  the note says so and the run counts it (#2522, #2523, #2534). A picture that a
  tool made is a line in the answer it belongs to. A voice message without its
  words, or an answer that was only code or reasoning, no longer becomes a note
  with nothing under its heading. The run says how many it left out, and how
  many group chats, which stay out because they hold what other people wrote
  (#2515, #2516, #2517).
- **A small local model says no.** Creek showed the model a filled-in example, and
  `llama3.2:3b` copied it: 45 of 48 notes came back as forming. It also said yes
  to nearly every question, so ordinary notes became decisions and paradoxes.
  Creek now shows blanks to fill, holds a local model to each dimension's own
  values, and asks what kind of note or pair it's reading. A small model still
  finds some paradoxes that aren't there; a larger one finds fewer (#2456).
- **A note that only says what happened files no practice.** A small model found
  a practice in every note, three days on the couch included, because every
  answer it was offered was one. Creek now asks first what the note is: an
  event, a feeling, an idea, a habit, a commitment or an insight. The smallest
  models still find one in about half of such notes (#2464).
- **Ordinary words are not masked as secrets.** A name like
  `risk_management_strategy_overview` was taken for an API key, and
  `api_key=os.environ["API_KEY"]`, `your-api-key` or `max_tokens=4096` for a
  secret. They are left as they are now. Anything that could be a real value is
  still masked. A note already in your vault keeps the mask it has (#2518). The
  same goes for code that holds no value, like `token = get_token()`, and for an
  empty password (#2525).
- **A secret in JSON is masked.** `"access_token": "<a random value>"` was left
  readable, because Creek looked for an `=`. A `next_page_token`, an address and
  ordinary names stay (#2524). `"password": "<anything>"` is masked too (#2528).
  A git address, like `git@example.com:name/repo.git`, no longer is (#2535).
- **An assistant finds your vault wherever it starts Creek from.** `creek init`
  writes the vault's path as "this folder", and an assistant such as Claude
  Desktop starts the server from another one, so it answered as if there were no
  vault. `creek-tools-mcp --vault <path>` names the vault, and refuses a folder
  that isn't one. Setups that already work need no change.
- **A reflection no longer comes back empty over a bracket.** With `llama3.2:3b`,
  5 answers in 14 were thrown away for a bracket out of place, and the writer
  was told there was nothing to say. Ollama is now given the exact shape, as it
  is for the reports, and all 14 came back whole (#2461).
- **A draft that starts from a thread is written from its notes.** `creek mine`
  looked for the thread's id in each note, and notes name a thread by title, so
  the idea had no sources and the model made the draft up (#2467).
- **An RTF file reads as its words.** It was kept as raw formatting codes. Import
  the file again and its note is corrected.
- **Substack posts keep their title and date.** Every post in an export was filed
  under its file name and the day you imported it. To correct posts you imported
  before, remove them with `creek purge source substack` and import the
  export again.
- **A practice page is named in words.** One made from a scan or a program was
  named after the codes at the top of its note.
- **What an assistant sends keeps its name.** An uploaded `letter.pdf` becomes a
  note called `letter`. It was called after the id the assistant sent with it.
  A journal entry's note is called `Journal` and the day it was written.
- **Two messages say what is true.** A new vault is no longer told that its notes
  will be duplicated until it runs a migration, and finding out takes about a
  second in a vault of 35,000 notes, not most of a minute (#2438). A second long request, such as a
  draft asked for while another is being written, is told that one is still
  running. It used to hear that the vault was unavailable.
- **A dated note is filed under its date.** A note with `date: 2026-11-02` was
  filed as `2026-11-01-…`, and a document read in the evening in California as
  the next day. Notes already in your vault keep their names.
- **A scheduled sync files what it fetches from Google Drive.** `creek sync`
  downloaded new files and stopped there. It now makes a note of each, as a sync
  over the network does, and names a file it has no reader for (#2445).
- **A vault without Google Drive can be synced.** Drive is on by default, and in
  a vault that never connected it every scheduled run ended in a traceback
  before it reached the journal. Drive is now one line in `creek sync --status`
  that says what to do, and so is a Drive that is offline (#2443). Whatever
  goes wrong with one source, the others are still synced (#2451).
- **Four smaller repairs.** `creek classify --calibrate` works in an installed
  Creek, because its examples come with it. `creek classify` says why the model
  gave no verdict, as `creek process` does. A Google Drive sync follows the
  vault's `ocr` settings, so a synced scan is read. `docs/seeding.md` describes
  the Claude export claude.ai really sends.
- **The schedule Creek writes can find Creek.** `creek sync --install-schedule`
  now names the `creek` you ran by its full path, starts it from the folder you
  ran it in, and tells it where Tesseract is. A schedule written before this
  never ran unless you edited it: write it again and load it (#2444).
- **Erasing a note no longer warns about Adepthood folders.** `creek purge`
  printed the warning for every note filed from outside the vault (#2446).
- **An installed Creek puts the ontology in new vaults.** `creek init` copied it
  from the repository, so a Creek installed any other way left that folder empty
  without saying so. The package now carries the file.
- **An assistant on your own computer can no longer ask for Intimate notes.**
  Claude Desktop, Claude Code and other assistants start `creek-tools-mcp` on
  your computer and send what they read to the company that runs their model.
  Such an assistant could ask for `intimate` or `all` and get the notes. A
  local server now refuses both before reading anything, as a network server
  always has, and records the attempt. `creek.handshake` offers `open` and
  `personal` only. **If you relied on this,** start the server with
  `--allow-intimate`; CrawDad needs it only if you declared a channel
  `intimate` or `all`. Your own `creek` commands are not affected.
- **A vault can say which tracked habits an entry says were done (#2392).**
  `POST /v1/completion-checks` (contract 0.66) reads one entry and the habits
  and practices the caller tracks, and answers each one the writer says they did
  with their own words. A model decides or the check is refused.
- **A small vault has the CPU to answer a reflection (#2388, RCA in
  `docs/rca/reflection-deadline-on-a-throttled-vault.md`).** On a managed vault
  whose CPU allowance was spent, a reflection ran past its 30 seconds. Three
  costs around it are gone:
  - A caught-up `GET /v1/access-log` read decoded and hashed the whole log every
    time. It now reads back from the end to the row the caller holds. A broken
    chain after that row is still served by a full pass, as before.
  - The vault image shipped no compiled bytecode, so every start compiled the
    standard library, the dependencies and Creek again. The image now holds it.
  - The background index check started while the reflection that asked for it
    was still being answered. It now starts once no reflection is waiting.
- **A woken vault answers before it checks its access log (#2389).** Every start
  read and hashed the whole log before the vault could answer anything. The
  check still runs once per start, with the same alerts, but a minute later on a
  worker thread, or when the vault stops if that comes first. It covers the log
  as it stood at the start, so rows written meanwhile cannot hide damage or be
  mistaken for it.
- **A link planted in the vault cannot carry outside text out of it (#1797).**
  The voice samples, profiles and style fingerprint, the tag garden, the
  compost and unnamed notes, cluster names, the review queue, the pages a
  reflection names and the lint checks that quote a note all followed a symlink
  out of the vault. They now skip it and log a warning, as the draft, state and
  mining readers already did. A vault with no such link reads exactly as before.
- **A compiled page says how private it is (#1282).** `creek compile` writes the
  strictest `privacy_tier` among the page's sources and the notes they were
  split from. A re-compile can raise it and never lowers it. A page with no
  level still reads as `intimate`.
- **Another author's note cannot be found or tombed by id, by decision
  (#1424).** A test now pins that `find_fragment` and `tomb_fragment` leave
  `11-Other-Authors/` alone.
- **Superseded thread and eddy pages can be archived (#1381).** A cluster that
  gains a note gets a new page, and the old one stayed behind for good. The
  link pass now takes the old page's link off its members once all of them have
  the new one, and the new `creek archive-superseded` lists the pages no
  fragment cites. With `--apply` it moves them to `00-Creek-Meta/Archive/`,
  where nothing reads them as live and an erasure still reaches them. Nothing
  is deleted. Creek now records a digest in each page it writes
  (`generated_sha256`), so a page you edited, or one with no digest, is left
  where it is and listed. No schedule and no other command runs it.
- **You can name the encoding of a CSV source (#1610).** Creek cannot tell a
  Czech or Turkish CSV in an older encoding from a Western one, so it garbled
  some letters and logged a warning. The new `sources.encoding` setting maps a
  folder or file to its encoding, such as `iso8859-2` or `cp1254`, and the CSV
  files there skip detection. A file that does not decode that way is reported
  and skipped. A name Python does not know stops the config from loading.
  Without the setting nothing changes. Covers `creek ingest`, `creek process`
  and the Drive sync.
- **Redacting a large file no longer slows with the square of its size
  (#946).** Masking compared every match with every long token in the file, so
  a 20 MB export full of ids could take most of an hour. It now looks each
  match up directly, reads the tokens once, and does the same for the scan on
  every import. What is masked is unchanged, byte for byte: text joined to a
  match by `-`, `_`, `/`, `+` or `=` is still masked with it, for every
  pattern. The docs now say so, and warn that a `false_positive_allowlist`
  entry naming a token with a real secret in it leaves part of that secret
  readable.
- **The scheduling guide says what a nightly pass sends to the cloud (#1435).**
  Behaviour is unchanged. `docs/sync-scheduling.md` now states that with
  `CREEK_CLOUD_CONSENT=1` and a cloud classifier, every scheduled Tier-B pass
  sends the text of every note it classifies unless the note is marked
  `intimate`, unmarked journals and recovery writing included, and that marking a note `intimate` keeps it out.
- **A ceiling now limits what `creek.classify` shows a cloud model (#1748).** A
  fragment whose recorded tier is above the caller's ceiling is no longer sent
  to a cloud provider or the shared pool. It is skipped, not judged by a rule
  and not marked as classified, so a pass at a higher ceiling still picks it up.
  The result counts the skipped ones in `withheld_above_ceiling`, and the stage
  log records the pass `partial`. The default ceiling is `open`, so an agent
  that wants `personal` notes classified by a cloud model must ask for
  `personal`. A local classifier is still shown every tier, and a fragment with
  no recorded tier is still sent. `/v1` classification jobs go through the same
  tool, so one declared at `open` is held to it too and reads `complete: false`.
  The CLI, `creek process`, `creek sync` and `creek fill` are unchanged.
- **A remote agent runs one whole-vault pass at a time (#1606).** On the network
  transport `creek.classify` and `creek.link` share one slot. A second call is
  refused while a pass is running, a `/v1` job in the same process included,
  with one fixed reason, and is audited as refused. The slot is freed when the
  pass ends or fails. `stdio` is unchanged. `creek.classify`'s `errors` used to
  quote file paths, which are note titles; each entry is now one fixed sentence,
  and `creek classify` in the terminal still names the files.
- **`POST /v1/reflections` names the past notes it draws on (contract 0.63,
  #2288).** A margin note may carry `past_note`, with a quote checked against
  the note, and `past_notes_unavailable` says when none could be looked up. The
  body takes `journal_external_id`, the caller's own id for the entry, so it is
  never read beside itself and is placed by the labels it already has.
- **Reflections are read beside the right few past notes, in the voice that fits
  the entry.** A reflection used to parse every fragment to rank titles by
  embedding. It now finds at most three of the owner's own notes by the entry's
  frequency, phase and dosage, the opposite dosage included, through the
  fragment index, and sends a short passage of each. The work is the same at
  2,000 and 50,000 fragments. The entry's position also switches on the
  owner's frequency, phase, mode and register skills. An entry nobody has placed
  costs one extra short model call. A reference to a past note is checked
  against its text, and a margin note quoting words the writer never wrote is
  dropped. `creek.reflect` may answer `past_note` on a note and
  `past_notes_unavailable`. A letter's related pages no longer read every
  fragment to check a page's sources. See ADR-0022. Settles #2288.
- **A note's privacy level is yours, and every import is scanned (#1228,
  ADR-0021).** What you bring in is `personal` unless you mark it: with
  `privacy_tier` in the file's own front matter, or for a whole import with the
  new `creek ingest --tier`. Creek no longer raises a note to `intimate` for
  being a journal, holding a recovery word or sounding confessional, nor lowers
  an essay to `open`, and neither an edit nor `--force` changes a level on
  record. A note with no level reads as `personal`; a compiled page with none,
  or a level nobody can read, still reads as `intimate`. `creek classify
  --retier` is gone, and `retier` over MCP and `/v1` is accepted and ignored.
  Every import also masks keys, passwords, card and Social Security numbers in
  the note (`masked:`) and names the emails, phone numbers and IP addresses it
  leaves (`contains:`). The imported file is unchanged.
- **The decisions report gives the right reason for holding a note back
  (#2380).** It still said that a note with no `privacy_tier` counts as
  `intimate`, and to re-run `creek classify`. Neither is true since a note's
  privacy level became yours. It now says that the note is marked `intimate`
  and that you let it in by changing `privacy_tier` on the note. The `notice`
  of `creek.report` over MCP carries the same words.
- **A slip in a note's header no longer loses its privacy mark (#1406).** One colon too
  many in a title makes the whole front matter unreadable, and a `privacy_tier:
  intimate` under it went with the rest: the note was filed as `personal`. A header that
  can't be read and has a mark is filed as `intimate` now, and the warning names the
  file. Three more failures were hidden by a catch-all. `creek ingest --refresh-dates`
  lists a source it can't open as an error and not as one without a date. A reflection
  or letter that loses its related notes says so in the server's log. A failed
  provisioning job names the kind of error it hit.
- **`creek lint` lists notes with a lower privacy level than their original file
  names (#2632).** The new `privacy-level` check finds the notes that lost their mark
  before #1406 and were filed as `personal`. It gives each note's path and both levels,
  and changes nothing: a level you lowered yourself is listed too, and is no error. The
  summary counts the notes whose original can't be found or opened, which it can't check.
- **A reflection that cannot be grounded no longer reads the whole vault.**
  The managed vault image has no local embedding model, and a reflection paid
  by the writer's own key takes the local route. Every such reflection, and
  the related pages of every such letter, parsed every fragment, failed to
  embed the query and dropped the result, so a large vault could pass the 30 s
  request deadline for nothing. The route is now asked for its model first.
  The answer is the same: ungrounded. Bounding the read when grounding does
  work stays with #2288.
- **A test holds the shared pool to that same question (#2371).** The pool needs
  no local model, and a change that asked it for one would have switched
  grounding off on a managed vault unseen. No behaviour changes.
- **A scoped purge erases the notes written from a pair (#2366).** A paradox or
  synchronicity note holds both fragments' titles and a model's sentence about
  them. Purge took the erased id out and left the words, in the note and in an
  `intimate` paradox's stub. It now deletes both when either fragment goes, or,
  where the owner wrote under the reflection prompt, keeps only that. They are
  counted as `pair_notes_erased` (CLI, audit log, `creek.purge.*`), and pair
  notes an earlier purge left behind are cleared by the next one.
- **A scoped purge reaches a note moved to `10-Liminal/Unnamed/`, and the weekly
  digest that quotes it (#2369).** Purge looked under `01-Fragments/` only, so a
  note moved or copied there by hand stayed whole, and its title and first words
  stayed in the digest. Every file that holds the purged id is now deleted, with
  every digest that lists it, and all are named in the deleted files. Digests now
  keep each note's id in a hidden comment so that a purge can find them.
- **A scoped purge takes a note's words out of the pages Creek wrote from it
  (#2614).** Purge removed the id and the links, and left the note's whole text in
  the `prompt:` of a draft, its passages in voice skills, and its title or a
  model's sentence in decisions, compost notes, compiled pages, phase maps and
  register summaries. A page made from that note alone is now deleted and named
  among the deleted files. One made from several loses what came from the note. A
  draft is never deleted: it loses its prompt, and new drafts keep only a hash of
  it, `prompt_sha256`. The next purge also cleans what an earlier one left.
- **A purge says which of your past reports still name the note (#2631).** State,
  lint and review-queue reports kept an erased note's title, and nothing said so.
  You keep them, so a scoped purge now changes none of them, and it prints each one
  with the lines that name the note and a command to look at them, in a dry run
  too. The new `creek purge redact-report REPORT --lines 14,32` shows the lines, and
  with `--apply` replaces them with `[redacted by owner]`. The audit log and the
  `creek.purge.*` tools carry the paths and line numbers, never the words
  (contract 0.69).
- **A phase map never names an intimate note (#2615).** It left out the link and
  still wrote the title. The note is now counted and shown by its id.
- **An empty `privacy_tier:` counts as none (#2643).** A Markdown file with the line in
  its header and nothing after it was not imported, and a note in the vault whose level
  you had emptied disappeared from every report. Both are `personal` now, as a note
  without the line is, and `creek classify` writes the level in. A compiled page with an
  empty level still reads as `intimate`. A word that is no level, such as a typo, still
  keeps its file out of the import, which lists the file under its errors.
- **The pool no longer turns away the reports' judge, the voice judge and the model that
  names threads and eddies for want of a privacy level (#2644).** The shared pool
  refuses a call that doesn't say how private its text is, and these three never said.
  Each call now names the strictest level of the notes in it, where a note without a level counts as `personal`.
  An intimate note is in no call to the pool. A judgment made inside another request no
  longer leaves its own level behind for what that request sends next. A call that is too
  long for the pool is still refused, which ten long notes in one decisions call are.
- **A scoped purge cleans a provenance log that was never migrated (#2351).**
  An older vault holds the log as one array, `provenance.json`, which only the
  next write migrates. A purge that ran first, or a vault with both files, kept
  the purged page's title there. Purge now removes those rows from the array as
  it does from `provenance.jsonl`, and counts them in `ledger_rows_removed`.
- **A scoped purge erases the vault writer's own records of a page (#2131).**
  Each folder's `.id-index.jsonl` and `Processing-Log/provenance.jsonl` spell
  a page's title-derived filename, and a `04-Praxis/` title is its source
  fragment's first sentence. `creek purge fragment`, `source`, `source-path`
  and `daterange` deleted the page and left both. They now remove every row
  naming a deleted page, re-chain the provenance rows that remain, and count
  the rows in `ledger_rows_removed`, in a dry run as well.
- **An interrupted purge or report leaves the note it was rewriting whole
  (#2276).** Purge's reference scrub, count update and classification reset,
  the four voice notes and the four wavelength notes truncated an existing
  note before writing it. They now stage and rename, keeping its mode and
  owner. The staged writer also writes through a symlink, as `write_text`
  did, where it used to replace the alias with a copy.
- **`creek mine` and `creek state` see the synchronicities the report wrote
  (#1438).** Both looked for `fragment_a_id` and `fragment_b_id`, which
  `creek report --type synchronicity` never writes, so a vault full of
  synchronicity notes produced no echo chain and an empty Surprising
  Connections section. They now read the note's `fragments:` pair, and skip one
  with a purged end. The miner's empty-state hint names
  `creek report --type synchronicity`, not `creek link`, which writes none.
- **An `intimate` paradox note holds none of its fragments' words (#1506).**
  `creek report --type paradox` writes the two excerpts and the model's
  tension to `10-Liminal/Compost/intimate-stubs/`, as `creek save` does an
  intimate body, and the note keeps the links and a pointer. Other tiers are
  unchanged. Notes already on disk are not rewritten.
- **A cluster page is not named after text that changed while it was being
  named (#2278).** `creek link` dropped a cluster whose member was withdrawn
  during the unlocked naming call, but wrote the page when a member was
  edited. Both now wait for a later pass, as the member's own link already did.
- **A privacy tier on a model is a real tier (#1792).** Fragments, compiled pages, author
  manifests and medium contracts typed their tier as `PrivacyTier` but held a plain
  string, so a check written as `is PrivacyTier.INTIMATE` passed the type checker and
  missed an intimate note. The tier is now kept as the type says, and a test fails for
  any model that doesn't. Nothing written to a vault changes.
- **One fail-closed reading of a missing or unknown `privacy_tier` (#2291,
  #1752, #1742, #1743).** The fragment, MCP and index readers share
  `creek.vault.tier_reading`; `fragment_tier` answers an enum member, not a
  bare string; and the compile prompt and the voice corpus treat a tier they
  do not recognise as `intimate`. No tier that validates reads differently.
- **`creek.compile` answers on a vault opened through a symlink (#1296).** It
  wrote the page, then failed computing the path it reports.
- **A weighted classify pass uses the model each fragment's tier was given
  (#2362).** With `weighted_classification` on, the pass built its own model
  client from the tier's settings. A local model ruled out for INTIMATE text
  was sent it anyway, and a writer's request-scoped key was not used. The pass
  now asks the tier's own classifier: a fragment no allowed model can judge is
  left unclassified and counted in `llm_call_failed`, and a refused key ends
  the pass, as they already did without the setting. An Ollama that stops
  answering mid-pass fails its fragment, not the whole pass.
- **A note linked from outside the vault reaches no draft, seed or state
  report (#1789, #1794).** The loaders behind `creek mine`, `creek draft`,
  `creek state`, the voice skill tree, the compiled-page index and the
  wavelength reports each walked their folder themselves and read a symlink
  that left it. They now share one contained walk. A linked published essay
  still suppresses the seed it echoes, held at `intimate`. While a linked
  fragment sits under `01-Fragments/`, `creek state` and the skill tree below `intimate` withhold
  every eddy and thread title, because the refused note may have been what
  held one back.
- **The Unnamed digest compares only runs taken at the same tier ceiling
  (#2264).** `unnamed-history.json` records each run's `tier_ceiling` and keeps
  one row per week and ceiling. A row without one reads as `all`.
- **Setting one weight no longer discards the other defaults (#1949).** The
  three weight maps under `ai_style` and the four authority maps under
  `voice_audience_weighting` are laid over their defaults, so a config that sets
  one entry keeps the rest, including any a later release adds. The range rules
  run on the merged map. `replace: true` inside a map uses only the entries
  listed. **On upgrade,** a vault that sets part of a map gets the defaults for
  the entries it left out; a file written by `creek init` lists them all and
  does not change. `python -m creek.effective_weights --vault <path>` prints the
  weights in force.
- **The pool admin key's custody cannot be dropped by accident (#1946).** A
  control plane that declares no admin key in use, but carries an expiry or the
  key file, refuses to start with `pool-admin-key-undeclared` (43). The deploy
  authorization is now `creek_fly_pilot_deploy_authorization_v2` and must
  answer `pool_admin_key_in_use`, so a redeploy that forgets
  `--pool-admin-key-expires-at` is refused. `render` and `deploy` print the
  regime.
- **A converge run shows a volume it changed behind a running Machine
  (#2321).** Each printed allocation whose volume drifted has a `volume` line
  with that volume's outcome. Its Machine may still read `skipped-running`.
- **A reading recommendation follows the working directory's config (#1992).**
  With no other config found, a change to `./creek_config.yaml` now starts a new
  cache revision instead of reusing an answer for up to ten minutes.
- **Vault Machines run with proxy autostop off (#2310).** A managed vault
  Machine is created and converged with `autostart: true` and
  `autostop: "off"`, so the Fly proxy no longer stops a Machine whose job has
  no traffic; the vault's own idle exit (#2204) stops it. Routing accepts the
  requested service and Fly's echoed forms of it only (`"off"` or `false`,
  with or without `force_instance_key: null`). A Machine still on
  `autostop: "stop"` answers the retryable `awaits release convergence`
  refusal until the converge rewrites it, as for any release. The operator
  policy's `max_continuous_running_seconds` is now refused below 36000
  (`CONTINUOUS_RUNNING_FLOOR`, the longest healthy pass at the capacity
  envelope: 1,800 CPU-seconds at the 5% duty cycle), and the documented value
  is 86400. A policy file that set 14400, the earlier example, no longer
  loads. The unused `FlyProviderDriver.run_background_job` is removed.

- **A Voice Draft's deletion can be retried until it is confirmed (contract
  0.62, #1854).** `DELETE /v1/voice-drafts/{external_id}` of a draft already
  gone answered `privacy_refused`, so a caller that lost the acknowledgement
  could never confirm the withdrawal. It now answers `deleted` again. Either
  way the draft's index row, cached vectors and ledger rows are removed and
  read back as absent first; if one cannot be, the answer is `503` and the same
  request finishes the work. A caller below 0.62 is answered as before.
- **Pipeline status says which folders only the command line fills (contract
  0.68, #2611).** `10-Liminal/Compost`, `Compost/Review`,
  `Compost/intimate-stubs` and `Orphaned` had a writer and nothing more, so on a
  managed vault, where they can never fill, they looked about to. Their rows on
  `GET /v1/pipeline/status` now carry `command_line_only` with the reason, read
  from the same registry the every-folder test lane reads. A caller below 0.68 is
  answered as before.
- **The stand-in reset clears the old voice profiles (contract 0.68, #2607).**
  `creek reset-stand-ins` left `07-Voice/<register>-profile.md` in place, with the
  keyword metaphor families and the passages the old score picked, and did not
  say so. They are cleared and counted as `voice-profiles` now. A profile that was
  saved again after it was written is counted and kept. Below 0.68 the reset over
  `/v1` leaves them alone, since it could not report them.
- **Pipeline status lists voice jobs (contract 0.62, #2359).** `jobs` on `GET
  /v1/pipeline/status` left them out, so a failed voice pass showed nowhere.
  They now appear with `kind` and `method` `voice`. A caller below 0.62 is not
  sent them, and they do not use up its ten rows.
- **Erasing a fragment also deletes the link pass's similarity memo (#2280).**
  The memo beside the embeddings cache holds a fingerprint taken over every
  fragment, the erased one included, and stayed until the next link pass. A
  purge now deletes it with the cached vectors, and the next pass rebuilds it.
- **A letter in the owner's voice is written when the voice makes the prompt too
  long (#2143).** The voice instructions could push a prompt past the shared
  model's size limit, and the letter failed. It is now written in the default
  voice, and the response's `voice` says so. The entry is never shortened.
- **crawdad files the paradoxes it finds (#1493).** Its automatic `creek.save`
  sent no body and no tier, so every one was refused. It now sends the text that
  named the paradox, at the strictest tier read in that turn.
- **crawdad no longer files a paradox because it read the word (#1043, epic
  #2155).** Any tool result with "paradox" in it filed a note in
  `10-Liminal/Paradoxes`, a clean lint included. It now files one only when a
  tool's own result counts one: a `creek.lint` paradox check that found some, or
  a paradox `creek.report` that wrote some. Prose alone files nothing.
- **Two upload behaviors are settled and written down (#2324, #2325).** After a
  whole-vault purge a staged upload's job is unknown, because an erased account
  keeps no record of it; a one-document purge still answers `purged`. Over MCP,
  `creek.upload` keeps waiting for a busy vault and then refusing.
- **A classification pass says when it used two models (contract 0.61,
  #1921).** On a vault whose classification stage is the shared pool, a cloud
  key or a writer's key, `intimate` fragments go to the vault's own model, but
  the result named one `inference_source` for the whole pass. The result now
  carries `split_route`, `true` when any fragment went to a route other than
  the named one. A caller below 0.61 is answered as before.
- **Two MCP results and the handshake stop overstating what happened
  (contract 0.60, #1511, #1923).** `creek.report` with
  `report_type="decisions"` now says how many fragments the intimate screen
  withheld (`withheld`, and the CLI's own `notice` when it is not zero), so an
  agent can tell "no candidates" from "candidates were refused".
  `creek.reflect` reports `grounding_dropped` when neighbours were dropped to
  fit the prompt cap, the operator log records the counts on both surfaces,
  and a dropped neighbour no longer selects a `related_*` page.
  `GET /v1/capabilities` serves `inference_pool: true` only when the vault's
  `generation` route is the pool, not wherever a pool is pinned. No `/v1`
  route, field, status or error code moves; `0.59` stays served.

- **An index row whose stored value does not parse no longer answers `500`
  (#2292).** A hand-edited or renamed tier in the fragment index raised a
  `ValueError` out of every index-backed route. The route now walks the vault
  instead, as it does when the index cannot be opened.

- **The OAuth resource layers refuse a `websocket` scope (#2267).** The
  protected-resource metadata, challenge and per-allocation layers relayed any
  non-`http` scope to the app below. They now defer to the one shared
  allowlist: `lifespan` passes, anything else is refused. No `http` behaviour
  changes.

- **The AI-style tells are report-only measurements (#2162).** Owner decision,
  2026-12-22: the tells in `creek/generate/ai_style/` (lexical, rhetorical,
  discourse, and the `voice_distance` built from them) are kept, and they
  never pass, fail, block, reject or rewrite a draft. Four places still acted
  on them and now only report. `creek draft` and `creek.draft` no longer
  rewrite an off-voice draft: the guard sanitizes, measures and stamps
  `voice_guard_status: measured`, and `ai_style.voice_distance_target` and
  `ai_style.max_revision_passes` are retired (an old config that sets them
  loads and ignores them). The Writing Desk's reflection node no longer raises
  `voice_fidelity` findings, so voice never turns `PASS` into `REVISE` or
  escalates a draft; `creek author` now prints the end-state voice rating on a
  `voice:` line and logs it, as `creek.author` already answered with
  `voice_rating`. `creek.revoice` no longer retries an off-voice attempt or
  picks between two by rating: only lost headings or citations earn the one
  retry, and the retry no longer carries the tells to the model. `creek
  voice-check` and `python -m creek.author.revoice_check` no longer exit `1`
  for off-voice. `creek lint` already only reported and is unchanged. No `/v1`
  route, wire field or error code moves. Mining by embeddings, the model
  jargon check and the retired quality scorer shipped earlier for #2162
  (#2330).

- **`creek ingest --refresh-dates` finds sources outside the vault again
  (#1595).** Since fragments stopped recording the host path, a source outside
  the vault was always reported as missing, which is every `creek sync` journal.
  It and `--pin-source-ids` now match the recorded digest against the folders
  the vault's config names: `source_drive` and the `sources:` in it. The path
  is never written back, and a source under none of them is still reported as
  missing.
- **A link inside a code example is not a link (#1460).** `creek lint`, `creek
  clean broken-links`, `creek clean orphans` and the markdown filter skip
  inline code and fenced blocks, so documented `[[syntax]]` is not reported as
  broken and does not count as linking a page. `00-Creek-Meta/Ontology/` was
  left out of the scan only for its one such example and is now scanned.
  `creek purge` still removes a purged name wherever it stands, code included.
- **The chatbot filter keeps answers it used to drop (#1427).** Two responses
  on either side of a dropped short message or tool call were taken for a
  regeneration, and the first was discarded; now only responses adjacent in
  the export collapse. `min_human_turn_length` measures the whole turn, so an
  "ok" sent just before the question stays. No CLI command or MCP tool runs
  this filter by default.
- **A move that cannot remove its source leaves no hidden copy (#1325).** When
  tombing or restoring a fragment failed at its last step, the new copy stayed
  on disk with no index entry. It is now taken back while the source is still
  there, and kept when it is the only copy left.
- **Erasing a whole vault no longer stops when an upload finishes beside it.** A
  waiting upload's file could be discarded just as the purge reached it, and
  the erasure then ended partway with later files still on disk. It now goes
  on, and still stops for a file it could not remove. A worker finishing a job
  at that moment can no longer write its content-free record back afterwards.
- **The vault writer and `creek redact` share one atomic write (#1405).** Their
  private copies are gone. File permissions do not change: a rewritten note,
  index or redacted file is still readable by its owner alone.
- **The control plane converges a release on its own (#2208).** A new vault
  image or runtime config no longer leaves every vault answering `503` until
  an operator converges each Machine over `fly ssh console`. The pilot's
  scheduler runs one release-converge pass after each completed fleet report:
  it converges one canary vault, re-proves it healthy on a later pass, then
  converges at most five stopped Machines per pass. A running Machine is never
  interrupted; it is converged once it stops. A failure never halts the
  batch: each failed vault is logged and listed in the release journal
  (`/data/vault-converge/release-<digits>.json`, `release.last_pass.failed`).
  The operator command now carries on past failures too, shares the journal
  under a lock, and an applied rollback holds the automatic pass off that
  release. `--disable-release-converge` switches it off. The identity rule is
  unchanged: routing still trusts only an exact Machine.

- **Clean up private text older versions left behind (#1403, #1488, #1280,
  #1384).** `creek compost rewrite` finds compost notes that name an intimate
  or paradox fragment and, with `--apply`, removes, rebuilds or renames them.
  A note you edited is listed and never changed. `creek lint` has three new
  checks, all read-only: `decision-source` reports a Decision note named after
  a fragment that is now intimate or gone, `stale-skills` a voice-skill tree
  generated before personal text was kept out of it, and `duplicate-source` a
  source file two ingestors both kept fragments for.
- **`creek skills generate` replaces the earlier tree and records what it
  quoted (#1280, #1281).** A skill file an earlier run wrote and this one does
  not is removed, so a thread that is now above the ceiling, or was renamed, no
  longer keeps its old file. Skills you wrote are left alone. A run with a
  raised `--include-tier` now lists the fragments it quoted in
  `audit/privacy.jsonl`, where the list was always empty. The classification
  guide now says that `--force` replaces manual decisions (#1551).
- **`creek.skills.refresh` records what it quoted, as the command line does
  (#2377).** Regenerating the voice-skill tree over MCP with a ceiling above
  `open` left no trace in `audit/privacy.jsonl`. It now adds one entry naming
  the tool, the agent that asked and the fragments quoted, also when the run
  fails part way. A refresh at `open` adds none.
- **Six more MCP tools record a raised ceiling (#2616).** `creek.mine`,
  `creek.draft`, `creek.report`, `creek.state.render`, `creek.mission` and
  `creek.author` left no trace in `audit/privacy.jsonl` when called above
  `open`, though the same commands do. Each call now adds one entry with the ids
  of the notes it used, also when it fails part way or runs as a job. A report
  and the state page read the whole vault, so their list is empty, as on the
  command line.
- **`creek ingest --rewrite-source-paths` takes your full paths out of older
  fragments (#1596).** Fragments written before #1575 record where the source
  file lived, such as `/Users/<name>/Documents/...`. This replaces that with
  the key newer fragments use. No id moves, and `creek purge source
  --source-path` still finds them by the real path. It needs
  `--pin-source-ids` to have run once, refuses if it has not, and has a
  `--dry-run`.
- **`creek draft` stops when the model cannot read an outline section
  (#1401).** An unavailable model, a failed call or an unreadable answer used
  to count as "nothing detected", so the draft was built from no signal and
  saved all-zero profiles. It now exits 1, naming the section and the reason. A
  model that detects nothing still drafts.
- **`creek author` refuses a medium contract that is not well-formed (#1464).**
  A contract in your vault with an empty `structure`, or weights that do not
  sum to 1, used to reach the writing desk. The command says which rule it
  breaks, and `creek.author` answers its usual desk failure.
- **Plainer CLI messages, and `--vault` for `creek gdrive` and `creek compost
  calibrate` (#1840, #1571, #1005).** Help text, summaries and `creek fill`
  hints say what happened and what to run next, without issue numbers or
  internal names. Scripts that match the old text need updating: `Link
  artefacts persisted:` is now `Link pages written:`, `similarity edge(s)` is
  `similar pair(s)`, and `unearned llm stamp(s) healed` is `false
  LLM-classified mark(s) cleared`. With `--vault`, `creek gdrive` and `creek
  compost calibrate` read that vault's own config; without it they read the
  working directory's, as before. `creek compile` prints the reason it refused
  and exits `1` instead of showing a traceback.

- **The decisions pass files a completed decision into
  `08-Decisions/Archive` (#2137).** Nothing used to move a decision there:
  `DecisionDetector.update_decision_phase` had no caller, so the folder stayed
  empty on every vault. When the owner advances a note's `status:` to a
  complete phase (`enacted` or `reflecting`), the next `creek report --type
  decisions` or MCP `creek.report` moves it from `Active/` under its own name,
  so links to it keep resolving. The phase is the owner's, read as written;
  the move asks no model, is idempotent, and touches only notes whose source
  fragment the run's privacy screens admit. The CLI prints the archived notes
  and MCP lists them in `report_paths`.

- **A placeholder eddy or thread page that cannot be removed keeps its
  members' links (#2229).** When a model named a cluster that had only a
  placeholder page and removing that page failed (`OSError`), the writer kept
  the old page, but the members were still stamped with the new name, a
  title no page carried. `drop_placeholder_pages` now puts such a cluster
  back on its placeholder: the page and its members' links stay as they
  were, the page keeps `needs-name`, it counts in `names_pending`, and the
  next pass asks again. Other clusters in the pass are renamed as usual.

- **A markdown upload no longer carries the #1329 "run `creek ingest
  --pin-source-ids`" advisory (#2139).** On a vault filled only through
  `POST /v1/uploads` every markdown upload after the first was told its vault
  was un-migrated, though an upload's identity is the upload ledger and a
  re-send returns the same id. `unpinned_vault_warning` now takes the run's
  `ledger_source` and stays quiet for a run whose identity a caller forced
  onto another ledger (uploads, Drive). A markdown `creek ingest` of an
  un-pinned vault still warns, whatever another ledger holds.
- **`creek.upload`'s #970 overwrite gate no longer walks the vault on every
  update (#2327).** `POST /v1/uploads` and `creek.upload` used to call
  `source_tiers` directly, which stats and parses every fragment file on
  each update and each idempotent re-send. The gate now looks the ledgered
  ids up through the fragment index without a refresh, as the journal gate
  has since #1081, and keeps the same strictness:
  - rows are re-stat'd and re-read when their file changed;
  - ids with no fresh row rank `intimate`;
  - an unusable index falls back to the walk, never to "allow".

  It never builds an index (`create=False`), so a refused upload still
  writes nothing to the vault; a vault with no index yet is walked as
  before. Measured per update:
  - 35,000 fragments: 13.7 s, 35,011 stats and 35,000 file opens before;
    0.4 ms, 3 stats and 0 opens after.
  - 2,000 fragments: 682 ms before; 0.3 ms after.

- **A mission starts from the notes that say what you value (#2605, epic #2155).**
  `creek mission` chose its notes by counting 18 phrases such as "values" and
  "principle", so a note on a settings table beat one that said "telling the truth
  when it costs me is who I am". It compares meaning now, by the embeddings
  `creek link --method embeddings` saved, and the phrase list and its bonus points
  are deleted. With no embeddings or no model it refuses and saves nothing, on the
  command line and over MCP. Notes changed since the last link pass are left out,
  and the command says how many.

- **The Writing Desk follows links from the note that fits the question (#2609, epic
  #2155).** `creek author` started its link walk at the note whose title shared the most
  words with the question, so a question put in other words got no walk, or the wrong
  one. It starts at the note whose saved embedding is closest now. With no embeddings,
  or no model, it adds no linked notes and the draft carries a warning that says why.

- **On a hosted vault the Writing Desk finds your notes (#2626, epic #2155).**
  `creek.author` compared the question with your notes on a local model only,
  which a hosted vault does not have, so its drafts cited nothing. It now uses the
  route the vault's link pass uses: the shared pool, or the writer's own key. An
  intimate note is never sent to either, and neither is a question asked at the
  `intimate` or `all` ceiling. With no route at all the draft still carries the
  warning.

- **On a hosted vault the reports that compare notes can compare them (#2633).**
  `creek.report`'s `unnamed` embedded titles on a local model only, so it refused
  there. `paradox`, `synchronicity` and the Writing Desk's paradox check read only the
  vectors a local model had saved, so they missed every one the vault had. All four now
  use the route the vault's link pass uses, and an intimate title is never sent to it;
  the Unnamed digest says how many notes it left out. `creek.report` is not handed a
  writer's own key, so with no shared pool its three still refuse, and say so.
  `synchronicity` now refuses when no note has a saved vector, on the command line too,
  where it used to say it had found nothing. The grounding check in `creek.draft` is
  unchanged: it would send whole notes, which a hosted route may not see yet (#2314).

- **The unused thread-merge suggestion is gone (#2610, epic #2155).**
  `ThreadDetector.suggest_merges` paired threads that shared title words. Nothing
  called it, so no output changes.

- **Mining compares by embeddings, the jargon check asks the model, and the
  quality scorer is gone (#2162, epic #2155).** `IdeaMiner` scores the
  thread-terminus essay echo and the liminal cross-eddy match by cosine
  similarity in the vault's embedding space (`creek.generate.mining_similarity`)
  and refuses, with no Jaccard fallback, when there is no embedder: `creek
  mine` and `creek draft` exit 1, `creek.mine` and `creek.draft` refuse with
  `embedding model unavailable`, and `creek state` says its suggested
  questions are unavailable. `mining.similarity_liminal` is retired with the
  scorer. The author review's jargon check asks the model whether each
  ontology term is glossed for a newcomer, and with no model reports the check
  as not run rather than passing. `creek/clean/quality.py`, its `cleaning.quality`
  config block and the hygiene report's Quality Distribution table are
  deleted; an old config carrying them still loads.

- **The `/v1` voice-profiles job runs under the managed-vault CPU pacer
  (#2226).** `run_voice_pass` takes the same `CpuPacer` the classification
  and link jobs run under and consults it before every fragment it reads, on
  both corpus walks, and after every sample it writes, so one voice job on a
  large corpus can no longer hold the shared core for its whole run. The
  `/v1` job passes `_job_pacer()` (a pacer on a managed vault, none on a
  self-hosted one); `creek report --type voice` stays unpaced. Pacing only
  sleeps: the pass writes exactly what it wrote before, which
  `tests/test_voice_pass_pacing.py` pins alongside the exact call count.
- **`creek.journal`'s #970 overwrite gate no longer walks the vault on every
  update (#1081).** The gate read the sidecar index only after a
  whole-corpus refresh, a `stat` of every fragment file on each update and
  idempotent re-send: about 70,000 stats and 1.9 s at 35,000 fragments.
  It now looks the id up without that refresh: 3 stats and under a
  millisecond at any size. It is as fresh as before: each row carrying the
  id is re-checked against its file, so an edit made outside Creek is seen
  at once, and an id with no fresh row still ranks `intimate`.
  `tests/test_index_backed_routes.py` pins the cost as a stat count,
  identical at 20 and 2,000 fragments.

- **`/v1/export` no longer lists and hashes the whole vault on every page
  (#2038).** Each directory's exportable names are listed once, ordered by
  order key, and kept with the directory's stamp (device, inode, mtime,
  ctime). A page re-stats every directory, lists again only a directory whose
  stamp moved, and bisects to the cursor. So a page into an unchanged vault
  lists nothing and hashes nothing, and its cost no longer grows with the
  vault. A directory modified within the last two seconds is never cached, so
  a change inside one filesystem clock tick cannot hide behind an unchanged
  stamp. Pages, ordering, cursors and the 0.27 contract are unchanged. A
  vault edited between pages pages exactly as before: a changed directory has
  a new stamp. Measured over a full export at `limit=200`:
  - 2,000 fragments: 20,000 order-key hashes and 70 listings before; 2,000
    and 7 after.
  - 35,000 fragments: 6,125,000 hashes and 1,225 listings before (N per
    page); 35,000 and 7 after.
  - Per-page time at 35k: 84 ms before, growing with the vault; 61 ms after,
    flat across 2k-35k.

  The cached names (8.6 MB at 35k) are dropped on the last page.

- **The local route embeds each fragment's title and the start of its body
  (#2313, 4 of 4 under epic #2188).** `recipe_for_route("local")` is now
  `TITLE_AND_BODY`: the title, a blank line, and the first 1,000 characters of
  the body, whitespace collapsed and cut back to a word boundary. Same-titled
  fragments (a chat export's many `messages`) get vectors of their own on a
  self-hosted vault. Nothing leaves the vault on that route (ADR-0004). The
  hosted routes, `pool` and every `request_key:*`, keep embedding titles
  until the owner decides #2314, and a test pins the whole table. The first
  `creek link` after the upgrade refills lazily: cached title vectors stay in
  use, by the link pass and by the Writing Desk and reflection grounding,
  until replaced, and the run summary counts them; `--rebuild` re-embeds
  everything as before. `similarity_threshold` is unchanged.
  `EmbeddingLinker.build_cache_entries` takes the caller's row hashes. The
  pipeline bench runs its link stages under the local recipe, so its
  `embeddings` numbers include the body reads; `docs/bench.md` has the new
  rows. ADR-0004 and ADR-0008 carry dated notes, and ADR-0019 names what
  shipped and what still waits on the owner.

- **`inference_source: local` is a claim about where the prompt went, not
  about the provider's name (#1934).** An Ollama stage used to be labelled
  `local` whatever `ollama_url` said, so a self-hosted vault pointed at a LAN
  host told its writer the work had stayed on their machine. The label now
  needs a literal loopback URL (`localhost`, `127.0.0.0/8` or `::1`); any
  other or malformed one publishes no `inference_source`. A managed vault is
  unaffected: `CREEK_OLLAMA_LOOPBACK_ONLY` already refuses every other
  endpoint. No wire value or schema moves, and the address that decided it is
  never logged. The structural check that keeps pool and Ollama dials inside
  their boundary modules now also catches a module that reaches the
  destination through an exported helper such as `POOL_URL_ENV` (#1907).

- **Readers of the embeddings cache follow the route's text recipe (#2312, 3
  of 4 under epic #2188).** The Writing Desk's retrieval, and reflection
  grounding and letters through it, judge a cached row and embed a miss
  through `creek.link.recipe_rows.ReaderRecipe`, by the link pass's own rules:
  a row is served when it holds the hash of the text the pass embeds for the
  fragment, or, under title plus body, its title hash (a due row), so a recipe
  change alone spends no live embed. A true miss is embedded from exactly the
  pass's text, with the body the retrieval record carries; on a non-local
  route a body goes only with a declared tier the route accepts
  (`declared_tier`, pinned equal to the index's), and the session-only map
  keys on the same hash. `creek.embedding_text.fragment_text` is now the one
  place a title becomes embedding text, guarded by a test over `creek/` and
  `creek_mcp/`. The synchronicity and paradox readers, which check no hash,
  and the unnamed-cluster digest, which embeds titles with no cache, are
  unchanged and say so. Every route still embeds titles, so nothing changes
  in production.

- **The link pass can embed title plus body, and keeps title vectors in use
  until it replaces them (#2311, 2 of 4 under epic #2188).**
  `creek.link.embeddings.recipe_for_route` names each route's text recipe
  (every route is still `TITLE`; an unknown route raises). The embeddings
  pass takes the recipe as a value (`creek.link.recipe_rows.EmbeddingInputs`)
  and judges each cached row from the index's two hashes without opening a
  file: **fresh** (its hash is the target), **due** (a title vector while the
  recipe is title plus body: served, and kept by every fold, until a new
  vector replaces it in place) or **stale** (dropped). Fragments with no row
  are embedded before due ones; a fresh row wins over a due one in any file.
  Bodies are read under the content lock for the batch about to be embedded
  only, through the index's parser (`creek.vault.index.read_fragment_text`);
  a fragment whose declared tier its non-local route refuses is never read.
  Each row records the hash of the text actually embedded, the edge memo
  fingerprints those row hashes (unchanged under `TITLE`), and the pass and
  `creek link` report how many served vectors are due. Nothing is embedded
  differently in production.

- **Vault volumes keep a 1-day snapshot retention, and the docs say what
  outlives a deleted vault (#2215).** `FlyProviderPolicy` gains
  `volume_snapshot_retention_days` (1 to 60, default 1; flag
  `--fly-volume-snapshot-retention-days`), and `_ensure_volume` creates each
  vault volume with `snapshot_retention` and `auto_backup_enabled: true`
  instead of Fly's 5-day default. The Fly allowlist gains exactly one
  endpoint, `PUT /v1/apps/{app}/volumes/{volume}`; `snapshots` stays reserved.
  The operator converge batch (`--converge-vault-machines`) reports a drifted
  volume as `volume.snapshot_retention` / `volume.auto_backup_enabled`,
  updates it on `--converge-apply`, verifies Fly's answer, and records it in
  the journal's new `volumes` section (journals without one still load).
  Routing still checks only region, size, encryption and state, and deletion
  calls nothing to do with snapshots. `provisioning-control-plane.md` and the
  pilot runbook state the residual: a destroyed volume restorable for 24
  hours, and its snapshots until they age out.
- **An upload that meets a busy vault is staged, not refused (contract 0.59,
  #2129).** `POST /v1/uploads` tries the content-mutation lock without
  waiting; when a classify or link pass (or any writer) holds it, the upload
  is answered `202 {status: "staged", tier_ceiling, external_id, job_id}`
  (`UploadStagedResponse`; the `202` body is published as
  `UploadAcceptedResponse`) and kept in the new store
  `creek.ingest.staged_uploads` under `00-Creek-Meta/State/staged-uploads/`.
  One drain per process (`creek_mcp.httpapi.upload_staging`) runs staged
  uploads oldest first through `upload_tool` on the default executor, one
  thread in all. `GET /v1/jobs/{job_id}` reports an `upload` job's outcome:
  the `UploadResponse` or `UploadManifestResponse` as `result`, or one of
  five new `JobFailureCode` members for a refusal decided under the lock.
  `upload_tool` takes `wait_for_lock` and `staged_seq`, and refuses busy a
  write of an id whose earlier upload is still staged; a bundle member with
  such an id is `deferred`. Capped at 100 uploads and 100 MiB
  (`MAX_STAGED_UPLOADS`, `MAX_STAGED_UPLOAD_BYTES`). Staged jobs resume after
  a restart, and bytes no job owns are swept. Callers below 0.59 are
  answered as before. A purge reaches the queue: erasing a document (any
  `creek purge` operation that deletes it, the `creek.purge` tools, a
  journal withdrawal) erases its queued copies under the staging lock, and
  their jobs end `failed` with the new `purged` code; a queued copy erased
  after the drain read it is refused under the content lock, never written.
  The staging lock moved to `00-Creek-Meta/locks/staged-uploads.lock` and
  survives `creek purge vault`.

- **`--check pool` says when the pool answered and the vault threw the answer
  away (#1906).** `python -m creek_mcp.container_health --check pool` used to
  report `pool-unreachable` (exit 31) for three different failures. A listing
  over the 1 MiB cap is now `pool-answer-too-large` (35), and one that is not
  JSON, such as a proxy's error page, is `pool-answer-undecodable` (36). Exit
  31 keeps its meaning for a pool that did not answer in time or answered an
  error status. No `/v1` route, field or error code moves.

- **One definition of a fragment's embedding text, and a body-aware hash in
  the index (#2206, 1 of 4 under epic #2188).** New `creek/embedding_text.py`
  holds `EmbeddingRecipe` (`TITLE`, `TITLE_AND_BODY`), `embedding_text`,
  `embedding_hash` and `EMBEDDING_BODY_MAX_CHARS = 1000`; it imports no stage
  and no optional dependency. `TITLE_AND_BODY` is the title, a blank line and
  the body with whitespace collapsed, cut at 1,000 characters on a word
  boundary. `creek.link.embeddings` and the vault index both call it, so the
  index's hand-kept mirror of the hash is gone. The index (schema version 4,
  rebuilt once on first open) stores a second hash per row,
  `body_text_hash`, from the body it already reads when it parses a file;
  the body itself is never stored. Nothing is embedded differently yet:
  every route still embeds the title.

- **A folder of loose documents goes up as one request (contract 0.58,
  #2309).** New capability `upload-bundle` and `POST /v1/upload-bundles`
  (`creek_mcp.tools.upload_bundle.upload_bundle_tool`): one base64 ZIP with
  1 to 500 declared `{path, external_id}` members. The ZIP's entries must be
  exactly the declared paths, else `invalid_request` with nothing written.
  Each member runs the lone-upload code path
  (`creek_mcp.tools.upload.bundle_member_outcome`) with the same gates,
  staged path, ledger, receipt and audit entry, and is answered with its own
  row (`created`, `updated`, `unchanged`, `refused` with the lone upload's
  code, or `deferred` once a 45-second soft budget between members is spent).
  Export archives, loose export `.json`, Substack manifests and subscriber
  lists are refused per member with `unsupported_source`. The ZIP is unpacked
  into a per-request scratch directory under
  `00-Creek-Meta/adepthood/bundle-unpack/`, always removed, and never
  ingested as a directory, so nothing outside the members is tombed.
- **An upload can refuse to replace a different document under its id
  (contract 0.57, #2308).** `POST /v1/uploads` (and `creek.upload`'s
  `upload_tool`) takes an optional `if_exists`: `replace`, the default and
  today's behaviour, or `refuse`. With `refuse`, a single document whose
  `external_id` already holds different bytes is refused with the new
  `409 document_exists` (terminal, content-free; the tool's reason is
  `creek_mcp.tools.upload.DOCUMENT_EXISTS_REASON`), audited, and nothing is
  staged, ledgered or rewritten. The decision compares the decoded bytes with
  those already staged for the id, inside the content-mutation lock, below the
  tier, #970 and one-id-one-extension gates; a ledgered id whose staged bytes
  are gone counts as different. `created` and `unchanged` answer as before. The
  archive, loose-export and Substack-manifest paths accept it and change
  nothing. A caller below `0.57` that sends `if_exists` is refused
  `invalid_request`.
- **A managed vault exits by itself when it is idle (#2204, epic #2188).** The
  Fly runtime now builds its own `uvicorn.Server` and runs a watchdog beside
  it (`creek_mcp/httpapi/idle_exit.py`). Every 15 s it checks that no request
  is in flight on the public app (an open `/mcp` stream counts), that the app's
  `JobRuntime` holds no task, no active job id and no pending start-up resume,
  and that `IDLE_EXIT_SECONDS` (300) have passed since the latest of process
  start, the last request and the last job ending. Then it logs
  `idle exit after <n>s`, sets `should_exit` for uvicorn's graceful shutdown,
  stops the private alerts listener and exits 0. A running or resumable job
  keeps the vault up with no traffic; alert pulls are not activity. `creek
  serve` and the self-hosted container are unchanged, and so is the Machine
  config: the proxy autostop flip is #2310.

- **The threads stage compares a tile at a time and reuses unchanged windows
  (#2299, epic #2188).** `ThreadDetector` no longer measures each in-window
  pair in Python (a row listed by `EmbeddingMatrix.__getitem__`, then
  `naming.cosine`: about 76 µs a pair). Anchors are compared with their window
  candidates as float32 matrix products in tiles of at most 512 × 2,048, on the
  same `t_b - t_a > window` test evaluated in integer microseconds. A pair whose
  tile cosine is within `(8d + 24) × 2⁻²⁴` of the threshold, or that involves a
  zero, non-finite or extreme-norm vector, is measured exactly as before, so
  no borderline pair changes side and thread output is unchanged. Each time
  bucket's joins are remembered in `00-Creek-Meta/embeddings.parquet.threads.json`
  under a digest of its members' ids, instants and vectors, so a
  nothing-changed pass computes no similarity and a changed fragment reruns at
  most two buckets; the memo holds digests and offsets, never an id. The pacer
  is consulted per tile rather than per anchor row. Measured by the #2205
  harness: 50,000 bunched `threads` 198 CPU-seconds first pass (was stopped at
  1,800) and 14 nothing-changed (was ≥ 1,753); `docs/bench.md`.

- **The `eddies` and `embeddings` link stages fit envelope v1's 800 MB at
  50,000 fragments (#2300, epic #2188).** The capacity harness measured
  `eddies` at 1,106 to 1,133 MB and the first-pass `embeddings` at 941 to
  949 MB, above the managed vault Machine's 1,024 MB in the first case.
  Profiling the 50,000-fragment stage showed what it held at its peak: the
  vectors (205 MB), plus a second full float32 copy that DBSCAN gathered and
  normalised in place (205 MB), plus a `512 x n` similarity block (100 MB of
  float32 and its mask). The neighbour graph now reads the pass's matrix
  without copying or modifying it, normalising one `1,024 x 4,096` tile at a
  time (`cosine_neighbour_graph(..., rows=, block_columns=)`,
  `EmbeddingMatrix.positions`, `vector_matrix.row_source`). The resonance
  scan's row block shrinks with the corpus so it holds at most 32 MB of
  similarities, and its norms, like the graph's, are taken a block at a time
  (`clamped_row_norms`): a whole-matrix `np.linalg.norm` squared every vector
  into a temporary as large as the matrix. Smaller, shared costs went too:
  every skeleton fragment shares one frozen default `wavelength` and `voice`
  (about 1 KB per fragment), cache metadata is read a row group at a time into
  slotted records, and Arrow's pool hands its freed buffers back after each
  cache read and write. A float32 product's rounding depends on the BLAS
  kernel, which some CPUs choose by the block's shape, so every similarity
  that could reach the threshold (within `border_band` of it) is now settled
  canonically: the float64 sum of the unit vectors' elementwise products,
  rounded once to float32. A resonance's similarity, and whether it is one,
  no longer depends on the block height or the CPU's kernel choice
  (about 0.7 CPU-seconds more at 13,000 fragments). Clustering and resonance counts are unchanged:
  equivalence tests pin the tiled graph and scan to the old algorithms, and
  a 50,000-fragment harness vault produces byte-identical eddy pages and
  fragment files before and after, and both 13,000-fragment shapes detect the
  same eddies and count the same resonances. Measurements are in
  `docs/bench.md`.

- **The managed-vault pilot starts again (#2297).** `pilot_cli.compose`
  hands its arguments to `routing_cli.compose_replay`, which reads
  `--oauth-agent-token-status-url` and `--oauth-agent-token-status-bearer-file`
  (#2005), but only the standalone router's parser registered them, so the
  pilot raised `AttributeError` at startup. Both parsers now register the two
  flags through `routing_cli.add_agent_token_status_arguments`, defaulting to
  `None`, so the pilot also accepts them and can turn on the edge's per-call
  revocation check. A new test runs the real `pilot_cli.compose` over the
  unpatched replay router.

- **A resized vault fleet routes (#2196).** The router built its Fly policy
  with the default Machine size whatever `--fly-cpu-kind`, `--fly-cpus`,
  `--fly-memory-mb`, `--fly-rootfs-size-gb` or `--fly-volume-size-gb` said,
  so a vault the worker created at another size failed the router's exact
  guest and volume check and every request for it answered 503. The worker,
  the standalone router and the pilot now register those flags and read them
  back through one helper, `creek_mcp.provisioning.fly_machine_size`, whose
  defaults are `FlyProviderPolicy`'s own. Defaults are unchanged, so a fleet
  at `shared-cpu-1x` / 1 GB / 5 GB behaves as before.
- **Whole-corpus `classify` and `link` passes cost what changed, not what
  exists (#2201, #1790, epic #2188).** A whole-corpus classify pass asks the
  sidecar index (refreshed by a `stat`-only walk) which files to open: every
  fragment without an `llm` or `manual` stamp, every fragment whose file
  changed since the last completed whole-corpus pass (watermark in
  `00-Creek-Meta/Processing-Log/classify-watermark.json`, read off the
  filesystem's own clock), and the few indexed files that hold no fragment, so
  an unreadable one is still reported. A second pass over an unchanged vault
  opens no fragment file and reports the same counts; `--force` and `--retier`
  widen the query to every fragment without a parse walk. The watermark is
  recorded only after a pass with no failed write, and deleting it costs one
  full pass. The `embeddings`, `eddies` and `threads` stages build their
  working set from index rows: each row now carries a bodiless skeleton of the
  fields the stages read (dates, primary frequency, source series, hierarchy,
  link lists), so the index schema is version 3 and rebuilds itself once. No
  stage holds every body: a naming prompt reads the few members it shows, one
  file at a time, and a member rewrite re-reads only that member, through the
  path resolved under the content lock — the second corpus walk (#1790) is
  gone. Output is unchanged: a member is stamped on the fragment re-read from
  its file. Known gaps, deliberate: a settled fragment restored with an *old*
  modification time is not revisited, and a praxis page deleted by hand is
  re-created when its fragment next changes or on a `--force` pass.

- **A damaged routing bundle warns once, not on every request (#2283).** The
  routing scan logs each skipped bundle's `(digest, reason)` at WARNING the
  first time the process meets it and at DEBUG after, so one corrupt or
  tombstoned bundle no longer repeats its line on every routed request. A new
  digest, or a new reason for the same digest, warns again; each stray file
  name warns once, still without its name in the log. Since #2207 an
  unreadable bundle is decrypted only when its file changes, but the skip is
  still met on each request's index refresh, so the dedupe is what keeps it
  to one warning.

- **The pilot carries about 100 vaults: routing authentication decrypts one
  bundle, and a slow fleet pass is no longer fatal (#2207, epic #2188).**
  `EncryptedFileRoutingCredentialVerifier` now keeps an in-memory index of
  each bundle's keyed lookup digests (`HMAC-SHA256` under a key derived from
  the master key) for its credential, consumer and per-allocation resource.
  A lookup compares the presented input's digest with every entry in
  constant time and decrypts and verifies in full only the bundles it
  selects, normally one; a random token decrypts nothing. The index is built
  at start, re-reads only a bundle whose file changed, and drops a tombstoned
  one before any comparison, so issue, roll and revoke by another process are
  seen on the next request. No-match, revoked and conflicting bundles are
  refused exactly as before, damaged and stray bundles are skipped as #2198
  made them, and the map is never written to disk. The scheduler times both
  fleet passes against `FLEET_PASS_BASE_SECONDS` plus
  `FLEET_PASS_SECONDS_PER_ALLOCATION` per active allocation
  (`creek_mcp/provisioning/fleet_pass_timing.py`), with the reconcile's
  configured window as a floor. An overrun is logged, counted, alerted once
  per run as the new `fleet_pass_overran` kind and, after
  `MAX_CONSECUTIVE_OVERRUN_PASSES` (2) in a row, fails health; the scheduler
  carries on instead of raising. Deploy only after Adepthood's alert receiver
  admits `fleet_pass_overran`. The fleet cap of 15 is unchanged.
- **The foreground routes read fragment metadata from the index (#2200, epic
  #2188).** `GET /v1/wheel`, the reflection `entry_ref` resolution, the
  compiled-page provenance behind reflection and letter `related` and the praxis routes,
  `creek.classify.entry`, the journal `PUT` overwrite gate and the journal
  `DELETE` source lookup now ask `00-Creek-Meta/index.sqlite3` after a
  `stat`-only refresh, and open only the files they return: on a seeded
  2,000-fragment vault the wheel, the gates and the provenance open none, and
  entry resolution opens the entry. `GET /v1/pipeline/status` takes each
  resolved fragment's tier from its row instead of reading its header, and
  never builds an index it does not find, so it still writes nothing into the
  vault. Answers are unchanged, withheld counts and tier ceilings included: the
  index gains `primary_frequency` and `declared_tier` (the fail-closed tier a
  gate reads, `intimate` for a file with no tier), schema version 2, rebuilt
  automatically from the markdown. When the index cannot be opened, each route
  walks the vault as before, never allowing in its place. The production
  reflection grounder still parses every corpus body for its lexical ranking.

- **A `/v1` job cut off by a restart resumes when the vault next starts
  (contract 0.56, #2203, epic #2188).** A classification, link or voice job
  whose process stopped mid-pass stayed `running` on disk, and the first poll
  after the restart rewrote it `failed` with `worker_lost` and no code, so the
  caller resubmitted a whole-corpus pass from zero. The app's lifespan now
  re-queues every such record under the new worker
  (`creek_mcp.httpapi.jobs.requeue_unfinished`), one task per consumer in
  admission order (`StoredJob.admitted_ns`), and runs it as an admitted job:
  classification skips fragments already stamped `llm`, the embeddings pass
  starts from its checkpoint. The scan runs in the background; until it has
  run, a poll reads such a job `queued` and writes nothing. A resumed job has
  no request key (ADR-0015) and runs keyless, so one that needed the writer's
  key fails `inference_unavailable`. After `MAX_JOB_RESUMES` (3) resumes a job
  cut off again ends `failed` with the new `failure_code: "interrupted"`
  (private reason `resume_limit_reached`), served from `0.56`. Composition
  (`draft`/`author`) jobs are not resumed and are still recovered
  `worker_lost`. The 2026-11-01 ADR-0015 amendment's note that a keyed job
  lost to a restart "lands `failed` with no `failure_code`" no longer holds:
  it is resumed keyless.
- **A vault keeps a rebuildable index of fragment metadata beside the markdown
  (#2199, epic #2188).** `creek.vault.index` keeps
  `00-Creek-Meta/index.sqlite3` (standard-library `sqlite3`, WAL): one row per
  fragment under `01-Fragments/`, `09-Reference/` and `11-Other-Authors/`
  with its id, path, `mtime_ns`, size, tier, platform, dates, title,
  `source.origin_key`, classification stamps, embedding freshness hash and
  frequency, eddy and thread lists. Bodies are not stored. `open_index` is
  open-or-rebuild: a missing, corrupt, other-version or half-built file is
  rebuilt from the markdown, never an error. Rows are checked against their
  file's `mtime_ns` and size on every read, so an edit made in Obsidian is
  picked up on next use, and `refresh()` finds files added or removed outside
  Creek. `VaultWriter` creates, rewrites, tombs and restores, and the classify,
  link, manual-review, stand-in-reset and purge writes keep the rows current in
  the same locked section as the file change; upkeep never creates an index and
  never raises. `creek purge vault` sweeps it (`locks/index.lock`, taken only to
  discard a corrupt file, is kept), `/v1/export` never carries it, and removed
  rows are securely deleted. `creek redact --apply`, the purge reference scrub
  and the `--pin-source-ids` and `--refresh-dates` migrations also checkpoint
  and truncate the WAL, so a redacted title survives in neither
  `index.sqlite3` nor its WAL; `--refresh-ai-chat` drops the merged row. Readers and passes move onto it in #2200 and #2201.

- **`POST /v1/links` runs `eddies` and `threads` as durable, paced jobs
  (contract 0.55, #2192).** Both stages ran on the request thread, unpaced:
  on a managed vault of about 13,000 fragments `threads` cost 150–170
  CPU-seconds, spending the shared core's burst balance (incident
  2026-11-29). A caller declaring `0.55` is answered `202` with a job handle
  and the stage runs under the managed-vault `CpuPacer`, now consulted inside
  the stage: per similarity block of the eddies DBSCAN
  (`cosine_neighbour_graph(pacer=...)`), per row of the threads pair scan
  (`ThreadDetector(pacer=...)`) and between member-rewrite batches, always
  with the content lock let go. `GET /v1/jobs/{job_id}` serves the unchanged
  `LinkResponse`. A caller declaring `0.54` or earlier is served
  synchronously as before.
- **A transient Fly failure in a scheduled fleet pass no longer stops the
  control plane (#2195, epic #2188).** A timeout, `429` or `5xx` made the
  fleet report exit `1`, the scheduler raise, and the supervisor stop the edge
  and the worker with it, so after Fly's three restarts no vault was reachable.
  The pilot now logs and counts such a pass, alerts once per episode with the
  new `provider_unavailable` kind through the R2-4 relay, skips repair, and
  retries at the next interval; a reconcile that met it stays due. After
  `MAX_CONSECUTIVE_UNAVAILABLE_PASSES` (two) in a row the fleet report counts
  as stale, so health fails while routing continues. The fleet pass's
  `httpx.Client` now has an explicit timeout from `--provider-timeout-seconds`,
  the router's flag. Misconfiguration still fails fast. Deploy only after
  Adepthood's alert receiver admits `provider_unavailable`.

- **The embeddings pass writes each vector a bounded number of times, and a
  pass with nothing new skips the pair scan (#2193, epic #2188).** Each
  checkpoint rewrote the whole cache, so a cold pass in batches of 256 wrote
  rows quadratic in the corpus (2,560 rows for 1,024 fragments; about 340,000
  for 13,000). A checkpoint now appends only its batch as a numbered parquet
  in `embeddings.parquet.checkpoints/`, and the pass folds them into the cache
  once at its end (or on the way out of an error it sees), so it writes 2N
  rows. A killed pass still resumes from its checkpoints, the newest row
  winning; erasure (`cache_contains_fragment_ids`, the scoped purge, the
  whole-cache delete) and `--rebuild` reach them too. The edge count is
  remembered in `embeddings.parquet.edges.json` with a SHA-256 of its inputs
  (vector ids, each fragment's text hash, parent, children and tier, the
  space and scan settings); a pass that embedded nothing and finds the same
  digest reports it without calling `count_resonances`. The cache schema is
  unchanged, so older readers and caches work as before.

- **The ontology agent reads the embeddings cache once and shares it as a
  float32 matrix (#2251).** `OntologySpecialist` re-read `embeddings.parquet`
  on every `gather()`. It now keeps a lock-guarded memo, keyed on the vault,
  the embeddings config and the cache file's `(mtime_ns, size)`, so
  concurrent gathers share one read and a cache rewritten by `creek link` is
  read again on the next call; a failed read is not remembered, and a corpus
  with fewer than two passages does not read the cache. The memo holds the
  `EmbeddingMatrix` from `load_cache_vectors` (#2190), not a
  `dict[str, list[float]]`: traced heap kept per fragment at 1,024 dimensions
  fell from ~31 KB to ~2.3 KB. Paradox candidates and scores are unchanged.

- **Reflection grounding keeps the embeddings cache as one float32 matrix
  (#2190, epic #2188).** `RetrievalSpecialist`, behind `POST /v1/reflections`
  and letters, read `embeddings.parquet` into a dict of `CachedEmbedding`
  holding a Python `list[float]` per row and kept it for the life of the
  process. It now loads `EmbeddingLinker.load_cache_vectors`: the same rows
  (this linker's space, the later row winning) streamed into an
  `EmbeddingMatrix` beside an id to `content_hash` table (`CachedVectors`), so
  lookups, freshness and ranking are unchanged. Warming at 1,024 dimensions,
  fresh process: +534 MB to +102 MB at 8,000 rows, +827 MB to +110 MB at
  13,000. `load_cache` keeps its dict for its other callers.

- **The `eddies` stage clusters straight from the float32 matrix (#2189, epic
  #2188).** DBSCAN gathers the rows it clusters into one float32 block
  (`stack_rows`), normalises it in place and packs neighbours as one `int32`
  sparse graph (`cosine_neighbour_graph`), instead of boxing every row into a
  Python `list[float]` and keeping a `list[int]` per fragment. Clusters, ids
  and order are unchanged. In a 1,024-dimension harness the stage's peak RSS
  at 13,000 fragments fell from 822 MB to 301 MB, and at 50,000 from 2,926 MB
  to 884 MB (both including about 200 MB and 490 MB of setup).
  `tests/test_eddies_matrix_memory.py` holds the per-fragment slope.

- **A managed vault fills Paradoxes, Synchronicities and the Unnamed digests
  (#2241).** `generate_paradoxes`, `generate_synchronicities`,
  `UnnamedDigestGenerator` and `build_fingerprint` take a
  `PrivacyTierOverride` and admit a note only when `within_ceiling` clears its
  raw front matter (a missing tier fails closed to `intimate`), so an
  above-ceiling fragment is never shown to the judging model nor written into
  a note, digest or fingerprint. MCP `creek.report` drops its tier-blind
  refusal and serves all four at the caller's ceiling; `creek report
  --include-tier` threads its ceiling into them too. Paradox and synchronicity
  stay model-judged: with no admitting model they refuse, as before. The
  every-folder lane credits the three folders to `/mcp`. Orphan tombing stays
  off the managed surface (ADR-0020, proposed); the compost scan remains
  CLI-only, its `_CLI_ONLY` reason updated.

- **An MCP tool's unexpected exception reaches the client content-free
  (#2255).** The pinned SDK served any exception a tool raised as
  `Error executing tool <name>: <message>`, so a message quoting a
  fragment's title or body, a journal entry or an upload reached the MCP
  client verbatim, past the tier gating. Every dispatch through
  `_BoundedFastMCP` now runs under `creek_mcp.tool_errors.call_content_free`,
  which answers `<tool> failed (<TypeName>)` instead, on every transport and
  vault with no opt-out. Deliberate refusals (#2091) are returned, not
  raised, and keep their fixed text; `Unknown tool: <name>` is unchanged.

- **Operator grants: the one sanctioned way an operator reads a vault
  (contract 0.54, #2213, epic adepthood#3885).** An agent token whose
  `client_id` is `operator-grant:<id>` is accepted only with a closed
  `reason` claim (`owner_requested_support`, `security_incident`,
  `owner_data_recovery`), a lifetime of at most 24 hours, a `scope` of exactly
  `vault:read`, and a revocation check configured on the vault
  (`creek_mcp/operator_grants.py`, checked in `JwtAgentTokenVerifier`). No
  static consumer may be configured under the prefix. Every call under a grant
  is audited under its `client_id`, and its access-log rows carry
  `operator_reason`, present only on such rows. Contract 0.54.0, additive.

- **A content-free, separately chained access log the owner can copy off the
  vault (contract 0.53, #2210, epic adepthood#3885).** Every `mcp.jsonl` entry
  is mirrored, in the same locked section, by one row of
  `00-Creek-Meta/audit/access.jsonl` holding only `seq`, `at`, `consumer`,
  `tool`, `outcome`, `returns_content`, `on_behalf_of` and `prev` (SHA-256 of
  the previous row's canonical JSON). `GET /v1/access-log?after=&limit=`
  serves the rows by `seq` with the chain head, to the sole configured
  consumer only. Every route that requires a minor reads an optional
  `X-Creek-On-Behalf-Of` header and records it, never interpreting it.
  - `returns_content` comes from two closed tables: a required
    `RouteSpec.returns_content` on every `/v1` route and a per-tool table over
    every registered MCP tool, each pinned by a test that walks the routes
    and `list_tools()`.
  - An anchor (`access.head.json`) holds the last head; the next row chains
    from it, so a truncated file keeps its gap. A verifier at start logs
    `access log integrity alert type=<type> count=<n>` and nothing else.
  - Contract 0.53.0, additive; `0.52` stays served. New wire models
    `AccessLogQuery`, `AccessLogRow`, `AccessLogHead`, `AccessLogResponse`;
    OpenAPI golden `openapi-0.53.0.json`, adepthood-v1 bundle, both contract
    ADRs, api.md, seeding.md and the bundle README updated.

- **The synchronicity report writes only what a model calls a coincidence
  (#2238, epic #2155).** Since #2160 deleted its regex filter a pair
  qualified on cosine > 0.9, different platforms and a 30-day gap alone,
  with no way to stop the report filling `10-Liminal/Synchronicities/`.
  Those criteria now select candidates and `LiminalJudge.coincidences` (the
  paradox report's routes, raw-tier admission and strict-JSON verdicts)
  decides; notes carry the model's `meaning` and `judged_by`. With no model,
  no admitting route or an unusable answer `generate_synchronicities`
  raises `LiminalJudgmentRefusedError`: `creek report --type synchronicity`
  exits 1, `creek fill` reports the step failed, and MCP `creek.report`
  answers the fixed refusal (judging under the model pin). The regex filter
  is not restored.

- **The writing desk's `paradox_preservation` check is judged by the model
  (#2250, epic #2155).** `creek/author/checks.py` no longer calls a paradox
  preserved on a contrast word (`but`, `yet`, `however` ...) plus a shared
  word, or on every word of its description; the cue list, the overlap test
  and the three `tests/test_reflection.py` tests that pinned only them are
  deleted. The check asks `LiminalJudge.flattened` on the paradox report's
  routes, per-tier admission (every tier the draft's cited fragments and the
  paradox's stand on, failing closed) and strict-JSON verdicts; a malformed
  answer refuses. The admission test is the ontology agent's
  (`paradox_admit`, the MCP model pin). With no model the check is recorded
  in the new `ReflectionResult.unjudged` / `AuthoredDraft.unjudged`, never
  as a finding, so it neither revises nor passes the draft; `creek author`
  prints a warning and the MCP envelope lists it under `warnings`. A draft
  that does not take a paradox up is no longer flagged for it.

- **The stand-in reset counts an unreadable note as `unverified` in every
  scoped category (#2243).** `decisions`, `paradoxes`, `voice-lexicon` and
  `rhetorical-patterns` now list a note they cannot read or parse, as
  `praxis-pages` and the register summary already did, and leave it byte for
  byte. `classifications` still skips an unparseable fragment uncounted; the
  module docstring says which categories count and why.

- **The writing desk's ontology agent finds paradoxes by the model (#2235,
  epic #2155).** `creek/author/agents.py` no longer flags a paradox from
  opposite phases, opposite confidence labels or one frequency held as
  medicine and toxic; `OPPOSITE_PHASE_PAIRS`, `OPPOSITE_CONFIDENCE_PAIRS` and
  the three detectors are deleted. The agent asks
  `creek.generate.liminal_judge` which of the `DESK_PARADOX_PAIRS` (12)
  closest cached-vector pairs contradict, on the paradox report's routes,
  raw-tier admission and strict-JSON verdicts. With no vectors, no model or an
  unusable answer it finds nothing and says why in the new
  `OntologyAnalysis.paradox_refusal`. `OntologyParadox.kind` is now always
  `contradiction`. The MCP `creek.author` verb passes the model pin as the
  judgment's admission test (`paradox_admit`, threaded through `run_author`,
  `plan_author`, `build_default_conductor` and `default_specialists`).

- **A late journal write cannot outrun a later withdrawal (contract 0.52,
  #2233).** `PUT /v1/journal-entries/{external_id}` takes an optional body
  `revision` and `DELETE` an optional `?revision=N`. A revisioned withdrawal
  records a durable, content-free tombstone per consumer and entry
  (`00-Creek-Meta/adepthood/journal-revisions/<digest>.json`, new
  `creek_mcp/journal_revisions.py`) under the journal mutation lock before it
  purges; a revisioned write at or below the tombstone or the last applied
  revision is refused under the same lock with the new `409 stale_revision`
  (terminal), nothing staged or written, audited without text or id. An
  untrustworthy record refuses a revisioned write (`internal_error`) and is
  replaced by a withdrawal. No revision: served exactly as before.
  - Contract 0.52.0, additive: `JournalUpsertRequest.revision`,
    `JournalWithdrawQuery`, `ErrorCode.STALE_REVISION`, handshake
    `journal_revisions`; `0.51` stays served. Version constant, supported
    minors, `JOURNAL_REVISION_SINCE_MINOR`, OpenAPI golden
    (`openapi-0.52.0.json`), adepthood-v1 bundle, both contract ADR change
    logs, api.md, the bundle README.

- **An owner-triggered reset clears what the removed stand-ins wrote
  (contract 0.51, #2163, epic #2155).** `creek reset-stand-ins` (previews,
  then asks; `--dry-run` previews only, `--yes` skips the question) and `POST
  /v1/stand-ins/reset` (`{dry_run}` required; sole consumer only) run one body,
  `creek/vault/stand_in_reset.py`, under the content-mutation lock. Counts per
  category, never a path or title.
  - Cleared, each by provenance on disk: `classification_method: rules`
    fragments (reset to `none`; frequency, wavelength and voice unclassified,
    `praxis_potential: none`, `praxis_type`, `audience` and `classified_at`
    removed; body, `privacy_tier`, tags and every other key kept); unstamped
    `04-Praxis` pages still in the old writer's shape and `proposed`;
    `08-Decisions/Active` notes with a keyword `detection_method` still
    `sensing`; rule `10-Liminal/Paradoxes` notes (no `detection_method`);
    unstamped `07-Voice/Lexicon`, `07-Voice/Rhetorical-Patterns` notes and
    register-sample summaries with the copies their manifest records.
  - Listed as `unverified`, never touched: an owner-edited praxis page or
    decision, an unreadable note, and every named thread or eddy page (the
    TF-IDF namer left no stamp). `llm` and `manual` fragments, the owner's own
    notes, model output and `10-Liminal/Synchronicities` are not touched.
  - The voice writers now stamp `derived_by: model` (new `creek/derivation.py`)
    on the lexicon glossary, metaphor notes, rhetorical-pattern notes and a
    register summary whose samples a model chose (kept across a refused pass
    only when the earlier summary had it), so the reset can tell them apart.
  - Nothing calls it automatically: no migration, converge, sync or startup.
  - Contract 0.51.0, additive: capability `stand-in-reset`, three `StandIn*`
    wire models; `0.50` stays served. Version constant, supported minors,
    `CAPABILITY_SINCE_MINOR`, OpenAPI golden (`openapi-0.51.0.json`),
    adepthood-v1 bundle, both contract ADR change logs and the HTTP ADR
    capability table, api.md, seeding.md, the bundle README.

- **Decisions and paradoxes are found by a model; synchronicities lose the
  regex filter (#2160, epic #2155).** New `creek/generate/liminal_judge.py`
  asks the vault's `classification` model route, each passage's own tier
  asked of the router before a prompt is built.
  - Decisions: every admitted, uncaptured fragment is judged (ten to a
    prompt, title and excerpt); a note is written only for the model's yes,
    with its reason (softened by the §12.4 guard, now `soften_directives`),
    `judged_by` and `detection_method: model`. `DECISION_KEYWORDS`, the
    frequency/confidence pattern, the fixed 0.6/0.7/0.9 confidences,
    `matched_keywords`/`confidence_score` and the unused Jaccard
    `DecisionContextGatherer` (with `PRACTICE_MAP`) are deleted. Noes are
    remembered by body digest in `00-Creek-Meta/State/decision-judgments.json`.
  - Paradox: candidates are cached-embedding pairs at cosine 0.7 or more; the
    model judges contradiction and names the tension. The four label rules and
    `CONTRADICTION_KEYWORDS` are deleted. Notes carry the pair's more
    sensitive `privacy_tier` (#1506) and `judged_by`. `creek lint`'s paradox
    check lists recorded pairs instead of detecting; `lint.paradox_cross_level`
    now steers the report's candidates.
  - Synchronicity: the status-phrase and proper-noun filter is deleted; the
    cosine > 0.9, different-platform and > 30-day criteria stand.
  - No model (or a failed call) refuses with nothing written: `creek report`
    exits 1, MCP `creek.report` answers `no model available to judge the
    report` / `the report's judgment failed`; paradox with no cached vectors
    answers `no embeddings cached`. MCP `decisions` now reads the vault config.
    No `/v1` change.

- **The voice is judged by a model (contract 0.50, #2161, epic #2155).**
  Which passages a register keeps as samples, and the metaphor families,
  rhetorical moves, coinages and borrowed terms of the voice reports, are now
  a model's judgment (`creek/generate/voice_judge.py`). The hand-weighted
  exemplar score, the keyword `METAPHOR_DOMAINS`, the regex rhetorical-move
  counts, the TF-IDF distinctive words, coinage by absence from a word list
  and the `TRADITION_GLOSSARIES` are deleted. Sentence, paragraph,
  transition, punctuation, recurring-phrase and citation measurements stay.
  - The model sees candidates by fragment id with their audience, ranks in
    rounds of 40, reads passages in batches of 10, and every quotation it
    returns is checked verbatim against the passage it cites; a metaphor
    domain is reduced to a filename-safe slug. Each passage's own tier is
    asked of the router chokepoint before a prompt is built.
  - The routes are the vault's `classification` routes (as cluster naming
    uses); on `/v1` the writer's relayed key first, under the model pin.
    `POST /v1/voice-profiles` accepts `X-Creek-Provider` /
    `X-Creek-Provider-Key` from 0.50.
  - With no model, a profile keeps its measurements (`judged: false`, tag
    `needs-judgment`), no new sample is chosen (copies whose fragment left or
    was re-tiered are still pruned), and the lexicon and rhetorical-patterns
    notes are not written. `creek report` exits 1 saying so; MCP
    `creek.report` refuses with `no model available to judge the voice`; the
    `/v1` job fails `inference_unavailable` (a failed call fails it with no
    code, a refused key `request_key_rejected`).
  - `voice_audience_weighting` now weights only the measured citation
    density. MCP `creek.report` type `lexicon` reads the vault config.

- **Praxis on `/v1` (contract 0.49, #2184).** A fifteenth capability,
  `praxis`: `GET /v1/praxis` lists the `04-Praxis` pages the request's ceiling
  admits (`PraxisListResponse`: `pages`, at most 100 by cadence then title,
  and `keyword_derived`), and `GET /v1/praxis/{praxis_id}` reads one
  (`PraxisPageResponse`: `page` and the body as `markdown`). Each page carries
  `praxis_id` (its frontmatter id), `cadence`, `praxis_type`, `status`,
  `title`, `excerpt`, `sources: [{fragment_id, title, external_id}]` and
  `derivation: {potential, cadence}`.
  - An adapter over `creek_mcp/praxis_pages.py`, the admission
    `creek.praxis.read` uses; nothing is re-implemented. A missing,
    ambiguous (two pages, one id), opaque or above-ceiling id is the same
    `403 privacy_refused`; a malformed id is `422 invalid_request`.
  - `external_id` is set only when a source's recorded `origin_key` is a
    journal entry staged in the caller's own namespace (or, with one
    configured consumer, the pre-0.16 inbox) whose `source_id` re-derives
    that path; `null` otherwise. One small staged file per admitted source,
    no walk.
  - Reads run off the event loop; the audit records `has_id` only, under
    `creek.praxis.read`.
  - Contract 0.49.0, additive; 0.48 stays served. Version constant,
    supported minors, `CAPABILITY_SINCE_MINOR`, OpenAPI golden
    (`openapi-0.49.0.json`, with the `praxis_id` path parameter),
    adepthood-v1 bundle (praxis examples and five `Praxis*` schemas), both
    contract ADR change logs and the HTTP ADR capability table, api.md,
    mcp.md and the bundle README.

- **`creek.praxis.read` lists and reads the vault's practices (#2183).** A new
  `vault:read` MCP tool, shaped like `creek.drafts.read`: with no `path` it
  lists the `04-Praxis/{Daily,Seasonal,Situational}` pages the ceiling admits
  (at most 100, by cadence then title) with each page's status, cadence,
  sources (`{id, title}`) and `derivation: {potential, cadence}`, plus
  `keyword_derived`; with a `path` it returns that page and its body. A page
  is admitted only when its own `privacy_tier` stamp and every
  `derived_from` fragment are within the ceiling; anything else is omitted
  from the listing and refused on read with the generic above-ceiling
  reason, the same as a missing path. The admission lives in
  `creek_mcp/praxis_pages.py`, which the `/v1` routes below adapt.
  - `write_praxis_pages` stamps every page it writes `derived_by: model`:
    since #2158 and #2186 the verdict and the type are both the model's.
    Pages written before carry no stamp and report `keyword`; they are not
    rewritten (the #2163 reset clears them).
  - `creek_mcp.compiled_pages` exposes its one praxis-page parser
    (`praxis_page_from_meta`), corpus walk (`read_corpus`, now with fragment
    titles) and provenance check (`provenance_admitted`) for reuse.
  - No contract bump: no `/v1` route, model, status or error code moves.

- **The keyword classifier is gone (contract 0.48, breaking for one MCP
  argument, #2157).** Epic #2155: classification is the model's or nothing.
  - Deleted: `creek/classify/rules.py` (`RuleClassifier`), `RULES_METHOD`,
    `creek/classify/fidelity.py`, `creek fill --upgrade` and its offer,
    `creek process --no-llm`, Tier A's `classify --method rules` step, and
    `classification.confidence_threshold` / `reatomize_threshold` (old
    configs still load; the keys do nothing).
  - `creek classify --method` defaults to and accepts only `llm`; `rules` is
    refused with the reason. MCP `creek.classify` defaults to `llm` and
    refuses `rules`.
  - `creek process` sends every eligible fragment to the model. With no
    reachable model it writes the fragments tiered and unclassified, stops
    before linking and exits 1 ("Classification needs a model"). The run
    summary (`run-summary.jsonl`, State report) carries `model_classified`,
    `unclassified` and `classification_unavailable` instead of
    `deterministic_classified`, `residue` and `no_llm`.
  - Re-atomization recurses on the model's verdict, not a keyword
    confidence score: every child is classified by the model or left
    unclassified, and with no model for the fragment's tier nothing is split.
  - The ontology specialist reads each fragment's classification on disk
    (the model's verdict) instead of re-classifying bodies by keyword.
  - `creek.classify.entry` still reports a legacy `rules` stamp a vault may
    carry until the #2163 reset.
  - Contract 0.48.0: MCP `creek.classify` takes `method="llm"` only (`rules`
    is refused `unknown method 'rules'; supported: llm`, nothing written or
    audited). No `/v1` route, model, status or error code moves; `0.47`
    stays served. Version constant, supported minors, OpenAPI golden
    (`openapi-0.48.0.json`), adepthood-v1 bundle, both contract ADR change
    logs, api.md, mcp.md and the bundle README updated.

- **The guided walkthrough runs.** Two of its stages ran `classify --method rules`
  and `link --method temporal`, which are gone, and others gave a command without the
  options it needs. Every command in it is now written in full, and it says what the
  commands do today: naming needs a model, `compile` takes one note and reads the whole
  of it only when it is `open`, and a second `--reatomize` pass needs `--force`. A test
  reads each command against the real command line, and now sees every command block in
  the docs: it skipped 39 of 114, one of them wrong in `getting-started.md` (#2634).

- **Every link stage is model-backed or refuses (contract 0.47, breaking,
  #2159).** Epic #2155.
  - `temporal` is deleted (`creek/link/temporal.py`, `LinkMethod`,
    `linked:temporal`, `creek link --method temporal`, `creek fill`'s
    `link/temporal`, `linking.temporal_window_hours`): it wrote nothing.
    `POST /v1/links {"method": "temporal"}` is `422 invalid_request`.
  - Threads join on cosine similarity only. The frequency-label gate, the
    frequency-only mode and `linking.thread_union_without_embeddings` are
    gone; a thread pass with no vectors is `inference_unavailable`. Old
    config keys still load and do nothing.
  - Eddy and thread pages are named by a model (new
    `creek.link.cluster_names`; the `classification` route, and on `/v1` the
    writer's relayed key first) from member excerpts, each member's tier
    checked first so INTIMATE never reaches a non-local model. TF-IDF naming
    is deleted from `creek.link.naming`. With no model, pages keep a
    structural placeholder tagged `needs-name`, counted in
    `LinkSummary.names_pending` / `LinkResponse.names_pending` (0.47) and the
    CLI summary; the stage records `partial`.

- **`POST /v1/links` accepts the writer's relayed provider key (contract
  0.46, #2154).** A managed vault links by meaning before the shared pool is
  live. `link_embedder` resolves the pool, then the relayed key's vendor
  embeddings API (OpenAI `text-embedding-3-small`, via the new
  `creek.classify.llm.request_key_embeddings`), else the fixed
  `embedding model unavailable` refusal (`inference_unavailable`).
  - INTIMATE titles are never sent: skipped at the router's chokepoint and
    counted in the new `LinkResponse.intimate_skipped` (and
    `LinkSummary.intimate_skipped`).
  - The key is never logged, persisted or echoed; a refused key is
    `424 request_key_rejected` on `eddies`/`threads` and
    `failure_code: "request_key_rejected"` on an `embeddings` job.
  - Cache rows are tagged `request_key:openai` plus the model id. The
    handshake gains `embedding_request_key_providers`. `0.45` stays served;
    its callers have the headers ignored on this route.

- **A `/v1` voice pass: `POST /v1/voice-profiles` (contract 0.45, #2153).**
  A managed vault's `07-Voice/` can now be filled without an operator: a
  fourteenth capability, `voice-profiles`, queues a durable job that runs the
  two halves of `creek report --type voice` — now one shared body,
  `creek.generate.voice.run_voice_pass` — and reports
  `VoiceProfilesResponse` (`profiles`, `samples_written`, `samples_removed`)
  on `GET /v1/jobs/{job_id}`, counts only.
  - Runs at the caller's ceiling with the collector's intimate consent gate,
    the other-authors exclusion and the sample filename guard unchanged;
    holds the content-mutation lock (`failure_code: "busy"`) and shares the
    one-active-job admission.
  - Calls no model, so takes no provider key; exemplar ranking and the
    metaphor and rhetoric sections are still the heuristics #2161 replaces.
    `save_exemplars` and `generate_register_samples` gain an `on_persist`
    callback. `0.44` stays served.

- **The model, not keywords, decides a praxis page's type and folder
  (contract 0.44, #2186).** `praxis_writer.praxis_type_for` and its
  `_HABIT_RE` / `_COMMITMENT_RE` keyword maps are deleted (epic #2155). The
  classification prompt and parser gain `praxis.type` (`habit` |
  `commitment` | `insight`), parsed as strictly as `potential`, and recorded
  on the new `Fragment.praxis_type` (`None` until a model answers; a corrupt
  value fails closed to `None`). The page is typed and filed from it:
  `habit` → `Daily/`, `commitment` → `Seasonal/`, `insight` →
  `Situational/`.
  - An `explicit` fragment with no type gets no page and one entry in
    `PraxisWriteSummary.errors` (`MissingPraxisTypeError`), so a `/v1`
    classification reports `complete: false` and `praxis_scanned` reads
    `partial`. `0.43` stays served.

- **Praxis potential and audience are the model's verdict only (contract
  0.43, #2158).** The regex praxis signal table (`praxis_pass.detect`,
  `apply_praxis`) and the weighted audience score (`creek/classify/audience.py`,
  `AudienceClassifier`, `AudienceLLMAssist`) are deleted (epic #2155). Neither
  runs on `creek classify` (any method) or `creek process` any more, so a
  `rules` pass, `--no-llm`, or a fragment the model does not reach leaves both
  axes as they were.
  - The classification prompt and parser gain an audience axis:
    `voice.audience` (`audience-facing` | `private` | `mixed`). A silent or
    off-vocabulary answer writes nothing.
  - `Fragment.audience` defaults to `None` (unknown) instead of `mixed`, and a
    corrupt value fails closed to `None`. The voice fingerprint weighs an
    unset audience `1.0`, never as `private`.
  - `praxis_marked` is measured from the fragment as loaded, so it counts the
    model's raises; before, it counted only the keyword table's.
  - `creek fill`'s praxis-backfill hint is gone: it counted "the keyword table
    says explicit, the disk says none", which no longer means anything.
  - `/v1` and `creek.classify` shapes are unchanged; `0.42` stays served.
    Pages and frontmatter the deleted code wrote are left on disk for the
    owner-triggered reset (#2163).

- **A Markdown note's words no longer decide what kind of note it is (#2606, epic
  #2155).** Two regex hits used to make a note a journal entry, an essay or a
  technical page, which picked its folder and weighed it 0.1 to 2.0 in the voice
  fingerprint. Those patterns are deleted. A note's `source.platform` now comes
  from its front matter or from a folder named `daily`, `journal`, `diary`,
  `essay...` or `writing`; every other note is a plain `markdown` note, at full
  weight, and the model's `audience` raises or lowers it. A file's own name no
  longer counts as a folder. **Notes already filed stay put:** importing a file
  again updates its note where it is and keeps the platform it was given. A note
  is now found by its id in any `01-Fragments` folder, so a changed platform no
  longer files a second copy.
- **Classification is model-only (contract 0.42, #2156, breaking).** "I'd
  rather fail than pass on keywords and rules" (epic #2155). An `llm` pass
  sends every eligible fragment to the model: the rule classifier's keyword
  confidence no longer skips the call, and the model is handed the fragment
  as loaded rather than a rules verdict to override. A failed call writes no
  verdict — no `rules` stamp, no keyword frequency — so the fragment keeps
  what it had and is counted on `llm_call_failed` only; its privacy tier and
  hashtags may still be written. A pass with no model refuses, after running
  the escalate-only privacy-tier pass, and the `/v1` job fails
  `inference_unavailable`; a managed vault no longer runs `rules` in its
  place.
  - `POST /v1/classifications` loses `method=rules` and its synchronous `200`;
    `method` is required. `rules`, or no method, is `422 invalid_request` at
    every served minor. `0.41` stays served.
  - `creek.classify`'s result loses `skipped_high_confidence`;
    `ClassifySummary` loses the field and `ClassifyOutcome` loses
    `RULES_SUFFICED`. `fallback_to_rules` is gone from `classify_tool`.
  - `creek classify --method rules`, `creek process` and `RuleClassifier`
    are unchanged here; #2157 removes them. `classification.confidence_threshold`
    now governs only those and FEAT-023 re-atomization.

- **A pipeline pass with no model to run it says `inference_unavailable`
  (contract 0.41, #2152).** A `/v1` job whose embedding model cannot load (no
  `embeddings` extra, no live pool), or whose `llm` classifier has no reachable
  provider, used to end `failed` with `failure_code: null`, which a client
  could not tell from a transient fault. It now reads
  `failure_code: "inference_unavailable"`, and the synchronous `POST /v1/links`
  stages answer `503 inference_unavailable` where they answered
  `503 unavailable`. The code is final for the vault until its operator adds a
  model or a pool: do not resubmit.
  - Matched by exact equality on the tools' two fixed reasons, never on vendor
    text. The model name, cache path and loader error stay in the operator log.
  - Served from 0.41. A caller declaring 0.26 to 0.40 still reads `null` on the
    job (and on `GET /v1/pipeline/status` job rows); one declaring 0.40 or
    earlier still reads `unavailable` on the link route. 0.40 stays served.
  - The private `failure_reason` strings are unchanged
    (`refused: embedding model unavailable`,
    `refused: LLM provider unavailable for classification`).

- **`POST /v1/classifications` can classify just the caller's own journal entries
  (contract 0.40, #2182).** The new optional `journal_external_ids` (1 to 100
  journal ids) resolves through the journal ledger, inside the caller's own
  namespace, and the pass visits only those fragments: the rest of
  `01-Fragments` is never listed or parsed. A consumer can now classify the one
  entry its writer finished without holding the content lock across a
  13k-fragment walk (incident 2026-11-29). Unknown ids are skipped silently,
  the response stays counts only, a scoped pass writes no vault-wide stage-log
  line, and an `llm` scoped job persists its scope. `run_classify` and
  `classify_tool` take the matching `fragment_ids`. 0.39 stays served.

- **The bulk embeddings pass holds its vectors as one float32 matrix (#2179).**
  Every vector used to be a Python `list[float]`, at about 32 bytes per float
  against 4, and the pass held several such copies at once. On the
  managed-vault image (1 GB, one CPU), peak RSS fell as follows:

  | Fragments | Dimensions | Before | After |
  |---|---|---|---|
  | 3,000 | 2,560 | 798 MB | 345 MB |
  | 13,000 | 1,024 | 1,061 MB | 451 MB |
  | 13,000 | 2,560 | OOM-killed | 643 MB |

  - The vectors live in one matrix (new `creek.link.vector_matrix`).
  - The parquet cache streams into and out of that matrix in 1,024-row
    groups.
  - The resonance scan normalises the same matrix in place.
  - The on-disk schema is unchanged. Older caches, including #2173
    checkpoints and pre-#1904 files, load as they are. An older release
    reads the new cache as it is.
  - On a managed vault the `/v1` link job is paced by the same `CpuPacer`
    as classification, after every embed batch and every scan block.

- **A whole-vault classify pass fits a managed vault's shared core
  (incident 2026-11-29).** Three pieces of repeated work are removed, and CPU
  per fragment on the production image drops from 15.9 ms to 4.6 ms:
  - The rules pre-pass regex-scanned each body once per keyword, about 950
    scans per fragment (#2174).
  - Every model dial rebuilt a TLS context, about 70 ms of CPU each on
    OpenSSL 3.0 (#2175).
  - The praxis post-pass re-parsed every fragment header after the loop
    (#2176).

  A `/v1` classification job on a managed vault is now held to 5% of one
  core by `creek._pacing.CpuPacer`, below the `shared-cpu-1x` baseline of
  6.25% (#2177). `POST /v1/uploads` sheds with the existing retryable
  `503 temporarily_unavailable` + `Retry-After` when `MemAvailable` falls
  below `CREEK_MIN_AVAILABLE_MEMORY_MB` (default 128; `0` disables) (#2178).
  No wire change.

- **Every essay writing path reports its end-state voice rating, and logs
  off-voice instead of refusing it (contract 0.39).** `creek.draft`,
  `creek.author` and `creek.mission` responses (and draft/author job results)
  gain `voice_rating`; saved drafts and missions carry it in frontmatter, and
  each rating goes to `00-Creek-Meta/voice-ratings.jsonl`. Owner-voiced
  letters are rated into the ledger with no wire change. `creek.draft` over
  MCP now runs the voice-fidelity guard like `creek draft`: it was never
  given the owner's fingerprint, so every MCP draft read `skipped:disabled`.
  The ledger now appends through `creek.audit.log.append_locked_line`, the
  MCP audit log's per-path thread lock plus `flock`, so the writers sharing it
  never interleave a line (#2168).

- **`creek.revoice` is judged on its end state, and off-voice is logged, not
  refused (contract 0.38).** The 0.30 gate counted changed words, rebuilt
  sentences and a changed opening. It refused a light touch on a passage that
  already read as the owner and could not tell a heavy rewrite into generic
  prose from a voice.
  - Each rewrite is rated against the vault's voice fingerprint by the new
    shared `creek.generate.ai_style.rating` (`voice_distance` against
    `ai_style.voice_distance_upper`) and checked for fidelity (headings,
    citations). A first attempt that fails either gets the one bounded retry,
    now carrying the fingerprint's own voice divergences.
  - The better-rated attempt is **returned** whatever its rating.
    `voice_check.voice_applied` is its `in_voice`, and the new
    `voice_check.voice_rating` carries the numbers and closed feature keys
    (`null` without a usable fingerprint). Only lost headings or citations
    still refuse, as `fidelity_violation`; `insufficient_transformation` is
    retired, with the word-change fields and the style-distance helpers.
  - Every rating is appended to the vault's content-free
    `00-Creek-Meta/voice-ratings.jsonl`, and an off-voice result logs a
    `WARNING`, for monitoring and alerting.

- **Your own writing no longer fails the voice check (#1945, no contract
  change).** `voice_distance` scored a real journaler's own register samples
  at a median 0.91 against the 0.35 ceiling, and every Writing Desk essay
  failed, because one signature family, `one_line_fragment_density`, counted
  its *under-use*: an essay has no standalone journal one-liners. The 0.25
  weight meant to cap it was erased by any vault config reading
  `feature_weights: {}`.
  - Signature under-use is now reported in `ScanReport.signature_gaps` (and
    `creek voice-check` text and `--json`, and the de-slop rewrite prompt)
    but never scored. `voice_distance` measures slop only; `0.0` still holds
    exactly when `findings` is empty. The stopgap weight is retired.
  - The fingerprint pools rates by words instead of averaging per fragment,
    and markdown headings no longer count as one-line paragraphs.
    `FINGERPRINT_VERSION` is 3; a v2 file is ignored until
    `creek report --type fingerprint` rebuilds it.
  - Measured on a 33k-fragment vault: own register samples passing went
    from 9/122 to 110/122; generic AI prose still scores 0.99.

- **A loose Substack export's subscriber lists are refused, not ingested
  (#2133, no contract change).** Sent one file per `POST /v1/uploads`, an
  export's `email_list*.csv`, `*.delivers.csv` and `*.opens.csv` were read as
  spreadsheets, so subscribers' email addresses were staged and written to
  `01-Fragments/Data`.
  - `creek.upload` now refuses them with `SUBSCRIBER_DATA_REASON`, above the
    staging write: nothing is staged, written or receipted, and the refusal
    is audited with the caller's arguments only. Matching is
    `creek.ingest.substack.is_subscriber_csv`, the predicate the `.zip` path
    filters with (made public, not copied).
  - Over `/v1` the refusal is `415 unsupported_source`, the terminal answer a
    client already treats as skipped. **Contract `0.37.0` is unchanged**: no
    new code, status or field.
- **A loose conversation-export `.json` is recognised by its contents and
  ingested (#2148, no contract change).** `POST /v1/uploads` and
  `creek.upload` refused every `.json` with "send the whole export as a
  .zip", including a `conversations.json` the owner had already unpacked.
  - A `.json` whose contents are a ChatGPT `conversations.json`, a Claude
    export or a Discord channel's `messages.json` is laid out the way that
    export's directory ingestor expects (`creek/ingest/json_loose.py`) and
    takes the archive path: same gates, same size cap, same idempotency on
    `external_id`, same upload receipts, nothing staged. A document sent
    loose derives the fragment ids it derives as `conversations.json` inside
    a `.zip`.
  - The type is decided by `detect_document_export_type`, which shares the
    ChatGPT and Claude predicates with archive detection. The filename and
    the caller decide nothing. A Discord file has no `channel.json` beside
    it, so its channel is `unknown`.
  - **Contract `0.37.0` is unchanged.** Only the set of accepted inputs
    widened: the success body is the one an export `.zip` already returns,
    and a `.json` matching no export (a `package.json`, an arbitrary object,
    malformed JSON) keeps `415 unsupported_source` byte for byte, with
    nothing written or staged. `.jsonl` and `.ndjson` stay refused.
- **`GET /v1/pipeline/status` counts the whole corpus per stage (#2147,
  contract 0.37).** The `documents` list is clamped to the newest 200
  uploads, so a consumer could not say "x of y files" for a larger corpus.
  - `PipelineStatusResponse` gains `totals`: `documents` (every upload
    document of the caller, one per `external_id`, every tier) and `stages`,
    one `{stage, covered, partial, failed}` row per stage in pipeline order,
    listed even at zero. The counts are disjoint; `covered` is outcome `ok`.
  - Each document is counted through `_stages`, the function that builds its
    own trail, so totals and rows cannot disagree. Documents that landed
    between the same two passes share one computed trail.
  - Totals ignore `limit` and the tier ceiling (a count names nothing) and
    read only the upload receipts and the stage log: no fragment is resolved
    or opened for a document that is only counted.
  - Sent to callers declaring `0.37`; `0.34`–`0.36` get their published body
    byte for byte and the totals are not computed. New wire models
    `PipelineTotals` and `PipelineStageTotal`; the `adepthood-v1` bundle and
    the OpenAPI golden (`openapi-0.37.0.json`) are regenerated.
- **Reflections and letters name the threads, eddies and praxis the entry
  touches (#2127, contract 0.36).**
  - `creek_mcp/compiled_pages.py` selects `02-Threads/{Active,Dormant,Resolved}/`
    pages the way it selects eddies: a thread is named only when a seed
    fragment links to it, its `fragment_count` matches the members on disk,
    and every member is within the caller's ceiling. At most two, ranked by
    seed overlap then title; status comes from the subfolder.
  - `ReflectionResponse` (and `creek.reflect` results) gain the optional
    `related_threads` (`{id, title, status}`); `LetterResponse` gains
    `related_praxis`, `related_eddies` and `related_threads`, chosen for the
    letter's source entry by the reflection's own seed gate
    (`creek_mcp.tools.reflect.related_for_content`). Omitted when nothing
    qualifies and for callers declaring `0.35` or earlier; no page body
    crosses the wire, and the letter prompt is unchanged.
  - New wire model `RelatedThread` and enum `ThreadLifecycle`; the
    `adepthood-v1` bundle and the OpenAPI golden (`openapi-0.36.0.json`) are
    regenerated.
- **Letters and reflections write in the owner's own voice, and say so
  (#2126, contract 0.35).** Every `/v1` letter and reflection used one fixed
  "Higher Self" persona, so nothing the owner wrote shaped how it sounded.
  - `creek/author/reply_voice.py` builds the style from the Writing Desk voice
    stack: owner-authored, source-free style skills (voice-core and the
    `conversational` register, through the new
    `creek.author.voice.owner_style_sections`, which shares revoice's
    owner-style rule); the owner's register samples admitted at the declared
    ceiling, as a numeric profile with no sample words; and the persisted
    voice fingerprint, only when the ceiling admits `personal` and it is not
    thin. Canonical signatures, `11-Other-Authors` material and earlier AI
    letters (Voice Drafts: AI authorship, zero voice weight) never count.
  - `POST /v1/letters/{external_id}` keeps the care policy first and the
    Higher Self framing, adding "in the owner's own style, as described
    below" and the style block; `POST /v1/reflections` does the same for its
    margin notes. With no owner evidence both prompts are unchanged. A
    reflection drops the style before refusing an over-cap entry.
  - `LetterResponse` and `ReflectionResponse` gain the optional `voice`
    (`owner` | `higher_self`), served from 0.35 and omitted below it;
    `creek.reflect` results carry it too. A letter records its voice in its
    Voice Draft, so an `unchanged` repeat reports it; a letter stored before
    0.35 reads as `higher_self`. A caller declaring an earlier minor cannot
    read `voice`, so it is never sent owner-voiced prose: its prompt stays
    the generic one and its letters are stored as `higher_self`.
  - `creek fill` runs `report/fingerprint`, so a managed vault has one.
  - The OpenAPI golden (`openapi-0.35.0.json`) and the `adepthood-v1` bundle
    are regenerated.
- **`GET /v1/pipeline/status` lists an upload filed under `11-Other-Authors`
  (#2125).** A note naming its `source.author_slug` is filed by ingest into
  `11-Other-Authors/<slug>`, but the route resolved fragments under
  `01-Fragments` only, so since its fail-closed rule (#2136 review) such an
  upload was withheld at every ceiling. Fragments now resolve under every
  top-level folder ingest files a live fragment into, derived from the folder
  registry (`FRAGMENT_ROOTS`); a tombed fragment in `10-Liminal/Orphaned` still
  fails closed. `PipelineDocumentStatus.fragment_path`'s published pattern
  widens to `^(?:01-Fragments|11-Other-Authors)/…\.md$`; the 0.34.0 OpenAPI
  golden and the `adepthood-v1` schemas are regenerated in place.

- **An e2e lane proves every ontology folder fills, or says why not (#2125).**
  `tests/e2e/test_ontology_population_e2e.py` scaffolds a vault with `creek
  init`, uploads a dummy multi-source corpus (`tests/fixtures/ontology_corpus/`)
  over `/v1`, runs classification and all four link stages over `/v1` and every
  other writer through its own surface (the embedding model, OCR binary and
  three LLM hops replaced at their narrowest seam), and fails unless each folder
  registered to a writer gains a note during that writer's stage and `GET
  /v1/pipeline/status` agrees. It corrected two registry entries:
  `10-Liminal/Unnamed` is written by `save` (not `generate.unnamed`, which only
  writes `Digests`) and `11-Other-Authors` by `ingest` (there is no `authors`
  subsystem). `08-Decisions/Archive` is recorded as a known gap: no surface
  calls `DecisionDetector.update_decision_phase` (#2137). `LinkSummary` and the
  `creek.link` result gain `skipped_materialisation` — eddies or threads
  detected whose page never reached disk, previously a log line only — and a
  non-zero count records the link stage `partial`. No `/v1` shape changes.

- **Four owner journeys run end to end from `creek init` (#1029).** First run,
  write, maintain and withdraw, in `tests/e2e/test_owner_journeys_e2e.py`. The
  withdraw journey purges three notes from a full vault and reads every byte
  that is left; the places where a purge still leaves a note's words are listed
  there by name, and the test fails if the list grows or goes out of date.

- **Contract 0.34.0: `GET /v1/pipeline/status` says what Creek did with each
  upload, and which folders hold something (#2124).** A read on the
  `pipeline` capability, served from `0.34` (earlier minors are refused
  `incompatible_version`). `folders` lists every scaffolded ontology folder,
  empty ones included, with its note count, `last_written_at`, and its
  `writer` or a closed `writer_reason` when nothing fills it (registry:
  `creek/vault/folder_writers.py`). `documents` lists the caller's most recent
  uploads (`limit`, default 50, max 200) with a stage trail — `ingested`,
  `classified`, `praxis_scanned`, `linked:<method>`, each `ok` / `partial` /
  `failed` — built from two new append-only records: upload receipts beside
  the ingest ledger (`State/ingest/upload-receipts.jsonl`, erased with the
  fragment by `forget_fragment_ids`) and a stage log the classify and link
  tools append (`State/stage-log.jsonl`). Documents above the caller's
  ceiling are counted in `documents_withheld`, never named; no body or title
  crosses. `jobs` lists the caller's ten newest durable pipeline jobs, read
  without recovery. Folder walks are cached per directory on its mtime, so the
  read is cheap to poll. The OpenAPI golden (`openapi-0.34.0.json`) and the
  `adepthood-v1` bundle (six models, two `pipeline-status/` examples) are
  regenerated. `0.33`, `0.32` and `0.31` stay served.

- **A Substack export uploaded as loose files lands as Substack writing
  (#2123, contract 0.33).** adepthood's folder import sends an unzipped
  export one `POST /v1/uploads` per file, and only a `.zip` got content-based
  source detection, so every post landed in `01-Fragments/Unsorted` as
  `platform: other` and `posts.csv` became a spreadsheet fragment in
  `01-Fragments/Data`.
  - `posts.csv` with Substack's `post_id`/`post_date`/`is_published` header is
    kept as the export manifest (`status: "manifest"`; `202
    UploadManifestResponse` over `/v1` from 0.33, `415 unsupported_source` to
    an earlier minor) and writes no fragment.
  - A `<post_id>.<slug>.html` upload with Substack's editor markup, or listed
    in a received manifest, is read by the Substack ingestor (staged and
    ledgered like any upload) and filed under `01-Fragments/Writing/Substack`
    with `source.platform: substack`, titled and dated from the manifest when
    one has arrived and its tier admits it, else from the slug and the HTML's
    own `datePublished`. The owner's `2024.notes.html` without that evidence
    stays a document.
- **Classification fills `04-Praxis/` (#2122, contract 0.32).**
  `VaultWriter.write_praxis` had no caller, so a fragment marked
  `praxis_potential: explicit` never became a Praxis page and
  `related_praxis` on `/v1/reflections` was always empty.
  - `creek classify`, `POST /v1/classifications` and `creek process` end with
    a post-pass (`creek/classify/praxis_writer.py`), inside the
    content-mutation lock, that writes one `proposed` page per explicit
    fragment lacking one: `derived_from: [<id>]`, the fragment's first
    sentence as title (80 characters at most), `praxis_type` from a keyword
    map (habit → `Daily/`, commitment → `Seasonal/`, else `Situational/`), and
    the source's `privacy_tier` (missing → `intimate`).
  - Dedupe is by `derived_from` across all of `04-Praxis/`: a re-run never
    writes a second page and never rewrites one the owner edited or moved.
  - `ClassifySummary.praxis_written` / `PipelineResult.praxis_pages_written`
    count the pages; the CLI prints them.
  - A scoped purge deletes a page whose only source is the purged fragment
    and reports `praxis_pages_removed` (CLI, audit log, `creek.purge.*`).
  - The OpenAPI golden (`openapi-0.32.0.json`) and the `adepthood-v1` bundle
    are regenerated for the version string only. No `/v1` shape moves.
- **Contract 0.31.0: `temporarily_unavailable` says when to come back
  (#2121).** A classify or link pass holds the vault content-mutation lock for
  its whole run, so an upload arriving meanwhile waited its 10 s bound and was
  refused `503 temporarily_unavailable` with no hint. A bulk seeder could only
  guess, and about one file in twenty landed. Every
  `temporarily_unavailable` served to a caller declaring 0.31 or later now
  carries `Retry-After: 30`, from whichever layer refused (route, shedder or
  deadline), decided once in `error_response` from the version the caller
  declared at the edge (`RequestContext.contract_version`). The value is the
  constant `TRANSIENT_RETRY_AFTER_SECONDS`, a hint outside
  `retry-policy.json`. A 0.30-or-earlier caller is served the response its
  minor published, byte-identical. The OpenAPI golden
  (`openapi-0.31.0.json`) declares the header on every route's `503`, and the
  `adepthood-v1` bundle is regenerated for the version string. The #2069
  overwrite gate is unchanged: uploads of one `external_id` stay serialised.

- **`creek.revoice` refuses a rewrite that did not apply the owner's voice
  (contract 0.30).** A revoice of an analytical essay returned `ok` although
  the opening was nearly unchanged and the edits were citation removal,
  punctuation, spelling, compression and one generic rewritten stretch. A
  client read the large aggregate diff as success. Generated skills reach the
  model as canonical text identical for every vault (#1986), so no
  owner-specific evidence was sent, and nothing judged the output.
  - Grounding: owner-authored style skills, or the owner's register samples,
    each re-screened (self-authored, `voice_weight > 0`, tier admitted at the
    declared ceiling) and measured into a numeric style profile. With
    neither, the call is refused as `no_owner_voice` before any model spend.
    A requested register is always applied, never silently dropped.
  - Gate (`creek/author/revoice_check.py`): headings and citations kept;
    every substantial section rewritten in new words *and* new sentences;
    the opening changed; style moved toward the owner's profile. A raw diff
    is never the criterion.
  - One bounded retry with owner excerpts and fixed feedback, so at most
    two model calls.
  - A rejected rewrite returns `status: "refused"`, `reason`
    (`insufficient_transformation`, `fidelity_violation`, `no_owner_voice`)
    and content-free `voice_check` diagnostics, without the text.
  - `python -m creek.author.revoice_check SOURCE OUTPUT --vault V` judges a
    local pair the same way.
  - The OpenAPI golden (`openapi-0.30.0.json`) and the `adepthood-v1` bundle
    are regenerated for the version string only. No `/v1` shape moves.

- `creek.drafts.read`: an agent can fetch the drafts and mission notes it
  wrote and attach them to its own conversation. A `creek.author` or
  `creek.draft` job answered with a `draft_path` only, so an agent such as
  OpenClaw could start an essay but never read it back.
  - With no `path` it lists the saved documents the caller's ceiling admits;
    with a `path` from that list it returns the body, never the frontmatter
    (which holds prompts and provenance).
  - It reads only `.md` files directly under `07-Voice/Drafts/` and
    `07-Voice/Mission/`, refuses any other path shape, and does not follow
    symlinks. It requires `vault:desk`.
  - A document is admitted by its own `privacy_tier` stamp, and an unstamped
    one counts as intimate, the `creek.state.read` rule. `creek.author` and
    `creek.draft` now stamp what they save with the tier it was written
    under, so their drafts can be read back at that ceiling. Drafts written
    before this change, or by `creek draft` on the command line, stay
    unstamped and readable only at `ceiling=all`.

- **`creek mission` and `creek.mission` draft a personal mission and values
  document for Reconcile.** Both pick the owner's own
  fragments (never another author's, an AI's, or a `reference`), ranking the
  ones that state a value first, and ask the `generation` model for a mission
  paragraph and three to seven values in the owner's voice. Creek renders the
  JSON answer into Markdown Reconcile accepts as it stands: a title of at most
  120 code points, and a body whose Atoms split at blank lines. Admission is
  `tier_within_override`'s hard cutoff, so an above-ceiling fragment adds
  nothing to the prompt, and the call is routed by the most sensitive source
  (with the ceiling, on MCP). The result is saved to `07-Voice/Mission/` with
  its `source_fragments` and `privacy_tier`. The MCP tool needs `vault:desk`,
  is response-, prompt- and artifact-probed by the read gate, and returns the
  Markdown. `creek.generate.drafts.reserve_dated_path` now holds the dated
  naming rule both writers share.

- **Seven more MCP tools and four more `/v1` routes refuse a vault config
  that cannot load by type name (#2096, #2097, follow-ups to #2091).**
  `creek.classify`, `creek.link`, `creek.redact.scan`, `creek.report` (the
  six config-reading types: `voice`, `rhetorical-patterns`, `unnamed`,
  `fingerprint`, `paradox`, `synchronicity`), `creek.draft` and `creek.lint`
  (when its `paradox` check runs) read the served vault's config outside any
  catch, so a stale `CREEK_CONFIG` (`FileNotFoundError`), a schema-invalid
  config (`ValidationError`, whose text names the forbidden key and value)
  and a config YAML cannot parse (`ParserError`, whose text quotes the file
  and its path) each reached the client as FastMCP `isError` text. Each now
  answers `<surface> unavailable: <TypeName>` — `classification`, `linking`,
  `redaction scan`, `report`, `draft`, `lint` — and logs one WARNING carrying
  the tool and type name only on the new `creek_mcp.config_refusal` logger.
  Each catch covers the config read alone, so an engine or generator fault
  still escapes; `creek.draft` now reads its config before building the
  provider, so a provider-build fault is never relabelled as a config
  failure; the `creek lint` CLI still propagates the raw error. On `/v1`,
  `yaml.YAMLError` is not a `ValueError`, so `POST /v1/letters/{external_id}`
  and `POST /v1/reading-recommendations` answered a YAML-invalid config with
  `500 internal_error`; they now give their documented `503
  temporarily_unavailable`. `POST /v1/classifications` and `POST /v1/links`
  had no config catch at all and answered every broken config with `500`;
  they now answer `503 temporarily_unavailable`, matching `POST
  /v1/reflections`, and an `llm` / `embeddings` job that meets one fails
  with `failure_code: null` and the private reason
  `refused: classification unavailable: <TypeName>` (or `linking`) rather
  than `exception: <TypeName>` plus a traceback. One shared
  `creek.config.CONFIG_LOAD_FAILURES = (OSError, ValueError, yaml.YAMLError)`
  replaces the three restated copies (`creek_mcp.httpapi.vault.UNREADABLE_CONFIG`,
  the drive tools' config catch and `creek.reflect`'s seam tuple).
  `creek.compile` is not changed here: #2107 (#2074) already answers its
  config-load failure with the fixed `compile failed` refusal, logged with the
  type name and an `exc_info` traceback that can name the config path in the
  operator log; it is deliberately not moved to the `compile unavailable:
  <TypeName>` shape.

- **`creek.compile` and the `creek.purge.*` MCP tools refuse with fixed text
  (#2074, #2084; #2071 decided).** `creek.compile` used to answer any engine
  `ValueError`/`RuntimeError` with its message, so a vendor 4xx text reached
  the client, and caught no `httpx` error, so an Ollama failure (and an engine
  `OSError` naming a vault path) escaped as FastMCP `isError` text. It now
  answers `LLM provider call failed for compile` for any provider failure
  (`PROVIDER_CALL_FAILURES`, `httpx` included) and `compile failed` for any
  other engine failure; only the engine's new `CompileRequestError` (a
  `ValueError`: unknown target kind, unresolved ids, target escape, malformed
  LLM payload) and the router's `IntimateRoutingError` keep their creek-written
  text. Each non-echoed failure is logged once on `creek_mcp.tools.compile`
  with the type name and the traceback. The purge tools' engine-failure
  refusal is now the fixed `purge engine failed` (it was `purge engine failed:
  <exception text>`), logged once on `creek_mcp.tools.purge`; the audit row,
  the audited busy refusal and the under-hold timeout's engine-failure reading
  are unchanged. `creek compile` on the CLI is unaffected. #2071 is decided as
  accepted: a busy `creek.compile` stays unaudited, like `creek.classify`,
  `creek.link` and `creek.upload`, and the docs now say so.

- Writing Desk retrieval follows the topic. Three essays on unrelated
  subjects, written over MCP on 2026-11-09, all cited the same six `messages`
  fragments. A fragment's embedding is computed from its title alone, and
  thousands of fragments share the title `messages`, so they tied on similarity
  and the fragment-id tie-break picked the lowest ids for every query. The
  graph walk had the same flaw: with no title overlap it seeded from the lowest
  id.
  - **Retrieval** now fuses the embedding ranking with a BM25 keyword score
    over each fragment's title and body (`creek/author/lexical.py`), using
    reciprocal-rank fusion over *tied* ranks, so a tie is broken by what the
    fragments say rather than by id. Fusion only reorders what the embedding
    pass scored; a fragment dropped by the live-embed budget stays dropped.
    `creek.reflect` grounding uses the same specialist and benefits too.
  - **Graph** seeds only from a title sharing a non-stopword with the request,
    and otherwise contributes no claims.

- Writing Desk and `creek draft` essays: complete, grounded in the owner's
  words, and free of the pipeline's vocabulary. Read against four drafts an
  agent wrote over MCP on 2026-11-09.
  - **No more mid-sentence endings.** Neither the desk's voice call nor the
    `creek.draft` MCP factory passed `max_tokens`, so both took the provider's
    1,024-token default (about 750 words), and the MCP factory dropped the stop
    reason, so a cut-off draft was saved as `truncated: false`. Both now ask for
    4,096 tokens (`DEFAULT_DRAFT_MAX_TOKENS`, which `creek draft` also uses
    when `draft.max_tokens` is unset) and carry the stop reason. A cut-off
    desk draft is flagged `truncated` on the response, the job result and the
    saved file.
  - **`source_fragments` lists what the draft drew on, not the vault.** The
    ontology specialist emitted one summary claim that cited every scanned
    fragment, so one essay listed 30,404 sources (a 600 KB frontmatter), and
    the voice prompt carried every id. The specialist now returns its analysis
    only. On the owner's vault the same query's prompt fell from 585 KB to 8 KB.
  - **The voice agent sees the owner's words.** An evidence claim was the
    fragment's title alone. Graph and retrieval claims now carry a
    sentence-bounded excerpt of up to 700 characters. It is quoted in the voice
    prompt and excluded from every serialisation (`Field(exclude=True)`).
  - **The essay no longer narrates its instructions.** The summary claim
    ("Across these 30404 notes, Purple (F2) is the frequency I keep coming back
    to") and the gloss steer, which told the model to use the framework's terms
    and explain them, made essays describe the classification system: "F1, the
    Agency/Survival register", "a rising period". `GLOSS_STEER` now forbids
    introducing that vocabulary unless a source passage uses it, and forbids
    `F1`-style codes. A new `NO_SELF_REFERENCE_STEER`, on both the draft and
    voice prompts, says the style guidance is how to write, never what to
    write about.
  - **Colour names, not codes.** Unexplored-ontology idea titles and
    dimensional seed titles name a frequency by its colour: `rising x Beige x
    inhabit …`, not `rising x F1 x inhabit …`.
  - **A saved desk draft is titled by its own `# heading`**, not by the
    caller's query, which from an agent is a page of instructions.

- `creek draft` now writes with the `generation` model. The CLI draft
  factory resolved the `classification` stage, so a vault routing
  `classification` to a small labelling model (Haiku, say) and `generation` to
  a drafting model (Sonnet) had every essay written by the labelling model. The
  bug predates #1031 and survived it, because the tier-routing tests put their
  only cloud model on `classification`. The factory resolves `generation`, the
  stage `creek compile` and the config comments already promised. The routing
  fixtures now give `classification` and `generation` different model names, so
  resolving the wrong stage fails those tests. `creek draft` on a config that
  sets no `generation` stage falls back to `default`, as every other stage does.

- **Two new fleet alerts, and secret records that refuse to be serialized
  (#1931, #1919).** Adepthood's receiver has admitted both kinds since
  adepthood#4093, so the receiver-first order holds.
  `pool_min_below_one` fires when the policy file's `[usage]` table declares
  `pool_min_residency` below one. It repeats the vendor's declaration: the
  vault cannot observe residency, so silence does not prove the pool is warm.
  `runtime_secret_unreadable` fires when a deletion has failed and its secret
  record cannot be decrypted, which no retry can fix; before, the report showed
  only a deletion that never finished. `dataclasses.asdict`, `astuple`,
  `copy.deepcopy` and `pickle` now raise on every provisioning record that holds
  a secret, where `repr=False` alone let them return it in clear. The Fly fake
  records request bodies, so the credential sweep now covers where the key
  travels, on the failure and retry paths too.

- **The bench report is schema version 2, and a failure can no longer hide in
  it (#1928, #1925, #1915, #1912, #1922).** Breaking for anyone holding a
  version-1 report: `load_report` and `bench cost --token-report` refuse it, so
  re-run the measurement. `run.digest` is split into `run.weights_digest` and
  `run.measurement_set_digest`, and a test now fails when the report's shape
  moves without `REPORT_SCHEMA_VERSION`. One failed trial at R2's concurrency
  makes both pool rows read `exceeds`, though a failure has no token count.
  `bench cost` refuses a Machine-month flag beside the metered pair:
  `--allowance 100` was dropped and the default cap of 20 priced instead. An
  unsupported eval dimension scores `null`, not `0.0`, and stops the model
  ladder even beside a measured failure; `refusal_behaviour.probes` counts every
  candidate. `write_record` writes the prompt-bearing eval record only into a
  fresh directory under the system temp directory. The pool-cap docstrings no longer
  imply a monthly reset that nothing performs yet (#1896 owns it).

- `bench eval --reasoning-effort low|medium|high` (OpenAI provider only). A
  reasoning model behind an OpenAI-compatible endpoint can spend the whole
  `--max-tokens` budget on hidden reasoning and answer with nothing. Through
  Privatemode, `glm-5.3` and `glm-5.3-flash` did so even at the 2,048-token
  ceiling, so an owner-run voice review showed two blank candidates out of three.
  `LLMConfig` gains an optional `reasoning_effort`, which `OpenAIProvider` sends
  only when it is set. With no value it passes the SDK's `omit`, so no field
  reaches the wire and the default request is unchanged. The flag applies to
  every candidate alike and is refused outside `--mode live --provider openai`
  rather than ignored. `docs/bench.md` now gives the verified Privatemode proxy
  steps in place of its placeholder.

- **`creek.reflect` refuses a vault config that cannot load by type name,
  never as `isError` text naming its path (#2091, follow-up to #2083).** The
  MCP tool built its LLM factory and grounding route before `reflect_tool`'s
  catch, so a stale `CREEK_CONFIG` (`FileNotFoundError`), a schema-invalid
  config (`ValidationError`) and a config YAML cannot parse (`ParserError`)
  each reached the client as `Error executing tool creek.reflect: ...` with the
  server's config path in it. Both seams are now built by one helper,
  `creek_mcp.tools.reflect.build_reflect_seams`, whose catch is
  `(RuntimeError, OSError, ValueError, YAMLError)`; a failure answers
  `reflection unavailable: <TypeName>` and logs one type-name-only WARNING on
  `creek_mcp.tools.reflect`. `YAMLError` is listed because it is not a
  `ValueError`: `POST /v1/reflections`, which already caught the other three,
  now shares the helper, so a YAML-syntax-invalid config there is
  `503 temporarily_unavailable` instead of `500 internal_error` when the vault
  resolves and its own `00-Creek-Meta/creek_config.yaml` fails to load (or the
  app was built with an explicit vault path). A broken `CREEK_CONFIG` on the
  production entry points, which build the app with no vault path, resolves no
  vault and was and remains `503 unavailable`. A build
  failure's reason is the literal type-name reason on both surfaces, so a
  rate-limit or rejected-key error raised while *building* keeps `/v1`'s
  existing `503`. An injected `reflect_llm_factory` now gets no grounding route
  on MCP, as on `/v1`, so it never reads the config to build one. A
  build refusal is decided before `reflect_tool` runs and so, as on `/v1`
  before, appends no line to the MCP audit log. The same pattern in
  `creek.classify`, `creek.link`, `creek.redact.scan`, `creek.report`,
  `creek.draft`, `creek.compile` and the `/v1` letter and reading routes is
  left to follow-ups.

- **The remaining `01-Fragments` writers take the vault content-mutation lock
  (#2086, follow-up to #2079 and #2087).** `creek purge` (`fragment`, `source`
  incl. `--source-path`, `classifications`, `daterange`, `vault`) and the five
  `creek.purge.*` MCP tools now hold the lock around their engine call — after
  the confirmation prompt, count preview and `purge vault` path phrase, never
  across them, and for `--dry-run` too. `creek ingest --pin-source-ids` (with
  or without `--dry-run`), `--refresh-dates` and `--refresh-ai-chat` hold it
  around the migration, after the vault-exists check. `creek process` holds it
  across stages 2-4 and releases it before stage 5, whose `run_link` takes it
  itself. `creek.ingest.discord.write_fragments` holds it around its writes,
  covering bot capture, the Data Package helper and the exporter (the exporter
  path was missing from the issue). Before, any of these could write while a
  `creek classify` or `creek link` pass sat between its load and its write, so
  the pass could resurrect a purged fragment or overwrite a migration.
  **Operator-visible:** under contention each CLI path prints the one-line
  `vault content mutation busy` message and exits 1 having written nothing (a
  busy exporter run leaves its cursor where it was); `ingest_capture_dir`
  raises `ContentMutationBusyError` to the bot; the MCP purge tools answer the
  audited `vault content mutation busy` refusal instead of running. A lock
  timeout raised under any of these holds still propagates (or, on the MCP
  purge tools, still reads `purge engine failed`, fixed text since #2084). `PurgeEngine`,
  `pin_ids`, `refresh` and `VaultWriter` stay lock-free, so the `/v1` journal
  withdraw, which already holds the lock when it calls `PurgeEngine`, does
  not nest it. Every `creek purge` command now validates `--vault` (it must
  hold `00-Creek-Meta/` and `01-Fragments/`, and for `purge vault` its
  `creek_config.yaml` marker) before taking the lock: a
  mistyped or non-vault path exits 1 with `does not appear to be a Creek
  vault` and gains neither `00-Creek-Meta/locks/` nor
  `00-Creek-Meta/audit/purge.jsonl` (re #2098, whose first item this fixes:
  `purge fragment` and friends used to scaffold that audit log and exit 0).


- **`creek sync` keeps its last-run record when classify or link meets
  content-lock contention (#2087, follow-up to #2079).** `run_classify`,
  `run_link` and `compile_to_vault` now take the vault content-mutation lock
  through `hold_content_mutation`, so an acquisition timeout raises
  `ContentMutationBusyError` instead of a bare `VaultLockTimeoutError`; a
  timeout raised *under* the hold still propagates as itself. A sync tick whose
  classify pass (Tier A or B) or Tier-B link pass is busy no longer tracebacks
  past `_write_sync_state`: it prints `[sync] <step> skipped: vault content
  mutation busy`, records the line in a new top-level `skipped_steps` list in
  `last-run.json` (rewritten every tick, `[]` when clean, absent in older
  files), and exits 0. In Tier B a busy classify also skips link and the index
  rebuild; a busy link still rebuilds the index. `creek sync --status` prints
  each skipped step, even when no source ran. `creek classify`, `creek link`,
  `creek compile`, `creek fill --upgrade` and `creek process` print the
  one-line busy message and exit 1 instead of a traceback. The
  `creek.classify`, `creek.link` and `creek.compile` MCP tools catch both
  exception types, so their `vault content mutation busy` refusal and the
  `/v1` durable-job `busy` code are unchanged. `creek review` is unchanged: a
  busy save is still recorded on the session's error list.

- `creek.author` no longer returns a desk exception's text as its error
  reason, and `creek.reflect`, `/v1/letters` and `/v1/reading-recommendations`
  now catch an Ollama `httpx.HTTPError` (refs #2082, #2083). `creek.author`
  was a real leak: its broad boundary catch answered `reason=str(exc)`, so a
  vendor 4xx message, an Ollama URL, the `CREEK_CONFIG points to <server
  path>` `FileNotFoundError` and a YAML error quoting the config file all
  reached the client, on the draft and the `dry_run` alike. It now answers
  `LLM provider call failed for author` (`AUTHOR_PROVIDER_FAILED_REASON`) for
  a provider failure and `writing desk failed for author`
  (`AUTHOR_DESK_FAILED_REASON`) for anything else, and logs one `ERROR` record
  naming the exception type, with the traceback, on `creek_mcp.tools.author`.
  The residuals match `creek.draft`: the unsupported-medium message, the
  router's `IntimateRoutingError` message, and the shared
  `REQUEST_KEY_REJECTED_REASON` for a vendor-refused writer's key.
  `creek.reflect` caught only `RuntimeError` at its dial, so an Ollama
  `httpx.HTTPError` (including `NonLoopbackOllamaError`) escaped and FastMCP
  served it, URL included, as `isError` text; it is now the structured
  `reflection unavailable: <TypeName>` refusal, logged as one `WARNING` on
  `creek_mcp.tools.reflect` carrying the **type name only** — no message and
  no traceback, because the `/v1` refusal-log contract forbids provider text
  in any record on that path. `/v1/letters` and `/v1/reading-recommendations`
  never leaked (the error boundary answers a constant body), but answered
  `500 internal_error` where `docs/api.md` promises a retryable `503`.
  **Operator-visible:** an Ollama transport or status failure on
  `POST /v1/reflections`, `POST /v1/letters/{external_id}` and
  `POST /v1/reading-recommendations` now answers `503
  temporarily_unavailable` instead of `500 internal_error`; the codes already
  match `docs/api.md`, so there is no contract-minor bump. The shared
  `creek.classify.llm.providers.PROVIDER_CALL_FAILURES` (`(RuntimeError,
  httpx.HTTPError)`) replaces `creek.draft`'s private tuple, so the next
  transport swap moves one line.

- **Contract 0.29.0: a durable job that meets content-lock contention reads
  `busy` (#2075, follow-up to #2066).** An `llm` classification or
  `embeddings` link job whose pass timed out on the vault content-mutation
  lock used to end `failed` with `failure_code: null` — indistinguishable from
  an operator fault — while the synchronous routes answer the same condition
  `503 temporarily_unavailable`. `JobFailureCode` gains `busy`, produced by
  exact equality on the tools' fixed `CONTENT_MUTATION_BUSY_REASON` for both
  job kinds (the link job used to hard-code a null code); resubmit the same
  request with backoff. Each code now carries its own since-minor in
  `JOB_FAILURE_CODE_SINCE_MINOR_BY_CODE`, served through
  `pipeline._served_failure_code`: a caller declaring `0.26`–`0.28` is served
  `failure_code: null` for a busy job, byte-identical to before, below `0.26`
  the key stays absent, and `request_key_rejected` is still served from
  `0.26`. `0.28` joins `SUPPORTED_CONTRACT_MINORS`; the OpenAPI golden
  (`openapi-0.29.0.json`) and the `adepthood-v1` bundle are regenerated.
  **Operator-visible:** the job's private `failure_reason` is unchanged
  (`refused: vault content mutation busy`), and the record now stores
  `failure_code: "busy"`. **Rollback hazard:** a pre-0.29 binary cannot parse
  a stored `busy` record, so polling such a job after a rollback answers
  `503 unavailable`. **Consumer:** adepthood's `VaultJobFailureCode` must
  vendor `busy`, treated as retryable, before it declares `0.29`.
- `creek.draft` and `creek.classify` no longer return provider error text as
  their refusal reason (refs #2073). `creek.draft` was a real leak: a vendor
  4xx message (which `providers._error_detail` forwards) or a rejected request
  key's text became the refusal `reason`, and an Ollama `httpx.HTTPError` —
  not a `RuntimeError` — escaped the tool so FastMCP served it, provider URL
  included, as an `isError` result. It now catches `(RuntimeError,
  httpx.HTTPError)` at both sites and answers fixed reasons:
  `LLM provider unavailable for draft` when the provider cannot be built,
  `LLM provider call failed for draft` when the call fails, and
  `REQUEST_KEY_REJECTED_REASON` for a vendor-refused writer's key. The
  router's `IntimateRoutingError` message is kept, the documented residual.
  `creek.classify` is hardening: its refusal and a rules fallback's
  `fallback_reason` are now the fixed `LLM provider unavailable for
  classification` instead of the engine's CLI message (provider name and
  env-var remediation), which the CLI still prints. Both tools log the
  exception type with the traceback on their own module logger. The new
  classify constant `LLM_PROVIDER_UNAVAILABLE_REASON` lives beside its
  exception in `creek.classify.classify_engine`, and
  `REQUEST_KEY_REJECTED_REASON` moved beside `RequestKeyRejectedError` in
  `creek.classify.llm.providers` (still importable from
  `creek_mcp.tools.classify`), so `creek.draft` imports no sibling tool
  module. `/v1` is unchanged: `pipeline_refusal_code` deliberately leaves the
  classify constant unmapped, so an `llm` job still fails closed to
  `internal_error`, and `docs/api.md` needs no edit. **Operator-visible:** a
  failed `llm` classification job now records `failure_reason: "refused: LLM
  provider unavailable for classification"` instead of the engine's message;
  a managed vault's fallback records the same fixed `fallback_reason`; and the
  keyless-draft remediation hint (`Check Ollama or ANTHROPIC_API_KEY
  configuration.`) and any vendor message now appear only in the server log
  (`creek_mcp.tools.draft` / `creek_mcp.tools.classify`), not on the wire.

- `creek.classify.entry` and `creek.upload` now decide their privacy gate
  inside the vault content-mutation lock, finishing the sweep #930 started
  for `creek.compile` (refs #2068, #2069, #930). `classify.entry` used to
  gate on one walk of `01-Fragments` and serve the record from a second,
  with no lock across either, so a `creek classify` re-tier between them
  could be answered as the old tier beside the new classification; it now
  gates and answers from one exhaustive snapshot taken under the lock (an id
  on several files still gates on the strictest). `upload` used to run its
  #970 overwrite gate with no lock held, so a concurrent escalation could
  land between admission and the overwrite; it now holds the lock once from
  that gate through staging, ingest and the success audit. Contention past
  the lock's bound answers the content-free `vault content mutation busy`
  refusal on both tools — unaudited and with nothing staged on `upload`,
  where only a timeout acquiring the lock is reported that way — and
  `POST /v1/uploads` maps it by exact equality to `503
  temporarily_unavailable` instead of `500 internal_error`.
  **Operator-visible:** both tools may now create the zero-byte
  `00-Creek-Meta/locks/content-mutations.lock`, and either can wait up to the
  lock's 10-second bound behind another content writer (a large upload or OCR
  run likewise makes other writers wait). No contract version change: `503`
  is already published on every route and the busy reason is a free-text
  `reason` value, as in #2066.

- `creek.link` and `creek.report unnamed` now answer an embedding model that
  cannot load with the fixed, content-free refusal `embedding model
  unavailable` instead of raising (refs #2065). `EmbeddingLinker.load_model`'s
  error message names the configured model, the cache directory and the
  loader's own error, and FastMCP 1.x served that `str(exc)` to MCP clients as
  an `isError` result on the `embeddings` (the default), `eddies` and
  `threads` stages and on `unnamed`. Both tools log the exception type with
  the traceback on their own module logger, and write no audit entry and no
  partial artefact. The reason constant `EMBEDDING_MODEL_UNAVAILABLE_REASON`
  lives beside the exception in `creek.link.embeddings`, and
  `pipeline_refusal_code` maps it by exact equality to `503 unavailable`, so
  `POST /v1/links` keeps #2060's answer; the adapter now logs one
  code-and-`request_id` record per tool refusal. **Operator-visible:** a
  durable `embeddings` link job that fails this way records
  `failure_reason: "refused: embedding model unavailable"` where it used to
  record `"exception: EmbeddingModelUnavailableError"`; the public job body
  is unchanged (`failed`, `result: null`, `failure_code: null`). `paradox`
  and `synchronicity` are cache-only and never load the model.

- The synchronous methods of `POST /v1/classifications` (`rules`) and
  `POST /v1/links` (`temporal`, `eddies`, `threads`) now answer vault
  content-lock contention with `503 temporarily_unavailable` instead of
  `500 internal_error` (refs #2066). The durable `llm` and `embeddings` jobs
  are unchanged: a job that meets contention after its `202` still reads
  `failed` with a null `failure_code`. Both tools already refused a timed-out
  lock with the fixed `vault content mutation busy` reason, but
  `pipeline_refusal_code` fell through to `internal_error`. It now matches
  that constant by exact equality — the same disposition and envelope
  `PUT /v1/journal-entries` gives its own busy refusal — and keeps the
  fail-closed fall-through for every other reason. No contract bump: `503`
  is already published on every operation, and the DAST allowance list is
  unchanged.

- `POST /v1/links` now refuses `eddies` and `threads` with the static
  `503 unavailable` instead of `500 internal_error` when the local embedding
  model cannot load (refs #2060). The shipped image installs no `embeddings`
  extra, so on any vault with uncached fragments the lazy
  `sentence_transformers` import failed inside `EmbeddingLinker.load_model`
  and the typed `EmbeddingModelUnavailableError` (and its
  `EmbeddingRefusedError` subclass) escaped to the error boundary. The route
  now catches it in the HTTP adapter and logs the type name and `request_id`,
  with the model name, cache path and underlying error carried only by the
  traceback in the operator log. `unavailable`, not `temporarily_unavailable`,
  because only operator action clears it. No contract bump: `503` is already
  published for the operation. `docs/api.md`, the `link_embedder` docstring
  and the DAST 503 allowance list move with it.

- `creek.compile` over MCP walks `01-Fragments` once and decides
  admission inside the content-mutation lock (#930). The wrapper used to
  survey the vault for its source-tier gate, outside the lock, and the
  engine then walked it again to load what it compiled: twice the pre-LLM
  I/O, and a window in which `creek classify` could raise a tier the gate
  had already admitted, so the call was compiled under a stale admission.
  `compile_to_vault` now takes an optional keyword-only `admit_sources`
  hook (`SourceAdmission`), evaluated on the whole-corpus `AncestorIndex`
  from its single walk, before the missing-id error, the LLM factory and
  any write; a refusal raises the content-free
  `SourceAdmissionRefusedError`, which the MCP tool audits and answers with
  the unchanged above-ceiling reason. The CLI passes no hook and is
  unchanged. `privacy_filter.ancestry_tiers`, whose only production caller
  was the old gate, is removed, and the compile loader tests membership
  against a set instead of a list. A refused compile now creates the
  zero-byte content-mutation lock file, and under lock contention a
  would-be refusal returns the unaudited busy refusal.

- A writer's refused provider key is now reported as refused, not as a wait
  (contract 0.28.0, ADR-0015). When the vendor answered a writer's
  request-scoped key `401`/`403` on `POST /v1/reflections` or
  `POST /v1/letters/{external_id}`, both routes caught the typed
  `RequestKeyRejectedError` as a plain `RuntimeError` and served
  `503 temporarily_unavailable`. The consumer then told the writer to try
  again, which can never clear a rejected key. Both routes now serve the new
  closed code `request_key_rejected` at `424 Failed Dependency`, disposition
  `terminal`, with one constant message about the key. A caller declaring a
  minor below 0.28 is still served the `503` it was served before,
  byte-identical but for the correlation id, through the shared
  `served_error_code` and `REQUEST_KEY_REJECTED_SINCE_MINOR`. The operator's
  own refused key is unchanged. `0.27` stays served. The bundle
  (`retry-policy.json`, the `ErrorEnvelope` schema, the manifest), the OpenAPI
  golden, both contract ADRs, ADR-0015 and `docs/api.md` move with it.

- Docs: three records say what is true now. Both Adepthood contract ADRs record
  the owner's ruling of 2026-08-21 that `F1..F10`, the APTITUDE Stages, the
  Aspects of Wholeness and the Modes are one set of ten positions, joined on
  colour, and keep the old ruling as marked history (#1094). ADR-0016 and
  `docs/pool-measurement-pin.md` say that the shared-pool decision has been in
  force since 2026-10-21 (#1903). The pages that still said a fragment with no
  `privacy_tier` counts as `intimate` say `personal` (#2618). No behaviour
  changes.
- Docs: every other place that names the privacy level of a note with none now names
  the right one. A fragment counts as `personal` and any other page as `intimate`
  (ADR-0021). `docs/emergence.md`, `mcp.md`, `generation.md`, `writing-desk.md`,
  `bench.md` and the docstrings beside the code said that a fragment counts as
  `intimate`. The HTTP contract record no longer names an old version as the current
  one (#2638). No behaviour changes.
- Docs: the fleet-alert receiver is described as it is now. The
  `pool_admin_key` module docstring and `docs/pool-measurement-pin.md` said
  adepthood's receiver "admits six kinds and not even `pool_credential_orphan`"
  and that a `400` from it fails the scheduler and takes the Machine unhealthy.
  Since adepthood#3646 the receiver admits every `AlertKind` member (17 today),
  and since R2-4 (#1999) a refused delivery is retained and retried by
  `AlertRelay` while routing keeps running and new activations are refused.
  The admin-key alerts still wait on #1896's fleet-report pass, and nothing
  else. The pages, `pilot_bootstrap`'s matching note and the pilot runbook's
  deploy-order paragraph now state the standing rule: a new alert kind ships
  to adepthood's receiver first, then to Creek. Docs and docstrings only; no
  behaviour change.

- Vault-side pool and spend alerts now reach the operator (#2049). A managed
  vault's pool outcome alerts (`pool_attestation_failed`,
  `pool_credential_rejected`, `pool_admission_refused`,
  `pool_vendor_rate_limited`, `pool_quota_exhausted`) and its spend alert
  (`monthly_budget_departure`) used to go only to the vault's own log. Each is
  now owed in a closed, counts-only outbox on the vault volume
  (`creek/vault_alerts.py`). The vault serves that outbox on a private
  listener, port 8824 on its 6PN address only, behind the same replay-state
  and bearer guards as a replayed request. The edge cannot reach it. After
  each report pass, the pilot's scheduler reads every running vault's
  outbox (`creek_mcp/provisioning/vault_alert_pull.py`). It hands new counts
  to the existing `AlertRelay` and `HttpFleetAlertSink`, records a durable
  per-epoch mark, and only then acknowledges the vault. Each alert is
  therefore delivered once and lost neither by a vault restart nor by a lost
  acknowledgement. An unreachable or stopped vault keeps its alerts owed, and
  `creek-provisioning-fleet report` lists them as `vault_alerts_owed`. An owed
  vault alert does not refuse new activations; R2-4 still applies when the
  delivery channel fails. The relay now also persists alerts collected while
  it backs off, so they survive a restart. The design is a pull, recorded as
  an ADR-0013 amendment, and the runbook names the recipient and the action
  for each kind. The spend meter from #2048 (#2007) owes its EUR 5 alert with
  one call, `owe_vault_alert(SPEND_ALERT_KIND)`, placed in
  `PoolSpendMeter.record` after the once-a-month latch. A second crossing in
  the same month owes nothing more. An outbox write failure is logged and
  never fails the metered call.

- One unpriced model no longer silences the €5 pool spend alert for the rest
  of the month (#2052). The price table used to price a vendor's month all or
  nothing, so a single counted model with no pinned price, or with no price for
  a direction it was counted in, hid every other model's spend as
  `price-unpinned`. Pricing is now per model. A pinned vendor whose counted
  models are only partly priced reports the new state `price-partial`. The
  priced models' spend appears as `spend_lower_bound`, never as `spend`,
  together with `unpriced_models` (a count) and `unpriced_model_ids`. The
  `monthly_budget_departure` alert fires once when that lower bound alone
  reaches `monthly_cap x alert_fraction`, since unpriced tokens can only add to
  the bill. It carries `price_state: "price-partial"`, the lower bound and the
  unpriced ids, and the month's existing latch still limits it to one alert.
  A content-free `price_partial` status record names the unpriced model ids
  once per process for each new set, and `--check pool` prints them on the
  spend line, so the operator knows which model to pin. Fully priced and fully
  unpinned months keep their earlier states, lines and records unchanged.
- ADR-0015 amendment (2026-11-01, adepthood#3578, owner decision R1-1): for an
  account that has not enrolled in user-held keys, a writer's request key may
  now come from adepthood's encrypted store. Adepthood's background
  classification submits (retries, queued successors, restart recovery) send
  the same `X-Creek-Provider` / `X-Creek-Provider-Key` headers to the same
  `POST /v1/classifications`, gated by `request_key_providers` as before.
  Creek's custody is unchanged: it holds the key for one request and keeps
  nothing. A job reclaimed after a restart still has no key. It lands `failed`
  with no `failure_code`, and is re-keyed only by adepthood re-admitting it.
  The new test
  `test_a_keyed_job_lost_to_a_restart_keeps_no_key_and_is_readmitted_keyed`
  pins this. No runtime code changed.
- `bench eval --corpus-vault PATH` adds an owner-run real-voice check (refs
  #1875). The owner can rank candidate models against a bounded sample of his
  own vault, on his own machine, instead of the synthetic corpus. Only `open`
  and `personal` fragments that are voice-proxy eligible and have a positive
  `voice_weight` are admitted. The tier is read by the shared fail-closed
  `raw_privacy_tier`, so INTIMATE, untiered, unknown and AI-authored fragments
  never reach a prompt. The sample is seeded and capped at 20 fragments, 300
  words each and 4,000 words in total, and appears in the prompt under opaque
  `entry-NNNN` aliases. The command refuses to run under `CI`, without
  `--mode live`, without `--i-own-this-vault`, with `--judge routed`, against
  a path that is not a Creek vault, or when `--review-out` or `--unblind-out`
  is missing or already exists. All of these are checked before the vault is
  read or a provider is built. In this mode the `--out` ranking is
  content-free: no prompt, fragment text, fragment id or candidate text. The
  candidate texts go to a `0600` blinded review file, and the label-to-model
  key goes to a separate `0600` file. The live source now resolves through the
  router at the corpus's real tier rather than a hard-coded `open`. All tests
  use synthetic vault fixtures. The Privatemode proxy steps in
  `docs/bench.md` are still a marked placeholder.

- Meter the shared pool's spend locally and alert at EUR 5, half the pilot
  key's EUR 10 monthly cap (R4-1, R4-2, #2007; owner decision 2026-11-01:
  local metering, not vendor-API polling). Every generation and embeddings
  call through `pool_boundary` is handed to the new vendor-neutral
  `creek/classify/llm/pool_meter.py`, which books the OpenAI-compatible
  `usage` counts to the vendor the Machine names and the model the request
  named. An answer without usable counts is estimated as a byte upper bound
  and flagged; a dial that sent its body but got no answer is counted the same
  way; a vendor refusal is not counted. The month-to-date ledger lives on the
  vault's own volume (`00-Creek-Meta/pool/spend-ledger.json`). It is
  content-free, durable across restarts, kept per UTC calendar month, and
  never silently reset to zero. Prices are pinned configuration, not code:
  `creek/classify/llm/pool_prices.json` (schema and validation in
  `pool_prices.py`, a new vendor is a new entry). It ships with Privatemode
  marked `operator_must_fill`, because no price was invented, so until an
  operator pins prices the meter reports tokens only with the state
  `price-unpinned` and raises no alert. Once prices are pinned, the first call
  reaching `monthly_cap x alert_fraction` (defaults 10.00 and 0.5) writes one
  `creek.pool` record naming the existing `monthly_budget_departure` kind with
  `component: "pool"`. That happens once per month per vault, and the alert
  re-arms on rollover. Both serving runtimes install the meter, and
  `python -m creek_mcp.container_health --check pool` now prints a `pool-spend`
  line per vendor after its state line, with its exit code unchanged. Runbook:
  `docs/pool-measurement-pin.md`, "Spend metering and the €5 alert".
- The edge router's client to each user's vault now ignores ambient proxy
  settings (#2045). It carries journal content over Fly's private network, but
  it was built without `trust_env=False`, so an inherited `HTTPS_PROXY`,
  `HTTP_PROXY` or `ALL_PROXY` would have routed that content through the
  proxy. The client is now built by `routing_cli.private_vault_client`, which
  sets `trust_env=False` and trusts only the explicit private CA. A dial-spy
  test sets every proxy variable to a fake host and shows the router still
  dials only the vault's `.internal` name or 6PN address. #2044's structural
  proxy-free rule now covers the builder. A second rule keeps the builder the
  only place in `routing_cli.py` that builds this client. The client keeps its
  pinned private CA rather than `local_boundary.environment_ca_trust`, which
  would trust `SSL_CERT_FILE` or certifi instead. The sweep found no other
  client under `creek_mcp/provisioning/` or `creek_mcp/httpapi/` that carries
  user content: the Fly Machines API, handoff callback and fleet-alert clients
  carry credentials or metadata only.
- **Creek starts Privatemode's connector the way it now has to be started.** Since
  v1.65 the proxy needs `--api-key` and reads no environment variable for it, so
  Creek's launch would have failed. It now gets the path of its key file, which
  belongs to the proxy's own user, listens on `127.0.0.1` only (its default is every
  address), uses its own key for requests that carry none, and logs manifests in a
  folder of its own. Not tried against the real proxy yet: that needs a key.
  `docs/bench.md` has the new command (#2041, #1896).
- Pool sidecar egress pins are case-insensitive and detect IP literals
  properly (#2042). `PoolSidecarPolicy` now lowercases the egress host instead
  of refusing `Api.Example:443` with a confusing error. `valid_egress` now uses
  `ipaddress.ip_address`, plus `socket.inet_aton` for legacy shorthand such as
  `127.1` or `1.0x1`, to detect IP literals, instead of checking for an
  all-digit last label. A hostname such as `pool.vendor.2049` is accepted, and
  IPv4 and IPv6 literals are still refused. `1.0x1:443` was accepted before
  this change and is refused now.

- **pyarrow moves from 24 to 26, and the embeddings cache is type-checked for the
  first time.** pyarrow ships no types of its own any more, so `pyarrow-stubs` joins
  the `dev` extra, held to the same major. pyarrow 24 only claimed to have types:
  nearly every call was `Any`. A cache written by 24 loads and purges as before. 25
  also began reading ahead by default, which would have loaded every vector at once in
  a link pass, so Creek turns that off. A cache whose `embedding` column holds no
  lists is now recomputed like any other malformed cache, not a crash (#1594).
- Ship `numpy` and `pyarrow` in the managed vault image so the pool-route bulk
  link pass behind `POST /v1/links` can compute resonances and persist
  `00-Creek-Meta/embeddings.parquet` (#1904). Their pins (unchanged:
  `numpy>=2.4.6,<2.5.0`, `pyarrow>=24.0.0,<25.0.0`) move from the
  `embeddings` extra into a new `embeddings-cache` extra, which `embeddings`
  and `all` pull in, so self-hosted installs resolve exactly as before; the
  root `Dockerfile` installs `embeddings-cache` and still no local model. The
  image contract test now walks `uv.lock` from the image's extras and fails if
  `sentence-transformers`, `torch` or `transformers` is reachable or if
  `numpy`/`pyarrow` is not. The bulk pass also checks for both modules before
  embedding anything: previously, without pyarrow, it embedded every cache miss
  through the pool and then died in the cache writer, discarding vectors it had
  paid for; now it raises a `ModuleNotFoundError` naming the extra and spends
  nothing. Estimated image growth: about 210 MB installed (about 65 MB of
  wheels). ADR-0018 carries an amendment.
- Stop labelling unattested pool answers as attested, and stop letting the
  environment choose where an enclave prompt goes (#2040, #1933).
  `pool:attested:<vendor>` is now derived from the attestation path, never
  from the `CREEK_POOL_VENDOR` name: `pool_boundary.attested_pool_vendor`
  returns a vendor only in #1896's sidecar mode, the one mode in which every
  content dial (generation and each embeddings batch) is preceded by the
  sidecar's attestation report and refused, sending nothing, when it is off
  the pin. Any other name, near-misses of `privatemode` included, earns no
  `attested`. A **managed** vault naming any other vendor is
  refused before any socket opens — listing, generation and embeddings alike —
  because ADR-0016 admits only the Creek-run pool (`pool:creek`) or the
  *attested* O5 pool there, and ADR-0018 item 5 sends no embedding by an
  unattested route. A **self-hosted** vault keeps its operator's destination
  and serves the answer with `inference_source` omitted, which contract 0.19
  already allows; no wire value changes, so no contract minor moves and
  adepthood (which parses and ignores the field) needs no change. Separately,
  the attested enclave's two dials (`_fetch_attestation_quote`,
  `call_enclave`) now build their `httpx` client with `trust_env=False`, so
  `HTTPS_PROXY` / `ALL_PROXY` can no longer redirect them; CA trust from
  `SSL_CERT_FILE` / `SSL_CERT_DIR` is kept through the shared
  `local_boundary.environment_ca_trust` (renamed from `_ollama_verify`). A
  socket-spy test with the proxy variables set to a fake host proves the dial
  still records only the enclave host, and a structural test holds both
  enclave dials to the boundary's proxy-free rule.
- Build the vault side of the attesting Privatemode pool (#1896, ADR-0016 O5).
  Not live yet: no fleet policy enables it until the owner finishes the steps
  in `docs/pool-measurement-pin.md` section 4a. With
  `CREEK_POOL_VENDOR=privatemode` the vault dials only a loopback sidecar (and
  refuses any other `CREEK_POOL_URL`, `localhost` included). Before every
  content dial it validates the closed request shape (content-free 4xx reasons
  for `intimate` or unknown tiers, a client-chosen model, sampling, cache and
  adapter fields, unknown fields, a prompt over 4,096 tokens, a body over
  1 MiB, and a `deadline_ms` over 12,000). It then applies its own admission
  (2 in flight, 60 an hour by default via `CREEK_POOL_RATE_PER_HOUR`, refused
  at once as `rate_limited`) and requires the sidecar's attestation report at
  `/creek/v1/attestation` to match the Machine's pin (signing identity,
  minimum version, one or two measurements, a transparency-log entry, an
  attested channel and the single egress). Anything else sends nothing. The
  closed shape is translated to an OpenAI-compatible chat completion with no
  cache-control or sampling field. A vendor 401/403 is a refusal; a 429
  `insufficient_quota` is non-transient and answers `temporarily_unavailable`;
  any other 429 is `rate_limited`. Pool embeddings (#1904, ADR-0018) are gated
  the same way: every grounding batch re-reads the report before it is sent
  and goes out as `model` and `input` only. On the control-plane side, the new
  `FlyProviderPolicy.pool_sidecar` (`PoolSidecarPolicy`) holds the
  operator-filled pin. The vendor image is accepted in digest form only, the
  policy requires the replay runtime, and the pin reaches the Machine `env` of
  every pool-bundle activation, so `_verify_machine` refuses a Machine without
  the sidecar or with a different pin and the converge batch can roll vaults
  onto it. The replay bootstrap starts the proxy only when its binary hash
  matches the pin, as uid `10002`, with the key in its environment, never in
  its argv. In this mode it keeps the key file root-only, so the vault user
  has no read access to it. `--check pool` gains `pool-attestation-failed`
  (exit 34), and the identity listing in sidecar mode is the verified report.
  Five alert kinds are registered for adepthood's `_FleetAlertKind` and named
  in the content-free `creek.pool` records: `pool_attestation_failed`,
  `pool_credential_rejected`, `pool_admission_refused`,
  `pool_vendor_rate_limited` and `pool_quota_exhausted`. No delivery path
  sends them yet. That the attestation report is true is vendor-asserted:
  condition (f) is waived, not verified. T4 and T24 are not applicable under
  O5.

- Publish `GET /v1/export`, the owner's paged export of their own vault-held
  content (contract `0.27.0`, #2033; the Creek half of adepthood#3579). It
  returns every staged upload and attachment as its original bytes (with a
  SHA-256) and every fragment under `01-Fragments`, `09-Reference` and
  `11-Other-Authors` verbatim, with its tier, primary frequency, phase, source
  platform and originating document. It is the one `/v1` read that is not
  ceiling-governed — `intimate` content crosses, under the new closed enum
  `ExportTier` — so it is served only to the vault's sole configured consumer
  (what a managed vault mounts); any other configuration is
  `403 privacy_refused` before the vault is read. Pages hold at most 200 items
  (default 50) and 10 MiB of raw content, a larger item is listed with
  `content_included: false`, and the `d-`/`f-<sha256>` cursor is
  restart-stable and names no file. An absent or unlistable vault is
  `503 unavailable`, never a short `200`; the route logs nothing and audits
  each page as a content-free `creek.export` entry. `TierModel`'s
  `intimate_never_egresses` description now states its scope and this one
  exception. `0.26` and every earlier minor stay served without seeing the
  route.
- Ground managed-vault reflections through the attested pool's embedding
  model (#1904, ADR-0016 Q2 option (i), owner decision R4-4; recorded as
  ADR-0018, which amends ADR-0004 for managed vaults only). A managed vault
  whose request carries no writer's key and whose generation resolves to the
  pool now embeds the query and up to 256 live cache misses — and the bulk
  pass behind `POST /v1/links` — through the new
  `pool_boundary.pool_embed` (`/v1/embeddings`), and nowhere else. Each
  fragment's own tier goes to the router's new `refuses_off_device`
  chokepoint before any request is built, so INTIMATE and untiered text is
  never sent; batches are at most 256 texts and 1 MiB, the pool's identity
  listing is checked before any text leaves, and an answer naming another
  model or dimensionality is discarded. The model-package manifest gains an
  optional `embedding` pin (model, dimensionality, similarity threshold,
  identity digest), and every parquet row now records its vector space
  (`route`, `dimensions`, `similarity_threshold`), so a space change
  re-embeds instead of comparing vectors across spaces; parquets written
  before this read as local. With no attested embedding model pinned, a
  pool-routed reflection is answered ungrounded with nothing sent.
  Self-hosted vaults and writer's-key requests are unchanged.
- Cap every pool answer (#1906): generation and the identity listing at
  1 MiB, an embeddings batch at 8 MiB, read incrementally and refused one
  byte over with the new `PoolResponseTooLargeError`, which is distinct from
  an unreachable pool and from an undecodable answer.
- Never strand a rolled-away pool credential (#1918, #1917). `roll_pool_bundle`
  now records the replaced vendor credential as a pending revocation in the
  same atomic, durable write that stores the new bundle (it used a plain
  `write_bytes` before), and clears it only once the vendor confirms it dead.
  A vendor 5xx or a crash between the write and the revoke leaves the old key
  owed and reachable instead of overwritten: `revoke` drains every owed key
  before the current one and writes no tombstone while any is unconfirmed,
  the new `retry_pending_revocations` retries them, and a roll retries any
  outstanding one before it mints again. The revoke stays fatal. Every roll
  now revokes the credential it replaced: `PoolBundleIssuer.issue` is
  documented to always mint, its `revoke` to be idempotent, and an issuer
  that hands back the old credential is refused before anything is written,
  replacing an unreachable `if rolled.credential != previous.credential`
  branch. `FleetReconciler` takes an optional listing-only
  `PendingRevocationSource` (both secret managers implement
  `pending_pool_revocations`) and reports each owed key as the new
  `pending_revocation` divergence, alerting `pool_credential_orphan` once it
  is `stuck_deletion_seconds` old; it also reports more vendor-listed
  credentials under one live allocation than one plus its owed keys as
  `duplicate_resource`. Reports and alerts carry allocation ids, ages and
  counts only, never a key value.

- Give existing managed-vault Machines an upgrade path (#1869, owner decision
  R2-1). A new vault image or runtime config no longer strands every older
  vault. `--converge-vault-machines` on the worker and the pilot is an
  operator-run batch: a dry run by default that lists each allocation's
  drifted field names; `--converge-apply` updates at most `--converge-limit`
  (default 1) stopped Machines per run. Each update writes a write-ahead,
  owner-only `--converge-journal` entry (secret file values as digests only),
  then verifies the Machine exactly and proves readiness. The batch halts at
  the first failure, a re-run resumes safely, and `--converge-rollback`
  restores the recorded prior config. A Machine is converged only when its
  identity is exact (name, region, metadata, root filesystem, the single
  mount on its own volume, an immutable image, and secret files its record
  reproduces) and only policy-owned fields differ. Records are read through
  the read-only reader, so no credential is ever rotated; the volume is never
  touched. Routing still never mutates: a stale Machine with an exact
  identity is now refused retryably (`provider_unavailable`) instead of
  rejected, and identity drift stays `provider_rejected`. A provisioning
  retry converges its own never-handed-off stopped Machine in place. New
  `ProvisioningStore.list_routable_allocations()` and
  `creek_mcp.provisioning.vault_converge`.
- Free the admission slot of a failed create (#2019, owner decision R2-3).
  Reconcile now reports every failed create that still owns provider
  resources as `incomplete_create` (a handoff failure after `provision()`
  left its Machine invisible before), and `ProvisioningStore.retry` and
  `requeue_failed_create` take a required `admission` policy and re-admit a
  failed create inside the SQLite write fence, refusing with
  `ActivationAdmissionError` and writing nothing at the cap, under
  `--disable-new-activations`, or behind a closed R2-4 runtime gate.
  `POST /control/v1/jobs/{id}/retry` maps that refusal to
  `503 activation_unavailable`. With both in place, `failed` +
  `operation='create'` leaves the admission count. The pilot's scheduled
  reconcile receives the control plane's policy through the new
  `cli.admission_policy`; the standalone fleet CLI has none, so it reports a
  recoverable failed create but no longer resumes it.
- Degrade instead of exiting when Fly refuses the pilot's credential (#1866,
  extending owner decision R2-4). A `401` or `403` from the Fly Machines API
  now sets `ProviderError.authentication_failed`, raises
  `ProviderAuthenticationError` (a `ReconcileUnavailableError` subclass) from
  the fleet reconciler, and makes `creek-provisioning-fleet` exit `4` with
  `{"error": "provider_authentication_failed"}`. The supervised pilot no
  longer stops on it: `ProviderAuthState` sets `provider_auth_failed`, which
  refuses new activations beside the R2-4 alert gate, pauses worker claims so
  no create or deletion runs against an unverified provider, and keeps
  `/__fly/health` at `503`, while the edge keeps answering `/v1/*` with the
  existing fast `503 temporarily_unavailable`. Entering the state collects
  one new `provider_credential_rejected` alert through the R2-4 relay; the
  next successful report clears it. Other provider failures (exit `1`) still
  fail the scheduler. Adepthood's receiver must admit the new kind before
  this build is deployed. Runbook §3 is amended.

- Price the bench's pilot volume at the release ceiling (ADR-0017, owner
  decision R2-3): `PILOT_REFLECTIONS_PER_MONTH` is now 300 (15 live
  allocations at the default allowance of 20), up from ADR-0016's 100.

- Carry out owner decision R2-4 (#1999): when the fleet alert channel fails,
  keep routing, retry alerts, refuse new activations. An `AlertDeliveryError`
  no longer escapes the pilot scheduler or trips the supervisor's shared stop,
  so the edge, worker and scheduler keep running and the Machine stays
  healthy. The new `AlertRelay` keeps the undelivered alert-kind counts,
  durably, and re-sends them with capped doubling backoff (one, two, then four
  fleet intervals). While an alert is owed, an `AdmissionGate` consulted
  beside the static admission policy refuses new activations with the
  existing `503 activation_unavailable`, and the first delivery that succeeds
  reopens it. Each failed delivery bumps the SQLite counter
  `alert_delivery_failed` and writes one content-free `ERROR` log line; the
  gap's start, failure count and owed kinds live in
  `provisioning_alert_delivery_gaps` and `provisioning_pending_alerts`, so a
  restart keeps admission closed. Provider failure (exit `1`) and stale
  reports still fail health.

- Check agent-token revocation on every call (#2005, owner decision R3-2).
  `JwtAgentTokenVerifier` asks Adepthood's
  `/internal/vault-provisioning/agent-token-status` (adepthood#3630) with the
  token's verified `sub`, `client_id` and `iat` after every offline rule passes
  and before any tool is listed, dispatched or replayed. `active` answers are
  cached for `REVOCATION_CACHE_SECONDS = 30`, `revoked` until the token expires,
  per `(sub, client_id, iat)` and bounded to 4096 entries. Any other outcome
  (401, 400, 429, 5xx, timeout, malformed body) fails closed. Off by default:
  `CREEK_MCP_AGENT_TOKEN_STATUS_URL` + `CREEK_MCP_AGENT_TOKEN_STATUS_BEARER_FILE`
  on a vault, `--oauth-agent-token-status-url` +
  `--oauth-agent-token-status-bearer-file` on the edge router; without them
  startup warns that revocation is not enforced.

- Bound the managed-vault fleet to owner decision R2-3 (#1998): cap 15
  vaults, alert at USD 60/month. The admission count now uses reconcile's
  live predicate, so `deleting`, failed-delete and `deleted` jobs free their
  slot; `pending`, `provisioning`, `awaiting_key_ceremony`, `ready` and a
  `failed` create still count, because a post-provision handoff failure keeps
  its Machine running and `retry` re-enters `pending` without an admission
  check. `creek-managed-vault-pilot --maximum-live-allocations` defaults to 15
  and refuses zero, negative and above-release values. The Fly pilot deploy
  helper requires `max_spend_usd_cents == 6000`, pilot evidence records the
  same figures, and the runbook's policy file uses `monthly_budget = 60.00`.

- Harden request-scoped BYOK (#1877, ADR-0015), contract `0.26.0`. A writer's
  key is sent only to the vendor's own API host: `ANTHROPIC_BASE_URL`,
  `OPENAI_BASE_URL`, `OPENAI_ORG_ID`, `OPENAI_PROJECT_ID` and both SDKs'
  `*_CUSTOM_HEADERS` no longer apply to it. A `401`/`403` on that key is a
  typed `RequestKeyRejectedError` the classification retry loop never
  retries; the pass stops dispatching, `creek.classify` refuses, and the
  `/v1` job ends `failed` with `failure_code: "request_key_rejected"`
  (omitted below `0.26`). Re-atomization re-resolves the classifier from the
  fragment's final tier, so a fragment raised to INTIMATE is never split
  through the cloud classifier.

- Keep cached voice-skill exemplars out of `creek.author` inference (#1986).
  The voice call's routing tier and admission ceiling come from the evidence,
  but the static prompt used to inline cached phase/register skills verbatim,
  so an `open` caller's request could carry exemplar titles, ids and passages
  harvested under a wider ceiling. Author prompts now use the same source-free
  projection as `creek.revoice`: native caches are reconstructed as canonical
  signatures, stale or malformed caches are withheld, and custom style stops at
  any exemplar boundary. Withheld or reduced skills are logged by name only.

- Publish allocation-specific `agent_mcp` metadata at contract `0.24.0`
  (adepthood#3545). Authenticated capability discovery names the actual mounted
  OAuth MCP resource and issuer, or null for an allocation that cannot serve
  agents. Managed private TLS remains unavailable even with OAuth settings;
  Fly replay advertises its routed endpoint. Earlier declared minors omit the
  field, and unversioned discovery sees it while content calls can retain their
  existing pin. No credentials or corpus content enter the metadata.

- Add `creek.revoice` at contract `0.23.0` (#1981). It rewrites caller-supplied
  text through the owner's voice skills with an explicit meaning-preservation
  prompt, routes by the declared ceiling through the existing model factory,
  and requires `vault:desk`. It retrieves no fragments and saves no draft.
  Native cached skills are projected onto exemplar-free signatures before
  inference, and local Ollama retains the care and voice prompt prefix.
  Only input/output character counts enter the audit chain. Detached results
  are readable through `creek.jobs.read` for ten minutes in bounded memory,
  bound to the initiating agent and an adequate ceiling; restart/expiry/eviction
  return unavailable. The `/v1` surface is unchanged and `0.22` remains served.

- Attribute OAuth agents by the RFC 9068 `client_id` claim (#1976), preserving
  the verified `sub` separately for managed-vault routing and its subject pin.
  The activity card can join each audit consumer directly to Adepthood's
  `agent_grant.client_id`, including CIMD URLs. Require a non-blank client id
  within the existing one-line, 256-character activity bound; missing or invalid
  means refused with no subject fallback. Static consumers, scope grants and
  the `0.22.0` wire schema are unchanged.

- Write `CREEK_MCP_RESOURCE_URL` and `CREEK_MCP_AUTHORIZATION_SERVER` per
  managed allocation (#1974). Given `--oauth-authorization-server` (the
  pilot's `CREEK_PILOT_OAUTH_AUTHORIZATION_SERVER`), the provisioning worker
  stores both values in each new activation's encrypted bundle and the Fly
  driver writes them into the Machine environment on both runtimes, so a
  managed vault's `/mcp` serves Adepthood-authorized agents and its
  protected-resource metadata names its own resource and Adepthood's issuer.
  The resource is the handed-off `/v1` URL with `/v1` replaced by `/mcp`, the
  derivation Adepthood applies (`mcp_resource_url`). Verification stays exact
  per activation: a record without the values — every allocation provisioned
  earlier — verifies only its legacy environment and keeps routing, and
  `--roll-mcp-oauth REQUESTER CONSUMER` moves one stopped legacy Machine across
  (record, then an in-place Machine update). The `sub` pin is unchanged.

- Document connecting an agent to a vault (#1969). `docs/mcp.md` gains an
  "Agents" section for the vault's owner: what the default `vault:read
  vault:desk` profile reaches and never reaches, the address to paste, signing
  in and stopping an agent through Adepthood, the static-token path for a
  self-hosted vault, client timeouts above the long-call deadline, and recipes
  for OpenClaw, Claude Code, ChatGPT and the hosted Claude apps — the first two
  run once by hand on 2026-10-24 — plus a client-support matrix with a source
  and date for every row. The Adepthood contract record gains "Agents over
  `/mcp`" (managed-vault `/mcp`, RFC 9728 metadata, grant names,
  `creek.jobs.read`, per-person attribution) and a documentation change-log
  row. No code or contract version moves.

- Publish `GET /v1/agent-activity` at contract `0.22.0` (#1968): a content-free
  projection of the MCP audit chain so a vault's owner can see what each
  connected agent asked for and when. Rows are `{consumer, tool, at, outcome}`,
  newest first, with `outcome` closed at `admitted | refused`; no argument
  summary, fragment id, path, hash or prose crosses, and nothing is hidden by
  consumer (the app's own `adepthood` calls are listed under their stamp).
  `?limit=` defaults to 50 and is clamped to 200, `?since=` is an inclusive
  lower bound, malformed lines are counted in `skipped`, and a detached
  composition's `accepted`/`completed` entries are one call, not three. The log
  is read, never rewritten, and not re-verified per request. The route
  publishes the contract's first query parameters (`RouteSpec.query_model`),
  and the MCP adapter now audits a remote call refused for a ceiling above
  `personal` as `"outcome": "refused"` under the tool name only, so such an
  attempt shows on the card. `0.21` stays served.

- Honour a writer's request-scoped provider key on `/mcp` (#1967, ADR-0015).
  `creek.draft`, `creek.author` and `creek.reflect` read `X-Creek-Provider` and
  `X-Creek-Provider-Key` off the streamable-HTTP request (network transport
  only; stdio never reads headers) through the same parse `/v1` uses, and hand
  the key to the same generation chokepoint, so a managed vault drafts,
  authors and reflects with the writer's own vendor for OPEN and PERSONAL while
  an intimate-derived call is still forced local or refused. A malformed pair is
  refused before dispatch with `/v1`'s fixed `invalid_request` message, audited
  as refused with no argument summary. The key stays in memory for the one call
  — through a detached composition's worker — and never reaches a log, audit
  entry, job record, progress message or file. `creek.handshake` reports
  `request_key_providers` as `GET /v1/capabilities` does; a successful answer
  carries `inference_source`, and a saved draft's frontmatter names it.
  `docs/mcp.md` lists which clients can send the headers.

- Serve the MCP streamable-HTTP server at `/mcp` from the `/v1` process (#1962).
  `create_app()` builds it with `build_server(transport=NETWORK)` and the same
  `ConsumerTokenVerifier` instance as `/v1`, mounted below the access log and
  error boundary and above every `/v1`-only layer (version gate, timeout, body
  cap, bearer and ceiling header gates). The container and Fly vault entry
  points serve it with no new flag; the Fly edge routes the `/mcp` realm to the
  replay router, which replays `/mcp` to the owner's vault. The container
  contract now completes an MCP handshake over TLS.

- Give each remote MCP consumer a per-agent tool profile (#1964). Four grants
  (`vault:read`, `vault:desk`, `vault:journal`, `vault:pipeline`) are decided in
  `creek_mcp/policy.py` beside the tier cap: `admitted_tool` refuses an
  out-of-profile `tools/call` before dispatch with one constant reason, audited
  as `"outcome": "refused"` under the tool name only, and `tools/list` shows
  each caller only its own profile. Purge tools are in no profile. Static
  consumers are gated by a grant suffix in `CREEK_MCP_CONSUMER_TOKENS`
  (`openclaw=<token>@vault:read+vault:desk`); one with no suffix stays ungated,
  keeping its pre-#1964 reach, and is named on stderr at startup. Grants travel
  in the access token's `scopes`, so an OAuth token's `scope` claim feeds the
  same `granted_by_scopes` seam. The default profile for a new agent is
  `vault:read vault:desk`.

- Give the organization pool admin key a declared custody path before any such
  key exists (#1930). `creek_mcp.provisioning.pool_admin_key` fails closed with
  its own content-free verdict codes (40-44, never reusing `--check pool`'s 30):
  `load_pool_admin_key` is the one path to the value and refuses a missing,
  malformed, undated or **expired** key rather than returning a default. The
  value is never logged, echoed, measured or hashed, including on a vendor 401,
  whose response body is never read — `classify_admin_response` takes a status
  code and nothing else.

  The custody path is **declared now and enforced on use**: a rendered pilot
  config defaults to `CREEK_POOL_ADMIN_KEY_IN_USE = "0"`, carries no
  `CREEK_POOL_ADMIN_KEY_B64` entry and requires no admin-key secret, so
  declaring custody cannot make today's keyless pilot undeployable (which would
  have forced an operator to invent the placeholder credential this module
  exists to refuse). Rendering with `--pool-admin-key-expires-at <instant>`
  (optional, new) switches to the in-use regime, which declares the secret and
  makes every refusal binding. The environment-variable form of the secret is
  refused in both regimes.

  **Rollout prerequisite, in-use regime only:** set the `CREEK_POOL_ADMIN_KEY_B64`
  Fly app secret out of band, like the other seven, before deploying a config
  rendered with `--pool-admin-key-expires-at`.

  Three `AlertKind` members are registered, each distinct from
  `pool_credential_orphan`, but **nothing emits them yet**: a near-expiry
  verdict is recorded on stderr at startup and not delivered. Periodic
  re-checking belongs to #1896's fleet-report pass, and adepthood's alert
  receiver enforces its own closed kind list (six kinds today, not including
  `pool_credential_orphan`) that would answer an unknown kind `400` and take
  the Machine unhealthy. The vendor calls themselves also remain #1896's.

- **One cap, one surface: `rate_limited` on the letter route (contract
  0.21.0, #1903 step 6, ADR-0016).** `POST /v1/letters/{external_id}` now
  answers an admission cap with `429 rate_limited` and the advisory
  `Retry-After`, exactly as `POST /v1/reflections` has since 0.19. The cap
  itself did not move and never was per route — both routes resolve the one
  `generation` stage through the same provider chokepoint, so a cap met on one
  is the same budget as a cap met on the other. What was split was the
  reporting: `ProviderRateLimitError` subclasses `RuntimeError`, so the letter
  tool's broad provider-failure catch collapsed a cap into
  `provider_unavailable`, and a writer rate limited on one route was told an
  outage story on the other. Nothing is stored on the refusal path, so a
  capped letter leaves the caller-owned id unwritten and a retry still answers
  `created`. No model, field, status or route is added; the refusal is
  withheld from callers below `0.21`, so every `0.20` letter response stays
  byte-identical and `0.20` remains served — `0.21` rather than `0.20` because
  `0.20` had already shipped for `keyless_inference` (#1938), and reusing a
  published minor to move a route's behaviour is the break the version window
  exists to prevent.

- Managed vaults are now local-only by construction (#1863). Every
  Adepthood-provisioned vault Machine carries `CREEK_MANAGED_VAULT=1`, and a
  managed vault refuses to start while `CREEK_CLOUD_CONSENT` or the legacy
  `CREEK_ANTHROPIC_CONSENT` holds consent. Cloud consent also stays off while
  it serves. Self-connected vaults keep their opt-in unchanged.

- Accept Fly Proxy's semicolon-separated replay source metadata so authenticated
  managed-vault requests reach the runtime. Invalid or mixed delimiters, duplicate
  fields, mismatched state, and missing bearer credentials still fail closed.

- Fix managed-vault requests failing before cold start: production routers now
  read existing encrypted runtime bundles for exact Machine verification, without
  authority to mint or revoke credentials. Missing, revoked, malformed, or
  differently owned bundles still fail closed.

- Confirm Fly app deletion from complete organization inventory and omit absent
  apps from discovered fleet inventory. A timed-out lookup of an already-deleted
  app can no longer strand its deletion receipt or stop the fleet scheduler;
  incomplete, malformed, or unavailable inventory still fails closed.

- Fix Fly replay vault creation by placing the root bootstrap user override in
  `config.processes` alongside its command instead of the unsupported top-level
  `config.user`. Bootstrap admits fresh ext4 volumes with an empty `lost+found`
  without removing recovery data or existing vault contents. Exact verification
  still rejects changed users, commands, or additional processes; the bootstrap
  drops privileges before serving traffic.

- Fix managed-vault teardown when Fly retains a soft-deleted volume such as
  `pending_destroy`. Cleanup now reaches app deletion and verifies its absence;
  retained volume tombstones are neither reused for provisioning nor counted
  as live fleet storage.

- Fix managed-vault Fly volume names to the provider's 30-character grammar
  while preserving deterministic allocation identity. Fleet reconciliation can
  now resume exactly one first-attempt provider-rejected create after proving
  the deterministic app has no Machine or volume; billable residue and repeat
  failures remain terminal and raise the closed `incomplete_create` operator
  alert instead of allowing the scheduled fleet command to exit clean.

- Fix the managed-vault Fly pilot deployment boundary: one supervised control
  Machine now owns the API, durable worker, replay router, and scheduled fleet
  report over one volume; isolated vault networks route through authenticated
  Fly replay with exact Machine drift checks and a 1 MiB replay ceiling. Add a
  strict offline `fly.toml` renderer and authorization-gated `--ha=false`
  deployment verifier without changing the ordinary TLS vault runtime.

### Added

- **Bounded managed-vault Fly pilot controls (#1806).** Provisioning contract
  2.1 adds SQLite-atomic live-allocation admission, a five-allocation production
  default, and a disable-new-activations switch whose refusal writes nothing
  and reaches no provider. `creek-provisioning-router` now composes the real
  encrypted credential verifier, Fly cold-start driver, pinned private CA,
  public TLS boundary, and a short-lived-token route fence. Fleet reports use
  Fly's org-scoped app inventory to find forgotten prefixed resources without a
  hand-maintained file. The pilot runbook gates every billable mutation on
  explicit authorization and covers digest pinning, scheduled alerts/reconcile,
  atomic state backup, SQLite and stopped-volume restore, emergency stop,
  invoice reconciliation, token revocation, and secret-free evidence.

- **Honest provider-managed custody for ordinary Fly vaults (#1808).**
  Provisioning contract 2.0 removes the public key-ceremony endpoints and moves
  a successfully allocated and handed-off ordinary Fly job directly to
  `ready`. Jobs record `custody_mode=provider_managed` and
  `attested_confidential=false`; no passphrase, recovery key, ceremony row, or
  wrapped artifact is created. ADR-0014 makes the actual boundary durable: Fly
  and a sufficiently privileged Creek operator can read mounted bytes, Fly
  supplies unattended restart unlock, provider backup/restore is the only MVP
  recovery mechanism, and INTIMATE remains local. Historical ceremony rows are
  migrated as `wrapped_artifact_only` and their cryptographic vector remains an
  archived compatibility record, not a custody claim.

- **`creek-provisioning-worker` production composition (#1805).** Adds a
  bounded, gracefully draining worker process backed by the durable
  `ProvisioningStore`, the real Fly Machines driver, AES-GCM encrypted
  restart-safe runtime-secret issuance with per-Machine CA-signed TLS, and an
  authenticated one-time HTTPS callback to Adepthood. The same encrypted state
  supplies #1807's read-only, restart-safe routing credential verifier with
  exact requester/consumer ownership and durable revocation. Provider,
  readiness, and callback timeouts and the lease duration are explicit; every
  new claim is fenced by the remaining short-lived Fly token lifetime, and an
  in-flight `401` remains retryable across token replacement and restart so
  partial create or delete resources reconcile without being stranded. Every
  operator-provided credential enters through an owner-only mounted file, while
  all credentials are excluded from logs, exceptions, process arguments,
  environment values, durable rows, and Machine configuration metadata.

- **`creek-provisioning-fleet` — fleet reconciliation, cost telemetry, and
  budget alarms (#1769).** Implements ADR-0013 Decisions 4, 6, and 7 as an
  operator surface without changing the `/control/v1` job contract. A
  reconciler compares the store's live and pending-deletion allocations with
  a bounded provider inventory and reports orphan, missing, duplicate,
  unconfirmed/stuck-deletion, and continuous-running divergences; its only
  repairs are stopping an overrunning Machine and requeueing a retryable
  failed delete. Deletions now leave a content-free receipt (schema v4,
  backfilled for in-flight rows) confirmed inside the lease fence. Every
  rate, budget, duration, and review threshold is injected from a TOML
  policy file; the estimate lists unpriced inputs instead of zeroing them
  and the budget alarm fires at `>=`. `emergency-stop` stops every live
  Machine and destroys nothing.

- **`creek.classify.entry` — read one fragment's persisted classification
  (#874).** A new read-only MCP tool. It takes an `entry_ref` and a
  `privacy_tier_ceiling` and returns exactly eight keys — `status`, `tool`,
  `tier_ceiling`, `entry_ref`, `frequency`, `phase`, `privacy_tier`,
  `classification_method` — every one a non-null string. It **computes
  nothing**: no rule classifier on demand, no LLM, no persisted verdict. It is
  a sibling of `creek.classify` rather than an addition to it, because the pass
  is whole-vault and rewrites frontmatter while this addresses one fragment and
  writes none.

  **Why it is not an inline field on `creek.journal`, which is what the issue
  asked for.** `run_ingest` never runs the frequency/phase classifier — the
  only `creek.classify` symbol the ingest pipeline touches is
  `privacy_pass.escalate` — so an inline field would have returned
  `{frequency: "unclassified", phase: "unclassified", privacy_tier: <the tier
  the caller itself just sent>}` on every call, forever, with every one of its
  tests passing. A constant in disguise.
  `test_a_journal_ingested_fragment_carries_no_classification_on_disk` pins
  that pre-state so the claim stays executable. The sanctioned composition
  needs no journal change at all: journal already returns `fragment_id` as a
  required field, so `journal → fragment_id → creek.classify.entry` is a
  complete round trip.

  **Ingest does not classify, and the tool says so honestly.** A freshly
  written entry reads `frequency: "unclassified"`, `phase: "unclassified"`,
  `classification_method: "none"` until a pass runs; the remedy is the route
  that shipped at contract `0.10.0` — run `creek.classify` or
  `POST /v1/classifications`, then read again. `classification_method` ∈
  `rules | llm | manual | none` is what makes that legible: the provenance
  stamp is written unconditionally by any classify write, so `rules` alongside
  `frequency: "unclassified"` means *a pass ran and could not classify this*,
  while `none` means *no pass has run*. The sentinel is `none` and not
  `unclassified` deliberately — that word is already a frequency, a phase and a
  privacy tier — and the value is **clamped** to the three published methods
  rather than echoed, because raw frontmatter is arbitrary user-controlled
  bytes.

  **Privacy: strictly narrowing.** The tool is `GATED` on the shared
  `read_gate.refuse_above_ceiling` primitive — `creek.state.read`'s shape, not
  `creek.reflect`'s, because an `entry_ref` is caller-*addressed* and singular
  and there is nothing to partially admit. The tier compared is the fragment's
  current **persisted** one, read through the shared `source_tiers` walk, never
  a caller-declared or staged tier. It fails closed twice: a missing
  `privacy_tier` key ranks `intimate` distinctly from an explicit
  `unclassified`, and an id resolving to nothing ranks `intimate` too. The
  resolution walk is exhaustive and sits *below* the gate, so a refused id and
  a not-found id cost the same and the refusal leaks no position through
  timing. Nothing becomes reachable that was not already reachable at strictly
  broader granularity through `creek.state.render`, `creek.wheel` and the
  compiled layer.

  **Contract `0.12.0` → `0.13.0`**, a pure MCP-surface bump of the
  `0.3`/`0.4`/`0.6`/`0.7`/`0.12` kind. No `/v1` route, capability, wire model,
  error code, status or schema moves. `SUPPORTED_CONTRACT_MINORS` **widens** to
  keep `0.12` served — without that one line every client still sending
  `X-Creek-Contract-Version: 0.12` would be refused `incompatible_version`,
  which is the only genuinely breaking change this change could have made.

- **`creek.redact.scan` publishes the escaping-symlink skip count (#1292).**
  The tool's `statistics` object gains a fifth typed key,
  `files_skipped_symlink`: the number of symlinked children the scan declined
  unopened because their target resolves outside the scanned root. #1087 added
  that counter to `ScanSummary` and taught two of the three surfaces that
  render a scan about it — `generate_markdown_summary` and the `creek redact`
  stats table — and missed the third. A consumer was therefore told how many
  files were skipped as binary and by extension and never how many were
  declined for pointing out of the subtree, which is the one skip reason that
  means something tried to aim the scan somewhere it was not pointed.

  **The wire key is unconditional; the markdown row stays conditional on being
  non-zero.** That asymmetry is deliberate: a report line that fires on every
  scan is noise for a human reader, while a typed field whose presence varies
  is a second contract for a machine one.

  A tool's return shape moved, so the contract minor moves with it: **`0.11.0`
  → `0.12.0`**. No `/v1` route, capability, wire model, error code or status
  moves, so `SUPPORTED_CONTRACT_MINORS` **widens** rather than shifting and a
  `0.11` client keeps being served byte-identically on every route it calls.
  Nothing new is disclosed — the counter is a bare integer naming no path, no
  filename and no target; the identical count already reached the identical
  audience through `report_markdown`; and a refusal still carries the canonical
  four keys with no `statistics` block at all.

  The same change adds the guard #1087 lacked: `tests/test_mcp_redact.py`
  now holds a *census* mapping every non-`matches` field of `ScanSummary` to
  `published` or `withheld`, asserted total over the dataclass, so a future
  counter cannot reach — or fail to reach — a consumer without somebody
  recording which it is. `tests/test_adepthood_contract_models.py` gains
  `test_every_minor_below_the_current_one_is_still_served`, which derives the
  whole served range from the running minor instead of restating it by hand;
  the two hand-typed guards beside it had between them stopped covering `0.7`
  four bumps ago.

### Fixed

- **Ollama readiness now requires the configured model, not merely a running
  daemon (#1761).** The availability probe previously treated any successful
  `/api/tags` response as ready, so a healthy Ollama process with only other
  models installed admitted classification, Author Desk and compost work that
  could only fail at generation time. The probe now resolves the configured
  (or provider-default) model and requires it in the returned inventory,
  including Ollama's untagged-to-`:latest` equivalence while keeping explicit
  tags and digests exact.

  Malformed inventories fail closed, and operator diagnostics distinguish an
  unreachable daemon from a reachable daemon missing its configured model.
  Downstream commands retain their existing safe behavior: classification
  reports unavailable, Author Desk renders deterministically, compost
  calibration stays embedding-only, and compost scan refuses an unverified
  canonical write unless the operator explicitly chooses `--no-llm`.

- **`redact --apply` no longer rewrites the vault it walks when `--vault` is
  omitted (#1561).** `run_apply` anchored its never-rewrite set on
  `config.vault_path`, which defaults to `Path()` — the process CWD — while
  `_exclude_audit_artifacts` was never told about `source`, the tree actually
  being walked. Run from a neighbouring directory, `--apply --source <vault>`
  rewrote 3 files instead of 1, including the vault's own
  `00-Creek-Meta/creek_config.yaml` and `Processing-Log/purge-log.json`:
  redaction silently reconfiguring redaction, and mutating legacy records that
  get chain-signed into `purge.jsonl` on next use.

  A second half: `_ApplyAudit` took the same defaulted root, so a destructive
  run against `<vault>` wrote its compliance record into a fabricated
  `<CWD>/00-Creek-Meta/audit/redact.jsonl` while the vault's own trail stayed
  empty. The successor to #1398, #1306, #1337 and #1338.

  The protected set and the audit log now derive from every vault root
  reachable from `--source`. Detection is unchanged: `--scan` and `--review`
  still report matches inside `00-Creek-Meta/`.

- **Untitled intimate saves no longer collide onto one stub file (#1509).**
  `_stub_relpath_for` read the raw `title`, which is `None` for an untitled
  save, so every untitled intimate save in a vault's lifetime targeted the
  single stem `intimate` and climbed `_atomic_create`'s counter ladder —
  `intimate-1.md`, `intimate-2.md`, … — raising at `_MAX_COLLISION_RETRIES`
  on the 1001st save and **losing that save entirely**, because the stub is
  written before the vault note. An untitled save is now addressed by a
  base32 digest of its own body: `intimate-<digest>.md`. The gate is on the
  **slug**, not the raw title, so an all-punctuation title like `"!!!"` —
  non-empty but slugifying to `""` — is body-addressed too rather than
  falling back to the bare stem.

  **On-disk naming change.** Existing stub files are never renamed and
  nothing migrates, so `intimate_body_pointer` values already written into
  vault notes keep resolving and purge's stub sweep still deletes them. Two
  byte-identical untitled bodies still collide and still use the counter, so
  the retry guard stays reachable.

- **The connector guide and the `RemoteSourceConnector` protocol no longer
  describe `route_to_ingestor` as total (#1544).** Since #1526/#1541 it
  refuses a conversation export (`.json`, `.jsonl`, `.ndjson`), a legacy
  binary Office document (`.doc`, `.xls`, `.ppt`) and a non-`.zip` archive
  (`.tar`, `.tgz`, `.gz`, `.bz2`, `.xz`, `.7z`, `.rar`), raising
  `UnsupportedSourceError` rather than filing the whole export as one
  undifferentiated `generic` blob — over the network that surfaces as a `415`
  carrying `ErrorCode.UNSUPPORTED_SOURCE` and the remedy naming
  `creek ingest --type`. `docs/connectors/adding-a-remote-connector.md` and
  `creek/ingest/connectors.py` still taught the pre-#1526 contract, so a
  connector author would have written a caller with no `except` and let one
  refused file abort an entire fetch. Both now name the exception, the
  caller's two responses (skip the item, or surface `exc.guidance`) and the
  reference handler, and the guide's refused-family table is machine-checked
  against the live routing table in both directions by
  `tests/test_connector_docs_drift.py`.

  `.zip` is **not** refused on the upload surface: the archive fork of #1525
  claims it above that gate and unpacks it. `docs/mcp.md` had listed it among
  the extensions `creek.upload` turns away, and now records the carve-out. An
  extension the routing table never names still falls through to `generic` —
  #1526 narrowed the fallback, it did not retire it. No behaviour changed
  here; this records what shipped in #1541.

### Tooling

- **`./scripts/check-all.sh` now matches CI gate-for-gate (GAP-007).**
  Three drifts closed:
  1. **Interrogate** (docstring coverage ≥95%) is now invoked between
     the tryceratops and unit-tests gates via the new
     `scripts/lint-interrogate.sh`. CI already runs it; previously a
     local pass could fail CI on docstring coverage alone.
  2. **Bandit severity** in `scripts/security.sh` switched from
     "all severities" to `-ll` (medium-or-above), matching CI and the
     CLAUDE.md §6.1 policy. The local gate is now no stricter than CI;
     low-severity findings are intentionally not gated. To audit them
     anyway, run `bandit -r creek/` directly.
  3. **`state-budget.sh` removed from `check-all.sh`.** The script
     silently no-ops when `CREEK_VAULT` is unset (its default state
     for most developers), so it had been a fake-pass entry on the
     local gate while CI never invoked it at all. It now ships as a
     standalone opt-in audit; run `./scripts/state-budget.sh --vault
     <path>` against a real vault when you want to check report-size
     budgets.

### Added

- **A per-sheet fragment now records which sheet it came from (#1392).**
  `sheet`, `rows` and `columns` reach the vault file via the writer's existing
  `extra_frontmatter` seam, gated by the explicit
  `PASSTHROUGH_FRONTMATTER_KEYS` allowlist in `creek/ingest/base.py`.
  Post-#1305 a workbook becomes one fragment per sheet, which made the dropped
  sheet name the only structured record of a fragment's origin. Implemented
  without `extra="allow"` (which would let any ingestor typo become permanent
  frontmatter) and without a nullable model field (which `_write_model`'s
  `model_dump(mode="json")` would print as `sheet: null` on every fragment in
  the vault). A fragment whose ingestor emitted no dimensions gains no keys.

### Breaking changes

- **The ingest ledger now hashes the body the vault actually holds, not
  `ParsedFragment.content` (#1393).** `SpreadsheetIngestor.parse` and
  `PresentationIngestor.parse` return `ParsedFragment(content="")` and build
  the real body in `convert_to_markdown`, so every workbook and every deck
  recorded `sha256("")` forever. An edited re-upload compared equal to its own
  predecessor, took the `unchanged` branch, and **the operator's edit was
  silently never written** while the run reported success. All three ledger
  hash sites — the recorded row, the changed/unchanged compare, and the
  `--since`/`--incremental` filter — now route through one `ledger_body_hash()`
  chokepoint, because fixing a subset is worse than fixing none: a ledger
  recording a rendered hash while the filter still hashed `""` would mark
  every workbook permanently changed and rewrite the corpus on every run.

  **No fragment id moves.** Only the argument to `ledger.content_hash`
  changed; every `generate_fragment_id` site is untouched. **Expect exactly
  one run to report `updated` instead of `unchanged`** for each affected
  source unit, as the ledger reconciles to the new convention. Markdown,
  documents and plain-text generic files are byte-identical under both rules
  (their converters are the identity function), so the `--pin-source-ids`
  /#1329 population sees no churn at all. For fenced-generic and image units
  the rewrite is byte-identical content, so classifications and privacy tiers
  are preserved. For spreadsheets and presentations, that one run is where
  previously-lost edits finally land.

- **`creek ingest` now reports `unchanged` in its summary (#1482).** The line
  printed created/updated/tombed/skipped, so a run that wrote fragments could
  print four zeros directly above `Ingested N fragment(s).` — most visibly
  after a `creek purge vault`, where the ledger row still matches but the file
  is gone and the "unchanged" branch recreates it. The counting was always
  correct; only the display omitted it. Anything parsing that line by position
  must account for the new field, which sits after `updated` rather than at
  the end so the invariant `written == created + updated + unchanged` reads
  left to right.

- **An `unclassified` `creek save` no longer writes its body into the vault in
  the clear (#1508).** `creek.classify.privacy_filter.pre_save_filter` branched
  on `tier == PrivacyTier.INTIMATE` and `tier == PrivacyTier.PERSONAL`, so
  `unclassified` — the tier every fragment carries until `creek classify` runs —
  matched neither name and fell through to the verbatim return. Meanwhile the
  MCP ceiling already treated that same tier as needing a `personal` ceiling to
  be *read* (#961), so the two halves of the privacy system disagreed about one
  tier: content the reader refused to serve, the writer filed in cleartext. Both
  thresholds are now read off `_TIER_RANK` through `tier_sensitivity`, so
  `unclassified` is summarised exactly as `personal` is, and a tier the ranking
  has never heard of is handled as `intimate` — summary in the vault, body to
  the gitignored `10-Liminal/Compost/intimate-stubs/` directory. `--full-body`
  is honoured at `unclassified` exactly as at `personal`, because the read side
  already normalises `UNCLASSIFIED` to `PERSONAL` before applying the same
  opt-in, and a save stricter than the read it feeds would contradict the
  ranking. **User-visible on both transports:** `creek save --tier unclassified`
  and a `creek.save` MCP call at that tier now file a `[Tier-redacted summary:
  …]` note instead of the body. Pass `--full-body` to keep the old behaviour.
  Nothing migrates notes already written in the clear. Alongside it,
  `creek_mcp.tier_ceiling.tier_allowed` stopped ending on a bare
  `_CEILING_RANK[ceiling]` subscript, which raised `KeyError` across the MCP
  boundary its own docstring promised not to raise across; an unrecognised
  ceiling is now refused rather than raised on. That branch is unreachable from
  production — `creek_mcp.policy._parse_ceiling` rejects an unknown ceiling
  first — so it is defence in depth, not a live hole.

- **An untitled `creek save` above `open` no longer takes its title from the
  body's first line (#1505).** `creek/save/writer.py` fell back to
  `_derive_title(request.body)` whenever `--title` was absent, at *every*
  tier. A title is not a redacted surface: it is written into the note's
  frontmatter in the clear, slugified into the **filename**, and — for
  `--target ai-as-user` — built into the fragment `id`, the note's stable
  handle, which other notes and Dataview queries quote back. So an untitled
  `--tier intimate` save published line 1 of the intimate body in a
  directory listing, the Obsidian sidebar, `git status`, and the
  `created_path` field of the hash-chained MCP audit log — none of which
  require opening the note — while the body it sat next to was correctly
  reduced to `[Tier-redacted summary: (untitled)]`. Untitled saves
  at any tier that `creek.classify.privacy_filter.tier_sensitivity` ranks
  above `open` — `unclassified` (which ranks with `personal`, #876),
  `personal`, `intimate` — are now titled `untitled <target> <8-hex content
  digest>` instead. `--full-body` does **not** relax the guard: it widens the
  body, which one reader opens on purpose, while the filename has the wider
  audience. `open` is untouched, and an operator-supplied `--title` is still
  written verbatim at every tier — only the operator can say whether their
  own title is safe. **User-visible:** untitled non-open saves get different
  filenames than they used to. Nothing migrates existing notes, so a live
  vault will hold both conventions; Obsidian links resolve by path, so no
  existing link breaks. The separate defect that an `unclassified` save
  writes its *body* in the clear is [#1508](https://github.com/Geoffe-Ga/Creek-Vault/issues/1508),
  which is fixed in its own entry above rather than here — the title half
  and the body half were kept apart on purpose.

- **`creek save --target paradox` now honours `--tier` instead of forcing
  `open` (#1491).** `creek/save/writer.py` used to substitute
  `PrivacyTier.OPEN` for any paradox save, so `--target paradox --tier
  intimate` filed the note with `privacy_tier: open` **and the full body in
  the clear**, while the CLI printed a yellow "will be widened" note and the
  `creek.save` MCP tool printed nothing at all. The MCP transport compounded
  it: the tool's response and its entry in the hash-chained audit log at
  `00-Creek-Meta/audit/mcp.jsonl` both reported `created_tier: intimate`
  while the artifact on disk was `open` — an auditor reading the
  tamper-evident log would have believed the note was protected. The read
  side inherited the same defect, because the stamped `open` defeats
  `_admitted_liminal_notes`' fail-closed check and served intimate-derived
  paradox bodies to open-ceiling consumers.

  Routing is unchanged — a paradox save still always lands in
  `10-Liminal/Paradoxes/`, and the *fact* of the contradiction is still
  preserved by the note's location, title, tags and `saved_from` provenance.
  Only the body moves: at `intimate` it is diverted to the gitignored
  `10-Liminal/Compost/intimate-stubs/` directory with
  `saved_from.intimate_body_pointer` naming it and the vault note reduced to
  a tier-redacted summary; at `personal` it is summarised unless
  `--full-body` is passed. **This is MCP-client-visible with no version
  negotiation** — a `creek.save` call at `target=paradox, tier=intimate` no
  longer returns a path to a note containing the body — mirroring the #1495
  precedent on the same surface. Paradox notes saved at `intimate` also now
  disappear from the Liminal Watch below `--include-tier intimate`. The
  widening warning is gone with the widening, and the deployed
  `paradox.SKILL.md` / `privacy-tier.SKILL.md` rules that told agents to route
  intimate material away from paradox have been rewritten.

- **`tier` is now required on every `creek.journal` and `creek.upload`
  call (#1494).** Both verbs previously declared `tier: str = "open"` —
  twice each, once on the tool function and again, independently, on the
  `build_server` wrapper that MCP clients actually reach — so a caller
  that omitted `tier` had its content filed as `open` and said so
  nowhere. That inverts the fail-closed rule the deployed
  `privacy-tier.SKILL.md` states as rule 1, "Never write `tier: open` by
  default": ordinary journaling is `personal` by that skill's own table,
  escalating to `intimate` for recovery, trauma or sexuality content, so
  the default was silently down-tiering exactly the material the tier
  system exists to protect. The `privacy_tier_ceiling` machinery could
  not catch it, because at `ceiling=open` a defaulted `open` is trivially
  within the caller's own ceiling. Both tools now return
  `{"status": "refused", ...}` naming the missing `tier`, before anything
  is staged, ingested, or audited. To preserve the old behaviour, pass
  `tier: "open"` explicitly. `PUT /v1/journal-entries/{external_id}` is
  unaffected — `JournalUpsertRequest.tier` never had a default — and
  `creek.upload` has no `/v1` route at all, so this restores MCP parity
  with the HTTP adapter rather than changing it. Vaults already
  scaffolded keep the old rule-5 `privacy-tier.SKILL.md` text, which
  names only `creek save`/`creek.save`, until `creek skills sync` or a
  re-`creek init` re-deploys the updated template.
- **`--tier`/`tier` is now required on every `creek save` and `creek.save`
  call (#1434); neither transport infers, defaults, or derives a tier
  from anything, including `--provenance`/`provenance` or the source
  fragments. This breaks any `creek save` caller that relied on
  `--provenance` implying `--tier open`, and any MCP client that called
  `creek.save` without a `tier`. You will find out immediately: the CLI
  exits 2 with a message naming `--tier`, and the MCP tool returns
  `{"status": "refused", ...}` naming the missing `tier`. To preserve
  the old behaviour, pass `--tier open` (CLI) or `tier: "open"` (MCP)
  explicitly. The doctrine that a derived note carries the
  most-restrictive tier of its sources still applies — it is now the
  calling agent's job to determine that tier and pass it, not the
  tool's. Vaults already scaffolded keep the old (permissive-reading)
  `save.SKILL.md`/`privacy-tier.SKILL.md` text until `creek skills
  sync` or a re-`creek init` re-deploys the updated templates.
- **`creek skills` is now a typer subapp** (FEAT-019). Replace existing
  invocations:
  - `creek skills --generate --vault <vault>`
    → `creek skills generate --generate --vault <vault>`
  - The new sibling `creek skills sync --vault <vault>` re-deploys the
    canonical schema-skill tree from `creek-tools/creek/templates/skills/`
    into `<vault>/00-Creek-Meta/Skills/`. Pass `--force` to overwrite
    locally-modified files.
- **`creek init --vault <path>` is required** (FEAT-019). The previous
  default of "current directory" is gone. `creek init` also refuses
  paths inside a git repository by default; pass `--allow-in-repo` to
  override.

### Added

- **`creek.reflect` returns the compiled layer nearest the entry — contract
  `0.9.0` (#873).** An `ok`/`empty` reflection may now carry two **optional**,
  bounded fields: `related_praxis` (≤3 `{title, praxis_type, status, excerpt}`)
  and `related_eddies` (≤2 `{title, description, fragment_count, formed}`).
  Published on both surfaces — the MCP tool and `POST /v1/reflections`, whose
  `ReflectionResponse` schema and success fixture move with it. Both keys are
  **absent**, never present-and-empty, when nothing qualifies, so a `0.8`
  consumer's ordinary reflection is byte-identical and `SUPPORTED_CONTRACT_MINORS`
  widens rather than shifts.

  The admission rule is stricter than for a fragment, and it is the point of the
  change rather than a caveat on it. An eddy page's `description` and
  `fragment_count` are synthesised *from its members*, and a praxis page is
  distilled from the fragments its `derived_from` names; neither carries a
  `privacy_tier` of its own, so there is nothing on the page to rank. The new
  `creek_mcp/compiled_pages.py` therefore publishes a page only when **every**
  fragment it was compiled from resolves on disk *and* is within the caller's
  `privacy_tier_ceiling` — and withholds any page whose provenance it cannot
  enumerate in full (an eddy whose `fragment_count` exceeds its findable
  members, a praxis naming a vanished id, a page declaring no sources at all).
  "No provenance" is never read as "no sources". Selection reuses the fragment
  ids the grounding pass already resolved, so there is no second embedding sweep
  and no new egress path.

- `creek init --refresh` re-copies canonical templates (ontology spec,
  AGENTS.md, schema-skill tree, folder scaffold) into an existing vault
  without touching user data or `creek_config.yaml`.
- Canonical templates live under `creek-tools/creek/templates/{vault,
  skills,AGENTS.md}`. The ontology spec lives at repo-level
  `docs/Ontology/creek_ontology_agent_prompt.md`.
- **Freshness-aware embeddings cache** (INC-006): `creek link --method
  embeddings` now persists vectors to
  `<vault>/00-Creek-Meta/embeddings.parquet` with `(fragment_id,
  content_hash, model_name, embedding, computed_at)`. Re-runs reuse rows
  whose `content_hash` matches the current fragment text and recompute
  the rest, so a 1k-fragment vault re-links in seconds. Switching
  `embeddings.model` invalidates the cache automatically; `--rebuild`
  still forces a full recompute from scratch. Existing `embeddings.npz`
  files are ignored and can be deleted.

### Removed

- **Four report surfaces on the redaction classes, none of which had a
  production caller** (#1338): `RedactionScanner.scan_directory`,
  `.generate_report`, `.generate_json_report`, and
  `Redactor.log_redactions`. Every shipped read path — `creek redact
  --scan/--apply/--review`, the `creek.redact.scan` MCP tool, and
  `creek process` — reaches the scanner through `scan_batch`, and the
  console report through `generate_markdown_summary`. Deleting
  `log_redactions` also retires the only code that wrote the session
  salt to disk in cleartext beside the hashes it exists to protect.
  There is no longer a JSON report surface; the typed statistics
  contract on the MCP tool is unaffected (see #1292).

- The repo no longer ships empty placeholder directories for
  `01-Fragments/` … `10-Liminal/` or `00-Creek-Meta/`. User vault
  content lives outside this repository (default suggested location:
  `~/Obsidian/Creek-Vault/`, scaffolded by `creek init`).

### Fixed

- **The redaction docs promised a queue that has never existed and an
  `--apply` that is reversible; neither was true** (#1338). On a
  redaction tool the docs are the operator's contract, and the most
  dangerous line — "applying is reversible if you keep the queue
  around" — invited an unrecoverable in-place rewrite of an
  irreplaceable export with no backup. Corrected against executed
  behaviour: `--scan` writes **no files at all** (`--report` prints to
  the console; the dot-directory and JSON queue the docs named under
  `<source>` were never created by any code path), `--apply` re-scans
  from scratch and rewrites matching
  files **in place with no undo**, and `--review` lists **every**
  finding rather than filtering on a `pending_review` marker — nothing
  in the codebase reads that key. `docs/redaction.md` gains an explicit
  back-up-first warning covering the parts that are worse than merely
  irreversible: structured `.yaml`/`.json` files are in scope, and a
  vault-wide run still rewrites `creek_config.yaml` (#1398, not fixed
  here). The sample report table no longer shows an `Excerpt` column of
  secret text, which contradicted the module's own never-store
  invariant. Also corrected: the previous `#1398` note claimed
  `false_positive_allowlist` entries get redacted — they are
  exact-string exempt and are the one value in that file the rewrite
  cannot touch; the real hazard is `exclude_patterns`, custom
  `patterns`, paths and comments. Two new suites pin the prose to
  behaviour so it cannot drift back.
- **The drift guard that refuses to overwrite a hand-edited skill file
  now covers medium contracts too, not just schema skills, and it now
  lives inside the shared deployment primitive itself** (#1306).
  `<vault>/00-Creek-Meta/Skills/mediums/*.MEDIUM.md` is refused on
  divergence exactly like `*.SKILL.md`; because the guard moved into
  the deploy primitive, `creek init --refresh` is covered by the same
  check, and a refusal there is atomic — nothing at all is deployed,
  not just the skill tree. `--force` no longer silently discards the
  operator's edits: it now preserves the local version alongside as
  `<name>.bak` (e.g. `mediums/essay.MEDIUM.md.bak`) before
  overwriting.
- **`creek link --method embeddings` now reports what actually happened on
  disk, not an assumption about it** (#1337). The summary line used to claim
  a single "N fragment(s) embedded" count regardless of cache state; it now
  reports three independent numbers — `scanned` (fragments loaded from the
  vault), `computed` (vectors the model actually produced this run, i.e.
  cache misses only — legitimately zero on a warm cache), and `cached`
  (rows in `00-Creek-Meta/embeddings.parquet` after the run). When nothing
  reached disk — an empty vault, or a cache write that failed — the line
  now says `no vectors written` instead of silently repeating a stale count;
  a failed cache write was previously swallowed into a log line only, with
  the CLI still exiting 0. Separately, counting resonance edges no longer
  materializes a `Resonance` object per pair
  (`EmbeddingLinker.count_resonances` walks the same traversal as
  `find_resonances` without allocating them), making peak memory
  independent of edge count. Resonance edges are still not persisted, and
  the `embeddings.parquet` schema is unchanged (`fragment_id`,
  `content_hash`, `model_name`, `embedding`, `computed_at`) — no on-disk
  format changed, and no migration is needed.
