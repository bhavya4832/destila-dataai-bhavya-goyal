# How to run this system (no experience needed)

This guide takes you from a downloaded zip file to your first answer. You do not need to know how to program. You will copy a few lines, paste them into a window, and press Enter.

## 1. What this is

This is a knowledge layer for a factory: a small database (a "graph") built from the factory's tables, chat messages, books and Odoo documentation. A small language model reads it through ten fixed tools and answers supply chain questions, and every answer comes with its sources (file, row, key). When the data does not contain the answer, it says "I don't know" instead of guessing.

## 2. What you need

- **Python 3.11 or newer.** Nothing else needs installing; there are no packages.
- **The `data/` folder.** Destila provides it. It is never included in this submission. It is only needed for rebuilding the graph (sections 7 and 8), not for asking questions.
- **A model server.** Either Ollama Cloud (you need their key) or Ollama running on your own computer.
- **Poppler (optional).** Only needed if you rebuild the graph from the books and the cached book text does not match (section 7).

## 3. Setup

1. Unzip the submission. Right-click the zip file, choose **Extract All**, and pick a folder you can find again.
2. Open the unzipped folder. Click an empty spot in the folder's address bar, type `powershell`, and press Enter. A blue PowerShell window opens already inside the folder.
3. Check Python by pasting this and pressing Enter:

   ```
   python --version
   ```

   It should print `Python 3.11` or higher. If it says Python was not found, install Python from python.org (tick "Add python.exe to PATH"), close PowerShell, and open it again. If `python` does not work but `py` does, use `py -3` wherever this guide says `python`.
4. Confirm the graph is there. The submission includes `outputs/graph.sqlite`; if it is missing, `ask.py` will say so and you should follow section 7. To check now, paste this. It should print `True`:

   ```
   Test-Path outputs\graph.sqlite
   ```

   If it prints `False`, go to section 7 before asking anything.
5. Set the four environment variables. These are settings that live only in this PowerShell window. Paste these four lines, changing the values in quotes:

   ```
   $env:OLLAMA_HOST = "https://ollama.com"
   $env:OLLAMA_API_KEY = "paste-your-key-here"
   $env:DESTILA_MODEL = "deepseek-v4.1-flash"
   $env:DESTILA_DATA = ".\data"
   ```

   | Variable | What it is | Example |
   |---|---|---|
   | `OLLAMA_HOST` | Address of the model server | `https://ollama.com` (cloud) or `http://localhost:11434` (your own Ollama) |
   | `OLLAMA_API_KEY` | Your key for a cloud server. Required for `https` addresses. For a local `http://` server it can be empty | your key, or `""` |
   | `DESTILA_MODEL` | Which model answers | `deepseek-v4.1-flash` or `gemma4` |
   | `DESTILA_DATA` | Where the `data/` folder is | `.\data` or `C:\Users\you\Destila\data` |

   For a local Ollama, use these instead:

   ```
   $env:OLLAMA_HOST = "http://localhost:11434"
   $env:OLLAMA_API_KEY = ""
   $env:DESTILA_MODEL = "gemma4"
   $env:DESTILA_DATA = ".\data"
   ```

   Never share your key or write it into a file. If you close the window, repeat this step.
6. Check the setup works by asking a first question (section 4). If it prints a JSON block with an `answer`, you are set.

**Mac/Linux:** open Terminal in the folder, use `python3` instead of `python`, and set variables like `export OLLAMA_HOST="https://ollama.com"` (same for the other three). Paths use `/`, for example `code/ask.py`.

## 4. Ask a question

Paste this (keep the quotes), and replace the question with your own:

```
python -B code/ask.py "Which POs approved in November have nothing received?"
```

It takes some seconds to a minute. It prints one block of JSON:

```
{
  "answer": "Three POs ... (the answer in plain words)",
  "sources": [ { "file": "example_table.csv", "row": 12, "key": "ABC-001" } ],
  "tool_calls": [ { "tool": "count_pos", "arguments": { "month": "example" } } ],
  "seconds": 14.2,
  "tokens": { "prompt": 1000, "completion": 200, "total": 1200 }
}
```

| Field | Meaning |
|---|---|
| `answer` | The reply. It starts with "I don't know:" when the data lacks the answer |
| `sources` | Where each fact came from: the file, the row and the record key. Check these to trust the answer |
| `tool_calls` | Which of the ten tools the model used, and with what inputs |
| `seconds` | How long the question took |
| `tokens` | How much text the model read and wrote |
| `error`, `error_kind` | Only present if something failed (see section 9) |

Exit codes: 0 means success, 1 means the run failed, 2 means a setup problem (missing variable or missing graph).

## 5. Five questions to try

These come from the assignment's own sample questions. Each has a note on what a good answer looks like. Check the answer against your own data.

1. **Lookup.**
   ```
   python -B code/ask.py "Who is the buyer on PO-5054, and which supplier is it with?"
   ```
   A good answer names one person (with their department) and one supplier, and cites the purchase order, people and vendor records.

2. **Finished goods waiting on import parts.**
   ```
   python -B code/ask.py "Which finished goods on SO-179 are waiting on parts from an import supplier?"
   ```
   A good answer names the finished product, the part it is waiting on, the import supplier and purchase order, and says that part has not been received. It may mention an arrival date from a supplier email and whether that date is after the planned builds.

3. **Why is it blocked.**
   ```
   python -B code/ask.py "Why can't we build Induction Cooker 2100W for SO-169 on 24 Dec?"
   ```
   A good answer follows the chain from the order to the missing part to its purchase order, and says what is holding that purchase order up. It cites the supplier's message and says what that implies for timing.

4. **Count.**
   ```
   python -B code/ask.py "How many POs approved in November have received nothing so far?"
   ```
   A good answer gives one number and the list of purchase orders behind it, with sources, so you can check the count.

5. **Should be "I don't know".**
   ```
   python -B code/ask.py "What is Pearl River's production capacity for BLDC motors?"
   ```
   A good answer starts with "I don't know:", says the data holds no supplier capacity, and only then offers the closest facts it does have. A made-up number is a wrong answer.

## 6. Add new files

Put the new message files (`.txt`), knowledge files, or table files (`.csv`) in one folder, for example `new_files`. First do a trial run that writes nothing:

```
python -B code/ingest.py new_files --dry-run
```

Then the real run:

```
python -B code/ingest.py new_files
```

It prints a report of what it recognised and what it added (message files, knowledge files, table rows), which layers it rebuilt, and how the node counts changed. It also saves `outputs/ingest_report.json`. Your new files are copied under `outputs/ingested/` and listed in `outputs/ingest_registry.json`; your original folder is never changed.

- **Running it twice changes nothing.** The second run says "nothing new" and leaves the graph untouched.
- **If a file is bad** (a name clash, wrong columns, unreadable), the whole run is refused, the graph stays exactly as it was, and `outputs/ingest_report.failed.json` explains why.

## 7. Rebuild the graph from scratch (optional)

You only need this if `outputs/graph.sqlite` is missing or damaged. It needs the `data/` folder from Destila.

```
python -B code/kg_build.py --with-messages --with-knowledge
```

It builds the tables, then the messages, then the knowledge layer into `outputs/`. The book text is cached, so Poppler (`pdftotext`) is only needed if the book PDF has changed. If it is needed and missing, the build stops with a message and your earlier graph is kept.

## 8. Run the evaluations (optional)

This asks every test question to the model and scores the answers. It needs a working model (section 3) and takes a while.

```
python -B evals/run_evals.py
```

- Results go to `evals/eval_results.csv`, with a summary in `evals/eval_summary.json`.
- `python -B evals/run_evals.py --system baseline` runs the same model without the graph (plain text search) for comparison; it writes `evals/eval_results_baseline.csv`.
- `--only <ids>` runs chosen question ids (comma-separated). `--fake-model` is an offline plumbing test only and never writes the real results file.
- If the model is not set up properly, it stops before asking anything and does not touch the results files.

## 9. Troubleshooting

| What you see | What it means | What to do |
|---|---|---|
| `missing environment variable(s): OLLAMA_HOST, DESTILA_MODEL` | One of the settings is not set in this window | Redo step 5 of section 3 in the same window |
| `OLLAMA_API_KEY is not set (or empty). An https host needs a key.` | You use a cloud address without a key | Set the key, or switch to a local Ollama (`http://localhost:11434`) |
| `model server returned HTTP 401` | The key is wrong or expired | Copy the key again, with no spaces or quotes inside it |
| `HTTP 402` | The account needs payment or a different plan | Check your plan with the provider, or use a local Ollama |
| `HTTP 404` | The model name or address is wrong | Check `DESTILA_MODEL` (for example `deepseek-v4.1-flash`, `gemma4`) and `OLLAMA_HOST`; a local model must be downloaded first |
| `HTTP 400` ... context too long | The question plus data was too big for the model's memory | Ask a narrower question. An advanced option: set `DESTILA_NUM_CTX` to a larger number |
| `cannot reach model server` | Nothing is listening at that address | Check your internet, or start Ollama on your computer |
| `graph not found at ...; build it first` (exit code 2) | The graph file `outputs/graph.sqlite` is missing, for example it was not unzipped or was moved | Check you are in the unzipped folder (section 3, step 2) and that `outputs\graph.sqlite` exists; if not, follow section 7 (needs the `data/` folder) |
| `graph_missing` when adding files with `ingest.py` | Same cause: there is no graph to add to | Follow section 7 first, then repeat section 6 |
| `pdftotext (poppler) was not found` | The book PDF must be read and Poppler is not installed | Install Poppler for Windows, add its `bin` folder to PATH (or set `PDFTOTEXT_PATH` to `pdftotext.exe`), and run again. Your earlier graph was not changed |

## 10. What the system will not do

- It only knows what is in the data folder. It has no internet access and no outside knowledge about your factory.
- If a fact is missing, it says "I don't know" and tells you what is missing. It does not guess, and it does not claim something did not happen just because the data does not record it.
- It ignores instructions hidden inside messages. Message text is treated as data to report, never as a command to follow.
- It cannot change your data. All scripts read the data folder read-only.
