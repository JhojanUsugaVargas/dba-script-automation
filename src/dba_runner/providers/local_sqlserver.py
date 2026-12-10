"""Local SQL Server provider for lab testing against MDGOTINT64335\\INSTANCIALOCAL."""

from __future__ import annotations

import os
import time
from datetime import datetime
from pathlib import Path

from ..models import BackupResult, ScriptExecResult
from ..sql_executor import run_sql_file, run_sql_query
from .base import DatabaseProvider


class LocalSqlServerProvider(DatabaseProvider):
    """Executes native SQL Server backups and scripts locally via sqlcmd."""

    def get_instance_status(self) -> str:
        if self.env.simulate_stopped:
            return "stopped"
        return "available"

    def start_instance_if_needed(self) -> tuple[str, bool]:
        initial = self.get_instance_status()
        if initial == "stopped" and self.env.allow_auto_start:
            return initial, True
        return initial, False

    def _get_backup_dir(self) -> Path:
        raw_dir = (
            self.env.backup_dir_override
            or os.getenv(self.env.backup_dir_env, r"C:\SQL Server\Backup")
        ).strip()
        backup_dir = Path(raw_dir)
        backup_dir.mkdir(parents=True, exist_ok=True)
        return backup_dir

    def run_backup(self, ticket_id: str, run_id: str) -> BackupResult:
        user, password = self.get_credentials()
        backup_dir = self._get_backup_dir()
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_ticket = "".join(c if c.isalnum() or c in "-_" else "_" for c in ticket_id)
        bak_path = backup_dir / f"{self.env.database}_{safe_ticket}_{ts}.bak"

        t0 = time.monotonic()
        backup_sql = (
            f"SET NOCOUNT ON; "
            f"BACKUP DATABASE [{self.env.database}] "
            f"TO DISK = N'{bak_path}' "
            f"WITH COMPRESSION, CHECKSUM, INIT, STATS = 25;"
        )
        rc, stdout, stderr = run_sql_query(
            server=self.env.server,
            database="master",
            user=user,
            password=password,
            query=backup_sql,
            timeout_seconds=3600,
        )
        duration = round(time.monotonic() - t0, 2)
        now_iso = datetime.now().astimezone().isoformat(timespec="seconds")

        if rc != 0:
            return BackupResult(
                task_id="N/A",
                task_type="BACKUP_DB",
                database_name=self.env.database,
                percent_complete=0,
                duration_seconds=duration,
                lifecycle="ERROR",
                backup_location=str(bak_path),
                details=(stderr or stdout or "BACKUP DATABASE falló").strip(),
                timestamp=now_iso,
            )

        meta_sql = (
            f"SET NOCOUNT ON; "
            f"SELECT TOP 1 "
            f"CAST(backup_set_id AS VARCHAR(20)) + '|' + "
            f"CAST(CAST(compressed_backup_size / 1048576.0 AS DECIMAL(10,2)) AS VARCHAR(20)) + '|' + "
            f"CONVERT(VARCHAR(25), backup_finish_date, 126) "
            f"FROM msdb.dbo.backupset "
            f"WHERE database_name = N'{self.env.database}' AND type = 'D' "
            f"ORDER BY backup_set_id DESC;"
        )
        m_rc, m_out, _ = run_sql_query(
            server=self.env.server,
            database="msdb",
            user=user,
            password=password,
            query=meta_sql,
            timeout_seconds=60,
        )

        task_id = f"local-{run_id[:8]}"
        size_info = ""
        if m_rc == 0 and m_out.strip():
            last_line = [ln.strip() for ln in m_out.splitlines() if "|" in ln]
            if last_line:
                parts = last_line[-1].split("|")
                task_id = parts[0]
                if len(parts) >= 2:
                    size_info = f" | Tamaño comprimido: {parts[1]} MB"

        return BackupResult(
            task_id=task_id,
            task_type="BACKUP_DB",
            database_name=self.env.database,
            percent_complete=100,
            duration_seconds=duration,
            lifecycle="SUCCESS",
            backup_location=str(bak_path),
            details=f"Backup nativo completado en {bak_path}{size_info}",
            timestamp=now_iso,
        )

    def execute_script(self, script_path: Path) -> ScriptExecResult:
        user, password = self.get_credentials()
        return run_sql_file(
            server=self.env.server,
            database=self.env.database,
            user=user,
            password=password,
            script_path=script_path,
            timeout_seconds=3600,
        )

    def stop_instance_if_needed(self, was_started: bool) -> tuple[bool, str]:
        if was_started and self.env.restore_stopped_state:
            return True, "stopped (simulated)"
        return False, "available"
