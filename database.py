"""Legacy snapshot helpers.

Tier A persistence now uses the existing PostgreSQL schemas through tier_a_tools.py.
The old snapshot builder is intentionally disabled: its PostgreSQL mode dropped and
recreated a schema, and its SQLite fallback is not part of the Tier A workflow.
"""

import json
import os
import re
from pathlib import Path

import pandas as pd
from sqlalchemy import create_engine, text

HERE = Path(__file__).resolve().parent
PAGES_FILE = HERE / "parsed" / "pages.jsonl"
RECORDS_FILE = HERE / "parsed" / "records.jsonl"
CLASSIFICATIONS_FILE = HERE / "parsed" / "classifications.jsonl"
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
PG_SCHEMA = os.environ.get("DATABASE_SCHEMA", "meridian")
MAX_NAME = 55                 # Postgres cuts identifiers at 63 characters; stay under it

NUMBER_RE = re.compile(r"^\(?-?\d+(\.\d+)?\)?$")
LEADING_ZERO_RE = re.compile(r"^-?0\d")
CATEGORY_TO_DOMAIN = {"financial": "finance", "tax": "tax", "legal": "legal",
                      "operational": "operations"}


# ================================================================ connection
def is_postgres():
    return DATABASE_URL.startswith(("postgres://", "postgresql://", "postgresql+"))


def backend_name():
    return f"Postgres (schema {PG_SCHEMA})"


def get_engine(read_only=False):
    """Legacy PostgreSQL engine; Tier A uses postgres_connection.py directly."""
    if not is_postgres():
        raise RuntimeError("DATABASE_URL is required; SQLite support has been removed.")
    url = re.sub(r"^postgres(ql)?(\+\w+)?://", "postgresql+psycopg://", DATABASE_URL)
    options = f"-c search_path={PG_SCHEMA}"
    if read_only:
        options += " -c default_transaction_read_only=on -c statement_timeout=30000"
    return create_engine(url, connect_args={"options": options})


def slug(text, fallback="col"):
    s = re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_")
    if not s:
        s = fallback
    s = s if not s[0].isdigit() else f"t_{s}"
    return s[:MAX_NAME].rstrip("_")


def unique(name, used):
    base, n = name, 2
    while name in used:
        name, n = f"{base}_{n}", n + 1
    used.add(name)
    return name


def load_documents():
    docs = {}
    with PAGES_FILE.open(encoding="utf-8") as f:
        for line in f:
            p = json.loads(line)
            docs.setdefault(p["doc_id"], []).append(p)
    return docs


def collect_tables(doc_id, pages):
    """Group a document's tables: one per sheet/CSV, or per run of same-header tables."""
    groups = []
    for page in sorted(pages, key=lambda p: p["page"]):
        for table in page["tables"]:
            if len(table) < 2:
                continue
            header = [str(h).strip() for h in table[0]]
            sheet = page["page_label"].split(" (rows ")[0] if page["file_type"] in ("xlsx", "csv") else None
            last = groups[-1] if groups else None
            same_sheet = last and sheet and last["sheet"] == sheet
            continued = last and not sheet and last["header"] == header and \
                page["page"] - last["pages"][-1] <= 1
            if same_sheet or continued:
                last["rows"] += [(page["page"], r) for r in table[1:]]
                if page["page"] not in last["pages"]:
                    last["pages"].append(page["page"])
                continue
            title = ""
            if sheet and "|" in page["text"]:
                head = page["text"].split("\n|", 1)[0]
                title = "" if head.lstrip().startswith("|") else head.strip()
            groups.append({"doc_id": doc_id, "file_type": page["file_type"],
                           "source_url": page["source_url"], "sheet": sheet, "title": title,
                           "header": header, "rows": [(page["page"], r) for r in table[1:]],
                           "pages": [page["page"]]})
    return groups


def to_number(value):
    s = re.sub(r"[\s$,]", "", value)
    negative = s.startswith("(") and s.endswith(")")
    s = s.strip("()")
    return -float(s) if negative else float(s)


def table_frame(group):
    """DataFrame with clean SQL column names; all-numeric columns converted to numbers."""
    used, columns = set(), []
    for i, h in enumerate(group["header"]):
        columns.append(unique(slug(h, f"col_{i + 1}"), used))
    width = len(columns)
    data = [list(r[:width]) + [""] * (width - len(r)) for _, r in group["rows"]]
    df = pd.DataFrame(data, columns=columns).astype(str)
    for col in df.columns:
        values = [v.strip() for v in df[col] if v.strip()]
        cleaned = [re.sub(r"[\s$,]", "", v) for v in values]
        if values and all(NUMBER_RE.match(v) for v in cleaned) and \
                not any(LEADING_ZERO_RE.match(v) for v in cleaned):
            nums = [to_number(v) if v.strip() else None for v in df[col]]
            if all(n is None or n.is_integer() for n in nums):
                df[col] = pd.array([None if n is None else int(n) for n in nums], dtype="Int64")
            else:
                df[col] = nums
        else:
            df[col] = [v if v.strip() else None for v in df[col]]
    df.insert(0, "_source_page", [p for p, _ in group["rows"]])
    return df, dict(zip(columns, group["header"]))


def table_name(group, used, n_in_doc):
    stem = slug(Path(group["doc_id"]).stem, "doc")
    if group["sheet"] and n_in_doc > 1:
        sheet = re.sub(r"^Sheet \d+: ", "", group["sheet"])
        stem = f"{stem}__{slug(sheet, 'sheet')}"[:MAX_NAME].rstrip("_")
    return unique(stem, used)


def document_domains():
    """doc_id -> branches (finance, tax, legal, operations) from classify.py's categories."""
    if not CLASSIFICATIONS_FILE.exists():
        return {}
    out = {}
    with CLASSIFICATIONS_FILE.open(encoding="utf-8") as f:
        for rec in map(json.loads, f):
            cats = rec["classification"].get("categories", [])
            out[rec["doc_id"]] = [d for c, d in CATEGORY_TO_DOMAIN.items() if c in cats]
    return out


def records_frames():
    """records.jsonl -> one DataFrame per (domain, record type); lists stored as JSON text."""
    if not RECORDS_FILE.exists():
        return {}
    groups = {}
    with RECORDS_FILE.open(encoding="utf-8") as f:
        for line in f:
            r = json.loads(line)
            key = (r.get("domain", "finance"), r["document_type"])
            groups.setdefault(key, []).append(
                {k: json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v
                 for k, v in r.items()})
    return {k: pd.DataFrame(rows) for k, rows in sorted(groups.items())}


def write_tables(con, tables, schema=None):
    """Write {name: DataFrame}; big inserts are batched for Postgres."""
    if not schema:
        raise RuntimeError("A PostgreSQL schema is required; SQLite support has been removed.")
    for name, df in tables.items():
        rows = max(1, 30_000 // max(len(df.columns), 1))
        df.to_sql(name, con, schema=schema, index=False, method="multi", chunksize=rows)


def build_tables():
    """All tables to write, plus the catalog rows describing them."""
    docs = load_documents()
    domains = document_domains()
    tables, catalog, used = {}, [], {"_catalog"}

    for doc_id, pages in docs.items():
        groups = collect_tables(doc_id, pages)
        for group in groups:
            df, original = table_frame(group)
            name = table_name(group, used, len(groups))
            tables[name] = df
            catalog.append({
                "table_name": name, "kind": "document_table",
                "domains": ", ".join(domains.get(doc_id, [])) or None, "doc_id": doc_id,
                "file_type": group["file_type"], "sheet": group["sheet"], "title": group["title"],
                "n_rows": len(df), "pages": f"{group['pages'][0]}-{group['pages'][-1]}",
                "columns": json.dumps(original, ensure_ascii=False),
                "source_url": group["source_url"]})

    for (domain, record_type), df in records_frames().items():
        name = unique(f"{domain}__{slug(record_type)}", used)
        tables[name] = df
        catalog.append({
            "table_name": name, "kind": "extracted_records", "domains": domain,
            "doc_id": None, "file_type": None, "sheet": None,
            "title": f"{domain} branch: {record_type} records from records.py "
                     f"(see review_flags / verification_status)",
            "n_rows": len(df), "pages": None,
            "columns": json.dumps({c: c for c in df.columns}), "source_url": None})
    tables["_catalog"] = pd.DataFrame(catalog)
    return tables, catalog


def main():
    raise SystemExit(
        "The legacy database snapshot builder is disabled. Run records.py to use "
        "the existing PostgreSQL database without rebuilding its schemas."
    )


if __name__ == "__main__":
    main()
