"""Read-only PostgreSQL tools bound to the Tier B role."""

import json
import time
from pathlib import Path

from pglast.parser import parse_sql_json
from pydantic import Field, ValidationError

from run_metrics import record_metrics
from tier_a_tools import (
    GetSchemaArguments,
    InspectJsonbArguments,
    SqlArguments,
    get_schema,
    inspect_jsonb_keys,
    read_sql,
)

HERE = Path(__file__).resolve().parent
METRICS_FILE = HERE / "parsed" / "tier_b_metrics.jsonl"
SYNTHETIC_INVOICE_SOURCE = "data_room/invoices/invoice_001.pdf"


class TierBReadArguments(SqlArguments):
    include_synthetic_fixture: bool = Field(
        default=False,
        description="Set true only when the analyst explicitly asks about the synthetic test invoice.",
    )

TIER_B_TOOL_SPECS = [
    {"type": "function", "function": {
        "name": "get_schema",
        "description": "Discover live PostgreSQL columns and types; optionally filter by schema and table.",
        "parameters": GetSchemaArguments.model_json_schema(),
    }},
    {"type": "function", "function": {
        "name": "inspect_jsonb_keys",
        "description": "List existing keys in a table's details JSONB column.",
        "parameters": InspectJsonbArguments.model_json_schema(),
    }},
    {"type": "function", "function": {
        "name": "read_sql",
        "description": "Execute one read-only SELECT and return bounded results. Exclude the known synthetic invoice unless the analyst explicitly asks about it.",
        "parameters": TierBReadArguments.model_json_schema(),
    }},
]

_ARGUMENT_MODELS = {
    "get_schema": GetSchemaArguments,
    "inspect_jsonb_keys": InspectJsonbArguments,
    "read_sql": TierBReadArguments,
}


def _get_schema(schema=None, table=None):
    return get_schema(schema=schema, table=table, tier="B")


def _inspect_jsonb_keys(schema, table):
    return inspect_jsonb_keys(schema, table, tier="B")


def _read_sql(query, include_synthetic_fixture=False):
    if not include_synthetic_fixture:
        exclusion_error = _require_synthetic_invoice_exclusion(query)
        if exclusion_error:
            return {"ok": False, "error": exclusion_error}
    return read_sql(query, tier="B")


def _contains_invoice_table(node):
    if isinstance(node, dict):
        if "SelectStmt" in node:
            return False
        table = node.get("RangeVar")
        if table and table.get("relname", "").lower() == "invoices":
            schema = table.get("schemaname")
            return schema is None or schema.lower() == "accounting"
        return any(_contains_invoice_table(value) for value in node.values())
    if isinstance(node, list):
        return any(_contains_invoice_table(value) for value in node)
    return False


def _mandatory_and_terms(node):
    boolean = node.get("BoolExpr") if isinstance(node, dict) else None
    if boolean and boolean.get("boolop") == "AND_EXPR":
        terms = []
        for argument in boolean.get("args", []):
            terms.extend(_mandatory_and_terms(argument))
        return terms
    return [node]


def _is_fixture_exclusion(node):
    expression = node.get("A_Expr") if isinstance(node, dict) else None
    if not expression:
        return False
    operator = [part.get("String", {}).get("sval") for part in expression.get("name", [])]
    if operator not in (["<>"], ["!="]):
        return False
    left = expression.get("lexpr", {}).get("ColumnRef", {}).get("fields", [])
    right = expression.get("rexpr", {}).get("A_Const", {}).get("sval", {}).get("sval")
    left_names = [part.get("String", {}).get("sval", "").lower() for part in left]
    return bool(left_names and left_names[-1] == "source_document"
                and right == SYNTHETIC_INVOICE_SOURCE)


def _require_synthetic_invoice_exclusion(query):
    tree = json.loads(parse_sql_json(query))
    pending = [tree]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            select = node.get("SelectStmt")
            if select is not None:
                if _contains_invoice_table(select.get("fromClause", [])):
                    where = select.get("whereClause")
                    if not any(_is_fixture_exclusion(term) for term in _mandatory_and_terms(where)):
                        return (
                            "Queries against accounting.invoices must exclude the synthetic "
                            f"test row with source_document <> '{SYNTHETIC_INVOICE_SOURCE}', "
                            "unless include_synthetic_fixture is explicitly true."
                        )
                pending.extend(select.values())
            else:
                pending.extend(node.values())
        elif isinstance(node, list):
            pending.extend(node)
    return None


_FUNCTIONS = {
    "get_schema": _get_schema,
    "inspect_jsonb_keys": _inspect_jsonb_keys,
    "read_sql": _read_sql,
}


def call_tier_b_tool(name, arguments, *, allow_synthetic_fixture=False):
    """Validate and dispatch one Tier B read-only tool request."""
    started = time.monotonic()
    try:
        if name not in _FUNCTIONS:
            result = {"ok": False, "error": f"Unknown or unauthorized Tier B tool {name!r}."}
        else:
            if isinstance(arguments, str):
                arguments = json.loads(arguments or "{}")
            parsed = _ARGUMENT_MODELS[name].model_validate(arguments)
            validated_arguments = parsed.model_dump(by_alias=True)
            if (name == "read_sql" and validated_arguments.get("include_synthetic_fixture")
                    and not allow_synthetic_fixture):
                result = {"ok": False, "error":
                          "Fixture access is allowed only when the analyst explicitly asks about the synthetic invoice."}
            else:
                result = _FUNCTIONS[name](**validated_arguments)
    except (ValidationError, json.JSONDecodeError, TypeError) as error:
        result = {"ok": False, "error": str(error)[:400]}
    except Exception as error:
        result = {"ok": False, "error": f"{type(error).__name__}: {str(error)[:300]}"}

    succeeded = bool(result and result.get("ok"))
    record_metrics(
        log_path=METRICS_FILE,
        sql_tool_calls=1,
        sql_failures=0 if succeeded else 1,
        tool_name=name,
        duration_ms=round((time.monotonic() - started) * 1000, 1),
        phase="tier_b_investigation",
    )
    return json.dumps(result, ensure_ascii=False, default=str)
