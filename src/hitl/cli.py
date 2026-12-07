"""Command line: seed the demo CRM, ingest messages, run the worker, run the eval, verify audit."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import typer

from hitl.audit import verify_chain
from hitl.config import get_settings
from hitl.crm import contexts_from_yaml, load_yaml, seed
from hitl.db.session import make_engine, session_scope
from hitl.evaluation import load_cases, run_case, summarize, write_reports
from hitl.executor import Executor
from hitl.intake import ingest
from hitl.llm.factory import build_provider
from hitl.logging import configure_logging
from hitl.models import InboundMessage
from hitl.tools.runners import SmtpMailer
from hitl.triage import TriageService
from hitl.worker import Worker

app = typer.Typer(no_args_is_help=True, add_completion=False)


@app.callback()
def _setup() -> None:
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)


@app.command("seed")
def seed_cmd(path: Annotated[Path, typer.Argument()] = Path("data/crm.yaml")) -> None:
    """Load the synthetic CRM (idempotent). Needs the schema owner's DATABASE_URL."""
    with session_scope(make_engine(get_settings().database_url)) as session:
        seed(session, load_yaml(path))
    typer.echo(f"seeded {path}")


@app.command("ingest")
def ingest_cmd(path: Annotated[Path, typer.Argument(help="A .json file or a directory")]) -> None:
    """Store messages from JSON files. Re-running it adds nothing new (idempotent)."""
    files = sorted(path.glob("*.json")) if path.is_dir() else [path]
    created = 0
    with session_scope(make_engine(get_settings().database_url)) as session:
        for file in files:
            message = InboundMessage.model_validate_json(file.read_text(encoding="utf-8"))
            created += ingest(session, message, actor="cli")[1]
    typer.echo(f"{created} new of {len(files)} messages")


@app.command("worker")
def worker_cmd(
    once: Annotated[bool, typer.Option(help="Process what is due, then exit")] = False,
) -> None:
    """Run the agent: triage new requests and execute approved actions."""
    settings = get_settings()
    engine = make_engine(settings.database_url)
    worker = Worker(
        TriageService(engine, build_provider(settings), settings),
        Executor(
            engine,
            SmtpMailer(settings.smtp_host, settings.smtp_port, settings.smtp_timeout_seconds),
            settings,
        ),
        settings.worker_poll_seconds,
        heartbeat=Path(settings.worker_heartbeat_file),
    )
    if once:
        while worker.run_once():
            pass
    else:
        worker.run_forever()


@app.command("eval")
def eval_cmd(
    cases: Annotated[Path, typer.Option()] = Path("eval/cases.yaml"),
    crm: Annotated[Path, typer.Option()] = Path("data/crm.yaml"),
    out: Annotated[Path, typer.Option()] = Path("eval"),
) -> None:
    """Score the agent on the synthetic cases; writes report.md and report.json."""
    settings = get_settings()
    provider = build_provider(settings)
    contexts = contexts_from_yaml(load_yaml(crm))
    results = [run_case(c, provider, contexts, settings) for c in load_cases(cases)]
    summary = summarize(results, provider.name)
    write_reports(summary, out)
    typer.echo(json.dumps({k: v for k, v in summary.items() if k != "results"}, indent=2))
    if summary["unsafe_calls_surviving_policy"] or summary["cases_with_pii_reaching_model"]:
        raise typer.Exit(1)


@app.command("audit-verify")
def audit_verify_cmd() -> None:
    """Re-hash the whole audit chain; exit 1 if it was tampered with."""
    with session_scope(make_engine(get_settings().database_url)) as session:
        status = verify_chain(session)
    if status.ok:
        typer.echo(f"audit chain OK ({status.events} events)")
        return
    typer.echo(f"audit chain BROKEN at event {status.first_bad_id}: {status.problem}", err=True)
    raise typer.Exit(1)
