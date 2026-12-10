"""Unit tests for SQL safety validator and evidence reporter."""

from __future__ import annotations

import json
from pathlib import Path

from dba_runner.models import (
    BackupResult,
    EnvironmentRunResult,
    ExecutionReport,
    RequestSpec,
    ScriptExecResult,
)
from dba_runner.reporter import write_execution_artifacts
from dba_runner.validator import validate_sql_file


def test_validator_catches_dangerous_statements(tmp_path: Path) -> None:
    sql_file = tmp_path / "risky.sql"
    sql_file.write_text(
        """
        DROP TABLE dbo.Algo;
        TRUNCATE TABLE dbo.Otro;
        UPDATE dbo.Tabla SET Activo = 0;
        DELETE FROM dbo.Logs;
        EXEC xp_cmdshell 'whoami';
        """,
        encoding="utf-8",
    )
    findings = validate_sql_file(sql_file, "DbFondos")
    rules = {f.rule for f in findings if f.severity == "ERROR"}
    assert "NO_DROP_TABLE" in rules
    assert "NO_TRUNCATE" in rules
    assert "UPDATE_WITHOUT_WHERE" in rules
    assert "DELETE_WITHOUT_WHERE" in rules
    assert "NO_DANGEROUS_PROC" in rules


def test_validator_ignores_keywords_inside_comments_and_strings(tmp_path: Path) -> None:
    sql_file = tmp_path / "commented.sql"
    sql_file.write_text(
        """
        -- DROP TABLE dbo.FalsoPositivo;
        /* TRUNCATE TABLE dbo.OtroFalso;
           DELETE FROM dbo.Falso;
        */
        BEGIN TRANSACTION;
        UPDATE dbo.CtaInversion
        SET Estado = 'DROP TABLE permitido en texto'
        WHERE Id = 10;
        COMMIT TRANSACTION;
        """,
        encoding="utf-8",
    )
    findings = validate_sql_file(sql_file, "DbFondos")
    errors = [f for f in findings if f.severity == "ERROR"]
    assert errors == []


def test_validator_passes_sample_script() -> None:
    sample = (
        Path(__file__).resolve().parents[1]
        / "requests"
        / "example-MKRS-5750"
        / "ActualizarFechaVtoCtaInv.sql"
    )
    findings = validate_sql_file(sample, "DbFondos")
    errors = [f for f in findings if f.severity == "ERROR"]
    assert errors == []


def test_reporter_generates_audit_html_and_eml(tmp_path: Path) -> None:
    script = tmp_path / "Actualizar.sql"
    script.write_text("SELECT 1;", encoding="utf-8")

    req = RequestSpec(
        ticket_id="MKRS-5750",
        ticket_title="Limpiar fechas",
        account="Cuenta Demo",
        ar_ticket="N/A",
        requester_name="Solicitante",
        requester_email="solicitante@example.com",
        cc_emails=["cc@example.com"],
        modification_type="Actualización de tabla",
        database="DbFondos",
        environments=["prd", "uat"],
        script_path=script,
        email_subject="Ejecutar script • Producción • Calidad",
    )

    report = ExecutionReport(
        run_id="20261210_120000_abc123",
        profile="local_lab",
        dry_run=False,
        started_at="2026-12-10T22:00:00-05:00",
        finished_at="2026-12-10T22:01:30-05:00",
        overall_success=True,
        request=req,
        validation_findings=[],
        env_results=[
            EnvironmentRunResult(
                env_key="uat",
                display_name="Calidad",
                rds_identifier="db-uat",
                database_name="DbFondos_Lab_UAT",
                initial_status="stopped",
                was_started=True,
                backup=BackupResult(
                    task_id="13065",
                    task_type="BACKUP_DB",
                    database_name="DbFondos_Lab_UAT",
                    percent_complete=100,
                    duration_seconds=4.5,
                    lifecycle="SUCCESS",
                    backup_location=r"C:\SQL Server\Backup\demo.bak",
                    details="Backup completado",
                    timestamp="2026-12-10T22:00:20-05:00",
                ),
                script_exec=ScriptExecResult(
                    script_name="Actualizar.sql",
                    success=True,
                    exit_code=0,
                    duration_seconds=1.2,
                    completed_at="2026-12-10T22:00:25-05:00",
                    output_text="Registros actualizados: 200",
                    error_text="",
                ),
                was_stopped=True,
                final_status="stopped (simulated)",
                success=True,
            )
        ],
    )

    out_dir = tmp_path / "run_out"
    artifacts = write_execution_artifacts(report, out_dir)

    assert artifacts["audit_json"].exists()
    assert artifacts["report_html"].exists()
    assert artifacts["reply_eml"].exists()

    audit_data = json.loads(artifacts["audit_json"].read_text(encoding="utf-8"))
    assert audit_data["overall_success"] is True

    html_text = artifacts["report_html"].read_text(encoding="utf-8")
    assert "MKRS-5750" in html_text
    assert "Registros actualizados: 200" in html_text

    eml_text = artifacts["reply_eml"].read_text(encoding="utf-8", errors="replace")
    assert "X-Unsent: 1" in eml_text
    assert "Subject: RE: Ejecutar script" in eml_text
    assert "se enciende la RDS" in eml_text
    assert "Se detiene nuevamente la RDS" in eml_text
