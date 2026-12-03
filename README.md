# Due-diligence document pipeline (MGT 8803)

Turns a private-equity data room into classified documents, structured records and a
SQL database that an AI agent can search and query, with every fact traceable to its
source page.

Data: the Meridian data room from the
[Finance Agents Benchmark](https://github.com/SecondState-ai/finance-agents-benchmark)
(fictional company, data licensed CC BY 4.0). `parse.py` downloads it; it is not stored
in this repository.

## Pipeline

| Step | Script | Uses an LLM? | Output |
|---|---|---|---|
| Document parsing | `parse.py` | Only for detected visual pages | `parsed/pages.jsonl` with text, tables, page evidence, and review flags |
| Tier 2: classification and entities | `classify.py` | Yes | `parsed/classifications.jsonl` |
| Tier A parent and four domain specialists | `tier_a_parent.py`, `tier_a_specialists.py` | Yes | Routed finance, legal, tax, operations extraction |
| Tier A PostgreSQL persistence | `tier_a_agent.py`, `tier_a_tools.py` | Yes | `parsed/records.jsonl`, existing PostgreSQL schemas |
| Tier B question-driven investigation | `tier_b_agent.py`, `tier_b_tools.py` | Yes | Answer with SQL basis, source evidence, and limitations |
| Tier A database tools | `tier_a_tools.py` | No | Live schema, JSONB inspection, read/write, proposal log |
| Text-search index | `extract.py` | No | `fab_chunks.jsonl` |
| Agent tools: search and read-only SQL | `tools.py` | No | - |

`llm.py` holds the LLM settings, so the provider can be changed without editing the
other scripts.

## Tier A architecture

```mermaid
flowchart TD
  RAW[Raw local files] --> PARSE[Python parser: text, tables, page provenance]
  PARSE --> ROUTER[Parent classification: LLM selects record types and specialists]
  ROUTER --> FIN[Finance helper: LLM extraction]
  ROUTER --> LEG[Legal helper: LLM extraction]
  ROUTER --> TAX[Tax helper: LLM extraction]
  ROUTER --> OPS[Operations helper: LLM extraction]
  FIN --> CHECK[Python: Pydantic checks and source verification]
  LEG --> CHECK
  TAX --> CHECK
  OPS --> CHECK
  CHECK --> PARENT[Parent coordinates schema mapping]
  PARENT --> DBTOOLS[PostgreSQL tools: deterministic validation and execution]
  DBTOOLS --> PG[(Existing PostgreSQL)]
  DBTOOLS --> PARENT
  PARENT --> HUMAN[Human reviews proposed schema changes]
```

The parser extracts text and tables locally; Tesseract OCR is optional. When configured,
the existing vision-capable LLM can inspect detected PDF visuals and embedded or standalone
images. These observations are labeled as model-generated and require human verification.
This is best-effort visual support, not universal document understanding. The parent uses
classification to select helpers; Python validates records and executes database operations.
Helpers do not receive database credentials or execute SQL themselves.

## Setup

```bash
pip install -r requirements.txt
```

Optional: install the Tesseract executable for local OCR. The Python package alone does not
install it. The vision fallback uses the configured LLM provider and may incur model cost.

Environment variables:

| Variable | Needed for | Example |
|---|---|---|
| `GEMINI_API_KEY` or `OPENAI_API_KEY` | LLM calls (`llm.py`) | Store in the ignored `.env`; `OPENAI_API_KEY` selects the official OpenAI endpoint |
| `TIER_A_LLM_MODEL` | Tier A inference | Defaults to `gpt-6.1-terra` |
| `TIER_B_LLM_MODEL` | Tier B inference | Defaults to `gpt-6.1-sol` |
| `DB_HOST`, `DB_PORT`, `DB_NAME` | PostgreSQL connection (`postgres_connection.py`) | `localhost`, `5432`, `diligence_db` |
| `TIER_A_DB_USER`, `TIER_A_DB_PASSWORD` | Tier A PostgreSQL access | Set in the ignored `.env` file |
| `TIER_B_DB_USER`, `TIER_B_DB_PASSWORD` | Tier B PostgreSQL read-only access | Set in the ignored `.env` file |

## Run

```bash
# Small local trial; does not download the full data room
python tier_a_parent.py --file "data/fab/01 Financial/Management_accounts_2025-12.xlsx" --persist-limit-documents 1

# Ask Tier B a question against the structured database
python tier_b_agent.py "How many invoice records are in the database?"

# Launch the Tier B UI
streamlit run app.py

# Full data room
python parse.py
python tier_a_parent.py
python extract.py

python tools.py search "landlord settlement release"
```

`tier_a_parent.py --file` parses one existing local file, routes it to the relevant domain
specialists, extracts structured records, and runs the bounded PostgreSQL persistence agent.
It does not download the corpus. Use `--skip-database` to produce JSONL without writing
to PostgreSQL.
The persistence limit is intended for the first live database trial; verify the selected
source document and resulting rows before running without the limit. Database changes use Tier A credentials;
schema proposals are appended to `parsed/tier_a_schema_proposals.jsonl` for manual review
and are never executed by the agent. Usage metrics are appended to
`parsed/tier_a_metrics.jsonl`.

`database.py` is a retired snapshot builder and is disabled because it previously dropped
and recreated schemas. Do not use it for this PostgreSQL integration.

The legacy `tools.py` SQL/catalog commands are not part of this Tier A integration; Tier B
uses the separate read-only `tier_b_agent.py` backend. It does not search original documents
and the Streamlit interface in `app.py` provides a question form. Tier B results include
supporting database evidence and limitations; tool
calls use the Tier B role, read-only transactions, bounded results, and statement timeouts.
Invoice queries exclude the known synthetic test row unless the analyst explicitly asks
about that fixture.

## Design choices

- An LLM is used only where reading comprehension is needed: classifying documents,
  mapping table columns to fields, and extracting facts from contracts, minutes and
  letters. Table rows are converted by code, so their values are copied exactly.
- Extracted values are checked against the cited source page; missing information is
  `null`, and anything ambiguous or unverifiable is marked `needs_review`.
- Tier A uses the live PostgreSQL catalog to map standardized facts into typed columns
  and supplementary attributes into the existing `details` JSONB column. Schema changes
  are proposals for human review, never automatic migrations.
- Extracted records retain source document IDs, page numbers and excerpts for later
  evidence retrieval. The database agent sends only bounded record batches, not the full
  document corpus.
