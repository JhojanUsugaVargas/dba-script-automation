"""Static SQL safety validation for DBA scripts."""

from __future__ import annotations

import re
from pathlib import Path

from .models import ValidationFinding

_BLOCKING_PATTERNS: list[tuple[str, str, str]] = [
    (
        "NO_DROP_DATABASE",
        r"\bDROP\s+DATABASE\b",
        "Uso prohibido de DROP DATABASE.",
    ),
    (
        "NO_DROP_TABLE",
        r"\bDROP\s+TABLE\b",
        "Uso prohibido de DROP TABLE en script operativo.",
    ),
    (
        "NO_TRUNCATE",
        r"\bTRUNCATE\s+TABLE\b",
        "Uso prohibido de TRUNCATE TABLE sin aprobación explícita.",
    ),
    (
        "NO_DANGEROUS_PROC",
        r"\b(?:xp_cmdshell|sp_configure|SHUTDOWN|ALTER\s+LOGIN)\b",
        "Comando administrativo de alto riesgo detectado (xp_cmdshell/sp_configure/SHUTDOWN/ALTER LOGIN).",
    ),
]

_USE_DB_PATTERN = re.compile(r"\bUSE\s+\[?([A-Za-z0-9_.-]+)\]?", re.IGNORECASE)
_UPDATE_SET_PATTERN = re.compile(r"\bUPDATE\b(?!\s+STATISTICS\b)[\s\S]*?\bSET\b", re.IGNORECASE)
_DELETE_PATTERN = re.compile(r"\bDELETE\b(?:\s+TOP\s*\([^)]+\))?(?:\s+FROM)?\s+[A-Za-z0-9_\[\]\.]+", re.IGNORECASE)
_WHERE_PATTERN = re.compile(r"\bWHERE\b", re.IGNORECASE)
_DML_PATTERN = re.compile(r"\b(?:UPDATE\b(?!\s+STATISTICS\b)|DELETE\b|INSERT\s+INTO\b)", re.IGNORECASE)
_BEGIN_TRAN_PATTERN = re.compile(r"\bBEGIN\s+TRAN(?:SACTION)?\b", re.IGNORECASE)


def strip_sql_comments(sql: str) -> str:
    """Strip `--` and `/* ... */` comments and string literals while preserving line numbers."""
    result: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""

        # Single-line comment
        if ch == "-" and nxt == "-":
            while i < n and sql[i] != "\n":
                result.append(" ")
                i += 1
            continue

        # Block comment
        if ch == "/" and nxt == "*":
            result.append("  ")
            i += 2
            while i < n:
                if sql[i] == "*" and i + 1 < n and sql[i + 1] == "/":
                    result.append("  ")
                    i += 2
                    break
                result.append("\n" if sql[i] == "\n" else " ")
                i += 1
            continue

        # Single-quoted string literal (avoid matching keywords inside strings)
        if ch == "'":
            result.append("'")
            i += 1
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        result.append("  ")
                        i += 2
                        continue
                    result.append("'")
                    i += 1
                    break
                result.append("\n" if sql[i] == "\n" else " ")
                i += 1
            continue

        result.append(ch)
        i += 1

    return "".join(result)


def _line_number_at(text: str, offset: int) -> int:
    return text.count("\n", 0, max(0, offset)) + 1


def _split_statements_with_offsets(cleaned_sql: str) -> list[tuple[int, str]]:
    """Split SQL into statements on GO batches and semicolons, keeping start offsets."""
    # Replace standalone GO lines with semicolons of equal length to preserve offsets
    normalized = re.sub(
        r"(?im)^[ \t]*GO[ \t]*(?:;)?[ \t]*$",
        lambda m: ";" + " " * (len(m.group(0)) - 1),
        cleaned_sql,
    )
    statements: list[tuple[int, str]] = []
    start = 0
    for idx, ch in enumerate(normalized):
        if ch == ";":
            stmt = normalized[start:idx]
            if stmt.strip():
                statements.append((start, stmt))
            start = idx + 1
    tail = normalized[start:]
    if tail.strip():
        statements.append((start, tail))
    return statements


def _check_dml_where_clauses(cleaned_sql: str) -> list[ValidationFinding]:
    """Flag UPDATE ... SET or DELETE statements that lack a WHERE clause."""
    findings: list[ValidationFinding] = []
    for offset, stmt in _split_statements_with_offsets(cleaned_sql):
        has_where = bool(_WHERE_PATTERN.search(stmt))
        update_match = _UPDATE_SET_PATTERN.search(stmt)
        if update_match and not has_where:
            findings.append(
                ValidationFinding(
                    severity="ERROR",
                    rule="UPDATE_WITHOUT_WHERE",
                    line=_line_number_at(cleaned_sql, offset + update_match.start()),
                    message="Sentencia UPDATE sin cláusula WHERE detectada.",
                )
            )
        delete_match = _DELETE_PATTERN.search(stmt)
        if delete_match and not has_where:
            findings.append(
                ValidationFinding(
                    severity="ERROR",
                    rule="DELETE_WITHOUT_WHERE",
                    line=_line_number_at(cleaned_sql, offset + delete_match.start()),
                    message="Sentencia DELETE sin cláusula WHERE detectada.",
                )
            )
    return findings


def validate_sql_file(script_path: Path, target_database: str) -> list[ValidationFinding]:
    """Validate a SQL script for safety rules and best practices."""
    findings: list[ValidationFinding] = []

    if not script_path.exists():
        return [
            ValidationFinding(
                severity="ERROR",
                rule="FILE_NOT_FOUND",
                line=1,
                message=f"No se encontró el script SQL: {script_path}",
            )
        ]

    try:
        raw_sql = script_path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        return [
            ValidationFinding(
                severity="ERROR",
                rule="INVALID_ENCODING",
                line=1,
                message=f"El archivo no es UTF-8 válido: {exc}",
            )
        ]

    if not raw_sql.strip():
        return [
            ValidationFinding(
                severity="ERROR",
                rule="EMPTY_SCRIPT",
                line=1,
                message="El script SQL está vacío.",
            )
        ]

    cleaned_sql = strip_sql_comments(raw_sql)

    for rule, pattern, message in _BLOCKING_PATTERNS:
        for match in re.finditer(pattern, cleaned_sql, re.IGNORECASE):
            findings.append(
                ValidationFinding(
                    severity="ERROR",
                    rule=rule,
                    line=_line_number_at(cleaned_sql, match.start()),
                    message=message,
                )
            )

    findings.extend(_check_dml_where_clauses(cleaned_sql))

    for match in _USE_DB_PATTERN.finditer(cleaned_sql):
        db_name = match.group(1)
        if target_database and db_name.lower() != target_database.lower():
            findings.append(
                ValidationFinding(
                    severity="WARNING",
                    rule="USE_DB_MISMATCH",
                    line=_line_number_at(cleaned_sql, match.start()),
                    message=(
                        f"El script contiene 'USE {db_name}', pero la base objetivo "
                        f"configurada es '{target_database}'."
                    ),
                )
            )

    if _DML_PATTERN.search(cleaned_sql) and not _BEGIN_TRAN_PATTERN.search(cleaned_sql):
        findings.append(
            ValidationFinding(
                severity="WARNING",
                rule="MISSING_TRANSACTION",
                line=1,
                message=(
                    "Se detectaron operaciones DML (UPDATE/DELETE/INSERT) sin "
                    "BEGIN TRANSACTION explícito."
                ),
            )
        )

    return findings
