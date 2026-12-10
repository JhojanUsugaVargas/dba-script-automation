"""Parser for structured Spanish DBA SQL execution request emails."""

from __future__ import annotations

import re
from typing import Any

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_TICKET_RE = re.compile(r"\b([A-Z]{2,10}-\d+)\b")
_SQL_FILE_RE = re.compile(r"\b([\w.-]+\.sql)\b", re.IGNORECASE)
_TIME_12H_RE = re.compile(
    r"(?:A\s+LAS\s+)?(\d{1,2})(?::(\d{2}))?\s*(AM|PM)\b",
    re.IGNORECASE,
)
_TIME_24H_RE = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\b")


def _extract_field(text: str, label: str) -> str:
    """Extract the value after `Label:` on the same line."""
    pattern = re.compile(rf"(?im)^[ \t]*{re.escape(label)}[ \t]*:[ \t]*(.*)$")
    match = pattern.search(text)
    if not match:
        return ""
    return match.group(1).strip()


def _parse_environments(raw_env: str) -> list[str]:
    low = raw_env.lower()
    envs: list[str] = []
    if any(tok in low for tok in ("producción", "produccion", "prd")):
        envs.append("prd")
    if any(tok in low for tok in ("calidad", "uat", "qa")):
        envs.append("uat")
    return envs


def _parse_scheduled_time(raw_text: str) -> str:
    # Prefer explicit "A LAS 10PM" or "10:30 PM" directives
    for line in raw_text.splitlines():
        if "hora" in line.lower() and "caso" in line.lower():
            continue
        m12 = _TIME_12H_RE.search(line)
        if m12:
            hour = int(m12.group(1))
            minute = int(m12.group(2) or "0")
            meridiem = m12.group(3).upper()
            if meridiem == "PM" and hour != 12:
                hour += 12
            elif meridiem == "AM" and hour == 12:
                hour = 0
            if 0 <= hour <= 23 and 0 <= minute <= 59:
                return f"{hour:02d}:{minute:02d}"

    for line in raw_text.splitlines():
        if "ejecutar" in line.lower() or "ventana" in line.lower():
            m24 = _TIME_24H_RE.search(line)
            if m24:
                return f"{int(m24.group(1)):02d}:{m24.group(2)}"
    return ""


def _parse_ticket(raw_text: str) -> tuple[str, str]:
    lines = raw_text.splitlines()
    for idx, line in enumerate(lines):
        if re.match(r"^\s*Caso\s+cliente\s*:", line, re.IGNORECASE):
            candidate = line.split(":", 1)[1].strip()
            if not candidate and idx + 1 < len(lines):
                candidate = lines[idx + 1].strip()
            # Strip markdown link syntax: [MKRS-5750: Title](url) [En proceso](url)
            md_match = re.search(r"\[([^\]]+)\]", candidate)
            clean_text = md_match.group(1) if md_match else candidate
            t_match = _TICKET_RE.search(clean_text)
            if t_match:
                ticket_id = t_match.group(1)
                title = re.sub(
                    rf"^.*?{re.escape(ticket_id)}\s*[:\-]?\s*",
                    "",
                    clean_text,
                ).strip()
                return ticket_id, title

    fallback = _TICKET_RE.search(raw_text)
    return (fallback.group(1), "") if fallback else ("", "")


def parse_request_email(raw_text: str) -> dict[str, Any]:
    """Extract structured request metadata from a Spanish DBA request email."""
    account = _extract_field(raw_text, "Cuenta")
    raw_env = _extract_field(raw_text, "Ambiente")
    environments = _parse_environments(raw_env)
    rds_raw = _extract_field(raw_text, "Nombre de la RDS")
    rds_names = [r.strip() for r in rds_raw.split(",") if r.strip()] if rds_raw else []
    database = _extract_field(raw_text, "Base de datos")
    ar_ticket = _extract_field(raw_text, "Caso ARUS") or "N/A"
    modification_type = _extract_field(raw_text, "Tipo modificación") or _extract_field(
        raw_text, "Tipo modificacion"
    )

    subject = _extract_field(raw_text, "Asunto")
    subject = re.sub(r"^(?:RE|RV|FW)\s*:\s*", "", subject, flags=re.IGNORECASE).strip()

    from_line = _extract_field(raw_text, "De")
    requester_emails = _EMAIL_RE.findall(from_line)
    requester_email = requester_emails[0] if requester_emails else ""
    requester_name = (
        _extract_field(raw_text, "Usuario Caso ARUS")
        or _extract_field(raw_text, "Usuario caso cliente")
        or re.sub(r"<[^>]+>", "", from_line).strip()
    )

    cc_line = _extract_field(raw_text, "CC")
    cc_emails = _EMAIL_RE.findall(cc_line)

    ticket_id, ticket_title = _parse_ticket(raw_text)
    sql_matches = _SQL_FILE_RE.findall(raw_text)
    script_name = sql_matches[0] if sql_matches else ""
    scheduled_time = _parse_scheduled_time(raw_text)

    return {
        "ticket_id": ticket_id,
        "ticket_title": ticket_title,
        "account": account,
        "ar_ticket": ar_ticket,
        "database": database,
        "environments": environments or ["prd", "uat"],
        "rds_names": rds_names,
        "modification_type": modification_type,
        "requester_name": requester_name,
        "requester_email": requester_email,
        "cc_emails": cc_emails,
        "email_subject": subject,
        "script_name": script_name,
        "scheduled_time": scheduled_time,
    }
