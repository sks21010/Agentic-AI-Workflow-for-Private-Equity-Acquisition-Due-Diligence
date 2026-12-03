"""PostgreSQL tools available to the Tier A structuring agent."""

import json
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import psycopg
from pglast import parse_sql
from pglast.parser import parse_sql_json
from psycopg import sql
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from postgres_connection import get_connection
from run_metrics import record_metrics

HERE = Path(__file__).resolve().parent
PROPOSALS_FILE = HERE / "parsed" / "tier_a_schema_proposals.jsonl"
ALLOWED_SCHEMAS = ("accounting", "legal", "fundamentals", "operations", "tax")
MAX_ROWS = 200
MAX_RESULT_BYTES = 100_000
STATEMENT_TIMEOUT_MS = 30_000
IDENTIFIER_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
READ_FUNCTIONS = {
    "abs", "avg", "coalesce", "count", "date_part", "date_trunc", "greatest",
    "jsonb_array_elements", "jsonb_array_elements_text", "jsonb_each", "jsonb_each_text",
    "jsonb_extract_path_text", "jsonb_object_keys", "jsonb_typeof", "least", "lower",
    "max", "min", "nullif", "round", "sum", "to_char", "upper",
}
_LOG_LOCK = threading.Lock()


class ToolArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class GetSchemaArguments(ToolArguments):
    schema_name: str | None = Field(default=None, alias="schema", description="Optional schema name")
    table: str | None = Field(default=None, description="Optional table name")


class InspectJsonbArguments(ToolArguments):
    schema_name: str = Field(alias="schema", description="Schema containing the table")
    table: str = Field(description="Table whose details JSONB keys should be inspected")


class SqlArguments(ToolArguments):
    query: str = Field(description="One PostgreSQL statement generated for this task")


class ProposalArguments(ToolArguments):
    query: str = Field(description="Proposed DDL; it will be logged, never executed")
    reason: str = Field(description="Why the current schema is insufficient")


ARGUMENT_MODELS = {
    "get_schema": GetSchemaArguments,
    "inspect_jsonb_keys": InspectJsonbArguments,
    "read_sql": SqlArguments,
    "write_sql": SqlArguments,
    "propose_schema_change": ProposalArguments,
}

TIER_A_TOOL_SPECS = [
    {"type": "function", "function": {
        "name": "get_schema",
        "description": "Discover live PostgreSQL columns and types. Call before selecting target tables; optionally filter by schema and table.",
        "parameters": GetSchemaArguments.model_json_schema(),
    }},
    {"type": "function", "function": {
        "name": "inspect_jsonb_keys",
        "description": "List existing keys in a table's details JSONB column before choosing supplementary attributes.",
        "parameters": InspectJsonbArguments.model_json_schema(),
    }},
    {"type": "function", "function": {
        "name": "read_sql",
        "description": "Execute one read-only SELECT query and return bounded results. Use to check existing evidence and prevent duplicate inserts.",
        "parameters": SqlArguments.model_json_schema(),
    }},
    {"type": "function", "function": {
        "name": "write_sql",
        "description": "Execute one INSERT or scoped UPDATE using Tier A credentials. Successful statements commit; failed statements roll back.",
        "parameters": SqlArguments.model_json_schema(),
    }},
    {"type": "function", "function": {
        "name": "propose_schema_change",
        "description": "Log a single DDL proposal and rationale for human review. This tool never executes DDL.",
        "parameters": ProposalArguments.model_json_schema(),
    }},
]


def _append_jsonl(path, record):
    path.parent.mkdir(parents=True, exist_ok=True)
    with _LOG_LOCK, path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")


def _error_message(error):
    message = getattr(error, "diag", None)
    message = getattr(message, "message_primary", None) or str(error)
    return message.replace("\n", " ")[:400]


def _set_statement_timeout(conn):
    conn.execute("SELECT set_config('statement_timeout', %s, true)",
                 (f"{STATEMENT_TIMEOUT_MS}ms",))


def _one_statement(query):
    try:
        statements = parse_sql(query)
    except Exception as error:
        raise ValueError(f"SQL could not be parsed: {error}") from error
    if len(statements) != 1:
        raise ValueError("Exactly one SQL statement is allowed.")
    return statements[0].stmt


def _validate_read_functions(query):
    """Reject arbitrary function execution in SELECTs; allow common pure built-ins."""
    tree = json.loads(parse_sql_json(query))
    pending = [tree]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            call = node.get("FuncCall")
            if call:
                parts = [part["String"]["sval"] for part in call["funcname"]]
                function = parts[-1].lower()
                if function not in READ_FUNCTIONS or (len(parts) > 1 and parts[-2].lower() != "pg_catalog"):
                    raise ValueError(f"Function {'.'.join(parts)} is not allowed in read_sql.")
            pending.extend(node.values())
        elif isinstance(node, list):
            pending.extend(node)


def _run_read(query, tier="A"):
    statement = _one_statement(query)
    if type(statement).__name__ != "SelectStmt":
        return {"ok": False, "error": "Only SELECT queries are allowed."}
    _validate_read_functions(query)

    with get_connection(tier) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        _set_statement_timeout(conn)
        cursor = conn.execute(query, prepare=True)
        columns = [column.name for column in cursor.description or ()]
        rows, used_bytes, truncated = [], 0, False
        for row in cursor:
            if len(rows) >= MAX_ROWS:
                truncated = True
                break
            compact = json.loads(json.dumps(row, default=str))
            size = len(json.dumps(compact, ensure_ascii=False).encode("utf-8"))
            if used_bytes + size > MAX_RESULT_BYTES:
                truncated = True
                break
            rows.append(compact)
            used_bytes += size
    return {"ok": True, "columns": columns, "rows": rows,
            "row_count": len(rows), "truncated": truncated}


def get_schema(schema=None, table=None, *, tier="A"):
    if schema and schema not in ALLOWED_SCHEMAS:
        return {"ok": False, "error": f"Unknown schema {schema!r}."}
    if table and not IDENTIFIER_RE.fullmatch(table):
        return {"ok": False, "error": "Invalid table identifier."}
    query = """
        SELECT table_schema, table_name, column_name,
               data_type, is_nullable
        FROM information_schema.columns
        WHERE table_schema = ANY(%s)
    """
    params = [list(ALLOWED_SCHEMAS)]
    if schema:
        query += " AND table_schema = %s"
        params.append(schema)
    if table:
        query += " AND table_name = %s"
        params.append(table)
    query += " ORDER BY table_schema, table_name, ordinal_position"

    try:
        with get_connection(tier) as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            _set_statement_timeout(conn)
            columns = conn.execute(query, params).fetchall()
        grouped = {}
        for schema_name, table_name, column_name, data_type, nullable in columns:
            grouped.setdefault(f"{schema_name}.{table_name}", []).append({
                "name": column_name, "type": data_type, "nullable": nullable == "YES"})
        tables = [{"table": name, "columns": fields} for name, fields in grouped.items()]
        return {"ok": True, "tables": tables, "table_count": len(tables)}
    except (psycopg.Error, OSError) as error:
        return {"ok": False, "error": _error_message(error)}


def _valid_jsonb_target(schema, table, tier="A"):
    if schema not in ALLOWED_SCHEMAS or not IDENTIFIER_RE.fullmatch(table):
        return False
    with get_connection(tier) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        _set_statement_timeout(conn)
        row = conn.execute(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_schema = %s AND table_name = %s "
            "AND column_name = 'details' AND data_type = 'jsonb'",
            (schema, table),
        ).fetchone()
    return row is not None


def inspect_jsonb_keys(schema, table, *, tier="A"):
    try:
        if not _valid_jsonb_target(schema, table, tier):
            return {"ok": False, "error": "The requested table or JSONB details column was not found."}
        statement = sql.SQL("""
            SELECT DISTINCT key
            FROM {}.{}
            CROSS JOIN LATERAL
                jsonb_object_keys(
                    CASE
                        WHEN jsonb_typeof(details) = 'object'
                        THEN details
                        ELSE '{{}}'::jsonb
                    END
                ) AS k(key)
            ORDER BY key
        """).format(sql.Identifier(schema), sql.Identifier(table))
        with get_connection(tier) as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            _set_statement_timeout(conn)
            keys = [row[0] for row in conn.execute(statement).fetchall()]
        return {"ok": True, "schema": schema, "table": table, "keys": keys}
    except (psycopg.Error, OSError, ValueError) as error:
        return {"ok": False, "error": _error_message(error)}


def read_sql(query, *, tier="A"):
    try:
        return _run_read(query, tier)
    except (psycopg.Error, OSError, ValueError) as error:
        return {"ok": False, "error": _error_message(error)}


def write_sql(query):
    try:
        statement = _one_statement(query)
        statement_type = type(statement).__name__
        if statement_type not in ("InsertStmt", "UpdateStmt"):
            return {"ok": False, "error": "Only INSERT and UPDATE statements are allowed."}
        if statement_type == "UpdateStmt" and statement.whereClause is None:
            return {"ok": False, "error": "UPDATE requires a WHERE clause."}

        with get_connection("A") as conn:
            _set_statement_timeout(conn)
            cursor = conn.execute(query, prepare=True)
            columns = [column.name for column in cursor.description or ()]
            returned, used_bytes, truncated = [], 0, False
            if cursor.description:
                for row in cursor:
                    if len(returned) >= MAX_ROWS:
                        truncated = True
                        break
                    compact = json.loads(json.dumps(row, default=str))
                    size = len(json.dumps(compact, ensure_ascii=False).encode("utf-8"))
                    if used_bytes + size > MAX_RESULT_BYTES:
                        truncated = True
                        break
                    returned.append(compact)
                    used_bytes += size
        return {"ok": True, "affected_rows": cursor.rowcount,
                "columns": columns, "rows": returned, "truncated": truncated}
    except (psycopg.Error, OSError, ValueError) as error:
        return {"ok": False, "error": _error_message(error)}


def propose_schema_change(query, reason):
    try:
        statement = _one_statement(query)
        if type(statement).__name__ not in ("CreateStmt", "AlterTableStmt", "IndexStmt"):
            return {"ok": False, "error": "Only CREATE, ALTER TABLE, or CREATE INDEX proposals are accepted."}
        proposal_id = str(uuid.uuid4())
        _append_jsonl(PROPOSALS_FILE, {
            "proposal_id": proposal_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "status": "pending_human_review",
            "query": query,
            "reason": reason,
        })
        return {"ok": True, "proposal_id": proposal_id,
                "status": "pending_human_review", "executed": False}
    except (OSError, ValueError) as error:
        return {"ok": False, "error": str(error)[:400]}


_TOOLS = {
    "get_schema": get_schema,
    "inspect_jsonb_keys": inspect_jsonb_keys,
    "read_sql": read_sql,
    "write_sql": write_sql,
    "propose_schema_change": propose_schema_change,
}


def call_tier_a_tool(name, arguments):
    started = time.monotonic()
    result = None
    try:
        if name not in _TOOLS:
            result = {"ok": False, "error": f"Unknown Tier A tool {name!r}."}
        else:
            if isinstance(arguments, str):
                arguments = json.loads(arguments or "{}")
            parsed = ARGUMENT_MODELS[name].model_validate(arguments)
            result = _TOOLS[name](**parsed.model_dump(by_alias=True))
    except (ValidationError, json.JSONDecodeError, TypeError) as error:
        result = {"ok": False, "error": str(error)[:400]}
    except Exception as error:
        result = {"ok": False, "error": f"{type(error).__name__}: {str(error)[:300]}"}

    succeeded = bool(result and result.get("ok"))
    proposal_logged = name == "propose_schema_change" and succeeded
    record_metrics(sql_tool_calls=1, sql_failures=0 if succeeded else 1,
                   schema_proposals=1 if proposal_logged else 0,
                   human_review_requests=1 if proposal_logged else 0,
                   tool_name=name, duration_ms=round((time.monotonic() - started) * 1000, 1))
    return json.dumps(result, ensure_ascii=False, default=str)