"""Offline replay-mode end-to-end smoke evaluation across corpus, Qdrant, pipeline, and runner."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from sqlalchemy import delete, select
from tests.fixtures.make_fixtures import create_pdf_from_pages
from tests.integration.test_baseline_pipeline import (
    _DeterministicHashBackend,
    _WordTokenizer,
)
from typer.testing import CliRunner

from filing_analyst.cli.app import app, build_corpus_from_manifest, build_dense_index
from filing_analyst.db.models import (
    Collection,
    Company,
    Document,
    EvalDataset,
    EvalQuestion,
    EvalResult,
    EvalRun,
    LlmCache,
    PipelineConfig,
    QueryLog,
)
from filing_analyst.db.repositories.eval import EvalRepository
from filing_analyst.db.session import create_session_factory, session_scope
from filing_analyst.evaluate.report import write_eval_report
from filing_analyst.evaluate.runner import compare_eval_runs, run_evaluation
from filing_analyst.index.embedder import DenseEmbedder, SqliteEmbeddingCache
from filing_analyst.index.qdrant_store import QdrantChunkStore
from filing_analyst.index.versions import collection_name_for_version
from filing_analyst.llm.cache import CacheEntry, MySqlLlmCache, compute_cache_key
from filing_analyst.pipeline.config import load_pipeline_config
from filing_analyst.pipeline.pipeline import BaselinePipeline
from filing_analyst.reason.generator import GeneratedAnswerSchema, build_baseline_messages
from filing_analyst.retrieve.hybrid import DenseRetriever


@pytest.mark.eval_smoke
def test_replay_mode_smoke_evaluation_end_to_end(tmp_path: Path) -> None:
    tag = uuid4().hex[:8]
    index_version = f"idx_smoke_{tag}_v1"
    collection_name = f"col_smoke_{tag}"
    ds_name = f"smoke_ds_{tag}"
    qdrant_collection = collection_name_for_version(index_version)

    pdf_path = tmp_path / "SMK_2024_10K.pdf"
    create_pdf_from_pages(
        pdf_path,
        [
            "SmokeTest Holdings FY2024 Form 10-K. Consolidated revenue was $420 million.",
            "SmokeTest Holdings FY2024 Form 10-K. Operating income was $95 million.",
        ],
    )
    manifest_path = tmp_path / "manifest.yaml"
    manifest_path.write_text(
        yaml.safe_dump(
            {
                "collection": {
                    "name": collection_name,
                    "description": "Offline smoke test corpus",
                },
                "companies": [
                    {
                        "cik": f"0099{tag[:6]}",
                        "ticker": "SMK",
                        "name": "SmokeTest Holdings",
                        "fb_company": "SmokeTest Holdings",
                        "aliases": ["SmokeTest"],
                    }
                ],
                "documents": [
                    {
                        "doc_name": f"SMK_2024_10K_{tag}",
                        "cik": f"0099{tag[:6]}",
                        "ticker": "SMK",
                        "form": "10-K",
                        "fiscal_year": 2024,
                        "fiscal_period": "FY",
                        "path": str(pdf_path),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    cfg_path = tmp_path / "smoke_b0.yaml"
    cfg_path.write_text(
        f"""
name: b0_smoke_{tag}
index_version: {index_version}
embedding:
  model: fake/smoke-dense
  batch_size: 8
retrieval:
  mode: dense_only
  top_k: 5
generation:
  provider: groq
  model: openai/gpt-oss-120b
  temperature: 0.0
  max_tokens: 512
  prompt_version: b0_v1
""".strip()
        + "\n",
        encoding="utf-8",
    )
    cfg = load_pipeline_config(cfg_path)

    tokenizer = _WordTokenizer()
    embedder = DenseEmbedder(
        model_name="fake/smoke-dense",
        backend=_DeterministicHashBackend(model_name="fake/smoke-dense", dimension=16),
        cache=SqliteEmbeddingCache(tmp_path / "emb.sqlite"),
        batch_size=8,
    )
    store = QdrantChunkStore()
    cache = MySqlLlmCache(create_session_factory())

    ds_id = str(uuid4())
    doc_ids: list[str] = []
    cache_keys: list[str] = []

    try:
        build_corpus_from_manifest(
            manifest_path=manifest_path,
            index_version=index_version,
            dense_model="fake/smoke-dense",
            tokenizer=tokenizer,
        )
        build_dense_index(
            index_version=index_version,
            model_name="fake/smoke-dense",
            embedder=embedder,
            store=store,
        )

        # Seed replay cache deterministically for exact retrieved chunks of 3 smoke questions.
        retriever = DenseRetriever(embedder=embedder, store=store, index_version=index_version)
        q1_text = "What was SmokeTest Holdings FY2024 consolidated revenue?"
        q2_text = "What was SmokeTest Holdings FY2024 operating income?"
        q3_text = "What is the FY2030 revenue forecast for SmokeTest Holdings?"

        doc_name = f"SMK_2024_10K_{tag}"
        r1 = retriever.retrieve(q1_text, top_k=5)
        r2 = retriever.retrieve(q2_text, top_k=5)
        r3 = retriever.retrieve(q3_text, top_k=5)
        doc_ids = list({c.document_id for c in r1.chunks})

        def _seed_replay(
            q_text: str, ret_chunks: tuple[object, ...], payload: dict[str, object]
        ) -> None:
            msgs = build_baseline_messages(q_text, ret_chunks)  # type: ignore[arg-type]
            request_payload = {
                "provider": "groq",
                "model": cfg.generation.model,
                "messages": [{"role": m["role"], "content": m["content"]} for m in msgs],
                "schema": GeneratedAnswerSchema.model_json_schema(),
                "tools": None,
                "temperature": float(cfg.generation.temperature),
                "max_tokens": int(cfg.generation.max_tokens),
            }
            key = compute_cache_key(request_payload)
            cache_keys.append(key)
            cache.put(
                CacheEntry(
                    cache_key=key,
                    provider="groq",
                    model=cfg.generation.model,
                    request_json=request_payload,
                    response_json={
                        "text": json.dumps(payload),
                        "model": cfg.generation.model,
                        "usage": {"input_tokens": 120, "output_tokens": 30},
                        "stop_reason": "stop",
                    },
                    input_tokens=120,
                    output_tokens=30,
                    cost_usd=Decimal("0.000061"),
                )
            )

        c1 = next(c for c in r1.chunks if (c.page_start or 0) <= 1 <= (c.page_end or 0))
        c2 = next(c for c in r2.chunks if (c.page_start or 0) <= 2 <= (c.page_end or 0))
        _seed_replay(
            q1_text,
            r1.chunks,
            {
                "answer_status": "answered",
                "answer": f"Consolidated revenue was $420 million [{doc_name}, p. 1].",
                "insufficient_evidence": False,
                "citations": [
                    {
                        "chunk_id": c1.chunk_id,
                        "doc_name": doc_name,
                        "page_start": 1,
                        "page_end": 1,
                        "quote": "Consolidated revenue was $420 million.",
                    }
                ],
            },
        )
        _seed_replay(
            q2_text,
            r2.chunks,
            {
                "answer_status": "answered",
                "answer": f"Operating income was $95 million [{doc_name}, p. 2].",
                "insufficient_evidence": False,
                "citations": [
                    {
                        "chunk_id": c2.chunk_id,
                        "doc_name": doc_name,
                        "page_start": 2,
                        "page_end": 2,
                        "quote": "Operating income was $95 million.",
                    }
                ],
            },
        )
        _seed_replay(
            q3_text,
            r3.chunks,
            {
                "answer_status": "refused",
                "answer": "Insufficient evidence: the filing does not disclose a FY2030 forecast.",
                "insufficient_evidence": True,
                "citations": [],
            },
        )

        with session_scope() as session:
            session.add(
                EvalDataset(
                    id=ds_id,
                    name=ds_name,
                    version="v1",
                    source="synthetic",
                    license="CC-BY-NC-4.0",
                    description="Offline smoke evaluation dataset",
                    n_questions=3,
                )
            )
            session.flush()
            session.add_all(
                [
                    EvalQuestion(
                        id=str(uuid4()),
                        dataset_id=ds_id,
                        external_id=f"{tag}_1",
                        split="dev",
                        question=q1_text,
                        gold_answer="$420 million",
                        answer_type="numeric",
                        gold_numeric=Decimal("420000000"),
                        answerable=True,
                        gold_evidence=[{"doc_name": doc_name, "page": 1, "quote": "$420 million"}],
                    ),
                    EvalQuestion(
                        id=str(uuid4()),
                        dataset_id=ds_id,
                        external_id=f"{tag}_2",
                        split="dev",
                        question=q2_text,
                        gold_answer="$95 million",
                        answer_type="numeric",
                        gold_numeric=Decimal("95000000"),
                        answerable=True,
                        gold_evidence=[{"doc_name": doc_name, "page": 2, "quote": "$95 million"}],
                    ),
                    EvalQuestion(
                        id=str(uuid4()),
                        dataset_id=ds_id,
                        external_id=f"{tag}_3",
                        split="dev",
                        question=q3_text,
                        gold_answer=None,
                        answer_type="refusal",
                        answerable=False,
                        expected_refusal_code="OUT_OF_SCOPE",
                        question_type="forecast_advice",
                        gold_evidence=[],
                    ),
                ]
            )

        with BaselinePipeline.from_config(
            cfg,
            mode="replay",
            cache=cache,
            embedder=embedder,
            store=store,
            persist_logs=True,
        ) as pipeline:
            run1 = run_evaluation(
                dataset_name=ds_name,
                split="dev",
                config=cfg,
                question_runner=lambda item: pipeline.run(item.question, source="eval"),
                llm_mode="replay",
            )

        # Simulate 3 independent mode="record" runs where Run 1 differs from Run 3,
        # then verify mode="replay" (provider=None) reproduces Run 3's exact per-question outputs.
        class _SequencedRecordProvider:
            provider_name = "groq"

            def __init__(self, responses_by_prompt: list[dict[str, str]]) -> None:
                self._batches = list(responses_by_prompt)
                self.calls = 0

            def complete(
                self,
                messages: object,
                model: str,
                schema: object = None,
                tools: object = None,
                temperature: float = 0.0,
                max_tokens: int | None = None,
            ) -> object:
                from filing_analyst.llm.client import ProviderResult, TokenUsage

                _ = (schema, tools, temperature, max_tokens)
                self.calls += 1
                user_msg = str(messages[-1]["content"])  # type: ignore[index]
                chosen_batch = self._batches[0]
                for key, payload_str in chosen_batch.items():
                    if key in user_msg:
                        return ProviderResult(
                            text=payload_str,
                            model=model,
                            usage=TokenUsage(input_tokens=130, output_tokens=35),
                            stop_reason="stop",
                        )
                raise AssertionError(f"Unexpected question in prompt: {user_msg[:120]}")

        batch_run1 = {
            q1_text: json.dumps(
                {
                    "answer_status": "answered",
                    "answer": f"Revenue was $420 million (run 1 wording) [{doc_name}, p. 1].",
                    "insufficient_evidence": False,
                    "citations": [
                        {
                            "chunk_id": c1.chunk_id,
                            "doc_name": doc_name,
                            "page_start": 1,
                            "page_end": 1,
                            "quote": "Consolidated revenue was $420 million.",
                        }
                    ],
                }
            ),
            q2_text: json.dumps(
                {
                    "answer_status": "answered",
                    "answer": f"Operating income was $95 million (run 1) [{doc_name}, p. 2].",
                    "insufficient_evidence": False,
                    "citations": [
                        {
                            "chunk_id": c2.chunk_id,
                            "doc_name": doc_name,
                            "page_start": 2,
                            "page_end": 2,
                            "quote": "Operating income was $95 million.",
                        }
                    ],
                }
            ),
            q3_text: json.dumps(
                {
                    "answer_status": "refused",
                    "answer": "Insufficient evidence in filing (run 1).",
                    "insufficient_evidence": True,
                    "citations": [],
                }
            ),
        }
        batch_run3 = {
            q1_text: json.dumps(
                {
                    "answer_status": "answered",
                    "answer": f"Consolidated revenue was $420 million [{doc_name}, p. 1].",
                    "insufficient_evidence": False,
                    "citations": [
                        {
                            "chunk_id": c1.chunk_id,
                            "doc_name": doc_name,
                            "page_start": 1,
                            "page_end": 1,
                            "quote": "Consolidated revenue was $420 million.",
                        }
                    ],
                }
            ),
            q2_text: json.dumps(
                {
                    "answer_status": "answered",
                    "answer": f"Operating income was $95 million [{doc_name}, p. 2].",
                    "insufficient_evidence": False,
                    "citations": [
                        {
                            "chunk_id": c2.chunk_id,
                            "doc_name": doc_name,
                            "page_start": 2,
                            "page_end": 2,
                            "quote": "Operating income was $95 million.",
                        }
                    ],
                }
            ),
            q3_text: json.dumps(
                {
                    "answer_status": "refused",
                    "answer": (
                        "Insufficient evidence: the filing does not disclose a FY2030 forecast."
                    ),
                    "insufficient_evidence": True,
                    "citations": [],
                }
            ),
        }

        rec_provider_1 = _SequencedRecordProvider([batch_run1])
        rec_provider_3 = _SequencedRecordProvider([batch_run3])
        with BaselinePipeline.from_config(
            cfg,
            mode="record",
            provider=rec_provider_1,  # type: ignore[arg-type]
            cache=cache,
            embedder=embedder,
            store=store,
            persist_logs=True,
        ) as pipe_rec_1:
            rec_run1 = run_evaluation(
                dataset_name=ds_name,
                split="dev",
                config=cfg,
                question_runner=lambda item: pipe_rec_1.run(item.question, source="eval"),
                llm_mode="record",
            )
        assert rec_provider_1.calls == 3

        with BaselinePipeline.from_config(
            cfg,
            mode="record",
            provider=rec_provider_3,  # type: ignore[arg-type]
            cache=cache,
            embedder=embedder,
            store=store,
            persist_logs=True,
        ) as pipe_rec_3:
            rec_run3 = run_evaluation(
                dataset_name=ds_name,
                split="dev",
                config=cfg,
                question_runner=lambda item: pipe_rec_3.run(item.question, source="eval"),
                llm_mode="record",
            )
        assert rec_provider_3.calls == 3

        # Offline replay after Run 3 with provider=None must reproduce Run 3 identically.
        with BaselinePipeline.from_config(
            cfg,
            mode="replay",
            provider=None,
            cache=cache,
            embedder=embedder,
            store=store,
            persist_logs=True,
        ) as pipe_replay:
            run2 = run_evaluation(
                dataset_name=ds_name,
                split="dev",
                config=cfg,
                question_runner=lambda item: pipe_replay.run(item.question, source="eval"),
                llm_mode="replay",
            )

        assert run1.status == "succeeded"
        assert rec_run1.status == "succeeded"
        assert rec_run3.status == "succeeded"
        assert run2.status == "succeeded"
        assert run1.summary["retrieval"]["page_hit_at_5"]["point"] == pytest.approx(1.0)
        assert run1.summary["correctness"]["numeric"]["point"] == pytest.approx(1.0)
        assert run1.summary["refusals"]["correct_refusal_rate"]["point"] == pytest.approx(1.0)
        assert run1.summary["citations"]["precision"]["point"] == pytest.approx(1.0)
        assert run1.summary["citations"]["recall"]["point"] == pytest.approx(1.0)

        with session_scope() as session:
            md_p, _, _ = write_eval_report(
                session,
                run1.run_id,
                output_dir=tmp_path / "smoke_rep",
            )
            assert md_p.is_file()

            # Aggregate metrics match between rec_run1 and rec_run3, yet per-question text differs.
            comp_1_vs_3 = compare_eval_runs(
                session, rec_run1.run_id, rec_run3.run_id, n_resamples=200
            )
            assert comp_1_vs_3["metrics"]["numeric_correctness"]["delta_mean"] == pytest.approx(0.0)
            assert comp_1_vs_3["output_parity"]["mismatch_count"] == 3

            # Replay vs Run 3 reproduces exact per-question outputs (text, status, citations).
            comp = compare_eval_runs(session, rec_run3.run_id, run2.run_id, n_resamples=200)
            assert comp["metrics"]["numeric_correctness"]["delta_mean"] == pytest.approx(0.0)
            assert comp["output_parity"]["compared_questions"] == 3
            assert comp["output_parity"]["exact_matches"] == 3
            assert comp["output_parity"]["mismatch_count"] == 0

            res_3 = {
                r.question_id: r for r in EvalRepository(session).list_results(rec_run3.run_id)
            }
            res_rep = {r.question_id: r for r in EvalRepository(session).list_results(run2.run_id)}
            for qid, r3_row in res_3.items():
                rep_row = res_rep[qid]
                assert rep_row.predicted_answer == r3_row.predicted_answer
                assert rep_row.answer_status == r3_row.answer_status
                assert rep_row.refusal_outcome == r3_row.refusal_outcome
                qlog_3 = session.get(QueryLog, r3_row.query_log_id)
                qlog_rep = session.get(QueryLog, rep_row.query_log_id)
                assert qlog_3 is not None and qlog_rep is not None
                assert qlog_rep.citations == qlog_3.citations
                assert qlog_3.token_usage is not None
                assert qlog_3.token_usage["total_tokens"] == 165

        cli = CliRunner()
        res = cli.invoke(
            app, ["eval", "compare", rec_run3.run_id, run2.run_id, "--n-resamples", "200"]
        )
        assert res.exit_code == 0, res.output
        assert "95% CI" in res.output
        assert "3/3 matches" in res.output
    finally:
        store.delete_collection(qdrant_collection)
        store.close()
        with session_scope() as session:
            run_ids = list(
                session.execute(select(EvalRun.id).where(EvalRun.dataset_id == ds_id)).scalars()
            )
            if run_ids:
                session.execute(delete(EvalResult).where(EvalResult.run_id.in_(run_ids)))
                session.execute(delete(EvalRun).where(EvalRun.id.in_(run_ids)))
            session.execute(delete(EvalQuestion).where(EvalQuestion.dataset_id == ds_id))
            session.execute(delete(EvalDataset).where(EvalDataset.id == ds_id))
            session.execute(
                delete(QueryLog).where(
                    QueryLog.question.in_(
                        [
                            "What was SmokeTest Holdings FY2024 consolidated revenue?",
                            "What was SmokeTest Holdings FY2024 operating income?",
                            "What is the FY2030 revenue forecast for SmokeTest Holdings?",
                        ]
                    )
                )
            )
            session.execute(
                delete(PipelineConfig).where(PipelineConfig.config_hash == cfg.config_hash)
            )
            if doc_ids:
                session.execute(delete(Document).where(Document.id.in_(doc_ids)))
            session.execute(delete(Collection).where(Collection.name == collection_name))
            session.execute(delete(Company).where(Company.cik == f"0099{tag[:6]}"))
            if cache_keys:
                session.execute(delete(LlmCache).where(LlmCache.cache_key.in_(cache_keys)))
