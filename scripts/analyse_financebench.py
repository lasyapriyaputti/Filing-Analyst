"""Analyse FinanceBench coverage, select MVP corpus, write corpus_v1.yaml, and sync MySQL.

Usage:
    uv run python scripts/analyse_financebench.py
    uv run python scripts/analyse_financebench.py --no-db
    uv run python scripts/analyse_financebench.py --verify-only
"""

import argparse
import hashlib
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

import pymupdf
import yaml
from sqlalchemy import select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.orm import Session

from filing_analyst.db.models import Collection, Company, EvalDataset, EvalQuestion
from filing_analyst.db.session import create_db_engine, create_session_factory, session_scope
from filing_analyst.ingest.financebench import (
    FINANCEBENCH_DATASET_NAME,
    FINANCEBENCH_DATASET_VERSION,
    compute_hash_split,
    parse_standalone_numeric_answer,
)
from filing_analyst.settings import get_settings

COLLECTION_NAME = "financebench_mvp_v1"
COLLECTION_DESCRIPTION = (
    "MVP corpus selected from FinanceBench open sample (10 companies, 25 10-K/10-Q filings, "
    "67 usable answerable questions)."
)
MANIFEST_REL_PATH = Path("data/manifests/corpus_v1.yaml")

_FORM_MAP = {"10k": "10-K", "10q": "10-Q", "8k": "8-K", "Earnings": "EARNINGS_CALL"}
_QUARTER_RE = re.compile(r"_(?:\d{4})(Q[1-4])_", re.IGNORECASE)


@dataclass(frozen=True)
class SelectedCompanySpec:
    """Verified SEC metadata for a selected corpus company."""

    fb_company: str
    cik: str
    ticker: str
    name: str
    aliases: tuple[str, ...]
    sector_gics: str
    fiscal_year_end_mmdd: str
    selection_tier: str


# Selected strictly by 10-K/10-Q question coverage in FinanceBench open sample:
# - Core 5 multi-year/multi-form companies (14 docs, 38 usable Qs, < 60 floor)
# - Added 5 high-yield 10-K/10-Q companies (+11 docs, +29 usable Qs -> 25 docs, 67 usable Qs)
SELECTED_COMPANIES: tuple[SelectedCompanySpec, ...] = (
    SelectedCompanySpec(
        fb_company="3M",
        cik="0000066740",
        ticker="MMM",
        name="3M Company",
        aliases=("3M", "3M CO", "3M Company"),
        sector_gics="Industrials",
        fiscal_year_end_mmdd="1231",
        selection_tier="core_5",
    ),
    SelectedCompanySpec(
        fb_company="Best Buy",
        cik="0000764478",
        ticker="BBY",
        name="Best Buy Co., Inc.",
        aliases=("Best Buy", "BEST BUY CO INC", "Best Buy Co., Inc."),
        sector_gics="Consumer Discretionary",
        fiscal_year_end_mmdd="0131",
        selection_tier="core_5",
    ),
    SelectedCompanySpec(
        fb_company="Boeing",
        cik="0000012927",
        ticker="BA",
        name="The Boeing Company",
        aliases=("Boeing", "BOEING CO", "The Boeing Company"),
        sector_gics="Industrials",
        fiscal_year_end_mmdd="1231",
        selection_tier="core_5",
    ),
    SelectedCompanySpec(
        fb_company="AMD",
        cik="0000002488",
        ticker="AMD",
        name="Advanced Micro Devices, Inc.",
        aliases=("AMD", "ADVANCED MICRO DEVICES INC", "Advanced Micro Devices, Inc."),
        sector_gics="Information Technology",
        fiscal_year_end_mmdd="1231",
        selection_tier="core_5",
    ),
    SelectedCompanySpec(
        fb_company="Amcor",
        cik="0001748790",
        ticker="AMCR",
        name="Amcor plc",
        aliases=("Amcor", "AMCOR PLC", "Amcor plc"),
        sector_gics="Materials",
        fiscal_year_end_mmdd="0630",
        selection_tier="core_5",
    ),
    SelectedCompanySpec(
        fb_company="PepsiCo",
        cik="0000077476",
        ticker="PEP",
        name="PepsiCo, Inc.",
        aliases=("PepsiCo", "PEPSICO INC", "PepsiCo, Inc."),
        sector_gics="Consumer Staples",
        fiscal_year_end_mmdd="1231",
        selection_tier="added_for_coverage",
    ),
    SelectedCompanySpec(
        fb_company="Pfizer",
        cik="0000078003",
        ticker="PFE",
        name="Pfizer Inc.",
        aliases=("Pfizer", "PFIZER INC", "Pfizer Inc."),
        sector_gics="Health Care",
        fiscal_year_end_mmdd="1231",
        selection_tier="added_for_coverage",
    ),
    SelectedCompanySpec(
        fb_company="American Express",
        cik="0000004962",
        ticker="AXP",
        name="American Express Company",
        aliases=("American Express", "AMEX", "AMERICAN EXPRESS CO", "American Express Company"),
        sector_gics="Financials",
        fiscal_year_end_mmdd="1231",
        selection_tier="added_for_coverage",
    ),
    SelectedCompanySpec(
        fb_company="Verizon",
        cik="0000732712",
        ticker="VZ",
        name="Verizon Communications Inc.",
        aliases=("Verizon", "VERIZON COMMUNICATIONS INC", "Verizon Communications Inc."),
        sector_gics="Communication Services",
        fiscal_year_end_mmdd="1231",
        selection_tier="added_for_coverage",
    ),
    SelectedCompanySpec(
        fb_company="Adobe",
        cik="0000796343",
        ticker="ADBE",
        name="Adobe Inc.",
        aliases=("Adobe", "ADOBE INC.", "Adobe Inc."),
        sector_gics="Information Technology",
        fiscal_year_end_mmdd="1202",
        selection_tier="added_for_coverage",
    ),
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            h.update(chunk)
    return h.hexdigest().lower()


def _infer_fiscal_period(doc_name: str, form: str) -> str:
    if form == "10-K":
        return "FY"
    match = _QUARTER_RE.search(doc_name)
    if match:
        return match.group(1).upper()
    return "Q2"


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def build_manifest(repo_root: Path, fb_root: Path) -> dict[str, Any]:
    """Compute FinanceBench coverage and build deterministic ``corpus_v1`` manifest dict."""
    questions = _read_jsonl(fb_root / "data" / "financebench_open_source.jsonl")
    doc_rows = _read_jsonl(fb_root / "data" / "financebench_document_information.jsonl")
    docs_by_name = {str(row["doc_name"]): row for row in doc_rows}
    company_specs = {spec.fb_company: spec for spec in SELECTED_COMPANIES}

    # Verify all question doc_names exist in document metadata.
    selected_doc_names = sorted(
        {
            str(q["doc_name"])
            for q in questions
            if str(q["company"]) in company_specs
            and docs_by_name[str(q["doc_name"])]["doc_type"] in ("10k", "10q")
        }
    )

    doc_question_counts: Counter[str] = Counter()
    usable_questions: list[dict[str, Any]] = []
    excluded_reasons: Counter[str] = Counter()

    for q in questions:
        doc_name = str(q["doc_name"])
        comp = str(q["company"])
        if doc_name in selected_doc_names:
            usable_questions.append(q)
            doc_question_counts[doc_name] += 1
        elif comp in company_specs:
            excluded_reasons["non_10k_10q_in_selected_company"] += 1
        else:
            excluded_reasons["company_not_in_corpus"] += 1

    company_q_counts: dict[str, Counter[str]] = defaultdict(Counter)
    for q in usable_questions:
        company_q_counts[str(q["company"])][str(q["question_type"])] += 1

    companies_payload: list[dict[str, Any]] = []
    for spec in sorted(SELECTED_COMPANIES, key=lambda s: s.fb_company.lower()):
        comp_docs = [
            dn for dn in selected_doc_names if str(docs_by_name[dn]["company"]) == spec.fb_company
        ]
        companies_payload.append(
            {
                "fb_company": spec.fb_company,
                "cik": spec.cik,
                "ticker": spec.ticker,
                "name": spec.name,
                "aliases": list(spec.aliases),
                "sector_gics": spec.sector_gics,
                "fiscal_year_end_mmdd": spec.fiscal_year_end_mmdd,
                "selection_tier": spec.selection_tier,
                "document_count": len(comp_docs),
                "usable_questions": sum(doc_question_counts[dn] for dn in comp_docs),
                "questions_by_type": dict(sorted(company_q_counts[spec.fb_company].items())),
            }
        )

    documents_payload: list[dict[str, Any]] = []
    for doc_name in selected_doc_names:
        meta = docs_by_name[doc_name]
        spec = company_specs[str(meta["company"])]
        form = _FORM_MAP[str(meta["doc_type"])]
        pdf_path = fb_root / "pdfs" / f"{doc_name}.pdf"
        if not pdf_path.exists():
            raise FileNotFoundError(f"Expected FinanceBench PDF missing: {pdf_path}")

        with pymupdf.open(pdf_path) as pdf_doc:  # type: ignore[no-untyped-call]
            page_count = len(pdf_doc)

        rel_path = pdf_path.relative_to(repo_root).as_posix()
        documents_payload.append(
            {
                "company": spec.fb_company,
                "company_name": spec.name,
                "ticker": spec.ticker,
                "cik": spec.cik,
                "doc_name": doc_name,
                "form": form,
                "fiscal_year": int(meta["doc_period"]),
                "fiscal_period": _infer_fiscal_period(doc_name, form),
                "path": rel_path,
                "sha256": _sha256_file(pdf_path),
                "url": str(meta["doc_link"]),
                "page_count": page_count,
                "usable_questions": doc_question_counts[doc_name],
            }
        )

    usable_by_qtype = Counter(str(q["question_type"]) for q in usable_questions)
    usable_by_atype = Counter(
        parse_standalone_numeric_answer(str(q["answer"]))[0] for q in usable_questions
    )
    usable_by_form = Counter(
        _FORM_MAP[str(docs_by_name[str(q["doc_name"])]["doc_type"])] for q in usable_questions
    )
    usable_by_split = Counter(
        compute_hash_split(str(q["financebench_id"])) for q in usable_questions
    )

    return {
        "manifest_version": "corpus_v1",
        "source_dataset": f"{FINANCEBENCH_DATASET_NAME}@{FINANCEBENCH_DATASET_VERSION}",
        "collection": {
            "name": COLLECTION_NAME,
            "description": COLLECTION_DESCRIPTION,
            "is_public": True,
        },
        "selection_policy": {
            "core_companies": 5,
            "total_companies": len(SELECTED_COMPANIES),
            "total_documents": len(documents_payload),
            "allowed_forms": ["10-K", "10-Q"],
            "min_usable_target": 60,
        },
        "coverage_summary": {
            "total_questions": len(questions),
            "usable_questions": len(usable_questions),
            "excluded_questions": len(questions) - len(usable_questions),
            "usable_by_question_type": dict(sorted(usable_by_qtype.items())),
            "usable_by_answer_type": dict(sorted(usable_by_atype.items())),
            "usable_by_form": dict(sorted(usable_by_form.items())),
            "usable_by_split": dict(sorted(usable_by_split.items())),
            "excluded_reasons": dict(sorted(excluded_reasons.items())),
        },
        "companies": companies_payload,
        "documents": documents_payload,
    }


def sync_companies_and_collection(
    session: Session, manifest: dict[str, Any]
) -> tuple[str, int, int]:
    """Idempotently upsert the MVP collection, 10 companies, and eval_questions.company_id."""
    col_cfg = manifest["collection"]
    col_stmt = mysql_insert(Collection).values(
        id=str(uuid4()),
        name=str(col_cfg["name"]),
        description=str(col_cfg["description"]),
        is_public=bool(col_cfg["is_public"]),
    )
    session.execute(
        col_stmt.on_duplicate_key_update(
            description=col_stmt.inserted.description,
            is_public=col_stmt.inserted.is_public,
        )
    )
    collection = session.scalar(select(Collection).where(Collection.name == str(col_cfg["name"])))
    if collection is None:
        raise RuntimeError(f"Failed to reload collection {col_cfg['name']!r}")

    fb_to_company_id: dict[str, str] = {}
    for comp in manifest["companies"]:
        comp_stmt = mysql_insert(Company).values(
            id=str(uuid4()),
            cik=str(comp["cik"]),
            ticker=str(comp["ticker"]),
            name=str(comp["name"]),
            aliases=list(comp["aliases"]),
            sector_gics=str(comp["sector_gics"]),
            fiscal_year_end_mmdd=str(comp["fiscal_year_end_mmdd"]),
        )
        session.execute(
            comp_stmt.on_duplicate_key_update(
                ticker=comp_stmt.inserted.ticker,
                name=comp_stmt.inserted.name,
                aliases=comp_stmt.inserted.aliases,
                sector_gics=comp_stmt.inserted.sector_gics,
                fiscal_year_end_mmdd=comp_stmt.inserted.fiscal_year_end_mmdd,
            )
        )
        stored_comp = session.scalar(select(Company).where(Company.cik == str(comp["cik"])))
        if stored_comp is None:
            raise RuntimeError(f"Failed to reload company cik={comp['cik']!r}")
        fb_to_company_id[str(comp["fb_company"])] = stored_comp.id

    # Link eval_questions.company_id where financebench_open questions belong to selected companies.
    linked_questions = 0
    ds = session.scalar(
        select(EvalDataset).where(
            EvalDataset.name == FINANCEBENCH_DATASET_NAME,
            EvalDataset.version == FINANCEBENCH_DATASET_VERSION,
        )
    )
    if ds is not None:
        tag_to_company_id = {f"company:{fb}": cid for fb, cid in fb_to_company_id.items()}
        questions_in_db = session.scalars(
            select(EvalQuestion).where(EvalQuestion.dataset_id == ds.id)
        ).all()
        for q_row in questions_in_db:
            for tag in q_row.tags:
                if tag in tag_to_company_id:
                    q_row.company_id = tag_to_company_id[tag]
                    linked_questions += 1
                    break

    session.flush()
    return collection.id, len(fb_to_company_id), linked_questions


def verify_manifest_sha256(repo_root: Path, manifest: dict[str, Any]) -> None:
    """Verify every manifest document exists on disk and matches its recorded SHA-256."""
    for doc in manifest["documents"]:
        pdf_path = repo_root / str(doc["path"])
        if not pdf_path.exists():
            raise FileNotFoundError(f"Manifest PDF missing: {pdf_path}")
        actual_sha = _sha256_file(pdf_path)
        expected_sha = str(doc["sha256"]).lower()
        if actual_sha != expected_sha:
            raise ValueError(
                f"SHA-256 mismatch for {doc['doc_name']}: expected {expected_sha}, got {actual_sha}"
            )


class _QuotedDigitDumper(yaml.SafeDumper):
    """YAML dumper that quotes digit-only strings (e.g. 10-digit CIKs, MMDD)."""


def _represent_str(dumper: yaml.SafeDumper, data: str) -> yaml.ScalarNode:
    style = "'" if data.isdigit() else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=style)


_QuotedDigitDumper.add_representer(str, _represent_str)


def render_manifest_yaml(manifest: dict[str, Any]) -> str:
    """Serialize manifest deterministically to YAML."""
    return yaml.dump(
        manifest,
        Dumper=_QuotedDigitDumper,
        sort_keys=False,
        allow_unicode=True,
        width=100,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--no-db",
        action="store_true",
        help="Skip creating/updating companies and collections in MySQL.",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Verify existing manifest matches deterministic output and file SHA-256 hashes.",
    )
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parents[1]
    settings = get_settings()
    fb_root = (
        (settings.data_dir if settings.data_dir.is_absolute() else repo_root / settings.data_dir)
        / "external"
        / "financebench"
    )
    manifest_path = repo_root / MANIFEST_REL_PATH

    manifest = build_manifest(repo_root, fb_root)
    rendered = render_manifest_yaml(manifest)
    verify_manifest_sha256(repo_root, manifest)

    if args.verify_only:
        if not manifest_path.exists():
            raise FileNotFoundError(f"Manifest does not exist: {manifest_path}")
        existing = manifest_path.read_text(encoding="utf-8")
        if existing != rendered:
            raise ValueError(f"Existing {MANIFEST_REL_PATH} differs from regenerated output.")
        print("Manifest verified byte-for-byte and SHA-256 checks passed.")
    else:
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(rendered, encoding="utf-8")
        print(f"Wrote {MANIFEST_REL_PATH}")

    summary = manifest["coverage_summary"]
    print(
        f"Companies={len(manifest['companies'])}, Documents={len(manifest['documents'])}, "
        f"Usable={summary['usable_questions']}/{summary['total_questions']}, "
        f"Excluded={summary['excluded_questions']}"
    )
    print("Usable by question_type:", summary["usable_by_question_type"])
    print("Usable by answer_type:", summary["usable_by_answer_type"])
    print("Usable by form:", summary["usable_by_form"])
    print("Usable by split:", summary["usable_by_split"])
    print("Excluded reasons:", summary["excluded_reasons"])

    if not args.no_db and not args.verify_only:
        engine = create_db_engine()
        try:
            factory = create_session_factory(engine)
            with session_scope(factory) as session:
                col_id, comp_cnt, linked_cnt = sync_companies_and_collection(session, manifest)
            print(
                f"MySQL synced: collection_id={col_id}, companies={comp_cnt}, "
                f"eval_questions_linked={linked_cnt}"
            )
        finally:
            engine.dispose()


if __name__ == "__main__":
    main()
