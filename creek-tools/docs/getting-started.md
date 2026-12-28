# Getting started

End-to-end walkthrough: install Creek, configure your vault, and run your first pipeline against a small export.

## 1. Install

On a Mac with an Apple chip (macOS 14 or later), or on Linux:

```bash
curl -LsSf https://github.com/Geoffe-Ga/Creek-Vault/releases/latest/download/install.sh | sh
```

This installs the newest numbered release with everything in this guide, in a
folder of its own, and ends with `creek doctor`. It needs no Python, no `sudo`
and no clone, and it leaves your vault alone. Run it again to update. To read it
first, open [`install.sh`](../../install.sh).

If there is no release yet, or to work on Creek itself, install from a clone
(Python 3.11.5 or later):

```bash
git clone https://github.com/Geoffe-Ga/Creek-Vault.git
cd Creek-Vault/creek-tools
pip install -e .
```

In a clone, the pipeline imports optional dependencies lazily, so you only need to install the ones you actually use. For the smoke test in this guide we'll stick to **markdown** — no extras required.

## 2. Initialize the vault

Per FEAT-019, the repository is the *toolchain* — your personal vault lives elsewhere on disk. Pick a vault path *outside* this repo (suggested default: `~/Obsidian/Creek-Vault/`), then scaffold it:

```bash
creek init --vault ~/Obsidian/Creek-Vault
```

`--vault` is required (no implicit default — that's how personal data ends up in repos). `creek init` refuses paths inside a git repository by default; pass `--allow-in-repo` to override with a warning.

The scaffold materialises the canonical folder topology, copies the ontology spec, the schema-skill tree, and `AGENTS.md`, and writes a starter `creek_config.yaml`:

```
~/Obsidian/Creek-Vault/
├── 00-Creek-Meta/{Ontology,Skills,State,Processing-Log,creek_config.yaml}
├── 01-Fragments/                  # One MD per ingested unit
├── 02-Threads/, 03-Eddies/, 04-Praxis/, 05-Wavelength/
├── 06-Frequencies/, 07-Voice/, 08-Decisions/, 09-Reference/, 10-Liminal/
└── AGENTS.md
```

Open that folder in Obsidian (**Open folder as vault**), then turn on the free **Dataview** plugin: **Settings**, **Community plugins**, **Browse**, search for Dataview, **Install** and **Enable**. The frequency pages, the thread, eddy, time and source indexes, the wavelength maps and the compost report hold lists that Dataview draws. Without it they show a few lines of code instead. Everything else in the vault is plain notes.

After upgrading `creek-tools`, re-deploy upstream schema-skill and medium-contract changes with `creek skills sync --vault <path>`. `creek init --vault <path> --refresh` does the same for the whole scaffold — folder topology, ontology spec, schema-skill tree, and medium contracts — and always overwrites `AGENTS.md` with the canonical copy (it's the machine-facing agent contract, not operator-authored content, so it isn't protected). If a deployed skill or medium file has been hand-edited since the last deploy, both commands refuse rather than clobber it — for `--refresh` that refusal is atomic, so nothing at all is deployed, not just the skill tree. Pass `--force` to overwrite anyway; the operator's version is preserved alongside as `<name>.bak` (e.g. `mediums/essay.MEDIUM.md.bak`) before being replaced.

A minimal starter `creek_config.yaml` (already written by `creek init`):

```yaml
llm:
  provider: ollama
  model: mistral                # optional; omit to use the provider's default
embeddings:
  model: all-MiniLM-L6-v2
  similarity_threshold: 0.78    # cosine cutoff for a resonance edge
```

The full schema with every field is documented in [configuration.md](configuration.md).

**What the model needs.** `ollama pull mistral` downloads about 4.4 GB, and an 8B model such as `qwen3:8b` keeps about 6 GB of memory while it works. On a Mac with 16 GB, quit your browser and other large apps before you sort a big folder, and keep 10 GB of disk free: when memory runs out, macOS writes it to the disk. Expect about a minute a note on a laptop. A sort you stop keeps what it has done, so you can run it in several sittings.

**Turn off Ollama's saved prompts on a small computer.** Ollama's model runner keeps up to 8 GB of old prompts in memory beside the model, in case one comes again. Creek's notes never do, and on a Mac with 16 GB those prompts filled the memory halfway through a sort of 60 notes. If Ollama runs as the Mac app, turn them off with this, then quit Ollama and open it again:

```bash
launchctl setenv LLAMA_ARG_CACHE_RAM 0
```

A restart of the Mac forgets the setting, so run it again before the next long sort. If you start Ollama yourself, use `LLAMA_ARG_CACHE_RAM=0 ollama serve`, which is what we tried, with Ollama 0.30.11. On Linux, put `Environment="LLAMA_ARG_CACHE_RAM=0"` in the Ollama service with `systemctl edit ollama.service` and restart it.

## 3. Run a smoke test

Drop a couple of markdown files into a temporary source directory:

```bash
mkdir -p /tmp/creek-smoke
cat > /tmp/creek-smoke/idea.md <<'EOF'
# A note on attention

When I notice the urge to refresh a feed, that's information. The body wants
something. Often it isn't the feed.
EOF
```

Run the full pipeline:

```bash
creek process --source /tmp/creek-smoke --vault ~/Obsidian/Creek-Vault
```

`creek process` chains `ingest → redact → classify → link → index`. Its link stage persists eddy pages under `03-Eddies/`, thread pages under `02-Threads/{Active,Dormant,Resolved}/`, the matching `eddies:`/`threads:` wiki-links on each member fragment, and the embedding vector cache at `00-Creek-Meta/embeddings.parquet`. It does **not** produce resonance edges — those are computed only by `creek link --method embeddings`, and are not written to the vault (see [linking.md](linking.md)). The link stage runs over the **whole vault**, not just the files this run ingested, so a new note can join an existing eddy.

When it completes you should see:

- A new fragment under `01-Fragments/` with deterministic frontmatter (`fragment_id`, `source.platform`, `ingested`, classification stubs).
- An entry in the review queue (printed by `creek review`) if the classifier wasn't confident.
- A wavelength snapshot under `05-Wavelength/` if you've configured `report.wavelength` (covered in [generation.md](generation.md#reports)).

## 4. The four-stage ingestor contract

Every ingestor — markdown, Discord, Drive, OCR, the lot — follows the same contract. If you're writing a new one, this is the shape you implement:

```
discover(path)              -> list[RawDocument]
parse(raw)                  -> list[ParsedFragment]
convert_to_markdown(frag)   -> str
generate_frontmatter(frag)  -> dict[str, Any]
```

`creek process` walks `discover()`, hands the bytes through `parse()`, and the resulting fragments are written via the vault writer. Fragment IDs are hashed from `(source, timestamp, content)` so re-running the pipeline against the same input is **idempotent** — content that hasn't changed isn't re-emitted.

## 5. Run individual stages

Each stage has its own command for incremental work. Common patterns:

```bash
# Re-ingest one source type after fixing a parser bug.
creek ingest --type discord --input ~/exports/discord.zip --vault ~/Obsidian/Creek-Vault

# Re-classify with a different method without re-ingesting.
creek classify --vault ~/Obsidian/Creek-Vault --method llm --batch-size 25

# Add new resonances and refresh thread/eddy detection.
creek link --vault ~/Obsidian/Creek-Vault --method embeddings

# Print a wavelength snapshot.
creek report --type wavelength --period weekly --vault ~/Obsidian/Creek-Vault
```

## 6. Where to go next

| You want to… | Read |
|--------------|------|
| Pick the right `--type` for a specific export | [ingestion.md](ingestion.md) |
| Scan secrets *before* ingesting | [redaction.md](redaction.md) |
| Tune classification | [classification.md](classification.md) |
| Connect ideas across sources | [linking.md](linking.md) |
| Generate the Voice Skill Tree, mine ideas, draft essays | [generation.md](generation.md) |
| Edit `creek_config.yaml` confidently | [configuration.md](configuration.md) |
