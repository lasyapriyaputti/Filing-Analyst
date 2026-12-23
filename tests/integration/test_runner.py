"""Integration tests for T-3.5 evaluation runner, reports, compare, gate, and CLI."""

from __future__ import annotations

import csv
import json
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import delete, select
from typer.testing import CliRunner

from filing_analyst.cli.app import app
from filing_analyst.db.models import EvalDataset, EvalQuestion, EvalResult, EvalRun, PipelineConfig
from filing_analyst.db.repositories.eval import EvalRepository
from filing_analyst.db.session import session_scope
from filing_analyst.evaluate.datasets import (
    CUSTOM_UNANSWERABLE_DATASET_NAME,
    CUSTOM_UNANSWERABLE_DATASET_VERSION,
    LoadedEvalQuestion,
    sync_custom_unanswerable_to_db,
)
from filing_analyst.evaluate.gate import evaluate_regression_gate
from filing_analyst.evaluate.report import write_eval_report
from filing_analyst.evaluate.runner import (
    TestSplitGuardError,
    compare_eval_runs,
    run_evaluation,
)
from filing_analyst.llm.client import TokenUsage
from filing_analyst.pipeline.config import PipelineConfigSpec, load_pipeline_config
from filing_analyst.pipeline.pipeline import PipelineResult
from filing_analyst.reason.generator import AnswerCitation, GenerationResult
from filing_analyst.retrieve.hybrid import RetrievalResult, RetrievedChunk


def _make_synthetic_result(
    item: LoadedEvalQuestion,
    *,
    hit_page: int,
    answer_text: str,
    answer_status: str = "answered",
    refusal_code: str | None = None,
    latency_ms: float = 120.0,
    cited_page: int | None = None,
) -> PipelineResult:
    doc_id = f"doc_{item.external_id}"
    doc_name = item.gold_evidence[0].doc_name if item.gold_evidence else "SYNTH_DOC_2023_10K"
    chunk_id = f"chk_{item.external_id}"
    use_cite_page = cited_page if cited_page is not None else hit_page
    chunk = RetrievedChunk(
        rank=1,
        chunk_id=chunk_id,
        score=0.92,
        text="Total revenue was $100 million in FY2023.",
        embed_text="Total revenue was $100 million in FY2023.",
        document_id=doc_id,
        doc_name=doc_name,
        collection_id="col_synth",
        company_id="cmp_synth",
        company_name="Synthetic Corp",
        ticker="SYN",
        form_type="10-K",
        fiscal_year=2023,
        fiscal_period="FY",
        page_start=hit_page,
        page_end=hit_page,
        chunk_type="text",
        index_version="idx_synth_v1",
    )
    citations = (
        (
            AnswerCitation(
                chunk_id=chunk_id,
                document_id=doc_id,
                doc_name=doc_name,
                company="Synthetic Corp",
                filing="10-K 2023",
                page_start=use_cite_page,
                page_end=use_cite_page,
                quote="Total revenue was $100 million in FY2023.",
            ),
        )
        if answer_status == "answered"
        else ()
    )
    retrieval = RetrievalResult(
        query=item.question,
        index_version="idx_synth_v1",
        collection_name="filings_chunks_idx_synth_v1",
        top_k=5,
        chunks=(chunk,),
        elapsed_ms=25.0,
    )
    generation = GenerationResult(
        answer_status="answered" if answer_status == "answered" else "refused",
        refusal_code=refusal_code,
        answer_text=answer_text,
        citations=citations,
        model="openai/gpt-oss-120b",
        prompt_version="b0_v1",
        usage=TokenUsage(input_tokens=100, output_tokens=20),
        cost_usd=Decimal("0.000600"),
        cached=False,
        cache_key=None,
        elapsed_ms=max(1.0, latency_ms - 25.0),
    )
    return PipelineResult(
        query_log_id=None,
        question=item.question,
        answer_status=answer_status,
        refusal_code=refusal_code,
        answer_text=answer_text,
        citations=citations,
        retrieval=retrieval,
        generation=generation,
        latency_ms={
            "retrieval_ms": 25.0,
            "generation_ms": max(1.0, latency_ms - 25.0),
            "total_ms": latency_ms,
        },
        pipeline_name="b0_baseline",
        config_hash="synth_hash",
    )


def _seed_synthetic_dataset(ds_name: str) -> tuple[str, list[str]]:
    ds_id = str(uuid4())
    q_ids: list[str] = []
    with session_scope() as session:
        ds = EvalDataset(
            id=ds_id,
            name=ds_name,
            version="v1",
            source="synthetic",
            license="CC-BY-NC-4.0",
            description="Synthetic test dataset",
            n_questions=4,
        )
        session.add(ds)
        session.flush()

        rows = [
            EvalQuestion(
                id=str(uuid4()),
                dataset_id=ds_id,
                external_id=f"{ds_name}_q1_num",
                split="dev",
                question="What was FY2023 revenue?",
                gold_answer="$100 million",
                answer_type="numeric",
                gold_numeric=Decimal("100000000"),
                gold_unit="USD",
                tolerance_rel=Decimal("0.02"),
                answerable=True,
                question_type="numeric",
                reasoning_type="single_hop",
                gold_evidence=[{"doc_name": "SYN_2023_10K", "page": 10, "quote": "Revenue $100M"}],
            ),
            EvalQuestion(
                id=str(uuid4()),
                dataset_id=ds_id,
                external_id=f"{ds_name}_q2_err",
                split="dev",
                question="What was FY2023 net income?",
                gold_answer="$20 million",
                answer_type="numeric",
                gold_numeric=Decimal("20000000"),
                gold_unit="USD",
                tolerance_rel=Decimal("0.02"),
                answerable=True,
                question_type="numeric",
                reasoning_type="single_hop",
                gold_evidence=[{"doc_name": "SYN_2023_10K", "page": 12, "quote": "NI $20M"}],
            ),
            EvalQuestion(
                id=str(uuid4()),
                dataset_id=ds_id,
                external_id=f"{ds_name}_q2b_miss",
                split="dev",
                question="What was FY2023 EBITDA?",
                gold_answer="$30 million",
                answer_type="numeric",
                gold_numeric=Decimal("30000000"),
                gold_unit="USD",
                tolerance_rel=Decimal("0.02"),
                answerable=True,
                question_type="numeric",
                reasoning_type="single_hop",
                gold_evidence=[{"doc_name": "SYN_2023_10K", "page": 14, "quote": "EBITDA $30M"}],
            ),
            EvalQuestion(
                id=str(uuid4()),
                dataset_id=ds_id,
                external_id=f"{ds_name}_q3_unans",
                split="dev",
                question="What is Acme Corp revenue?",
                gold_answer=None,
                answer_type="refusal",
                answerable=False,
                expected_refusal_code="COMPANY_NOT_IN_CORPUS",
                question_type="company_absent",
                reasoning_type="refusal",
                gold_evidence=[],
            ),
            EvalQuestion(
                id=str(uuid4()),
                dataset_id=ds_id,
                external_id=f"{ds_name}_q4_test",
                split="test",
                question="What was FY2023 cash?",
                gold_answer="$50 million",
                answer_type="numeric",
                gold_numeric=Decimal("50000000"),
                gold_unit="USD",
                tolerance_rel=Decimal("0.02"),
                answerable=True,
                question_type="numeric",
                reasoning_type="single_hop",
                gold_evidence=[{"doc_name": "SYN_2023_10K", "page": 15, "quote": "Cash $50M"}],
            ),
        ]
        for q in rows:
            session.add(q)
            q_ids.append(q.id)
    return ds_id, q_ids


def _cleanup_synthetic_dataset(ds_id: str, cfg_hashes: list[str]) -> None:
    with session_scope() as session:
        run_ids = list(
            session.execute(select(EvalRun.id).where(EvalRun.dataset_id == ds_id)).scalars()
        )
        if run_ids:
            session.execute(delete(EvalResult).where(EvalResult.run_id.in_(run_ids)))
            session.execute(delete(EvalRun).where(EvalRun.id.in_(run_ids)))
        session.execute(delete(EvalQuestion).where(EvalQuestion.dataset_id == ds_id))
        session.execute(delete(EvalDataset).where(EvalDataset.id == ds_id))
        for ch in cfg_hashes:
            session.execute(delete(PipelineConfig).where(PipelineConfig.config_hash == ch))


def _isolated_config(tmp_path: Path, name: str = "b0_test_runner") -> PipelineConfigSpec:
    cfg_path = tmp_path / f"{name}.yaml"
    base_spec = load_pipeline_config()
    cfg_path.write_text(
        f"""
name: {name}
index_version: {base_spec.index_version}
embedding:
  model: {base_spec.embedding.model}
  batch_size: {base_spec.embedding.batch_size}
retrieval:
  mode: {base_spec.retrieval.mode}
  top_k: {base_spec.retrieval.top_k}
generation:
  provider: {base_spec.generation.provider}
  model: {base_spec.generation.model}
  temperature: {base_spec.generation.temperature}
  max_tokens: {base_spec.generation.max_tokens}
  prompt_version: {base_spec.generation.prompt_version}
""".strip()
        + "\n",
        encoding="utf-8",
    )
    return load_pipeline_config(cfg_path)


def test_sync_custom_unanswerable_to_db_idempotent() -> None:
    with session_scope() as session:
        ds, count = sync_custom_unanswerable_to_db(session)
        assert ds.name == CUSTOM_UNANSWERABLE_DATASET_NAME
        assert ds.version == CUSTOM_UNANSWERABLE_DATASET_VERSION
        assert count == 42

        ds_again, count_again = sync_custom_unanswerable_to_db(session)
        assert ds_again.id == ds.id
        assert count_again == 42


def test_runner_metrics_resume_error_capture_test_guard_reports_compare_and_cli(
    tmp_path: Path,
) -> None:
    ds_name = f"synth_eval_{uuid4().hex[:8]}"
    ds_id, q_ids = _seed_synthetic_dataset(ds_name)
    cfg_a = _isolated_config(tmp_path, f"cfg_a_{uuid4().hex[:6]}")
    cfg_b = _isolated_config(tmp_path, f"cfg_b_{uuid4().hex[:6]}")

    try:
        # 1. Synthetic dev run A: q1_num correct + hit page 10; q2_err raises RuntimeError;
        # q3_unans correctly refuses with COMPANY_NOT_IN_CORPUS.
        def _runner_a(item: LoadedEvalQuestion) -> PipelineResult:
            if item.external_id.endswith("_q2_err"):
                raise RuntimeError("Injected pipeline failure")
            if item.external_id.endswith("_q2b_miss"):
                return _make_synthetic_result(
                    item,
                    hit_page=99,
                    answer_text="EBITDA was $999 million.",
                    latency_ms=140.0,
                )
            if not item.answerable:
                return _make_synthetic_result(
                    item,
                    hit_page=1,
                    answer_text="Company not present in corpus.",
                    answer_status="refused",
                    refusal_code="COMPANY_NOT_IN_CORPUS",
                    latency_ms=80.0,
                )
            return _make_synthetic_result(
                item,
                hit_page=10,
                answer_text="Revenue was $100 million.",
                latency_ms=120.0,
            )

        out_a = run_evaluation(
            dataset_name=ds_name,
            split="dev",
            config=cfg_a,
            question_runner=_runner_a,
            llm_mode="replay",
            max_concurrency=2,
            notes="synthetic run A",
        )
        assert out_a.status == "failed"
        assert len(out_a.results) == 4
        assert out_a.summary["judge_calibrated"] is False
        assert "uncalibrated" in (out_a.summary.get("uncalibrated_judge_notice") or "").lower()
        assert out_a.summary["counts"]["errors"] == 1
        assert out_a.summary["retrieval"]["page_hit_at_10"]["point"] == pytest.approx(0.5)
        assert out_a.summary["correctness"]["numeric"]["point"] == pytest.approx(0.5)
        assert out_a.summary["refusals"]["correct_refusal_rate"]["point"] == pytest.approx(1.0)
        assert out_a.summary["refusals"]["code_accuracy"]["point"] == pytest.approx(1.0)

        with session_scope() as session:
            db_run = EvalRepository(session).get_run(out_a.run_id)
            assert db_run is not None
            assert db_run.hardware is not None
            assert "cpu_count" in db_run.hardware

        # 2. Interrupted partial run -> resume_run_id completes remaining questions cleanly.
        partial_run_id = str(uuid4())
        with session_scope() as session:
            from filing_analyst.pipeline.config import ensure_pipeline_config_record

            cfg_b_row = ensure_pipeline_config_record(session, cfg_b)
            repo = EvalRepository(session)
            repo.create_run(
                EvalRun(
                    id=partial_run_id,
                    dataset_id=ds_id,
                    split="dev",
                    pipeline_config_id=cfg_b_row.id,
                    status="running",
                )
            )
            repo.upsert_result(
                EvalResult(
                    id=str(uuid4()),
                    run_id=partial_run_id,
                    question_id=q_ids[0],
                    answer_status="answered",
                    predicted_answer="Revenue was $100 million.",
                    correctness="correct",
                    correctness_method="numeric",
                    refusal_outcome="true_answer",
                    retrieval={
                        "status": "evaluated",
                        "doc_recall_at_5": 1.0,
                        "page_hit_at_5": 1.0,
                        "page_hit_at_10": 1.0,
                        "page_recall_at_5": 1.0,
                        "page_recall_at_10": 1.0,
                        "reciprocal_rank": 1.0,
                    },
                    latency_ms=100,
                    cost_usd=Decimal("0.000500"),
                )
            )

        resumed_calls: list[str] = []

        def _runner_b(item: LoadedEvalQuestion) -> PipelineResult:
            resumed_calls.append(item.external_id)
            if not item.answerable:
                return _make_synthetic_result(
                    item,
                    hit_page=1,
                    answer_text="Company absent.",
                    answer_status="refused",
                    refusal_code="COMPANY_NOT_IN_CORPUS",
                    latency_ms=90.0,
                )
            if item.external_id.endswith("_q2b_miss"):
                return _make_synthetic_result(
                    item,
                    hit_page=14,
                    answer_text="EBITDA was $30 million.",
                    latency_ms=115.0,
                )
            return _make_synthetic_result(
                item,
                hit_page=12,
                answer_text="Net income was $20 million.",
                latency_ms=110.0,
            )

        out_b = run_evaluation(
            dataset_name=ds_name,
            split="dev",
            config=cfg_b,
            question_runner=_runner_b,
            llm_mode="replay",
            resume_run_id=partial_run_id,
        )
        assert out_b.run_id == partial_run_id
        # q1 was already saved; only q2, q2b, and q3 should execute.
        assert len(resumed_calls) == 3
        assert f"{ds_name}_q1_num" not in resumed_calls
        assert out_b.summary["correctness"]["numeric"]["point"] == pytest.approx(1.0)
        assert out_b.summary["counts"]["completed"] == 4

        # 3. Test-split guard blocks second unforced run, allows force_test=True.
        def _test_runner(item: LoadedEvalQuestion) -> PipelineResult:
            return _make_synthetic_result(item, hit_page=15, answer_text="$50 million")

        first_test = run_evaluation(
            dataset_name=ds_name,
            split="test",
            config=cfg_a,
            question_runner=_test_runner,
            llm_mode="replay",
        )
        assert first_test.summary["correctness"]["numeric"]["point"] == pytest.approx(1.0)

        with pytest.raises(TestSplitGuardError):
            run_evaluation(
                dataset_name=ds_name,
                split="test",
                config=cfg_a,
                question_runner=_test_runner,
                llm_mode="replay",
                force_test=False,
            )

        forced_test = run_evaluation(
            dataset_name=ds_name,
            split="test",
            config=cfg_a,
            question_runner=_test_runner,
            llm_mode="replay",
            force_test=True,
        )
        assert forced_test.run_id != first_test.run_id

        # 4. Reports, Compare, Gate, and CLI subcommands.
        with session_scope() as session:
            md_p, csv_p, sum_p = write_eval_report(
                session,
                out_a.run_id,
                output_dir=tmp_path / "rep_a",
            )
            assert md_p.is_file() and csv_p.is_file() and sum_p.is_file()
            md_text = md_p.read_text(encoding="utf-8")
            assert "Core Metrics (95% Confidence Intervals)" in md_text
            assert "UNCALIBRATED" in md_text
            with csv_p.open("r", encoding="utf-8", newline="") as handle:
                csv_rows = list(csv.DictReader(handle))
            assert len(csv_rows) == 4

            comp = compare_eval_runs(session, out_a.run_id, out_b.run_id, n_resamples=500, seed=42)
            assert comp["common_questions"] == 4
            assert comp["metrics"]["numeric_correctness"]["delta_mean"] == pytest.approx(0.5)

            gate_ok = evaluate_regression_gate(
                baseline_summary=out_a.summary,
                candidate_summary=out_b.summary,
            )
            assert gate_ok.passed is True

        runner = CliRunner()
        rep_cli = runner.invoke(
            app,
            ["eval", "report", out_b.run_id, "--output-dir", str(tmp_path / "rep_b")],
        )
        assert rep_cli.exit_code == 0, rep_cli.output

        cmp_cli = runner.invoke(
            app,
            ["eval", "compare", out_a.run_id, out_b.run_id, "--n-resamples", "500"],
        )
        assert cmp_cli.exit_code == 0, cmp_cli.output
        assert "95% CI" in cmp_cli.output
        assert "numeric_correctness" in cmp_cli.output

        gate_cli = runner.invoke(
            app,
            ["eval", "gate", out_b.run_id, "--baseline-run-id", out_a.run_id],
        )
        assert gate_cli.exit_code == 0, gate_cli.output
        assert "Regression Gate: PASS" in gate_cli.output

        fail_cli = runner.invoke(app, ["eval", "failures", out_a.run_id])
        assert fail_cli.exit_code == 0, fail_cli.output
        assert f"{ds_name}_q2_err" in fail_cli.output

        # Validate summary JSON round-trip
        parsed_summary = json.loads(sum_p.read_text(encoding="utf-8"))
        assert parsed_summary["counts"]["completed"] == 4
    finally:
        _cleanup_synthetic_dataset(ds_id, [cfg_a.config_hash, cfg_b.config_hash])


def test_resume_retries_only_errored_questions_preserves_successes_and_updates_status(
    tmp_path: Path,
) -> None:
    ds_name = f"synth_resume_err_{uuid4().hex[:8]}"
    ds_id, _ = _seed_synthetic_dataset(ds_name)
    cfg_partial = _isolated_config(tmp_path, f"cfg_p_{uuid4().hex[:6]}")
    cfg_batch = _isolated_config(tmp_path, f"cfg_batch_{uuid4().hex[:6]}")

    try:
        # 1. Partial failure (1/4 fails): final status must be "failed", 3 successes preserved.
        seen_pass_1: list[str] = []

        def _runner_pass_1(item: LoadedEvalQuestion) -> PipelineResult:
            seen_pass_1.append(item.external_id)
            if item.external_id.endswith("_q2_err"):
                raise RuntimeError("Simulated 429 retries exhausted")
            if not item.answerable:
                return _make_synthetic_result(
                    item,
                    hit_page=1,
                    answer_text="Company absent.",
                    answer_status="refused",
                    refusal_code="COMPANY_NOT_IN_CORPUS",
                )
            return _make_synthetic_result(
                item,
                hit_page=10 if item.external_id.endswith("_q1_num") else 14,
                answer_text="$100 million"
                if item.external_id.endswith("_q1_num")
                else "$30 million",
            )

        first_out = run_evaluation(
            dataset_name=ds_name,
            split="dev",
            config=cfg_partial,
            question_runner=_runner_pass_1,
            llm_mode="live",
        )
        assert first_out.status == "failed"
        assert first_out.summary["counts"]["errors"] == 1
        assert len(seen_pass_1) == 4
        preserved_ids = {
            r.question_id: (r.id, r.predicted_answer, r.latency_ms)
            for r in first_out.results
            if r.answer_status != "error"
        }
        assert len(preserved_ids) == 3

        # 2. Resume without manual DB cleanup: retry ONLY errored question; status -> succeeded.
        retried_ids: list[str] = []

        def _runner_pass_2(item: LoadedEvalQuestion) -> PipelineResult:
            retried_ids.append(item.external_id)
            return _make_synthetic_result(
                item,
                hit_page=12,
                answer_text="Net income was $20 million.",
            )

        resumed_out = run_evaluation(
            dataset_name=ds_name,
            split="dev",
            config=cfg_partial,
            question_runner=_runner_pass_2,
            llm_mode="live",
            resume_run_id=first_out.run_id,
        )
        assert retried_ids == [f"{ds_name}_q2_err"]
        assert resumed_out.status == "succeeded"
        assert resumed_out.summary["counts"]["errors"] == 0
        assert resumed_out.summary["counts"]["completed"] == 4
        assert resumed_out.summary["correctness"]["numeric"]["point"] == pytest.approx(1.0)
        for row in resumed_out.results:
            if row.question_id in preserved_ids:
                orig_id, orig_ans, orig_lat = preserved_ids[row.question_id]
                assert (row.id, row.predicted_answer, row.latency_ms) == (
                    orig_id,
                    orig_ans,
                    orig_lat,
                )

        # 3. Incomplete --max-questions batch stays status="running" until final resume.
        batch_seen: list[str] = []

        def _batch_runner(item: LoadedEvalQuestion) -> PipelineResult:
            batch_seen.append(item.external_id)
            if not item.answerable:
                return _make_synthetic_result(
                    item,
                    hit_page=1,
                    answer_text="Company absent.",
                    answer_status="refused",
                    refusal_code="COMPANY_NOT_IN_CORPUS",
                )
            return _make_synthetic_result(item, hit_page=10, answer_text="$100 million")

        batch1 = run_evaluation(
            dataset_name=ds_name,
            split="dev",
            config=cfg_batch,
            question_runner=_batch_runner,
            llm_mode="live",
            max_questions=2,
        )
        assert len(batch_seen) == 2
        assert batch1.status == "running"
        with session_scope() as session:
            db_batch1 = EvalRepository(session).get_run(batch1.run_id)
            assert db_batch1 is not None
            assert db_batch1.status == "running"
            assert db_batch1.finished_at is None

        batch2 = run_evaluation(
            dataset_name=ds_name,
            split="dev",
            config=cfg_batch,
            question_runner=_batch_runner,
            llm_mode="live",
            resume_run_id=batch1.run_id,
        )
        assert len(batch_seen) == 4
        assert batch2.status == "succeeded"
        with session_scope() as session:
            db_batch2 = EvalRepository(session).get_run(batch1.run_id)
            assert db_batch2 is not None
            assert db_batch2.status == "succeeded"
            assert db_batch2.finished_at is not None
    finally:
        _cleanup_synthetic_dataset(ds_id, [cfg_partial.config_hash, cfg_batch.config_hash])
