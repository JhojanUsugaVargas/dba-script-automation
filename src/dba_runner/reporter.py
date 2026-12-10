"""Generate JSON audit log, HTML evidence report, and Outlook-ready .eml reply draft."""

from __future__ import annotations

import json
from email.message import EmailMessage
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from .models import ExecutionReport

_TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"


def _jinja_env() -> Environment:
    return Environment(
        loader=FileSystemLoader(str(_TEMPLATES_DIR)),
        autoescape=select_autoescape(["html", "j2"]),
    )


def write_execution_artifacts(report: ExecutionReport, output_dir: Path) -> dict[str, Path]:
    """Write audit.json, report.html, and reply_draft.eml into output_dir."""
    output_dir.mkdir(parents=True, exist_ok=True)
    jenv = _jinja_env()

    audit_path = output_dir / "audit.json"
    audit_path.write_text(
        json.dumps(report.to_dict(), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    report_html = jenv.get_template("report.html.j2").render(report=report)
    report_path = output_dir / "report.html"
    report_path.write_text(report_html, encoding="utf-8")

    email_html = jenv.get_template("email_reply.html.j2").render(report=report)
    msg = EmailMessage()
    msg["X-Unsent"] = "1"
    if report.request.requester_email:
        msg["To"] = report.request.requester_email
    if report.request.cc_emails:
        msg["Cc"] = ", ".join(report.request.cc_emails)

    subject_base = report.request.email_subject or f"Ejecutar script {report.request.ticket_id}"
    if not subject_base.upper().startswith("RE:"):
        subject_base = f"RE: {subject_base}"
    msg["Subject"] = subject_base

    msg.set_content(
        "Adjunto reporte de ejecución DBA (ver versión HTML o report.html adjunto)."
    )
    msg.add_alternative(email_html, subtype="html")
    msg.add_attachment(
        report_html.encode("utf-8"),
        maintype="text",
        subtype="html",
        filename=f"evidencia_{report.request.ticket_id}_{report.run_id}.html",
    )

    eml_path = output_dir / "reply_draft.eml"
    eml_path.write_bytes(msg.as_bytes())

    return {
        "audit_json": audit_path,
        "report_html": report_path,
        "reply_eml": eml_path,
    }
