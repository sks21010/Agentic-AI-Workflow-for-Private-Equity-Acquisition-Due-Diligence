"""Parse local documents into page records for classification and extraction.

Source: the Finance Agents Benchmark (FAB), github.com/SecondState-ai/finance-agents-benchmark
        folder tasks/meridian/data-room (fictional company; data licensed CC BY 4.0).
Only the data room is downloaded - never the benchmark's tasks, rubrics or results.

For each document the parser keeps:
  - doc_id       the original document identifier (its path in the data room)
  - file_path    where the file lives on disk, and source_url (GitHub, pinned to a commit)
  - page         page number: PDF pages, Word page breaks, PowerPoint slides; spreadsheet
                 and CSV tables are split into pages of ROWS_PER_PAGE rows
  - tables       extracted as rows and rendered as Markdown tables

Formats: .pdf .docx .xlsx .csv .pptx .eml (+ images for OCR)

Text and table extraction use local Python libraries. Scanned pages and standalone
images use Tesseract OCR when its executable is installed. PDF pages with detected
visual objects, embedded Word/PowerPoint images, and standalone images also use the
configured vision-capable LLM when available. Model observations remain separate from
source text and are marked for human verification. Without either OCR or a vision
provider, the page is retained with an explicit review flag; visual understanding is
best-effort, not universal.

Run:  python parse.py [--file data/fab/path/to/document]
Out:  data/meridian/           the raw documents (+ SOURCE.json with the pinned commit)
      parsed/<doc>.md          one readable file per document
      parsed/pages.jsonl       one record per page, with all the metadata
"""

import hashlib
import html
import io
import json
import os
import re
import shutil
from email import policy
from email.parser import BytesParser
from pathlib import Path
from urllib.parse import quote

import pandas as pd
import pdfplumber
import requests
from docx import Document
from docx.table import Table
from docx.text.paragraph import Paragraph
from docx.oxml.ns import qn
from PIL import Image
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE
from pydantic import BaseModel, Field

# ---------------------------------------------------------------- settings
OWNER = "SecondState-ai"
REPO = "finance-agents-benchmark"
REF = "main"                              # branch, tag or commit to download
REMOTE_FOLDER = "tasks/meridian/data-room"

HERE = Path(__file__).resolve().parent
DATA_DIR = HERE / "data" / "meridian"     # raw documents are downloaded here
OUT_DIR = HERE / "parsed"                 # readable output goes here
SOURCE_FILE = DATA_DIR / "SOURCE.json"    # which commit the documents came from

ROWS_PER_PAGE = 200                       # table rows per "page" for spreadsheets / CSVs
OCR_DPI = 300                             # resolution used to render scanned PDF pages
MIN_TEXT_CHARS = 25                       # a PDF page with less text than this is "scanned"
VISION_MAX_EDGE = 1600                    # resize visual pages before sending to the provider

DOC_TYPES = {".pdf", ".docx", ".xlsx", ".csv", ".pptx", ".eml",
             ".png", ".jpg", ".jpeg", ".tif", ".tiff"}
API = f"https://api.github.com/repos/{OWNER}/{REPO}"
RAW = f"https://raw.githubusercontent.com/{OWNER}/{REPO}"


# ================================================================ download
def _git_blob_sha(path):
    """The SHA GitHub uses for a file's contents, to tell whether a local copy is current."""
    data = path.read_bytes()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def download_data_room(local=DATA_DIR):
    """Download the data-room folder at REF into `local`; unchanged files are skipped.

    Uses two GitHub API calls (resolve the commit, list the tree) and then plain file
    downloads, so it stays well inside GitHub's limit for anonymous requests. Set
    GITHUB_TOKEN to raise that limit if needed.
    """
    session = requests.Session()
    if os.environ.get("GITHUB_TOKEN"):
        session.headers["Authorization"] = f"Bearer {os.environ['GITHUB_TOKEN']}"

    commit = session.get(f"{API}/commits/{REF}", timeout=30)
    commit.raise_for_status()
    commit = commit.json()["sha"]
    tree = session.get(f"{API}/git/trees/{commit}?recursive=1", timeout=60)
    tree.raise_for_status()
    tree = tree.json()
    if tree.get("truncated"):
        raise RuntimeError("GitHub truncated the file list; the repository is too large to list.")

    prefix = REMOTE_FOLDER.rstrip("/") + "/"
    files = [x for x in tree["tree"] if x["type"] == "blob" and x["path"].startswith(prefix)]
    files += [x for x in tree["tree"] if x["path"] == "LICENSE-DATA"]     # data licence
    local = Path(local)
    fetched = 0
    for item in files:
        rel = item["path"][len(prefix):] if item["path"].startswith(prefix) else item["path"]
        target = local / rel
        if target.exists() and _git_blob_sha(target) == item["sha"]:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        resp = session.get(f"{RAW}/{commit}/{quote(item['path'])}", timeout=120)
        resp.raise_for_status()
        target.write_bytes(resp.content)
        fetched += 1
        print(f"  downloaded {rel}")

    SOURCE_FILE.write_text(json.dumps({
        "repository": f"https://github.com/{OWNER}/{REPO}", "ref": REF, "commit": commit,
        "folder": REMOTE_FOLDER, "license": "data: CC BY 4.0 (see LICENSE-DATA)",
        "files": [{"path": x["path"], "bytes": x.get("size"), "git_sha": x["sha"]} for x in files],
    }, indent=2), encoding="utf-8")
    print(f"  {len(files)} files at commit {commit[:10]} ({fetched} downloaded, "
          f"{len(files) - fetched} already current)")
    return commit


def source_commit():
    if SOURCE_FILE.exists():
        return json.loads(SOURCE_FILE.read_text())["commit"]
    return REF


def github_url(doc_id, commit):
    return f"https://github.com/{OWNER}/{REPO}/blob/{commit}/{REMOTE_FOLDER}/{quote(doc_id)}"


# ================================================================ helpers
def clean(value):
    """Cell/paragraph value -> tidy string ('' for empty, 8320000.0 -> '8320000')."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, pd.Timestamp):
        value = value.date().isoformat() if value == value.normalize() else value.isoformat()
    return re.sub(r"\s+", " ", str(value)).strip()


def to_markdown(rows):
    """List of rows (first row = header) -> Markdown table."""
    rows = [[clean(c).replace("|", "\\|") for c in row] for row in rows if any(clean(c) for c in row)]
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    lines = ["| " + " | ".join(rows[0]) + " |", "|" + "---|" * width]
    lines += ["| " + " | ".join(r) + " |" for r in rows[1:]]
    return "\n".join(lines)


class VisualTable(BaseModel):
    title: str = ""
    headers: list[str] = Field(default_factory=list)
    rows: list[list[str]] = Field(default_factory=list)


class VisualExtraction(BaseModel):
    visual_type: str
    description: str
    visible_text: list[str] = Field(default_factory=list)
    tables: list[VisualTable] = Field(default_factory=list)
    uncertainties: list[str] = Field(default_factory=list)


def page_record(page, label, method, text, tables, visual_observations=None,
                review_flags=None):
    return {"page": page, "page_label": label, "method": method,
            "text": text.strip(), "tables": tables,
            "visual_observations": visual_observations,
            "review_flags": review_flags or []}


def table_pages(first_page, label, preamble, header, rows):
    """A table as one page, or split into pages of ROWS_PER_PAGE rows (header repeated)."""
    if len(rows) <= ROWS_PER_PAGE:
        text = f"{preamble}\n\n{to_markdown([header] + rows)}" if preamble else to_markdown([header] + rows)
        return [page_record(first_page, label, "text", text, [[header] + rows])]
    pages = []
    for i in range(0, len(rows), ROWS_PER_PAGE):
        block = rows[i:i + ROWS_PER_PAGE]
        part = f"{label} (rows {i + 1}-{i + len(block)} of {len(rows)})"
        body = to_markdown([header] + block)
        text = f"{preamble}\n\n{body}" if preamble else body
        pages.append(page_record(first_page + len(pages), part, "text", text, [[header] + block]))
    return pages


# ================================================================ OCR
def ocr_backend():
    return "tesseract" if shutil.which("tesseract") else "none"


def ocr(image):
    """Return (method, text) for a PIL image, using Tesseract if it is installed."""
    if ocr_backend() == "tesseract":
        import pytesseract
        return "ocr_tesseract", pytesseract.image_to_string(image)
    return "ocr_unavailable", ""


VISION_SYSTEM = """You inspect a page image from a financial diligence data room.
Report only information visibly present. For charts, identify the chart type, title,
axis labels, legend, and exact data labels when readable. Do not estimate values from
visual position or invent points. For diagrams, describe only visible labels and links.
Return uncertainties whenever text or values are not legible. These observations will
be shown separately from source text and must not be presented as verified evidence."""


def _image_payload(image):
    image = image.convert("RGB")
    image.thumbnail((VISION_MAX_EDGE, VISION_MAX_EDGE))
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=85, optimize=True)
    return buffer.getvalue()


def _visual_observation(image, doc_id, page_number):
    import llm

    if not llm.CONFIG or not llm.CONFIG.get("model"):
        return None, "No LLM provider configured for visual understanding."
    try:
        parsed, _ = llm.parse_visual(
            VISION_SYSTEM,
            f"Inspect page {page_number} of {doc_id}. Transcribe chart/table values only "
            "when they are explicitly legible. Mark uncertain values rather than guessing.",
            _image_payload(image),
            "image/jpeg",
            VisualExtraction,
            max_tokens=3000,
        )
        return parsed.model_dump(mode="json"), None
    except Exception as error:
        return None, f"Visual model failed: {type(error).__name__}: {error}"[:300]


def _visual_candidate(page):
    """Conservative PDF visual heuristic: raster images or nontrivial vector drawings."""
    return bool(page.images) or len(page.curves) >= 3 or len(page.rects) >= 8


def _page_image(page, resolution=150):
    return page.to_image(resolution=resolution).original


# ================================================================ PDF
COL_GAP = 10       # points; a wider gap between words starts a new table column
MIN_COLS = 3       # a run of lines with at least this many cells is treated as a table


def _pdf_lines(page):
    """Group words into lines, then split each line into cells at wide gaps."""
    words = sorted(page.extract_words(), key=lambda w: (round(w["top"]), w["x0"]))
    lines = []
    for w in words:
        if lines and abs(w["top"] - lines[-1][0]["top"]) < 3:
            lines[-1].append(w)
        else:
            lines.append([w])
    result = []
    for ws in lines:
        ws.sort(key=lambda w: w["x0"])
        cells = [[ws[0]]]
        for prev, w in zip(ws, ws[1:]):
            if w["x0"] - prev["x1"] > COL_GAP:
                cells.append([w])
            else:
                cells[-1].append(w)
        result.append({
            "top": ws[0]["top"], "bottom": max(w["bottom"] for w in ws),
            "cells": [{"x0": c[0]["x0"], "x1": c[-1]["x1"],
                       "text": " ".join(w["text"] for w in c)} for c in cells],
        })
    return result


def _build_table(block):
    """Align the cells of a block of lines into columns (header wraps are merged)."""
    columns = max(block, key=lambda l: len(l["cells"]))["cells"]

    def column_of(cell):
        overlaps = [min(cell["x1"], c["x1"]) - max(cell["x0"], c["x0"]) for c in columns]
        best = max(range(len(columns)), key=lambda i: overlaps[i])
        if overlaps[best] > 0:
            return best
        return min(range(len(columns)), key=lambda i: abs(columns[i]["x0"] - cell["x0"]))

    rows = []
    for line in block:
        row = [""] * len(columns)
        for cell in line["cells"]:
            i = column_of(cell)
            row[i] = f"{row[i]} {cell['text']}".strip()
        if line.get("continuation") and rows:            # wrapped text, e.g. "Amount" / "(USD)"
            rows[-1] = [f"{a} {b}".strip() for a, b in zip(rows[-1], row)]
        else:
            rows.append(row)
    return rows


def _pdf_page_content(page):
    """Return (text with tables inlined as Markdown, list of tables)."""
    lines = _pdf_lines(page)
    parts, tables, block = [], [], []

    def close_block():
        if len(block) >= 2:
            rows = _build_table(block)
            tables.append(rows)
            parts.append("\n" + to_markdown(rows) + "\n")
        else:
            parts.extend(" ".join(c["text"] for c in l["cells"]) for l in block)
        block.clear()

    for line in lines:
        if len(line["cells"]) >= MIN_COLS:
            block.append(line)
        elif block and line["top"] - block[-1]["bottom"] < 6:  # short line hugging a table row
            block.append({**line, "continuation": True})
        else:
            close_block()
            parts.append(" ".join(c["text"] for c in line["cells"]))
    close_block()
    return "\n".join(parts), tables


def parse_pdf(path):
    """Extract PDF text/tables, with OCR and selective visual analysis for charts/scans."""
    pages = []
    with pdfplumber.open(path) as pdf:
        for n, page in enumerate(pdf.pages, start=1):
            text, tables = _pdf_page_content(page)
            method, visual, flags = "text", None, []
            if len(text.strip()) < MIN_TEXT_CHARS and page.images:   # scanned page
                image = _page_image(page, resolution=OCR_DPI)
                method, text = ocr(image)
                tables = []
            elif _visual_candidate(page):
                image = _page_image(page)
            else:
                image = None

            if image is not None and _visual_candidate(page):
                visual, error = _visual_observation(image, path.name, n)
                if visual:
                    method = f"{method}+vision_llm" if method != "text" else "text+vision_llm"
                    flags.append("Visual interpretation is model-generated; verify against the original page.")
                else:
                    flags.append(error or "Visual content could not be interpreted.")
            pages.append(page_record(n, f"Page {n}", method, text, tables,
                                     visual_observations=visual, review_flags=flags))
    return pages


# ================================================================ Word
def _docx_page_breaks(paragraph):
    """Number of page breaks inside a paragraph (manual + Word's last rendered breaks)."""
    xml = paragraph._p
    manual = xml.xpath('.//w:br[@w:type="page"]')
    rendered = xml.xpath(".//w:lastRenderedPageBreak")
    return len(manual) + len(rendered)


def parse_docx(path):
    """Walk paragraphs and tables in order; inspect embedded images page by page.

    Word files do not store page numbers. They come from page breaks and from the
    break positions Word saved the last time it laid out the document, so they are
    approximate; a file with no breaks is reported as a single page.
    """
    doc = Document(path)
    pages, page, lines, tables, visuals, flags = [], 1, [], [], [], []

    def flush():
        pages.append(page_record(page, f"Page {page}",
                                 "vision_llm" if visuals else "text",
                                 "\n\n".join(lines), list(tables),
                                 visual_observations=list(visuals) or None,
                                 review_flags=list(flags)))

    for child in doc.element.body.iterchildren():
        tag = child.tag.split("}")[-1]
        if tag == "p":
            para = Paragraph(child, doc)
            breaks = _docx_page_breaks(para)
            if breaks and (lines or tables):
                flush()
                page, lines, tables, visuals, flags = page + breaks, [], [], [], []
            text = para.text.strip()
            for blip in para._p.xpath('.//a:blip'):
                relationship = blip.get(qn("r:embed"))
                try:
                    image_bytes = doc.part.related_parts[relationship].blob
                    with Image.open(io.BytesIO(image_bytes)) as source:
                        observation, error = _visual_observation(source, path.name, page)
                    if observation:
                        visuals.append(observation)
                        flags.append("Embedded Word image was interpreted by an LLM; verify against the original.")
                    elif error:
                        flags.append(error)
                except Exception as error:
                    flags.append(f"Embedded Word image could not be processed: {type(error).__name__}")
            if not text:
                continue
            style = (para.style.name or "") if para.style is not None else ""
            level = re.match(r"Heading (\d)", style)
            if level:
                text = "#" * (int(level.group(1)) + 1) + " " + text
            elif style == "Title":
                text = "# " + text
            elif "List" in style:
                text = "- " + text
            lines.append(text)
        elif tag == "tbl":
            rows = [[cell.text for cell in row.cells] for row in Table(child, doc).rows]
            tables.append(rows)
            lines.append(to_markdown(rows))
    flush()
    return pages


# ================================================================ spreadsheets
def parse_xlsx(path):
    """Each sheet: title rows above the header stay as text; the rest is a table.

    Sheets longer than ROWS_PER_PAGE rows are split over several pages.
    """
    pages = []
    sheets = pd.read_excel(path, sheet_name=None, header=None)
    for n, (name, df) in enumerate(sheets.items(), start=1):
        df = df.dropna(how="all").dropna(axis=1, how="all")
        rows = [[clean(v) for v in row] for row in df.itertuples(index=False)]
        width = df.shape[1]
        label = f"Sheet {n}: {name}"
        header = next((i for i, r in enumerate(rows) if width > 1 and all(r)), None)
        if header is None:                                   # text-only sheet
            text = "\n".join(c for r in rows for c in r if c)
            pages.append(page_record(len(pages) + 1, label, "text", text, []))
        else:
            title = "\n".join(c for r in rows[:header] for c in r if c)
            pages += table_pages(len(pages) + 1, label, title, rows[header], rows[header + 1:])
    return pages


def parse_csv(path):
    """A CSV is one table, split into pages of ROWS_PER_PAGE rows."""
    df = pd.read_csv(path, dtype=str, keep_default_na=False)
    rows = [[clean(v) for v in row] for row in df.itertuples(index=False)]
    return table_pages(1, "Table", "", [clean(c) for c in df.columns], rows)


# ================================================================ PowerPoint
def _shapes(shapes):
    """All shapes on a slide, including those inside groups."""
    for shape in shapes:
        if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
            yield from _shapes(shape.shapes)
        else:
            yield shape


def parse_pptx(path):
    """One page per slide: text, tables, embedded chart data, and visual observations."""
    pages = []
    for n, slide in enumerate(Presentation(path).slides, start=1):
        parts, tables, visuals, flags = [], [], [], []
        title = slide.shapes.title
        for shape in _shapes(slide.shapes):
            if shape.has_chart:
                chart = shape.chart
                chart_title = chart.chart_title.text_frame.text if chart.has_title else ""
                series = list(chart.series)
                categories = []
                if chart.plots:
                    categories = [category.label for category in chart.plots[0].categories]
                row_count = max((len(item.values) for item in series), default=0)
                if not categories:
                    categories = [str(index + 1) for index in range(row_count)]
                headers = ["Category"] + [item.name or f"Series {index + 1}"
                                           for index, item in enumerate(series)]
                rows = [[categories[index] if index < len(categories) else str(index + 1)] +
                        [clean(item.values[index]) if index < len(item.values) else ""
                         for item in series]
                        for index in range(row_count)]
                chart_table = [headers] + rows
                tables.append(chart_table)
                parts.append((f"{chart_title}\n\n" if chart_title else "") + to_markdown(chart_table))
            elif shape.has_table:
                rows = [[cell.text for cell in row.cells] for row in shape.table.rows]
                tables.append(rows)
                parts.append(to_markdown(rows))
            elif shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                try:
                    with Image.open(io.BytesIO(shape.image.blob)) as source:
                        visual, error = _visual_observation(source, path.name, n)
                    if visual:
                        visuals.append(visual)
                        flags.append("Slide image was interpreted by an LLM; verify against the original slide.")
                    elif error:
                        flags.append(error)
                except Exception as error:
                    flags.append(f"Embedded slide image could not be processed: {type(error).__name__}")
            elif shape.has_text_frame and shape.text_frame.text.strip():
                text = shape.text_frame.text.strip()
                parts.append(f"## {text}" if title is not None and shape.shape_id == title.shape_id else text)
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                parts.append(f"Speaker notes: {notes}")
        method = "vision_llm" if visuals else "text"
        pages.append(page_record(n, f"Slide {n}", method, "\n\n".join(parts), tables,
                     visual_observations=visuals or None, review_flags=flags))
    return pages


# ================================================================ email
def parse_eml(path):
    """Headers, then the body (plain text preferred), then attachment names."""
    with open(path, "rb") as f:
        msg = BytesParser(policy=policy.default).parse(f)
    headers = [f"{h}: {msg[h]}" for h in ("From", "To", "Cc", "Date", "Subject") if msg[h]]
    body_part = msg.get_body(preferencelist=("plain", "html"))
    body = body_part.get_content() if body_part is not None else ""
    if body_part is not None and body_part.get_content_type() == "text/html":
        body = html.unescape(re.sub(r"<[^>]+>", " ", body))
    attachments = [a.get_filename() or "(unnamed)" for a in msg.iter_attachments()]
    text = "\n".join(headers) + "\n\n" + body.strip()
    if attachments:
        text += "\n\nAttachments: " + ", ".join(attachments)
    return [page_record(1, "Message", "text", text, [])]


def parse_image(path):
    with Image.open(path) as source:
        image = source.convert("RGB")
    method, text = ocr(image)
    visual, error = _visual_observation(image, path.name, 1)
    flags = []
    if visual:
        method = f"{method}+vision_llm" if method != "text" else "vision_llm"
        flags.append("Visual interpretation is model-generated; verify against the original image.")
    elif error:
        flags.append(error)
    return [page_record(1, "Page 1", method, text, [],
                        visual_observations=visual, review_flags=flags)]


PARSERS = {".pdf": parse_pdf, ".docx": parse_docx, ".xlsx": parse_xlsx, ".csv": parse_csv,
           ".pptx": parse_pptx, ".eml": parse_eml,
           ".png": parse_image, ".jpg": parse_image, ".jpeg": parse_image,
           ".tif": parse_image, ".tiff": parse_image}


# ================================================================ pipeline
def parse_document(path, root=DATA_DIR, commit=None):
    path = Path(path)
    doc_id = path.relative_to(root).as_posix()
    pages = PARSERS[path.suffix.lower()](path)
    return {
        "doc_id": doc_id,
        "file_name": path.name,
        "file_type": path.suffix.lower().lstrip("."),
        "file_path": str(path),
        "source_url": github_url(doc_id, commit or source_commit()),
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "n_pages": len(pages),
        "pages": pages,
    }


def render(doc):
    """Readable Markdown for one document."""
    out = [f"# {doc['file_name']}", "",
           f"- **Document ID:** {doc['doc_id']}",
           f"- **File location:** {doc['file_path']}",
           f"- **Source:** {doc['source_url']}",
           f"- **Pages:** {doc['n_pages']}", ""]
    for p in doc["pages"]:
        note = "" if p["method"] == "text" else f"  _(extracted by {p['method']})_"
        out += [f"---\n\n## {p['page_label']}{note}", "", p["text"] or "_(no text)_", ""]
        if p.get("visual_observations"):
            out += ["### Visual observations (LLM-assisted; verify against original)",
                    json.dumps(p["visual_observations"], ensure_ascii=False, indent=2), ""]
        if p.get("review_flags"):
            out += ["### Review flags", *[f"- {flag}" for flag in p["review_flags"]], ""]
    return "\n".join(out)


def main(local_file=None):
    if local_file:
        root = (HERE / "data").resolve()
        path = (HERE / local_file).resolve()
        if root not in path.parents or not path.is_file():
            sys.exit("--file must point to an existing document inside the local data/ folder.")
        if path.suffix.lower() not in DOC_TYPES:
            sys.exit(f"Unsupported document type: {path.suffix}")
        doc = parse_document(path, root=root)
        doc["source_url"] = None
        OUT_DIR.mkdir(exist_ok=True)
        md_path = OUT_DIR / (doc["doc_id"] + ".md")
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(render(doc), encoding="utf-8")

        existing = []
        pages_path = OUT_DIR / "pages.jsonl"
        if pages_path.exists():
            with pages_path.open(encoding="utf-8") as stream:
                for line in stream:
                    if not line.strip():
                        continue
                    page = json.loads(line)
                    if page.get("doc_id") != doc["doc_id"]:
                        existing.append(page)
        meta = {k: v for k, v in doc.items() if k != "pages"}
        rows = existing + [{**meta, **page} for page in doc["pages"]]
        with pages_path.open("w", encoding="utf-8") as stream:
            for row in rows:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        print(f"Parsed one local document: {doc['doc_id']} ({doc['n_pages']} pages)")
        return [doc]

    print(f"Downloading {OWNER}/{REPO}/{REMOTE_FOLDER} ({REF}) -> {DATA_DIR}")
    commit = download_data_room()
    print(f"OCR backend for scanned pages: {ocr_backend()}")

    OUT_DIR.mkdir(exist_ok=True)
    docs, failed = [], []
    with (OUT_DIR / "pages.jsonl").open("w", encoding="utf-8") as jsonl:
        for path in sorted(DATA_DIR.rglob("*")):
            if path.suffix.lower() not in DOC_TYPES:
                continue
            try:
                doc = parse_document(path, commit=commit)
            except Exception as e:                       # one bad file shouldn't stop the run
                failed.append(f"{path.relative_to(DATA_DIR)}: {type(e).__name__}: {e}")
                continue
            docs.append(doc)

            md_path = OUT_DIR / (doc["doc_id"] + ".md")
            md_path.parent.mkdir(parents=True, exist_ok=True)
            md_path.write_text(render(doc), encoding="utf-8")

            meta = {k: v for k, v in doc.items() if k != "pages"}
            for p in doc["pages"]:
                jsonl.write(json.dumps({**meta, **p}, ensure_ascii=False) + "\n")

            methods = sorted({p["method"] for p in doc["pages"]})
            n_tables = sum(len(p["tables"]) for p in doc["pages"])
            print(f"  {doc['doc_id']}: {doc['n_pages']} page(s), {n_tables} table(s), {', '.join(methods)}")

    print(f"\nParsed {len(docs)} documents -> {OUT_DIR}")
    if failed:
        print("Could not parse:", *failed, sep="\n  ")
    return docs


if __name__ == "__main__":
    if "--file" in sys.argv:
        try:
            local_file = sys.argv[sys.argv.index("--file") + 1]
        except IndexError:
            sys.exit("Usage: parse.py [--file data/fab/path/to/document]")
        documents = main(local_file=local_file)
    else:
        documents = main()
