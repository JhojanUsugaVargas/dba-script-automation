"""Wrapper around sqlcmd for safe query and script execution."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from .models import ScriptExecResult

_FALLBACK_SQLCMD = Path(
    r"C:\Program Files\Microsoft SQL Server\Client SDK\ODBC\180\Tools\Binn\SQLCMD.EXE"
)


def find_sqlcmd() -> str:
    """Locate sqlcmd executable on PATH or standard SQL Server SDK directory."""
    found = shutil.which("sqlcmd")
    if found:
        return found
    if _FALLBACK_SQLCMD.exists():
        return str(_FALLBACK_SQLCMD)
    raise FileNotFoundError(
        "No se encontró sqlcmd en PATH ni en la ruta estándar de SQL Server ODBC 18."
    )


def _mask_secret(text: str, secret: str) -> str:
    if not secret or not text:
        return text
    return text.replace(secret, "***REDACTED***")


def _build_env(password: str) -> dict[str, str]:
    env = os.environ.copy()
    env["SQLCMDPASSWORD"] = password
    return env


def run_sql_query(
    server: str,
    database: str,
    user: str,
    password: str,
    query: str,
    timeout_seconds: int = 1800,
    abort_on_error: bool = True,
    separator: Optional[str] = None,
) -> tuple[int, str, str]:
    """Execute an inline T-SQL query using sqlcmd with SQLCMDPASSWORD env var."""
    sqlcmd_exe = find_sqlcmd()
    cmd = [
        sqlcmd_exe,
        "-S",
        server,
        "-d",
        database,
        "-U",
        user,
        "-C",
        "-r1",
        "-W",
        "-f",
        "65001",
    ]
    if abort_on_error:
        cmd.append("-b")
    if separator is not None:
        cmd.extend(["-s", separator])
    cmd.extend(["-Q", query])

    proc = subprocess.run(
        cmd,
        env=_build_env(password),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_seconds,
    )
    stdout = _mask_secret(proc.stdout or "", password)
    stderr = _mask_secret(proc.stderr or "", password)
    return proc.returncode, stdout, stderr


def run_sql_file(
    server: str,
    database: str,
    user: str,
    password: str,
    script_path: Path,
    timeout_seconds: int = 3600,
    abort_on_error: bool = True,
) -> ScriptExecResult:
    """Execute a .sql file via sqlcmd, normalizing UTF-8 BOM safely."""
    sqlcmd_exe = find_sqlcmd()
    raw_content = script_path.read_text(encoding="utf-8-sig")

    temp_file_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".sql",
            encoding="utf-8",
            delete=False,
        ) as tmp:
            tmp.write(raw_content)
            temp_file_path = Path(tmp.name)

        cmd = [
            sqlcmd_exe,
            "-S",
            server,
            "-d",
            database,
            "-U",
            user,
            "-C",
            "-f",
            "65001",
            "-i",
            str(temp_file_path),
        ]
        if abort_on_error:
            cmd.append("-b")

        t0 = time.monotonic()
        proc = subprocess.run(
            cmd,
            env=_build_env(password),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
        )
        duration = round(time.monotonic() - t0, 2)
        completed_at = datetime.now().astimezone().isoformat(timespec="seconds")

        stdout = _mask_secret(proc.stdout or "", password)
        stderr = _mask_secret(proc.stderr or "", password)

        return ScriptExecResult(
            script_name=script_path.name,
            success=(proc.returncode == 0),
            exit_code=proc.returncode,
            duration_seconds=duration,
            completed_at=completed_at,
            output_text=stdout.strip(),
            error_text=stderr.strip(),
        )
    finally:
        if temp_file_path and temp_file_path.exists():
            temp_file_path.unlink(missing_ok=True)
