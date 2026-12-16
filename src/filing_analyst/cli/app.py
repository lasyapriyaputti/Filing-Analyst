"""Filing Analyst command-line interface (``fa``)."""

from pathlib import Path
from typing import Annotated

import typer

from filing_analyst.ingest.financebench import fetch_and_load_financebench
from filing_analyst.logging import configure_logging
from filing_analyst.settings import get_settings

app = typer.Typer(
    name="fa",
    help="Filing Analyst CLI for corpus management, querying, and evaluation.",
    no_args_is_help=True,
)
data_app = typer.Typer(help="Download and prepare corpus and benchmark datasets.")
app.add_typer(data_app, name="data")


@app.callback()
def _init_cli() -> None:
    """Initialize structured logging from settings."""
    settings = get_settings()
    configure_logging(level=settings.log_level)


@data_app.command("fetch-financebench")
def fetch_financebench_cmd(
    dest: Annotated[
        Path | None,
        typer.Option("--dest", help="Destination directory for FinanceBench files."),
    ] = None,
    force_download: Annotated[
        bool,
        typer.Option("--force-download", help="Re-download FinanceBench archive even if cached."),
    ] = False,
    no_db: Annotated[
        bool,
        typer.Option("--no-db", help="Download and normalize files without writing to MySQL."),
    ] = False,
) -> None:
    """Download the FinanceBench open sample and load questions into MySQL."""
    summary = fetch_and_load_financebench(
        dest_dir=dest,
        force_download=force_download,
        load_db=not no_db,
    )
    typer.echo(
        f"FinanceBench ready at {summary.paths.root_dir}: "
        f"questions={summary.question_count}, "
        f"documents={summary.document_count}, "
        f"pdfs={summary.pdf_count}, "
        f"multi_evidence={summary.multi_evidence_count}, "
        f"db_questions={summary.db_question_count}"
    )


if __name__ == "__main__":
    app()
