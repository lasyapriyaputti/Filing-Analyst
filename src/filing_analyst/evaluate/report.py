"""Markdown and CSV evaluation report writers under ``eval/reports/<run_id>/``."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from filing_analyst.db.models import EvalQuestion
from filing_analyst.db.repositories.eval import EvalRepository

DEFAULT_REPORTS_DIR = Path("eval/reports")


def _fmt_ci(block: dict[str, Any] | None, *, as_percent: bool = True) -> str:
    if not block:
        return "n/a"
    count = block.get("trials", block.get("count", 0))
    if not count:
        return "n/a (n=0)"
    pt = float(block.get("point", 0.0))
    lo = float(block.get("ci_lower", pt))
    hi = float(block.get("ci_upper", pt))
    if as_percent:
        return f"{pt * 100:.1f}% [{lo * 100:.1f}%, {hi * 100:.1f}%] (n={count})"
    return f"{pt:.3f} [{lo:.3f}, {hi:.3f}] (n={count})"


def render_report_markdown(
    *,
    run_id: str,
    status: str,
    summary: dict[str, Any],
    hardware: dict[str, Any] | None,
    failures: list[dict[str, Any]],
) -> str:
    """Render an evaluation run summary with 95% confidence intervals as Markdown."""
    ret = summary.get("retrieval", {})
    corr = summary.get("correctness", {})
    cits = summary.get("citations", {})
    refs = summary.get("refusals", {})
    lat = summary.get("latency_ms", {})
    cost = summary.get("cost", {})
    counts = summary.get("counts", {})

    lines = [
        f"# Evaluation Report: `{run_id}`",
        "",
        f"- **Dataset / Split:** `{summary.get('dataset')}` / `{summary.get('split')}`",
        f"- **Pipeline / Config Hash:** `{summary.get('pipeline_name')}` "
        f"(`{summary.get('config_hash')}`)",
        f"- **Run Status:** `{status}` "
        f"(`completed={counts.get('completed', 0)}`, `errors={counts.get('errors', 0)}`)",
        f"- **LLM Mode:** `{summary.get('llm_mode')}` · "
        f"**Judge Calibrated:** `{summary.get('judge_calibrated')}`",
    ]
    if summary.get("uncalibrated_judge_notice"):
        lines.append(f"- **Calibration Notice:** {summary['uncalibrated_judge_notice']}")

    if hardware:
        lines.append(
            f"- **Hardware:** OS `{hardware.get('os')}`, CPUs={hardware.get('cpu_count')}, "
            f"RAM={hardware.get('ram_gb')} GB, Python `{hardware.get('python_version')}`"
        )

    lines.extend(
        [
            "",
            "## Core Metrics (95% Confidence Intervals)",
            "",
            "| Metric | Estimate [95% CI] |",
            "|---|---|",
            f"| Doc Recall@5 | {_fmt_ci(ret.get('doc_recall_at_5'))} |",
            f"| Page Hit@5 | {_fmt_ci(ret.get('page_hit_at_5'))} |",
            f"| Page Hit@10 | {_fmt_ci(ret.get('page_hit_at_10'))} |",
            f"| Page Recall@5 | {_fmt_ci(ret.get('page_recall_at_5'))} |",
            f"| Page Recall@10 | {_fmt_ci(ret.get('page_recall_at_10'))} |",
            f"| MRR | {_fmt_ci(ret.get('mrr'), as_percent=False)} |",
            f"| Numeric Correctness | {_fmt_ci(corr.get('numeric'))} |",
            (
                f"| Judge Correctness "
                f"({'calibrated' if summary.get('judge_calibrated') else 'UNCALIBRATED'}) "
                f"| {_fmt_ci(corr.get('judge'))} |"
            ),
            f"| Citation Precision | {_fmt_ci(cits.get('precision'))} |",
            f"| Citation Recall | {_fmt_ci(cits.get('recall'))} |",
            f"| Faithfulness | {_fmt_ci(cits.get('faithfulness'))} |",
            f"| Correct Refusal Rate | {_fmt_ci(refs.get('correct_refusal_rate'))} |",
            f"| Over-Refusal Rate | {_fmt_ci(refs.get('over_refusal_rate'))} |",
            f"| Hallucinated Answer Rate | {_fmt_ci(refs.get('hallucinated_answer_rate'))} |",
            f"| Refusal Code Accuracy | {_fmt_ci(refs.get('code_accuracy'))} |",
            "",
            "## Latency & Cost",
            "",
            (
                f"- **Latency (ms):** p50={lat.get('p50', 0.0):.1f}, "
                f"p95={lat.get('p95', 0.0):.1f}, mean={lat.get('mean', 0.0):.1f} "
                f"(n={lat.get('count', 0)})"
            ),
            (
                f"- **Total Cost (USD):** \\${float(cost.get('total_usd') or 0.0):.6f} · "
                f"**Cost / Correct (USD):** {cost.get('cost_per_correct_usd')}"
            ),
            "",
            "## Refusal Confusion Matrix",
            "",
            "| | Predicted Answered | Predicted Refused |",
            "|---|---|---|",
            (
                f"| **Answerable** | {refs.get('true_answer', 0)} (`true_answer`) "
                f"| {refs.get('over_refusal', 0)} (`over_refusal`) |"
            ),
            (
                f"| **Unanswerable** | {refs.get('hallucinated_answer', 0)} "
                f"(`hallucinated_answer`) | {refs.get('correct_refusal', 0)} "
                "(`correct_refusal`) |"
            ),
        ]
    )

    if failures:
        lines.extend(
            [
                "",
                "## Failures & Errors",
                "",
                "| External ID | Status | Correctness | Refusal Outcome | Category |",
                "|---|---|---|---|---|",
            ]
        )
        for item in failures:
            lines.append(
                f"| `{item['external_id']}` | `{item['answer_status']}` | "
                f"`{item['correctness']}` | `{item['refusal_outcome']}` | "
                f"`{item['failure_category'] or 'unclassified'}` |"
            )

    lines.append("")
    return "\n".join(lines)


def write_eval_report(
    session: Session,
    run_id: str,
    *,
    output_dir: Path | None = None,
) -> tuple[Path, Path, Path]:
    """Write ``report.md``, ``results.csv``, and ``summary.json`` for ``run_id``."""
    repo = EvalRepository(session)
    run = repo.get_run(run_id)
    if run is None:
        raise ValueError(f"Evaluation run not found: {run_id}")

    results = repo.list_results(run_id)
    q_ids = [r.question_id for r in results]
    q_map: dict[str, EvalQuestion] = {}
    if q_ids:
        q_rows = session.scalars(select(EvalQuestion).where(EvalQuestion.id.in_(q_ids))).all()
        q_map = {q.id: q for q in q_rows}

    report_root = output_dir or (DEFAULT_REPORTS_DIR / run_id)
    report_root.mkdir(parents=True, exist_ok=True)

    md_path = report_root / "report.md"
    csv_path = report_root / "results.csv"
    summary_path = report_root / "summary.json"

    failures: list[dict[str, Any]] = []
    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "external_id",
                "split",
                "answerable",
                "answer_status",
                "correctness",
                "correctness_method",
                "refusal_outcome",
                "doc_recall_at_5",
                "page_hit_at_5",
                "page_hit_at_10",
                "page_recall_at_5",
                "reciprocal_rank",
                "citation_precision",
                "citation_recall",
                "faithfulness_score",
                "latency_ms",
                "cost_usd",
                "failure_category",
            ],
        )
        writer.writeheader()
        for r in results:
            q = q_map.get(r.question_id)
            ext_id = q.external_id if q is not None else r.question_id
            split_name = q.split if q is not None else run.split
            answerable = q.answerable if q is not None else True
            ret = r.retrieval or {}
            writer.writerow(
                {
                    "external_id": ext_id,
                    "split": split_name,
                    "answerable": answerable,
                    "answer_status": r.answer_status,
                    "correctness": r.correctness,
                    "correctness_method": r.correctness_method,
                    "refusal_outcome": r.refusal_outcome,
                    "doc_recall_at_5": ret.get("doc_recall_at_5"),
                    "page_hit_at_5": ret.get("page_hit_at_5"),
                    "page_hit_at_10": ret.get("page_hit_at_10"),
                    "page_recall_at_5": ret.get("page_recall_at_5"),
                    "reciprocal_rank": ret.get("reciprocal_rank"),
                    "citation_precision": r.citation_precision,
                    "citation_recall": r.citation_recall,
                    "faithfulness_score": r.faithfulness_score,
                    "latency_ms": r.latency_ms,
                    "cost_usd": r.cost_usd,
                    "failure_category": r.failure_category,
                }
            )
            is_fail = (
                r.answer_status == "error"
                or r.correctness == "incorrect"
                or r.refusal_outcome in ("over_refusal", "hallucinated_answer")
                or (
                    ret.get("status") == "evaluated"
                    and float(ret.get("page_hit_at_10") or 0.0) < 0.5
                )
            )
            if is_fail:
                failures.append(
                    {
                        "external_id": ext_id,
                        "answer_status": r.answer_status,
                        "correctness": r.correctness,
                        "refusal_outcome": r.refusal_outcome,
                        "failure_category": r.failure_category,
                    }
                )

    summary = dict(run.summary or {})
    md_text = render_report_markdown(
        run_id=run_id,
        status=run.status,
        summary=summary,
        hardware=run.hardware,
        failures=failures,
    )
    md_path.write_text(md_text, encoding="utf-8")
    summary_path.write_text(
        json.dumps(summary, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return md_path, csv_path, summary_path
