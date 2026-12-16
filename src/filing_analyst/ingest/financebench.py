"""FinanceBench open-source sample downloader, normalizer, and MySQL loader.

Actual upstream schemas verified in ``patronus-ai/financebench`` (main branch, 2026-12-16):

1. ``data/financebench_open_source.jsonl`` (150 lines):
   - ``financebench_id`` (str): unique question ID (e.g. ``financebench_id_03029``)
   - ``company`` (str): company display name (e.g. ``3M``)
   - ``doc_name`` (str): filing identifier joining to document info (e.g. ``3M_2018_10K``)
   - ``question_type`` (str): ``domain-relevant`` | ``metrics-generated`` | ``novel-generated``
   - ``question_reasoning`` (str | None): reasoning category string or null
   - ``domain_question_num`` (str | int | None): optional domain question number
   - ``question`` (str): benchmark question text
   - ``answer`` (str): human-annotated gold answer
   - ``justification`` (str | None): gold justification prose
   - ``dataset_subset_label`` (str): ``OPEN_SOURCE``
   - ``evidence`` (list[dict]): one or more evidence items (35/150 questions have >1 item),
     each containing:
       - ``doc_name`` (str): filing name (note: NOT ``evidence_doc_name``)
       - ``evidence_page_num`` (int): **0-based** PDF page index (verified directly against
         ``3M_2018_10K.pdf`` p.59->60, ``3M_2023Q2_10Q.pdf`` p.4->5, and
         ``ADOBE_2015_10K.pdf`` p.58->59 using PyMuPDF)
       - ``evidence_text`` (str): snippet on that page
       - ``evidence_text_full_page`` (str): full extracted text of that page

2. ``data/financebench_document_information.jsonl`` (361 lines):
   - ``doc_name`` (str): unique key joining to questions and ``pdfs/<doc_name>.pdf``
   - ``company`` (str): company display name
   - ``gics_sector`` (str): GICS sector name
   - ``doc_type`` (str): e.g. ``10k``, ``10q``, ``8k``
   - ``doc_period`` (int): fiscal year/period integer (e.g. ``2015``)
   - ``doc_link`` (str): source filing URL
"""

import hashlib
import json
import re
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
from sqlalchemy.orm import Session

from filing_analyst.db.models import EvalDataset, EvalQuestion
from filing_analyst.db.repositories.eval import EvalRepository
from filing_analyst.db.session import create_db_engine, create_session_factory, session_scope
from filing_analyst.logging import get_logger
from filing_analyst.settings import get_settings

FINANCEBENCH_ARCHIVE_URL = "https://github.com/patronus-ai/financebench/archive/refs/heads/main.zip"
FINANCEBENCH_DATASET_NAME = "financebench_open"
FINANCEBENCH_DATASET_VERSION = "v1"
FINANCEBENCH_LICENSE = "CC-BY-NC-4.0"

_STANDALONE_NUMERIC_RE = re.compile(
    r"^\s*(?P<dollar>\$)?\s*(?P<num>[-+]?\d[\d,]*(?:\.\d+)?)\s*(?P<pct>%)?\s*$"
)
_DEFAULT_REL_TOLERANCE = Decimal("0.005")


@dataclass(frozen=True)
class FinanceBenchPaths:
    """Local filesystem paths for downloaded FinanceBench files."""

    root_dir: Path
    questions_jsonl: Path
    documents_jsonl: Path
    pdfs_dir: Path


@dataclass(frozen=True)
class NormalizedFinanceBenchQuestion:
    """Normalized FinanceBench record ready for ``eval_questions`` persistence."""

    external_id: str
    split: str
    question: str
    gold_answer: str
    answer_type: str
    gold_numeric: Decimal | None
    gold_unit: str | None
    tolerance_rel: Decimal | None
    question_type: str | None
    reasoning_type: str | None
    gold_evidence: list[dict[str, Any]]
    tags: list[str]
    doc_name: str
    company: str


@dataclass(frozen=True)
class FinanceBenchIngestSummary:
    """Summary counts produced by ``fetch_and_load_financebench``."""

    paths: FinanceBenchPaths
    question_count: int
    document_count: int
    pdf_count: int
    multi_evidence_count: int
    dataset_id: str | None = None
    db_question_count: int | None = None


def compute_hash_split(external_id: str) -> str:
    """Deterministic ~40/60 dev/test split per Section 9.1 (sha256 mod 10 < 4)."""
    digest = hashlib.sha256(external_id.encode("utf-8")).hexdigest()
    return "dev" if int(digest, 16) % 10 < 4 else "test"


def parse_standalone_numeric_answer(
    answer: str,
) -> tuple[str, Decimal | None, str | None, Decimal | None]:
    """Parse standalone numeric gold answers (e.g. ``$1577.00``, ``1.9%``, ``-0.02``)."""
    match = _STANDALONE_NUMERIC_RE.match(answer)
    if not match:
        return "text", None, None, None

    raw_num = match.group("num").replace(",", "")
    try:
        numeric_val = Decimal(raw_num)
    except InvalidOperation:
        return "text", None, None, None

    if match.group("pct"):
        unit: str | None = "%"
    elif match.group("dollar"):
        unit = "USD"
    else:
        unit = None

    return "numeric", numeric_val, unit, _DEFAULT_REL_TOLERANCE


def _safe_extract_financebench_zip(zip_path: Path, dest_dir: Path) -> None:
    resolved_dest = dest_dir.resolve()
    with zipfile.ZipFile(zip_path) as zf:
        for member in zf.infolist():
            if member.is_dir():
                continue
            rel = member.filename.split("/", 1)[1] if "/" in member.filename else member.filename
            if not (rel.startswith("data/") or rel.startswith("pdfs/")):
                continue
            target = (dest_dir / rel).resolve()
            if not target.is_relative_to(resolved_dest):
                raise ValueError(f"Unsafe archive entry path: {member.filename}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(member) as src, target.open("wb") as dst:
                while chunk := src.read(65536):
                    dst.write(chunk)


def download_financebench(
    dest_dir: Path,
    *,
    force: bool = False,
    transport: httpx.BaseTransport | None = None,
    archive_url: str = FINANCEBENCH_ARCHIVE_URL,
) -> FinanceBenchPaths:
    """Download and extract FinanceBench JSONL metadata and PDFs into ``dest_dir``."""
    logger = get_logger("filing_analyst.ingest.financebench")
    questions_jsonl = dest_dir / "data" / "financebench_open_source.jsonl"
    documents_jsonl = dest_dir / "data" / "financebench_document_information.jsonl"
    pdfs_dir = dest_dir / "pdfs"

    already_present = (
        questions_jsonl.exists()
        and documents_jsonl.exists()
        and pdfs_dir.exists()
        and any(pdfs_dir.glob("*.pdf"))
    )
    if already_present and not force:
        logger.info("financebench_already_present", dest_dir=str(dest_dir))
        return FinanceBenchPaths(
            root_dir=dest_dir,
            questions_jsonl=questions_jsonl,
            documents_jsonl=documents_jsonl,
            pdfs_dir=pdfs_dir,
        )

    dest_dir.mkdir(parents=True, exist_ok=True)
    archive_path = dest_dir / "financebench-main.zip"
    if force or not archive_path.exists():
        logger.info("financebench_downloading", url=archive_url, dest_dir=str(dest_dir))
        with (
            httpx.Client(transport=transport, follow_redirects=True, timeout=180.0) as client,
            client.stream("GET", archive_url) as resp,
        ):
            resp.raise_for_status()
            with archive_path.open("wb") as out_file:
                for chunk in resp.iter_bytes(chunk_size=65536):
                    out_file.write(chunk)

    _safe_extract_financebench_zip(archive_path, dest_dir)
    if archive_path.exists():
        archive_path.unlink()

    if not questions_jsonl.exists() or not documents_jsonl.exists():
        raise FileNotFoundError(
            f"Expected FinanceBench JSONL files missing after extraction under {dest_dir}"
        )

    return FinanceBenchPaths(
        root_dir=dest_dir,
        questions_jsonl=questions_jsonl,
        documents_jsonl=documents_jsonl,
        pdfs_dir=pdfs_dir,
    )


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if line:
            records.append(json.loads(line))
    return records


def load_financebench_records(
    paths: FinanceBenchPaths,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Read raw question records and document metadata indexed by ``doc_name``."""
    questions = _read_jsonl(paths.questions_jsonl)
    doc_rows = _read_jsonl(paths.documents_jsonl)
    docs_by_name: dict[str, dict[str, Any]] = {}
    for row in doc_rows:
        doc_name = str(row["doc_name"])
        docs_by_name[doc_name] = row
    return questions, docs_by_name


def join_and_normalize_questions(
    questions: Sequence[dict[str, Any]],
    docs_by_name: Mapping[str, dict[str, Any]],
) -> list[NormalizedFinanceBenchQuestion]:
    """Join questions to document info on ``doc_name`` and convert pages to 1-based."""
    normalized: list[NormalizedFinanceBenchQuestion] = []

    for q in questions:
        external_id = str(q["financebench_id"])
        doc_name = str(q["doc_name"])
        if doc_name not in docs_by_name:
            raise ValueError(f"Question {external_id} references unknown doc_name={doc_name!r}")
        primary_doc = docs_by_name[doc_name]

        raw_evidence = q.get("evidence") or []
        gold_evidence: list[dict[str, Any]] = []
        for ev in raw_evidence:
            ev_doc_name = str(ev.get("doc_name") or doc_name)
            ev_doc_meta = docs_by_name.get(ev_doc_name, primary_doc)
            raw_page = ev.get("evidence_page_num")
            page_0_based = int(raw_page) if raw_page is not None else None
            page_1_based = page_0_based + 1 if page_0_based is not None else None

            gold_evidence.append(
                {
                    "doc_name": ev_doc_name,
                    "page": page_1_based,
                    "page_0_based": page_0_based,
                    "evidence_text": ev.get("evidence_text"),
                    "evidence_text_full_page": ev.get("evidence_text_full_page"),
                    "doc_link": ev_doc_meta.get("doc_link"),
                    "doc_type": ev_doc_meta.get("doc_type"),
                    "doc_period": ev_doc_meta.get("doc_period"),
                    "gics_sector": ev_doc_meta.get("gics_sector"),
                }
            )

        gold_answer = str(q.get("answer") or "")
        answer_type, gold_numeric, gold_unit, tolerance_rel = parse_standalone_numeric_answer(
            gold_answer
        )

        company = str(primary_doc.get("company") or q.get("company") or "")
        tags = [
            f"doc:{doc_name}",
            f"company:{company}",
        ]
        if primary_doc.get("doc_type"):
            tags.append(f"doc_type:{primary_doc['doc_type']}")
        if primary_doc.get("doc_period") is not None:
            tags.append(f"doc_period:{primary_doc['doc_period']}")
        if primary_doc.get("gics_sector"):
            tags.append(f"gics_sector:{primary_doc['gics_sector']}")
        if q.get("dataset_subset_label"):
            tags.append(f"subset:{q['dataset_subset_label']}")

        normalized.append(
            NormalizedFinanceBenchQuestion(
                external_id=external_id,
                split=compute_hash_split(external_id),
                question=str(q["question"]),
                gold_answer=gold_answer,
                answer_type=answer_type,
                gold_numeric=gold_numeric,
                gold_unit=gold_unit,
                tolerance_rel=tolerance_rel,
                question_type=(
                    str(q["question_type"]) if q.get("question_type") is not None else None
                ),
                reasoning_type=(
                    str(q["question_reasoning"])
                    if q.get("question_reasoning") is not None
                    else None
                ),
                gold_evidence=gold_evidence,
                tags=tags,
                doc_name=doc_name,
                company=company,
            )
        )

    return normalized


def ingest_financebench_to_db(
    session: Session,
    records: Sequence[NormalizedFinanceBenchQuestion],
    *,
    document_count: int,
) -> tuple[EvalDataset, int]:
    """Upsert ``financebench_open`` dataset (CC-BY-NC-4.0) and its questions into MySQL."""
    repo = EvalRepository(session)
    dataset = repo.upsert_dataset(
        EvalDataset(
            id=str(uuid4()),
            name=FINANCEBENCH_DATASET_NAME,
            version=FINANCEBENCH_DATASET_VERSION,
            source="github",
            license=FINANCEBENCH_LICENSE,
            description=(
                f"Patronus AI FinanceBench open sample ({len(records)} questions, "
                f"{document_count} document metadata entries; evidence pages converted to 1-based)."
            ),
            n_questions=len(records),
        )
    )
    orm_questions = [
        EvalQuestion(
            id=str(uuid4()),
            dataset_id=dataset.id,
            external_id=rec.external_id,
            split=rec.split,
            question=rec.question,
            gold_answer=rec.gold_answer,
            answer_type=rec.answer_type,
            gold_numeric=rec.gold_numeric,
            gold_unit=rec.gold_unit,
            tolerance_rel=rec.tolerance_rel,
            answerable=True,
            expected_refusal_code=None,
            question_type=rec.question_type,
            reasoning_type=rec.reasoning_type,
            gold_evidence=rec.gold_evidence,
            company_id=None,
            tags=rec.tags,
        )
        for rec in records
    ]
    repo.upsert_questions(dataset.id, orm_questions)
    db_count = repo.count_questions(dataset.id)
    return dataset, db_count


def fetch_and_load_financebench(
    dest_dir: Path | None = None,
    *,
    force_download: bool = False,
    load_db: bool = True,
    transport: httpx.BaseTransport | None = None,
) -> FinanceBenchIngestSummary:
    """Download FinanceBench open sample, normalize records, and optionally load into MySQL."""
    settings = get_settings()
    target_dir = (
        dest_dir if dest_dir is not None else settings.data_dir / "external" / "financebench"
    )
    paths = download_financebench(target_dir, force=force_download, transport=transport)
    raw_questions, docs_by_name = load_financebench_records(paths)
    normalized = join_and_normalize_questions(raw_questions, docs_by_name)
    pdf_count = len(list(paths.pdfs_dir.glob("*.pdf"))) if paths.pdfs_dir.exists() else 0
    multi_evidence_count = sum(1 for item in normalized if len(item.gold_evidence) > 1)

    dataset_id: str | None = None
    db_question_count: int | None = None
    if load_db:
        engine = create_db_engine()
        try:
            factory = create_session_factory(engine)
            with session_scope(factory) as session:
                dataset, db_question_count = ingest_financebench_to_db(
                    session, normalized, document_count=len(docs_by_name)
                )
                dataset_id = dataset.id
        finally:
            engine.dispose()

    return FinanceBenchIngestSummary(
        paths=paths,
        question_count=len(normalized),
        document_count=len(docs_by_name),
        pdf_count=pdf_count,
        multi_evidence_count=multi_evidence_count,
        dataset_id=dataset_id,
        db_question_count=db_question_count,
    )
