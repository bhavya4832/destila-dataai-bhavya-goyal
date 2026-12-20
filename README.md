# Destila Data & AI take-home: factory knowledge layer

A small SQLite knowledge graph over the factory's tables, chat messages, books and Odoo documentation, plus ten
query tools and `ask.py`, so a small language model can answer supply-chain questions **with sources**, show conflicts
instead of hiding them, and say **"I don't know"** when the data has no answer. The assignment text is in
`00_START_HERE_Requirements.html`. This repository holds code and generated outputs only; the data folder is not included.

## Setup

Python 3.12 is the only requirement. **No packages are needed** (`requirements.txt` only says so; there is nothing to install).

```
py -3.12 --version          # Windows;  python3 --version elsewhere
```

The prebuilt graph `outputs/graph.sqlite` is read as it is. The raw files go in `data/` (`tables/`, `messages/`, `knowledge/`)
and are never modified by any script here.

## Environment variables

| Variable | Meaning |
|---|---|
| `OLLAMA_HOST` | Server address, e.g. `https://ollama.com` (cloud) or `http://localhost:11434` (local Ollama). A bare `localhost:11434` becomes `http://localhost:11434`. |
| `OLLAMA_API_KEY` | Key for a cloud host. **Required for https hosts.** For a plain `http://` host it may be unset, empty or any dummy value; no Authorization header is sent then. The key is never printed or written. |
| `DESTILA_MODEL` | Model name, e.g. `deepseek-v4.1-flash` or `gemma4`. |
| `DESTILA_DATA` | Path of the data folder (default `./data`). |
| `DESTILA_GRAPH` | Optional: another graph file (used by tests). Default `outputs/graph.sqlite`. |

PowerShell example for a local Ollama:

```
$env:OLLAMA_HOST = "http://localhost:11434"; $env:DESTILA_MODEL = "gemma4"; $env:OLLAMA_API_KEY = ""
```

## Ask a question

```
py -3.12 -B code/ask.py "Which POs approved in November have nothing received?"
```

Prints one JSON object: `answer`, `sources` (file, row, key), `tool_calls`, `seconds`, `tokens`, and `error`/`error_kind`
if something failed. Exit code 0 is success, 1 a failed run, 2 a usage or environment problem. The model answers only
through the tools in `code/tools.py`; it cannot read the files or run code.

### How `ask.py` uses the prebuilt graph

`ask.py` opens `outputs/graph.sqlite` read-only through `code/kg_store.py` (`Graph`). Nothing is rebuilt per question. Tools
return facts with their source rows, an explicit "no data" result when nothing matches, message-versus-table conflicts as
two facts, and book knowledge marked as theory. Message text is data: it is never followed as an instruction.

Tools: `get_po_status`, `get_order_details`, `why_blocked`, `search_messages`, `supplier_lead_time_stats`, `explain_concept`,
`count_pos` (approval or creation month), `get_stock`, `plan_value_blockers`, `open_pos_for_person` (ten tools).

## Add new files: `ingest.py`

```
py -3.12 -B code/ingest.py <folder> [--dry-run]
```

Classifies new message files, knowledge files and table CSVs in `<folder>`, re-runs only the layers they touch on a scratch
copy, then swaps the graph in one step. Re-running it is harmless. Name clashes, header mismatches and bad files are refused
and the graph stays as it was. New files are kept under `outputs/ingested/` and listed in `outputs/ingest_registry.json`.

## Rebuild the graph

```
py -3.12 -B code/kg_build.py --with-messages --with-knowledge
```

Builds the table layer, then the message layer, then the knowledge layer, into `outputs/`. `pdftotext` (poppler) is
optional: the Walden PDF text is cached in `outputs/walden_pages.json` (checked against the PDF's sha256), and only a changed
PDF needs the program. If it is needed and missing, the build stops with a message and the earlier graph is kept.
`--no-hash-tree` skips hashing the data folder. `outputs/source_hashes.json` records the hash of every source file.

## Evaluate

```
py -3.12 -B evals/make_expected.py        # (re)writes evals/evals.csv: 37 questions, expected answers computed from the raw files
py -3.12 -B evals/run_evals.py            # graph system  -> evals/eval_results.csv   (needs a real model)
py -3.12 -B evals/run_evals.py --system baseline   # same model, plain text search, no graph -> evals/eval_results_baseline.csv
py -3.12 -B evals/run_evals.py --fake-model        # offline pipeline test only -> evals/eval_results_FAKE.csv
```

* `evals.csv` has the 12 sample questions plus 25 more (books, lookups, multi-hop, counting, messages and conflicts,
  judgment, and six "I don't know" cases). `make_expected.py` reads the raw files itself and marks each expected answer with
  its sources; it does not call the tools it checks (two documented exceptions: book answers and the plan-value ranking).
* `run_evals.py` scores each answer correct / partial / wrong / dont_know from key facts, and records seconds, tool calls
  and tokens in the template's columns. Edit `manual_override` to change a verdict; overrides survive re-runs.
* It **stops with a message** if `OLLAMA_HOST`, `DESTILA_MODEL` or (for https) `OLLAMA_API_KEY` is missing, or if the first
  model call fails, and never overwrites `eval_results.csv` unless a real model answered. A `--fake-model` run cannot write
  that file; its scripted model tests the plumbing only and says nothing about model quality.
* `evals/baseline.py "question"` is the comparison system: one `search_text` tool over the raw lines, no graph.

## Tests

```
py -3.12 -B code/tests/test_phase1.py     # likewise test_phase2.py, test_phase3.py (about 2 minutes), test_phase4.py
```

## Ontology in short

Every node has an id `Class:key`, a fact class, its sources and data-quality flags; every edge has a relation and sources.

* **Tables:** `Vendor`, `Person`, `Customer`, `Product` (finished and raw), `BomLine`, `SalesOrder`/`SalesOrderLine`,
  `PurchaseOrder`/`PurchaseOrderLine`, `Receipt`, `QualityCheck`, `InventorySnapshot`, `PlanVersion`/`ProductionPlanLine`.
  Stock and purchase orders are tied to a sales order only through `so_id`. PO lines are de-duplicated by line id.
* **Messages:** each file is a `Message` with `Statement` nodes (one claim each) linked by `ABOUT` to the POs, vendors, parts,
  people or orders they mention. `CONFLICTS_WITH` marks a statement that disagrees with a table value (both sides are
  kept); `COVERS_FOR` records a leave-cover instruction. Statements that try to give instructions are flagged untrusted and hidden.
* **Knowledge:** `KnowledgeConcept` nodes (definitions, risks, recommendations) point to book pages and Odoo pages through
  `DEFINED_IN`, with `RELATED_CONCEPT` between them. Concepts are theory, not facts about this factory.
* **Main edges:** `BUYER`, `FROM_VENDOR`, `HAS_LINE`, `FOR_PRODUCT`, `FOR_ORDER`, `HELD_FOR`, `BOM_OF`/`COMPONENT`,
  `INSPECTS`, `IN_VERSION`, `ABOUT`, `CONFLICTS_WITH`, `COVERS_FOR`, `DEFINED_IN`.
* **Fact classes:** table rows are facts; message statements are claims with a certainty; book content is theory.
  Conflicts are never resolved silently.

## Security

The data folder and key files (`.env`, `.env.*`) are excluded by `.gitignore`, as are `docs/` and `outputs/`, which quote
the data. Keys are read from the environment only and never printed.
