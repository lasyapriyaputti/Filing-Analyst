"""Unit tests for the FinanceBench downloader, normalizer, and page-base conversion."""

import io
import json
import zipfile
from decimal import Decimal
from pathlib import Path

import httpx
import pymupdf
import pytest

from filing_analyst.ingest.financebench import (
    download_financebench,
    join_and_normalize_questions,
    load_financebench_records,
    parse_standalone_numeric_answer,
)


def _build_fake_zip_bytes(
    questions: list[dict[str, object]],
    docs: list[dict[str, object]],
    pdf_names: list[str],
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "financebench-main/data/financebench_open_source.jsonl",
            "\n".join(json.dumps(q) for q in questions) + "\n",
        )
        zf.writestr(
            "financebench-main/data/financebench_document_information.jsonl",
            "\n".join(json.dumps(d) for d in docs) + "\n",
        )
        for name in pdf_names:
            zf.writestr(f"financebench-main/pdfs/{name}.pdf", b"%PDF-1.4 fake\n")
        zf.writestr("financebench-main/README.md", "ignored")
    return buf.getvalue()


@pytest.mark.unit
def test_download_join_multi_evidence_and_1_based_conversion(tmp_path: Path) -> None:
    questions = [
        {
            "financebench_id": "fb_multi_1",
            "company": "ExampleCo",
            "doc_name": "EXAMPLE_2023_10K",
            "question_type": "metrics-generated",
            "question_reasoning": "Numerical reasoning",
            "question": "What was revenue change?",
            "answer": "$1,577.00",
            "dataset_subset_label": "OPEN_SOURCE",
            "evidence": [
                {
                    "doc_name": "EXAMPLE_2023_10K",
                    "evidence_page_num": 0,
                    "evidence_text": "Cover snippet",
                    "evidence_text_full_page": "Full page 0 text",
                },
                {
                    "doc_name": "EXAMPLE_2023_10K",
                    "evidence_page_num": 58,
                    "evidence_text": "Income statement snippet",
                    "evidence_text_full_page": "Full page 58 text",
                },
            ],
        },
        {
            "financebench_id": "fb_text_2",
            "company": "ExampleCo",
            "doc_name": "EXAMPLE_2023_10K",
            "question_type": "domain-relevant",
            "question_reasoning": None,
            "question": "Did revenue improve?",
            "answer": "Yes, revenue increased by 5.1%.",
            "dataset_subset_label": "OPEN_SOURCE",
            "evidence": [
                {
                    "doc_name": "EXAMPLE_2023_10K",
                    "evidence_page_num": 12,
                    "evidence_text": "Narrative snippet",
                    "evidence_text_full_page": "Full page 12 text",
                }
            ],
        },
    ]
    docs = [
        {
            "doc_name": "EXAMPLE_2023_10K",
            "company": "ExampleCo",
            "gics_sector": "Technology",
            "doc_type": "10k",
            "doc_period": 2023,
            "doc_link": "https://example.com/2023_10k.pdf",
        }
    ]
    archive_bytes = _build_fake_zip_bytes(questions, docs, ["EXAMPLE_2023_10K"])

    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, content=archive_bytes, request=request)
    )
    paths = download_financebench(tmp_path / "fb", transport=transport)
    raw_q, docs_by_name = load_financebench_records(paths)

    assert len(raw_q) == 2
    assert len(docs_by_name) == 1
    assert (paths.pdfs_dir / "EXAMPLE_2023_10K.pdf").exists()
    assert not (paths.root_dir / "README.md").exists()

    normalized = join_and_normalize_questions(raw_q, docs_by_name)
    assert len(normalized) == 2

    q1 = normalized[0]
    assert len(q1.gold_evidence) == 2
    assert q1.gold_evidence[0]["page"] == 1
    assert q1.gold_evidence[0]["page_0_based"] == 0
    assert q1.gold_evidence[1]["page"] == 59
    assert q1.gold_evidence[1]["page_0_based"] == 58
    assert q1.gold_evidence[0]["doc_link"] == "https://example.com/2023_10k.pdf"
    assert q1.answer_type == "numeric"
    assert q1.gold_numeric == Decimal("1577.00")
    assert q1.gold_unit == "USD"

    q2 = normalized[1]
    assert q2.answer_type == "text"
    assert q2.gold_numeric is None
    assert q2.gold_evidence[0]["page"] == 13


@pytest.mark.unit
def test_missing_doc_name_raises_value_error() -> None:
    questions = [
        {
            "financebench_id": "fb_missing",
            "company": "MissingCo",
            "doc_name": "MISSING_DOC",
            "question": "Q?",
            "answer": "A",
            "evidence": [],
        }
    ]
    with pytest.raises(ValueError, match="MISSING_DOC"):
        join_and_normalize_questions(questions, {})


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw", "expected_type", "expected_num", "expected_unit"),
    [
        ("$1577.00", "numeric", Decimal("1577.00"), "USD"),
        ("1.9%", "numeric", Decimal("1.9"), "%"),
        ("-0.02", "numeric", Decimal("-0.02"), None),
        ("0", "numeric", Decimal("0"), None),
        ("Yes, revenue increased by 5%", "text", None, None),
    ],
)
def test_parse_standalone_numeric_answer(
    raw: str,
    expected_type: str,
    expected_num: Decimal | None,
    expected_unit: str | None,
) -> None:
    ans_type, num, unit, _ = parse_standalone_numeric_answer(raw)
    assert ans_type == expected_type
    assert num == expected_num
    assert unit == expected_unit


@pytest.mark.unit
@pytest.mark.parametrize(
    ("fb_id", "doc_name", "raw_0_page", "expected_1_page"),
    [
        ("financebench_id_03029", "3M_2018_10K", 59, 60),
        ("financebench_id_00807", "3M_2023Q2_10Q", 4, 5),
        ("financebench_id_04735", "ADOBE_2015_10K", 58, 59),
    ],
)
def test_three_hand_checked_pages_conversion(
    fb_id: str, doc_name: str, raw_0_page: int, expected_1_page: int
) -> None:
    """Verify deterministic 0-based -> 1-based conversion for three hand-checked questions."""
    normalized = join_and_normalize_questions(
        [
            {
                "financebench_id": fb_id,
                "company": doc_name.split("_")[0],
                "doc_name": doc_name,
                "question": "Sample",
                "answer": "1",
                "evidence": [{"doc_name": doc_name, "evidence_page_num": raw_0_page}],
            }
        ],
        {doc_name: {"doc_name": doc_name, "company": doc_name.split("_")[0]}},
    )
    assert normalized[0].gold_evidence[0]["page"] == expected_1_page


@pytest.mark.unit
def test_three_hand_checked_financebench_pdfs_if_present() -> None:
    """Verify 1-based converted pages match real FinanceBench PDF text when downloaded."""
    hand_checked = {
        "financebench_id_03029": ("3M_2018_10K", 59, 60),
        "financebench_id_00807": ("3M_2023Q2_10Q", 4, 5),
        "financebench_id_04735": ("ADOBE_2015_10K", 58, 59),
    }

    fb_root = Path(__file__).resolve().parents[2] / "data" / "external" / "financebench"
    q_jsonl = fb_root / "data" / "financebench_open_source.jsonl"
    d_jsonl = fb_root / "data" / "financebench_document_information.jsonl"
    if not (q_jsonl.exists() and d_jsonl.exists()):
        pytest.skip("Downloaded FinanceBench data not present locally")

    from filing_analyst.ingest.financebench import FinanceBenchPaths

    paths = FinanceBenchPaths(
        root_dir=fb_root,
        questions_jsonl=q_jsonl,
        documents_jsonl=d_jsonl,
        pdfs_dir=fb_root / "pdfs",
    )
    raw_q, docs_by_name = load_financebench_records(paths)
    normalized = {
        item.external_id: item for item in join_and_normalize_questions(raw_q, docs_by_name)
    }
    assert len(normalized) == len(raw_q)

    def _norm(text: str) -> str:
        return " ".join(text.lower().split())

    for fb_id, (expected_doc, raw_0_page, expected_1_page) in hand_checked.items():
        item = normalized[fb_id]
        ev0 = item.gold_evidence[0]
        assert ev0["doc_name"] == expected_doc
        assert ev0["page_0_based"] == raw_0_page
        assert ev0["page"] == expected_1_page

        pdf_path = fb_root / "pdfs" / f"{expected_doc}.pdf"
        if pdf_path.exists():
            with pymupdf.open(pdf_path) as pdf_doc:
                page_text = _norm(str(pdf_doc[expected_1_page - 1].get_text("text")))
                full_ev = _norm(str(ev0.get("evidence_text_full_page") or ""))
                assert full_ev[100:220] in page_text
