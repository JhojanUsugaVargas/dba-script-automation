"""AWS RDS SQL Server provider (start/stop, SSM tunnel, S3 native backup & SQL execution)."""

from __future__ import annotations

import json
import logging
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator, Optional

import boto3

from ..models import BackupResult, ScriptExecResult
from ..sql_executor import run_sql_file, run_sql_query
from .base import DatabaseProvider

logger = logging.getLogger(__name__)


class AwsRdsProvider(DatabaseProvider):
    """Manages AWS RDS SQL Server instances, S3 backups via msdb, and script runs."""

    def __init__(self, env) -> None:
        super().__init__(env)
        self._rds = boto3.client("rds", region_name=env.aws_region)
        self._endpoint_cache: Optional[str] = None

    def get_instance_status(self) -> str:
        resp = self._rds.describe_db_instances(DBInstanceIdentifier=self.env.rds_identifier)
        instance = resp["DBInstances"][0]
        endpoint = instance.get("Endpoint")
        if endpoint:
            self._endpoint_cache = f"{endpoint['Address']},{endpoint.get('Port', 1433)}"
        return instance["DBInstanceStatus"]

    def start_instance_if_needed(self) -> tuple[str, bool]:
        initial = self.get_instance_status()
        if initial == "available":
            return initial, False
        if initial == "stopped" and self.env.allow_auto_start:
            logger.info("Encendiendo RDS %s...", self.env.rds_identifier)
            self._rds.start_db_instance(DBInstanceIdentifier=self.env.rds_identifier)
            waiter = self._rds.get_waiter("db_instance_available")
            waiter.wait(
                DBInstanceIdentifier=self.env.rds_identifier,
                WaiterConfig={"Delay": 20, "MaxAttempts": 60},
            )
            self.get_instance_status()
            return initial, True
        if initial != "available":
            raise RuntimeError(
                f"La instancia RDS {self.env.rds_identifier} está en estado '{initial}' "
                f"y no puede usarse."
            )
        return initial, False

    @contextmanager
    def _sql_connection_target(self) -> Iterator[str]:
        """Yield SQL server target, opening an AWS SSM port-forward tunnel if configured."""
        if not self.env.ssm_bastion_target:
            if not self._endpoint_cache:
                self.get_instance_status()
            yield self.env.server or (self._endpoint_cache or "")
            return

        local_port = self.env.local_port or 11433
        remote_host = self.env.remote_host
        if not remote_host:
            if not self._endpoint_cache:
                self.get_instance_status()
            remote_host = (self._endpoint_cache or "").split(",")[0]

        params = json.dumps(
            {
                "host": [remote_host],
                "portNumber": [str(self.env.remote_port)],
                "localPortNumber": [str(local_port)],
            }
        )
        proc = subprocess.Popen(
            [
                "aws",
                "ssm",
                "start-session",
                "--region",
                self.env.aws_region,
                "--target",
                self.env.ssm_bastion_target,
                "--document-name",
                "AWS-StartPortForwardingSessionToRemoteHost",
                "--parameters",
                params,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            time.sleep(4)
            if proc.poll() is not None:
                err = proc.stderr.read() if proc.stderr else ""
                raise RuntimeError(f"Falló el túnel SSM: {err}")
            yield f"127.0.0.1,{local_port}"
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def run_backup(self, ticket_id: str, run_id: str) -> BackupResult:
        user, password = self.get_credentials()
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_ticket = "".join(c if c.isalnum() or c in "-_" else "_" for c in ticket_id)
        prefix = self.env.s3_backup_prefix.strip("/")
        key = f"{prefix}/{self.env.database}_{safe_ticket}_{ts}.bak" if prefix else f"{self.env.database}_{safe_ticket}_{ts}.bak"
        s3_arn = f"arn:aws:s3:::{self.env.s3_backup_bucket}/{key}"

        t0 = time.monotonic()
        with self._sql_connection_target() as server:
            start_sql = (
                f"SET NOCOUNT ON; "
                f"EXEC msdb.dbo.rds_backup_database "
                f"@source_db_name=N'{self.env.database}', "
                f"@s3_arn_to_backup_to=N'{s3_arn}', "
                f"@overwrite_S3_backup_file=1;"
            )
            rc, stdout, stderr = run_sql_query(
                server=server,
                database="msdb",
                user=user,
                password=password,
                query=start_sql,
                timeout_seconds=120,
            )
            if rc != 0:
                return BackupResult(
                    task_id="N/A",
                    task_type="BACKUP_DB",
                    database_name=self.env.database,
                    percent_complete=0,
                    duration_seconds=round(time.monotonic() - t0, 2),
                    lifecycle="ERROR",
                    backup_location=s3_arn,
                    details=(stderr or stdout or "Error iniciando rds_backup_database").strip(),
                    timestamp=datetime.now().astimezone().isoformat(timespec="seconds"),
                )

            task_id = self._extract_latest_task_id(server, user, password)
            return self._poll_rds_task(server, user, password, task_id, s3_arn, t0)

    def _extract_latest_task_id(self, server: str, user: str, password: str) -> str:
        query = (
            f"SET NOCOUNT ON; "
            f"DECLARE @t TABLE (task_id INT, task_type NVARCHAR(50), database_name NVARCHAR(128), "
            f"pct INT, duration_mins INT, lifecycle NVARCHAR(50), task_info NVARCHAR(MAX), "
            f"last_updated DATETIME, created_at DATETIME, s3_object_arn NVARCHAR(MAX), "
            f"overwrite_s3 BIT, kms_key NVARCHAR(MAX), filepath NVARCHAR(MAX), overwrite_file BIT); "
            f"INSERT INTO @t EXEC msdb.dbo.rds_task_status @db_name=N'{self.env.database}'; "
            f"SELECT TOP 1 CAST(task_id AS VARCHAR(20)) FROM @t WHERE task_type='BACKUP_DB' ORDER BY task_id DESC;"
        )
        rc, stdout, _ = run_sql_query(server, "msdb", user, password, query, timeout_seconds=60)
        if rc == 0:
            lines = [ln.strip() for ln in stdout.splitlines() if ln.strip().isdigit()]
            if lines:
                return lines[-1]
        return "0"

    def _poll_rds_task(
        self,
        server: str,
        user: str,
        password: str,
        task_id: str,
        s3_arn: str,
        t0: float,
    ) -> BackupResult:
        poll_sql = (
            f"SET NOCOUNT ON; "
            f"DECLARE @t TABLE (task_id INT, task_type NVARCHAR(50), database_name NVARCHAR(128), "
            f"pct INT, duration_mins INT, lifecycle NVARCHAR(50), task_info NVARCHAR(MAX), "
            f"last_updated DATETIME, created_at DATETIME, s3_object_arn NVARCHAR(MAX), "
            f"overwrite_s3 BIT, kms_key NVARCHAR(MAX), filepath NVARCHAR(MAX), overwrite_file BIT); "
            f"INSERT INTO @t EXEC msdb.dbo.rds_task_status @db_name=N'{self.env.database}', @task_id={task_id}; "
            f"SELECT TOP 1 CAST(task_id AS VARCHAR(20)) + '|' + lifecycle + '|' + CAST(pct AS VARCHAR(10)) + '|' + "
            f"REPLACE(REPLACE(ISNULL(task_info,''), CHAR(10), ' '), CHAR(13), ' ') FROM @t;"
        )
        for _ in range(180):
            rc, stdout, stderr = run_sql_query(server, "msdb", user, password, poll_sql, timeout_seconds=60)
            if rc == 0:
                lines = [ln.strip() for ln in stdout.splitlines() if "|" in ln]
                if lines:
                    _, lifecycle, pct_str, info = lines[-1].split("|", 3)
                    pct = int(pct_str) if pct_str.isdigit() else 0
                    if lifecycle in ("SUCCESS", "ERROR", "CANCELLED"):
                        return BackupResult(
                            task_id=task_id,
                            task_type="BACKUP_DB",
                            database_name=self.env.database,
                            percent_complete=pct,
                            duration_seconds=round(time.monotonic() - t0, 2),
                            lifecycle=lifecycle,
                            backup_location=s3_arn,
                            details=info.strip(),
                            timestamp=datetime.now().astimezone().isoformat(timespec="seconds"),
                        )
            else:
                logger.warning("Error consultando rds_task_status: %s", stderr)
            time.sleep(15)

        return BackupResult(
            task_id=task_id,
            task_type="BACKUP_DB",
            database_name=self.env.database,
            percent_complete=0,
            duration_seconds=round(time.monotonic() - t0, 2),
            lifecycle="ERROR",
            backup_location=s3_arn,
            details="Timeout esperando finalización de rds_backup_database.",
            timestamp=datetime.now().astimezone().isoformat(timespec="seconds"),
        )

    def execute_script(self, script_path: Path) -> ScriptExecResult:
        user, password = self.get_credentials()
        with self._sql_connection_target() as server:
            return run_sql_file(
                server=server,
                database=self.env.database,
                user=user,
                password=password,
                script_path=script_path,
                timeout_seconds=3600,
            )

    def stop_instance_if_needed(self, was_started: bool) -> tuple[bool, str]:
        if was_started and self.env.restore_stopped_state:
            logger.info("Deteniendo RDS %s...", self.env.rds_identifier)
            self._rds.stop_db_instance(DBInstanceIdentifier=self.env.rds_identifier)
            return True, "stopping"
        return False, self.get_instance_status()
