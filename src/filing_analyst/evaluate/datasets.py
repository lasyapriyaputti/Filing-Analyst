"""Evaluation dataset loading, corpus usability filtering, and unanswerable DB sync."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

import yaml
from sqlalchemy.orm import Session

from filing_analyst.db.models import EvalDataset, EvalQuestion
from filing_analyst.db.repositories.eval import EvalRepository
from filing_analyst.evaluate.metrics_retrieval import GoldEvidencePage, extract_gold_evidence_pages
from filing_analyst.evaluate.splits import load_split_manifest, verify_split_manifest

DEFAULT_CORPUS_MANIFEST_PATH = Path("data/manifests/corpus_v1.yaml")
CUSTOM_UNANSWERABLE_DATASET_NAME = "custom_unanswerable"
CUSTOM_UNANSWERABLE_DATASET_VERSION = "v1"
DEFAULT_UNANSWERABLE_JSONL_PATH = Path("eval/datasets/custom_unanswerable_v1.jsonl")
DEFAULT_UNANSWERABLE_SPLIT_PATH = Path("eval/splits/custom_unanswerable_v1.json")


@dataclass(frozen=True, slots=True)
class LoadedEvalQuestion:
    """In-memory normalized evaluation question loaded for runner execution."""

    question_id: str
    external_id: str
    split: str
    question: str
    gold_answer: str | None
    answer_type: str
    gold_numeric: Any
    gold_unit: str | None
    tolerance_rel: Any
    answerable: bool
    expected_refusal_code: str | None
    question_type: str | None
    reasoning_type: str | None
    gold_evidence: tuple[GoldEvidencePage, ...]
    excluded: bool
    excluded_reason: str | None


@dataclass(frozen=True, slots=True)
class LoadedEvalDataset:
    """Dataset metadata and split questions ready for evaluation."""

    dataset_id: str
    name: str
    version: str
    split: str
    questions: tuple[LoadedEvalQuestion, ...]


def load_corpus_manifest_docs(
    manifest_path: Path = DEFAULT_CORPUS_MANIFEST_PATH,
) -> tuple[set[str], set[str]]:
    """Return ``(selected_doc_names, selected_companies)`` from corpus manifest if present."""
    if not manifest_path.is_file():
        return set(), set()
    data = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
    docs = {
        str(d["doc_name"])
        for d in (data.get("documents") or [])
        if isinstance(d, dict) and d.get("doc_name")
    }
    companies = {
        str(c["fb_company"])
        for c in (data.get("companies") or [])
        if isinstance(c, dict) and c.get("fb_company")
    }
    return docs, companies


def sync_custom_unanswerable_to_db(
    session: Session,
    *,
    jsonl_path: Path = DEFAULT_UNANSWERABLE_JSONL_PATH,
    split_path: Path = DEFAULT_UNANSWERABLE_SPLIT_PATH,
) -> tuple[EvalDataset, int]:
    """Verify frozen split and idempotently upsert ``custom_unanswerable@v1`` into MySQL."""
    if not jsonl_path.is_file():
        raise FileNotFoundError(f"Unanswerable dataset file does not exist: {jsonl_path}")
    if not split_path.is_file():
        raise FileNotFoundError(f"Unanswerable split manifest does not exist: {split_path}")

    manifest = load_split_manifest(split_path)
    verify_split_manifest(manifest)

    raw_rows = [
        json.loads(line)
        for line in jsonl_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    eval_repo = EvalRepository(session)
    dataset = eval_repo.upsert_dataset(
        EvalDataset(
            id=str(uuid4()),
            name=CUSTOM_UNANSWERABLE_DATASET_NAME,
            version=CUSTOM_UNANSWERABLE_DATASET_VERSION,
            source="custom",
            license="internal",
            description=(
                "Custom unanswerable evaluation set covering 6 refusal categories "
                "verified against corpus_v1 indexed chunks."
            ),
            n_questions=len(raw_rows),
        )
    )

    orm_questions: list[EvalQuestion] = []
    for row in raw_rows:
        ext_id = str(row["external_id"])
        split = str(manifest["assignments"][ext_id])
        orm_questions.append(
            EvalQuestion(
                id=str(uuid4()),
                dataset_id=dataset.id,
                external_id=ext_id,
                split=split,
                question=str(row["question"]),
                gold_answer=row.get("gold_answer"),
                answer_type=str(row.get("answer_type") or "refusal"),
                gold_numeric=None,
                gold_unit=None,
                tolerance_rel=None,
                answerable=bool(row.get("answerable", False)),
                expected_refusal_code=row.get("expected_refusal_code"),
                question_type=row.get("question_type"),
                reasoning_type=row.get("reasoning_type"),
                gold_evidence=list(row.get("gold_evidence") or []),
                company_id=None,
                tags=list(row.get("tags") or []),
            )
        )

    upserted = eval_repo.upsert_questions(dataset.id, orm_questions)
    return dataset, upserted


def _classify_exclusion(
    row: EvalQuestion,
    *,
    selected_docs: set[str],
    selected_companies: set[str],
) -> tuple[bool, str | None]:
    if not row.answerable or not selected_docs:
        return False, None

    gold_pages = extract_gold_evidence_pages(row.gold_evidence)
    if gold_pages and any(ev.doc_name in selected_docs for ev in gold_pages):
        return False, None

    doc_tags = [t.split(":", 1)[1] for t in (row.tags or []) if t.startswith("doc:")]
    if any(doc in selected_docs for doc in doc_tags):
        return False, None

    company_tags = [t.split(":", 1)[1] for t in (row.tags or []) if t.startswith("company:")]
    if any(comp in selected_companies for comp in company_tags):
        return True, "non_10k_10q_in_selected_company"
    return True, "company_not_in_corpus"


def load_eval_dataset_slice(
    session: Session,
    *,
    dataset_name: str,
    dataset_version: str = "v1",
    split: str = "dev",
    include_excluded: bool = False,
    corpus_manifest_path: Path | None = None,
) -> LoadedEvalDataset:
    """Load dataset questions from MySQL for ``split`` (``dev`` | ``test`` | ``all``)."""
    if split not in ("dev", "test", "all"):
        raise ValueError(f"Unsupported eval split {split!r}; expected 'dev', 'test', or 'all'.")

    eval_repo = EvalRepository(session)
    ds = eval_repo.get_dataset(dataset_name, dataset_version)
    if ds is None:
        raise ValueError(f"Evaluation dataset {dataset_name}@{dataset_version} not found in MySQL.")

    db_split = None if split == "all" else split
    rows = eval_repo.list_questions(ds.id, split=db_split)
    effective_manifest = (
        corpus_manifest_path
        if corpus_manifest_path is not None
        else (DEFAULT_CORPUS_MANIFEST_PATH if dataset_name == "financebench_open" else None)
    )
    selected_docs, selected_companies = (
        load_corpus_manifest_docs(effective_manifest)
        if effective_manifest is not None
        else (set(), set())
    )

    loaded: list[LoadedEvalQuestion] = []
    for row in rows:
        is_excluded, reason = _classify_exclusion(
            row,
            selected_docs=selected_docs,
            selected_companies=selected_companies,
        )
        if is_excluded and not include_excluded:
            continue
        loaded.append(
            LoadedEvalQuestion(
                question_id=row.id,
                external_id=row.external_id,
                split=row.split,
                question=row.question,
                gold_answer=row.gold_answer,
                answer_type=row.answer_type,
                gold_numeric=row.gold_numeric,
                gold_unit=row.gold_unit,
                tolerance_rel=row.tolerance_rel,
                answerable=row.answerable,
                expected_refusal_code=row.expected_refusal_code,
                question_type=row.question_type,
                reasoning_type=row.reasoning_type,
                gold_evidence=extract_gold_evidence_pages(row.gold_evidence),
                excluded=is_excluded,
                excluded_reason=reason,
            )
        )

    return LoadedEvalDataset(
        dataset_id=ds.id,
        name=ds.name,
        version=ds.version,
        split=split,
        questions=tuple(loaded),
    )
