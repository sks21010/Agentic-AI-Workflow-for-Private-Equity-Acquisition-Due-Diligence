"""Streamlit interface for the read-only Tier B diligence investigator."""

from collections import defaultdict
from html import escape
from pathlib import Path

import streamlit as st

import llm
from tier_b_agent import answer_question

HERE = Path(__file__).resolve().parent
DATA_DIR = HERE / "data" / "fab"
SUPPORTED_FILES = {".pdf", ".docx", ".xlsx", ".csv", ".pptx", ".eml",
                   ".png", ".jpg", ".jpeg", ".tif", ".tiff"}
SUGGESTIONS = [
    "Compare payroll across Payroll Summary, Management Accounts, and Earnings Schedule. Keep Jan-Nov, December, YTD, and the proposed CEO add-back distinct; cite each source and flag caveats.",
    "From Management_accounts_2025-12.xlsx, what are December and YTD payroll, and what source pages support them?",
    "From Earnings_schedule.xlsx, list each proposed add-back, its amount, recorded expense where available, and review flags.",
    "From Payroll_summary_2025.xlsx, what is Warehouse and fulfilment total paid by stored month and across Jan-Nov?",
]

st.set_page_config(page_title="Quick Equity", page_icon="Q", layout="wide")

st.markdown("""
<style>
:root {
    --room-bg: #edf2ef;
    --room-panel: #ffffff;
    --room-panel-raised: #f7faf8;
    --room-line: #d7e1dc;
    --room-text: #1c2b25;
    --room-muted: #61736b;
    --room-accent: #187761;
}
.stApp { background: var(--room-bg); color: var(--room-text); }
header[data-testid="stHeader"] { background: rgba(237, 242, 239, .94); }
[data-testid="stSidebar"] {
    background: #17241f;
    border-right: 1px solid #2d4037;
    color: #e8f0ec;
}
[data-testid="stSidebar"] > div:first-child { padding-top: 1rem; }
.block-container { max-width: 1440px; padding-top: 1.2rem; padding-bottom: 5rem; }
.room-brand { font-size: 11px; color: var(--room-accent); font-weight: 750; letter-spacing: 1.4px; }
.room-heading { font-size: 42px; line-height: 1.15; font-weight: 700; color: var(--room-text); margin: 0; text-align: center; }
.room-subheading { color: var(--room-muted); font-size: 13px; margin-top: 5px; }
.room-status {
    display: inline-block; border: 1px solid #b8d7ca; background: #e2f0e9;
    color: #225d49; border-radius: 999px; padding: 5px 10px; font-size: 12px;
}
.room-welcome { text-align: center; padding: 7vh 0 2vh; }
.room-welcome h2 { font-size: 25px; margin: 8px 0; color: var(--room-text); }
.room-welcome p { color: var(--room-muted); font-size: 14px; }
div[data-testid="stChatMessage"] {
  border: 1px solid var(--room-line); border-radius: 10px;
    background: var(--room-panel); color: var(--room-text); padding: 14px 16px; margin-bottom: 12px;
}
div[data-testid="stChatMessage"] [data-testid="stMarkdownContainer"],
div[data-testid="stChatMessage"] p,
div[data-testid="stChatMessage"] li { color: var(--room-text) !important; }
div[data-testid="stChatInput"] {
    background: #ffffff; border: 1px solid #cbd9d1; border-radius: 10px;
}
div[data-testid="stChatInput"] textarea,
div[data-testid="stChatInput"] textarea:focus {
    background: #ffffff !important; color: #1c2b25 !important;
    -webkit-text-fill-color: #1c2b25 !important; caret-color: #187761 !important;
}
div[data-testid="stChatInput"] textarea::placeholder {
    color: #6a7d74 !important; -webkit-text-fill-color: #6a7d74 !important;
    opacity: 1 !important;
}
div[data-testid="stSidebar"] input,
div[data-testid="stSidebar"] input:focus {
    background: #24352e !important; color: #edf4f0 !important;
    -webkit-text-fill-color: #edf4f0 !important;
}
div[data-testid="stSidebar"] input::placeholder {
    color: #bac9c1 !important; -webkit-text-fill-color: #bac9c1 !important;
    opacity: 1 !important;
}
div[data-testid="stSidebar"] label,
div[data-testid="stSidebar"] [data-testid="stMarkdownContainer"],
div[data-testid="stSidebar"] [data-testid="stCaptionContainer"] p { color: #d5e0da !important; }
button[kind="secondary"] {
    background: #ffffff; border-color: var(--room-line); color: var(--room-text);
    border-radius: 8px; min-height: 48px;
}
button[kind="secondary"]:hover { background: #e3efe8; border-color: #a9cbb9; color: #184a38; }
div[data-testid="stExpander"] {
    border: 1px solid var(--room-line); border-radius: 8px; background: var(--room-panel);
    color: var(--room-text);
}
.doc-row { color: #e3ece7; font-size: 13px; padding: 5px 2px; overflow-wrap: anywhere; }
.doc-ext { color: #91b9a7; font-size: 10px; text-transform: uppercase; margin-right: 7px; }
div[data-testid="stCaptionContainer"] p { color: var(--room-muted); }
</style>
""", unsafe_allow_html=True)


def _room_documents():
    if not DATA_DIR.exists():
        return []
    return sorted(path for path in DATA_DIR.rglob("*")
                  if path.is_file() and path.suffix.lower() in SUPPORTED_FILES)


def _render_room_sidebar(documents):
    with st.sidebar:
        st.markdown('<div class="room-brand">QUICKEQUITY</div>', unsafe_allow_html=True)
        st.markdown("### Diligence room")
        st.caption(f"{len(documents)} source files")
        search = st.text_input("Search room files", placeholder="Name or folder", label_visibility="collapsed")
        visible = [path for path in documents
                   if search.casefold() in path.relative_to(DATA_DIR).as_posix().casefold()]
        grouped = defaultdict(list)
        for path in visible:
            relative = path.relative_to(DATA_DIR)
            folder = relative.parts[0] if len(relative.parts) > 1 else "Other documents"
            grouped[folder].append((relative.name, relative.as_posix()))
        st.markdown("<div class='room-brand' style='margin:18px 0 8px'>ROOM FILES</div>",
                    unsafe_allow_html=True)
        if not visible:
            st.caption("No matching files.")
        for folder, files in sorted(grouped.items()):
            with st.expander(f"{folder}  ·  {len(files)}", expanded=bool(search)):
                for filename, relative in files:
                    suffix = Path(filename).suffix.lstrip(".")
                    st.markdown(
                        f"<div class='doc-row'><span class='doc-ext'>{escape(suffix)}</span>"
                        f"{escape(filename)}</div>",
                        unsafe_allow_html=True,
                    )


def _run_question(question):
    st.session_state.setdefault("conversation", []).append({"role": "user", "content": question})
    if not llm.CONFIG or not llm.model_for("B"):
        result = {"ok": False, "error": "Tier B is not configured with an LLM provider."}
    else:
        try:
            with st.spinner("Searching structured evidence..."):
                result = answer_question(question)
        except Exception as error:
            result = {"ok": False, "error": f"Investigation failed ({type(error).__name__})."}
    st.session_state.conversation.append({"role": "assistant", "result": result})


def _render_result(result):
    if not result.get("ok"):
        st.error(result.get("error", "Tier B could not complete the investigation."))
        return

    st.markdown(result["answer"])
    evidence = result.get("supporting_evidence", [])
    with st.expander(f"Supporting evidence · {len(evidence)}", expanded=bool(evidence)):
        if not evidence:
            st.caption("No supporting database records were returned.")
        for item in evidence:
            heading = item.get("table", "Database record")
            if item.get("record_id"):
                heading += f" · {item['record_id']}"
            with st.container(border=True):
                st.markdown(f"**{heading}**")
                source = item.get("source_document") or "Source path unavailable"
                page = item.get("source_page")
                st.caption(source + (f" · Page {page}" if page is not None else ""))
                if item.get("excerpt"):
                    st.write(item["excerpt"])
                if item.get("relevance"):
                    st.caption(item["relevance"])
    with st.expander("Calculation and scope"):
        st.write(result.get("calculation_or_sql_basis") or "Not provided.")
    for limitation in result.get("limitations", []):
        st.warning(limitation)


documents = _room_documents()
_render_room_sidebar(documents)

conversation = st.session_state.setdefault("conversation", [])
if not conversation:
    st.markdown("""
    <div class="room-welcome">
    <div class="room-heading">Quick Equity</div>
      <h2>Investigate the evidence</h2>
      <p>Ask a question about records already stored in PostgreSQL.</p>
    </div>
    """, unsafe_allow_html=True)
    st.markdown("<div class='room-brand' style='margin:10px 0'>SUGGESTED QUESTIONS</div>",
                unsafe_allow_html=True)
    left, right = st.columns(2)
    for index, suggestion in enumerate(SUGGESTIONS):
        column = left if index % 2 == 0 else right
        with column:
            if st.button(suggestion, key=f"suggestion_{index}", use_container_width=True):
                st.session_state.queued_question = suggestion
                st.rerun()

for message in st.session_state.conversation:
    with st.chat_message(message["role"]):
        if message["role"] == "user":
            st.write(message["content"])
        else:
            _render_result(message["result"])

queued_question = st.session_state.pop("queued_question", None)
question = st.chat_input("Ask about persisted diligence records...")
if queued_question or question:
    _run_question((queued_question or question).strip())
    st.rerun()