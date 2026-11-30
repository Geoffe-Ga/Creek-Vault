# creek-tools docs

Task-oriented how-to guides for the `creek-tools` pipeline. The top-level [`creek-tools/README.md`](../README.md) is the install/quickstart entry point; the guides here go deep on each workflow.

| Guide | When to read it |
|-------|-----------------|
| [getting-started.md](getting-started.md) | First time running `creek`. Walks you from a clean Obsidian vault to a fully indexed pipeline run. |
| [seeding.md](seeding.md) | Getting your own material into a vault — every source, its shape (single file / archive / OAuth), the CLI command or `/v1` request, and what tier the result gets. |
| [ingestion.md](ingestion.md) | Picking the right `--type` for each export. Lists the ingestors and their file formats. |
| [redaction.md](redaction.md) | Scanning for secrets/PII before ingestion, applying redactions in place, and rendering the vault-wide review queue. |
| [classification.md](classification.md) | Rule-based vs LLM classification, frequency / phase / privacy-tier tagging, and the review queue. |
| [linking.md](linking.md) | Resonances (embeddings), threads (time window + similarity), eddies (density), model-named pages, and how to read the resulting graph. |
| [generation.md](generation.md) | Voice Skill Tree, idea mining, draft generation, and wavelength reports. |
| [cleaning-and-purge.md](cleaning-and-purge.md) | Vault hygiene (orphans, duplicates, broken links) and right-to-be-forgotten purges. |
| [configuration.md](configuration.md) | Full schema reference for `<vault>/00-Creek-Meta/creek_config.yaml`. |
| [wiring-contract.md](wiring-contract.md) | Adding a CLI command or MCP tool: how to declare the effect it must produce, and how the contract test proves it. |
| [provisioning-control-plane.md](provisioning-control-plane.md) | Operating the durable activation queue, provider-managed ordinary-Fly custody, scale-to-zero Fly driver, and the fleet reconciliation, telemetry, and budget alarms operator CLI (#1769, #1808). |
| [managed-vault-fly-pilot.md](managed-vault-fly-pilot.md) | Authorization, deployment, cap/alert, backup/restore, emergency-stop, invoice, and sanitized-evidence checklist for the bounded Fly pilot (#1806). |
| [pool-measurement-pin.md](pool-measurement-pin.md) | Pinning and re-pinning the attested inference pool's measurement set, the Decision 3.3 condition verdicts and their open owner gates, key custody, and the warm-minimum evidence T19 asks for (#1901). |
| [bench.md](bench.md) | Running the hermetic model-capacity, latency and concurrency harness, reading its content-free report, and modelling USD per account-month from a dated price sheet (#1850). |
| [security/dast.md](security/dast.md) | What the two DAST workflows attack, how to read and replay a red contract-fuzz gate, and where the nightly ZAP findings land. |

Every guide is intentionally task-oriented: it answers "how do I do X" rather than "what classes does the module contain" — for the latter, read the module docstrings in [`creek/`](../creek/), which are kept above the 95% interrogate threshold.
