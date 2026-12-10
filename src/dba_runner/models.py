"""Dataclasses for configuration, request specs, validation, and audit reports."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional


@dataclass
class TargetEnvConfig:
    key: str
    display_name: str
    provider: str  # "local_sqlserver" | "aws_rds"
    server: str
    database: str
    rds_identifier: str
    aws_region: str = "us-east-1"
    s3_backup_bucket: str = ""
    s3_backup_prefix: str = "rds-backups"
    user_env: str = "LOCAL_SQL_USER"
    password_env: str = "LOCAL_SQL_PASSWORD"
    backup_dir_env: str = "LOCAL_BACKUP_DIR"
    backup_dir_override: Optional[str] = None
    simulate_stopped: bool = False
    allow_auto_start: bool = True
    restore_stopped_state: bool = True
    ssm_bastion_target: Optional[str] = None
    local_port: Optional[int] = None
    remote_host: Optional[str] = None
    remote_port: int = 1433


@dataclass
class RequestSpec:
    ticket_id: str
    ticket_title: str
    account: str
    ar_ticket: str
    requester_name: str
    requester_email: str
    cc_emails: list[str]
    modification_type: str
    database: str
    environments: list[str]
    script_path: Path
    script_paths: list[Path] = field(default_factory=list)
    scheduled_time: Optional[str] = None
    backup_dir: Optional[str] = None
    allow_risky_sql: bool = False
    email_subject: str = ""

    def __post_init__(self) -> None:
        if not self.script_paths and self.script_path:
            self.script_paths = [self.script_path]


@dataclass
class ValidationFinding:
    severity: str  # "ERROR" | "WARNING"
    rule: str
    line: int
    message: str


@dataclass
class BackupResult:
    task_id: str
    task_type: str
    database_name: str
    percent_complete: int
    duration_seconds: float
    lifecycle: str  # "SUCCESS" | "ERROR"
    backup_location: str
    details: str
    timestamp: str


@dataclass
class ScriptExecResult:
    script_name: str
    success: bool
    exit_code: int
    duration_seconds: float
    completed_at: str
    output_text: str
    error_text: str


@dataclass
class EnvironmentRunResult:
    env_key: str
    display_name: str
    rds_identifier: str
    database_name: str
    initial_status: str
    was_started: bool
    backup: Optional[BackupResult] = None
    script_exec: Optional[ScriptExecResult] = None
    script_execs: list[ScriptExecResult] = field(default_factory=list)
    was_stopped: bool = False
    final_status: str = ""
    success: bool = False
    error_message: Optional[str] = None


@dataclass
class ExecutionReport:
    run_id: str
    profile: str
    dry_run: bool
    started_at: str
    finished_at: str
    overall_success: bool
    request: RequestSpec
    validation_findings: list[ValidationFinding] = field(default_factory=list)
    env_results: list[EnvironmentRunResult] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Convert report to a JSON-serializable dictionary."""
        data = asdict(self)
        data["request"]["script_path"] = str(self.request.script_path)
        data["request"]["script_paths"] = [str(p) for p in self.request.script_paths]
        return data
