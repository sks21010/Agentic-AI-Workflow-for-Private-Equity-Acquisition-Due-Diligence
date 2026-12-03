"""Domain-specialized extraction roles used by the Tier A parent coordinator."""

import llm

SPECIALIST_INSTRUCTIONS = {
    "finance": """You are the finance diligence specialist. Preserve reporting periods, currency,
sign conventions, subtotal versus total distinctions, and the source's exact financial
meaning. Do not combine balances from different periods or currencies.""",
    "legal": """You are the legal diligence specialist. Preserve parties, dates, obligations,
conditions, exceptions, and the distinction between stated terms and interpretation.
Do not treat a proposal or draft as an executed agreement.""",
    "tax": """You are the tax diligence specialist. Keep tax, interest, penalties, tax periods,
jurisdictions, disputed amounts, and collection status distinct when the source does.
Do not infer that a filing or notice was paid or resolved.""",
    "operations": """You are the operations diligence specialist. Preserve departments, roles,
responsible parties, operational dates, and stated status. Do not infer completion or
business impact that the source does not state.""",
}

RECORD_TYPE_SPECIALIST = {
    "invoice": "finance",
    "payment": "finance",
    "financial_statement_line": "finance",
    "earnings_adjustment": "finance",
    "budget_variance": "finance",
    "bank_transaction": "finance",
    "payroll_line": "operations",
    "contract_terms": "legal",
    "tax_matter": "tax",
}

CATEGORY_SPECIALIST = {
    "tax": "tax",
    "legal": "legal",
    "financial": "finance",
    "operational": "operations",
}

SPECIALIST_PRIORITY = ("tax", "legal", "finance", "operations")


def specialist_for_record(record_type, categories=()):
    """Choose the helper from the parent's classified record type and categories."""
    value = getattr(record_type, "value", record_type)
    fixed = RECORD_TYPE_SPECIALIST.get(value)
    if fixed:
        return fixed
    by_category = {CATEGORY_SPECIALIST[category] for category in categories
                   if category in CATEGORY_SPECIALIST}
    return next((name for name in SPECIALIST_PRIORITY if name in by_category), "operations")


def selected_specialists(record_types, categories=()):
    """Return the child helper roles selected for a document, in stable order."""
    selected = {specialist_for_record(record_type, categories) for record_type in record_types}
    return [name for name in SPECIALIST_INSTRUCTIONS if name in selected]


def run_specialist(domain, system, user, schema, max_tokens):
    """Invoke one focused child inference using the existing provider and Pydantic schema."""
    if domain not in SPECIALIST_INSTRUCTIONS:
        raise ValueError(f"Unknown Tier A specialist {domain!r}.")
    specialist_system = SPECIALIST_INSTRUCTIONS[domain] + "\n\n" + system
    return llm.parse(specialist_system, user, schema, max_tokens=max_tokens)